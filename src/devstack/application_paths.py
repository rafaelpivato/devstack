"""Shared public application namespace contract (no infrastructure imports)."""
import re

from devstack.domain.models import DomainError, slug

# Do not shadow DevStack-owned endpoints, even when their feature is disabled.
RESERVED_PROJECT_SLUGS = frozenset({"mcp", "oauth", "hooks", "healthz", "api", "administration"})


def application_slug(value: str) -> str:
    slug(value)
    if value in RESERVED_PROJECT_SLUGS:
        raise DomainError("Project slug is reserved for DevStack HTTPS endpoints")
    return value


ROUTE_NAME = re.compile(r"[a-z][a-z0-9_-]{0,62}\Z")
SERVICE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}\Z")
MAX_ROUTES = 30
DEFAULT_BODY_LIMIT = 256 * 1024 * 1024
DEFAULT_TIMEOUT = 300


def validate_route_settings(route, service, port, public, body_limit, timeout):
    """One validation contract for declarative and Web-managed HTTPS routes."""
    if (not isinstance(route, str) or not ROUTE_NAME.fullmatch(route)
            or not isinstance(service, str) or not SERVICE_NAME.fullmatch(service)
            or type(port) is not int or not 1 <= port <= 65535
            or type(public) is not bool
            or type(body_limit) is not int or not 1 <= body_limit <= 2 * 1024**3
            or type(timeout) is not int or not 5 <= timeout <= 3600):
        raise DomainError("Invalid application route settings")
