"""MCP/Web parity and the bounded controller-to-root HTTPS handoff."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from devstack import mcp_management as manage
from devstack.api.http import create_app
from devstack.control.daemon import Controller
from devstack.control.ingress import WebhookInvalid, WebhookNotFound
from devstack.ipc.protocol import ProtocolError
from devstack.mcp_reads import MCPReadClient, MCPReadError
from devstack.projects.workspaces import WorkspaceStore
from devstack.storage.database import Database

STATE = {"phase": "new", "private_apps": True, "public_apps": False,
         "private_apps_url": "https://node.example.ts.net:10000",
         "public_apps_url": None}


class Backend:
    def validate_application_port(self, identifier, service, port):
        if (service, port) != ("web", 8000):
            raise WebhookInvalid("not declared")


class HTTPSMCP(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.directory = self.root / "control"
        self.directory.mkdir(mode=0o750)
        self.marker = self.directory / manage.APPLICATION_MARKER
        self.result = self.root / "result.json"
        for key, value in (("APPLICATION_RESULT_FILE", self.result),
                           ("RESULT_FILE", self.root / "web-result.json"),
                           ("APPLICATION_REQUEST_DIR", self.directory),
                           ("REQUEST_FILE", self.root / "legacy-marker")):
            self.enterContext(patch.object(manage, key, value))
        self.net = self.enterContext(patch("devstack.networking.summary", return_value=STATE.copy()))
        self.controller = Controller(Database(self.root / "state" / "control.db"),
                                     WorkspaceStore(self.root / "projects"), Backend(),
                                     application_request_dir=self.directory)
        self.a = self.controller.provisioner.create_empty("fita", "Fita").id
        self.b = self.controller.provisioner.create_empty("other", "Other").id
        self.controller.coordinator._update("active", self.a, "a" * 32)
        self.reader = MCPReadClient(transport=self.transport)

    def transport(self, op, **fields):
        return self.controller.handle({"op": op, **fields})

    def test_routes_share_controller_and_validate(self):
        self.assertEqual(self.reader.https_routes(self.a)["routes"], [])
        created = self.reader.https_route_upsert(self.a, "api", "web", 8000, False, 4096, 30)
        self.assertFalse(created["route"]["public"])
        listed = self.reader.https_routes(self.a)
        self.assertTrue(listed["active"])
        self.assertEqual(listed["routes"][0]["path"], "/fita/api/")
        self.reader.https_route_upsert(self.a, "api", "web", 8000, True, 2048, 40)
        self.assertEqual(self.controller.application_routes.list(self.a)["routes"][0]["body_limit"], 2048)
        self.assertTrue(self.controller.application_routes.list(self.a)["routes"][0]["public"])
        self.assertEqual(self.reader.https_routes(self.b)["routes"], [])
        with self.assertRaises(WebhookNotFound):
            self.reader.https_route_remove(self.b, "api")
        with self.assertRaises(WebhookInvalid):
            self.reader.https_route_upsert(self.a, "api", "web", 9000, False, 4096, 30)
        for args in (("bad/path", "web", 8000, False, 4096, 30),
                     ("api", "web", True, False, 4096, 30),
                     ("api", "web", 8000, 1, 4096, 30)):
            with self.assertRaises(MCPReadError):
                self.reader.https_route_upsert(self.a, *args)
        self.assertTrue(self.reader.https_route_remove(self.a, "api")["removed"])
        self.assertEqual(self.reader.https_routes(self.a)["routes"], [])

    def test_actual_client_payload_keeps_route_timeout_separate(self):
        def send_payload(socket, payload, *, timeout):
            self.assertEqual(timeout, 30)
            return self.controller.handle(payload)
        with patch("devstack.mcp_reads.send_payload", side_effect=send_payload):
            reader = MCPReadClient()
            reader.https_route_upsert(self.a, "api", "web", 8000, False, 4096, 900)
            self.assertEqual(reader.https_routes(self.a)["routes"][0]["timeout"], 900)
        app = create_app({"TESTING": True,
                          "WEB_DIAGNOSTICS_PATH": str(self.root / "web.sqlite3"),
                          "WEB_DIAGNOSTICS_FALLBACK_PATH": str(self.root / "fallback.sqlite3")})
        web = app.test_client()
        with web.session_transaction() as sess:
            sess["_csrf"] = "test-only-csrf"
        with patch("devstack.api.http.send_payload", side_effect=send_payload):
            response = web.put(f"/api/v2/projects/{self.a}/https-routes/api",
                               json={"service": "web", "port": 8000, "public": False,
                                     "body_limit": 4096, "timeout": 1200},
                               headers={"X-CSRF-Token": "test-only-csrf"})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json["timeout"], 1200)

    def test_all_four_verbs_and_receipt(self):
        for transport in ("private", "public"):
            for enabled in (True, False):
                request = self.reader.https_ingress_request(transport, enabled)["request"]
                self.assertEqual(self.marker.stat().st_mode & 0o777, 0o600)
                self.assertEqual(self.reader.https_ingress_status()["ingress"]["pending_request"],
                                 {k: request[k] for k in ("action", "request_id")})
                with self.assertRaisesRegex(MCPReadError, "request_pending"):
                    self.reader.https_ingress_request(transport, not enabled)
                with patch.object(manage, "apply_action") as apply, patch.object(
                        manage.pwd, "getpwnam") as account:
                    account.return_value.pw_uid = os.getuid()
                    manage.apply_pending()
                    apply.assert_called_once_with(request["action"])
                status = self.reader.https_ingress_status()["ingress"]
                self.assertFalse(status["request_pending"])
                self.assertEqual(status["last_request"]["request_id"], request["request_id"])
                self.assertEqual(status["last_request"]["status"], "succeeded")
                self.assertFalse(self.marker.exists())
        self.assertIn("PathExists=/run/devstack-control/https-ingress-action",
                      manage.UNIT_FILES["devstack-mcp-apply.path"])

    def test_failed_action_and_unknown_network(self):
        request = self.reader.https_ingress_request("public", True)["request"]
        with patch("devstack.networking.update_preferences", return_value="awaiting_tailscale"):
            with self.assertRaisesRegex(manage.MCPManagementError, "awaiting_tailscale"):
                manage.apply_application_pending(self.directory, os.getuid())
        status = self.reader.https_ingress_status()["ingress"]
        self.assertEqual(status["last_request"]["request_id"], request["request_id"])
        self.assertEqual(status["last_request"]["status"], "failed")
        self.assertEqual(status["last_request"]["code"], "awaiting_tailscale")
        self.assertFalse(status["request_pending"])
        self.net.return_value = {"phase": "unknown"}
        with patch("devstack.networking.read_preferences", return_value={"public_apps": True}):
            status = self.reader.https_ingress_status()["ingress"]
            self.assertTrue(status["public_apps_enabled"])
            self.assertIsNone(status["public_apps_url"])

    def test_root_does_not_accept_arbitrary_actions_or_files(self):
        for action in ("enable", "disable_webhooks", "systemctl", None):
            with self.assertRaises(manage.MCPManagementError):
                manage.queue_application_action(action, self.directory)
        with self.assertRaises(MCPReadError):
            self.reader.https_ingress_request("mcp", True)
        with self.assertRaises(ProtocolError):
            self.transport("application_ingress_request", action="enable_public_apps", command="sh")
        with patch.object(manage, "apply_action") as apply:
            for payload, mode in (
                ({"request_id": "a"*32, "action": "disable"}, 0o600),
                ({"request_id": "a"*32, "action": "enable_public_apps", "command": "sh"}, 0o600),
                ({"request_id": "a"*32, "action": "enable_public_apps"}, 0o644),
            ):
                self.marker.write_text(json.dumps(payload))
                self.marker.chmod(mode)
                with self.assertRaises(manage.MCPManagementError):
                    manage.apply_application_pending(self.directory, os.getuid())
                self.assertFalse(self.marker.exists())
            target = self.root / "do-not-touch"
            target.write_text("unchanged")
            self.marker.symlink_to(target)
            with self.assertRaises(manage.MCPManagementError):
                manage.apply_application_pending(self.directory, os.getuid())
            self.assertEqual(target.read_text(), "unchanged")
            self.directory.chmod(0o777)
            with self.assertRaises(MCPReadError):
                self.reader.https_ingress_request("public", True)
            apply.assert_not_called()

    def test_web_and_mcp_share_pending_request_and_csrf(self):
        app = create_app({"TESTING": True,
                          "WEB_DIAGNOSTICS_PATH": str(self.root / "web.sqlite3"),
                          "WEB_DIAGNOSTICS_FALLBACK_PATH": str(self.root / "fallback.sqlite3")},
                         transport=self.transport)
        web = app.test_client()
        with web.session_transaction() as sess:
            sess["_csrf"] = "test-only-csrf"
        url = "/api/v2/devstack/mcp/enable_public_apps"
        self.assertEqual(web.post(url, json={}).status_code, 403)
        with patch("devstack.api.http.request_mcp_action") as legacy:
            response = web.post(url, json={}, headers={"X-CSRF-Token": "test-only-csrf"})
            self.assertEqual(response.status_code, 202)
            status = self.reader.https_ingress_status()["ingress"]
            self.assertEqual(response.json["request_id"], status["pending_request"]["request_id"])
            with self.assertRaisesRegex(MCPReadError, "request_pending"):
                self.reader.https_ingress_request("public", False)
            legacy.assert_not_called()


if __name__ == "__main__":
    unittest.main()
