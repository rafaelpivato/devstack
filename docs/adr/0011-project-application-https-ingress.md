# ADR-0011: project-owned HTTPS routes

Status: Proposed in #132 / v0.7.19.

## Decision

Keep ADR-0010's exact, root-owned network reconciliation and separately
permissioned ingress socket. Tailscale Funnel :443 continues to forward to
the existing unprivileged public ASGI listener; add a named, default-deny
application namespace to that listener. Use Tailscale Serve :10000 (private
only, optional) to an unprivileged loopback ASGI listener on 8770. Do not mount
project HTML on the private management origin :8443, where project JavaScript
would have same-origin access to administrative APIs. Existing direct tailnet
application mappings and bookmarks are unchanged. No new external tunnel,
domain, Caddy/Nginx, general proxy configuration or Docker-admin daemon.

Both transports share a controller-owned route table keyed by project UUID
and route name, and the restricted ingress socket. External URLs use the
unique immutable project slug, resolved by the controller to its canonical UUID.
DevStack-owned first path segments are reserved even if disabled. The public transport
requires workstation opt-in AND per-route opt-in. A registered target must
be a service and TCP port declared in managed Compose, with current
container-generation labels and its private default project network verified
at admission. Route leases join the existing runtime drain; heartbeat
checks the registered revision and active runtime and cancels streams on
revocation or switch. Compose maintenance cannot race admitted application
requests. The proxy sends only HTTP to the validated address, does not follow
redirects or use ambient HTTP proxies; no payload crosses controller IPC.


HTTPS routes are an optional `[[https_routes]]` collection in the existing
`.devstack/project.toml` source manifest. The importer validates and stages
route registrations in the same pending project transaction as other
definitions; it does not start Compose or enable either HTTPS transport.
The Web editor remains an alternative source of managed values. Ordinary
three-way source review includes named HTTPS changes and their visibility,
uses the existing selective apply/local-overwrite semantics, and commits
route changes with the existing durable baseline/managed publication journal.
No HTTPS-specific approval is required on initial import. Declare only
trusted public endpoints: activation with the global public transport
already enabled can make them reachable. Admission still independently
validates the resolved Compose service and TCP port.

Use async request and response streaming, finite deadlines and configurable
request byte limits. Strip the external /project-slug/route prefix (bare
route maps to /); preserve the remaining raw path, query, HTTP methods,
Range and application-owned auth/metadata. Scoped OAuth discovery removes
the namespace after the well-known metadata type. Supply a trusted
X-Forwarded-Prefix alongside the pinned host and protocol. Apps need not
mount their internal routes under the prefix, but must configure their public
base URL and OAuth issuer/resource when generating external links. Do not
rewrite response bodies or Location headers generically.
Cookie names are namespaced by route and paths restricted; strip
host-forwarding claims, hop-by-hop headers and cross-origin cookie input.
The shared public origin is for trusted project applications, not a
multi-tenant browser isolation boundary. Do not publish unauthenticated
sensitive apps. TLS is terminated by Tailscale. Private and public
Tailscale transports have different bandwidth/latency behavior; measure
them independently.

The private listener and its optional Serve map are installed with the
existing reconciler, not exposed by default. Private settings never imply
public Funnel. Public :443 never targets the dashboard. Exact topology
recognition includes only known :10000 private application listener; older
legacy public :10000 migration must finish first. No root reset.

The new registry tables are additive, created transactionally using existing
schema v14 without altering old data or columns; v0.7.18 can still read the
registry. Before a deliberate downgrade after enabling new network features,
disable both project HTTPS ingress transports through Web and confirm the
original topology is restored. A future release can supply another ingress
transport without changing project route ownership. Independent service
lifecycle (#133), custom domains, published-service hosting and updater policy
(#128) are explicitly out of scope.

## Verification

Unit and integration tests for route validation, authorization and revocation,
bounded streaming, header filtering, Range and scoped OAuth metadata, exact
Tailscale topology and existing regressions. Real Ubuntu/Docker/Tailscale
and external Fita ChatGPT MCP tests remain release acceptance requirements;
configuration and loopback success are not evidence of internet reachability.
The Docker smoke fixture imports HTTPS routes and applies a declarative
source change before exercising real generation-bound traffic.
