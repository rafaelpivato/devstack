"""Exercise deployed gateway module entrypoints, not only imported ASGI factories.

The public service starts with python -m devstack.public_app. Its __main__
module must use the same rejection type as the imported application proxy.
Capture uvicorn.run's actual app so the tests also work without TCP sockets.
"""
import json
import os
import runpy
import sys
import unittest
import warnings
from unittest.mock import patch

import httpx

HOST = "node.example.ts.net"
URL = f"https://{HOST}"


def deployed_app(module):
    with patch("uvicorn.run") as run, patch.object(sys, "argv", [module]), patch.dict(
            os.environ, {"DEVSTACK_MCP_PUBLIC_HOST": HOST,
                         "DEVSTACK_PUBLIC_APPLICATIONS": "1",
                         "DEVSTACK_PUBLIC_MCP": "1",
                         "DEVSTACK_PUBLIC_WEBHOOKS": "1"}), warnings.catch_warnings():
        # Other tests may have imported the same module. Deliberately execute
        # it again as __main__, like the systemd -m entrypoint, not its import.
        warnings.filterwarnings("ignore", category=RuntimeWarning,
                                message=r".*found in sys.modules after import.*")
        runpy.run_module(module, run_name="__main__", alter_sys=True)
    run.assert_called_once()
    return run.call_args.args[0]


class DeployedGatewayRejections(unittest.IsolatedAsyncioTestCase):
    async def reject(self, app, public, code, expected):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=URL) as client:
            # Exercise the real ingress_call serialization and error decoding.
            # Only the Unix socket bytes are mocked, not IngressRejected.
            with patch("socket.socket") as sock:
                conn = sock.return_value.__enter__.return_value
                conn.makefile.return_value.__enter__.return_value.readline.return_value = (
                    json.dumps({"ok": False, "error": code}).encode() + b"\n")
                result = await client.get("/smoke/hidden/health")
                sent = conn.sendall.call_args.args[0]
                self.assertEqual(json.loads(sent), {
                    "op": "application_admit", "project_slug": "smoke",
                    "route": "hidden", "public": public,
                })
                conn.sendall.assert_called_once()
        self.assertEqual(result.status_code, expected)
        self.assertEqual(result.content, b"")

    async def test_public_entrypoint_rejections(self):
        app = deployed_app("devstack.public_app")
        for code, expected in (("WebhookNotFound", 404), ("WebhookInactive", 503),
                               ("ProjectNotFound", 404), ("WebhookBusy", 503)):
            with self.subTest(code=code):
                await self.reject(app, True, code, expected)

    async def test_private_entrypoint_rejections(self):
        app = deployed_app("devstack.application_proxy")
        for code, expected in (("WebhookNotFound", 404), ("WebhookInactive", 503),
                               ("ProjectNotFound", 404), ("WebhookBusy", 503)):
            with self.subTest(code=code):
                await self.reject(app, False, code, expected)


if __name__ == "__main__":
    unittest.main()
