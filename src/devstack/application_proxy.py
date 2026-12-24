"""Bounded streaming HTTP proxy for explicitly registered application routes.

External project/route prefix is stripped, including scoped OAuth discovery. There is
no URL input, redirect following, Docker access, or general controller IPC.
"""
from __future__ import annotations

import asyncio
from contextlib import suppress
from hashlib import sha256
from http.cookies import SimpleCookie, CookieError
from ipaddress import ip_address
import logging
import re
from urllib.parse import unquote

import httpx
from starlette.requests import Request, ClientDisconnect
from starlette.responses import Response, StreamingResponse
from starlette.routing import Route, Match

from devstack.application_paths import application_slug

_ROUTE = re.compile(rb"^/([a-z][a-z0-9-]{0,62})/([a-z][a-z0-9_-]{0,62})(?=/|$)")
_DISCOVERY = re.compile(
    rb"^/\.well-known/(?:oauth-protected-resource|oauth-authorization-server|openid-configuration)(?=/)")
_HOP = {b"connection", b"keep-alive", b"transfer-encoding", b"te", b"trailer",
        b"upgrade", b"proxy-authenticate", b"proxy-authorization", b"proxy-connection"}
_METHODS = {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}
_SLOTS = asyncio.Semaphore(12)
# HTTPX INFO logs contain full URLs (potential OAuth codes or query secrets).
logging.getLogger("httpx").setLevel(logging.WARNING)


class BodyTooLarge(Exception):
    pass


def route_identity(raw: bytes):
    """Return (project slug, route, upstream raw path), or None."""
    if len(raw) > 8192 or not raw.startswith(b"/") or b"?" in raw or b"#" in raw:
        return None
    try:
        decoded = unquote(raw.decode("ascii", errors="strict"))
    except UnicodeError:
        return None
    # Prevent alternate routing interpretations; preserve ordinary escaped text.
    if ("\\" in decoded or any(ord(c) < 32 or ord(c) == 127 for c in decoded)
            or any(part in (".", "..") for part in decoded.split("/"))
            or re.search(rb"%(?:2f|5c|25|00)", raw, re.I)
            or b"//" in raw):
        return None
    discovery = _DISCOVERY.match(raw)
    offset = discovery.end() if discovery else 0
    match = _ROUTE.match(raw[offset:])
    if not match:
        return None
    project, route = (value.decode("ascii") for value in match.groups())
    try:
        application_slug(project)
    except ValueError:
        return None
    suffix = raw[offset + match.end():]
    upstream = raw[:offset] + suffix if discovery else suffix or b"/"
    return project, route, upstream


def _filtered(headers):
    nominated = {name.strip().lower() for key, value in headers
                 if key.lower() == b"connection" for name in value.split(b",")}
    return [(key.lower(), value) for key, value in headers
            if key.lower() not in _HOP | nominated]


def _cookie_prefix(project, route):
    return "dsapp_" + sha256((project + "/" + route).encode()).hexdigest()[:16] + "_"


def _request_headers(headers, origin, prefix, external_prefix):
    clean = []
    cookies = SimpleCookie()
    for key, value in _filtered(headers):
        if (key in (b"host", b"forwarded", b"cookie", b"expect")
                or key.startswith((b"x-forwarded-", b"tailscale-", b"x-original-"))):
            if key == b"cookie":
                with suppress(CookieError):
                    cookies.load(value.decode("latin-1"))
            continue
        clean.append((key, value))
    # Browser cookies aren't port-isolated. Never forward dashboard,
    # DevStack MCP, or another application's cookies to the target.
    own = [f"{name[len(prefix):]}={item.coded_value}" for name, item in cookies.items()
           if name.startswith(prefix) and len(name) > len(prefix)]
    if own:
        clean.append((b"cookie", "; ".join(own).encode("latin-1")))
    clean.extend([(b"host", origin.encode()), (b"x-forwarded-host", origin.encode()),
                  (b"x-forwarded-proto", b"https"),
                  (b"x-forwarded-prefix", external_prefix.encode("ascii"))])
    return clean


def _response_headers(headers, prefix, path):
    clean = []
    for key, value in _filtered(headers):
        if key in (b"server", b"alt-svc", b"clear-site-data", b"service-worker-allowed"):
            continue
        if key == b"set-cookie":
            try:
                cookie = SimpleCookie()
                cookie.load(value.decode("latin-1"))
                for name, item in cookie.items():
                    # Namespace cookie names and scope them to this route.
                    renamed = SimpleCookie()
                    renamed[prefix + name] = item.value
                    new = renamed[prefix + name]
                    for attr in ("expires", "max-age", "httponly", "samesite"):
                        if item[attr]:
                            new[attr] = item[attr]
                    new["path"] = path
                    new["secure"] = True
                    clean.append((key, new.OutputString().encode("latin-1")))
            except (CookieError, ValueError):
                pass
        else:
            clean.append((key, value))
    return clean


class ProjectProxy:
    def __init__(self, hostname: str, public: bool, call):
        self.hostname = hostname
        self.public = public
        self.call = call

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return
        request = Request(scope, receive)
        raw = scope.get("raw_path", b"")
        try:
            identity = route_identity(raw)
        except (UnicodeError, ValueError):
            identity = None
        if not identity or not self.hostname:
            return await Response(status_code=404)(scope, receive, send)
        if request.method not in _METHODS:
            return await Response(status_code=405)(scope, receive, send)
        if _SLOTS.locked():
            return await Response(status_code=503)(scope, receive, send)
        async with _SLOTS:
            await self._relay(request, scope, receive, send, identity)

    async def _relay(self, request, scope, receive, send, identity):
        from devstack.public_app import IngressRejected
        project, route, upstream_path = identity
        external_prefix = f"/{project}/{route}"
        lease = None
        heartbeat = None
        started = False
        outcome = "failed"
        parent = asyncio.current_task()

        async def tracked_send(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        async def renew():
            try:
                while True:
                    await asyncio.sleep(2)
                    await asyncio.to_thread(self.call, "application_renew", lease=lease)
            except (OSError, IngressRejected, ValueError):
                parent.cancel()

        try:
            target = await asyncio.to_thread(self.call, "application_admit",
                                             project_slug=project, route=route, public=self.public)
            lease = target["lease"]
            address = ip_address(target["host"])
            port, limit, timeout = target["port"], target["body_limit"], target["timeout"]
            if (address.version != 4 or not address.is_private or address.is_loopback
                    or address.is_link_local or address.is_unspecified
                    or type(port) is not int or not 1 <= port <= 65535
                    or type(limit) is not int or not 1 <= limit <= 2*1024**3
                    or type(timeout) is not int or not 5 <= timeout <= 3600):
                raise ValueError("Invalid target")
            lengths = [v for k, v in scope["headers"] if k.lower() == b"content-length"]
            if len(lengths) > 1 or (lengths and not lengths[0].isdigit()):
                return await Response(status_code=400)(scope, receive, send)
            if lengths and int(lengths[0]) > limit:
                return await Response(status_code=413)(scope, receive, send)
            heartbeat = asyncio.create_task(renew())
            origin = self.hostname + ("" if self.public else ":10000")
            prefix = _cookie_prefix(target["project_id"], route)
            query = scope.get("query_string", b"")
            if len(query) > 8192 or b"\r" in query or b"\n" in query:
                return await Response(status_code=400)(scope, receive, send)
            url = httpx.URL(scheme="http", host=str(address), port=port,
                            raw_path=upstream_path + (b"?" + query if query else b""))

            async def body():
                total = 0
                async for chunk in request.stream():
                    total += len(chunk)
                    if total > limit:
                        raise BodyTooLarge()
                    if chunk:
                        yield chunk

            headers = _request_headers(scope["headers"], origin, prefix, external_prefix)
            async with asyncio.timeout(timeout):
                async with httpx.AsyncClient(trust_env=False, follow_redirects=False,
                        timeout=httpx.Timeout(connect=8, pool=8, read=timeout, write=timeout)) as client:
                    content = body() if (request.method not in ("GET", "HEAD") or lengths
                                         or request.headers.get("transfer-encoding")) else None
                    async with client.stream(request.method, url, headers=headers,
                                             content=content) as upstream:
                        response = StreamingResponse(upstream.aiter_raw(), status_code=upstream.status_code)
                        response.raw_headers = _response_headers(
                            upstream.headers.raw, prefix, external_prefix)
                        await response(scope, receive, tracked_send)
            outcome = "completed"
        except asyncio.CancelledError:
            outcome = "cancelled"
            if not started:
                await Response(status_code=503)(scope, receive, send)
            else:
                raise
        except (IngressRejected, OSError, httpx.HTTPError, ValueError, KeyError,
                BodyTooLarge, TimeoutError, ClientDisconnect) as exc:
            if started:
                # Abort rather than log upstream exception text or append an HTTP response.
                raise RuntimeError("Application stream terminated") from None
            status = (413 if isinstance(exc, BodyTooLarge) else
                      404 if isinstance(exc, IngressRejected) and exc.code in
                      {"WebhookNotFound", "ProjectNotFound", "WebhookInactive"} else
                      504 if isinstance(exc, TimeoutError) else 503)
            await Response(status_code=status)(scope, receive, send)
        finally:
            if heartbeat is not None:
                heartbeat.cancel()
                with suppress(asyncio.CancelledError):
                    await heartbeat
            if lease:
                with suppress(OSError, ValueError, IngressRejected):
                    await asyncio.to_thread(self.call, "application_finish", lease=lease, outcome=outcome)


class ApplicationRoute(Route):
    def matches(self, scope):
        # Only claim validated application paths; DevStack's own MCP/OAuth,
        # webhook and health paths continue through the existing router.
        if scope["type"] != "http" or route_identity(scope.get("raw_path", b"")) is None:
            return Match.NONE, {}
        return super().matches(scope)


def routes(hostname, public, call):
    proxy = ProjectProxy(hostname, public, call)
    return [ApplicationRoute("/{rest:path}", proxy)]


def main():
    import os
    import uvicorn
    from starlette.applications import Starlette
    from devstack.public_app import ingress_call
    from devstack.mcp_gateway import public_host
    from starlette.routing import Route
    hostname = public_host(os.environ.get("DEVSTACK_MCP_PUBLIC_HOST", ""))
    async def health(_request):
        return Response(b'{"scope":"private-project-ingress"}', media_type="application/json")
    uvicorn.run(Starlette(routes=[Route("/healthz", health)] +
                          routes(hostname, False, ingress_call)),
                host="127.0.0.1", port=8770, access_log=False, proxy_headers=False)


if __name__ == "__main__":
    main()
