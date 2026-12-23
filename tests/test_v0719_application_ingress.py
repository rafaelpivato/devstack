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
PROJECT = str(uuid4())
BASE = f"/apps/{PROJECT}/media"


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
            self.routes.admit(self.a, "media", True)
        with self.assertRaises(WebhookInactive):
            self.routes.admit(self.b, "media", True)
        lease = self.routes.admit(self.a, "media", False)["lease"]
        self.routes.renew(lease)
        self.routes.configure(self.a, "media", "web", 8000, True, 1000, 20)
        with self.assertRaises(WebhookNotFound):
            self.routes.renew(lease)
        self.routes.finish(lease, "cancelled")
        public_lease = self.routes.admit(self.a, "media", True)["lease"]
        self.controller.coordinator._update("switching", self.a, None)
        with self.assertRaises(WebhookNotFound):
            self.routes.renew(public_lease)
        self.routes.finish(public_lease, "cancelled")
        self.controller.coordinator._update("active", self.b, "b"*32)
        with self.assertRaises(WebhookInactive):
            self.routes.admit(self.a, "media", True)
        lease = self.routes.admit(self.b, "media", True)["lease"]
        self.routes.remove(self.b, "media")
        with self.assertRaises(WebhookNotFound):
            self.routes.renew(lease)
        self.routes.finish(lease, "cancelled")

    def test_validation_and_shared_lease_drain(self):
        for row in [("bad/name", "web", 8000, False, 1000, 20),
                    ("ok", "evil", 8000, False, 1000, 20),
                    ("ok", "web", 8000, 1, 1000, 20),
                    ("ok", "web", 8000, False, 0, 20)]:
            with self.assertRaises(WebhookInvalid):
                self.routes.configure(self.a, *row)
        self.routes.configure(self.a, "media", "web", 8000, True, 1000, 20)
        lease = self.routes.admit(self.a, "media", True)["lease"]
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
                return {"lease": str(uuid4()), "host": "10.20.30.40", "port": 8000,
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
                     "Connection":"x-remove", "X-Remove":"secret"})
        self.assertEqual(response.status_code, 206)
        self.assertEqual(response.content, b"abcdef")
        self.assertEqual(response.headers["content-range"], "bytes 0-5/12")
        upstream = self.captured[0]
        self.assertEqual(upstream.url.raw_path, (BASE+"/video?start=1").encode())
        self.assertEqual(upstream.content, b"media")
        self.assertEqual(upstream.headers["authorization"], "Bearer sample")
        self.assertEqual(upstream.headers["host"], HOST)
        self.assertNotIn("cookie", upstream.headers)
        self.assertNotIn("x-remove", upstream.headers)
        self.assertIn("Path="+BASE+"/", response.headers["set-cookie"])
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
        self.assertEqual(self.captured[0].url.path, path)
        self.assertTrue(self.calls[0][1]["public"])
        self.assertEqual(self.calls[0][1]["project_id"], PROJECT)

    def test_path_confusion_rejected(self):
        for path in (BASE+"/../admin", BASE+"/%2e%2e/admin", BASE+"/%2fadmin",
                     BASE+"/%252e%252e", BASE+"//other", "/mcp", BASE+"/%00"):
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
    def test_configuration_csrf_and_literal_controller_contract(self):
        from devstack.api.http import create_app
        calls = []
        def transport(op, **fields):
            calls.append((op, fields))
            return {"routes": [], "active": False} if op == "application_routes" else fields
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
