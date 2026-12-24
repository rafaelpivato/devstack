"""Real Docker CI: synthetic authenticated media transport across A/B switching.

No Tailscale credentials, ports exposed to the host, or external MCP client.
The release's real host acceptance is intentionally separate.
"""
import asyncio
import json
from pathlib import Path
import tempfile
import threading
from unittest.mock import patch

import httpx
from starlette.applications import Starlette
from devstack.application_proxy import routes
from devstack.control.daemon import Controller
from devstack.control.ingress_ipc import IngressControlServer
from devstack.projects.workspaces import WorkspaceStore
from devstack.public_app import ingress_call
from devstack.storage.database import Database

HOST = "node.example.ts.net"
APP = """
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
class Handler(BaseHTTPRequestHandler):
 def do_GET(self):
  if self.path == '/health':
   return self.reply(200, b'ok')
  if self.path != '/video' or self.headers.get('X-Forwarded-Prefix') not in ('/alpha/media','/beta/media') or self.headers.get('Authorization') != 'Bearer synthetic':
   return self.reply(401, b'')
  if self.headers.get('Range') != 'bytes=0-5':
   return self.reply(400, b'')
  return self.reply(206, b'abcdef', 'bytes 0-5/12')
 def do_POST(self):
  if self.path != '/video' or self.headers.get('X-Forwarded-Prefix') not in ('/alpha/media','/beta/media') or self.headers.get('Authorization') != 'Bearer synthetic':
   return self.reply(401, b'')
  size = int(self.headers['Content-Length'])
  return self.reply(200, self.rfile.read(size))
 def reply(self, code, content, content_range=None):
  self.send_response(code)
  self.send_header('Content-Type','application/octet-stream')
  self.send_header('Content-Length',str(len(content)))
  if content_range: self.send_header('Content-Range',content_range)
  self.end_headers()
  self.wfile.write(content)
ThreadingHTTPServer(('0.0.0.0',8000), Handler).serve_forever()
"""


def main():
    with tempfile.TemporaryDirectory() as location:
        root = Path(location)
        workspaces = WorkspaceStore(root/"workspaces")
        ctl = Controller(Database(root/"state"/"control.db"), workspaces)
        a = ctl.provisioner.create_empty("alpha", "Alpha")
        b = ctl.provisioner.create_empty("beta", "Beta")
        for p in (a,b):
            compose = workspaces.path(p.id)/"managed"/"compose.yaml"
            # JSON is also valid YAML; keep the synthetic server self-contained.
            compose.write_text(json.dumps({"services":{"web":{
                "image":"python:3.12-alpine", "command":["python","-c",APP],
                "expose":["8000"], "healthcheck":{
                    "test":["CMD","python","-c","import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health')"],
                    "interval":"1s","timeout":"3s","retries":15
                }}}}))
            ctl.application_routes.configure(p.id,"media","web",8000,p.id==b.id,2*1024*1024,60)
        socket_path = root/"ingress.sock"
        with IngressControlServer(socket_path,ctl.ingress,group="",application_routes=ctl.application_routes) as server:
            thread=threading.Thread(target=server.serve_forever,daemon=True)
            thread.start()

            async def request(project, public, method="GET", **kwargs):
                app=Starlette(routes=routes(HOST,public,ingress_call))
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="https://"+HOST) as client:
                    return await client.request(method,f"/{project}/media/video",**kwargs)

            with patch("devstack.public_app.INGRESS_SOCKET", str(socket_path)):
                try:
                    ctl.coordinator.reconcile()
                    ctl.coordinator.activate(a.id)
                    headers={"Authorization":"Bearer synthetic","Range":"bytes=0-5"}
                    # Disambiguate controller admission vs actual proxy transport.
                    # The fixture contains no credentials other than the synthetic token.
                    admitted = ctl.application_routes.admit(a.slug, "media", False)
                    ctl.application_routes.finish(admitted["lease"], "completed")
                    admitted = ingress_call("application_admit", project_slug=a.slug, route="media", public=False)
                    ingress_call("application_finish",lease=admitted["lease"],outcome="completed")
                    response=asyncio.run(request(a.slug,False,headers=headers))
                    assert response.status_code==206, (response.status_code, ctl.diagnostics.snapshot(5))
                    assert response.content == b"abcdef" and response.headers["content-range"]=="bytes 0-5/12"
                    assert asyncio.run(request(a.slug,True,headers=headers)).status_code==404
                    media=b"x"*1024*1024
                    async def source():
                        for start in range(0,len(media),65536):
                            yield media[start:start+65536]
                    uploaded=asyncio.run(request(a.slug,False,"POST",headers={"Authorization":"Bearer synthetic",
                        "Content-Length":str(len(media))},content=source()))
                    assert uploaded.status_code==200 and uploaded.content==media
                    ctl.coordinator.switch(b.id)
                    assert asyncio.run(request(a.slug,False,headers=headers)).status_code==404
                    assert asyncio.run(request(b.slug,True,headers=headers)).status_code==206
                    ctl.coordinator.switch(a.id)
                    assert asyncio.run(request(a.slug,False,headers=headers)).status_code==206
                    ctl.application_routes.remove(a.id,"media")
                    assert asyncio.run(request(a.slug,False,headers=headers)).status_code==404
                finally:
                    server.shutdown()
                    thread.join(timeout=5)
                    if ctl.coordinator.status()["phase"]=="active":
                        ctl.coordinator.deactivate()
                    elif ctl.coordinator.status()["phase"]!="inactive":
                        ctl.coordinator.reconcile()
    print("Real Docker authenticated application ingress A→B→A passed.")


if __name__ == "__main__":
    main()
