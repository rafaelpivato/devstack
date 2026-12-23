"""One root-owned desired-state reconciler for Tailscale Serve/Funnel.

The existing root updater and systemd oneshot timer call this module.
The optional application proxies remain unprivileged loopback listeners. Exact complete route maps only. Neither an
unknown handler nor the private dashboard can be published via Funnel.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import pwd
import re
import subprocess
import tempfile

from devstack.mcp_management import (MCPManagementError, pinned_hostname,
                                      hostname_from_status, json_command,
                                      run_command, log_event)

# Persistent root-owned opt-in flags contain no secrets. Place under /etc:
# /var/lib/devstack is 0700 (controller-owned) and cannot be read by Web.
PREFS = Path("/etc/devstack-public-ingress.json")
LOCK_FILE = Path("/run/devstack-network-reconcile.lock")
ENV_FILE = Path("/etc/devstack-public.env")
PRIVATE = "http://127.0.0.1:8765"
PUBLIC = "http://127.0.0.1:8768"
PRIVATE_APPS = "http://127.0.0.1:8770"
PRIVATE_APPS_UNIT = "/etc/systemd/system/devstack-private-apps.service"
WEBHOOK_OLD = "http://127.0.0.1:8767"
MCP_OLD = "http://127.0.0.1:8768"
UNIT = "/etc/systemd/system/devstack-public.service"
RECONCILER = "/etc/systemd/system/devstack-network-reconcile.service"
TIMER = "/etc/systemd/system/devstack-network-reconcile.timer"
DROPIN = "/etc/systemd/system/devstack-control.service.d/10-public-ingress.conf"
WEB_OAUTH_DROPIN = "/etc/systemd/system/devstack-web-v2.service.d/20-mcp-oauth.conf"
OAUTH_DIR = Path("/var/lib/devstack-oauth")

PUBLIC_UNIT = """# Managed by DevStack v0.7+
[Unit]
Description=DevStack unified unprivileged public ingress
After=network.target devstack-control.service
Requires=devstack-control.service
[Service]
Type=simple
DynamicUser=yes
SupplementaryGroups=devstackpublic devstackipc
EnvironmentFile=-/etc/devstack-public.env
ExecStart=/opt/devstack/current/venv/bin/python -m devstack.public_app
Restart=on-failure
RestartSec=3
NoNewPrivileges=yes
ProtectHome=yes
ProtectSystem=strict
ReadWritePaths=/var/lib/devstack-oauth
PrivateTmp=yes
PrivateDevices=yes
CapabilityBoundingSet=
AmbientCapabilities=
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
UMask=0077
[Install]
WantedBy=multi-user.target
"""
PRIVATE_APPS_UNIT_BODY = """# Managed by DevStack v0.7+
[Unit]
Description=DevStack private project HTTPS ingress
After=network.target devstack-control.service
Requires=devstack-control.service
[Service]
Type=simple
DynamicUser=yes
SupplementaryGroups=devstackpublic
EnvironmentFile=-/etc/devstack-public.env
ExecStart=/opt/devstack/current/venv/bin/python -m devstack.application_proxy
Restart=on-failure
RestartSec=3
NoNewPrivileges=yes
ProtectHome=yes
ProtectSystem=strict
PrivateTmp=yes
PrivateDevices=yes
CapabilityBoundingSet=
AmbientCapabilities=
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
UMask=0077
[Install]
WantedBy=multi-user.target
"""
RECONCILE_UNIT = """# Managed by DevStack v0.7+
[Unit]
Description=Reconcile DevStack private and public Tailscale ingress
After=network-online.target tailscaled.service devstack-control.service
Wants=network-online.target
[Service]
Type=oneshot
User=root
ExecStart=/opt/devstack/current/venv/bin/python -m devstack.networking --reconcile
TimeoutStartSec=240
"""
RECONCILE_TIMER = """# Managed by DevStack v0.7+
[Unit]
Description=Retry bounded DevStack Tailscale ingress reconciliation
[Timer]
OnBootSec=75s
OnUnitInactiveSec=3min
Persistent=true
Unit=devstack-network-reconcile.service
[Install]
WantedBy=timers.target
"""


def expected(host: str, *, old_private=False, old_hooks=False, old_mcp=False,
             new_private=False, public=False, private_apps=False) -> dict:
    tcp, web, funnel = {}, {}, {}
    def add(port, proxy, *, exposed=False):
        key = host + ":" + str(port)
        tcp[str(port)] = {"HTTPS": True}
        web[key] = {"Handlers": {"/": {"Proxy": proxy}}}
        if exposed:
            funnel[key] = True
    if old_private:
        add(443, PRIVATE)
    if old_hooks:
        add(8443, WEBHOOK_OLD, exposed=True)
    if new_private:
        add(8443, PRIVATE)
    if old_mcp:
        add(10000, MCP_OLD, exposed=True)
    if public:
        add(443, PUBLIC, exposed=True)
    if private_apps:
        add(10000, PRIVATE_APPS)
    return {"TCP": tcp, "Web": web, "AllowFunnel": funnel}


def classify(host: str, raw: dict):
    if not isinstance(raw, dict) or set(raw) - {"TCP", "Web", "AllowFunnel"}:
        raise MCPManagementError("unknown_tailscale_routes")
    actual = {key: raw.get(key) or {} for key in ("TCP", "Web", "AllowFunnel")}
    if any(not isinstance(v, dict) for v in actual.values()):
        raise MCPManagementError("unknown_tailscale_routes")
    if private_apps_configured(host, actual):
        trimmed = {k: dict(v) for k, v in actual.items()}
        del trimmed["TCP"]["10000"]
        del trimmed["Web"][host + ":10000"]
        phase, hooks, mcp = classify(host, trimmed)
        if phase not in ("private_ready", "new") or mcp:
            raise MCPManagementError("unknown_tailscale_routes")
        return phase, hooks, mcp
    if actual == expected(host):
        return ("empty", False, False)
    for old_mcp in (False, True):
        for hooks in (False, True):
            if actual == expected(host, old_private=True, old_hooks=hooks, old_mcp=old_mcp):
                return ("legacy", hooks, old_mcp)
        if actual == expected(host, old_private=True, new_private=True, old_mcp=old_mcp):
            return ("dual_private", False, old_mcp)
        if actual == expected(host, new_private=True, old_mcp=old_mcp):
            return ("private_ready", False, old_mcp)
        if actual == expected(host, new_private=True, public=True, old_mcp=old_mcp):
            return ("new" if not old_mcp else "public_ready", False, old_mcp)
    raise MCPManagementError("unknown_tailscale_routes")


def private_apps_configured(host, raw):
    if not isinstance(raw, dict) or any(not isinstance(raw.get(k) or {}, dict)
                                        for k in ("TCP", "Web", "AllowFunnel")):
        return False
    key = host + ":10000"
    return ((raw.get("TCP") or {}).get("10000") == {"HTTPS": True}
            and (raw.get("Web") or {}).get(key) == {"Handlers": {"/": {"Proxy": PRIVATE_APPS}}}
            and key not in (raw.get("AllowFunnel") or {}))


def _public_enabled(prefs):
    return bool(prefs.get("mcp") or prefs.get("webhooks") or prefs.get("public_apps"))


def state(host):
    return classify(host, json_command("tailscale", "serve", "status", "--json"))


def repair_renamed_hostname(host: str) -> bool:
    """Rebind a *known* node-level Serve/Funnel map from the old FQDN.

    Called only by the existing root-owned network/rename broker under
    network_lock(), after its pinned node/tailnet identity has been verified.
    Tailscale's documented 'serve set-config' only changes Services, not
    node-level TCP/Web/AllowFunnel routes. Its existing 'serve set-raw'
    operation is therefore required for this one narrowly verified rebind.
    Never reset Serve/Funnel or clear an unknown/foreign configuration.
    """
    raw = json_command("tailscale", "serve", "status", "--json")
    try:
        classify(host, raw)
        return False  # already repaired (safe under timer retries)
    except MCPManagementError as exc:
        if exc.code != "unknown_tailscale_routes":
            raise
    if not isinstance(raw, dict) or set(raw) - {"TCP", "Web", "AllowFunnel"}:
        raise MCPManagementError("hostname_rebind_unrecognized")
    web = raw.get("Web") or {}
    if not isinstance(web, dict) or not web:
        raise MCPManagementError("hostname_rebind_unrecognized")
    names = set()
    for key in web:
        if not isinstance(key, str) or ":" not in key:
            raise MCPManagementError("hostname_rebind_unrecognized")
        candidate, sep, port = key.rpartition(":")
        if not sep or port not in ("443", "8443", "10000"):
            raise MCPManagementError("hostname_rebind_unrecognized")
        names.add(candidate)
    if len(names) != 1:
        raise MCPManagementError("hostname_rebind_unrecognized")
    previous = next(iter(names))
    # The old name may change, but the tailnet suffix must be identical.
    if (previous == host or "." not in host or "." not in previous
            or previous.split(".", 1)[1] != host.split(".", 1)[1]
            or not re.fullmatch(r"[a-z][a-z0-9-]{0,62}", previous.split(".", 1)[0])):
        raise MCPManagementError("hostname_rebind_unrecognized")
    try:
        phase, _, _ = classify(previous, raw)
    except MCPManagementError as exc:
        raise MCPManagementError("hostname_rebind_unrecognized") from exc
    if phase not in ("new", "private_ready"):
        raise MCPManagementError("hostname_rebind_unrecognized")
    prefs = read_preferences()
    # The old public visibility must agree with the persisted operator intent.
    # In particular NEVER introduce public :443 from an inactive preference.
    if prefs is None or (phase == "new") != _public_enabled(prefs):
        raise MCPManagementError("hostname_rebind_intent_mismatch")

    # No other DevStack writer can race us under network_lock. Refuse a
    # third-party Tailscale edit observed between initial inspection and apply.
    if pinned_hostname() != host or json_command(
            "tailscale", "serve", "status", "--json") != raw:
        raise MCPManagementError("hostname_rebind_changed")

    desired = expected(host, new_private=True, public=phase == "new",
                       private_apps=private_apps_configured(previous, raw))
    if desired["TCP"] != raw.get("TCP"):
        raise MCPManagementError("hostname_rebind_unrecognized")
    log_event("hostname_rebind_requested")
    try:
        # Fixed argv; only this exact validated, size-bounded config is sent.
        subprocess.run(
            ["tailscale", "serve", "set-raw"], input=json.dumps(desired, separators=(",", ":")),
            capture_output=True, text=True, check=True, timeout=25,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log_event("hostname_rebind_failed")
        raise MCPManagementError("hostname_rebind_command_failed") from exc
    # Read-back is mandatory. A CLI exit code alone is not confirmation.
    if pinned_hostname() != host:
        raise MCPManagementError("hostname_rebind_identity_changed")
    # Some Tailscale versions omit empty TCP/Web/AllowFunnel fields from JSON.
    # The existing strict classifier normalizes that representation.
    try:
        verified_phase, _, _ = state(host)
    except MCPManagementError as exc:
        raise MCPManagementError("hostname_rebind_unverified") from exc
    if verified_phase != phase:
        raise MCPManagementError("hostname_rebind_unverified")
    log_event("hostname_rebind_succeeded")
    return True


def read_preferences() -> dict | None:
    if PREFS.is_symlink():
        raise MCPManagementError("preferences_unsafe")
    try:
        value = json.loads(PREFS.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        raise MCPManagementError("preferences_invalid")
    if (not isinstance(value, dict) or not {"mcp", "webhooks"}.issubset(value)
            or set(value) - {"mcp", "webhooks", "private_apps", "public_apps"}
            or any(type(v) is not bool for v in value.values())):
        raise MCPManagementError("preferences_invalid")
    return value


def _atomic(path: Path, content: str, mode=0o644):
    if path.is_symlink():
        raise MCPManagementError("unsafe_network_file")
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8",
            prefix=".devstack-network-", dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        stream.write(content)
        stream.flush()
        os.fchmod(stream.fileno(), mode)
        os.fsync(stream.fileno())
    os.replace(temp, path)


def write_preferences(settings: dict):
    if (not {"mcp", "webhooks"}.issubset(settings)
            or set(settings) - {"mcp", "webhooks", "private_apps", "public_apps"}
            or any(type(v) is not bool for v in settings.values())):
        raise MCPManagementError("preferences_invalid")
    # Public/private enablement bits contain no credentials; Web needs read-only
    # visibility without access to Tailscale's root-only identity pin.
    _atomic(PREFS, json.dumps(settings, separators=(",", ":")) + "\n", 0o644)


def prepare():
    """One-time unit/group installation BEFORE new controller is started."""
    if os.geteuid() != 0:
        raise MCPManagementError("root_required")
    try:
        import grp
        grp.getgrnam("devstackpublic")
    except KeyError:
        run_command("groupadd", "--system", "devstackpublic", timeout=15)
    _atomic(Path(DROPIN),
            "# Managed by DevStack v0.7+\n[Service]\nSupplementaryGroups=docker devstackpublic\n")
    # Private owner approval and public token verification share only this
    # bounded store, never the Docker/controller administration socket.
    _atomic(Path(WEB_OAUTH_DROPIN),
            "# Managed by DevStack v0.7+\n[Service]\n"
            "SupplementaryGroups=devstackpublic\n"
            "ReadWritePaths=/var/lib/devstack-oauth\n")
    import grp
    gid = grp.getgrnam("devstackpublic").gr_gid
    if OAUTH_DIR.is_symlink():
        raise MCPManagementError("oauth_directory_unsafe")
    OAUTH_DIR.mkdir(parents=True, exist_ok=True, mode=0o2770)
    os.chown(OAUTH_DIR, 0, gid)
    os.chmod(OAUTH_DIR, 0o2770)
    from devstack.oauth_store import _new_state
    for path, contents in (
        (OAUTH_DIR / "state.json", json.dumps(_new_state()) + "\n"),
        (OAUTH_DIR / "state.lock", ""),
    ):
        if path.is_symlink():
            raise MCPManagementError("oauth_file_unsafe")
        if not path.exists():
            _atomic(path, contents, 0o660)
        if not path.is_file() or path.stat().st_gid != gid:
            raise MCPManagementError("oauth_file_unsafe")
        os.chown(path, 0, gid)
        os.chmod(path, 0o660)
    for name, body in (
            (UNIT, PUBLIC_UNIT), (PRIVATE_APPS_UNIT, PRIVATE_APPS_UNIT_BODY), (RECONCILER, RECONCILE_UNIT),
            (TIMER, RECONCILE_TIMER)):
        target = Path(name)
        if target.exists() and not target.read_text().startswith("# Managed by DevStack v0.7+"):
            raise MCPManagementError("unit_collision")
        _atomic(target, body)
    run_command("systemctl", "daemon-reload", timeout=30)
    run_command("systemctl", "enable", "devstack-network-reconcile.timer", timeout=30)


def _public_env(host: str, prefs: dict) -> bool:
    value = ("DEVSTACK_MCP_PUBLIC_HOST=" + host + "\n"
             + "DEVSTACK_PUBLIC_MCP=" + str(int(prefs["mcp"])) + "\n"
             + "DEVSTACK_PUBLIC_WEBHOOKS=" + str(int(prefs["webhooks"])) + "\n"
             + ("DEVSTACK_PUBLIC_APPLICATIONS=1\n" if prefs.get("public_apps") else ""))
    try:
        if ENV_FILE.read_text(encoding="utf-8") == value:
            return False
    except FileNotFoundError:
        pass
    _atomic(ENV_FILE, value)
    return True


def _ready_public(host: str, prefs: dict):
    """Start only when necessary; do not reset MCP state on every timer tick."""
    changed = _public_env(host, prefs)
    run_command("systemctl", "enable", "devstack-public.service", timeout=20)
    try:
        active = run_command("systemctl", "is-active", "devstack-public.service").strip() == "active"
    except MCPManagementError:
        active = False
    if changed or not active:
        run_command("systemctl", "restart", "devstack-public.service", timeout=40)
    from urllib.request import urlopen
    import time
    for _ in range(30):
        try:
            with urlopen("http://127.0.0.1:8768/healthz", timeout=1) as response:
                if response.status == 200:
                    return changed
        except OSError:
            pass
        time.sleep(.2)
    raise MCPManagementError("public_listener_not_ready")


def _reconcile_private_apps(host, prefs, env_changed):
    raw = json_command("tailscale", "serve", "status", "--json")
    classify(host, raw)
    installed = private_apps_configured(host, raw)
    if prefs.get("private_apps"):
        run_command("systemctl", "enable", "devstack-private-apps.service", timeout=20)
        try:
            active = run_command("systemctl", "is-active", "devstack-private-apps.service").strip() == "active"
        except MCPManagementError:
            active = False
        if env_changed or not active:
            run_command("systemctl", "restart", "devstack-private-apps.service", timeout=40)
        from urllib.request import urlopen
        import time
        for _ in range(30):
            try:
                with urlopen("http://127.0.0.1:8770/healthz", timeout=1) as response:
                    if response.status == 200 and json.load(response).get("scope") == "private-project-ingress":
                        break
            except (OSError, ValueError, AttributeError):
                pass
            time.sleep(.2)
        else:
            raise MCPManagementError("private_apps_listener_not_ready")
        if not installed:
            run_command("tailscale", "serve", "--bg", "--https=10000", PRIVATE_APPS, timeout=45)
            current = json_command("tailscale", "serve", "status", "--json")
            classify(host, current)
            if not private_apps_configured(host, current):
                raise MCPManagementError("private_apps_route_unverified")
    else:
        if installed:
            run_command("tailscale", "serve", "--https=10000", "off", timeout=30)
            current = json_command("tailscale", "serve", "status", "--json")
            classify(host, current)
            if private_apps_configured(host, current):
                raise MCPManagementError("private_apps_route_not_removed")
        run_command("systemctl", "disable", "--now", "devstack-private-apps.service", timeout=35)
        # Clear the explicit disabled checkpoint only after verified teardown.
        if "private_apps" in prefs:
            prefs.pop("private_apps")
            write_preferences(prefs)


def _finish_bootstrap():
    """Remove first-use port 80 and retire old Tailscale timer once private works."""
    if Path("/etc/devstack/bootstrap.env").exists():
        run_command("python3", "/usr/local/lib/devstack/bootstrap.py", "--finish", timeout=45)
    run_command("systemctl", "disable", "--now",
                "devstack-tailscale-finish.timer", timeout=15)


@contextmanager
def network_lock():
    """Serialize updater, timer, and root-broker route changes."""
    if LOCK_FILE.is_symlink():
        raise MCPManagementError("network_lock_unsafe")
    fd = os.open(LOCK_FILE, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def reconcile():
    with network_lock():
        return _reconcile_locked()


def _reconcile_locked():
    """Bounded migration, safely repeatable after every interrupted checkpoint."""
    try:
        host = pinned_hostname()
    except MCPManagementError as exc:
        # Fresh cloud-init servers may not be connected to Tailscale yet.
        if exc.code in ("tailscale_disconnected", "private_tailscale_not_configured"):
            return "awaiting_tailscale"
        raise
    try:
        phase, old_hooks, old_mcp = state(host)
    except MCPManagementError as exc:
        if exc.code != "unknown_tailscale_routes":
            raise
        # A hostname rename can leave fully managed Serve/Funnel handlers
        # keyed to the previous FQDN. Repair on ordinary root timer retry,
        # including after an unattended release upgrade with broken HTTPS.
        repair_renamed_hostname(host)
        phase, old_hooks, old_mcp = state(host)
    prefs = read_preferences()
    if prefs is None:
        prefs = {"mcp": old_mcp, "webhooks": old_hooks}
        write_preferences(prefs)
    if phase == "empty":
        run_command("tailscale", "serve", "--bg", "--https=8443", PRIVATE, timeout=45)
        phase, _, _ = state(host)
    if phase == "legacy" and old_hooks:
        # Preserve intent in PREFS before releasing external 8443 for the dashboard.
        run_command("tailscale", "funnel", "--https=8443", "off", timeout=30)
        phase, _, old_mcp = state(host)
        if phase != "legacy":
            raise MCPManagementError("legacy_webhook_release_unverified")
    if phase == "legacy":
        run_command("tailscale", "serve", "--bg", "--https=8443", PRIVATE, timeout=45)
        phase, _, old_mcp = state(host)
        if phase != "dual_private":
            raise MCPManagementError("private_cutover_unverified")
        log_event("private_8443_ready")
    if phase == "dual_private":
        run_command("tailscale", "serve", "--https=443", "off", timeout=30)
        phase, _, old_mcp = state(host)
        if phase != "private_ready":
            raise MCPManagementError("old_private_443_not_removed")
    if phase in ("private_ready", "new", "public_ready"):
        # The v0.7.2 MCP service owns the same loopback port as the new
        # consolidated public service. Retire it before starting its successor.
        run_command("systemctl", "disable", "--now",
                    "devstack-mcp.service", timeout=35)
        env_changed = _ready_public(host, prefs)
    if phase == "private_ready" and _public_enabled(prefs):
        run_command("tailscale", "funnel", "--yes", "--bg",
                    "--https=443", PUBLIC, timeout=45)
        phase, _, old_mcp = state(host)
        if phase not in ("new", "public_ready"):
            raise MCPManagementError("public_443_unverified")
    if phase in ("new", "public_ready") and not _public_enabled(prefs):
        run_command("tailscale", "funnel", "--https=443", "off", timeout=30)
        phase, _, old_mcp = state(host)
        if phase != "private_ready":
            raise MCPManagementError("public_443_not_removed")
    if old_mcp:
        run_command("tailscale", "funnel", "--https=10000", "off", timeout=30)
        phase, _, old_mcp = state(host)
        if old_mcp:
            raise MCPManagementError("legacy_mcp_not_removed")
    if phase not in ("private_ready", "new"):
        raise MCPManagementError("network_migration_incomplete")
    # Do not touch the optional listener on legacy/default installations.
    if "private_apps" in prefs or private_apps_configured(host, json_command(
            "tailscale", "serve", "status", "--json")):
        _reconcile_private_apps(host, prefs, env_changed)
    _finish_bootstrap()
    log_event("network_reconciled")
    return "network_reconciled"


def update_preferences(name: str, enabled: bool):
    if name not in ("mcp", "webhooks", "private_apps", "public_apps") or type(enabled) is not bool:
        raise MCPManagementError("invalid_action")
    with network_lock():
        current = read_preferences()
        if current is None:
            raise MCPManagementError("network_not_installed")
        if name == "public_apps" and not enabled:
            current.pop(name, None)
        else:
            current[name] = enabled
        write_preferences(current)
        return _reconcile_locked()


def summary():
    try:
        # Status runs under the unprivileged Web identity. Do not read the
        # root-only PIN_FILE here; mutating reconcile() still requires it.
        host = hostname_from_status(json_command("tailscale", "status", "--json"))
        raw = json_command("tailscale", "serve", "status", "--json")
        phase, legacy_hooks, legacy_mcp = classify(host, raw)
        prefs = read_preferences()
        if prefs is None:
            prefs = {"mcp": legacy_mcp, "webhooks": legacy_hooks}
        public_active = phase == "new" and _public_enabled(prefs)
        return {"phase": "new" if phase in ("new", "private_ready") else phase,
                "public_active": public_active, "mcp": prefs["mcp"],
                "webhooks": prefs["webhooks"],
                "private_apps": bool(prefs.get("private_apps")),
                "public_apps": bool(prefs.get("public_apps")),
                "private_apps_url": f"https://{host}:10000" if prefs.get("private_apps")
                    and private_apps_configured(host, raw) else None,
                "public_apps_url": f"https://{host}" if prefs.get("public_apps") and public_active else None,
                "private_url":
                f"https://{host}:8443/" if phase not in ("legacy", "empty") else
                f"https://{host}/", "url": f"https://{host}/mcp"
                if prefs["mcp"] and public_active else None}
    except MCPManagementError:
        return {"phase": "unknown", "public_active": False, "mcp": False, "webhooks": False,
                "private_url": None, "url": None, "private_apps": False, "public_apps": False,
                "private_apps_url": None, "public_apps_url": None}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--prepare", action="store_true")
    parser.add_argument("--reconcile", action="store_true")
    options = parser.parse_args()
    if os.geteuid() != 0 or options.prepare == options.reconcile:
        parser.error("root-only exact action required")
    if options.prepare:
        prepare()
    else:
        print(reconcile())


if __name__ == "__main__":
    main()
