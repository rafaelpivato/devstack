"""Transaction-scoped HTTPS registration reads and writes.

Callers own the project/coordinator lifecycle and transaction boundaries.
The shared upsert always rotates the revision to invalidate old leases.
"""
from uuid import uuid4


def read_routes(con, identifier):
    rows = con.execute(
        "SELECT route,service,port,public,body_limit,timeout FROM application_routes "
        "WHERE project_id=? ORDER BY route", (identifier,)).fetchall()
    return [{**dict(row), "public": bool(row["public"])} for row in rows]


def upsert_route(con, identifier, route, service, port, public, body_limit, timeout):
    con.execute(
        "INSERT INTO application_routes(project_id,route,service,port,public,"
        "body_limit,timeout,revision) VALUES(?,?,?,?,?,?,?,?) "
        "ON CONFLICT(project_id,route) DO UPDATE SET service=excluded.service,"
        "port=excluded.port,public=excluded.public,body_limit=excluded.body_limit,"
        "timeout=excluded.timeout,revision=excluded.revision",
        (identifier, route, service, port, public, body_limit, timeout, uuid4().hex))
