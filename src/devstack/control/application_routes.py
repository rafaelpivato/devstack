"""Controller-owned application ingress registrations and generation leases."""
from ipaddress import ip_address
import time
from uuid import uuid4

from devstack.domain.models import project_id
from devstack.application_paths import application_slug
from .ingress import _ROUTE, _SERVICE, WebhookInvalid, WebhookInactive, WebhookNotFound


class ApplicationRoutes:
    def __init__(self, ingress, diagnostics):
        self.ingress = ingress
        self.coordinator = ingress.coordinator
        self.registry = ingress.registry
        self.database = ingress.database
        self.backend = ingress.backend
        self.diagnostics = diagnostics

    def _event(self, code, level="info"):
        try:
            self.diagnostics.record("controller", "application-ingress-" + code, level)
        except Exception:
            pass  # Diagnostics must never grant/deny admission.

    def list(self, identifier):
        entry = self.registry.get(project_id(identifier))
        state = self.coordinator.status()
        active = state["phase"] == "active" and state["project_id"] == identifier
        with self.database.transaction() as con:
            rows = con.execute(
                "SELECT route,service,port,public,body_limit,timeout FROM application_routes "
                "WHERE project_id=? ORDER BY route", (identifier,)).fetchall()
        return {"active": active, "project_slug": entry.slug, "routes": [
            {**dict(row), "public": bool(row["public"])} for row in rows]}

    def configure(self, identifier, route, service, port, public, body_limit, timeout):
        project_id(identifier)
        if (not isinstance(route, str) or not _ROUTE.fullmatch(route)
                or not isinstance(service, str) or not _SERVICE.fullmatch(service)
                or type(port) is not int or not 1 <= port <= 65535
                or type(public) is not bool
                or type(body_limit) is not int or not 1 <= body_limit <= 2 * 1024**3
                or type(timeout) is not int or not 5 <= timeout <= 3600):
            raise WebhookInvalid("Invalid application route settings")
        with self.coordinator.locked():
            entry = self.registry.get(identifier)
            try:
                application_slug(entry.slug)
            except ValueError as exc:
                raise WebhookInvalid(str(exc)) from exc
            self.backend.validate_application_port(identifier, service, port)
            with self.database.transaction(write=True) as con:
                count = con.execute(
                    "SELECT COUNT(*) FROM application_routes WHERE project_id=? AND route<>?",
                    (identifier, route)).fetchone()[0]
                if count >= 30:
                    raise WebhookInvalid("Maximum 30 application routes per project")
                con.execute(
                    "INSERT INTO application_routes(project_id,route,service,port,public,"
                    "body_limit,timeout,revision) VALUES(?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(project_id,route) DO UPDATE SET service=excluded.service,"
                    "port=excluded.port,public=excluded.public,body_limit=excluded.body_limit,"
                    "timeout=excluded.timeout,revision=excluded.revision",
                    (identifier, route, service, port, public, body_limit, timeout, uuid4().hex))
        self._event("configured")
        return {"route": route, "service": service, "port": port, "public": public,
                "body_limit": body_limit, "timeout": timeout}

    def remove(self, identifier, route):
        project_id(identifier)
        if not isinstance(route, str) or not _ROUTE.fullmatch(route):
            raise WebhookNotFound("Unknown application route")
        with self.coordinator.locked():
            self.registry.get(identifier)
            with self.database.transaction(write=True) as con:
                if con.execute("DELETE FROM application_routes WHERE project_id=? AND route=?",
                               (identifier, route)).rowcount != 1:
                    raise WebhookNotFound("Unknown application route")
        self._event("revoked")

    def admit(self, project_slug, route, public):
        try:
            return self._admit(project_slug, route, public)
        except Exception as exc:
            reason = ("inactive" if isinstance(exc, WebhookInactive) else
                      "not-found" if isinstance(exc, WebhookNotFound) else
                      "target-rejected")
            self._event(reason, "warning")
            raise

    def _admit(self, project_slug, route, public):
        try:
            application_slug(project_slug)
        except ValueError as exc:
            raise WebhookNotFound("Unknown application project") from exc
        if not isinstance(route, str) or not _ROUTE.fullmatch(route) or type(public) is not bool:
            raise WebhookNotFound("Unknown application route")
        with self.coordinator.locked():
            identifier = self.registry.get_by_slug(project_slug).id
            state = self.coordinator.status()
            if state["phase"] != "active" or state["project_id"] != identifier or not state["generation"]:
                raise WebhookInactive("Inactive application project")
            with self.database.transaction() as con:
                row = con.execute("SELECT * FROM application_routes WHERE project_id=? AND route=?",
                                  (identifier, route)).fetchone()
                if row is None or (public and not row["public"]):
                    raise WebhookNotFound("Unknown application route")
                if con.execute("SELECT 1 FROM source_sync_pending LIMIT 1").fetchone():
                    raise WebhookInactive("Pending source recovery")
                if con.execute("SELECT 1 FROM jobs WHERE project_id=? AND kind='compose' "
                               "AND status IN ('queued','running','cancelling') LIMIT 1",
                               (identifier,)).fetchone():
                    raise WebhookInactive("Compose maintenance in progress")
            host = self.backend.application_target(identifier, state["generation"],
                                                   row["service"], row["port"])
            addr = ip_address(host)
            if (addr.version != 4 or not addr.is_private or addr.is_loopback
                    or addr.is_link_local or addr.is_unspecified):
                raise WebhookInvalid("Unsafe application target")
            lease = str(uuid4())
            with self.database.transaction(write=True) as con:
                con.execute("INSERT INTO webhook_leases VALUES(?,?,?,?)",
                            (lease, identifier, state["generation"], time.time_ns()))
                con.execute("INSERT INTO application_route_leases VALUES(?,?,?,?)",
                            (lease, route, row["revision"], int(public)))
        self._event("admitted")
        return {"lease": lease, "project_id": identifier, "host": host, "port": row["port"],
                "body_limit": row["body_limit"], "timeout": row["timeout"]}

    def renew(self, lease):
        # No coordinator flock: switches hold it while draining. Revocation
        # stops long-running streams; the worker closes upstream BEFORE release.
        with self.database.transaction(write=True) as con:
            row = con.execute("""
                SELECT l.id FROM webhook_leases l
                JOIN application_route_leases a ON a.lease=l.id
                JOIN application_routes r ON r.project_id=l.project_id
                  AND r.route=a.route AND r.revision=a.revision
                JOIN runtime_state s ON s.project_id=l.project_id
                  AND s.generation=l.generation AND s.phase='active'
                WHERE l.id=? AND (a.public=0 OR r.public=1)
                """, (lease,)).fetchone()
            if row is None:
                raise WebhookNotFound("Application lease revoked")
            con.execute("UPDATE webhook_leases SET started_ns=? WHERE id=?",
                        (time.time_ns(), lease))

    def finish(self, lease, outcome):
        if outcome not in ("completed", "failed", "cancelled"):
            raise WebhookInvalid("Invalid ingress outcome")
        self.ingress.finish_delivery(lease)
        self._event(outcome, "warning" if outcome == "failed" else "info")
