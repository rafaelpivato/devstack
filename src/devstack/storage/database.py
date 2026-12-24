"""SQLite state owned by the v0.5.2 controller, without legacy migration."""

from contextlib import contextmanager
from pathlib import Path
import sqlite3

SCHEMA_VERSION = 14
_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS schema_version (
           singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
           version INTEGER NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS projects (
           id TEXT PRIMARY KEY,
           slug TEXT NOT NULL UNIQUE,
           name TEXT NOT NULL,
           created_at INTEGER NOT NULL,
           status TEXT NOT NULL DEFAULT 'ready'
             CHECK(status IN ('ready','pending')))""",
    """CREATE TABLE IF NOT EXISTS repositories (
           id TEXT PRIMARY KEY,
           project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE RESTRICT,
           name TEXT NOT NULL,
           relative_path TEXT NOT NULL,
           clone_url TEXT NOT NULL,
           created_at INTEGER NOT NULL,
           UNIQUE(project_id, name),
           UNIQUE(project_id, relative_path))""",
    "CREATE INDEX IF NOT EXISTS repositories_by_project ON repositories(project_id)",
    """CREATE TABLE IF NOT EXISTS project_sources (
           project_id TEXT PRIMARY KEY REFERENCES projects(id) ON DELETE CASCADE,
           repository_id TEXT NOT NULL REFERENCES repositories(id),
           subdirectory TEXT NOT NULL,
           branch TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS applications (
           project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
           name TEXT NOT NULL,
           service TEXT NOT NULL,
           port INTEGER,
           url TEXT,
           PRIMARY KEY(project_id,name))""",
    """CREATE TABLE IF NOT EXISTS runtime_state (
           singleton INTEGER PRIMARY KEY CHECK(singleton=1),
           phase TEXT NOT NULL CHECK(phase IN
             ('inactive','activating','active','deactivating','switching','error')),
           project_id TEXT,
           generation TEXT,
           message TEXT NOT NULL DEFAULT '',
           updated_ns INTEGER NOT NULL,
           FOREIGN KEY(project_id) REFERENCES projects(id))""",
    """CREATE TABLE IF NOT EXISTS jobs (
           id TEXT PRIMARY KEY,
           project_id TEXT NOT NULL REFERENCES projects(id),
           generation TEXT NOT NULL,
           kind TEXT NOT NULL CHECK(kind IN ('task','compose','adhoc')),
           status TEXT NOT NULL CHECK(status IN
             ('queued','running','cancelling','succeeded','failed','cancelled')),
           action TEXT NOT NULL,
           cancel_policy TEXT NOT NULL DEFAULT 'project' CHECK(cancel_policy IN ('independent','project')),
           started_ns INTEGER NOT NULL,
           finished_ns INTEGER,
           exit_code INTEGER)""",
    """CREATE TABLE IF NOT EXISTS import_operations (
           id TEXT PRIMARY KEY,
           request_key TEXT NOT NULL UNIQUE,
           request_digest TEXT NOT NULL,
           url TEXT NOT NULL,
           slug TEXT NOT NULL,
           name TEXT NOT NULL,
           target_id TEXT NOT NULL UNIQUE,
           status TEXT NOT NULL CHECK(status IN
             ('queued','running','succeeded','failed')),
           project_id TEXT REFERENCES projects(id),
           error_code TEXT NOT NULL DEFAULT '',
           started_ns INTEGER NOT NULL,
           finished_ns INTEGER)""",
    """CREATE TABLE IF NOT EXISTS webhook_routes (
           project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
           route TEXT NOT NULL,
           service TEXT NOT NULL,
           port INTEGER NOT NULL CHECK(port BETWEEN 1 AND 65535),
           destination TEXT NOT NULL,
           PRIMARY KEY(project_id,route))""",
    """CREATE TABLE IF NOT EXISTS webhook_leases (
           id TEXT PRIMARY KEY,
           project_id TEXT NOT NULL REFERENCES projects(id),
           generation TEXT NOT NULL,
           started_ns INTEGER NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS application_routes (
           project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
           route TEXT NOT NULL, service TEXT NOT NULL,
           port INTEGER NOT NULL CHECK(port BETWEEN 1 AND 65535),
           public INTEGER NOT NULL CHECK(public IN (0,1)),
           body_limit INTEGER NOT NULL, timeout INTEGER NOT NULL,
           revision TEXT NOT NULL, PRIMARY KEY(project_id,route))""",
    """CREATE TABLE IF NOT EXISTS application_route_leases (
           lease TEXT PRIMARY KEY REFERENCES webhook_leases(id) ON DELETE CASCADE,
           route TEXT NOT NULL, revision TEXT NOT NULL,
           public INTEGER NOT NULL CHECK(public IN (0,1)))""",
    """CREATE TABLE IF NOT EXISTS repository_add_operations (
           id TEXT PRIMARY KEY,
           project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE RESTRICT,
           request_key TEXT NOT NULL,
           request_digest TEXT NOT NULL,
           repo_id TEXT NOT NULL UNIQUE,
           name TEXT NOT NULL,
           clone_url TEXT NOT NULL,
           branch TEXT NOT NULL,
           status TEXT NOT NULL CHECK(status IN
             ('queued','running','recovery','succeeded','failed')),
           error_code TEXT NOT NULL DEFAULT '',
           started_ns INTEGER NOT NULL,
           finished_ns INTEGER,
           UNIQUE(project_id,request_key))""",
    "CREATE INDEX IF NOT EXISTS pending_repository_adds ON repository_add_operations(project_id,name,status)",
    """CREATE TABLE IF NOT EXISTS repository_bulk_updates (
           id TEXT PRIMARY KEY,
           project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE RESTRICT,
           request_key TEXT NOT NULL,
           status TEXT NOT NULL CHECK(status IN
             ('queued','running','succeeded','partial','blocked','interrupted')),
           items_json TEXT NOT NULL,
           started_ns INTEGER NOT NULL,
           finished_ns INTEGER,
           UNIQUE(project_id,request_key))""",
    "CREATE INDEX IF NOT EXISTS bulk_updates_by_status ON repository_bulk_updates(status)",
    """CREATE TABLE IF NOT EXISTS source_sync_pending (
           project_id TEXT PRIMARY KEY REFERENCES projects(id) ON DELETE RESTRICT,
           payload TEXT NOT NULL,
           started_ns INTEGER NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS repository_sync (
           project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
           repository_id TEXT NOT NULL REFERENCES repositories(id) ON DELETE CASCADE,
           policy TEXT NOT NULL DEFAULT 'manual'
             CHECK(policy IN ('manual','check','update')),
           status TEXT NOT NULL DEFAULT 'idle'
             CHECK(status IN ('idle','running','checked','updated','unchanged',
                              'blocked','failed','interrupted')),
           error_code TEXT,
           last_checked_ns INTEGER,
           last_updated_ns INTEGER,
           ahead INTEGER,
           behind INTEGER,
           previous_head TEXT,
           head TEXT,
           PRIMARY KEY(project_id,repository_id))""",
    """CREATE TABLE IF NOT EXISTS repository_sync_events (
           id INTEGER PRIMARY KEY AUTOINCREMENT,
           project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
           repository_id TEXT NOT NULL REFERENCES repositories(id) ON DELETE CASCADE,
           outcome TEXT NOT NULL,
           reason TEXT,
           previous_head TEXT,
           head TEXT,
           at_ns INTEGER NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS repository_sync_events_by_repo ON repository_sync_events(project_id,repository_id,id)",
    """CREATE TABLE IF NOT EXISTS service_reaction_policies (
            project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            repository_id TEXT NOT NULL REFERENCES repositories(id) ON DELETE CASCADE,
            service TEXT NOT NULL,
            action TEXT NOT NULL CHECK(action IN ('restart','redeploy')),
            PRIMARY KEY(project_id,repository_id,service))""",
    """CREATE TABLE IF NOT EXISTS service_reaction_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            repository_id TEXT NOT NULL REFERENCES repositories(id) ON DELETE CASCADE,
            service TEXT NOT NULL,
            action TEXT NOT NULL CHECK(action IN ('restart','redeploy')),
            head TEXT NOT NULL,
            event_key TEXT NOT NULL,
            generation TEXT,
            status TEXT NOT NULL CHECK(status IN ('pending','submitted','skipped','interrupted')),
            reason TEXT,
            job_id TEXT REFERENCES jobs(id),
            at_ns INTEGER NOT NULL,
            UNIQUE(project_id,repository_id,service,event_key))""",
    "CREATE INDEX IF NOT EXISTS service_reaction_pending ON service_reaction_events(status,at_ns)",
    """CREATE TABLE IF NOT EXISTS tasks (
           project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
           name TEXT NOT NULL,
           service TEXT NOT NULL,
           mode TEXT NOT NULL,
           image TEXT NOT NULL,
           network TEXT NOT NULL,
           argv_json TEXT NOT NULL,
           PRIMARY KEY(project_id,name))""",
)


class StorageError(RuntimeError):
    """Unsafe database path or unrecognized persistence schema."""


class Database:
    def __init__(self, path: Path):
        self.path = Path(path)
        if not self.path.is_absolute():
            raise StorageError("Database path must be absolute")
        if any(p.is_symlink() for p in (self.path, *self.path.parents)):
            raise StorageError("Database path cannot include symlinks")
        if self.path.exists() and not self.path.is_file():
            raise StorageError("Database path must be a regular file")
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path.parent.chmod(0o700)
        with self.transaction(write=True) as con:
            existing = {
                row[0] for row in con.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name NOT LIKE 'sqlite_%'"
                )
            }
            if existing and "schema_version" not in existing:
                raise StorageError("Unknown database schema; no migration is supported")
            if existing:
                row = con.execute(
                    "SELECT version FROM schema_version WHERE singleton=1"
                ).fetchone()
                if row is None or row[0] not in (10, 11, 12, 13, SCHEMA_VERSION):
                    raise StorageError("Unsupported database schema version")
                if not {"projects", "repositories", "project_sources",
                        "applications", "tasks", "runtime_state", "jobs", "import_operations", "webhook_routes", "webhook_leases", "source_sync_pending", "repository_add_operations", "repository_bulk_updates"}.issubset(existing):
                    raise StorageError("Database schema is incomplete")
                if row[0] == SCHEMA_VERSION and not {
                    "repository_sync", "repository_sync_events",
                    "service_reaction_policies", "service_reaction_events",
                }.issubset(existing):
                    raise StorageError("Repository synchronization schema is incomplete")
            if existing and row[0] == SCHEMA_VERSION and "url" not in {
                field[1] for field in con.execute("PRAGMA table_info(applications)")
            }:
                raise StorageError("Application URL schema is incomplete")
            for sql in _SCHEMA:
                con.execute(sql)
            if existing and row[0] in (10, 11, 12, 13):
                # Atomic upgrade; preserve previous application URLs and
                # reaction receipts across the v13 -> v14 schema change.
                columns = {field[1] for field in con.execute(
                    "PRAGMA table_info(applications)"
                )}
                if "url" not in columns:
                    con.execute("ALTER TABLE applications ADD COLUMN url TEXT")
                if row[0] == 13:
                    # Prior reaction uniqueness by commit prevented a second
                    # branch switch back to a previously deployed commit.
                    # Preserve all existing receipts and job references while
                    # replacing uniqueness with a per-change event key.
                    con.execute("""CREATE TABLE service_reaction_events_v14 (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                        repository_id TEXT NOT NULL REFERENCES repositories(id) ON DELETE CASCADE,
                        service TEXT NOT NULL,
                        action TEXT NOT NULL CHECK(action IN ('restart','redeploy')),
                        head TEXT NOT NULL,
                        event_key TEXT NOT NULL,
                        generation TEXT,
                        status TEXT NOT NULL CHECK(status IN ('pending','submitted','skipped','interrupted')),
                        reason TEXT,
                        job_id TEXT REFERENCES jobs(id),
                        at_ns INTEGER NOT NULL,
                        UNIQUE(project_id,repository_id,service,event_key))""")
                    con.execute("""INSERT INTO service_reaction_events_v14
                        (id,project_id,repository_id,service,action,head,event_key,
                         generation,status,reason,job_id,at_ns)
                        SELECT id,project_id,repository_id,service,action,head,head,
                               generation,status,reason,job_id,at_ns
                        FROM service_reaction_events""")
                    con.execute("DROP TABLE service_reaction_events")
                    con.execute("ALTER TABLE service_reaction_events_v14 "
                                "RENAME TO service_reaction_events")
                    con.execute("CREATE INDEX service_reaction_pending "
                                "ON service_reaction_events(status,at_ns)")
                con.execute("UPDATE schema_version SET version=? WHERE singleton=1",
                            (SCHEMA_VERSION,))
            if not existing:
                con.execute(
                    "INSERT INTO runtime_state"
                    "(singleton,phase,project_id,generation,updated_ns)"
                    " VALUES(1,'inactive',NULL,NULL,0)"
                )
                con.execute(
                    "INSERT INTO schema_version(singleton,version) VALUES (1,?)",
                    (SCHEMA_VERSION,),
                )
        self.path.chmod(0o600)

    @contextmanager
    def transaction(self, *, write: bool = False):
        con = None
        try:
            con = sqlite3.connect(str(self.path), timeout=10, isolation_level=None)
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA foreign_keys=ON")
            con.execute("PRAGMA busy_timeout=10000")
            con.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield con
                con.execute("COMMIT")
            except BaseException:
                if con.in_transaction:
                    con.execute("ROLLBACK")
                raise
        except sqlite3.IntegrityError:
            # Domain registry translates UNIQUE and FK violations itself.
            raise
        except sqlite3.DatabaseError as exc:
            raise StorageError("SQLite registry operation failed") from exc
        finally:
            if con is not None:
                con.close()
