"""Project-scoped HTTPS ingress safety, transport, and migration regressions."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

import httpx
from starlette.applications import Starlette

from devstack import networking
from devstack.application_proxy import routes, route_identity
from devstack.control.daemon import Controller
from devstack.control.ingress import WebhookInactive, WebhookNotFound, WebhookInvalid
from devstack.projects.workspaces import WorkspaceStore
from devstack.storage.database import Database
from devstack.public_app import IngressRejected

HOST = "devstack.example.ts.net"
PROJECT = "01234567-89ab-4def-8123-456789abcdef"
SLUG = "fita"
BASE = f"/{SLUG}/media"


class Backend:
    def validate_application_port(self, identifier, service, port):
        if (service, port) != ("web", 8000):
            raise WebhookInvalid("not declared")

    def application_target(self, identifier, generation, service, port):
        self.validate_application_port(identifier, service, port)
        return "10.20.30.40"


class ControllerRoutes(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.controller = Controller(Database(Path(directory.name) / "state" / "control.db"),
                                     WorkspaceStore(Path(directory.name) / "projects"), Backend())
        self.routes = self.controller.application_routes
        self.a = self.controller.provisioner.create_empty("alpha", "Alpha").id
        self.b = self.controller.provisioner.create_empty("beta", "Beta").id
        self.controller.coordinator._update("active", self.a, "a"*32)

    def test_admission_and_revocation(self):
        self.routes.configure(self.a, "media", "web", 8000, False, 1000, 20)
        self.routes.configure(self.b, "media", "web", 8000, True, 1000, 20)
        with self.assertRaises(WebhookNotFound):
            self.routes.admit("alpha", "media", True)
        with self.assertRaises(WebhookInactive):
            self.routes.admit("beta", "media", True)
        lease = self.routes.admit("alpha", "media", False)["lease"]
        self.routes.renew(lease)
        self.routes.configure(self.a, "media", "web", 8000, True, 1000, 20)
        with self.assertRaises(WebhookNotFound):
            self.routes.renew(lease)
        self.routes.finish(lease, "cancelled")
        public_lease = self.routes.admit("alpha", "media", True)["lease"]
        self.controller.coordinator._update("switching", self.a, None)
        with self.assertRaises(WebhookNotFound):
            self.routes.renew(public_lease)
        self.routes.finish(public_lease, "cancelled")
        self.controller.coordinator._update("active", self.b, "b"*32)
        with self.assertRaises(WebhookInactive):
            self.routes.admit("alpha", "media", True)
        lease = self.routes.admit("beta", "media", True)["lease"]
        self.routes.remove(self.b, "media")
        with self.assertRaises(WebhookNotFound):
            self.routes.renew(lease)
        self.routes.finish(lease, "cancelled")

    def test_slug_resolution_and_reserved_namespace(self):
        from devstack.storage.projects import ProjectNotFound
        self.routes.configure(self.a, "media", "web", 8000, True, 1000, 20)
        self.assertEqual(self.routes.list(self.a)["project_slug"], "alpha")
        self.controller.registry.rename(self.a, "Different display name")
        admitted = self.routes.admit("alpha", "media", True)
        self.assertEqual(admitted["project_id"], self.a)
        self.routes.finish(admitted["lease"], "completed")
        with self.assertRaises(ProjectNotFound):
            self.routes.admit("missing", "media", True)
        with self.assertRaises((WebhookNotFound, ProjectNotFound)):
            self.routes.admit(self.a, "media", True)
        reserved = self.controller.provisioner.create_empty("oauth", "OAuth").id
        with self.assertRaises(WebhookInvalid):
            self.routes.configure(reserved, "media", "web", 8000, True, 1000, 20)
        with self.assertRaises(WebhookNotFound):
            self.routes.admit("oauth", "media", True)

    def test_unavailable_project_checks_route_exposure_first(self):
        self.routes.configure(self.a, "public", "web", 8000, True, 1000, 20)
        self.routes.configure(self.a, "private", "web", 8000, False, 1000, 20)
        states = [("inactive", None, None), ("switching", self.a, None),
                  ("active", self.b, "b"*32)]
        with patch.object(self.controller.application_routes.backend, "application_target") as target:
            for phase, identifier, generation in states:
                self.controller.coordinator._update(phase, identifier, generation)
                for route, public, error in (
                        ("public", True, WebhookInactive),
                        ("public", False, WebhookInactive),
                        ("private", False, WebhookInactive),
                        ("private", True, WebhookNotFound),
                        ("missing", True, WebhookNotFound),
                        ("missing", False, WebhookNotFound)):
                    with self.subTest(phase=phase, route=route, public=public):
                        with self.assertRaises(error):
                            self.routes.admit("alpha", route, public)
            target.assert_not_called()
        with self.controller.registry.database.transaction() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM webhook_leases").fetchone()[0], 0)

    def test_validation_and_shared_lease_drain(self):
        for row in [("bad/name", "web", 8000, False, 1000, 20),
                    ("ok", "evil", 8000, False, 1000, 20),
                    ("ok", "web", 8000, 1, 1000, 20),
                    ("ok", "web", 8000, False, 0, 20)]:
            with self.assertRaises(WebhookInvalid):
                self.routes.configure(self.a, *row)
        self.routes.configure(self.a, "media", "web", 8000, True, 1000, 20)
        lease = self.routes.admit("alpha", "media", True)["lease"]
        with self.controller.registry.database.transaction() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM webhook_leases").fetchone()[0], 1)
        self.routes.finish(lease, "completed")
        self.controller.ingress.drain(self.a, seconds=0.1)
        self.assertFalse(self.routes.list(self.b)["routes"])


class ProxyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls = []
        self.captured = []
        self.limit = 4096
        self.denied = False
        def call(op, **fields):
            self.calls.append((op, fields))
            if op == "application_admit":
                if self.denied:
                    raise IngressRejected("WebhookNotFound")
                return {"lease": str(uuid4()), "project_id": PROJECT, "host": "10.20.30.40", "port": 8000,
                        "body_limit": self.limit, "timeout": 20}
            return {}
        self.app = Starlette(routes=routes(HOST, True, call))
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),
                                        base_url="https://" + HOST)
        self.addAsyncCleanup(self.client.aclose)
        original = httpx.AsyncClient

        class ByteStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b"abc"
                yield b"def"

        async def upstream(request):
            self.captured.append(request)
            await request.aread()
            return httpx.Response(206, headers={"content-type":"video/mp4",
                "content-range":"bytes 0-5/12","content-length":"6",
                "set-cookie":"session=hello; Path=/; Domain=example.ts.net; HttpOnly"},
                stream=ByteStream())

        self.patcher = patch("devstack.application_proxy.httpx.AsyncClient",
                             side_effect=lambda **kw: original(
                                 transport=httpx.MockTransport(upstream), **kw))
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    async def test_range_upload_headers_and_path(self):
        response = await self.client.put(BASE + "/video?start=1", content=b"media",
            headers={"Range":"bytes=0-5","Authorization":"Bearer sample",
                     "Cookie":"session=dashboard","X-Forwarded-Host":"evil.invalid",
                     "X-Forwarded-Prefix":"/evil",
                     "Connection":"x-remove", "X-Remove":"secret"})
        self.assertEqual(response.status_code, 206)
        self.assertEqual(response.content, b"abcdef")
        self.assertEqual(response.headers["content-range"], "bytes 0-5/12")
        upstream = self.captured[0]
        self.assertEqual(upstream.url.raw_path, b"/video?start=1")
        self.assertEqual(upstream.content, b"media")
        self.assertEqual(upstream.headers["authorization"], "Bearer sample")
        self.assertEqual(upstream.headers["host"], HOST)
        self.assertEqual(upstream.headers["x-forwarded-prefix"], BASE)
        self.assertNotIn("cookie", upstream.headers)
        self.assertNotIn("x-remove", upstream.headers)
        self.assertIn("Path="+BASE, response.headers["set-cookie"])
        self.assertNotIn("Domain=", response.headers["set-cookie"])
        self.assertEqual(self.calls[-1][0], "application_finish")
        self.assertEqual(self.calls[-1][1]["outcome"], "completed")

    async def test_denied_and_body_limit(self):
        self.limit = 4
        response = await self.client.post(BASE+"/upload", content=b"12345")
        self.assertEqual(response.status_code, 413)
        self.assertEqual(self.captured, [])
        self.denied = True
        self.assertEqual((await self.client.get(BASE+"/video")).status_code, 404)
        self.assertEqual((await self.client.get("/administration")).status_code, 404)

    async def test_streaming_unknown_length_is_bounded(self):
        self.limit = 4
        async def data():
            yield b"123"
            yield b"45"
        result = await self.client.post(BASE+"/upload", content=data())
        self.assertEqual(result.status_code, 413)
        self.assertEqual(self.calls[-1][1]["outcome"], "failed")

    async def test_scoped_oauth_discovery(self):
        path = "/.well-known/oauth-protected-resource" + BASE + "/mcp"
        response = await self.client.get(path)
        self.assertEqual(response.status_code, 206)
        self.assertEqual(self.captured[0].url.path, "/.well-known/oauth-protected-resource/mcp")
        self.assertTrue(self.calls[0][1]["public"])
        self.assertEqual(self.calls[0][1]["project_slug"], SLUG)

    async def test_root_query_and_metadata(self):
        cases = [
            (BASE, b"/"),
            (BASE + "/", b"/"),
            (BASE + "/a%20b?x=a%2Fb&x=2", b"/a%20b?x=a%2Fb&x=2"),
            ("/.well-known/oauth-authorization-server" + BASE,
             b"/.well-known/oauth-authorization-server"),
            (BASE + "/.well-known/openid-configuration", b"/.well-known/openid-configuration"),
        ]
        for external, internal in cases:
            with self.subTest(external=external):
                self.assertEqual((await self.client.get(external)).status_code, 206)
                self.assertEqual(self.captured[-1].url.raw_path, internal)
                self.assertEqual(self.captured[-1].headers["x-forwarded-prefix"], BASE)

    async def test_reserved_paths_do_not_reach_proxy(self):
        for path in ("/oauth/authorize", "/oauth/token", "/hooks/alpha/media",
                     "/mcp/anything", "/healthz/anything", "/api/v2",
                     "/administration/anything",
                     "/.well-known/oauth-protected-resource",
                     "/.well-known/oauth-authorization-server/mcp/media"):
            with self.subTest(path=path):
                self.assertEqual((await self.client.get(path)).status_code, 404)
        self.assertEqual(self.calls, [])

    def test_path_confusion_rejected(self):
        for path in (BASE+"/../admin", BASE+"/%2e%2e/admin", BASE+"/%2fadmin",
                     BASE+"/%252e%252e", BASE+"//other", "/mcp", BASE+"/%00",
                     "/%66ita/media", "/fita/%6dedia", f"/{PROJECT}/media"):
            self.assertIsNone(route_identity(path.encode()), path)


class TopologyTests(unittest.TestCase):
    def test_private_apps_never_funnel(self):
        raw = networking.expected(HOST,new_private=True,public=True,private_apps=True)
        self.assertEqual(networking.classify(HOST,raw),("new",False,False))
        self.assertNotIn(HOST+":10000", raw["AllowFunnel"])
        raw["AllowFunnel"][HOST+":10000"] = True
        with self.assertRaises(networking.MCPManagementError):
            networking.classify(HOST,raw)

    def test_private_only_does_not_enable_public(self):
        self.assertFalse(networking._public_enabled({"mcp":False,"webhooks":False,"private_apps":True}))
        self.assertTrue(networking._public_enabled({"mcp":False,"webhooks":False,"public_apps":True}))


class WebTests(unittest.TestCase):
    def test_public_devstack_routes_keep_precedence(self):
        from starlette.testclient import TestClient
        from devstack.public_app import create_app
        from devstack.oauth_store import OAuthStore
        with tempfile.TemporaryDirectory() as directory:
            store = OAuthStore(Path(directory) / "oauth.db")
            with patch("devstack.public_app.ingress_call") as broker:
                app = create_app(HOST, mcp_enabled=True, webhooks_enabled=True,
                                 applications_enabled=True, auth_store=store)
                with TestClient(app, base_url="https://" + HOST) as client:
                    self.assertEqual(client.get("/healthz").status_code, 200)
                    self.assertEqual(client.get("/.well-known/oauth-protected-resource").status_code, 200)
                    self.assertEqual(client.get("/.well-known/oauth-authorization-server").status_code, 200)
                    self.assertEqual(client.post("/mcp").status_code, 401)
                    self.assertEqual(client.get("/oauth/authorize").status_code, 400)
                    self.assertEqual(client.post("/hooks/invalid/route").status_code, 404)
                broker.assert_not_called()

    def test_configuration_csrf_and_literal_controller_contract(self):
        from devstack.api.http import create_app
        calls = []
        def transport(op, **fields):
            calls.append((op, fields))
            return {"routes": [], "active": False, "project_slug": SLUG} if op == "application_routes" else fields
        app = create_app({"TESTING": True, "SECRET_KEY": "test",
                          "SESSION_COOKIE_SECURE": False}, transport=transport)
        client = app.test_client()
        self.assertEqual(client.get(f"/projects/{PROJECT}/configuration/https-routes").status_code, 200)
        self.assertEqual(calls, [])
        with client.session_transaction() as session:
            csrf = session["_csrf"]
        url = f"/api/v2/projects/{PROJECT}/https-routes"
        row = {"service": "web", "port": 8000, "public": False,
               "body_limit": 4096, "timeout": 300}
        self.assertEqual(client.put(url+"/media", json=row).status_code, 403)
        self.assertEqual(client.put(url+"/media", json={**row,"host":"arbitrary"},
                                    headers={"X-CSRF-Token":csrf}).status_code, 400)
        self.assertEqual(calls, [])
        self.assertEqual(client.get(url).status_code, 200)
        self.assertEqual(client.put(url+"/media", json=row,
                                    headers={"X-CSRF-Token":csrf}).status_code, 200)
        self.assertEqual(calls[-1], ("application_route_upsert",
                        {"project_id":PROJECT,"route":"media",**row}))
        self.assertEqual(client.delete(url+"/media").status_code, 403)
        self.assertEqual(client.delete(url+"/media", headers={"X-CSRF-Token":csrf}).status_code, 200)
