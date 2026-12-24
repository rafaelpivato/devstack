"""Shared public application namespace contract (no infrastructure imports)."""
from devstack.domain.models import DomainError, slug

# Do not shadow DevStack-owned endpoints, even when their feature is disabled.
RESERVED_PROJECT_SLUGS = frozenset({"mcp", "oauth", "hooks", "healthz", "api", "administration"})


def application_slug(value: str) -> str:
    slug(value)
    if value in RESERVED_PROJECT_SLUGS:
        raise DomainError("Project slug is reserved for DevStack HTTPS endpoints")
    return value
