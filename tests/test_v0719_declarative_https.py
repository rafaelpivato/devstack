"""Declarative HTTPS routes use the existing import and three-way sync contract."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from devstack.adapters.github import GitHubCheckout
from devstack.control.daemon import Controller
from devstack.control.ingress import WebhookInactive, WebhookNotFound
from devstack.projects.manifest import ManifestError, _project
from devstack.projects.source_sync import SourceReviewInvalid, SourceSyncConflict
from devstack.projects.workspaces import WorkspaceStore
from devstack.storage.database import Database

URL = "https://github.com/example/fita"
APP = '[[applications]]\nname="Web"\nservice="web"\nport=8000\n'
ROUTE = '[[https_routes]]\nname="api"\nservice="web"\nport=8000\n'
PUBLIC = ROUTE + 'public=true\nbody_limit=1024\ntimeout=20\n'


class FixtureGitHub:
    def __init__(self, manifest=APP + PUBLIC):
        self.manifest = manifest

    def clone_and_resolve(self, url, destination):
        destination.mkdir()
        config = destination / ".devstack"
        config.mkdir()
        (config / "project.toml").write_text(self.manifest)
        (config / "compose.yaml").write_text(
            'services:\n  web:\n    image: python:3.12\n    expose: [8000, 8001, 8002]\n')
        return GitHubCheckout(url, "fita", "main", "", destination)


class Backend:
    def owned(self):
        return []

    def validate_application_port(self, identifier, service, port):
        if service != "web" or port not in (8000, 8001, 8002):
            raise ValueError("Undeclared port")

    def application_target(self, identifier, generation, service, port):
        self.validate_application_port(identifier, service, port)
        return "10.20.30.40"


class DeclarativeHTTPS(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db = Database(self.root / "state" / "control.db")
        self.workspaces = WorkspaceStore(self.root / "projects")
        self.ctl = Controller(self.db, self.workspaces, Backend())
        self.ctl.coordinator.reconcile()
        self.ctl.provisioner.github = FixtureGitHub()

    def project(self, slug="fita"):
        return self.ctl.provisioner.import_github(URL, slug, slug.title())

    def source(self, project):
        return self.ctl.provisioner.source_directory(project.id) / "project.toml"

    def routes(self, project):
        return self.ctl.application_routes.list(project.id)["routes"]

    def review(self, project):
        return self.ctl.source_review.review(project.id)

    def apply(self, project, selected, overwrites=()):
        return self.ctl.source_review.apply(
            project.id, self.review(project)["revision"], list(selected), list(overwrites))

    def test_import_routes_atomically_and_without_activation(self):
        self.ctl.provisioner.github = FixtureGitHub(
            APP + PUBLIC + ROUTE.replace('name="api"', 'name="mcp"'))
        a, b = self.project(), self.project("other")
        expected = [
            {"route": "api", "service": "web", "port": 8000,
             "public": True, "body_limit": 1024, "timeout": 20},
            {"route": "mcp", "service": "web", "port": 8000,
             "public": False, "body_limit": 256*1024**2, "timeout": 300},
        ]
        self.assertEqual(self.routes(a), expected)
        self.assertEqual(self.routes(b), expected)
        self.assertEqual(self.ctl.coordinator.status()["phase"], "inactive")
        self.assertEqual(self.review(a)["changes"], [])
        self.assertEqual(self.review(b)["changes"], [])
        reopened = Controller(Database(self.db.path), self.workspaces, Backend())
        self.assertEqual(reopened.application_routes.list(a.id)["routes"], expected)
        with self.assertRaises(WebhookInactive):
            self.ctl.application_routes.admit("fita", "api", True)
        self.ctl.coordinator._update("active", a.id, "a"*32)
        with self.assertRaises(WebhookNotFound):
            self.ctl.application_routes.admit("fita", "mcp", True)
        admitted = self.ctl.application_routes.admit("fita", "api", True)
        self.assertEqual(admitted["project_id"], a.id)
        self.ctl.application_routes.finish(admitted["lease"], "completed")
        self.ctl.application_routes.remove(a.id, "api")
        self.assertEqual(self.routes(b), expected)

    def test_bad_manifest_and_reserved_slug_do_not_publish(self):
        for invalid in (ROUTE + 'host="127.0.0.1"\n', ROUTE + 'public=1\n',
                        ROUTE.replace("8000", "true"), ROUTE + "timeout=0\n",
                        ROUTE + "body_limit=2147483649\n", ROUTE + ROUTE,
                        ROUTE.replace('"api"', '"bad/path"'),
                        ROUTE.replace('service="web"\n', ''),
                        'https_routes="not a list"\n',
                        ''.join(ROUTE.replace('"api"', f'"r{i}"') for i in range(31))):
            with self.subTest(invalid=invalid), self.assertRaises(ManifestError):
                self.ctl.provisioner.github = FixtureGitHub(invalid)
                self.project()
        self.ctl.provisioner.github = FixtureGitHub()
        with self.assertRaises(ManifestError):
            self.project("oauth")
        self.assertEqual(self.ctl.registry.list(), ())
        self.assertFalse(list(self.workspaces.base.glob(".pending-*")))
        with self.db.transaction() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM application_routes").fetchone()[0], 0)

    def test_routes_only_manifest_and_legacy_manifest(self):
        self.assertEqual(_project(APP.encode())[1], ())
        self.assertEqual(_project(ROUTE.encode())[0], ())
        self.ctl.provisioner.github = FixtureGitHub(ROUTE)
        p = self.project()
        self.assertEqual(self.ctl.configuration.settings(p.id)["applications"], [])
        self.assertEqual(self.routes(p)[0]["route"], "api")

    def test_pending_import_recovery_and_cleanup_include_routes(self):
        with patch.object(self.ctl.registry, "finalize_import", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.project()
        pending = self.ctl.registry.pending_imports()
        self.assertEqual(len(pending), 1)
        self.assertEqual(self.ctl.registry.list(), ())
        self.assertEqual(self.ctl.provisioner.recover_published_imports(), (pending[0].id,))
        self.assertTrue(self.routes(pending[0])[0]["public"])

        with patch.object(self.workspaces, "publish", side_effect=RuntimeError("before publish")):
            with self.assertRaises(RuntimeError):
                self.project("aborted")
        self.assertEqual(self.ctl.registry.list(), pending)
        with self.db.transaction() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM application_routes").fetchone()[0], 1)

    def test_source_sync_preserves_other_fields_and_project_scope(self):
        a, b = self.project(), self.project("other")
        updated_app = APP.replace("8000", "8001")
        updated_route = PUBLIC.replace("8000", "8002").replace("public=true", "public=false")
        self.source(a).write_text(updated_app + updated_route)
        changes = {row["id"]: row for row in self.review(a)["changes"]}
        self.assertEqual(set(changes), {"application:Web", "https_route:api"})
        self.assertEqual(changes["https_route:api"]["port"], 8002)
        self.assertFalse(changes["https_route:api"]["public"])
        self.assertFalse(changes["https_route:api"]["locally_modified"])
        self.apply(a, ["application:Web"])
        self.assertTrue(self.routes(a)[0]["public"])
        baseline = self.workspaces.path(a.id) / "baseline" / "project.toml"
        apps, routes = _project(baseline.read_bytes())
        self.assertEqual(apps[0].port, 8001)
        self.assertEqual(routes[0].port, 8000)
        self.assertEqual({row["id"] for row in self.review(a)["changes"]}, {"https_route:api"})
        self.apply(a, ["https_route:api"])
        self.assertEqual(self.routes(a)[0]["port"], 8002)
        self.assertFalse(self.routes(a)[0]["public"])
        self.assertEqual(self.review(a)["changes"], [])
        self.assertTrue(self.routes(b)[0]["public"])
        self.assertEqual(self.review(b)["changes"], [])
        for folder in ("baseline", "managed"):
            apps, routes = _project((self.workspaces.path(a.id) / folder / "project.toml").read_bytes())
            self.assertEqual((apps[0].port, routes[0].port), (8001, 8002))

    def test_local_override_and_stale_review_use_existing_confirmation(self):
        a = self.project()
        self.source(a).write_text(APP + PUBLIC.replace("8000", "8002"))
        before = self.review(a)["revision"]
        self.ctl.application_routes.configure(a.id, "api", "web", 8001, False, 2048, 30)
        self.ctl.application_routes.configure(a.id, "local", "web", 8000, False, 1024, 20)
        with self.assertRaises(SourceSyncConflict):
            self.ctl.source_review.apply(a.id, before, ["https_route:api"], [])
        self.assertTrue(self.review(a)["changes"][0]["locally_modified"])
        with self.assertRaises(SourceSyncConflict):
            self.apply(a, ["https_route:api"])
        self.apply(a, ["https_route:api"], ["https_route:api"])
        self.assertEqual([row["route"] for row in self.routes(a)], ["api", "local"])
        self.assertEqual(self.routes(a)[0]["port"], 8002)
        self.assertEqual(self.review(a)["changes"], [])
        self.source(a).write_text(APP)
        change = self.review(a)["changes"][0]
        self.assertEqual(change["action"], "removed_upstream")
        self.assertFalse(change["selectable"])
        with self.assertRaises(SourceReviewInvalid):
            self.apply(a, ["https_route:api"])
        self.assertEqual(len(self.routes(a)), 2)

    def test_existing_project_can_add_route_via_source_review_and_recover(self):
        self.ctl.provisioner.github = FixtureGitHub(APP)
        p = self.project()
        self.source(p).write_text(APP + PUBLIC)
        rev = self.review(p)["revision"]
        with patch.object(self.ctl.source_review, "_publish", side_effect=OSError("crash")):
            with self.assertRaises(OSError):
                self.ctl.source_review.apply(p.id, rev, ["https_route:api"], [])
        self.assertTrue(self.routes(p)[0]["public"])
        with self.assertRaises(SourceSyncConflict):
            self.ctl.handle({"op": "projects"})
        self.ctl.handle({"op": "reconcile"})
        self.assertEqual(self.review(p)["changes"], [])

    def test_undeclared_port_cannot_be_admitted_after_import(self):
        self.ctl.provisioner.github = FixtureGitHub(PUBLIC.replace("8000", "9999"))
        p = self.project()
        self.ctl.coordinator._update("active", p.id, "a"*32)
        with self.assertRaisesRegex(ValueError, "Undeclared port"):
            self.ctl.application_routes.admit("fita", "api", True)
        with self.db.transaction() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM webhook_leases").fetchone()[0], 0)

    def test_source_apply_cannot_exceed_route_limit(self):
        self.ctl.provisioner.github = FixtureGitHub(APP)
        p = self.project()
        for i in range(30):
            self.ctl.application_routes.configure(p.id, f"local{i}", "web", 8000, False, 1024, 20)
        self.source(p).write_text(APP + PUBLIC)
        with self.assertRaises(ManifestError):
            self.apply(p, ["https_route:api"])
        self.assertEqual(len(self.routes(p)), 30)
        self.assertNotIn("https_routes", (self.workspaces.path(p.id) / "baseline" / "project.toml").read_text())
        with self.db.transaction() as con:
            self.assertIsNone(con.execute("SELECT 1 FROM source_sync_pending").fetchone())

    def test_reserved_project_cannot_acquire_route_via_source_review(self):
        self.ctl.provisioner.github = FixtureGitHub(APP)
        p = self.project("oauth")
        self.source(p).write_text(APP + PUBLIC)
        with self.assertRaises(SourceReviewInvalid):
            self.apply(p, ["https_route:api"])
        self.assertEqual(self.routes(p), [])
