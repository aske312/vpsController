from __future__ import annotations

import base64
import asyncio
from copy import deepcopy
import functools
import fcntl
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import secrets
import re
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import uuid
import urllib.request
import urllib.parse
from contextlib import asynccontextmanager, contextmanager, ExitStack, nullcontext
from pathlib import Path
from datetime import datetime, timezone
from typing import Annotated, Any, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from starlette.background import BackgroundTasks
from pydantic import BaseModel, Field, StringConstraints

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "api"))
from profile_transition import GRACE_SECONDS, stage_vless_transition, transition_delivery_revision, mark_transition_delivered
from client_labels import connection_label
from profile_modes import connection_mode, service_ids, service_rules
from client_subscription import CLIENT_HINTS, import_page
import client_compatibility
from client_capabilities import FEATURES, RULES, compatible_routing, compatible_connections, connection_supported, device_capabilities, snell_v6_supported, snell_supported
from dns_routing import mihomo_route_dns, validate_route_dns
from routing_presets import AD_RULES, QUIC_DEFAULT_RULES, QUIC_AVAILABLE_RULES, SECURITY_PROVIDERS, SERVICE_RULES, RU_DIRECT_RULES, quic_domains, quic_rule
import routing_policy
import yaml
from telemetry import ConnectionTelemetry
from xray_stats import XrayStats
import ss_runtime
import traffic_usage
import profile_presets as preset_catalog
from mrs_cache import MrsCache
import cdn_security
import application_operation
import component_state
import network_routes
import server_addresses
import network_probe
import relay_connections
import relay_profile_status
import relay_cdn
import relay_privacy
import xray_protocols
import xray_core
from version_comparison import newer_release
import subscription_limits
import subscription_access
import client_channels
import client_reports
import subscription_signing
from relay_manager import RelayManager, RelayAddressError
from service_state import observe_service
import port_allocation
from component_registry import ComponentRegistry, RegistryError
from request_limits import RequestBodyLimit
import observability

APP_ROOT = Path("/opt/vps-control")
MODULE_ROOT = APP_ROOT / "protocol-images" / "mihomo"
SUBMODULE_ROOT = MODULE_ROOT / "modules"
SHADOWSOCKS_SERVICE_TEMPLATE = Path("/etc/systemd/system/vps-control-mihomo-ss@.service")
DATA_ROOT = Path("/var/lib/vps-control/mihomo")
NETWORK_ENDPOINTS_FILE = Path("/var/lib/vps-control/network-endpoints.json")
CONFIG_ROOT = Path("/etc/vps-control/mihomo")
PROFILE_FILE = DATA_ROOT / "profiles.json"
STATE_FILE = DATA_ROOT / "state.json"
SETTINGS_ROOT = DATA_ROOT / "settings"
RUNTIME_CORE_BIN = DATA_ROOT / "bin" / "mihomo"
BUNDLED_CORE_BIN = APP_ROOT / "api" / "bin" / "mihomo"
CORE_BIN = RUNTIME_CORE_BIN if RUNTIME_CORE_BIN.is_file() else BUNDLED_CORE_BIN
def core_binary():
    # A manager started before the first runtime installation must see the new binary.
    if CORE_BIN not in (RUNTIME_CORE_BIN, BUNDLED_CORE_BIN): return CORE_BIN
    return RUNTIME_CORE_BIN if RUNTIME_CORE_BIN.is_file() else BUNDLED_CORE_BIN


# Mihomo defaults to $HOME/.config/mihomo for its home/cache directory.
# The manager service runs with ProtectHome=true, so /root is masked and
# that mkdir fails. Point it at a writable directory explicitly instead.
CORE_HOME = DATA_ROOT / "core-home"
MIHOMO_PROXY_GROUP = "312node.net"
SERVER_CITY = os.getenv("SERVER_CITY", "Unknown")
# HTTPS candidates for REALITY targets and certificate-pinned QUIC SNI.
# Checked for TLS 1.3 / h2; reachability still depends on the client network.
# PKI-verified TLS/CDN must use the actual certificate name of its endpoint.
MIHOMO_REALITY_SNI_POOL = tuple(json.loads(Path(__file__).with_name("reality-targets.json").read_text(encoding="utf-8")))
MIHOMO_CLIENT_FIELDS = {path.parent.name: tuple(field for field in json.loads(path.read_text(encoding="utf-8")).get("connection_settings", []) if field.get("export_key")) for path in Path(__file__).with_name("modules").glob("transport-*/manifest.json")}

ACTION_FILE = DATA_ROOT / "action.json"
REALITY_XRAY_BIN = Path("/usr/local/lib/vps-control-mihomo-reality/xray")
REALITY_API_SERVER = "127.0.0.1:10086"
VLESS_CDN_SNIPPET = Path("/etc/caddy/vps-control.d/vless-cdn.caddy")
VLESS_CDN_ROUTE_ROOT = CONFIG_ROOT / "reality" / "caddy-routes"
DIRECT_VLESS_ENV = Path("/etc/vps-control/vless-reality-xhttp/reality.env")
XRAY_GITHUB_REPO = "XTLS/Xray-core"
MIHOMO_GITHUB_REPO = "MetaCubeX/mihomo"
SINGBOX_GITHUB_REPO = "SagerNet/sing-box"
SINGBOX_BIN = Path("/usr/local/bin/sing-box")
github_release_lock = threading.Lock()
profile_mutation_lock = threading.Lock()
github_release_cache: dict[str, dict[str, Any]] = {}
latency_cache: dict[str, tuple[float, float | None]] = {}
latency_cache_lock = threading.Lock()
traffic_sampling_lock = threading.Lock()
quic_telemetry_lock = threading.Lock()
quic_telemetry: dict[str, ConnectionTelemetry] = {}
xray_telemetry = XrayStats()
apt_versions_lock = threading.Lock()
apt_versions_cache: dict[str, tuple[float, tuple[str, str]]] = {}


def serialized_profile_mutation(function):
    @functools.wraps(function)
    def wrapped(*args, **kwargs):
        with profile_mutation_lock:
            return function(*args, **kwargs)
    return wrapped


def module_mutation(action: str):
    def decorate(function):
        @functools.wraps(function)
        def wrapped(module_id: str, *args, **kwargs):
            with profile_mutation_lock:
                try:
                    return function(module_id, *args, **kwargs)
                except subprocess.TimeoutExpired as exc:
                    message = "Время ожидания команды истекло. Результат пока неизвестен; проверьте состояние модуля перед повторным действием."
                    logger.error("Mihomo module action %s:%s timed out", action, module_id)
                    write_action(f"{action}:{module_id}", message, state="unknown", progress=100)
                    raise HTTPException(status_code=504, detail=message) from exc
                finally:
                    with apt_versions_lock:
                        apt_versions_cache.clear()
        return wrapped
    return decorate


def transactional_profile_mutation(function):
    @functools.wraps(function)
    def wrapped(*args, **kwargs):
        modules: set[str] = set()
        if function.__name__ == "repair_reconciliation":
            modules = set(TRANSPORTS)
        else:
            profile_id = str(kwargs.get("profile_id") or (args[0] if args else ""))
            current = next((item for item in profiles() if str(item.get("id")) == profile_id), None)
            payload = kwargs.get("payload") or (args[1] if len(args) > 1 else None)
            if current and function.__name__ == "update_profile":
                if payload.operation_id and current.get("last_operation_id") == payload.operation_id:
                    return profile_response(current)
                check_profile_revision(current, payload.expected_revision)
            if current:
                modules.update(str(connection.get("component")) for connection in current.get("connections", []))
                modules.update(str(connection.get("component")) for connection in current.get("retiring_connections", []))
            if payload is not None and getattr(payload, "connections", None) is not None:
                modules.update(str(connection.component) for connection in payload.connections)
            if payload is not None and getattr(payload, "channels", None) is not None:
                # Legacy updates can provision adapters absent from the saved
                # profile. Capture their external files and runtime as well.
                modules.update(validate_channels(payload.channels))
            if current and function.__name__ == "update_profile":
                preflight_client_export_update(current, payload)
        with profile_runtime_transaction(modules):
            return function(*args, **kwargs)
    return wrapped


@contextmanager
def profile_runtime_transaction(modules: set[str], *, include_personal_rules: bool = False, settings_modules: set[str] | None = None):
    from profile_recovery import transaction
    previous_policy = subscription_limits.current_policy(sys.modules[__name__])
    try:
        with transaction(sys.modules[__name__], modules, include_personal_rules=include_personal_rules, settings_modules=settings_modules or set()):
            yield
    except BaseException:
        subscription_limits.restore(sys.modules[__name__], previous_policy)
        raise


def recover_profile_runtime():
    from profile_recovery import recover
    recover(sys.modules[__name__])

BUILTIN_TRANSPORTS = {
    "transport-wg",
    "transport-awg",
    "transport-shadowsocks",
    "transport-reality",
    "transport-hysteria2",
    "transport-tuic",
    "transport-snell",
}
TRANSPORTS = {
    path.name for path in SUBMODULE_ROOT.glob("transport-*")
    if path.is_dir() and (path / "manifest.json").is_file()
} or BUILTIN_TRANSPORTS
# DNS and routing are mandatory policy layers, not toggleable modules. Their
# settings are created with the first transport and edited on dedicated pages.
# Profiles may override individual routing values without replacing defaults.
ROUTING_MODULE_ID = "routing-policy"
DNS_MODULE_ID = "dns-private"
KNOWN_MODULES = TRANSPORTS

# Mirrors the DNS_PROVIDERS list in api/main.py (kept independent: separate
# process, no shared import). Only providers usable directly as a Mihomo
# nameserver/fallback entry (DoH URL or plain IP for UDP) are included.
DNS_PROVIDERS = (
    {"id": "cloudflare", "name": "Cloudflare — без фильтрации", "server": "https://cloudflare-dns.com/dns-query"},
    {"id": "google", "name": "Google Public DNS — без фильтрации", "server": "https://dns.google/dns-query"},
    {"id": "quad9", "name": "Quad9 Secure — блокировка вредоносных доменов", "server": "https://dns.quad9.net/dns-query"},
    {"id": "adguard", "name": "AdGuard DNS — блокировка рекламы и трекеров", "server": "https://dns.adguard-dns.com/dns-query"},
    {"id": "opendns", "name": "OpenDNS — базовая защита", "server": "208.67.222.222"},
    {"id": "cleanbrowsing", "name": "CleanBrowsing Security — вредоносные сайты", "server": "185.228.168.9"},
    {"id": "yandex-basic", "name": "Яндекс DNS — базовый, без фильтрации", "server": "https://common.dot.dns.yandex.net/dns-query"},
    {"id": "yandex-safe", "name": "Яндекс DNS — безопасный", "server": "77.88.8.88"},
    {"id": "yandex-family", "name": "Яндекс DNS — семейный", "server": "77.88.8.7"},
    {"id": "skydns", "name": "SkyDNS — российская фильтрация", "server": "193.58.251.251"},
    {"id": "nsdi", "name": "НСДИ", "server": "195.208.4.1"},
    {"id": "safedns", "name": "SafeDNS — безопасность и категории", "server": "195.46.39.39"},
)

WG_CONFIG_BY_MODULE = {
    "transport-wg": Path("/etc/wireguard/mh-wg0.conf"),
    "transport-awg": Path("/etc/amnezia/amneziawg/mh-awg0.conf"),
}

SERVICE_BY_MODULE = {
    "transport-wg": "wg-quick@mh-wg0.service",
    "transport-awg": "awg-quick@mh-awg0.service",
    "transport-shadowsocks": "vps-control-mihomo-ss.target",
    "transport-reality": "vps-control-mihomo-reality.service",
    "transport-hysteria2": "vps-control-mihomo-hysteria2.service",
    "transport-tuic": "vps-control-mihomo-tuic.service",
    "transport-snell": "vps-control-mihomo-snell.target",
}
for _module_id in TRANSPORTS:
    try:
        _manifest_value = json.loads((SUBMODULE_ROOT / _module_id / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        continue
    if isinstance(_manifest_value, dict) and _manifest_value.get("service"):
        SERVICE_BY_MODULE[_module_id] = str(_manifest_value["service"])

def ensure_shadowsocks_protection() -> None:
    if not component_is_managed():
        return
    # An older updater can install these files without running the new runtime
    # migration. Reconcile from the running manager as well; the helper leaves
    # protected instances and intentionally stopped profiles untouched.
    if not SHADOWSOCKS_SERVICE_TEMPLATE.is_file() or not shutil.which("ss-server"):
        return
    run("bash", str(SUBMODULE_ROOT / "transport-shadowsocks" / "protect-runtime.sh"),
        "--restart-active", check=True)


def transition_worker(stopped: threading.Event) -> None:
    while not stopped.is_set():
        if not component_is_managed():
            stopped.wait(60)
            continue
        for label, job in (
            ("Shadowsocks protection", ensure_shadowsocks_protection),
            ("profile transitions", cleanup_profile_transitions),
            ("VLESS telemetry", ensure_reality_telemetry),
            ("Hysteria2 telemetry", lambda: ensure_quic_telemetry("transport-hysteria2")),
            ("TUIC telemetry", lambda: ensure_quic_telemetry("transport-tuic")),
        ):
            if stopped.is_set():
                break
            try:
                with application_operation.short_mutation(DATA_ROOT.parent):
                    job()
            except application_operation.OperationConflict:
                break  # User operation owns the runtime; retry on the next tick.
            except Exception:
                logger.error("Maintenance %s failed; retrying in 60 seconds", label)
        stopped.wait(60)


def traffic_worker(stopped: threading.Event) -> None:
    warned = False
    while not stopped.is_set():
        failed = False
        if component_is_managed():
            try:
                for item in profiles():
                    if stopped.is_set():
                        break
                    try:
                        profile_stats_payload(item, collect_latency=False)
                    except Exception:
                        failed = True
            except Exception:
                failed = True
        if failed and not warned:
            logger.error("Traffic accounting sample unavailable")
        warned = failed
        stopped.wait(5)


@asynccontextmanager
async def manager_lifespan(_app):
    if Path("/run/systemd/system").is_dir():
        await asyncio.to_thread(subscription_limits.ensure_runtime, sys.modules[__name__])
    stopped = threading.Event()
    worker = threading.Thread(target=transition_worker, args=(stopped,), daemon=True)
    worker.start()
    mrs_worker = threading.Thread(target=maintain_mrs, args=(stopped,), daemon=True)
    mrs_worker.start()
    usage_worker = threading.Thread(target=traffic_worker, args=(stopped,), daemon=True)
    usage_worker.start()
    try:
        yield
    finally:
        stopped.set()
        await asyncio.to_thread(worker.join, 10)
        await asyncio.to_thread(mrs_worker.join, 2)
        await asyncio.to_thread(usage_worker.join, 3)
        for collector in list(quic_telemetry.values()):
            await asyncio.to_thread(collector.close)
        quic_telemetry.clear()
        xray_telemetry.close()


app = FastAPI(
    title="GATE.312 Mihomo Manager",
    version="1.0.0",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=manager_lifespan,
)
logger = logging.getLogger("vps-control.mihomo")
app.add_middleware(RequestBodyLimit)
app.add_middleware(observability.RequestEvidence, root=lambda: DATA_ROOT.parent, service='mihomo')
PUBLIC_COMMAND_ERROR = "Команда завершилась с ошибкой. Технические сведения сохранены в журнале."
TECHNICAL_ERROR_MARKERS = ("traceback", "systemctl", "journalctl", "apt-get", "dpkg", "stderr", "stdout", "command failed", "exit status", "failed to start")


def public_http_error(status_code: int, detail: object) -> str:
    message = str(detail or "").strip()
    technical = "\n" in message or any(marker in message.lower() for marker in TECHNICAL_ERROR_MARKERS)
    return PUBLIC_COMMAND_ERROR if status_code >= 500 or technical else (message or "Команда не выполнена.")


class ProfileFormatError(HTTPException):
    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(status_code=status_code, detail=message, headers={"Cache-Control": "no-store"})
        self.code = code


@app.exception_handler(HTTPException)
async def public_http_exception_handler(request, exc: HTTPException) -> JSONResponse:
    if isinstance(exc, ProfileFormatError):
        if request is not None:
            request.state.evidence_reason = 'subscription_unsupported_format'
        return JSONResponse(status_code=exc.status_code, content={
            "detail": exc.detail, "code": exc.code, "supported_formats": ["mihomo", "yaml"],
            **observability.error_fields(request, exc.status_code, 'mihomo'),
        }, headers=exc.headers)
    detail = public_http_error(exc.status_code, exc.detail)
    if detail == PUBLIC_COMMAND_ERROR:
        logger.error("Suppressed technical Mihomo error status=%s request_id=%s", exc.status_code, observability.request_id.get())
    action = get_action_payload()
    operation_id = str(action.get("action", ""))
    return JSONResponse(status_code=exc.status_code, content={"detail": detail, "operation_id": operation_id,
                        **observability.error_fields(request, exc.status_code, 'mihomo')}, headers=exc.headers)


from relay_private_transport import RelayNotVerified


@app.exception_handler(RelayNotVerified)
async def relay_not_verified_handler(request: Request, exc: RelayNotVerified) -> JSONResponse:
    observability.tracing.failure('relay_not_verified')
    if getattr(request.scope.get('route'), 'path', '') in observability.SUBSCRIPTION_ROUTES:
        request.state.evidence_reason = 'subscription_relay_unverified'
    return JSONResponse(status_code=409, content={'code': 'relay_not_verified',
        'detail': 'Защищённый Relay ещё не проверен. Проверьте его состояние через relay_read; открытая пересылка не используется.',
        **observability.error_fields(request, 409, 'mihomo')},
        headers={'Cache-Control': 'no-store'})


@app.exception_handler(Exception)
async def unexpected_http_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    return JSONResponse(status_code=500, content={'detail': PUBLIC_COMMAND_ERROR, **observability.error_fields(request, 500, 'mihomo')},
                        headers={'X-Request-ID': getattr(request.state, 'request_id', ''), 'X-Trace-ID': getattr(request.state, 'trace_id', '')})


@app.exception_handler(RequestValidationError)
async def request_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    return observability.validation_response(request, exc, 'mihomo')


class ModuleSettingsPatch(BaseModel):
    values: dict[str, Any] = Field(default_factory=dict)
    expected_revision: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    operation_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")


class PresetSettingsPatch(BaseModel):
    presets: list[dict[str, Any]] = Field(default_factory=list, min_length=1, max_length=12)
    expected_revision: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    operation_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")


class PersonalRuleInput(BaseModel):
    code: str = Field(min_length=1, max_length=8, pattern=r"^[A-Za-z0-9_-]+$")
    title: str = Field(min_length=1, max_length=80)
    description: str = Field(default="", max_length=160)
    kind: Literal["domain", "process"] = "domain"
    entries: list[str] = Field(min_length=1, max_length=200)
    target: Literal["GATE.312", "DIRECT", "REJECT"] = "GATE.312"
    expected_revision: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    operation_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")


class ProfileConnectionInput(BaseModel):
    id: str | None = Field(default=None, max_length=48, pattern=r"^[a-zA-Z0-9_-]+$")
    component: str = Field(min_length=1, max_length=64)
    name: str = Field(default="", max_length=80)
    device_id: str = Field(default="profile-common", max_length=48, pattern=r"^[a-zA-Z0-9_-]+$")
    settings: dict[str, Any] = Field(default_factory=dict)


class ProfileDeviceInput(BaseModel):
    id: str = Field(max_length=48, pattern=r"^[a-zA-Z0-9_-]+$")
    name: str = Field(min_length=1, max_length=80)
    routing: dict[str, Any] = Field(default_factory=dict)
    manual: bool = False
    hwid_hash: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    created_at: str | None = Field(default=None, max_length=32)
    os: str | None = Field(default=None, max_length=16)
    client_name: str | None = Field(default=None, max_length=80)
    client_version: str | None = Field(default=None, max_length=40)
    os_version: str | None = Field(default=None, max_length=40)
    user_agent: str | None = Field(default=None, max_length=256)
    last_seen_at: str | None = Field(default=None, max_length=32)
    personal_rule_ids: list[str] = Field(default_factory=list, max_length=100)


ProfileName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]


from mihomo_sources import CopySource


class ProfileCreate(BaseModel):
    name: ProfileName
    channels: list[str] = Field(default_factory=list)
    connections: list[ProfileConnectionInput] | None = None
    devices: list[ProfileDeviceInput] = Field(default_factory=lambda: [ProfileDeviceInput(id="profile-common", name="Общие настройки профиля")], min_length=1)
    routing: dict[str, Any] = Field(default_factory=dict)
    limits: subscription_limits.SubscriptionLimits | None = None
    copy_from: CopySource | None = None
    operation_id: str | None = Field(default=None, max_length=64, pattern=r"^[a-zA-Z0-9_-]+$")


class ProfileUpdate(BaseModel):
    name: ProfileName | None = None
    channels: list[str] | None = None
    connections: list[ProfileConnectionInput] | None = None
    devices: list[ProfileDeviceInput] | None = Field(default=None, min_length=1)
    routing: dict[str, Any] | None = None
    limits: subscription_limits.SubscriptionLimits | None = None
    operation_id: str | None = Field(default=None, max_length=64, pattern=r"^[a-zA-Z0-9_-]+$")
    expected_revision: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


class ProfileRevisionInput(BaseModel):
    model_config = {"extra": "forbid"}
    expected_revision: str = Field(pattern=r"^[a-f0-9]{64}$")


def run(*args: str, check: bool = False, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
    import operation_log
    with operation_log.command(DATA_ROOT.parent, args, 'mihomo') as completed:
        result = subprocess.run(list(args), input=input_text, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120, check=False)
        completed(result.returncode)
    if check and result.returncode:
        observability.tracing.failure('command_failed')
        message = result.stderr.strip() or result.stdout.strip() or f"Command failed: {' '.join(args)}"
        raise RuntimeError(message)
    return result


def validate_caddy_config() -> subprocess.CompletedProcess[str]:
    """Validate with the same identity and storage directory as Caddy."""
    return run(
        "runuser", "-u", "caddy", "--", "env",
        "HOME=/var/lib/caddy", "XDG_DATA_HOME=/var/lib/caddy/.local/share",
        "caddy", "validate", "--config", "/etc/caddy/Caddyfile",
        check=True,
    )


def systemctl_active(unit: str) -> bool:
    return run("systemctl", "is-active", "--quiet", unit).returncode == 0


def service_stably_active(unit: str, checks: int = 4, interval: float = 0.5) -> bool:
    """Reject transient systemd 'active' states from a process that immediately crashes."""
    for _ in range(checks):
        if not systemctl_active(unit):
            return False
        time.sleep(interval)
    return systemctl_active(unit)


def load_json(path: Path, fallback: Any) -> Any:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value
    except (OSError, ValueError, TypeError):
        return fallback


def atomic_json(path: Path, value: Any, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def ensure_reality_config_permissions(config_path: Path) -> None:
    """Keep the DynamicUser Xray service able to traverse and read its config."""
    reality_root = config_path.parent
    if reality_root.exists():
        shutil.chown(reality_root, user="root", group="nogroup")
        os.chmod(reality_root, 0o750)
    if config_path.exists():
        shutil.chown(config_path, user="root", group="nogroup")
        os.chmod(config_path, 0o640)


def write_action(action: str, message: str, state: str = "running", progress: int = 10, *, public_message: str | None = None) -> None:
    if os.getenv("VPS_CONTROL_MIHOMO_OPERATION_ID") and state == "done":
        state, progress = "running", 95
    # FastAPI dispatches these sync endpoints to a threadpool, so a client can
    # poll get_action() from a separate request while a long install/profile
    # operation is still running on another worker thread.
    if state == "failed":
        logger.error("Mihomo action %s failed: %s", action, message)
        message = public_message or PUBLIC_COMMAND_ERROR
    previous = get_action_payload()
    continuing = previous.get("action") == action and previous.get("state") in {"running", "queued", "unknown"} and not (state == "running" and progress <= 15)
    identity = previous.get("id") if continuing else None
    admitted_identity = os.getenv("VPS_CONTROL_MIHOMO_OPERATION_ID")
    identity = application_operation.operation_id(admitted_identity) if admitted_identity else identity or uuid.uuid4().hex
    payload = {
        "id": identity,
        "action": action,
        "message": message,
        "state": state,
        "progress": progress,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "started_at": previous.get("started_at") if continuing and previous.get("started_at") else time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    payload.update(observability.tracing.snapshot())
    observability.tracing.operation(identity)
    old_record = application_operation.read(ACTION_FILE.parent / 'operations' / f'{identity}.json')
    for key in ('configuration_before',):
        if key in old_record: payload[key] = old_record[key]
    payload['diagnostics_version'] = 2
    if state in ('done', 'failed'): payload['finished_at'] = payload['updated_at']
    if state in ('done', 'failed'):
        try:
            observed = observe_service('vps-control-mihomo-manager.service')
            runtime = observed.get('runtime', {}).get('state', 'unknown')
            payload['health_check'] = {'state': 'passed' if runtime == 'running' else 'unknown' if runtime == 'unknown' else 'failed',
                'checks': [{'component': 'mihomo', 'level': 'runtime', 'state': 'passed' if runtime == 'running' else 'unknown' if runtime == 'unknown' else 'failed', 'observed': runtime}]}
        except Exception: payload['health_check'] = {'state': 'unknown', 'checks': []}
    application_operation.enrich(ACTION_FILE.parent, payload)
    atomic_json(ACTION_FILE, payload)
    application_operation.atomic_json(ACTION_FILE.parent / "operations" / f"{identity}.json", {**payload, "state": "succeeded" if state == "done" else state, "source": "mihomo"})
    from operation_log import append
    append(ACTION_FILE.parent, payload, "mihomo")
    if admitted_identity and state == "running":
        admitted = application_operation.read(DATA_ROOT.parent / "operations" / f"{identity}.json")
        if admitted:
            application_operation.write_status(DATA_ROOT.parent, DATA_ROOT.parent / "application-action.json",
                admitted["action"], "running", progress, message, admitted["started_at"], identity, admitted.get("unit", ""))
    if state in {"done", "failed"}:
        application_operation.prune(ACTION_FILE.parent, identity)


def get_action_payload() -> dict[str, Any]:
    return load_json(ACTION_FILE, {"action": "", "message": "", "state": "idle", "progress": 100})


def state() -> dict[str, Any]:
    value = load_json(STATE_FILE, {})
    if not isinstance(value, dict):
        value = {}
    modules = value.get("modules")
    if not isinstance(modules, dict):
        modules = {}
    for module_id in KNOWN_MODULES:
        modules.setdefault(module_id, False)
    value["modules"] = modules
    return value


def save_state(value: dict[str, Any]) -> None:
    atomic_json(STATE_FILE, value)


def yaml_profile_routing(value) -> dict:
    """Retire old profile switches without changing connections or identities."""
    return {key: item for key, item in (value.items() if isinstance(value, dict) else ())
            if key != "client_config_format" and not key.startswith(("block_ads", "tunnel_fragment"))}


def normalize_profile(item: dict[str, Any]) -> dict[str, Any]:
    """Expose legacy profiles through the connection-instance model."""
    result = {**item, "routing": yaml_profile_routing(item.get("routing"))}
    result["limits"] = subscription_limits.normalized(result.get("limits"))
    connections = result.get("connections")
    if not isinstance(connections, list):
        credentials = result.get("credentials", {}) if isinstance(result.get("credentials"), dict) else {}
        connections = []
        for index, component in enumerate(result.get("channels", [])):
            if component not in TRANSPORTS:
                continue
            connections.append({
                "id": f"legacy-{index + 1}",
                "component": component,
                "name": manifest(component).get("name", component),
                "settings": {},
                "credential": credentials.get(component, {}),
            })
    result["connections"] = [entry for entry in connections if isinstance(entry, dict)]
    devices = result.get("devices")
    if not isinstance(devices, list) or not devices:
        devices = [{"id": "profile-common", "name": "Общие настройки профиля"}]
    legacy_routing = result.get("routing", {}) if isinstance(result.get("routing"), dict) else {}
    devices = [
        {**device, "routing": yaml_profile_routing(device.get("routing") if isinstance(device.get("routing"), dict) else legacy_routing)}
        for device in devices if isinstance(device, dict)
    ]
    # Prefer a real HWID record when an older migration accidentally assigned
    # the same id to both it and the synthetic common-pool row.
    unique_devices_by_id: dict[str, dict[str, Any]] = {}
    for device in devices:
        device_id = str(device.get("id", ""))
        if not device_id:
            continue
        current = unique_devices_by_id.get(device_id)
        if current is None or (device.get("hwid_hash") and not current.get("hwid_hash")):
            unique_devices_by_id[device_id] = device
    unique_devices = list(unique_devices_by_id.values())
    stored_common_id = str(result.get("common_device_id", ""))
    common_device = next((
        device for device in unique_devices
        if str(device.get("id")) == stored_common_id
        and not device.get("hwid_hash")
        and not stored_common_id.startswith("hwid-")
    ), None)
    if common_device is None and not stored_common_id:
        common_device = next((
            device for device in unique_devices
            if not device.get("hwid_hash") and not str(device.get("id", "")).startswith("hwid-")
        ), None)
    if common_device is None:
        common_device_id = "profile-common"
        suffix = 2
        while common_device_id in unique_devices_by_id:
            common_device_id = f"profile-common-{suffix}"
            suffix += 1
        common_device = {"id": common_device_id, "name": "Общие настройки профиля", "routing": dict(legacy_routing)}
        unique_devices.insert(0, common_device)
        # HWID copies use generated `hwid-*` connection ids. Only move the
        # original common-pool connections away from the collided HWID id.
        if stored_common_id:
            for connection in result["connections"]:
                if str(connection.get("device_id", "")) == stored_common_id and not str(connection.get("id", "")).startswith("hwid-"):
                    connection["device_id"] = common_device_id
    else:
        common_device_id = str(common_device["id"])
    devices = [
        {
            **device,
            "name": "Общие настройки профиля" if str(device.get("id")) == common_device_id else device.get("name", "Устройство"),
            "scope": "common" if str(device.get("id")) == common_device_id else ("hwid" if device.get("hwid_hash") else "manual" if device.get("manual") else "legacy"),
        }
        for device in unique_devices
    ]
    result["devices"] = devices
    result["common_device_id"] = common_device_id
    # Retire legacy shared/non-Windows flags so hidden controls cannot block edits.
    for device in devices:
        if device.get("routing", {}).get("windows_geolocation") and not (
            device["id"] != common_device_id and device.get("os") == "windows" and device.get("hwid_hash")
        ):
            device["routing"] = {**device["routing"], "windows_geolocation": False}
    subscriptions = result.get("subscriptions")
    result["subscriptions"] = subscriptions if isinstance(subscriptions, dict) else {}
    result["subscription_status"] = "active" if result.get("subscription_token") else ("obsolete" if result["subscriptions"] else "missing")
    default_device = common_device_id
    for connection in result["connections"]:
        connection.setdefault("device_id", default_device)
        if connection.get("component") == "transport-shadowsocks":
            # Old profiles predate per-connection settings. Preserve the cipher
            # already provisioned instead of rotating it to the new UI default.
            connection["settings"] = {
                "method": connection.get("credential", {}).get("method", "chacha20-ietf-poly1305"),
                "timeout": 300, "mtu": 1200, "no_delay": True,
                **connection.get("settings", {}),
            }
    sync_legacy_profile_fields(result)
    return result


def sync_legacy_profile_fields(item: dict[str, Any]) -> None:
    """Keep older stored profile formats operational during migration."""
    channels: list[str] = []
    credentials: dict[str, Any] = {}
    for connection in item.get("connections", []):
        component = str(connection.get("component", ""))
        if component not in TRANSPORTS:
            continue
        if component not in channels:
            channels.append(component)
            credentials[component] = connection.get("credential", {})
    item["channels"] = channels
    item["credentials"] = credentials


def profiles() -> list[dict[str, Any]]:
    value = load_json(PROFILE_FILE, [])
    return [normalize_profile(item) for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def save_profiles(value: list[dict[str, Any]]) -> None:
    subscription_limits.sync(sys.modules[__name__], value)
    atomic_json(PROFILE_FILE, value)


def profile_export_filename(item: dict[str, Any]) -> str:
    del item
    city = re.sub(r"[^A-Za-zА-Яа-яЁё0-9._-]+", "-", SERVER_CITY.strip()).strip(".-")
    return f"{city or 'vps'}.yaml"


def profile_revision(item: dict[str, Any]) -> str:
    """Editing identity, excluding credentials and routine telemetry/delivery."""
    value = normalize_profile(deepcopy(item))
    device_keys = ("id", "name", "scope", "manual", "routing", "personal_rule_ids", "os", "client_name", "import_client")
    connection_keys = ("id", "name", "component", "device_id", "settings")
    editable = {"id": value["id"], "name": value.get("name"), "routing": value.get("routing", {}), "limits": subscription_limits.normalized(value.get("limits")),
                "subscription_generation": value.get("subscription_generation", 0),
                "common_device_id": value["common_device_id"],
                "devices": [{key: device.get(key) for key in device_keys} for device in value["devices"]],
                "connections": [{key: connection.get(key) for key in connection_keys} for connection in value["connections"]]}
    return hashlib.sha256(json.dumps(editable, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def check_profile_revision(item: dict[str, Any], expected: str | None) -> None:
    if expected is not None and profile_revision(item) != expected:
        raise HTTPException(status_code=409, detail="Профиль изменился на сервере. Ваши правки не применены; загрузите актуальный профиль перед сохранением")


def profile_relay_registry(items):
    """Read and validate Relay once per response, without caching across requests."""
    if not any(connection.get('settings', {}).get('relay_host_id')
               for item in items for connection in item.get('connections', [])):
        return {'hosts': []}
    try:
        control = relay_connection_control();registry = control.read()
        if getattr(control, 'pending', None) is not None and control.pending.exists():
            intent = json.loads(control.pending.read_text())
            if intent.get('action') == 'activation':registry['activation_pending'] = intent.get('host_id')
        return registry
    except (OSError, ValueError, KeyError, TypeError):
        # consumer_state maps an unreadable registry to the existing unknown state.
        return {'hosts': None}


def profile_response(item: dict[str, Any], *, relay_registry=None) -> dict[str, Any]:
    if relay_registry is None:
        relay_registry = profile_relay_registry([item])
    result = {key: value for key, value in normalize_profile(deepcopy(item)).items() if key not in {"subscriptions", "subscription_token", "device_identity_secret", "retiring_connections", "last_operation_revision"}}
    result["revision"] = profile_revision(item)
    delivery = subscription_delivery(item['id'])
    if delivery.get('last_subscription_fetched_at'):
        result['last_subscription_fetched_at'] = delivery['last_subscription_fetched_at']
    result["limits_status"] = subscription_limits.status(item, DATA_ROOT / "subscription-limits")
    if item.get("last_operation_revision") and item["last_operation_revision"] != result["revision"]:
        result["last_operation_id"] = ""
    for device in result["devices"]:
        device_id = str(device["id"])
        if delivery.get('devices', {}).get(device_id):
            device['last_subscription_fetched_at'] = delivery['devices'][device_id]
        device["subscription_format"] = "mihomo"
        device["verified_clients"] = [client_compatibility.public_record(record) for record in verified_profile_clients(item, device_id)]
    try:
        route_registry = network_routes.migrate(json.loads(NETWORK_ENDPOINTS_FILE.read_text(encoding="utf-8")) if NETWORK_ENDPOINTS_FILE.exists() else {})
        for connection in result.get("connections", []):
            connection["route_state"] = network_routes.consumer_state(route_registry, f"mihomo:{item['id']}:{connection['id']}")
    except (OSError, ValueError, KeyError, TypeError):
        for connection in result.get("connections", []):
            connection["route_state"] = {"state": "unknown", "reason": "Реестр маршрутов недоступен", "addresses": [], "bindings": []}
    for connection in result.get('connections', []):
        settings = connection.get('settings', {})
        if settings.get('carrier_connection_id'):
            carrier = next((row for row in result.get('connections', []) if row.get('id') == settings['carrier_connection_id']), None)
            if carrier: settings = carrier.get('settings', {})
        connection['route_state'] = relay_connections.consumer_state(
            None, settings, connection['route_state'], registry=relay_registry)
    result["export_filename"] = profile_export_filename(item)
    result["protection_status"] = {}
    for device in result["devices"]:
        device["supported_formats"] = ["mihomo"]
        device_id = str(device["id"])
        connections = [entry for entry in result.get("connections", []) if entry.get("device_id") == device_id and entry.get("component") == "transport-reality" and xray_protocols.protocol(entry.get('credential', {})) == 'vless']
        requested = bool(device_routing(result, device_id).get("tunnel_privacy", False))
        route_counts = {"reality": 0, "cdn": 0, "tls": 0}
        for connection in connections:
            route_mode = str(connection.get("settings", {}).get("route_mode") or connection.get("credential", {}).get("route_mode") or "direct")
            for route in ("reality", "cdn") if route_mode == "both" else ((route_mode,) if route_mode in {"reality", "cdn", "tls"} else ("reality",)):
                route_counts[route] += 1
        result["protection_status"][device_id] = {
            "vless_connections": len(connections),
            "vless_connections_by_route": route_counts,
            "encryption_pending": any(bool(entry.get("credential", {}).get("encryption")) != requested for entry in connections),
        }
        retiring = [entry for entry in item.get("retiring_connections", []) if entry.get("device_id") == device_id]
        if retiring:
            result["protection_status"][device_id]["previous_connections"] = len(retiring)
            result["protection_status"][device_id]["previous_valid_until"] = min(entry["expires_at"] for entry in retiring)
            revision = transition_delivery_revision(item, device_id)
            if all(entry.get("yaml_served_revision") == revision and entry.get("yaml_served_at") is not None for entry in retiring):
                result["protection_status"][device_id]["yaml_served_at"] = max(entry["yaml_served_at"] for entry in retiring)
    return result


def manifest(module_id: str) -> dict[str, Any]:
    if module_id not in KNOWN_MODULES:
        raise HTTPException(status_code=404, detail="Mihomo sub-module not found")
    path = SUBMODULE_ROOT / module_id / "manifest.json"
    value = load_json(path, {})
    if not isinstance(value, dict) or value.get("id") != module_id:
        raise HTTPException(status_code=500, detail=f"Invalid manifest for {module_id}")
    return value


def default_settings(module_id: str) -> dict[str, Any]:
    values: dict[str, Any] = {}
    for item in manifest(module_id).get("settings", []):
        if isinstance(item, dict) and item.get("key"):
            values[str(item["key"])] = item.get("default")
    return values


def module_settings(module_id: str) -> dict[str, Any]:
    path = SETTINGS_ROOT / f"{module_id}.json"
    stored = load_json(path, {})
    if not isinstance(stored, dict):
        stored = {}
    stored = {key: value for key, value in stored.items() if key != "_mutation"}
    return {**default_settings(module_id), **stored}


def effective_module_settings(module_id: str) -> dict[str, Any]:
    if module_id == DNS_MODULE_ID:
        return dns_settings()
    if module_id == ROUTING_MODULE_ID:
        return routing_settings()
    return module_settings(module_id)


def module_settings_revision(module_id: str, values: dict[str, Any] | None = None) -> str:
    values = effective_module_settings(module_id) if values is None else values
    schema = dns_schema() if module_id == DNS_MODULE_ID else routing_schema() if module_id == ROUTING_MODULE_ID else manifest(module_id).get("settings", [])
    editable = {field["key"]: values.get(field["key"], field.get("default"))
                for field in schema}
    if module_id == ROUTING_MODULE_ID:
        # The structured editor has fields outside the legacy scalar manifest.
        # They must participate in optimistic locking too.
        for key in ('structured_policy', routing_policy.SELECTION_KEY, 'load_balance_strategy', 'connection_mode', 'routing_scope', 'vpn_services'):
            editable[key] = values.get(key)
    return hashlib.sha256(json.dumps({"module": module_id, "values": editable}, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def check_module_settings_revision(module_id: str, expected: str | None) -> None:
    if expected is not None and expected != module_settings_revision(module_id):
        raise HTTPException(status_code=409, detail="Настройки компонента изменились. Загрузите актуальные данные перед сохранением")


def option_value(option: Any) -> Any:
    # "select" options are normally plain strings, but fields like DNS
    # providers need a human label distinct from the stored value (a DoH
    # URL), so an option may also be {"value": ..., "label": ...}.
    return option.get("value", option) if isinstance(option, dict) else option


def validate_settings(module_id: str, values: dict[str, Any]) -> dict[str, Any]:
    definition = {
        str(item["key"]): item
        for item in manifest(module_id).get("settings", [])
        if isinstance(item, dict) and item.get("key")
    }
    current = module_settings(module_id)
    for key, raw in values.items():
        if key not in definition:
            raise HTTPException(status_code=422, detail=f"Unknown setting: {key}")
        item = definition[key]
        kind = item.get("type", "text")
        if kind == "number":
            try:
                value = int(raw)
            except (TypeError, ValueError):
                raise HTTPException(status_code=422, detail=f"{key} must be numeric")
            minimum = item.get("min")
            maximum = item.get("max")
            if minimum is not None and value < int(minimum):
                raise HTTPException(status_code=422, detail=f"{key} is below minimum")
            if maximum is not None and value > int(maximum):
                raise HTTPException(status_code=422, detail=f"{key} is above maximum")
            current[key] = value
        elif kind == "select":
            options = [option_value(option) for option in item.get("options", [])]
            if raw not in options:
                raise HTTPException(status_code=422, detail=f"Unsupported value for {key}")
            current[key] = raw
        elif kind == "boolean":
            if isinstance(raw, bool):
                current[key] = raw
            elif str(raw).strip().lower() in {"true", "1", "yes", "on"}:
                current[key] = True
            elif str(raw).strip().lower() in {"false", "0", "no", "off"}:
                current[key] = False
            else:
                raise HTTPException(status_code=422, detail=f"{key} must be boolean")
        else:
            value = str(raw).strip()
            if not value:
                raise HTTPException(status_code=422, detail=f"{key} cannot be empty")
            current[key] = value

    if module_id in ("transport-wg", "transport-awg"):
        try:
            network = ipaddress.ip_network(str(current["subnet"]), strict=True)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=f"Invalid subnet: {exc}") from exc
        if network.version != 4 or network.prefixlen > 28:
            raise HTTPException(status_code=422, detail="Use an IPv4 subnet /28 or larger")
    elif module_id == "transport-reality":
        starts = [int(current.get(key, 0)) for key in ("port_start", "cdn_port_start", "tls_port_start")]
        if len(set(starts)) != len(starts):
            raise HTTPException(status_code=422, detail="Direct, CDN and TLS port ranges must start at different ports")
        dns_servers = [value.strip() for value in str(current.get("dns", "")).split(",") if value.strip()]
        if not dns_servers:
            raise HTTPException(status_code=422, detail="At least one Xray DNS server is required")
    elif module_id in {"transport-hysteria2", "transport-tuic"}:
        other = "transport-tuic" if module_id == "transport-hysteria2" else "transport-hysteria2"
        if int(current.get("port", 0)) == int(module_settings(other).get("port", -1)):
            raise HTTPException(status_code=422, detail="Hysteria2 and TUIC must use different UDP ports")
    return current


def routing_schema() -> list[dict[str, Any]]:
    path = SUBMODULE_ROOT / ROUTING_MODULE_ID / "manifest.json"
    value = load_json(path, {})
    settings = value.get("settings", []) if isinstance(value, dict) else []
    return settings if isinstance(settings, list) else []


def routing_defaults() -> dict[str, Any]:
    values: dict[str, Any] = {}
    for item in routing_schema():
        if isinstance(item, dict) and item.get("key"):
            values[str(item["key"])] = item.get("default")
    return values


def validate_routing(values: dict[str, Any], current: dict[str, Any] | None = None) -> dict[str, Any]:
    definition = {
        str(item["key"]): item
        for item in routing_schema()
        if isinstance(item, dict) and item.get("key")
    }
    result = yaml_profile_routing(current) if current is not None else routing_defaults()
    result.pop("vless_max_connections_per_device", None)
    for key, raw in values.items():
        if key == 'structured_policy':
            result[key] = raw if raw == '@inherit' else routing_policy.canonical(raw)
            continue
        if key == routing_policy.SELECTION_KEY:
            result[key] = routing_policy.merge_selection(raw)
            continue
        if key == 'load_balance_strategy':
            if raw not in ('consistent-hashing', 'round-robin', 'sticky-sessions'):
                raise HTTPException(422, 'Unsupported load-balance strategy')
            result[key] = raw
            continue
        if key in {"connection_mode", "routing_scope"}:
            options = ("tun", "proxy") if key == "connection_mode" else ("all", "selected")
            if not isinstance(raw, str) or raw not in options:
                raise HTTPException(status_code=422, detail=f"Unsupported value for {key}")
            result[key] = raw
            continue
        if key == "vpn_services":
            try:
                result[key] = ','.join(service_ids(raw))
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from None
            continue
        # Accept saved profiles and older clients without restoring the retired cap.
        if key in {"vless_max_connections_per_device", "client_config_format"} or key.startswith(("block_ads", "tunnel_fragment")):
            continue
        if key in {"tunnel_privacy", "tunnel_ech", "route_dns", "mrs_rule_sets"}:
            if not isinstance(raw, bool):
                raise HTTPException(status_code=422, detail=f"{key} must be boolean")
            result[key] = raw
            continue
        if key not in definition:
            raise HTTPException(status_code=422, detail=f"Unknown routing setting: {key}")
        item = definition[key]
        kind = item.get("type", "text")
        if kind == "number":
            try:
                value = int(raw)
            except (TypeError, ValueError):
                raise HTTPException(status_code=422, detail=f"{key} must be numeric")
            minimum = item.get("min")
            maximum = item.get("max")
            if minimum is not None and value < int(minimum):
                raise HTTPException(status_code=422, detail=f"{key} is below minimum")
            if maximum is not None and value > int(maximum):
                raise HTTPException(status_code=422, detail=f"{key} is above maximum")
            result[key] = value
        elif kind == "boolean":
            if not isinstance(raw, bool):
                raise HTTPException(status_code=422, detail=f"{key} must be boolean")
            result[key] = raw
        elif kind == "select":
            options = [option_value(option) for option in item.get("options", [])]
            if raw not in options:
                raise HTTPException(status_code=422, detail=f"Unsupported value for {key}")
            result[key] = raw
        else:
            # Unlike module settings, routing text fields (e.g. "rules") are
            # allowed to be empty: a profile without extra rules is valid.
            if key == 'quic_domains':
                try:
                    result[key] = '\n'.join(quic_domains(raw))
                except ValueError as exc:
                    raise HTTPException(status_code=422, detail=str(exc)) from None
            else:
                result[key] = str(raw)
    if result.get('dns_ipv6') and not server_addresses.ipv6_egress_state()['available']:
        result['dns_ipv6'] = False
    if result.get('route_dns'):
        client_dns_settings(result)
    if result.get('structured_policy') and result['structured_policy'] != '@inherit':
        routing_policy.rules(routing_policy.effective(result), mode=connection_mode(result))
    if result.get('routing_scope') == 'selected':
        profile_final_rules(result)
    return result


MRS_CACHE = MrsCache(DATA_ROOT / 'rule-sets' / 'mrs', CORE_BIN, {
    **SECURITY_PROVIDERS,
    **routing_policy.GEO_CATALOG,
})


def maintain_mrs(stopped: threading.Event) -> None:
    while not stopped.is_set():
        if component_is_managed() and CORE_BIN.is_file():
            MRS_CACHE.maintain(stopped, logger)
            return
        stopped.wait(60)


def mrs_provider(name: str, definition: dict[str, Any]) -> dict[str, Any]:
    domain = os.getenv('PUBLIC_DOMAIN', '').strip()
    if not domain:
        raise HTTPException(status_code=503, detail='Для MRS нужен публичный домен подписки')
    if not MRS_CACHE.path(name).is_file():
        raise HTTPException(status_code=503, detail='Списки MRS подготавливаются; повторите обновление подписки через минуту')
    return {**definition, 'format': 'mrs', 'url': f'https://{domain}/s/rules/{name}.mrs'}


@app.get('/s/rules/{name}.mrs')
def public_mrs_rules(name: str, request: Request) -> Response:
    try:
        data = MRS_CACHE.read(name)
    except KeyError:
        raise HTTPException(status_code=404, detail='Rule set not found') from None
    except (OSError, ValueError):
        # Do not substitute a large text feed or compile in an HTTP worker.
        raise HTTPException(status_code=503, detail='Rule set is being prepared', headers={'Retry-After': '60'}) from None
    etag = '"' + hashlib.sha256(data).hexdigest() + '"'
    headers = {'ETag': etag, 'Cache-Control': 'public, max-age=300', 'X-Content-Type-Options': 'nosniff'}
    if request.headers.get('if-none-match') == etag:
        return Response(status_code=304, headers=headers)
    return Response(data, media_type='application/octet-stream', headers=headers)

DIRECT_RULE_PRESETS: dict[str, list[str]] = {
    "block_malware": [f"RULE-SET,{name},REJECT" for name in SECURITY_PROVIDERS],
    "block_advertising": AD_RULES,
    "quic_compatibility": QUIC_DEFAULT_RULES,
    "direct_ru_services": SERVICE_RULES,
    "block_privacy": [
        # Analytics and profiling endpoints that are normally independent of
        # core site functionality. Crash reporting is intentionally excluded.
        "DOMAIN-SUFFIX,google-analytics.com,REJECT",
        "DOMAIN,mc.yandex.ru,REJECT",
        "DOMAIN,mc.yandex.com,REJECT",
        "DOMAIN,appmetrica.yandex.ru,REJECT",
        "DOMAIN,appmetrica.yandex.com,REJECT",
        "DOMAIN,appmetrica.yandex.net,REJECT",
        "DOMAIN,metrika.yandex.ru,REJECT",
        "DOMAIN,metrika.yandex.com,REJECT",
        "DOMAIN,metrika.yandex.net,REJECT",
        "DOMAIN-SUFFIX,webvisor.com,REJECT",
        "DOMAIN-SUFFIX,webvisor.org,REJECT",
        "DOMAIN-SUFFIX,yandex-metrica.ru,REJECT",
        "DOMAIN-SUFFIX,yandexmetrica.com,REJECT",
        "DOMAIN-SUFFIX,clarity.ms,REJECT",
        "DOMAIN-SUFFIX,hotjar.com,REJECT",
        "DOMAIN-SUFFIX,hotjar.io,REJECT",
        "DOMAIN-SUFFIX,fullstory.com,REJECT",
        "DOMAIN-SUFFIX,mixpanel.com,REJECT",
        "DOMAIN-SUFFIX,amplitude.com,REJECT",
        "DOMAIN-SUFFIX,heap.io,REJECT",
        "DOMAIN-SUFFIX,segment.com,REJECT",
        "DOMAIN-SUFFIX,segment.io,REJECT",
        "DOMAIN-SUFFIX,app-measurement.com,REJECT",
        "DOMAIN-SUFFIX,appsflyer.com,REJECT",
        "DOMAIN-SUFFIX,appsflyersdk.com,REJECT",
        "DOMAIN-SUFFIX,adjust.com,REJECT",
        "DOMAIN-SUFFIX,adjust.net.in,REJECT",
        "DOMAIN-SUFFIX,branch.io,REJECT",
        "DOMAIN-SUFFIX,singular.net,REJECT",
        "DOMAIN-SUFFIX,kochava.com,REJECT",
        "DOMAIN,analytics.tiktok.com,REJECT",
        "DOMAIN,analytics.twitter.com,REJECT",
        "DOMAIN,snap.licdn.com,REJECT",
        "DOMAIN,tr.snapchat.com,REJECT",
        "DOMAIN-SUFFIX,scorecardresearch.com,REJECT",
    ],
    "direct_ru_sites": [
        "DOMAIN-SUFFIX,ru,DIRECT", "DOMAIN-SUFFIX,xn--p1ai,DIRECT", "DOMAIN-SUFFIX,su,DIRECT",
        "DOMAIN,vk.ru,DIRECT", "DOMAIN-SUFFIX,vk.ru,DIRECT",
        "DOMAIN-SUFFIX,yandex.com,DIRECT", "DOMAIN-SUFFIX,yandex.net,DIRECT", "DOMAIN-SUFFIX,yastatic.net,DIRECT",
        "DOMAIN-SUFFIX,yandexcloud.net,DIRECT", "DOMAIN-SUFFIX,vk.com,DIRECT", "DOMAIN-SUFFIX,userapi.com,DIRECT",
        "DOMAIN-SUFFIX,vkuseraudio.net,DIRECT", "DOMAIN-SUFFIX,mycdn.me,DIRECT",
        "DOMAIN-SUFFIX,mail.ru,DIRECT", "DOMAIN-SUFFIX,imgsmail.ru,DIRECT",
        "DOMAIN-SUFFIX,attachmail.ru,DIRECT", "DOMAIN-SUFFIX,cdnmail.ru,DIRECT",
        "DOMAIN-SUFFIX,bk.ru,DIRECT", "DOMAIN-SUFFIX,inbox.ru,DIRECT", "DOMAIN-SUFFIX,list.ru,DIRECT",
        "DOMAIN-SUFFIX,2gis.com,DIRECT", "DOMAIN-SUFFIX,kaspersky.com,DIRECT", "DOMAIN-SUFFIX,kinopoisk.com,DIRECT",
        "DOMAIN-SUFFIX,ok.ru,DIRECT", "DOMAIN-SUFFIX,odnoklassniki.ru,DIRECT", "DOMAIN-SUFFIX,dzen.ru,DIRECT",
        "DOMAIN-SUFFIX,rutube.ru,DIRECT", "DOMAIN-SUFFIX,rutube.video,DIRECT", "DOMAIN-SUFFIX,smotrim.ru,DIRECT",
        "DOMAIN-SUFFIX,gosuslugi.ru,DIRECT", "DOMAIN-SUFFIX,mos.ru,DIRECT", "DOMAIN-SUFFIX,nalog.gov.ru,DIRECT",
        "GEOIP,RU,DIRECT,no-resolve",
    ],
    "direct_ru_banks": [
        "DOMAIN-SUFFIX,sberbank.ru,DIRECT", "DOMAIN-SUFFIX,sber.ru,DIRECT",
        "DOMAIN-SUFFIX,sberbank.com,DIRECT", "DOMAIN-SUFFIX,sberdevices.ru,DIRECT", "DOMAIN-SUFFIX,tinkoff.ru,DIRECT",
        "DOMAIN-SUFFIX,tbank.ru,DIRECT", "DOMAIN-SUFFIX,alfabank.ru,DIRECT", "DOMAIN-SUFFIX,vtb.ru,DIRECT",
        "DOMAIN-SUFFIX,gazprombank.ru,DIRECT", "DOMAIN-SUFFIX,raiffeisen.ru,DIRECT", "DOMAIN-SUFFIX,open.ru,DIRECT",
        "DOMAIN-SUFFIX,psbank.ru,DIRECT", "DOMAIN-SUFFIX,sovcombank.ru,DIRECT", "DOMAIN-SUFFIX,domrfbank.ru,DIRECT",
        "DOMAIN-SUFFIX,rshb.ru,DIRECT", "DOMAIN-SUFFIX,pochtabank.ru,DIRECT", "DOMAIN-SUFFIX,mkb.ru,DIRECT",
        "DOMAIN-SUFFIX,uralsib.ru,DIRECT", "DOMAIN-SUFFIX,akbars.ru,DIRECT", "DOMAIN-SUFFIX,rencredit.ru,DIRECT",
        "DOMAIN-SUFFIX,otpbank.ru,DIRECT", "DOMAIN-SUFFIX,unistream.ru,DIRECT", "DOMAIN-SUFFIX,mironline.ru,DIRECT",
        "DOMAIN-SUFFIX,nspk.ru,DIRECT", "DOMAIN-SUFFIX,sbp.nspk.ru,DIRECT",
        "DOMAIN-SUFFIX,banki.ru,DIRECT", "DOMAIN-SUFFIX,finuslugi.ru,DIRECT",
        "DOMAIN-SUFFIX,cbr.ru,DIRECT", "DOMAIN-SUFFIX,fincult.info,DIRECT",
        "DOMAIN-SUFFIX,rosbank.ru,DIRECT", "DOMAIN-SUFFIX,absolutbank.ru,DIRECT",
        "DOMAIN-SUFFIX,bank-hlynov.ru,DIRECT", "DOMAIN-SUFFIX,bankorange.ru,DIRECT",
        "DOMAIN-SUFFIX,bspb.ru,DIRECT", "DOMAIN-SUFFIX,crediteurope.ru,DIRECT",
        "DOMAIN-SUFFIX,expobank.ru,DIRECT", "DOMAIN-SUFFIX,forabank.ru,DIRECT",
        "DOMAIN-SUFFIX,genbank.ru,DIRECT", "DOMAIN-SUFFIX,homecredit.ru,DIRECT",
        "DOMAIN-SUFFIX,lockobank.ru,DIRECT", "DOMAIN-SUFFIX,modulbank.ru,DIRECT",
        "DOMAIN-SUFFIX,mtsbank.ru,DIRECT", "DOMAIN-SUFFIX,novikom.ru,DIRECT",
        "DOMAIN-SUFFIX,primbank.ru,DIRECT", "DOMAIN-SUFFIX,realistbank.ru,DIRECT",
        "DOMAIN-SUFFIX,solid.ru,DIRECT", "DOMAIN-SUFFIX,ubrr.ru,DIRECT",
        "DOMAIN-SUFFIX,zenit.ru,DIRECT", "DOMAIN-SUFFIX,bank131.ru,DIRECT",
        # Non-Russian TLDs published in the Bank of Russia web-site register.
        "DOMAIN-SUFFIX,absolutbank.com,DIRECT", "DOMAIN-SUFFIX,alefbank.com,DIRECT",
        "DOMAIN-SUFFIX,alfabank.com,DIRECT", "DOMAIN-SUFFIX,alfa-bank.com,DIRECT",
        "DOMAIN-SUFFIX,altbank.com,DIRECT", "DOMAIN-SUFFIX,altynbank.com,DIRECT",
        "DOMAIN-SUFFIX,ard.moscow,DIRECT", "DOMAIN-SUFFIX,astrasend.net,DIRECT",
        "DOMAIN-SUFFIX,coronapay.com,DIRECT", "DOMAIN-SUFFIX,energotransbank.com,DIRECT",
        "DOMAIN-SUFFIX,eleksir.finance,DIRECT", "DOMAIN-SUFFIX,gazprombank.tech,DIRECT",
        "DOMAIN-SUFFIX,home.bank,DIRECT", "DOMAIN-SUFFIX,kk.bank,DIRECT",
        "DOMAIN-SUFFIX,kuban.credit,DIRECT", "DOMAIN-SUFFIX,kubancredit.com,DIRECT",
        "DOMAIN-SUFFIX,kuban-credit.com,DIRECT", "DOMAIN-SUFFIX,kubancredit.net,DIRECT",
        "DOMAIN-SUFFIX,kuban-credit.net,DIRECT", "DOMAIN-SUFFIX,maritimebank.com,DIRECT",
        "DOMAIN-SUFFIX,nationalclearingcenter.com,DIRECT", "DOMAIN-SUFFIX,nationalclearingcentre.com,DIRECT",
        "DOMAIN-SUFFIX,ncc-qccp.com,DIRECT", "DOMAIN-SUFFIX,noda.finance,DIRECT",
        "DOMAIN-SUFFIX,priovtb.com,DIRECT", "DOMAIN-SUFFIX,pskb.com,DIRECT",
        "DOMAIN-SUFFIX,pvubank.com,DIRECT", "DOMAIN-SUFFIX,roscap.com,DIRECT",
        "DOMAIN-SUFFIX,slaviabank.com,DIRECT", "DOMAIN-SUFFIX,slavia-bank.com,DIRECT",
        "DOMAIN-SUFFIX,sovcombank.com,DIRECT", "DOMAIN-SUFFIX,sovcombank.business,DIRECT",
        "DOMAIN-SUFFIX,sovcombank.credit,DIRECT", "DOMAIN-SUFFIX,sovcombank.info,DIRECT",
        "DOMAIN-SUFFIX,spbbank.com,DIRECT", "DOMAIN-SUFFIX,tochka.com,DIRECT",
        "DOMAIN-SUFFIX,unistream.com,DIRECT", "DOMAIN-SUFFIX,vakobank.com,DIRECT",
        "DOMAIN-SUFFIX,vtb.com,DIRECT", "DOMAIN-SUFFIX,vtb.promo,DIRECT",
    ],
    "direct_ru_marketplaces": [
        "DOMAIN-SUFFIX,ozon.ru,DIRECT", "DOMAIN-SUFFIX,ozon.com,DIRECT", "DOMAIN-SUFFIX,ozone.ru,DIRECT",
        "DOMAIN-SUFFIX,wildberries.ru,DIRECT", "DOMAIN-SUFFIX,wbbasket.ru,DIRECT", "DOMAIN-SUFFIX,wb.ru,DIRECT",
        "DOMAIN-SUFFIX,market.yandex.ru,DIRECT", "DOMAIN-SUFFIX,beru.ru,DIRECT", "DOMAIN-SUFFIX,megamarket.ru,DIRECT",
        "DOMAIN-SUFFIX,goods.ru,DIRECT", "DOMAIN-SUFFIX,avito.ru,DIRECT", "DOMAIN-SUFFIX,avito.st,DIRECT",
        "DOMAIN-SUFFIX,aliexpress.ru,DIRECT", "DOMAIN-SUFFIX,kazanexpress.ru,DIRECT", "DOMAIN-SUFFIX,magnitmarket.ru,DIRECT",
        "DOMAIN-SUFFIX,lamoda.ru,DIRECT", "DOMAIN-SUFFIX,detmir.ru,DIRECT", "DOMAIN-SUFFIX,leroymerlin.ru,DIRECT",
        "DOMAIN-SUFFIX,lemanapro.ru,DIRECT", "DOMAIN-SUFFIX,vseinstrumenti.ru,DIRECT", "DOMAIN-SUFFIX,citilink.ru,DIRECT",
        "DOMAIN-SUFFIX,dns-shop.ru,DIRECT", "DOMAIN-SUFFIX,mvideo.ru,DIRECT", "DOMAIN-SUFFIX,eldorado.ru,DIRECT",
        "DOMAIN-SUFFIX,onlinetrade.ru,DIRECT",
        "DOMAIN-SUFFIX,samokat.ru,DIRECT", "DOMAIN-SUFFIX,kuper.ru,DIRECT", "DOMAIN-SUFFIX,vprok.ru,DIRECT",
        "DOMAIN-SUFFIX,petrovich.ru,DIRECT", "DOMAIN-SUFFIX,hoff.ru,DIRECT", "DOMAIN-SUFFIX,sportmaster.ru,DIRECT",
        "DOMAIN-SUFFIX,goldapple.ru,DIRECT", "DOMAIN-SUFFIX,lenta.com,DIRECT",
    ],
    "direct_local_network": [
        "DOMAIN,localhost,DIRECT",
        "DOMAIN-SUFFIX,local,DIRECT",
        "DOMAIN-SUFFIX,lan,DIRECT",
        "DOMAIN-SUFFIX,home.arpa,DIRECT",
        "IP-CIDR,10.0.0.0/8,DIRECT,no-resolve",
        "IP-CIDR,100.64.0.0/10,DIRECT,no-resolve",
        "IP-CIDR,127.0.0.0/8,DIRECT,no-resolve",
        "IP-CIDR,169.254.0.0/16,DIRECT,no-resolve",
        "IP-CIDR,172.16.0.0/12,DIRECT,no-resolve",
        "IP-CIDR,192.168.0.0/16,DIRECT,no-resolve",
        "IP-CIDR,224.0.0.0/4,DIRECT,no-resolve",
        "IP-CIDR6,::1/128,DIRECT,no-resolve",
        "IP-CIDR6,fc00::/7,DIRECT,no-resolve",
        "IP-CIDR6,fe80::/10,DIRECT,no-resolve",
        "IP-CIDR6,ff00::/8,DIRECT,no-resolve",
    ],
    # Windows Location Services use these endpoints to obtain location data.
    # Keep the exception opt-in: it only changes the source IP for these
    # requests and does not bypass the rest of the Windows device traffic.
    "windows_geolocation": [
        "DOMAIN,inference.location.live.net,DIRECT",
        "DOMAIN,location-inference-westus.cloudapp.net,DIRECT",
    ],
    "direct_downloads": [
        # Operating-system and driver payloads. Authentication/API traffic is
        # deliberately not included, only well-known delivery hosts.
        "DOMAIN-SUFFIX,windowsupdate.com,DIRECT",
        "DOMAIN,update.microsoft.com,DIRECT",
        "DOMAIN-SUFFIX,delivery.mp.microsoft.com,DIRECT",
        "DOMAIN,dl.delivery.mp.microsoft.com,DIRECT",
        "DOMAIN-SUFFIX,download.microsoft.com,DIRECT",
        "DOMAIN,swcdn.apple.com,DIRECT",
        "DOMAIN,swdownload.apple.com,DIRECT",
        "DOMAIN,swdist.apple.com,DIRECT",
        "DOMAIN,appldnld.apple.com,DIRECT",
        "DOMAIN,mesu.apple.com,DIRECT",
        "DOMAIN-SUFFIX,download.nvidia.com,DIRECT",
        "DOMAIN,drivers.amd.com,DIRECT",
        # Game payload CDNs; stores, login and multiplayer remain tunneled.
        "DOMAIN-SUFFIX,steamcontent.com,DIRECT",
        "DOMAIN-SUFFIX,steamserver.net,DIRECT",
        "DOMAIN-SUFFIX,steamstatic.com,DIRECT",
        "DOMAIN-SUFFIX,steamcdn-a.akamaihd.net,DIRECT",
        "DOMAIN,download.epicgames.com,DIRECT",
        "DOMAIN-SUFFIX,epicgames-download1.akamaized.net,DIRECT",
        "DOMAIN,origin-a.akamaihd.net,DIRECT",
        "DOMAIN,eaassets-a.akamaihd.net,DIRECT",
        "DOMAIN,level3.blizzard.com,DIRECT",
        "DOMAIN,blzddist1-a.akamaihd.net,DIRECT",
        "DOMAIN,assets1.xboxlive.com,DIRECT",
        "DOMAIN,dlassets.xboxlive.com,DIRECT",
        "DOMAIN,packagespc.xboxlive.com,DIRECT",
        "DOMAIN,gs2.ww.prod.dl.playstation.net,DIRECT",
        "DOMAIN,atum.hac.lp1.d4c.nintendo.net,DIRECT",
        # Common public package repositories and large development artifacts.
        "DOMAIN,archive.ubuntu.com,DIRECT",
        "DOMAIN,security.ubuntu.com,DIRECT",
        "DOMAIN,deb.debian.org,DIRECT",
        "DOMAIN,mirrors.edge.kernel.org,DIRECT",
        "DOMAIN-SUFFIX,objects.githubusercontent.com,DIRECT",
        "DOMAIN-SUFFIX,github-releases.githubusercontent.com,DIRECT",
        "DOMAIN,registry-1.docker.io,DIRECT",
        "DOMAIN,production.cloudflare.docker.com,DIRECT",
        "DOMAIN,download.jetbrains.com,DIRECT",
        "DOMAIN,nodejs.org,DIRECT",
    ],
}

for _preset, _rules in RU_DIRECT_RULES.items():
    DIRECT_RULE_PRESETS[_preset] = list(dict.fromkeys([*DIRECT_RULE_PRESETS[_preset], *_rules]))

PRIVACY_TELEMETRY_RULES = [
    "DOMAIN,settings-win.data.microsoft.com,REJECT",
    "DOMAIN,vortex.data.microsoft.com,REJECT",
    "DOMAIN,self.events.data.microsoft.com,REJECT",
    "DOMAIN,watson.telemetry.microsoft.com,REJECT",
    "DOMAIN-SUFFIX,telemetry.microsoft.com,REJECT",
    "DOMAIN,telemetry.gfe.nvidia.com,REJECT",
    "DOMAIN,events.gfe.nvidia.com,REJECT",
    "DOMAIN,metrics.amd.com,REJECT",
    "DOMAIN,incoming.telemetry.mozilla.org,REJECT",
    "DOMAIN,data.services.jetbrains.com,REJECT",
    "DOMAIN,errors.ubuntu.com,REJECT",
    "DOMAIN,analytics.cloud.unity3d.com,REJECT",
    "DOMAIN,config.uca.cloud.unity3d.com,REJECT",
    "DOMAIN,cdp.cloud.unity3d.com,REJECT",
]

DIRECT_GAME_PROCESSES: dict[str, list[str]] = {
    "cs2": ["cs2.exe"],
    "dota2": ["dota2.exe"],
    "valorant": ["VALORANT-Win64-Shipping.exe"],
    "fortnite": ["FortniteClient-Win64-Shipping.exe", "com.epicgames.fortnite"],
    "pubg": ["TslGame.exe", "com.tencent.ig"],
    "warzone": ["cod.exe", "com.activision.callofduty.shooter"],
    "gta5": ["GTA5.exe"],
    "roblox": ["RobloxPlayerBeta.exe", "com.roblox.client"],
    "wot": ["WorldOfTanks.exe"],
    "tarkov": ["EscapeFromTarkov.exe"],
    "apex": ["r5apex.exe"],
    "rainbow6": ["RainbowSix.exe", "RainbowSix_Vulkan.exe"],
    "overwatch2": ["Overwatch.exe"],
    "rocketleague": ["RocketLeague.exe"],
    "lol": ["League of Legends.exe"],
    "destiny2": ["destiny2.exe"],
    "helldivers2": ["helldivers2.exe"],
    "rust": ["RustClient.exe"],
    "warthunder": ["aces.exe"],
    "dbd": ["DeadByDaylight-Win64-Shipping.exe"],
    "thefinals": ["Discovery.exe"],
    "battlefield2042": ["bf2042.exe"],
    "brawlstars": ["com.supercell.brawlstars"],
    "freefire": ["com.dts.freefireth", "com.dts.freefiremax"],
    "mobilelegends": ["com.mobile.legends"],
    "diablo4": ["Diablo IV.exe"],
    "arenabreakoutinfinite": ["UAGame.exe"],
    "marathon": ["Marathon.exe"],
    "repo": ["REPO.exe"],
    "mistfallhunter": ["MistfallHunter.exe", "MistfallHunter-Win64-Shipping.exe"],
    "residentevilrequiem": ["re9.exe"],
    "stardewvalley": ["Stardew Valley.exe"],
    "mecchachameleon": ["PenguinHotel.exe", "PenguinHotel-Win64-Shipping.exe"],
    "minecraft": ["javaw.exe", "Minecraft.Windows.exe", "com.mojang.minecraftpe"],
    "warface": ["Game.exe"],
    "enlisted": ["enlisted.exe"],
    "worldofwarships": ["WorldOfWarships64.exe"],
    "pathofexile2": ["PathOfExileSteam.exe", "PathOfExile.exe"],
    "warframe": ["Warframe.x64.exe"],
    "genshin": ["GenshinImpact.exe", "YuanShen.exe"],
    "honkai": ["StarRail.exe"],
    "deltaforce": ["DeltaForceClient-Win64-Shipping.exe", "com.proxima.dfm"],
    "marvelrivals": ["Marvel-Win64-Shipping.exe"],
    "deadlock": ["project8.exe"],
    "atomicheart": ["AtomicHeart-Win64-Shipping.exe"],
    "stalcraft": ["stalcraft.exe", "STALCRAFT.exe"],
    "crossout": ["crossout.exe"],
    "lostark": ["LOSTARK.exe"],
    "blackdesert": ["BlackDesert64.exe"],
    "albion": ["Albion-Online.exe"],
    "eveonline": ["exefile.exe"],
    "dayz": ["DayZ_x64.exe"],
    "arma3": ["arma3_x64.exe"],
    "huntshowdown": ["HuntGame.exe"],
    "remnant2": ["Remnant2-Win64-Shipping.exe"],
    "palworld": ["Palworld-Win64-Shipping.exe"],
    "oncehuman": ["ONCE_HUMAN.exe"],
    "throneandliberty": ["TL.exe"],
    "escapefromduckov": ["EscapeFromDuckov.exe"],
}

TUNNEL_GAME_PROCESSES: dict[str, list[str]] = {
    # Supercell suspended access from Russia and Belarus. Mobile package names
    # are stable enough for Mihomo process matching in supported TUN clients.
    "brawlstars": ["com.supercell.brawlstars"],
    "clashofclans": ["com.supercell.clashofclans"],
    "clashroyale": ["com.supercell.clashroyale"],
    "boombeach": ["com.supercell.boombeach"],
    "hayday": ["com.supercell.hayday"],
    # EA officially lists Russia among regions where some or all titles may be
    # unavailable. Keep the catalog explicit so users opt in per profile.
    "apex": ["r5apex.exe"],
    "battlefield2042": ["bf2042.exe"],
    "battlefield6": ["bf6.exe"],
    "eafc25": ["FC25.exe"],
    "eafc26": ["FC26.exe"],
    "f125": ["F1_25.exe"],
    "nfsunbound": ["NeedForSpeedUnbound.exe"],
    "battlefront2": ["starwarsbattlefrontii.exe"],
}

# The Games rule is useful without hand-picking dozens of titles: games known
# to work from Russian IPs bypass the tunnel, while explicitly restricted
# titles stay protected. Explicit per-profile selections replace these sets.
DEFAULT_TUNNEL_GAMES = tuple(TUNNEL_GAME_PROCESSES)
DEFAULT_DIRECT_GAMES = tuple(game_id for game_id in DIRECT_GAME_PROCESSES if game_id not in TUNNEL_GAME_PROCESSES)

DIRECT_P2P_PROCESSES: dict[str, list[str]] = {
    "qbittorrent": ["qbittorrent.exe", "qbittorrent"],
    "transmission": ["transmission-qt.exe", "transmission-gtk", "transmission-daemon"],
    "deluge": ["deluge.exe", "deluge-gtk", "deluged"],
    "utorrent": ["uTorrent.exe"],
    "bittorrent": ["BitTorrent.exe"],
    "biglybt": ["BiglyBT.exe", "biglybt"],
    "tribler": ["tribler.exe", "tribler"],
    "frostwire": ["FrostWire.exe", "frostwire"],
}

DIRECT_RULE_META = {
    "block_malware": ("Фишинг и вредоносные сайты", "Опасные домены и фишинг."),
    "block_advertising": ("Реклама", "Блокирует выделенные домены рекламных сетей."),
    "quic_compatibility": ("Совместимость QUIC", "TCP вместо QUIC для выбранных сайтов."),
    "direct_ru_services": ("Госуслуги и операторы", "Госуслуги и связь напрямую."),
    "windows_geolocation": ("Геолокация Windows", "Только запросы Windows Location Services идут напрямую; остальной трафик остаётся в туннеле."),
    "block_privacy": ("Трекеры", "Блокирует стороннюю аналитику, профилирование, запись сессий и мобильную атрибуцию."),
    "direct_ru_sites": ("Российские сайты", "Домены РФ, российские сервисы и IP-адреса."),
    "direct_ru_banks": ("Банки и платежи", "Банки РФ, СБП, НСПК и финансовые сервисы."),
    "direct_ru_marketplaces": ("Магазины и маркетплейсы", "Маркетплейсы и крупные интернет-магазины."),
    "direct_local_network": ("Локальная сеть", "Роутеры, NAS, принтеры, умный дом и приватные адреса направляются напрямую."),
    "direct_downloads": ("Загрузки напрямую", "Крупные обновления ОС, драйверы, игровые файлы и пакеты загружаются без VPN."),
}

UDP_TUNNEL_EXCLUSION_CATALOG: dict[str, list[str]] = {
    "dns": ["DST-PORT,53,GATE.312"],
    "telegram": ["DOMAIN-SUFFIX,telegram.org,GATE.312", "DOMAIN-SUFFIX,t.me,GATE.312"],
    "discord": ["DOMAIN-SUFFIX,discord.com,GATE.312", "DOMAIN-SUFFIX,discord.gg,GATE.312", "DOMAIN-SUFFIX,discord.media,GATE.312"],
    "whatsapp": ["DOMAIN-SUFFIX,whatsapp.com,GATE.312", "DOMAIN-SUFFIX,whatsapp.net,GATE.312"],
    "signal": ["DOMAIN-SUFFIX,signal.org,GATE.312"],
    "zoom": ["DOMAIN-SUFFIX,zoom.us,GATE.312"],
    "meet": ["DOMAIN,meet.google.com,GATE.312"],
    "teams": ["DOMAIN-SUFFIX,teams.microsoft.com,GATE.312", "DOMAIN-SUFFIX,skype.com,GATE.312"],
    "apple": ["DOMAIN-SUFFIX,facetime.apple.com,GATE.312", "DOMAIN-SUFFIX,ess.apple.com,GATE.312"],
    "steam": ["DOMAIN-SUFFIX,steamcontent.com,GATE.312", "DOMAIN-SUFFIX,steamserver.net,GATE.312"],
    "ea": ["DOMAIN-SUFFIX,ea.com,GATE.312", "DOMAIN-SUFFIX,eaplay.com,GATE.312"],
    "supercell": ["DOMAIN-SUFFIX,supercell.com,GATE.312", "DOMAIN-SUFFIX,supercell.net,GATE.312"],
    "riot": ["DOMAIN-SUFFIX,riotgames.com,GATE.312", "DOMAIN-SUFFIX,playvalorant.com,GATE.312"],
    "epic": ["DOMAIN-SUFFIX,epicgames.com,GATE.312", "DOMAIN-SUFFIX,fortnite.com,GATE.312"],
    "xbox": ["DOMAIN-SUFFIX,xboxlive.com,GATE.312", "DOMAIN-SUFFIX,xboxservices.com,GATE.312"],
    "playstation": ["DOMAIN-SUFFIX,playstation.net,GATE.312", "DOMAIN-SUFFIX,playstation.com,GATE.312"],
    "nintendo": ["DOMAIN-SUFFIX,nintendo.net,GATE.312", "DOMAIN-SUFFIX,nintendo.com,GATE.312"],
    "battlenet": ["DOMAIN-SUFFIX,battle.net,GATE.312", "DOMAIN-SUFFIX,blizzard.com,GATE.312"],
}
DEFAULT_UDP_TUNNEL_EXCLUSIONS = ",".join(UDP_TUNNEL_EXCLUSION_CATALOG)


def configured_preset_rules(routing: dict[str, Any], setting: str) -> list[str]:
    raw = str(routing.get(f"{setting}_rules", "@default")).replace("\r", "")
    if raw.strip() == "@default":
        return DIRECT_RULE_PRESETS[setting]
    return [rule.strip() for rule in raw.split("\n") if rule.strip() and not rule.strip().startswith("#")]


def routing_rule_lists(values: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    routing = values or routing_settings()
    lists = [
        {
            "id": setting,
            "key": f"{setting}_rules",
            "title": DIRECT_RULE_META[setting][0],
            "description": DIRECT_RULE_META[setting][1],
            "default_rules": "\n".join(DIRECT_RULE_PRESETS[setting]),
            "available_rules": "\n".join(QUIC_AVAILABLE_RULES if setting == "quic_compatibility" else DIRECT_RULE_PRESETS[setting] + (PRIVACY_TELEMETRY_RULES if setting == "block_privacy" else [])),
            "using_default": str(routing.get(f"{setting}_rules", "@default")).strip() == "@default",
        }
        for setting in DIRECT_RULE_PRESETS
    ]
    lists.append({
        "id": "udp_tunnel_exclusions",
        "key": "udp_tunnel_exclusions_rules",
        "title": "Исключения UDP",
        "description": "Ресурсы, которые остаются в защищённом канале при включённом правиле UDP напрямую.",
        "default_rules": "\n".join(rule for rules in UDP_TUNNEL_EXCLUSION_CATALOG.values() for rule in rules),
        "using_default": str(routing.get("udp_tunnel_exclusions_rules", "@default")).strip() == "@default",
    })
    return lists


def udp_tunnel_exclusion_rules(routing: dict[str, Any]) -> list[str]:
    selected = str(routing.get("udp_tunnel_exclusions", DEFAULT_UDP_TUNNEL_EXCLUSIONS)).replace("\r", "").replace("\n", ",")
    rules: list[str] = []
    for resource_id in dict.fromkeys(value.strip().lower() for value in selected.split(",") if value.strip()):
        rules.extend(UDP_TUNNEL_EXCLUSION_CATALOG.get(resource_id, []))
    custom = str(routing.get("udp_tunnel_exclusions_rules", "")).replace("\r", "")
    rules.extend(rule.strip() for rule in custom.split("\n") if rule.strip() and not rule.strip().startswith("#"))
    return list(dict.fromkeys(rules))


def process_rules(routing: dict[str, Any], selection_key: str, custom_key: str, catalog: dict[str, list[str]], target: str, default_ids: tuple[str, ...] = ()) -> list[str]:
    raw_selection = str(routing.get(selection_key, "")).replace("\r", "").replace("\n", ",").strip()
    # Stable ordering keeps unchanged exports and accepted channel-selection
    # digests identical when the manager restarts with a different hash seed.
    selected = default_ids if not raw_selection or raw_selection == "@default" else [value.strip().lower() for value in raw_selection.split(",") if value.strip()]
    processes: list[str] = []
    for game_id in dict.fromkeys(selected):
        processes.extend(catalog.get(game_id, []))
    custom = str(routing.get(custom_key, "")).replace("\r", "")
    processes.extend(value.strip() for value in custom.split("\n") if value.strip())
    rules: list[str] = []
    for process in dict.fromkeys(processes):
        if len(process) > 160 or "," in process or not re.fullmatch(r"[A-Za-z0-9._*? +()-]+", process):
            continue
        kind = "PROCESS-NAME-WILDCARD" if "*" in process or "?" in process else "PROCESS-NAME"
        rules.append(f"{kind},{process},{target}")
    return rules


def tunnel_game_rules(routing: dict[str, Any]) -> list[str]:
    if not routing.get("direct_games_enabled", False):
        return []
    return process_rules(routing, "tunnel_games", "tunnel_game_processes", TUNNEL_GAME_PROCESSES, "GATE.312", DEFAULT_TUNNEL_GAMES)


def direct_game_rules(routing: dict[str, Any], targets: dict[str, str] | None = None) -> list[str]:
    direct_all = bool(routing.get("direct_games_enabled", False))
    direct_udp = bool(routing.get("direct_games_udp_enabled", False))
    if not direct_all and not direct_udp:
        return []
    # Mihomo uses the first matching rule. Tunnel exclusions must therefore be
    # emitted before the catch-all UDP direct rule.
    targets = targets or {}
    rules: list[str] = [*routing_policy.route_library(udp_tunnel_exclusion_rules(routing), targets.get('preset:udp_tunnel_exclusions')),
                        *routing_policy.route_library(['NETWORK,UDP,DIRECT'], targets.get('preset:direct_games_udp_enabled'))] if direct_udp else []
    if not direct_all:
        return rules
    rules.extend(routing_policy.route_library(process_rules(routing, "direct_games", "direct_game_processes", DIRECT_GAME_PROCESSES, "DIRECT", DEFAULT_DIRECT_GAMES), targets.get('preset:direct_games_enabled')))
    return rules


def direct_p2p_rules(routing: dict[str, Any]) -> list[str]:
    if not routing.get("direct_p2p_enabled", False):
        return []
    return process_rules(routing, "direct_p2p_clients", "direct_p2p_processes", DIRECT_P2P_PROCESSES, "DIRECT")


def profile_rules(routing: dict[str, Any]) -> list[str]:
    rules: list[str] = []
    effective_policy = routing_policy.effective(routing)
    targets = routing_policy.library_targets(effective_policy)
    def routed(setting, lines):
        return routing_policy.route_library(lines, targets.get('preset:' + setting))
    # Local destinations must win over blocking and tunnel rules so that a
    # router, NAS or smart-home device never disappears behind the profile.
    if routing.get("direct_local_network", False):
        rules.extend(routed("direct_local_network", configured_preset_rules(routing, "direct_local_network")))
    personal = [
        str(rule).strip()
        for rule in routing.get("_personal_rule_lines", [])
        if str(rule).strip()
    ]
    # Explicit domain exceptions keep their priority. An application-wide
    # route (browser/player) must not bypass enabled ad/privacy protection.
    rules.extend(rule for rule in personal if not rule.startswith("PROCESS-"))
    for setting in ("block_malware", "block_advertising", "block_privacy", "quic_compatibility"):
        if routing.get(setting, False):
            rules.extend(routed(setting, configured_preset_rules(routing, setting)))
    if routing.get('quic_compatibility', False):
        rules.extend(routed('quic_compatibility', [quic_rule(domain) for domain in quic_domains(routing.get('quic_domains', ''))]))
    # Regional domain exceptions must win over a browser/application-wide VPN
    # route, for TCP and UDP alike. Keep explicit personal domain decisions and
    # security filters first; IP-based GEOIP bypasses retain their later priority.
    if routing.get('routing_scope') != 'selected':
        for setting in ('direct_ru_sites', 'direct_ru_banks', 'direct_ru_marketplaces', 'direct_ru_services'):
            if routing.get(setting, False):
                rules.extend(routed(setting, [rule for rule in configured_preset_rules(routing, setting)
                             if rule.startswith(('DOMAIN,', 'DOMAIN-SUFFIX,')) and rule.endswith(',DIRECT')]))
    rules.extend(rule for rule in personal if rule.startswith("PROCESS-"))
    rules.extend(service_rules(routing))
    for setting in DIRECT_RULE_PRESETS:
        if setting in {"direct_local_network", "block_malware", "block_advertising", "block_privacy", "quic_compatibility"}:
            continue
        if routing.get('routing_scope') == 'selected':
            continue  # Broad bypass presets belong to the VPN-by-default mode.
        if routing.get(setting, False):
            rules.extend(routed(setting, configured_preset_rules(routing, setting)))
    # Tunnel-required games win over both process-level DIRECT and the global
    # UDP bypass when a user accidentally enables overlapping rules.
    if routing.get('routing_scope') != 'selected':
        rules.extend(tunnel_game_rules(routing))
        rules.extend(direct_game_rules(routing, targets))
        rules.extend(routed('direct_p2p_enabled', direct_p2p_rules(routing)))
    rules.extend(routing_policy.rules(effective_policy, mode=connection_mode(routing), os=routing.get('_device_os')))
    raw_rules = str(routing.get("rules", "")).replace("\r", "")
    rules.extend(rule.strip() for rule in raw_rules.split("\n") if rule.strip() and not rule.strip().startswith("#"))
    if routing.get('connection_mode') == 'proxy':
        # Keep saved application choices for TUN, but do not export inert rules.
        rules = [rule for rule in rules if not rule.startswith('PROCESS-') and '(PROCESS-' not in rule]
    return list(dict.fromkeys(rules))


def profile_final_rules(routing: dict[str, Any]) -> list[str]:
    rules = profile_rules(routing)
    if routing.get('routing_scope') == 'selected':
        if any(rule.startswith('MATCH,') and rule != 'MATCH,DIRECT' for rule in rules):
            raise HTTPException(status_code=422, detail='Режим «Только выбранное» несовместим с пользовательским MATCH через VPN. Измените общее правило маршрутизации.')
        return list(dict.fromkeys([*rules, 'MATCH,DIRECT']))
    return [*rules, f'MATCH,{MIHOMO_PROXY_GROUP}']


DNS_SETTINGS_FILE = SETTINGS_ROOT / f"{DNS_MODULE_ID}.json"
ROUTING_SETTINGS_FILE = SETTINGS_ROOT / f"{ROUTING_MODULE_ID}.json"
PRESET_SETTINGS_FILE = SETTINGS_ROOT / "profile-presets.json"
PERSONAL_RULES_FILE = SETTINGS_ROOT / "personal-rules.json"


def default_profile_presets() -> list[dict[str, Any]]:
    return json.loads(Path(__file__).with_name("default-profile-presets.json").read_text(encoding="utf-8"))


def validate_profile_presets(values: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    for index, value in enumerate(values[:12]):
        preset_id = str(value.get("id") or f"preset-{index + 1}")
        if not re.fullmatch(r"[a-z0-9-]{1,32}", preset_id) or preset_id in used_ids:
            raise HTTPException(status_code=422, detail="Preset id is invalid or duplicated")
        used_ids.add(preset_id)
        strategy = str(value.get("strategy", "fallback"))
        if strategy not in {"fallback", "url-test", "select"}:
            raise HTTPException(status_code=422, detail=f"Unsupported strategy for preset {preset_id}")
        components: list[dict[str, Any]] = []
        for component in value.get("components", []):
            component_id = str(component.get("id", ""))
            if component_id not in TRANSPORTS:
                raise HTTPException(status_code=422, detail=f"Unknown component in preset {preset_id}")
            is_cdn = bool(component.get("cdn", False))
            is_tls = bool(component.get("tls", False))
            protocol = str(component.get("xray_protocol", "vless"))
            if protocol not in xray_protocols.PROTOCOLS or (component_id != "transport-reality" and ("xray_protocol" in component or is_tls or is_cdn)):
                raise HTTPException(status_code=422, detail=f"Unsupported protocol in preset {preset_id}")
            if component_id == "transport-reality" and protocol != "vless" and not (is_tls or is_cdn):
                raise HTTPException(status_code=422, detail="VMess и Trojan требуют TLS или CDN")
            if is_cdn and is_tls:
                raise HTTPException(status_code=422, detail=f"VLESS route in preset {preset_id} cannot be TLS and CDN at the same time")
            transport = str(component.get("transport", ""))
            allowed_transports = {"xhttp", "websocket", "httpupgrade", "grpc"} if is_cdn or is_tls else {"xhttp", "raw", "grpc"}
            if transport and transport not in allowed_transports:
                raise HTTPException(status_code=422, detail=f"Unsupported VLESS transport in preset {preset_id}")
            components.append({"id": component_id, "cdn": is_cdn, "tls": is_tls, "transport": transport, "label": str(component.get("label", ""))[:80], **({"xray_protocol": protocol} if component_id == "transport-reality" else {})})
        if not components:
            raise HTTPException(status_code=422, detail=f"Preset {preset_id} has no connections")
        result.append({"id": preset_id, "name": str(value.get("name") or f"Preset {index + 1}")[:80], "description": str(value.get("description", ""))[:160], "strategy": strategy, "components": components})
    return result


def profile_presets(stored: Any = None) -> list[dict[str, Any]]:
    if stored is None:
        stored = load_json(PRESET_SETTINGS_FILE, None)
    if not isinstance(stored, list) or not stored:
        return default_profile_presets()
    return preset_catalog.migrate(validate_profile_presets(stored), validate_profile_presets(default_profile_presets()))


def dns_provider_options() -> list[dict[str, str]]:
    return [{"value": item["server"], "label": item["name"]} for item in DNS_PROVIDERS]


def dns_schema() -> list[dict[str, Any]]:
    path = SUBMODULE_ROOT / DNS_MODULE_ID / "manifest.json"
    value = load_json(path, {})
    settings = value.get("settings", []) if isinstance(value, dict) else []
    settings = settings if isinstance(settings, list) else []
    options = dns_provider_options()
    result: list[dict[str, Any]] = []
    for item in settings:
        if not isinstance(item, dict):
            continue
        item = dict(item)
        if item.get("key") in ("nameserver", "fallback", "direct_nameserver", "proxy_nameserver"):
            item["options"] = options
        result.append(item)
    return result


def dns_defaults() -> dict[str, Any]:
    values: dict[str, Any] = {}
    for item in dns_schema():
        if isinstance(item, dict) and item.get("key"):
            values[str(item["key"])] = item.get("default")
    return values


def dns_settings(stored: Any = None) -> dict[str, Any]:
    if stored is None:
        stored = load_json(DNS_SETTINGS_FILE, {})
    stored = {key: value for key, value in stored.items() if key != "_mutation"} if isinstance(stored, dict) else {}
    return {**dns_defaults(), **stored}


def client_dns_settings(routing: dict[str, Any], ech_enabled: bool = False, base: dict[str, Any] | None = None) -> dict[str, Any]:
    dns = dict(base if base is not None else dns_settings())
    # Missing per-profile values retain the former global behavior.
    dns['route_dns'] = bool(routing.get('route_dns', dns.get('route_dns', False)))
    dns['enhanced_mode'] = 'fake-ip' if bool(routing.get('dns_fake_ip', dns.get('enhanced_mode') == 'fake-ip')) else 'redir-host'
    dns['ipv6'] = bool(routing.get('dns_ipv6', dns.get('ipv6', False)))
    if dns['ipv6'] and not server_addresses.ipv6_egress_state()['available']:
        dns['ipv6'] = False
    dns['prefer_h3'] = bool(routing.get('dns_prefer_h3', dns.get('prefer_h3', False)))
    if routing.get('dns_secure') and not dns.get('route_dns'):
        dns.update(nameserver='https://cloudflare-dns.com/dns-query', fallback='https://dns.google/dns-query')
    if ech_enabled:
        for key, default in (('nameserver', 'https://cloudflare-dns.com/dns-query'), ('fallback', 'https://dns.google/dns-query')):
            if not str(dns.get(key, '')).startswith(('https://', 'tls://', 'quic://')):
                dns[key] = default
    try:
        validate_route_dns(dns)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return dns


def routing_settings(stored: Any = None) -> dict[str, Any]:
    if stored is None:
        stored = load_json(ROUTING_SETTINGS_FILE, {})
    stored = {key: value for key, value in stored.items() if key != "_mutation"} if isinstance(stored, dict) else {}
    # The former default was 180 seconds. Migrate only an untouched legacy
    # settings file; an explicit user value remains unchanged once the new
    # health-check fields have been saved.
    if stored.get("interval") == 180 and not any(key in stored for key in ("health_timeout", "max_failed_times", "tolerance")):
        stored = {**stored, "interval": 30}
    # These values used to be edited in Mihomo. Network ROUTES is now the
    # single source of truth; discard legacy copies from the policy response.
    stored.pop("preset_cdn_domain", None)
    stored.pop("preset_tls_domain", None)
    stored.pop("vless_max_connections_per_device", None)
    return yaml_profile_routing({**routing_defaults(), **stored})


def ensure_policy_settings() -> None:
    if not component_is_managed():
        return
    SETTINGS_ROOT.mkdir(parents=True, exist_ok=True)
    if not DNS_SETTINGS_FILE.exists():
        atomic_json(DNS_SETTINGS_FILE, dns_defaults())
    if not ROUTING_SETTINGS_FILE.exists():
        atomic_json(ROUTING_SETTINGS_FILE, routing_defaults())
    if not PRESET_SETTINGS_FILE.exists():
        atomic_json(PRESET_SETTINGS_FILE, default_profile_presets())
    if not PERSONAL_RULES_FILE.exists():
        atomic_json(PERSONAL_RULES_FILE, [])


def normalize_personal_rule(value: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    rule_id = str(value.get("id", ""))
    if not re.fullmatch(r"personal-[a-f0-9]{12}", rule_id):
        return None
    kind = str(value.get("kind", "domain"))
    if kind not in {"domain", "process"}:
        return None
    entries = [str(entry).strip() for entry in value.get("entries", []) if str(entry).strip()]
    return {
        "id": rule_id,
        "code": str(value.get("code", "PERS"))[:8],
        "title": str(value.get("title", "Персональное правило"))[:80],
        "description": str(value.get("description", ""))[:160],
        "kind": kind,
        "entries": entries[:200],
        "target": str(value.get("target", "GATE.312")) if value.get("target") in {"GATE.312", "DIRECT", "REJECT"} else "GATE.312",
        **({"_mutation": record} if (record := mutation_record(value)) else {}),
    }


def personal_rules() -> list[dict[str, Any]]:
    value = load_json(PERSONAL_RULES_FILE, [])
    if not isinstance(value, list):
        return []
    return [rule for entry in value if isinstance(entry, dict) and (rule := normalize_personal_rule(entry))]


def save_personal_rules(value: list[dict[str, Any]]) -> None:
    atomic_json(PERSONAL_RULES_FILE, value)


def validate_personal_rule(payload: PersonalRuleInput, rule_id: str | None = None) -> dict[str, Any]:
    code = payload.code.strip().upper()
    title = payload.title.strip()
    description = payload.description.strip()
    if not code or not re.fullmatch(r"[A-Z0-9_-]{1,8}", code):
        raise HTTPException(status_code=422, detail="Код персонального правила должен содержать 1–8 латинских символов")
    if not title:
        raise HTTPException(status_code=422, detail="Название персонального правила не может быть пустым")
    entries: list[str] = []
    for raw in payload.entries:
        entry = str(raw).strip()
        if not entry or entry in entries:
            continue
        if len(entry) > 160 or any(char in entry for char in "\r\n,"):
            raise HTTPException(status_code=422, detail="Значения правила должны быть указаны по одному в строке")
        if payload.kind == "domain":
            entry = entry.removeprefix("*.").lower()
            if not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", entry):
                raise HTTPException(status_code=422, detail=f"Некорректный домен: {entry}")
        elif not re.fullmatch(r"[A-Za-z0-9._*? +()\-]+", entry):
            raise HTTPException(status_code=422, detail=f"Некорректное имя процесса: {entry}")
        if entry in entries:
            continue
        entries.append(entry)
    if not entries:
        raise HTTPException(status_code=422, detail="Добавьте хотя бы один домен или процесс")
    return {
        "id": rule_id or f"personal-{uuid.uuid4().hex[:12]}",
        "code": code,
        "title": title,
        "description": description,
        "kind": payload.kind,
        "entries": entries,
        "target": payload.target,
    }


def personal_rules_for_device(profile: dict[str, Any], device_id: str) -> list[dict[str, Any]]:
    device = next((entry for entry in profile.get("devices", []) if str(entry.get("id")) == device_id), {})
    selected = {str(rule_id) for rule_id in device.get("personal_rule_ids", []) if str(rule_id)}
    return [rule for rule in personal_rules() if rule["id"] in selected]


def personal_rule_lines(rule: dict[str, Any]) -> list[str]:
    kind = str(rule.get("kind", "domain"))
    target = str(rule.get("target", "GATE.312"))
    if kind == "process":
        return [f"{'PROCESS-NAME-WILDCARD' if any(char in entry for char in '*?') else 'PROCESS-NAME'},{entry},{target}" for entry in rule.get("entries", [])]
    return [f"DOMAIN-SUFFIX,{entry},{target}" for entry in rule.get("entries", [])]


def personal_rule_lines_for_device(profile: dict[str, Any], device_id: str, routing: dict[str, Any] | None = None) -> list[str]:
    targets = routing_policy.library_targets(routing_policy.effective(routing or {}))
    return [line for rule in personal_rules_for_device(profile, device_id)
            for line in routing_policy.route_library(personal_rule_lines(rule), targets.get('personal:' + rule['id']))]


def validate_personal_rule_ids(devices: list[dict[str, Any]]) -> None:
    known = {rule["id"] for rule in personal_rules()}
    for device in devices:
        selected = device.get("personal_rule_ids", [])
        if not isinstance(selected, list):
            raise HTTPException(status_code=422, detail="Список персональных правил устройства некорректен")
        if len(selected) != len(set(str(rule_id) for rule_id in selected)) or any(str(rule_id) not in known for rule_id in selected):
            raise HTTPException(status_code=422, detail="Одно из персональных правил устройства не найдено")


def validate_dns(values: dict[str, Any]) -> dict[str, Any]:
    definition = {
        str(item["key"]): item
        for item in dns_schema()
        if isinstance(item, dict) and item.get("key")
    }
    result = dns_settings()
    for key, raw in values.items():
        if key not in definition:
            raise HTTPException(status_code=422, detail=f"Unknown DNS setting: {key}")
        item = definition[key]
        kind = item.get("type", "text")
        if kind == "select":
            options = [option_value(option) for option in item.get("options", [])]
            if raw not in options:
                raise HTTPException(status_code=422, detail=f"Unsupported value for {key}")
            result[key] = raw
        elif kind == "boolean":
            if not isinstance(raw, bool):
                raise HTTPException(status_code=422, detail=f"{key} must be boolean")
            result[key] = raw
        else:
            value = str(raw).strip()
            if not value:
                raise HTTPException(status_code=422, detail=f"{key} cannot be empty")
            result[key] = value
    if result.get('ipv6') and not server_addresses.ipv6_egress_state()['available']:
        result['ipv6'] = False
    try:
        route_enabled = result.get('route_dns') or any(
            device_routing(profile, device['id']).get('route_dns', result.get('route_dns', False))
            for profile in profiles() for device in profile.get('devices', [])
        )
        validate_route_dns({**result, 'route_dns': bool(route_enabled)})
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return result


def auth_required(authorization: str | None = Header(default=None)) -> None:
    if not authorization or not authorization.startswith("Basic "):
        raise HTTPException(status_code=401, detail="Authentication required")
    try:
        decoded = base64.b64decode(authorization[6:], validate=True).decode("utf-8")
        username, password = decoded.split(":", 1)
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=401, detail="Invalid authorization")
    expected_user = os.getenv("ADMIN_USER", "admin")
    expected_password = os.getenv("ADMIN_PASSWORD", "")
    if not expected_password or not (
        hmac.compare_digest(username.encode("utf-8"), expected_user.encode("utf-8"))
        and hmac.compare_digest(password.encode("utf-8"), expected_password.encode("utf-8"))
    ):
        raise HTTPException(status_code=401, detail="Invalid credentials")


def component_is_managed() -> bool:
    management = ComponentRegistry(DATA_ROOT.parent).management("mihomo")
    return management["state"] == "managed" and not management.get("retained")


def require_mihomo_management(_: None = Depends(auth_required)) -> None:
    try:
        ComponentRegistry(DATA_ROOT.parent).require_managed("mihomo")
    except RegistryError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


def require_mihomo_mutation(_: None = Depends(auth_required)):
    try:
        with application_operation.short_mutation(DATA_ROOT.parent):
            require_mihomo_management()
            yield
    except application_operation.OperationConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


def require_mihomo_admission(request: Request, _: None = Depends(auth_required)):
    try:
        identity = request.headers.get("X-Operation-ID")
        if identity and application_operation.read(DATA_ROOT.parent / "operations" / f"{application_operation.operation_id(identity)}.json"):
            return
        require_mihomo_management()
        action = ('mihomo-profile-create' if request.method == 'POST' and request.url.path == '/api/mihomo/profiles'
                  else 'mihomo-profile-update' if request.method == 'PATCH' and re.fullmatch(r'/api/mihomo/profiles/[^/]+', request.url.path)
                  else None)
        application_operation.require_recovery_clear(DATA_ROOT.parent, action)
    except application_operation.OperationConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except ValueError:
        raise HTTPException(status_code=422, detail="Некорректный идентификатор операции") from None


@app.get("/api/mihomo/action", dependencies=[Depends(auth_required)])
def get_action() -> dict[str, Any]:
    return get_action_payload()


@app.get("/api/mihomo/routing/schema", dependencies=[Depends(auth_required)])
def get_routing_schema() -> dict[str, Any]:
    stored = load_json(ROUTING_SETTINGS_FILE, {})
    stored_presets = load_json(PRESET_SETTINGS_FILE, [])
    values = routing_settings(stored)
    presets = profile_presets(stored_presets)
    return {"schema": routing_schema(), "values": values, "revision": module_settings_revision(ROUTING_MODULE_ID, values),
            "server_ipv6": server_addresses.ipv6_egress_state(),
            "structured_policy_schema": routing_policy.Policy.model_json_schema(), "routing_library_supported": True,
            "last_operation_id": mutation_record(stored).get("id"),
            "presets": presets, "presets_revision": collection_revision("presets", presets),
            "presets_last_operation_id": mutation_record(stored_presets).get("id"),
            "rule_lists": routing_rule_lists(values), "personal_rules": [public_personal_rule(rule) for rule in personal_rules()]}


def collection_revision(kind: str, value: Any) -> str:
    return hashlib.sha256(json.dumps({"kind": kind, "value": value}, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def module_settings_operation_id(module_id: str, values: dict[str, Any]) -> str | None:
    record = mutation_record(load_json(SETTINGS_ROOT / f"{module_id}.json", {}))
    # Values and receipt can be observed on opposite sides of another writer.
    # Publish a receipt only when its stored digest matches these exact values.
    if record.get("hash") == collection_revision(f"module-settings:{module_id}", values):
        return record["id"]
    return None


def mutation_record(value: Any) -> dict[str, str]:
    if isinstance(value, list):
        value = value[0] if value else {}
    record = value.get("_mutation", {}) if isinstance(value, dict) else {}
    if (not isinstance(record, dict) or not isinstance(record.get("id"), str) or not isinstance(record.get("hash"), str)
            or not re.fullmatch(r"[a-f0-9]{32}", record["id"]) or not re.fullmatch(r"[a-f0-9]{64}", record["hash"])):
        return {}
    return {"id": record["id"], "hash": record["hash"]}


def mutation_metadata(kind: str, payload: BaseModel) -> dict[str, Any]:
    return {"_mutation": {"id": payload.operation_id, "hash": collection_revision(kind, payload.model_dump(exclude={"operation_id"}))}} if payload.operation_id else {}


def mutation_replayed(value: Any, kind: str, payload: BaseModel) -> bool:
    record = mutation_record(value)
    if not payload.operation_id or record.get("id") != payload.operation_id:
        return False
    if record != mutation_metadata(kind, payload)["_mutation"]:
        raise HTTPException(status_code=409, detail="Идентификатор сохранения уже использован для другого запроса")
    return True


def public_personal_rule(rule: dict[str, Any]) -> dict[str, Any]:
    values = {key: value for key, value in rule.items() if key != "_mutation"}
    return {**values, "revision": collection_revision("personal-rule", values),
            **({"last_operation_id": record["id"]} if (record := mutation_record(rule)) else {})}


@app.post("/api/mihomo/routing/personal-rules", dependencies=[Depends(require_mihomo_mutation)])
@serialized_profile_mutation
def create_personal_rule(payload: PersonalRuleInput) -> dict[str, Any]:
    rules = personal_rules()
    for existing in rules:
        if mutation_replayed(existing, "personal-create", payload):
            return public_personal_rule(existing)
    rule = validate_personal_rule(payload)
    rule.update(mutation_metadata("personal-create", payload))
    rules.append(rule)
    save_personal_rules(rules)
    return public_personal_rule(rule)


@app.patch("/api/mihomo/routing/personal-rules/{rule_id}", dependencies=[Depends(require_mihomo_mutation)])
@serialized_profile_mutation
def update_personal_rule(rule_id: str, payload: PersonalRuleInput) -> dict[str, Any]:
    rules = personal_rules()
    index = next((index for index, rule in enumerate(rules) if rule["id"] == rule_id), None)
    if index is None:
        raise HTTPException(status_code=404, detail="Персональное правило не найдено")
    if mutation_replayed(rules[index], f"personal-update:{rule_id}", payload):
        return public_personal_rule(rules[index])
    if payload.expected_revision is not None and payload.expected_revision != public_personal_rule(rules[index])["revision"]:
        raise HTTPException(status_code=409, detail="Персональное правило изменилось. Загрузите актуальные данные перед сохранением")
    rule = validate_personal_rule(payload, rule_id)
    rule.update(mutation_metadata(f"personal-update:{rule_id}", payload))
    rules[index] = rule
    save_personal_rules(rules)
    return public_personal_rule(rule)


@serialized_profile_mutation
def delete_personal_rule(rule_id: str) -> dict[str, Any]:
    rules = personal_rules()
    if not any(rule["id"] == rule_id for rule in rules):
        return {"removed": rule_id, "already_removed": True}
    data = profiles()
    changed = False
    for profile in data:
        for device in profile.get("devices", []):
            selected = device.get("personal_rule_ids", [])
            if rule_id in selected:
                device["personal_rule_ids"] = [value for value in selected if value != rule_id]
                changed = True
    # One durable snapshot covers the rule and all references. No listener or
    # service changes are needed for a client-side routing rule.
    with profile_runtime_transaction(set(), include_personal_rules=True):
        save_personal_rules([rule for rule in rules if rule["id"] != rule_id])
        if changed:
            save_profiles(data)
    return {"removed": rule_id}


@app.patch("/api/mihomo/routing/presets", dependencies=[Depends(require_mihomo_mutation)])
@serialized_profile_mutation
def patch_profile_presets(patch: PresetSettingsPatch) -> dict[str, Any]:
    if mutation_replayed(load_json(PRESET_SETTINGS_FILE, []), "presets", patch):
        presets = profile_presets()
        return {"presets": presets, "revision": collection_revision("presets", presets), "last_operation_id": patch.operation_id}
    if patch.expected_revision is not None and patch.expected_revision != collection_revision("presets", profile_presets()):
        raise HTTPException(status_code=409, detail="Пресеты изменились. Загрузите актуальные данные перед сохранением")
    next_presets = validate_profile_presets(patch.presets)
    stored = deepcopy(next_presets)
    stored[0].update(mutation_metadata("presets", patch))
    atomic_json(PRESET_SETTINGS_FILE, stored)
    return {"presets": next_presets, "revision": collection_revision("presets", next_presets), "last_operation_id": patch.operation_id}


def validated_routing_patch(patch: ModuleSettingsPatch) -> dict[str, Any]:
    check_module_settings_revision(ROUTING_MODULE_ID, patch.expected_revision)
    next_values = validate_routing({key: value for key, value in patch.values.items() if key != "tunnel_privacy"}, current=routing_settings())
    if next_values.get('structured_policy') == '@inherit': next_values.pop('structured_policy')
    if any(key in patch.values for key in ('structured_policy', routing_policy.SELECTION_KEY, 'strategy', 'load_balance_strategy')):
        for item in profiles(): validate_client_capabilities(normalize_profile(deepcopy(item)), defaults=next_values)
    return next_values


@app.post("/api/mihomo/routing/validate", dependencies=[Depends(auth_required)])
@serialized_profile_mutation
def preview_routing_settings(patch: ModuleSettingsPatch) -> dict[str, Any]:
    validated_routing_patch(patch)
    return {"valid": True}


@app.patch("/api/mihomo/routing/settings", dependencies=[Depends(require_mihomo_mutation)])
@serialized_profile_mutation
def patch_routing_settings(patch: ModuleSettingsPatch) -> dict[str, Any]:
    if mutation_replayed(load_json(ROUTING_SETTINGS_FILE, {}), "routing", patch):
        return get_routing_schema()
    next_values = validated_routing_patch(patch)
    atomic_json(ROUTING_SETTINGS_FILE, {**next_values, **mutation_metadata("routing", patch)})
    return get_routing_schema()


@app.get("/api/mihomo/dns/settings", dependencies=[Depends(auth_required)])
def get_dns_settings() -> dict[str, Any]:
    stored = load_json(DNS_SETTINGS_FILE, {})
    values = dns_settings(stored)
    return {"schema": dns_schema(), "values": values, "revision": module_settings_revision(DNS_MODULE_ID, values),
            "server_ipv6": server_addresses.ipv6_egress_state(), "last_operation_id": mutation_record(stored).get("id")}


@app.patch("/api/mihomo/dns/settings", dependencies=[Depends(require_mihomo_mutation)])
@serialized_profile_mutation
def patch_dns_settings(patch: ModuleSettingsPatch) -> dict[str, Any]:
    if mutation_replayed(load_json(DNS_SETTINGS_FILE, {}), "dns", patch):
        return get_dns_settings()
    check_module_settings_revision(DNS_MODULE_ID, patch.expected_revision)
    next_values = validate_dns(patch.values)
    SETTINGS_ROOT.mkdir(parents=True, exist_ok=True)
    atomic_json(DNS_SETTINGS_FILE, {**next_values, **mutation_metadata("dns", patch)})
    return get_dns_settings()


def public_endpoint() -> str:
    # A panel hostname may intentionally be proxied by Cloudflare. Direct TLS
    # records must be compared with the VPS address, not with the proxy edge.
    for key in ("PUBLIC_IPV4", "PUBLIC_IP", "PUBLIC_ENDPOINT"):
        value = os.getenv(key, "").strip()
        if value:
            return value
    return "SERVER_IP"


def direct_tls_domain_ready(domain: str) -> bool:
    try:
        target = {row[4][0] for row in socket.getaddrinfo(domain, 443, type=socket.SOCK_STREAM)}
        endpoint = public_endpoint().strip("[]")
        try:
            ipaddress.ip_address(endpoint)
            expected = {endpoint}
        except ValueError:
            expected = {row[4][0] for row in socket.getaddrinfo(endpoint, 443, type=socket.SOCK_STREAM)}
        return bool(target & expected)
    except socket.gaierror:
        return False


def mihomo_route_endpoint_ready(kind: str, domain: str) -> bool:
    """Accept only an address confirmed by the shared Network ROUTES store."""
    try:
        stored = json.loads(NETWORK_ENDPOINTS_FILE.read_text(encoding="utf-8")) if NETWORK_ENDPOINTS_FILE.exists() else {}
        route_kind = {"cdn": "cdn", "tls": "tls_relay", "udp": "udp_relay"}[kind]
        registry = network_routes.migrate(stored)
        if network_routes.retired(registry, route_kind, domain):
            return False
    except (OSError, ValueError, KeyError, TypeError):
        return False
    binding = network_routes.active_binding(registry, route_kind, domain)
    if not network_routes.binding_ready(binding):
        return False
    try:
        proof = binding["check"].get("proof") or {}
        paths = network_probe.scoped_source_paths(proof.get("producer", "direct_vless"), route_kind, proof.get("consumer_id", ""),
            direct_paths={"config": DIRECT_VLESS_ENV.with_name("config.json"), "environment": DIRECT_VLESS_ENV, "clients": NETWORK_ENDPOINTS_FILE.with_name("clients.json")},
            mihomo_root=CONFIG_ROOT, data_root=NETWORK_ENDPOINTS_FILE.parent,
            quic_roots={name: DIRECT_VLESS_ENV.parent.parent / name for name in ("tuic", "hysteria2")})
        return network_probe.evidence_current(binding["check"], paths, binding=binding, key_root=NETWORK_ENDPOINTS_FILE.parent)
    except (OSError, ValueError, KeyError, TypeError):
        return False


def module_is_installed(module_id: str) -> bool:
    return bool(state()["modules"].get(module_id))


def module_is_ready(module_id: str) -> bool:
    enabled = module_is_installed(module_id)
    service = SERVICE_BY_MODULE.get(module_id)
    if service:
        return enabled and systemctl_active(service)
    return enabled


def apt_package_versions(package: str) -> tuple[str, str]:
    # Version discovery is not live telemetry. Serialize refreshes across tabs;
    # package/module mutations invalidate the cache immediately.
    if profile_mutation_lock.locked():
        # Installation/update checks must see the package just written by apt.
        return _apt_package_versions(package)
    with apt_versions_lock:
        cached = apt_versions_cache.get(package)
        if cached and time.monotonic() < cached[0]:
            return cached[1]
        result = _apt_package_versions(package)
        apt_versions_cache[package] = (time.monotonic() + 60, result)
        return result


def _apt_package_versions(package: str) -> tuple[str, str]:
    """Return (installed, candidate) versions for an apt package. Mirrors
    api/main.py's helper of the same name (separate process, no shared
    import)."""
    # LC_ALL=C: a non-English locale (this server runs ru_RU) makes
    # apt-cache policy print "Установлен:"/"Кандидат:" instead of
    # "Installed:"/"Candidate:", which the parsing below would silently
    # never match, leaving both versions permanently blank.
    output = run("env", "LC_ALL=C", "apt-cache", "policy", package).stdout
    installed = candidate = ""
    for line in output.splitlines():
        line = line.strip()
        if line.startswith("Installed:"):
            installed = line.split(":", 1)[1].strip()
        elif line.startswith("Candidate:"):
            candidate = line.split(":", 1)[1].strip()
    return "" if installed == "(none)" else installed, "" if candidate == "(none)" else candidate


def awg_packages_current() -> bool:
    for package in ("amneziawg", "amneziawg-tools", "amneziawg-dkms"):
        installed, candidate = apt_package_versions(package)
        if not installed or not candidate or installed != candidate:
            return False
    return True


def version_major(value: str) -> str:
    match = re.match(r"\d+", value.split(":")[-1])
    return match.group(0) if match else ""


def xray_installed_version(binary: Path) -> str:
    if not binary.is_file():
        return ""
    output = run(str(binary), "version").stdout
    return xray_core.version(output)


def singbox_installed_version() -> str:
    if not SINGBOX_BIN.is_file():
        return ""
    output = run(str(SINGBOX_BIN), "version").stdout
    match = re.search(r"\bversion\s+v?(\d+\.\d+\.\d+)\b", output, re.IGNORECASE)
    return match.group(1) if match else ""


def awg_installed_version() -> str:
    module = run("modinfo", "-F", "version", "amneziawg", check=False).stdout
    match = re.search(r"\bv?(\d+\.\d+\.\d+)\b", module)
    if match:
        return match.group(1)
    if not shutil.which("awg"):
        return ""
    output = run("awg", "--version").stdout
    match = re.search(r"\bv?(\d+\.\d+\.\d+)\b", output)
    return match.group(1) if match else ""


def github_latest_tag(repo: str) -> str:
    cached = github_release_cache.get(repo)
    if cached and time.time() - cached["_cached_at"] < 3600:
        return cached["tag"]
    if not github_release_lock.acquire(blocking=False):
        return cached["tag"] if cached else ""
    try:
        output = run(
            "curl", "--silent", "--show-error", "--connect-timeout", "3", "--max-time", "6",
            f"https://api.github.com/repos/{repo}/releases/latest",
        ).stdout
        tag = ""
        try:
            tag = str(json.loads(output).get("tag_name", "")).lstrip("v")
        except (ValueError, json.JSONDecodeError):
            pass
        if tag:
            github_release_cache[repo] = {"tag": tag, "_cached_at": time.time()}
            return tag
        latest_url = run(
            "curl", "--silent", "--show-error", "--location", "--connect-timeout", "3", "--max-time", "8",
            "--output", "/dev/null", "--write-out", "%{url_effective}",
            f"https://github.com/{repo}/releases/latest",
        ).stdout
        fallback_tag = latest_url.rstrip("/").rsplit("/", 1)[-1].lstrip("v")
        if re.fullmatch(r"[0-9][0-9A-Za-z._-]*", fallback_tag):
            github_release_cache[repo] = {"tag": fallback_tag, "_cached_at": time.time()}
            return fallback_tag
        return cached["tag"] if cached else ""
    finally:
        github_release_lock.release()


def module_version_info(module_id: str, info: dict[str, Any], installed: bool) -> dict[str, Any]:
    package = str(info.get("package", ""))
    update_available_override: bool | None = None
    if module_id == "transport-awg":
        installed_package, candidate_package = apt_package_versions(package)
        installed_version = awg_installed_version() if installed else ""
        available_version = ""
        update_available_override = bool(installed and not awg_packages_current())
    elif package:
        installed_version, available_version = apt_package_versions(package)
        if not installed:
            installed_version = ""
    elif module_id == "transport-reality":
        installed_version = xray_installed_version(REALITY_XRAY_BIN) if installed else ""
        available_version = xray_installed_version(xray_core.BUNDLED_BINARY)
    elif module_id in {"transport-hysteria2", "transport-tuic"}:
        installed_version = singbox_installed_version() if installed else ""
        available_version = github_latest_tag(SINGBOX_GITHUB_REPO)
        update_available_override = newer_release(installed_version, available_version)
    elif module_id == "transport-snell":
        # The component ships with the application; its engine is the managed
        # Mihomo core, updated through the existing core update workflow.
        available_version = str(info.get("version", ""))
        installed_version = available_version if installed else ""
        update_available_override = False
    else:
        installed_version = available_version = ""
    update_available = update_available_override if update_available_override is not None else bool(installed_version and available_version and installed_version != available_version)
    update_breaking = update_available and version_major(installed_version) != version_major(available_version)
    return {
        "installed_version": installed_version,
        "available_version": available_version,
        "update_available": update_available,
        "update_breaking": update_breaking,
    }


def module_payload(module_id: str) -> dict[str, Any]:
    info = manifest(module_id)
    settings = effective_module_settings(module_id)
    installed = module_is_installed(module_id)
    service = SERVICE_BY_MODULE.get(module_id)
    return {
        **info,
        "installable": info.get("installable", True) is True,
        "installed": installed,
        "active": systemctl_active(service) if service else installed,
        "service": service or "",
        "settings_values": settings,
        "settings_revision": module_settings_revision(module_id, settings),
        "last_settings_operation_id": module_settings_operation_id(module_id, settings),
        **module_version_info(module_id, info, installed),
    }


class ModulePortConflict(RuntimeError):
    """A safe, actionable conflict message without command output or credentials."""


FIXED_UDP_MODULES = ("transport-wg", "transport-awg", "transport-hysteria2", "transport-tuic")
MODULE_LISTENERS = {**{module: ("port", {"udp"}) for module in FIXED_UDP_MODULES},
                    "transport-reality": ("api_port", {"tcp"})}


def reserved_module_ports(protocols: set[str], exclude: str | None = None) -> set[int]:
    """Persisted listeners remain reserved even while their services are stopped."""
    return port_allocation.reserved_ports(protocols, f"mihomo:{exclude}" if exclude else None)


def unavailable_module_ports(protocols: set[str], exclude: str | None = None) -> set[int]:
    listeners = run("ss", "-Hanut")
    if listeners.returncode:
        raise RuntimeError("Не удалось проверить занятые TCP/UDP-порты сервера")
    ports = reserved_module_ports(protocols, exclude)
    for line in listeners.stdout.splitlines():
        fields = line.split()
        if len(fields) < 5 or fields[0] not in {"tcp", "udp"}:
            raise RuntimeError("Не удалось прочитать список TCP/UDP-портов сервера")
        if fields[0] in protocols:
            try:
                ports.add(int(fields[4].rsplit(":", 1)[1]))
            except ValueError as exc:
                raise RuntimeError("Не удалось прочитать список TCP/UDP-портов сервера") from exc
    return ports


def free_module_port(start: int, protocols: set[str], exclude: str | None = None,
                     used: set[int] | None = None, count: int = 4000, wrap: bool = False,
                     owner: str | None = None) -> int:
    if owner:
        return port_allocation.allocate(owner, start, protocols, used=used, count=count,
                                        snapshot=lambda: unavailable_module_ports(protocols, exclude))
    occupied = unavailable_module_ports(protocols, exclude) | (used or set())
    ranges = [(start, min(start + count, 65536))]
    if wrap:
        ranges.append((1024, start))
    for lower, upper in ranges:
        for port in range(lower, upper):
            if port not in occupied:
                return port
    raise ModulePortConflict("Нет свободных портов в выбранном диапазоне. Измените начальный порт в настройках модуля.")


def check_module_port(module_id: str, port: int) -> None:
    if module_id not in MODULE_LISTENERS:
        return
    _, protocols = MODULE_LISTENERS[module_id]
    protocol = "/".join(sorted(protocols)).upper()
    if port in reserved_module_ports(protocols, exclude=module_id):
        raise ModulePortConflict(f"{protocol}-порт {port} зарезервирован другим компонентом Mihomo.")
    if module_id in {"transport-hysteria2", "transport-tuic"}:
        check_quic_port(module_id, port)
        return
    if module_id == "transport-reality":
        config = load_json(CONFIG_ROOT / "reality" / "config.json", {})
        if systemctl_active(SERVICE_BY_MODULE[module_id]) and any(
            item.get("tag") == "api" and item.get("port") == port for item in config.get("inbounds", [])
        ):
            return
        if port in unavailable_module_ports(protocols, exclude=module_id):
            raise ModulePortConflict(f"TCP-порт {port} уже занят. Выберите свободный служебный порт VLESS.")
        return
    # WireGuard listeners live in the kernel, not in the service's process tree.
    tool, interface = ("wg", "mh-wg0") if module_id == "transport-wg" else ("awg", "mh-awg0")
    if systemctl_active(SERVICE_BY_MODULE[module_id]):
        current = run(tool, "show", interface, "listen-port")
        if current.returncode == 0 and current.stdout.strip() == str(port):
            return
    if port in unavailable_module_ports({"udp"}, exclude=module_id):
        raise ModulePortConflict(f"UDP-порт {port} уже занят. Выберите свободный порт в настройках модуля Mihomo.")


def prepare_module_port(module_id: str) -> None:
    if module_id not in MODULE_LISTENERS:
        return
    key, protocols = MODULE_LISTENERS[module_id]
    values = module_settings(module_id)
    conflict = False
    try:
        check_module_port(module_id, int(values[key]))
    except ModulePortConflict:
        # Never invalidate credentials already delivered to clients, including
        # the old generation retained during a profile transition.
        if module_id in FIXED_UDP_MODULES and any(connection.get("component") == module_id
               for profile in profiles()
               for connection in [*profile.get("connections", []), *profile.get("retiring_connections", [])]):
            raise
        if module_id in {"transport-hysteria2", "transport-tuic"} and quic_credentials(module_id):
            raise
        conflict = True
    try:
        values[key] = port_allocation.allocate(f"mihomo:{module_id}", int(values[key]), protocols,
            fixed=not conflict, allow_live=not conflict and systemctl_active(SERVICE_BY_MODULE[module_id]),
            snapshot=lambda: unavailable_module_ports(protocols, exclude=module_id))
    except port_allocation.PortConflict as exc:
        raise ModulePortConflict(str(exc)) from exc
    atomic_json(SETTINGS_ROOT / f"{module_id}.json", values)
    port_allocation.release(f"mihomo:{module_id}")


def check_quic_port(module_id: str, port: int) -> None:
    if module_id not in {"transport-hysteria2", "transport-tuic"}:
        return
    config = load_json(quic_root(module_id) / "config.json", {})
    if systemctl_active(SERVICE_BY_MODULE[module_id]) and any(
        inbound.get("type") == quic_module_name(module_id) and inbound.get("listen_port") == port
        for inbound in config.get("inbounds", [])
    ):
        return  # The running module already owns its configured port.
    listeners = run("ss", "-Huan", "sport", "=", f":{port}")
    if listeners.returncode:
        raise RuntimeError("Unable to check UDP listeners before installing the module")
    if listeners.stdout.strip():
        raise ModulePortConflict(
            f"UDP-порт {port} уже занят. Выберите свободный порт в настройках модуля Mihomo и повторите установку."
        )


def preflight_module(info: dict[str, Any]) -> None:
    module_id = info["id"]
    prepare_module_port(module_id)
    os_release: dict[str, str] = {}
    try:
        for line in Path("/etc/os-release").read_text(encoding="utf-8").splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                os_release[key] = value.strip().strip('"')
    except OSError as exc:
        raise RuntimeError("Unable to identify the server operating system") from exc

    supported = info.get("supported_os", [])
    if os_release.get("ID") not in supported:
        raise RuntimeError(f"Module does not support OS {os_release.get('ID', 'unknown')}")

    minimum_free_mb = int(info.get("minimum_free_mb", 128))
    free_mb = shutil.disk_usage("/opt").free // (1024 * 1024)
    if free_mb < minimum_free_mb:
        raise RuntimeError(f"Not enough free space: {free_mb} MB available, {minimum_free_mb} MB required")

    audit = run("dpkg", "--audit")
    if audit.stdout.strip() or audit.returncode:
        raise RuntimeError("dpkg has an unfinished operation; repair the package manager before installing modules")
    apt_check = run("apt-get", "-o", "DPkg::Lock::Timeout=300", "check")
    if apt_check.returncode:
        raise RuntimeError(apt_check.stderr.strip() or "APT package check failed")

    for package in info.get("preflight_packages", []):
        if not isinstance(package, str) or not re.fullmatch(r"[a-z0-9][a-z0-9.+-]*", package):
            raise RuntimeError("Module manifest contains an invalid package requirement")
        installed = run("dpkg-query", "-W", "-f=${db:Status-Status}", package).stdout.strip() == "installed"
        available = bool(run("apt-cache", "show", package).stdout.strip())
        if not installed and not available:
            raise RuntimeError(f"Required package {package} is unavailable in configured APT repositories")


def call_module_script(module_id: str, action: str, extra_env: dict[str, str] | None = None) -> None:
    script = SUBMODULE_ROOT / module_id / f"{action}.sh"
    if not script.is_file():
        raise RuntimeError(f"Missing {script.name} for {module_id}")
    env = os.environ.copy()
    env["MIHOMO_SETTINGS_FILE"] = str(SETTINGS_ROOT / f"{module_id}.json")
    env["MIHOMO_CORE_BIN"] = str(core_binary())
    if extra_env:
        env.update(extra_env)
    result = subprocess.run(
        ["bash", str(script)],
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=600,
        check=False,
    )
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip() or f"{module_id}: {action} failed")


def core_status() -> dict[str, Any]:
    manager_observation = observe_service("vps-control-mihomo-manager.service")
    runtime = manager_observation["runtime"]
    module_state = state()
    installed_modules = [module_id for module_id in KNOWN_MODULES if module_is_installed(module_id)]
    profile_items = profiles()
    credentials_count = sum(len(profile.get("connections", [])) for profile in profile_items)
    profiles_in_use = sum(
        1
        for profile in profile_items
        if profile.get("connections")
    )
    channels_in_use = sorted({
        str(channel)
        for profile in profile_items
        for connection in profile.get("connections", [])
        for channel in [str(connection.get("component", ""))]
        if channel in TRANSPORTS
    })
    core_version = ""
    core_build = ""
    if core_binary().is_file():
        result = run(str(core_binary()), "-v")
        core_build = (result.stdout or result.stderr).strip().splitlines()[0] if result.returncode == 0 else ""
        match = re.search(r"\bv?(\d+\.\d+\.\d+)\b", core_build)
        core_version = match.group(1) if match else core_build
    core_available_version = github_latest_tag(MIHOMO_GITHUB_REPO)
    return {
        "id": "mihomo",
        "name": "Mihomo",
        "active": True if runtime["state"] == "running" else False if runtime["state"] == "stopped" else None,
        "runtime": runtime,
        "recovery_required": (PROFILE_FILE.parent / "profile-recovery" / "manifest.json").exists(),
        "health": component_state.saved_health(DATA_ROOT.parent, "mihomo"),
        "installed": True,
        "version": core_version,
        "core_version": core_version,
        "core_build": core_build,
        "core_available_version": core_available_version,
        "core_update_via_release": False,
        "core_update_available": newer_release(core_version, core_available_version),
        "modules_installed": len(installed_modules),
        "modules_total": len(KNOWN_MODULES),
        "profiles": len(profile_items),
        "profiles_in_use": profiles_in_use,
        "credentials": credentials_count,
        "channels_in_use": channels_in_use,
        "channels_installed": len([item for item in TRANSPORTS if module_is_installed(item)]),
        "endpoint": public_endpoint(),
        "updated_at": module_state.get("updated_at", ""),
    }


@app.get("/api/protocols/mihomo/status", dependencies=[Depends(auth_required)])
def stable_protocol_status() -> dict[str, Any]:
    status = core_status()
    return {
        "protocol": "mihomo",
        "active": status["active"],
        "runtime": status["runtime"],
        "health": status["health"],
        "interface": "",
        "port": 0,
        "editable_settings": [],
        "diagnostics": {
            "state": "unchecked" if status["active"] is True else "unknown" if status["active"] is None else "unavailable",
            "summary": status["runtime"]["reason"],
        },
        "resources": {},
    }


@app.get("/api/mihomo/status", dependencies=[Depends(auth_required)])
def get_status() -> dict[str, Any]:
    return core_status()


@app.get("/api/mihomo/modules", dependencies=[Depends(auth_required)])
def get_modules() -> dict[str, Any]:
    order = [
        "transport-awg",
        "transport-wg",
        "transport-reality",
        "transport-shadowsocks",
        "transport-hysteria2",
        "transport-tuic",
        "transport-snell",
    ]
    return {"items": [module_payload(module_id) for module_id in order]}


@app.get("/api/mihomo/modules/{module_id}/settings", dependencies=[Depends(auth_required)])
def get_module_settings(module_id: str) -> dict[str, Any]:
    info = manifest(module_id)
    values = effective_module_settings(module_id)
    return {
        "id": module_id,
        "schema": info.get("settings", []),
        "values": values,
        "revision": module_settings_revision(module_id, values),
        "last_operation_id": module_settings_operation_id(module_id, values),
        "installed": module_is_installed(module_id),
    }


@module_mutation("module-settings")
def patch_module_settings(module_id: str, patch: ModuleSettingsPatch) -> dict[str, Any]:
    check_module_settings_revision(module_id, patch.expected_revision)
    previous_values = module_settings(module_id)
    next_values = validate_settings(module_id, patch.values)
    breaking_tunnel_keys = {"subnet", "port"} | ({"s1", "s2", "h1", "h2", "h3", "h4"} if module_id == "transport-awg" else set())
    if module_id in WG_CONFIG_BY_MODULE and any(next_values.get(key) != previous_values.get(key) for key in breaking_tunnel_keys):
        if any(connection.get("component") == module_id for profile in profiles()
               for connection in [*profile.get("connections", []), *profile.get("retiring_connections", [])]):
            raise HTTPException(status_code=409, detail="Настройка используется существующими подключениями. Изменение порта, подсети или handshake-параметров требует перехода на новые подключения")
    if module_id in {"transport-hysteria2", "transport-tuic"}:
        breaking_keys = {"port", "obfs"} if module_id == "transport-hysteria2" else {"port"}
        if any(next_values.get(key) != previous_values.get(key) for key in breaking_keys):
            consumers = any(connection.get("component") == module_id for profile in profiles()
                            for connection in [*profile.get("connections", []), *profile.get("retiring_connections", [])])
            if consumers or quic_credentials(module_id):
                raise HTTPException(status_code=409, detail="Настройка используется существующими подключениями. Изменение порта или обфускации требует перехода на новые подключения")
        if next_values.get("port") != previous_values.get("port") and module_is_installed(module_id) and shutil.which("ufw"):
            firewall = run("ufw", "status")
            if firewall.returncode != 0 or not firewall.stdout.startswith(("Status: active", "Status: inactive")):
                raise HTTPException(status_code=409, detail="Не удалось подтвердить состояние firewall. Изменение UDP-порта приостановлено")
            if firewall.stdout.startswith("Status: active"):
                raise HTTPException(status_code=409, detail="Смена UDP-порта при включённом UFW пока недоступна: откат правил firewall не гарантирован. Другие настройки доступны")
    port_key = MODULE_LISTENERS.get(module_id, (None, set()))[0]
    if port_key and next_values[port_key] != previous_values[port_key]:
        try:
            check_module_port(module_id, int(next_values[port_key]))
        except ModulePortConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
    runtime_candidate = None
    if module_id in WG_CONFIG_BY_MODULE and module_is_ready(module_id):
        from tunnel_settings import prepare
        try:
            runtime_candidate = prepare(sys.modules[__name__], module_id, previous_values, next_values)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
    elif module_id == "transport-reality" and module_is_installed(module_id):
        from reality_settings import prepare
        try:
            runtime_candidate = prepare(sys.modules[__name__], next_values)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
    elif module_id in {"transport-hysteria2", "transport-tuic"} and module_is_installed(module_id):
        from quic_settings import prepare
        try:
            runtime_candidate = prepare(sys.modules[__name__], module_id, previous_values, next_values)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
    snapshot = profile_runtime_transaction({module_id}, settings_modules={module_id}) if module_id in TRANSPORTS else nullcontext()
    with snapshot:
        return apply_module_settings(module_id, next_values, runtime_candidate)


def apply_module_settings(module_id: str, next_values: dict[str, Any], runtime_candidate=None) -> dict[str, Any]:
    SETTINGS_ROOT.mkdir(parents=True, exist_ok=True)
    identity = os.getenv("VPS_CONTROL_MIHOMO_OPERATION_ID", "")
    metadata = {"_mutation": {"id": identity, "hash": collection_revision(f"module-settings:{module_id}", next_values)}} if re.fullmatch(r"[a-f0-9]{32}", identity) else {}
    atomic_json(SETTINGS_ROOT / f"{module_id}.json", {**next_values, **metadata})
    # SS allocation starts affect only future listeners. Updating that setting
    # must not install packages, rewrite units or restart existing instances.
    should_apply = (module_id in {"transport-reality", "transport-hysteria2", "transport-tuic"} and runtime_candidate is not None) or (
        module_id not in {"transport-reality", "transport-shadowsocks", "transport-snell", "transport-hysteria2", "transport-tuic"} and module_id in TRANSPORTS and module_is_ready(module_id))
    if should_apply:
        write_action(f"module-settings:{module_id}", f"Применение настроек {manifest(module_id)['name']}…")
        try:
            if module_id in WG_CONFIG_BY_MODULE:
                if runtime_candidate is None:
                    raise RuntimeError("Состояние WG/AWG изменилось перед применением настроек")
                from tunnel_settings import apply
                apply(sys.modules[__name__], module_id, runtime_candidate)
            elif module_id == "transport-reality":
                from reality_settings import apply
                apply(sys.modules[__name__], runtime_candidate)
            elif module_id in {"transport-hysteria2", "transport-tuic"}:
                from quic_settings import apply
                apply(sys.modules[__name__], module_id, runtime_candidate)
            else:
                raise RuntimeError("Применение настроек компонента не поддерживается")
        except (RuntimeError, subprocess.TimeoutExpired) as exc:
            # The enclosing durable transaction restores exact saved files and
            # observed runtime, without replaying the installer after failure.
            if isinstance(exc, subprocess.TimeoutExpired):
                raise exc
            write_action(f"module-settings:{module_id}", str(exc), state="failed", progress=100)
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        write_action(f"module-settings:{module_id}", f"Настройки {manifest(module_id)['name']} применены", state="done", progress=100)
    return get_module_settings(module_id)


def start_module_operation(module_id: str, action: str, identity: str | None):
    name = f"mihomo-module-{action}:{module_id}"
    try:
        if not identity or not application_operation.read(DATA_ROOT.parent / "operations" / f"{application_operation.operation_id(identity)}.json"):
            require_mihomo_management()
            if action != "recover":
                manifest(module_id)
        from service_state import observe_service
        return application_operation.start(DATA_ROOT.parent, DATA_ROOT.parent / "application-action.json", name,
            [sys.executable, str(Path(__file__).resolve()), "--module-operation", action, module_id], subprocess.run,
            request_id=identity, properties=("--property=EnvironmentFile=/etc/vps-control/environment",), observe=observe_service)
    except application_operation.OperationConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except ValueError:
        raise HTTPException(status_code=422, detail="Некорректный идентификатор операции") from None
    except OSError:
        raise HTTPException(status_code=503, detail="Не удалось сохранить операцию Mihomo") from None


def start_profile_operation(action: str, payload: dict, identity: str | None):
    if identity is None and (legacy_id := payload.get("settings", {}).get("operation_id")):
        identity = legacy_id if re.fullmatch(r"[0-9a-f]{32}", legacy_id) else uuid.uuid5(uuid.NAMESPACE_URL, "mihomo:" + legacy_id).hex
    try:
        identity = application_operation.operation_id(identity)
        root = DATA_ROOT.parent
        with application_operation.locked(root):
            if not application_operation.read(root / "operations" / f"{identity}.json"):
                require_mihomo_management()
                application_operation.require_recovery_clear(root, f"mihomo-profile-{action}")
                if action == "module-settings":
                    check_module_settings_revision(payload["module_id"], payload["settings"].get("expected_revision"))
                elif action in {"create", "update"} and payload.get("settings", {}).get("connections") is not None:
                    # Reject a CDN/direct-TLS role conflict before accepting a
                    # background operation. The worker rechecks against live state.
                    validate_cdn_delivery(payload["settings"]["connections"], payload.get("profile_id"))
            path, digest = application_operation.persist_payload(root, identity, payload)
        return application_operation.start(root, root / "application-action.json", f"mihomo-profile-{action}",
            [sys.executable, str(Path(__file__).resolve()), "--profile-operation", action, str(path), digest], subprocess.run,
            request_id=identity, properties=("--property=EnvironmentFile=/etc/vps-control/environment",), observe=observe_service)
    except application_operation.OperationConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except ValueError:
        raise HTTPException(status_code=422, detail="Некорректный запрос операции") from None
    except OSError:
        raise HTTPException(status_code=503, detail="Не удалось сохранить запрос профиля") from None


@app.patch("/api/mihomo/modules/{module_id}/settings", status_code=202, dependencies=[Depends(require_mihomo_admission)])
def submit_module_settings(module_id: str, payload: ModuleSettingsPatch, operation_id: str | None = Header(default=None, alias="X-Operation-ID")):
    manifest(module_id)
    return start_profile_operation("module-settings", {"module_id": module_id, "settings": payload.model_dump()}, operation_id)


@app.post("/api/mihomo/profiles", status_code=202, dependencies=[Depends(require_mihomo_admission)])
def submit_profile_create(payload: ProfileCreate, operation_id: str | None = Header(default=None, alias="X-Operation-ID")):
    return start_profile_operation("create", {"settings": payload.model_dump()}, operation_id)


@app.post("/api/mihomo/profiles/{profile_id}/relays", status_code=202, dependencies=[Depends(require_mihomo_admission)])
def submit_profile_relays(profile_id: str, relay_revision: str = Header(alias="If-Match"), operation_id: str | None = Header(default=None, alias="X-Operation-ID")):
    try:
        relay_connection_control().checked(relay_revision)
    except application_operation.OperationConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except (ValueError, OSError):
        raise HTTPException(status_code=503, detail="Реестр Relay недоступен") from None
    return start_profile_operation("relay-prepare", {"profile_id": profile_id, "relay_revision": relay_revision}, operation_id)


@app.patch("/api/mihomo/profiles/{profile_id}", status_code=202, dependencies=[Depends(require_mihomo_admission)])
def submit_profile_update(profile_id: str, payload: ProfileUpdate, operation_id: str | None = Header(default=None, alias="X-Operation-ID")):
    if payload.expected_revision is not None:
        current = next((item for item in profiles() if item.get("id") == profile_id), None)
        if current is None:
            raise HTTPException(status_code=404, detail="Профиль не найден")
        if not payload.operation_id or current.get("last_operation_id") != payload.operation_id:
            check_profile_revision(current, payload.expected_revision)
    return start_profile_operation("update", {"profile_id": profile_id, "settings": payload.model_dump(exclude_unset=True)}, operation_id)


@app.delete("/api/mihomo/profiles/{profile_id}", status_code=202, dependencies=[Depends(require_mihomo_admission)])
def submit_profile_delete(profile_id: str, operation_id: str | None = Header(default=None, alias="X-Operation-ID"), payload: ProfileRevisionInput | None = None):
    if payload is not None:
        item = next((entry for entry in profiles() if entry.get("id") == profile_id), None)
        if item is not None: check_profile_revision(item, payload.expected_revision)
    return start_profile_operation("delete", {"profile_id": profile_id, **({"expected_revision": payload.expected_revision} if payload else {})}, operation_id)


@app.post("/api/mihomo/profiles/{profile_id}/subscription/rotate", status_code=202, dependencies=[Depends(require_mihomo_admission)])
def submit_subscription_rotation(profile_id: str, payload: ProfileRevisionInput, operation_id: str | None = Header(default=None, alias="X-Operation-ID")):
    item = next((entry for entry in profiles() if entry.get("id") == profile_id), None)
    if item is None:
        raise HTTPException(404, "Профиль не найден")
    if not operation_id or item.get("subscription_rotation_operation_id") != operation_id:
        check_profile_revision(item, payload.expected_revision)
    return start_profile_operation("subscription-rotate", {"profile_id": profile_id, "expected_revision": payload.expected_revision}, operation_id)


@app.delete("/api/mihomo/profiles/{profile_id}/devices/{device_id}", status_code=202, dependencies=[Depends(require_mihomo_admission)])
def submit_device_delete(profile_id: str, device_id: str, operation_id: str | None = Header(default=None, alias="X-Operation-ID")):
    return start_profile_operation("device-delete", {"profile_id": profile_id, "device_id": device_id}, operation_id)


@app.delete("/api/mihomo/routing/personal-rules/{rule_id}", status_code=202, dependencies=[Depends(require_mihomo_admission)])
def submit_personal_rule_delete(rule_id: str, operation_id: str | None = Header(default=None, alias="X-Operation-ID")):
    if not re.fullmatch(r"personal-[a-f0-9]{12}", rule_id):
        raise HTTPException(status_code=404, detail="Персональное правило не найдено")
    return start_profile_operation("personal-delete", {"rule_id": rule_id}, operation_id)


@app.post("/api/mihomo/reconciliation", status_code=202, dependencies=[Depends(require_mihomo_admission)])
def submit_reconciliation(operation_id: str | None = Header(default=None, alias="X-Operation-ID")):
    return start_profile_operation("reconcile", {}, operation_id)


@app.post("/api/mihomo/recovery", status_code=202, dependencies=[Depends(auth_required)])
def submit_profile_recovery(operation_id: str | None = Header(default=None, alias="X-Operation-ID")):
    return start_module_operation("profiles", "recover", operation_id)


@app.post("/api/mihomo/modules/{module_id}/install", status_code=202, dependencies=[Depends(auth_required)])
def submit_module_install(module_id: str, operation_id: str | None = Header(default=None, alias="X-Operation-ID")):
    return start_module_operation(module_id, "install", operation_id)


@app.delete("/api/mihomo/modules/{module_id}", status_code=202, dependencies=[Depends(auth_required)])
def submit_module_remove(module_id: str, operation_id: str | None = Header(default=None, alias="X-Operation-ID")):
    return start_module_operation(module_id, "remove", operation_id)


@app.post("/api/mihomo/modules/{module_id}/update", status_code=202, dependencies=[Depends(auth_required)])
def submit_module_update(module_id: str, operation_id: str | None = Header(default=None, alias="X-Operation-ID")):
    return start_module_operation(module_id, "update", operation_id)


@module_mutation("module-install")
def install_module(module_id: str) -> dict[str, Any]:
    info = manifest(module_id)
    if info.get("installable", True) is not True:
        raise HTTPException(status_code=409, detail="Module is not available for installation")
    if module_is_ready(module_id):
        return module_payload(module_id)
    try:
        preflight_module(info)
    except RuntimeError as exc:
        write_action(f"module-install:{module_id}", str(exc), state="failed", progress=100,
                     public_message=str(exc) if isinstance(exc, ModulePortConflict) else None)
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    write_action(f"module-install:{module_id}", f"Установка {info['name']}…", progress=10)
    # Create defaults before the installer so the first install is deterministic.
    settings_path = SETTINGS_ROOT / f"{module_id}.json"
    if not settings_path.exists():
        atomic_json(settings_path, default_settings(module_id))
    try:
        call_module_script(module_id, "install")
        write_action(f"module-install:{module_id}", f"Проверка службы {info['name']}…", progress=70)
        service = SERVICE_BY_MODULE.get(module_id)
        if service and not service_stably_active(service):
            status = run("systemctl", "status", service, "--no-pager", "-l")
            detail = (status.stdout or status.stderr).strip()
            raise RuntimeError(
                f"{manifest(module_id)['name']} не подтвердил рабочее состояние systemd"
                + (f"\n{detail}" if detail else "")
            )
        ensure_policy_settings()
    except RuntimeError as exc:
        write_action(f"module-install:{module_id}", str(exc), state="failed", progress=100)
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    value = state()
    value["modules"][module_id] = True
    value["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    save_state(value)
    write_action(f"module-install:{module_id}", f"{info['name']} установлен", state="done", progress=100)
    return module_payload(module_id)


@module_mutation("module-remove")
def remove_module(module_id: str) -> dict[str, Any]:
    info = manifest(module_id)
    in_use = [
        profile["name"]
        for profile in profiles()
        if any(connection.get("component") == module_id for connection in [*profile.get("connections", []), *profile.get("retiring_connections", [])])
    ]
    if in_use:
        raise HTTPException(
            status_code=409,
            detail=f"Модуль используется профилями: {', '.join(in_use)}",
        )
    write_action(f"module-remove:{module_id}", f"Удаление {info['name']}…", progress=10)
    try:
        call_module_script(module_id, "uninstall")
    except RuntimeError as exc:
        write_action(f"module-remove:{module_id}", str(exc), state="failed", progress=100)
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    value = state()
    value["modules"][module_id] = False
    value["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    save_state(value)
    write_action(f"module-remove:{module_id}", f"{info['name']} удалён", state="done", progress=100)
    return module_payload(module_id)


@module_mutation("module-update")
def update_module(module_id: str) -> dict[str, Any]:
    info = manifest(module_id)
    if not module_is_installed(module_id):
        raise HTTPException(status_code=409, detail="Module is not installed")
    if not module_payload(module_id).get("update_available"):
        raise HTTPException(status_code=409, detail="No update available")
    write_action(f"module-update:{module_id}", f"Обновление {info['name']}…", progress=10)
    package = str(info.get("package", ""))
    try:
        if module_id == "transport-awg":
            run("apt-get", "-o", "DPkg::Lock::Timeout=300", "update", check=True)
            run("apt-get", "-o", "DPkg::Lock::Timeout=300", "install", "--only-upgrade", "--allow-change-held-packages", "-y", "amneziawg", "amneziawg-tools", "amneziawg-dkms", check=True)
            if not awg_packages_current():
                raise RuntimeError("AmneziaWG packages did not reach repository candidates")
        elif package:
            # Package upgrade only, same as the direct protocol's update:
            # the running tunnel/service is left untouched so live
            # connections aren't dropped by an unattended restart.
            run("apt-get", "-o", "DPkg::Lock::Timeout=300", "update", check=True)
            run("apt-get", "-o", "DPkg::Lock::Timeout=300", "install", "--only-upgrade", "-y", package, check=True)
        elif module_id in {"transport-hysteria2", "transport-tuic"}:
            call_module_script(module_id, "install", extra_env={"SINGBOX_UPDATE_ONLY": "1"})
        else:
            # The release supplies the reviewed Xray binary and checksum.
            # XRAY_UPDATE_ONLY makes the installer stop right after swapping
            # the binary in, skipping the TLS probe/config/systemd-restart
            # steps so the running service and its live profile connections
            # aren't touched by this update.
            call_module_script(module_id, "install", extra_env={"XRAY_UPDATE_ONLY": "1"})
    except RuntimeError as exc:
        write_action(f"module-update:{module_id}", str(exc), state="failed", progress=100)
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    write_action(f"module-update:{module_id}", f"{info['name']} обновлён", state="done", progress=100)
    return module_payload(module_id)


def next_tunnel_address(module_id: str) -> tuple[str, str]:
    settings = module_settings(module_id)
    network = ipaddress.ip_network(str(settings["subnet"]))
    used = set()
    for profile in profiles():
        for connection in [*profile.get("connections", []), *profile.get("retiring_connections", [])]:
            credential = connection.get("credential", {})
            if connection.get("component") == module_id and credential.get("ip"):
                used.add(str(credential["ip"]).split("/", 1)[0])
    # A profile is saved after the whole batch. Peers already provisioned in
    # this transaction must reserve their addresses before that save too.
    reserved = []
    config = WG_CONFIG_BY_MODULE.get(module_id)
    if config and config.is_file():
        for line in config.read_text(encoding="utf-8").splitlines():
            if re.match(r"^\s*AllowedIPs\s*=", line):
                reserved.extend(ipaddress.ip_network(value.strip(), strict=False) for value in line.split("=", 1)[1].split(","))
    hosts = list(network.hosts())
    # Diagnostic peers are kernel-only and never enter profiles/config files.
    for lease in (DATA_ROOT.parent / 'relay-tests').glob('*/cleanup.json'):
        record = json.loads(lease.read_text(encoding='utf-8'))
        peer = record.get('peer', {})
        expected_interface = 'mh-wg0' if module_id == 'transport-wg' else 'mh-awg0'
        if peer.get('interface') == expected_interface and not record.get('peer_removed'):
            reserved.append(ipaddress.ip_network(peer['allowed_ip']))
    if len(hosts) < 3:
        raise RuntimeError("Mihomo subnet is too small")
    server = hosts[0]
    for host in hosts[1:]:
        if str(host) not in used and not any(host in prefix for prefix in reserved):
            return str(host), f"{server}/{network.prefixlen}"
    raise RuntimeError(f"No free addresses in {network}")


def keypair(tool: str) -> tuple[str, str]:
    private = run(tool, "genkey", check=True).stdout.strip()
    public = run(tool, "pubkey", check=True, input_text=private + "\n").stdout.strip()
    return private, public


def interface_private_key(path: Path) -> str:
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip().startswith("PrivateKey"):
            return line.split("=", 1)[1].strip()
    raise RuntimeError(f"PrivateKey missing in {path}")


def add_wg_credential(profile_id: str, module_id: str, connection_id: str = "default") -> dict[str, Any]:
    if module_id == "transport-wg":
        tool, interface = "wg", "mh-wg0"
        config = WG_CONFIG_BY_MODULE[module_id]
    else:
        tool, interface = "awg", "mh-awg0"
        config = WG_CONFIG_BY_MODULE[module_id]
    if not config.is_file():
        raise RuntimeError(f"{module_id} configuration is missing")
    client_ip, _ = next_tunnel_address(module_id)
    private, public = keypair(tool)
    server_public = run(tool, "pubkey", check=True, input_text=interface_private_key(config) + "\n").stdout.strip()
    prefix = ipaddress.ip_network(str(module_settings(module_id)["subnet"])).prefixlen
    with config.open("a", encoding="utf-8") as handle:
        handle.write(
            f"\n# mihomo-profile:{profile_id}:{connection_id}\n"
            f"[Peer]\nPublicKey = {public}\nAllowedIPs = {client_ip}/32\n"
        )
    run(tool, "set", interface, "peer", public, "allowed-ips", f"{client_ip}/32", check=True)
    payload = {
        "private_key": private,
        "public_key": public,
        "server_public_key": server_public,
        "ip": f"{client_ip}/{prefix}",
        "port": int(module_settings(module_id)["port"]),
        "mtu": int(module_settings(module_id)["mtu"]),
        "marker": f"{profile_id}:{connection_id}",
    }
    if module_id == "transport-awg":
        settings = module_settings(module_id)
        payload["amnezia"] = {key: int(settings[key]) for key in ("jc", "jmin", "jmax", "s1", "s2", "h1", "h2", "h3", "h4")}
    return payload


def remove_wg_credential(profile_id: str, module_id: str, credential: dict[str, Any]) -> None:
    if module_id == "transport-wg":
        tool, interface, config = "wg", "mh-wg0", WG_CONFIG_BY_MODULE[module_id]
    else:
        tool, interface, config = "awg", "mh-awg0", WG_CONFIG_BY_MODULE[module_id]
    public = str(credential.get("public_key", ""))
    if public and interface in run(tool, "show", "interfaces", check=True).stdout.split():
        run(tool, "set", interface, "peer", public, "remove", check=True)
    if config.is_file():
        lines = config.read_text(encoding="utf-8").splitlines()
        marker = f"# mihomo-profile:{credential.get('marker') or profile_id}"
        output: list[str] = []
        skipping = False
        for line in lines:
            if line.strip() == marker:
                skipping = True
                continue
            if skipping and line.startswith("# mihomo-profile:"):
                skipping = False
            if not skipping:
                output.append(line)
        config.write_text("\n".join(output).rstrip() + "\n", encoding="utf-8")
        os.chmod(config, 0o600)


def used_ss_ports() -> set[int]:
    result: set[int] = set()
    for profile in profiles():
        for connection in [*profile.get("connections", []), *profile.get("retiring_connections", [])]:
            if connection.get("component") == "transport-shadowsocks":
                try:
                    result.add(int(connection.get("credential", {}).get("port", 0)))
                except (TypeError, ValueError):
                    pass
    return result


@port_allocation.release_on_error(lambda profile_id, connection_id="default", connection_settings=None: f"mihomo:ss:{profile_id}-{connection_id}")
def add_ss_credential(profile_id: str, connection_id: str = "default", connection_settings: dict[str, Any] | None = None) -> dict[str, Any]:
    settings = {**module_settings("transport-shadowsocks"), **(connection_settings or {})}
    settings.setdefault("method", "chacha20-ietf-poly1305")
    start = int(settings["port_start"])
    used = used_ss_ports()
    port = free_module_port(start, {"tcp", "udp"}, used=used, count=2000, owner=f"mihomo:ss:{profile_id}-{connection_id}")
    password = secrets.token_urlsafe(24)
    config_dir = CONFIG_ROOT / "shadowsocks"
    config_dir.mkdir(parents=True, exist_ok=True)
    config = {
        "server": ["0.0.0.0", "::0"],
        "server_port": port,
        "password": password,
        "method": settings["method"],
        "timeout": int(settings.get("timeout", 300)),
        "mode": "tcp_and_udp",
        "mtu": int(settings.get("mtu", 1200)),
        "no_delay": bool(settings.get("no_delay", True)),
    }
    instance_id = f"{profile_id}-{connection_id}"
    atomic_json(config_dir / f"{instance_id}.json", config)
    run("systemctl", "enable", "--now", f"vps-control-mihomo-ss@{instance_id}.service", check=True)
    # Retain the reservation until systemd has started the listener. Releasing
    # it before enable --now lets the next connection in the same batch select
    # the same port before it appears in the socket table.
    port_allocation.release(f"mihomo:ss:{instance_id}")
    if shutil.which("ufw") and run("ufw", "status").stdout.startswith("Status: active"):
        run("ufw", "allow", f"{port}/tcp")
        run("ufw", "allow", f"{port}/udp")
    return {"port": port, "password": password, "method": settings["method"], "instance_id": instance_id}


def remove_ss_credential(profile_id: str, credential: dict[str, Any]) -> None:
    instance_id = str(credential.get("instance_id") or profile_id)
    run("systemctl", "disable", "--now", f"vps-control-mihomo-ss@{instance_id}.service", check=True)
    path = CONFIG_ROOT / "shadowsocks" / f"{instance_id}.json"
    path.unlink(missing_ok=True)
    port_allocation.release(f"mihomo:ss:{instance_id}")
    port = credential.get("port")
    if port and shutil.which("ufw"):
        run("ufw", "delete", "allow", f"{port}/tcp")
        run("ufw", "delete", "allow", f"{port}/udp")


def reality_api_server() -> str:
    # Read the applied config, so changing a draft setting cannot redirect stats.
    config = load_json(CONFIG_ROOT / "reality" / "config.json", {})
    for inbound in config.get("inbounds", []):
        if inbound.get("tag") == "api" and inbound.get("port"):
            return f"127.0.0.1:{int(inbound['port'])}"
    return REALITY_API_SERVER


def reality_env() -> dict[str, str]:
    result: dict[str, str] = {}
    path = CONFIG_ROOT / "reality" / "reality.env"
    if not path.is_file():
        return result
    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            result[key] = value
    return result


def reality_inbound(config: dict[str, Any]) -> dict[str, Any]:
    # The config also carries a loopback "api" inbound for the Stats API
    # (see transport-reality/install.sh); find the client inbound by tag
    # instead of assuming it is inbounds[0].
    for inbound in config.get("inbounds", []):
        if isinstance(inbound, dict) and inbound.get("tag") == "mihomo-reality":
            return inbound
    raise KeyError("mihomo-reality inbound missing")


def reality_connection_settings() -> dict[str, Any]:
    """Read the effective VLESS client parameters from the live Xray config.

    Profiles keep only identity-bound credentials. Transport settings can be
    changed later, so exported Mihomo configs must not rely on a stale copy
    captured when the profile was created.
    """
    config = load_json(CONFIG_ROOT / "reality" / "config.json", {})
    env = reality_env()
    try:
        stream = reality_inbound(config)["streamSettings"]
    except (TypeError, KeyError, IndexError):
        stream = {}
    transport = str(stream.get("network", env.get("TRANSPORT", "xhttp")))
    configured_names = [str(value).strip() for value in stream.get("realitySettings", {}).get("serverNames", []) if str(value).strip()]
    # Legacy shared listeners keep a stable SNI matching their target where possible.
    target_host = str(stream.get("realitySettings", {}).get("target", "")).rsplit(":", 1)[0]
    selected_servername = target_host if target_host in configured_names else (configured_names[0] if configured_names else MIHOMO_REALITY_SNI_POOL[0])
    result: dict[str, Any] = {
        "port": int(env.get("PORT", module_settings("transport-reality")["port"])),
        "public_key": env.get("PUBLIC_KEY", ""),
        "short_id": env.get("SHORT_ID", ""),
        "servername": selected_servername,
        "transport": transport,
    }
    if transport == "xhttp":
        xhttp = stream.get("xhttpSettings", {})
        result.update({"path": xhttp.get("path", env.get("TRANSPORT_PATH", env.get("XHTTP_PATH", "/"))), "xhttp_mode": xhttp.get("mode", "auto")})
    elif transport == "grpc":
        grpc = stream.get("grpcSettings", {})
        result["path"] = "/" + str(grpc.get("serviceName", env.get("TRANSPORT_PATH", "/vless")).lstrip("/"))
    else:
        result["path"] = "/"
    return result


def connection_defaults(component: str) -> dict[str, Any]:
    return {
        str(field["key"]): field.get("default")
        for field in manifest(component).get("connection_settings", [])
        if isinstance(field, dict) and field.get("key")
    }


def ech_dns_resolvers(dns: dict[str, Any]) -> list[str]:
    resolvers = [str(dns["nameserver"]), str(dns["fallback"])]
    if not all(value.startswith(("https://", "tls://", "quic://")) for value in resolvers):
        raise HTTPException(status_code=409, detail="Для ECH выберите зашифрованные основной и резервный DNS в настройках Mihomo.")
    return resolvers


def valid_sni_hostname(value: str) -> bool:
    return len(value) <= 253 and all(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label) for label in value.split("."))


def mihomo_route_endpoint_selectable(kind: str, domain: str) -> bool:
    try:
        registry = network_routes.migrate(json.loads(NETWORK_ENDPOINTS_FILE.read_text(encoding="utf-8")))
        route_kind = {"cdn": "cdn", "tls": "tls_relay", "udp": "udp_relay"}[kind]
        return network_routes.admission_allowed(network_routes.active_binding(registry, route_kind, domain))
    except (OSError, ValueError, KeyError, TypeError):
        return False


def validate_connection(component: str, values: dict[str, Any], *, allow_unverified_network_route: bool = False, allow_disabled_relay: bool = False) -> dict[str, Any]:
    if component not in TRANSPORTS:
        raise HTTPException(status_code=422, detail=f"{component} is not a Mihomo component")
    if not module_is_installed(component):
        raise HTTPException(status_code=409, detail=f"Сначала установите компонент {manifest(component)['name']}")
    if not module_is_ready(component):
        raise HTTPException(status_code=409, detail=f"Компонент {manifest(component)['name']} установлен, но его служба не работает. Сначала восстановите службу.")
    result = {**connection_defaults(component), **values}
    try:
        selected_relay = relay_connections.host_id(result)
        if selected_relay:
            host = relay_connection_control().host(relay_connection_control().read(), selected_relay)
            if host.get('enabled', True) is False and not allow_disabled_relay:
                raise HTTPException(409, 'Relay отключён; выберите включённый узел. Существующие привязки сохранены.')
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=422, detail='Подключите выбранный Relay на странице Сеть → ROUTES') from exc
    relay_cdn = result.get('relay_cdn', False)
    if type(relay_cdn) is not bool:
        raise HTTPException(status_code=422, detail='Некорректный способ доставки CDN')
    if result.get('relay_cdn_mode', 'after_cdn') not in {'before_cdn', 'after_cdn'}:
        raise HTTPException(status_code=422, detail='Некорректное положение Relay в цепочке CDN')
    if relay_cdn and (component != 'transport-reality' or not selected_relay or result.get('route_mode') != 'cdn' or result.get('cdn_transport', 'websocket') not in {'websocket', 'xhttp', 'grpc', 'httpupgrade'}):
        raise HTTPException(status_code=422, detail='CDN через Relay требует отдельного Xray CDN с транспортом WebSocket, XHTTP, gRPC или HTTPUpgrade')
    if component == 'transport-reality' and selected_relay and result.get('route_mode') == 'cdn' and not relay_cdn and not allow_unverified_network_route:
        if cdn_security.settings().get('authenticated_origin_pulls') or cdn_security.read_env(cdn_security.ENV).get('ACCESS_MODE') == 'vpn':
            raise HTTPException(status_code=409, detail='CDN-защита запрещает прямой TLS через Relay к этому сервису. Выберите отдельный TLS-домен или Relay перед CDN.')
    # Derived from the authenticated agent inventory, never trust supplied ACLs.
    result.pop('cdn_relay_ips', None)
    if relay_cdn and result.get('relay_cdn_mode') != 'before_cdn':
        control = relay_connection_control()
        host = control.host(control.read(), selected_relay)
        addresses = control.addresses(host)['ipv4'] + [control.client(host).host]
        result['cdn_relay_ips'] = ','.join(sorted({address for address in addresses if ipaddress.ip_address(address).version == 4}))
        if not result['cdn_relay_ips']:
            raise HTTPException(status_code=422, detail='Для CDN через Relay нужен известный публичный IPv4 агента')
    if "udp_domain" in result:
        domain = result["udp_domain"]
        if not isinstance(domain, str) or len(domain) > 253:
            raise HTTPException(status_code=422, detail="Некорректный UDP-адрес")
        domain = domain.strip().lower().rstrip('.')
        if domain:
            if component not in relay_connections.UDP_COMPONENTS | {'transport-shadowsocks'} or selected_relay:
                raise HTTPException(status_code=422, detail="Прямой UDP-адрес несовместим с этим подключением")
            if not allow_unverified_network_route:
                if not mihomo_route_endpoint_selectable('udp', domain):
                    raise HTTPException(status_code=409, detail="Добавьте UDP-адрес на странице Сеть → ROUTES")
                try:
                    expected = {public_endpoint(), server_addresses.primary_for_new_config(DATA_ROOT.parent, public_endpoint()), os.getenv('PUBLIC_IPV6', '')} - {''}
                    expected.update(row['address'] for row in server_addresses.inventory(DATA_ROOT.parent, expected)['items'] if row['presence'] == 'present')
                    resolved = {row[4][0] for row in socket.getaddrinfo(domain, None, type=socket.SOCK_DGRAM)}
                except (OSError, ValueError) as exc:
                    raise HTTPException(status_code=409, detail="Не удалось подтвердить прямой UDP-адрес") from exc
                if not resolved or not resolved <= expected:
                    raise HTTPException(status_code=422, detail="UDP-домен должен указывать на IP этого VPS, без CDN proxy")
        result['udp_domain'] = domain
    if result.get("fingerprint", "chrome") not in {"chrome", "firefox", "safari", "ios", "android", "edge", "random"}:
        raise HTTPException(status_code=422, detail="Неизвестный TLS fingerprint")
    if "sni" in result:
        result["sni"] = str(result["sni"]).strip().lower()
        if result["sni"] in {"", "gate.312"} and result.get("skip_cert_verify", True):
            result["sni"] = MIHOMO_REALITY_SNI_POOL[0]
        if not result.get("skip_cert_verify", True) and result["sni"] in MIHOMO_REALITY_SNI_POOL:
            raise HTTPException(status_code=422, detail="Для проверки сертификата укажите TLS-имя вашего сервера, а не домен из списка REALITY")
    if "sni" in result and not valid_sni_hostname(result["sni"]):
        raise HTTPException(status_code=422, detail="SNI должен быть доменным именем без порта")
    for field in manifest(component).get("connection_settings", []):
        if component == "transport-reality" and not field.get("export_key"):
            continue
        key, kind = field["key"], field["type"]
        value = result.get(key)
        if kind == "number":
            if isinstance(value, bool) or not isinstance(value, (int, float)) or int(value) != value or not field.get("min", 0) <= value <= field.get("max", 65535):
                raise HTTPException(status_code=422, detail=f"Invalid {component} {key}")
            result[key] = int(value)
        elif kind == "boolean" and not isinstance(value, bool):
            raise HTTPException(status_code=422, detail=f"Invalid {component} {key}")
        elif kind == "select" and value not in [option.get("value") if isinstance(option, dict) else option for option in field.get("options", [])]:
            raise HTTPException(status_code=422, detail=f"Invalid {component} {key}")
    for key in ("name_cert_verify",):
        if result.get(key) and not valid_sni_hostname(str(result[key])):
            raise HTTPException(status_code=422, detail="Имя сертификата должно быть доменным именем")
    if result.get("certificate_fingerprint"):
        fingerprint = str(result["certificate_fingerprint"]).replace(":", "").strip()
        if not re.fullmatch(r"[A-Fa-f0-9]{64}", fingerprint):
            raise HTTPException(status_code=422, detail="SHA-256 сертификата: 64 шестнадцатеричных символа")
        result["certificate_fingerprint"] = fingerprint.lower()
    if component == "transport-awg" and result.get("jmin", 0) > result.get("jmax", 1280):
        raise HTTPException(status_code=422, detail="Jmin не может превышать Jmax")
    for initial, maximum in (("initial_stream_receive_window", "max_stream_receive_window"), ("initial_connection_receive_window", "max_connection_receive_window")):
        if result.get(initial) and result.get(maximum) and result[initial] > result[maximum]:
            raise HTTPException(status_code=422, detail="Начальное окно не может превышать максимальное")
    if component != "transport-reality":
        return result
    kind = result.get('xray_protocol', 'vless')
    if kind not in xray_protocols.PROTOCOLS:
        raise HTTPException(status_code=422, detail='Неподдерживаемый протокол Xray')
    if kind == 'vless':
        # Absence is the persisted VLESS default. Do not recreate old listeners
        # merely because the editor now has an explicit protocol selector.
        result.pop('xray_protocol', None)
    if kind != 'vless' and result.get('route_mode', 'direct') not in {'tls', 'cdn'}:
        raise HTTPException(status_code=422, detail='VMess и Trojan требуют отдельного TLS- или CDN-подключения')
    # Privacy is global; stale clients cannot override it per connection.
    result.pop("privacy_mode", None)
    result.pop("cdn_ech", None)
    try:
        port = int(result.get("port", 0))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="VLESS port must be numeric") from exc
    if not 0 <= port <= 65535 or 0 < port < 1024:
        raise HTTPException(status_code=422, detail="VLESS port must be 0 or between 1024 and 65535")
    target = str(result.get("target") or f"{MIHOMO_REALITY_SNI_POOL[0]}:443").strip().lower()
    target_match = re.fullmatch(r"([A-Za-z0-9.-]+):(\d{1,5})", target)
    if not target_match or not valid_sni_hostname(target_match.group(1)) or not 1 <= int(target_match.group(2)) <= 65535:
        raise HTTPException(status_code=422, detail="REALITY target must be hostname:port")
    transport = str(result.get("transport", "xhttp"))
    if transport not in {"xhttp", "raw", "grpc"}:
        raise HTTPException(status_code=422, detail="Unsupported VLESS transport")
    path = str(result.get("transport_path", "/vless"))
    if not re.fullmatch(r"/[A-Za-z0-9._~!$&'()*+,;=:@%/-]*", path):
        raise HTTPException(status_code=422, detail="Transport path must start with /")
    mode = str(result.get("xhttp_mode", "auto"))
    if mode not in {"auto", "stream-one", "stream-up", "packet-up"}:
        raise HTTPException(status_code=422, detail="Unsupported XHTTP mode")
    padding = str(result.get("xpadding", "100-1000"))
    padding_match = re.fullmatch(r"(\d+)(?:-(\d+))?", padding)
    if not padding_match or (padding_match.group(2) and int(padding_match.group(1)) > int(padding_match.group(2))):
        raise HTTPException(status_code=422, detail="Invalid XHTTP padding")
    concurrency = int(result.get("xmux_concurrency", 12))
    if not 1 <= concurrency <= 64:
        raise HTTPException(status_code=422, detail="XHTTP concurrency must be between 1 and 64")
    route_mode = str(result.get("route_mode", "direct")) if "route_mode" in values else ("both" if bool(result.get("cdn_enabled", False)) else "direct")
    if route_mode not in {"direct", "tls", "cdn", "both"}:
        raise HTTPException(status_code=422, detail="Unsupported VLESS route mode")
    cdn_enabled = route_mode in {"cdn", "both"}
    tls_enabled = route_mode == "tls"
    tls_domain = str(result.get("tls_domain", "")).strip().lower()
    tls_transport = str(result.get("tls_transport", "xhttp"))
    tls_xhttp_mode = str(result.get("tls_xhttp_mode", "auto"))
    if tls_transport not in {"websocket", "xhttp", "httpupgrade", "grpc"} or tls_xhttp_mode not in {"auto", "stream-one", "stream-up", "packet-up"}:
        raise HTTPException(status_code=422, detail="Unsupported TLS transport")
    if tls_enabled and not re.fullmatch(r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", tls_domain):
        raise HTTPException(status_code=422, detail="For TLS specify a valid direct hostname")
    if tls_enabled and not allow_unverified_network_route and not direct_tls_domain_ready(tls_domain):
        raise HTTPException(status_code=422, detail="TLS hostname must point directly to this VPS")
    cdn_domain = str(result.get("cdn_domain", "")).strip().lower()
    cdn_transport = str(result.get("cdn_transport", "websocket"))
    if cdn_transport not in {"websocket", "xhttp", "httpupgrade", "grpc"}:
        raise HTTPException(status_code=422, detail="Unsupported CDN transport")
    cdn_xhttp_mode = str(result.get("cdn_xhttp_mode", "auto"))
    if cdn_xhttp_mode not in {"auto", "stream-one", "stream-up", "packet-up"}:
        raise HTTPException(status_code=422, detail="Unsupported CDN XHTTP mode")
    if cdn_enabled and not re.fullmatch(r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", cdn_domain):
        raise HTTPException(status_code=422, detail="For CDN specify a valid hostname")
    if cdn_enabled and not allow_unverified_network_route and not mihomo_route_endpoint_selectable("cdn", cdn_domain):
        raise HTTPException(status_code=409, detail="Добавьте CDN-адрес в активные маршруты раздела «Сеть»")
    if tls_enabled and not allow_unverified_network_route and not mihomo_route_endpoint_selectable("tls", tls_domain):
        raise HTTPException(status_code=409, detail="Добавьте TLS-адрес в активные маршруты раздела «Сеть»")
    result.update({"route_mode": route_mode, "port": port, "target": target, "transport": transport, "transport_path": path, "xhttp_mode": mode, "xpadding": padding, "xmux_concurrency": concurrency, "tls_enabled": tls_enabled, "tls_domain": tls_domain, "tls_transport": tls_transport, "tls_xhttp_mode": tls_xhttp_mode, "cdn_enabled": cdn_enabled, "cdn_domain": cdn_domain, "cdn_transport": cdn_transport, "cdn_xhttp_mode": cdn_xhttp_mode})
    if not connection_supported({"component": component, "settings": result}):
        raise HTTPException(422, f"Mihomo не поддерживает выбранный транспорт для {kind.upper()}. Для XHTTP используйте VLESS")
    return result


def validate_cdn_delivery(definitions: list[dict[str, Any]], profile_id: str | None = None) -> None:
    """A hostname's Cloudflare DNS destination is shared by all its consumers."""
    snapshots = profiles()
    saved_settings = {connection.get('id'):connection.get('settings', {}) for profile in snapshots if profile.get('id') == profile_id
                      for connection in profile.get('connections', [])}
    connections = []
    for connection in definitions:
        settings = dict(connection.get('settings', {}))
        if settings.get('relay_cdn') and 'relay_cdn_mode' not in settings:
            previous = saved_settings.get(connection.get('id'), {})
            settings['relay_cdn_mode'] = previous.get('relay_cdn_mode', 'after_cdn') if previous.get('relay_cdn') else 'before_cdn'
        connections.append({**connection, 'settings':settings})
    for profile in snapshots:
        if profile.get('id') != profile_id:
            saved = profile.get('connections', [])
            if not saved and profile.get('credentials', {}).get('transport-reality'):
                saved = [{'component':'transport-reality', 'credential':profile['credentials']['transport-reality']}]
            connections.extend(saved)
        connections.extend(item.get('connection', {}) for item in profile.get('retiring_connections', []))
    deliveries: dict[str, set[str]] = {}
    relay_domains = set()
    for connection in connections:
        if connection.get('component') != 'transport-reality':
            continue
        settings, credential = connection.get('settings', {}), connection.get('credential', {})
        mode = settings.get('route_mode') or credential.get('route_mode') or ('both' if credential.get('cdn_enabled') else 'direct')
        if mode in {'cdn','both'}:
            domain = str(settings.get('cdn_domain') or credential.get('cdn_domain') or '').strip().lower()
            if domain:
                relay = settings.get('relay_host_id') if relay_cdn.after(settings) else ''
                deliveries.setdefault(domain,set()).add(str(relay or 'origin'))
                if relay:
                    relay_domains.add(domain)
        if mode == 'tls':
            domain = str(settings.get('tls_domain') or credential.get('tls_domain') or '').strip().lower()
            if domain:
                deliveries.setdefault(domain,set()).add('direct-tls')
    if not relay_domains:
        return
    try:
        native = dict(line.split('=',1) for line in DIRECT_VLESS_ENV.read_text(encoding='utf-8').splitlines() if '=' in line)
    except FileNotFoundError:
        native = {}
    for prefix in ('CDN','TLS'):
        if native.get(prefix+'_ENABLED','').strip().strip('"') == 'yes':
            domain = native.get(prefix+'_DOMAIN','').strip().strip('"').lower()
            deliveries.setdefault(domain,set()).add('native-origin')
    for route in cdn_security.native_xray_routes():
        deliveries.setdefault(route['domain'], set()).add('native-origin' if route.get('cloudflare', True) else 'direct-tls')
    for domain in relay_domains:
        if len(deliveries[domain]) > 1:
            raise HTTPException(status_code=409, detail=f'Для CDN через Relay нужен отдельный домен: {domain} уже используется другим сервером приёма или прямым TLS')


def used_vless_ports(config: dict[str, Any]) -> set[int]:
    return {int(item.get("port", 0)) for item in config.get("inbounds", []) if isinstance(item, dict) and int(item.get("port", 0) or 0) > 0}


def next_vless_port(config: dict[str, Any], start: int, owner: str | None = None, *, relay: bool = False) -> int:
    reserved = {22, 8000, 9443} if relay else set()
    return free_module_port(start, {"tcp"}, used=used_vless_ports(config) | reserved, owner=owner)


def vless_stream(settings: dict[str, Any], private_key: str, short_id: str) -> dict[str, Any]:
    transport = str(settings["transport"])
    path = str(settings["transport_path"])
    stream: dict[str, Any] = {"network": transport, "security": "reality"}
    if transport == "xhttp":
        stream["xhttpSettings"] = {"path": path, "mode": settings["xhttp_mode"], "extra": {"xPaddingBytes": settings["xpadding"], "xmux": {"maxConcurrency": str(settings["xmux_concurrency"]), "hMaxRequestTimes": "600-900", "hMaxReusableSecs": "1800-3000"}}}
    elif transport == "grpc":
        stream["grpcSettings"] = {"serviceName": path.lstrip("/") or "vless", "multiMode": False}
    else:
        stream["rawSettings"] = {"header": {"type": "none"}}
    host = str(settings["target"]).rsplit(":", 1)[0]
    server_names = [host]
    stream["realitySettings"] = {"show": False, "target": settings["target"], "xver": 0, "serverNames": server_names, "privateKey": private_key, "shortIds": [short_id]}
    return stream


def write_mihomo_vless_cdn(connection_id: str, enabled: bool, domain: str, path: str, port: int, transport: str = "websocket", rebuild: bool = True, relay_origins: str = "") -> None:
    VLESS_CDN_ROUTE_ROOT.mkdir(parents=True, exist_ok=True)
    descriptor = VLESS_CDN_ROUTE_ROOT / f"{connection_id}.json"
    if enabled:
        value = {"domain": domain, "path": path, "port": int(port), "transport": transport}
        if relay_origins:
            value['relay_origins'] = relay_origins.split(',')
        atomic_json(descriptor, value, mode=0o600)
    else:
        descriptor.unlink(missing_ok=True)
    if rebuild:
        rebuild_vless_cdn_snippet()


def edge_stream(transport: str, path: str, xhttp_mode: str) -> dict[str, Any]:
    stream: dict[str, Any] = {"network": transport, "security": "none"}
    if transport == "xhttp": stream["xhttpSettings"] = {"path": path, "mode": xhttp_mode}
    elif transport == "grpc": stream["grpcSettings"] = {"serviceName": path.lstrip("/"), "multiMode": False}
    elif transport == "httpupgrade": stream["httpupgradeSettings"] = {"path": path}
    else: stream.update({"network": "websocket", "wsSettings": {"path": path}})
    return stream


def rebuild_vless_cdn_snippet() -> None:
    routes: list[dict[str, Any]] = cdn_security.native_xray_routes()
    direct = {}
    try:
        direct = dict(line.split("=", 1) for line in DIRECT_VLESS_ENV.read_text(encoding="utf-8").splitlines() if "=" in line)
    except OSError:
        pass
    if direct.get("CDN_ENABLED") == "yes" and direct.get("CDN_DOMAIN") and direct.get("WS_PATH"):
        routes.append({"domain": direct["CDN_DOMAIN"], "path": direct.get("CDN_PATH", direct["WS_PATH"]), "port": int(direct.get("CDN_PORT", "10087")), "transport": direct.get("CDN_TRANSPORT", "websocket")})
    if direct.get("TLS_ENABLED") == "yes" and direct.get("TLS_DOMAIN") and direct.get("TLS_PATH"):
        routes.append({"domain": direct["TLS_DOMAIN"], "path": direct["TLS_PATH"], "port": int(direct.get("TLS_PORT", "10088")), "transport": direct.get("TLS_TRANSPORT", "xhttp"), "cloudflare": False})
    for descriptor in VLESS_CDN_ROUTE_ROOT.glob("*.json") if VLESS_CDN_ROUTE_ROOT.exists() else []:
        value = load_json(descriptor, {})
        if value.get("domain") and value.get("path") and value.get("port"):
            value.setdefault("cloudflare", not descriptor.stem.startswith("tls-"))
            routes.append(value)
    grouped: dict[str, list[dict[str, Any]]] = {}
    for route in routes:
        grouped.setdefault(str(route["domain"]), []).append(route)
    VLESS_CDN_SNIPPET.parent.mkdir(parents=True, exist_ok=True)
    lock_path = VLESS_CDN_SNIPPET.with_suffix(".lock")
    with lock_path.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not grouped:
            VLESS_CDN_SNIPPET.unlink(missing_ok=True)
        else:
            lines = cdn_security.render_routes(routes).splitlines()
            temporary = VLESS_CDN_SNIPPET.with_suffix(".tmp")
            temporary.write_text("\n".join(lines) + "\n", encoding="utf-8")
            os.chmod(temporary, 0o644)
            os.replace(temporary, VLESS_CDN_SNIPPET)
        for legacy in VLESS_CDN_SNIPPET.parent.glob("mihomo-vless-*.caddy"):
            legacy.unlink(missing_ok=True)


def apply_reality_config(config_path: Path, config: dict[str, Any], restart_service: bool = True) -> None:
    ensure_vless_panel_route(config)
    config = subscription_limits.decorate_xray(config, subscription_limits.current_policy(sys.modules[__name__]))
    config.setdefault("policy", {}).setdefault("levels", {}).setdefault("0", {})["statsUserOnline"] = True
    # Xray determines the config loader from the final extension. Keep .json
    # last; names such as config.json.candidate are rejected by newer Xray.
    candidate = config_path.with_name(f"{config_path.stem}.candidate.json")
    atomic_json(candidate, config, mode=0o640)
    shutil.chown(candidate, user="root", group="nogroup")
    result = run(str(REALITY_XRAY_BIN), "run", "-test", "-config", str(candidate))
    if result.returncode:
        candidate.unlink(missing_ok=True)
        raise RuntimeError((result.stderr or result.stdout).strip() or "Xray rejected VLESS configuration")
    os.replace(candidate, config_path)
    # Updates and older rollback code can leave the directory root:root/0750.
    # Repair traversal as well as the replaced file before systemd starts the
    # DynamicUser service; fixing only config.json still yields EACCES.
    ensure_reality_config_permissions(config_path)
    if not restart_service:
        return
    # Profile mutations can legitimately restart Xray several times in a
    # short transaction. Clear systemd's start-rate counter before applying
    # the next validated configuration.
    run("systemctl", "reset-failed", "vps-control-mihomo-reality.service")
    run("systemctl", "restart", "vps-control-mihomo-reality.service", check=True)


def vless_encryption_pair(settings: dict[str, Any]) -> tuple[str, str]:
    if settings.get("privacy_mode", "standard") == "standard":
        return "none", ""
    if not core_binary().is_file():
        raise HTTPException(status_code=409, detail="Для дополнительного шифрования установите актуальное ядро Mihomo.")
    version_result = run(str(core_binary()), "-v")
    version = re.search(r"\bv(\d+)\.(\d+)\.(\d+)\b", version_result.stdout)
    if version_result.returncode or not version or tuple(map(int, version.groups())) < (1, 19, 30):
        raise HTTPException(status_code=409, detail="Для дополнительного шифрования требуется ядро Mihomo 1.19.30 или новее.")
    result = run(str(REALITY_XRAY_BIN), "vlessenc")
    # Official generator emits paired X25519 and ML-KEM configurations.
    # Use the last pair (ML-KEM); never log its private authentication key.
    pairs = re.findall(r'"decryption":\s*"([^"\n]+)"\s*"encryption":\s*"([^"\n]+)"', result.stdout)
    if result.returncode or not pairs:
        raise HTTPException(status_code=409, detail="Обновите Xray: генерация дополнительного шифрования недоступна.")
    server, client = pairs[-1]
    server_fields, client_fields = server.split("."), client.split(".")
    if len(server_fields) != 4 or len(client_fields) != 4 or server_fields[0] != "mlkem768x25519plus" or client_fields[0] != server_fields[0]:
        raise HTTPException(status_code=409, detail="Неподдерживаемый формат параметров шифрования Xray.")
    # Fresh 1-RTT handshakes, default random handshake padding, no 0-RTT.
    server_fields[1:3] = ["random", "0s"]
    client_fields[1:3] = ["random", "1rtt"]
    return ".".join(server_fields), ".".join(client_fields)


@port_allocation.release_on_error(lambda profile_id, connection_id, *args, **kwargs: f"mihomo:vless:{profile_id}-{connection_id}:")
def add_reality_credential(profile_id: str, connection_id: str, connection_settings: dict[str, Any], restart_service: bool = True, reload_caddy: bool = True, privacy_enabled: bool = False) -> dict[str, Any]:
    config_path = CONFIG_ROOT / "reality" / "config.json"
    config = load_json(config_path, {})
    if not isinstance(config.get("inbounds"), list):
        raise RuntimeError("Mihomo Reality server configuration is invalid")
    settings = validate_connection("transport-reality", connection_settings)
    kind = settings.get('xray_protocol', 'vless')
    core = module_settings("transport-reality")
    direct_enabled = settings["route_mode"] in {"direct", "both"}
    allocation_owner = f"mihomo:vless:{profile_id}-{connection_id}"
    direct_port = (int(settings["port"]) or next_vless_port(config, int(core["port_start"]), allocation_owner + ":direct", **({"relay": True} if relay_connections.host_id(settings) else {}))) if direct_enabled else 0
    if direct_enabled and int(settings["port"]) and direct_port in (used_vless_ports(config) | unavailable_module_ports({"tcp"})):
        raise RuntimeError(f"VLESS port {direct_port} is already used")
    if direct_enabled and int(settings["port"]):
        port_allocation.allocate(allocation_owner + ":direct", direct_port, {"tcp"}, fixed=True,
                                 snapshot=lambda: unavailable_module_ports({"tcp"}))
    port_allocation_config = {**config, "inbounds": [*config.get("inbounds", []), *([{"port": direct_port}] if direct_enabled else [])]}
    cdn_port = next_vless_port(port_allocation_config, int(core["cdn_port_start"]), allocation_owner + ":cdn") if settings["cdn_enabled"] else 0
    tls_port = next_vless_port(port_allocation_config, int(core.get("tls_port_start", 11443)), allocation_owner + ":tls") if settings["tls_enabled"] else 0
    env = reality_env()
    private_key, public_key = env.get("PRIVATE_KEY", ""), env.get("PUBLIC_KEY", "")
    if kind == 'vless' and (not private_key or not public_key):
        raise RuntimeError("Mihomo VLESS key material is missing")
    user_id = str(uuid.uuid4())
    password = secrets.token_urlsafe(32) if kind == 'trojan' else ''
    email = f"mihomo-{profile_id}-{connection_id}"
    # Connection ids come from the client draft and can be reused when a user
    # retries creation or creates another profile from the same open form.
    # Xray tags and Caddy descriptors are global, so scope them by profile too.
    route_id = f"{profile_id}-{connection_id}"
    direct_tag = f"mihomo-vless-{route_id}"
    decryption, encryption = vless_encryption_pair({"privacy_mode": "encrypted" if privacy_enabled else "standard"}) if kind == 'vless' else ('none', '')
    if direct_enabled:
        config["inbounds"].append({"tag": direct_tag, "listen": "::", "port": direct_port, "protocol": "vless", "settings": {"clients": [{"id": user_id, "email": email, "flow": ""}], "decryption": "none"}, "streamSettings": vless_stream(settings, private_key, env.get("SHORT_ID", "")), "sniffing": {"enabled": True, "destOverride": ["http", "tls", "quic"], "routeOnly": True}})
    cdn_path = "/" + secrets.token_hex(16)
    tls_path = "/" + secrets.token_hex(16)
    if settings["tls_enabled"]:
        config["inbounds"].append({"tag": f"mihomo-vless-tls-{route_id}", "listen": "127.0.0.1", "port": tls_port, "protocol": "vless", "settings": {"clients": [{"id": user_id, "email": email, "flow": ""}], "decryption": "none"}, "streamSettings": edge_stream(settings["tls_transport"], tls_path, settings["tls_xhttp_mode"])})
    if settings["cdn_enabled"]:
        transport = settings["cdn_transport"]
        cdn_settings: dict[str, Any] = {"network": transport, "security": "none"}
        if transport == "xhttp":
            cdn_settings["xhttpSettings"] = {"path": cdn_path, "mode": settings["cdn_xhttp_mode"]}
        elif transport == "grpc":
            cdn_settings["grpcSettings"] = {"serviceName": cdn_path.lstrip("/"), "multiMode": False}
        elif transport == "httpupgrade":
            cdn_settings["httpupgradeSettings"] = {"path": cdn_path}
        else:
            cdn_settings["network"] = "websocket"
            cdn_settings["wsSettings"] = {"path": cdn_path}
        config["inbounds"].append({"tag": f"mihomo-vless-cdn-{route_id}", "listen": "127.0.0.1", "port": cdn_port, "protocol": "vless", "settings": {"clients": [{"id": user_id, "email": email, "flow": ""}], "decryption": "none"}, "streamSettings": cdn_settings})
    owned_tags = {direct_tag, f"mihomo-vless-tls-{route_id}", f"mihomo-vless-cdn-{route_id}"}
    for inbound in config["inbounds"]:
        if inbound.get("tag") in owned_tags:
            inbound['protocol'] = kind
            inbound['settings'] = xray_protocols.server_settings(kind, password if kind == 'trojan' else user_id, email, decryption)
    if encryption:
        # Reject unsupported client cores before committing server changes.
        validate_rendered_profile("proxies:\n" + "\n".join([
            '  - name: "compatibility-check"', "    type: vless",
            '    server: "127.0.0.1"', "    port: 443",
            f"    uuid: {q(user_id)}", f"    encryption: {q(encryption)}",
        ]) + "\n")
    original_config = config_path.read_bytes()
    try:
        write_mihomo_vless_cdn(route_id, settings["cdn_enabled"], settings["cdn_domain"], cdn_path, cdn_port, settings["cdn_transport"], rebuild=reload_caddy, relay_origins=settings.get('cdn_relay_ips', '') if relay_cdn.after(settings) else '')
        write_mihomo_vless_cdn(f"tls-{route_id}", settings["tls_enabled"], settings["tls_domain"], tls_path, tls_port, settings["tls_transport"], rebuild=reload_caddy)
        apply_reality_config(config_path, config, restart_service=restart_service)
        port_allocation.release_prefix(allocation_owner + ":")
        if reload_caddy and (settings["cdn_enabled"] or settings["tls_enabled"]):
            validate_caddy_config()
            run("systemctl", "reload", "caddy.service", check=True)
    except Exception:
        write_mihomo_vless_cdn(route_id, False, "", "", 0, rebuild=reload_caddy)
        write_mihomo_vless_cdn(f"tls-{route_id}", False, "", "", 0, rebuild=reload_caddy)
        config_path.write_bytes(original_config)
        os.chmod(config_path, 0o640)
        shutil.chown(config_path, user="root", group="nogroup")
        if restart_service:
            run("systemctl", "restart", "vps-control-mihomo-reality.service")
        if reload_caddy:
            run("systemctl", "reload", "caddy.service")
        raise
    return {**({"xray_protocol": kind} if kind != "vless" else {}), **({"password": password} if password else {}), "encryption": encryption, "uuid": user_id, "port": direct_port, "public_key": public_key, "short_id": env.get("SHORT_ID", ""), "servername": settings["target"].rsplit(":", 1)[0], "transport": settings["transport"], "path": settings["transport_path"], "xhttp_mode": settings["xhttp_mode"], "direct_tag": direct_tag, "route_mode": settings["route_mode"], "tls_enabled": settings["tls_enabled"], "tls_domain": settings["tls_domain"], "tls_port": tls_port, "tls_path": tls_path, "tls_transport": settings["tls_transport"], "tls_xhttp_mode": settings["tls_xhttp_mode"], "cdn_enabled": settings["cdn_enabled"], "cdn_domain": settings["cdn_domain"], "cdn_port": cdn_port, "cdn_path": cdn_path, "cdn_transport": settings["cdn_transport"], "cdn_xhttp_mode": settings["cdn_xhttp_mode"]}


def remove_reality_credential(profile_id: str, credential: dict[str, Any], restart_service: bool = True, reload_caddy: bool = True) -> None:
    config_path = CONFIG_ROOT / "reality" / "config.json"
    config = load_json(config_path, {})
    try:
        user_id = credential.get("uuid")
        direct_tag = credential.get("direct_tag")
        config["inbounds"] = [item for item in config.get("inbounds", []) if not (direct_tag and item.get("tag") in {direct_tag, str(direct_tag).replace("mihomo-vless-", "mihomo-vless-cdn-"), str(direct_tag).replace("mihomo-vless-", "mihomo-vless-tls-")}) and not (not direct_tag and any(client.get("id") == user_id for client in item.get("settings", {}).get("clients", [])))]
        connection_id = str(direct_tag or "").removeprefix("mihomo-vless-")
        if connection_id:
            write_mihomo_vless_cdn(connection_id, False, "", "", 0, rebuild=reload_caddy)
            write_mihomo_vless_cdn(f"tls-{connection_id}", False, "", "", 0, rebuild=reload_caddy)
        apply_reality_config(config_path, config, restart_service=restart_service)
        if reload_caddy and (credential.get("cdn_enabled") or credential.get("tls_enabled")):
            run("systemctl", "reload", "caddy.service")
    except (TypeError, KeyError, IndexError):
        pass


def quic_module_name(module_id: str) -> str:
    if module_id == "transport-hysteria2":
        return "hysteria2"
    if module_id == "transport-tuic":
        return "tuic"
    raise RuntimeError(f"{module_id} is not a QUIC transport")


def quic_root(module_id: str) -> Path:
    return CONFIG_ROOT / "quic" / quic_module_name(module_id)


def quic_credentials(module_id: str) -> list[dict[str, Any]]:
    root = quic_root(module_id) / "credentials"
    return [value for path in sorted(root.glob("*.json")) if isinstance((value := load_json(path, {})), dict)] if root.exists() else []


def quic_obfs_secret() -> str:
    path = CONFIG_ROOT / "quic" / "hysteria2" / "obfs.secret"
    try:
        value = path.read_text(encoding="utf-8").strip()
    except OSError:
        value = ""
    if not value:
        value = secrets.token_urlsafe(32)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(value + "\n", encoding="utf-8")
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    return value


@port_allocation.release_on_error(lambda module_id: f"mihomo:telemetry:{module_id}")
def write_quic_runtime(module_id: str) -> None:
    module = quic_module_name(module_id)
    root = quic_root(module_id)
    config_path = root / "config.json"
    settings = module_settings(module_id)
    users = quic_credentials(module_id)
    inbound: dict[str, Any] = {
        "type": module,
        "tag": f"{module}-in",
        "listen": "::",
        "listen_port": int(settings["port"]),
        "users": ([{"name": row["instance_id"], "password": row["password"]} for row in users] if module == "hysteria2" else [{"name": row["instance_id"], "uuid": row["uuid"], "password": row["password"]} for row in users]),
        "tls": {
            "enabled": True,
            "server_name": "gate.312",
            "alpn": ["h3"],
            "certificate_path": str(CONFIG_ROOT / "quic" / "server.crt"),
            "key_path": str(CONFIG_ROOT / "quic" / "server.key"),
        },
    }
    if module == "hysteria2":
        inbound.update({"up_mbps": int(settings["up_mbps"]), "down_mbps": int(settings["down_mbps"])})
        if bool(settings.get("obfs", True)):
            inbound["obfs"] = {"type": "salamander", "password": quic_obfs_secret()}
    else:
        inbound.update({"congestion_control": settings["congestion_control"], "auth_timeout": "3s", "zero_rtt_handshake": False, "heartbeat": settings["heartbeat"]})
    candidate = root / "config.candidate.json"
    runtime = {"log": {"level": "warn"}, "inbounds": [inbound], "outbounds": [{"type": "direct"}]}
    runtime = subscription_limits.decorate_quic(runtime, subscription_limits.current_policy(sys.modules[__name__]), module)
    configure_quic_panel_route(runtime)
    telemetry_service = quic_telemetry_service(module_id, load_json(config_path, {}))
    if telemetry_service:
        runtime["services"] = [telemetry_service]
    previous_config = load_json(config_path, {})
    service = SERVICE_BY_MODULE[module_id]
    if previous_config == runtime and systemctl_active(service):
        start_quic_telemetry(module_id, runtime)
        port_allocation.release(f"mihomo:telemetry:{module_id}")
        return
    atomic_json(candidate, runtime)
    result = run(str(SINGBOX_BIN), "check", "-c", str(candidate))
    if result.returncode:
        candidate.unlink(missing_ok=True)
        raise RuntimeError((result.stderr or result.stdout).strip() or f"sing-box rejected {module} configuration")
    old_inbounds = previous_config.get("inbounds", []) if isinstance(previous_config, dict) else []
    old_port = int(old_inbounds[0].get("listen_port", 0)) if old_inbounds and isinstance(old_inbounds[0], dict) else 0
    previous = config_path.read_bytes() if config_path.exists() else None
    os.replace(candidate, config_path)
    try:
        run("systemctl", "reset-failed", service)
        run("systemctl", "restart", service, check=True)
        if not service_stably_active(service):
            raise RuntimeError(f"{manifest(module_id)['name']} service did not remain active")
        start_quic_telemetry(module_id, runtime)
        port_allocation.release(f"mihomo:telemetry:{module_id}")
        if old_port != int(settings["port"]) and shutil.which("ufw") and run("ufw", "status").stdout.startswith("Status: active"):
            run("ufw", "allow", f"{int(settings['port'])}/udp", "comment", f"GATE.312 Mihomo {module}")
            if old_port and old_port != int(settings["port"]):
                run("ufw", "delete", "allow", f"{old_port}/udp")
    except Exception:
        if previous is not None:
            config_path.write_bytes(previous)
            os.chmod(config_path, 0o600)
            run("systemctl", "restart", service)
        raise


def quic_telemetry_service(module_id: str, config: dict[str, Any]) -> dict[str, Any] | None:
    existing = next((row for row in config.get("services", []) if row.get("tag") == "panel-telemetry"), None)
    if existing and existing.get("listen") == "127.0.0.1" and existing.get("secret"):
        return existing
    version = re.search(r"(\d+)\.(\d+)", singbox_installed_version())
    if not version or tuple(map(int, version.groups())) < (1, 14):
        return None
    owner = f"mihomo:telemetry:{module_id}"
    port = free_module_port(19100, {"tcp"}, owner=owner)
    # The reservation is retained until the saved service config takes over.
    return {"type": "api", "tag": "panel-telemetry", "listen": "127.0.0.1", "listen_port": port,
            "secret": secrets.token_urlsafe(32)}


def start_quic_telemetry(module_id: str, config: dict[str, Any]) -> None:
    service = next((row for row in config.get("services", []) if row.get("tag") == "panel-telemetry"), None)
    if not service or service.get("listen") != "127.0.0.1" or not service.get("secret"):
        return
    address, secret = f"127.0.0.1:{int(service['listen_port'])}", service["secret"]
    with quic_telemetry_lock:
        previous = quic_telemetry.get(module_id)
        if previous and previous.address == address and previous.secret == secret:
            return
        if previous:
            previous.close()
        collector = ConnectionTelemetry(address, secret)
        quic_telemetry[module_id] = collector
        collector.start()


def ensure_reality_telemetry() -> None:
    if not component_is_managed():
        return
    with profile_mutation_lock:
        path = CONFIG_ROOT / "reality" / "config.json"
        config = load_json(path, {})
        if config and not config.get("policy", {}).get("levels", {}).get("0", {}).get("statsUserOnline") and systemctl_active(SERVICE_BY_MODULE["transport-reality"]):
            with profile_runtime_transaction({"transport-reality"}):
                apply_reality_config(path, config)
                if not service_stably_active(SERVICE_BY_MODULE["transport-reality"]):
                    raise RuntimeError("VLESS did not remain active after telemetry setup")


def configure_quic_panel_route(config: dict[str, Any]) -> bool:
    # Keep routing non-final so the authenticated user's quota/mark outbound
    # still applies. sing-box's resolver does not use the server's /etc/hosts.
    rule = {'domain': [subscription_access.PANEL_HOST], 'network': 'tcp', 'port': [80],
            'action': 'route-options', 'override_address': '127.0.0.1', 'override_port': 80}
    rules = config.setdefault('route', {}).setdefault('rules', [])
    if rules and rules[0] == rule:
        return False
    rules[:] = [rule, *(item for item in rules if item != rule)]
    return True


def ensure_quic_telemetry(module_id: str) -> None:
    if not component_is_managed():
        return
    with profile_mutation_lock:
        path = quic_root(module_id) / "config.json"
        if not path.exists() or not systemctl_active(SERVICE_BY_MODULE[module_id]):
            return
        config = load_json(path, {})
        if configure_quic_panel_route(config):
            write_quic_runtime(module_id)
            config = load_json(path, {})
        if not any(row.get("tag") == "panel-telemetry" for row in config.get("services", [])):
            # API services are available from sing-box 1.14. Older installs
            # remain usable and expose unknown stats until a core update.
            version = re.search(r"(\d+)\.(\d+)", singbox_installed_version())
            if not version or tuple(map(int, version.groups())) < (1, 14):
                return
            write_quic_runtime(module_id)
        else:
            start_quic_telemetry(module_id, config)


def quic_profile_stats(module_id: str, credential: dict[str, Any]) -> dict[str, Any]:
    with quic_telemetry_lock:
        collector = quic_telemetry.get(module_id)
    if collector:
        return collector.snapshot(str(credential.get("instance_id", "")))
    return {"active": None, "active_connections": None, "rx_bytes": None, "tx_bytes": None,
            "stats_available": False, "activity_available": False, "traffic_scope": "observation"}


def add_quic_credential(profile_id: str, module_id: str, connection_id: str, *, apply_runtime: bool = True) -> dict[str, Any]:
    module = quic_module_name(module_id)
    instance_id = uuid.uuid4().hex
    credential: dict[str, Any] = {
        "instance_id": instance_id,
        "password": secrets.token_urlsafe(32),
        "port": int(module_settings(module_id)["port"]),
        "sni": MIHOMO_REALITY_SNI_POOL[0],
        "skip_cert_verify": True,
    }
    if module == "tuic":
        credential["uuid"] = str(uuid.uuid4())
        credential["congestion_control"] = module_settings(module_id)["congestion_control"]
        credential["heartbeat"] = module_settings(module_id)["heartbeat"]
    else:
        settings = module_settings(module_id)
        credential.update({"up_mbps": int(settings["up_mbps"]), "down_mbps": int(settings["down_mbps"]), "obfs": bool(settings.get("obfs", True))})
        if credential["obfs"]:
            credential["obfs_password"] = quic_obfs_secret()
    path = quic_root(module_id) / "credentials" / f"{instance_id}.json"
    atomic_json(path, credential)
    try:
        if apply_runtime:
            write_quic_runtime(module_id)
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return credential


def remove_quic_credential(module_id: str, credential: dict[str, Any], *, apply_runtime: bool = True) -> None:
    instance_id = str(credential.get("instance_id", ""))
    if re.fullmatch(r"[0-9a-f]{32}", instance_id):
        (quic_root(module_id) / "credentials" / f"{instance_id}.json").unlink(missing_ok=True)
        if apply_runtime:
            write_quic_runtime(module_id)


def wg_like_dump(module_id: str) -> dict[str, dict[str, Any]] | None:
    tool = "wg" if module_id == "transport-wg" else "awg"
    interface = "mh-wg0" if module_id == "transport-wg" else "mh-awg0"
    result = run(tool, "show", interface, "dump")
    if result.returncode:
        return None
    output = result.stdout
    now = int(time.time())
    peers: dict[str, dict[str, Any]] = {}
    for row in output.splitlines()[1:]:
        columns = row.split("\t")
        if len(columns) < 8:
            continue
        key, _, endpoint, _, handshake, rx, tx, _ = columns[:8]
        handshake_at = int(handshake or 0)
        peers[key] = {
            "active": bool(handshake_at and 0 <= now - handshake_at <= 180),
            "activity_available": True,
            "stats_available": True,
            "activity_source": "handshake_180s",
            "endpoint": endpoint if endpoint and endpoint != "(none)" else None,
            "rx_bytes": int(tx or 0),
            "tx_bytes": int(rx or 0),
            "handshake_age_s": (now - handshake_at) if handshake_at else None,
        }
    return peers


def endpoint_latency_ms(endpoint: str | None) -> float | None:
    """Best-effort ICMP RTT for active peer endpoints, cached to keep stats cheap."""
    if not endpoint:
        return None
    value = endpoint.strip()
    host = value[1:value.find("]")] if value.startswith("[") and "]" in value else value.rsplit(":", 1)[0]
    if not host:
        return None
    now = time.monotonic()
    with latency_cache_lock:
        cached = latency_cache.get(host)
        if cached and now - cached[0] < 30:
            return cached[1]
    command = ["ping", "-n", "-c", "1", "-W", "1", host]
    if ":" in host:
        command.insert(1, "-6")
    try:
        result = subprocess.run(command, text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=2, check=False)
        match = re.search(r"time[=<]([0-9.]+)\s*ms", result.stdout)
        latency = round(float(match.group(1)), 1) if result.returncode == 0 and match else None
    except (OSError, subprocess.TimeoutExpired, ValueError):
        latency = None
    with latency_cache_lock:
        latency_cache[host] = (now, latency)
    return latency


def shadowsocks_profile_stats(profile_id: str, port: int, instance_id: str | None = None) -> dict[str, Any]:
    unit = f"vps-control-mihomo-ss@{instance_id or profile_id}.service"
    sample = load_json(DATA_ROOT / "shadowsocks-traffic" / f"{instance_id or profile_id}.json", {})
    fresh = 0 <= time.time() - sample.get("updated_at", 0) < 120
    result = run("ss", "-Htn", "state", "established", f"( sport = :{port} )")
    active_connections = len([line for line in result.stdout.splitlines() if line.strip()]) if result.returncode == 0 else None
    return {
        "active": active_connections > 0 if active_connections is not None else None,
        "service_active": systemctl_active(unit),
        "activity_source": "tcp_sessions",
        "rx_bytes": None,
        "tx_bytes": None,
        "used_bytes": sample.get("used_bytes") if fresh else None,
        "counter_epoch": sample.get("epoch"),
        "stats_available": fresh and sample.get("used_bytes") is not None,
        "activity_available": active_connections is not None,
        "active_connections": active_connections,
    }


@functools.lru_cache(maxsize=4)
def reality_online_enabled(config_path: Path, modified_ns: int) -> bool:
    config = load_json(config_path, {})
    return bool(config.get("policy", {}).get("levels", {}).get("0", {}).get("statsUserOnline"))


def reality_profile_stats(profile_id: str, connection_id: str | None = None) -> dict[str, Any]:
    email = f"mihomo-{profile_id}" + (f"-{connection_id}" if connection_id else "")
    config_path = CONFIG_ROOT / "reality" / "config.json"
    try:
        enabled = reality_online_enabled(config_path, config_path.stat().st_mtime_ns)
    except OSError:
        enabled = False
    return xray_telemetry.snapshot(reality_api_server(), email, enabled)


def profile_stats_payload(item: dict[str, Any], *, collect_latency: bool = True) -> dict[str, Any]:
    # Serialize reads together with checkpoints: a delayed older request must
    # not look like a core counter reset and count the same bytes twice.
    with traffic_sampling_lock:
        return collect_profile_stats(item, collect_latency=collect_latency)


def collect_profile_stats(item: dict[str, Any], *, collect_latency: bool = True) -> dict[str, Any]:
    profile_id = str(item.get("id", ""))
    connections: dict[str, Any] = {}
    wg_dump: dict[str, dict[str, Any]] | None = None
    awg_dump: dict[str, dict[str, Any]] | None = None
    unknown_peer = {"active": None, "rx_bytes": None, "tx_bytes": None, "stats_available": False, "activity_available": False}
    for connection in normalize_profile(item).get("connections", []):
        connection_id = str(connection.get("id", ""))
        module_id = str(connection.get("component", ""))
        credential = connection.get("credential", {})
        if module_id == "transport-wg":
            wg_dump = wg_like_dump("transport-wg") if wg_dump is None else wg_dump
            connections[connection_id] = wg_dump.get(str(credential.get("public_key", "")), dict(unknown_peer)) if wg_dump is not None else dict(unknown_peer)
        elif module_id == "transport-awg":
            awg_dump = wg_like_dump("transport-awg") if awg_dump is None else awg_dump
            connections[connection_id] = awg_dump.get(str(credential.get("public_key", "")), dict(unknown_peer)) if awg_dump is not None else dict(unknown_peer)
        elif module_id == "transport-shadowsocks":
            connections[connection_id] = shadowsocks_profile_stats(profile_id, int(credential.get("port", 0)), credential.get("instance_id"))
        elif module_id == "transport-snell":
            import snell_runtime
            connections[connection_id] = snell_runtime.stats(sys.modules[__name__], credential)
        elif module_id == "transport-reality":
            connections[connection_id] = reality_profile_stats(profile_id, connection_id)
        elif module_id in {"transport-hysteria2", "transport-tuic"}:
            connections[connection_id] = quic_profile_stats(module_id, credential)
    def directional(row):
        return row.get("stats_available", True) and row.get("rx_bytes") is not None and row.get("tx_bytes") is not None
    def activity(rows):
        known = sum(row.get("activity_available") is not False and type(row.get("active")) is bool for row in rows)
        return {"activity_available": known == len(rows), "activity_known": known,
                "activity_unknown": len(rows) - known}
    values = list(connections.values())
    for value in values:
        if collect_latency and value.get("endpoint") and (value.get("active") or int(value.get("active_connections", 0) or 0) > 0 or value.get("handshake_age_s") is not None):
            value["latency_ms"] = endpoint_latency_ms(str(value["endpoint"]))
    rx_bytes = sum(int(value.get("rx_bytes", 0) or 0) for value in values)
    tx_bytes = sum(int(value.get("tx_bytes", 0) or 0) for value in values)
    active = sum(1 for value in values if value.get("active") is True and value.get("activity_available") is not False)
    handshake_ages = [int(value["handshake_age_s"]) for value in values if value.get("handshake_age_s") is not None]
    device_summaries: dict[str, dict[str, Any]] = {}
    for device in item.get("devices", [{"id": "device-1"}]):
        device_id = str(device.get("id", "device-1"))
        ids = [str(connection.get("id")) for connection in item.get("connections", []) if connection.get("device_id", "device-1") == device_id]
        rows = [connections[value] for value in ids if value in connections]
        ages = [int(row["handshake_age_s"]) for row in rows if row.get("handshake_age_s") is not None]
        latencies = [float(row["latency_ms"]) for row in rows if row.get("latency_ms") is not None]
        device_summaries[device_id] = {"stats_available": not rows or any(directional(row) for row in rows), "stats_partial": any(not directional(row) for row in rows), **activity(rows), "configured": len(rows), "active": sum(1 for row in rows if row.get("active") is True and row.get("activity_available") is not False), "rx_bytes": sum(int(row.get("rx_bytes", 0) or 0) for row in rows), "tx_bytes": sum(int(row.get("tx_bytes", 0) or 0) for row in rows), "last_handshake_age_s": min(ages) if ages else None, "latency_ms": min(latencies) if latencies else None}
    latencies = [float(value["latency_ms"]) for value in values if value.get("latency_ms") is not None]
    try:
        usage = traffic_usage.snapshot(normalize_profile(item), connections, DATA_ROOT / "traffic-usage", load_json, atomic_json)
        for identity, evidence in usage.pop("traffic_evidence", {}).items():
            connections[identity].update(evidence)
    except (OSError, ValueError, KeyError, TypeError):
        usage = None
    return {"id": profile_id, "usage": usage, "connections": connections, "channels": connections, "devices": device_summaries, "summary": {"configured": len(values), "stats_available": not values or any(directional(value) for value in values), "stats_partial": any(not directional(value) for value in values), **activity(values), "active": active, "rx_bytes": rx_bytes, "tx_bytes": tx_bytes, "last_handshake_age_s": min(handshake_ages) if handshake_ages else None, "latency_ms": min(latencies) if latencies else None}}


@app.get("/api/mihomo/stats", dependencies=[Depends(auth_required)])
def profiles_stats() -> dict[str, Any]:
    """Return all profile counters in one request for overview consumers."""
    return {"items": [profile_stats_payload(item) for item in profiles()]}


@app.get("/api/mihomo/profiles/{profile_id}/stats", dependencies=[Depends(auth_required)])
def profile_stats(profile_id: str) -> dict[str, Any]:
    item = next((entry for entry in profiles() if entry.get("id") == profile_id), None)
    if not item:
        raise HTTPException(status_code=404, detail="Profile not found")
    return profile_stats_payload(item)


def provision(profile_id: str, module_id: str, connection_id: str = "default", settings: dict[str, Any] | None = None, defer_reality_restart: bool = False, privacy_enabled: bool = False, *, defer_quic_restart: bool = False) -> dict[str, Any]:
    try:
        address = server_addresses.primary_for_new_config(DATA_ROOT.parent, public_endpoint())
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    if module_id in ("transport-wg", "transport-awg"):
        return {**add_wg_credential(profile_id, module_id, connection_id), "server_address": address}
    if module_id == "transport-shadowsocks":
        return {**add_ss_credential(profile_id, connection_id, settings), "server_address": address}
    if module_id == "transport-snell":
        import snell_runtime
        return {**snell_runtime.add(sys.modules[__name__], profile_id, connection_id, settings), "server_address": address}
    if module_id == "transport-reality":
        return {**add_reality_credential(profile_id, connection_id, settings or {}, restart_service=not defer_reality_restart, reload_caddy=not defer_reality_restart, privacy_enabled=privacy_enabled), "server_address": address}
    if module_id in {"transport-hysteria2", "transport-tuic"}:
        return {**add_quic_credential(profile_id, module_id, connection_id, apply_runtime=not defer_quic_restart), "server_address": address}
    raise RuntimeError(f"{module_id} is not a transport")


def deprovision(profile_id: str, module_id: str, credential: dict[str, Any], defer_reality_restart: bool = False, *, defer_quic_restart: bool = False) -> None:
    if module_id in ("transport-wg", "transport-awg"):
        remove_wg_credential(profile_id, module_id, credential)
    elif module_id == "transport-shadowsocks":
        remove_ss_credential(profile_id, credential)
    elif module_id == "transport-snell":
        import snell_runtime
        snell_runtime.remove(sys.modules[__name__], credential)
    elif module_id == "transport-reality":
        remove_reality_credential(profile_id, credential, restart_service=not defer_reality_restart, reload_caddy=not defer_reality_restart)
    elif module_id in {"transport-hysteria2", "transport-tuic"}:
        remove_quic_credential(module_id, credential, apply_runtime=not defer_quic_restart)


def validate_channels(channels: list[str]) -> list[str]:
    result: list[str] = []
    for module_id in channels:
        if module_id not in TRANSPORTS:
            raise HTTPException(status_code=422, detail=f"{module_id} is not a Mihomo transport")
        if not module_is_installed(module_id):
            raise HTTPException(status_code=409, detail=f"Сначала установите {manifest(module_id)['name']} внутри Mihomo")
        if not module_is_ready(module_id):
            raise HTTPException(status_code=409, detail=f"Служба {manifest(module_id)['name']} не работает. Сначала восстановите службу.")
        if module_id not in result:
            result.append(module_id)
    return result


def validate_connection_inputs(values: list[ProfileConnectionInput], existing_connections: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    existing_by_id = {str(item.get("id")): item for item in (existing_connections or [])}
    used_ids: set[str] = set()
    used_targets: dict[str, set[str]] = {}
    for value in values:
        if value.component == "transport-reality" and value.settings.get("route_mode", "direct") in {"direct", "both"} and value.settings.get("target"):
            used_targets.setdefault(value.device_id, set()).add(str(value.settings["target"]).strip().rsplit(":", 1)[0].lower())
    for index, value in enumerate(values):
        component = value.component
        validate_channels([component])
        connection_id = value.id or f"connection-{index + 1}-{uuid.uuid4().hex[:6]}"
        if connection_id in used_ids:
            raise HTTPException(status_code=422, detail=f"Duplicate connection id: {connection_id}")
        used_ids.add(connection_id)
        settings_input = dict(value.settings)
        if component == "transport-reality" and settings_input.get("route_mode", "direct") in {"direct", "both"} and not settings_input.get("target"):
            used = used_targets.setdefault(value.device_id, set())
            available = [host for host in MIHOMO_REALITY_SNI_POOL if host not in used] or list(MIHOMO_REALITY_SNI_POOL)
            host = secrets.choice(available)
            used.add(host)
            settings_input["target"] = f"{host}:443"
        saved = existing_by_id.get(connection_id, {})
        saved_settings = saved.get("settings", {}) if saved.get("component") == component else {}
        if settings_input.get('relay_cdn') and 'relay_cdn_mode' not in settings_input:
            settings_input['relay_cdn_mode'] = saved_settings.get('relay_cdn_mode', 'after_cdn') if saved_settings.get('relay_cdn') else 'before_cdn'
        candidate_settings = {**connection_defaults(component), **settings_input}
        route_keys = ("route_mode", "cdn_domain", "tls_domain", "udp_domain", "relay_cdn", "relay_cdn_mode")
        if candidate_settings.get('relay_cdn'):
            route_keys += ('relay_host_id',)
        preserves_network_route = bool(saved_settings) and all(
            str(candidate_settings.get(key, "")).strip().lower() == str(saved_settings.get(key, "")).strip().lower()
            for key in route_keys
        )
        preserves_relay = bool(saved_settings) and all(
            candidate_settings.get(key, '') == saved_settings.get(key, '') for key in ('relay_host_id', 'relay_address'))
        settings = validate_connection(component, settings_input, allow_unverified_network_route=preserves_network_route,
                                       allow_disabled_relay=preserves_relay)
        result.append({"id": connection_id, "component": component, "name": value.name.strip() or manifest(component).get("name", component), "device_id": value.device_id, "settings": settings})
    import snell_delivery
    try:
        snell_delivery.validate(result)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    return result


def legacy_connection_inputs(channels: list[str]) -> list[dict[str, Any]]:
    return [{"id": f"connection-{index + 1}-{uuid.uuid4().hex[:6]}", "component": component, "name": manifest(component).get("name", component), "settings": connection_defaults(component)} for index, component in enumerate(validate_channels(channels))]


def apply_batched_reality_runtime(restart_service: bool = True) -> None:
    """Validate both consumers before one short Xray restart and one Caddy reload."""
    config_path = CONFIG_ROOT / "reality" / "config.json"
    config = load_json(config_path, {})
    if not isinstance(config, dict):
        raise RuntimeError("Mihomo Reality server configuration is invalid")
    apply_reality_config(config_path, config, restart_service=False)
    rebuild_vless_cdn_snippet()
    validate_caddy_config()
    firewall_helper = Path("/usr/local/sbin/vps-control-mihomo-vless-firewall")
    if firewall_helper.is_file():
        run(str(firewall_helper), "sync", check=True)
    firewall_policy = APP_ROOT / "api" / "cdn_security.py"
    if firewall_policy.is_file():
        run("/usr/bin/python3", str(firewall_policy), "firewall", check=True)
    if restart_service:
        run("systemctl", "reset-failed", "vps-control-mihomo-reality.service")
        run("systemctl", "restart", "vps-control-mihomo-reality.service", check=True)
        if not service_stably_active("vps-control-mihomo-reality.service"):
            raise RuntimeError("Mihomo VLESS service did not remain active after applying the profile")
    run("systemctl", "reload", "caddy.service", check=True)


def ensure_vless_panel_route(config: dict[str, Any]) -> None:
    """Keep the VPN-only panel reachable through VLESS without public exposure."""
    outbounds = config.setdefault("outbounds", [])
    # The admin.312.net virtual host listens on HTTP port 80. Port 8080
    # matches localhost in VPN-only mode and cannot serve the original Host.
    outbound = {"tag": "panel-local", "protocol": "freedom", "settings": {"redirect": "127.0.0.1:80"}}
    existing = next((index for index, item in enumerate(outbounds) if isinstance(item, dict) and item.get("tag") == "panel-local"), None)
    if existing is None:
        outbounds.append(outbound)
    else:
        outbounds[existing] = outbound
    routing = config.setdefault("routing", {"domainStrategy": "IPIfNonMatch", "rules": []})
    rules = routing.setdefault("rules", [])
    rule = {"type": "field", "domain": ["full:admin.312.net"], "outboundTag": "panel-local"}
    # Repair existing installs too, keeping this exception ahead of LAN blocks.
    rules[:] = [rule, *(item for item in rules if not isinstance(item, dict) or item.get("outboundTag") != "panel-local")]

def device_routing(profile: dict[str, Any], device_id: str) -> dict[str, Any]:
    """Profile routing is the base; explicit device values override it."""
    device = next((entry for entry in profile.get("devices", []) if str(entry.get("id")) == device_id), {})
    values = device.get("routing")
    base = profile.get("routing", {}) if isinstance(profile.get("routing"), dict) else {}
    result = routing_policy.merge_routing(base, values if isinstance(values, dict) else {})
    if result.get('structured_policy') == '@inherit': result.pop('structured_policy')
    for key in ("test_url", "interval", "tolerance", "health_timeout", "max_failed_times"):
        result.pop(key, None)
    if "windows_geolocation" in result and not (device.get("os") == "windows" and device.get("hwid_hash") and device_id != profile.get("common_device_id")):
        result["windows_geolocation"] = False
    return yaml_profile_routing(result)


def reconcile_profile_encryption(profile: dict[str, Any]) -> None:
    """Publish new credentials while keeping the old listeners for client refresh."""
    config_path = CONFIG_ROOT / "reality" / "config.json"
    config = load_json(config_path, {})
    changed = False
    runtime_changed = False
    expires_at = time.time() + GRACE_SECONDS
    for connection in profile.get("connections", []):
        if connection.get("component") != "transport-reality":
            continue
        enabled = bool(device_routing(profile, str(connection.get("device_id", "device-1"))).get("tunnel_privacy", False))
        credential = connection.get("credential", {})
        if xray_protocols.protocol(credential) != "vless":
            continue
        if enabled == bool(credential.get("encryption")):
            continue
        retiring = profile.setdefault("retiring_connections", [])
        previous = next((entry for entry in retiring if entry["id"] == connection["id"]), None)
        old_connection = deepcopy(connection)
        if previous:
            # Toggling back reuses the retained generation: at most two per channel.
            if bool(previous["credential"].get("encryption")) != enabled:
                raise HTTPException(status_code=409, detail="Дождитесь завершения предыдущего перехода подключения.")
            connection["credential"] = previous["credential"]
            retiring.remove(previous)
        else:
            decryption, encryption = vless_encryption_pair({"privacy_mode": "encrypted" if enabled else "standard"})
            try:
                connection["credential"] = stage_vless_transition(config, connection, decryption, encryption)
            except ValueError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            runtime_changed = True
        retiring.append({**old_connection, "expires_at": expires_at})
        credential = connection["credential"]
        if connection.get("settings", {}).get("port"):
            connection["settings"]["port"] = credential["port"]
        if not previous:
            route_id = credential["direct_tag"].removeprefix("mihomo-vless-")
            for kind in ("cdn", "tls"):
                if credential.get(f"{kind}_enabled"):
                    write_mihomo_vless_cdn(("tls-" if kind == "tls" else "") + route_id, True,
                                          credential[f"{kind}_domain"], credential[f"{kind}_path"],
                                          credential[f"{kind}_port"], credential[f"{kind}_transport"], rebuild=False)
        changed = True
    if changed:
        for device_id in {str(entry.get("device_id", "device-1")) for entry in profile.get("connections", [])}:
            validate_rendered_profile(render_profile(profile, device_id, resolve_relays=False))
        if runtime_changed:
            apply_reality_config(config_path, config, restart_service=False)
            apply_batched_reality_runtime()
        sync_legacy_profile_fields(profile)


def remove_retiring_connections(profile: dict[str, Any], connection_id: str) -> None:
    remaining = []
    for entry in profile.get("retiring_connections", []):
        if entry["id"] == connection_id:
            deprovision(profile["id"], entry["component"], entry["credential"], defer_reality_restart=True)
        else:
            remaining.append(entry)
    profile["retiring_connections"] = remaining


@serialized_profile_mutation
def cleanup_profile_transitions() -> None:
    if not component_is_managed():
        return
    data = profiles()
    now = time.time()
    due = [(profile, entry) for profile in data for entry in profile.get("retiring_connections", []) if entry["expires_at"] <= now]
    if not due:
        return
    with profile_runtime_transaction({"transport-reality"}):
        for profile, entry in due:
            deprovision(profile["id"], entry["component"], entry["credential"], defer_reality_restart=True)
            profile["retiring_connections"].remove(entry)
        apply_batched_reality_runtime(restart_service=systemctl_active("vps-control-mihomo-reality.service"))
        save_profiles(data)


def provision_connections(profile_id: str, definitions: list[dict[str, Any]], privacy_enabled: bool = False, profile: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    completed: list[dict[str, Any]] = []
    batch_reality = any(definition["component"] == "transport-reality" for definition in definitions)
    quic_modules = {"transport-hysteria2", "transport-tuic"}
    applied_quic: list[str] = []
    try:
        for definition in definitions:
            credential = provision(
                profile_id,
                definition["component"],
                definition["id"],
                definition.get("settings", {}),
                defer_reality_restart=batch_reality and definition["component"] == "transport-reality",
                defer_quic_restart=definition["component"] in quic_modules,
                privacy_enabled=bool(device_routing(profile, str(definition.get("device_id", "device-1"))).get("tunnel_privacy", False)) if profile is not None else privacy_enabled,
            )
            completed.append({**definition, "credential": credential})
        for module_id in sorted({row["component"] for row in completed} & quic_modules):
            applied_quic.append(module_id)
            write_quic_runtime(module_id)
        if batch_reality:
            apply_batched_reality_runtime()
        prepare_profile_relays({'id': profile_id, 'connections': completed}, os.getenv('VPS_CONTROL_OPERATION_ID'), partial=True)
    except Exception:
        for connection in reversed(completed):
            try:
                deprovision(
                    profile_id,
                    connection["component"],
                    connection.get("credential", {}),
                    defer_reality_restart=batch_reality and connection["component"] == "transport-reality",
                    defer_quic_restart=connection["component"] in quic_modules,
                )
            except Exception:
                pass
        for module_id in reversed(applied_quic):
            try:
                write_quic_runtime(module_id)
            except Exception:
                pass
        if batch_reality:
            try:
                apply_batched_reality_runtime()
            except Exception:
                pass
        raise
    return completed


def reconciliation_report(repair: bool = False) -> dict[str, Any]:
    saved_profiles = profiles()
    expected_reality_tags: set[str] = set()
    expected_route_ids: set[str] = set()
    expected_quic: dict[str, set[str]] = {"transport-hysteria2": set(), "transport-tuic": set()}
    for profile in saved_profiles:
        for connection in [*profile.get("connections", []), *profile.get("retiring_connections", [])]:
            component = str(connection.get("component", ""))
            credential = connection.get("credential", {})
            if component == "transport-reality":
                direct_tag = str(credential.get("direct_tag", ""))
                if direct_tag:
                    route_id = direct_tag.removeprefix("mihomo-vless-")
                    if int(credential.get("port", 0) or 0) > 0:
                        expected_reality_tags.add(direct_tag)
                    if credential.get("cdn_enabled"):
                        expected_reality_tags.add(f"mihomo-vless-cdn-{route_id}")
                        expected_route_ids.add(route_id)
                    if credential.get("tls_enabled"):
                        expected_reality_tags.add(f"mihomo-vless-tls-{route_id}")
                        expected_route_ids.add(f"tls-{route_id}")
            elif component in expected_quic and credential.get("instance_id"):
                expected_quic[component].add(str(credential["instance_id"]))

    reality_path = CONFIG_ROOT / "reality" / "config.json"
    reality_config = load_json(reality_path, {})
    managed_inbounds = {
        str(inbound.get("tag")) for inbound in reality_config.get("inbounds", [])
        if isinstance(inbound, dict) and str(inbound.get("tag", "")).startswith("mihomo-vless-")
    } if isinstance(reality_config, dict) else set()
    actual_routes = {path.stem for path in VLESS_CDN_ROUTE_ROOT.glob("*.json")} if VLESS_CDN_ROUTE_ROOT.exists() else set()
    orphan_tags = sorted(managed_inbounds - expected_reality_tags)
    missing_tags = sorted(expected_reality_tags - managed_inbounds)
    orphan_routes = sorted(actual_routes - expected_route_ids)
    missing_routes = sorted(expected_route_ids - actual_routes)
    quic: dict[str, Any] = {}
    changed_reality = False

    if repair and orphan_tags and isinstance(reality_config, dict):
        reality_config["inbounds"] = [inbound for inbound in reality_config.get("inbounds", []) if str(inbound.get("tag", "")) not in set(orphan_tags)]
        apply_reality_config(reality_path, reality_config, restart_service=False)
        changed_reality = True
    if repair:
        for route_id in orphan_routes:
            (VLESS_CDN_ROUTE_ROOT / f"{route_id}.json").unlink(missing_ok=True)
            changed_reality = True

    for module_id, expected_ids in expected_quic.items():
        root = quic_root(module_id) / "credentials"
        actual_ids = {path.stem for path in root.glob("*.json")} if root.exists() else set()
        orphan = sorted(actual_ids - expected_ids)
        missing = sorted(expected_ids - actual_ids)
        if repair:
            for instance_id in orphan:
                (root / f"{instance_id}.json").unlink(missing_ok=True)
            if orphan:
                write_quic_runtime(module_id)
        quic[module_id] = {"orphan_credentials": orphan, "missing_credentials": missing}

    if repair and changed_reality:
        apply_batched_reality_runtime()
    services = {}
    for module_id in sorted(TRANSPORTS):
        service = SERVICE_BY_MODULE.get(module_id)
        installed = module_is_installed(module_id)
        active = bool(service and systemctl_active(service))
        if repair and installed and service and not active:
            run("systemctl", "reset-failed", service)
            run("systemctl", "restart", service)
            active = systemctl_active(service)
        services[module_id] = {"installed": installed, "service": service or "", "active": active}
    issues = len(orphan_tags) + len(missing_tags) + len(orphan_routes) + len(missing_routes)
    issues += sum(len(value["orphan_credentials"]) + len(value["missing_credentials"]) for value in quic.values())
    return {"healthy": issues == 0 and all(not value["installed"] or value["active"] for value in services.values()), "repaired": repair, "reality": {"orphan_tags": orphan_tags, "missing_tags": missing_tags, "orphan_routes": orphan_routes, "missing_routes": missing_routes}, "quic": quic, "services": services}


@app.get("/api/mihomo/reconciliation", dependencies=[Depends(auth_required)])
def get_reconciliation() -> dict[str, Any]:
    return reconciliation_report(False)


@serialized_profile_mutation
@transactional_profile_mutation
def repair_reconciliation() -> dict[str, Any]:
    return reconciliation_report(True)


@app.get("/api/mihomo/profiles", dependencies=[Depends(auth_required)])
def list_profiles() -> dict[str, Any]:
    items = profiles()
    relay_registry = profile_relay_registry(items)
    return {"items": [profile_response(item, relay_registry=relay_registry) for item in items]}


@app.get('/api/mihomo/profiles/catalog', dependencies=[Depends(auth_required)])
def profile_catalog(offset: int = Query(0, ge=0, le=1000000), limit: int = Query(10, ge=1, le=20)):
    import mihomo_sources
    return mihomo_sources.catalog(sys.modules[__name__], offset, limit)


@app.get('/api/mihomo/profiles/{profile_id}/source', dependencies=[Depends(auth_required)])
def profile_source(profile_id: str, device_id: str | None = None,
                   section: Literal['devices', 'connections'] = 'connections',
                   offset: int = Query(0, ge=0, le=1000000), limit: int = Query(10, ge=1, le=20),
                   expected_revision: str | None = Query(None, pattern=r'^[a-f0-9]{64}$')):
    import mihomo_sources
    return mihomo_sources.source(sys.modules[__name__], profile_id, device_id, section, offset, limit, expected_revision)


@app.get("/api/mihomo/profiles/schema", dependencies=[Depends(auth_required)])
def profile_schema() -> dict[str, Any]:
    return {"create": ProfileCreate.model_json_schema(), "update": ProfileUpdate.model_json_schema(),
            "routing": routing_schema(), "structured_policy_schema": routing_policy.Policy.model_json_schema(),
            "instructions": "Первое устройство — общая конфигурация профиля. device_id каждого подключения должен входить в devices. "
                            "Для connections используйте component и settings из /modules; секреты создаёт сервер. "
                            "structured_policy передавайте JSON-строкой в routing; группы без правил не направляют трафик."}


# Application signatures precede generic core names: Hiddify advertises
# "like ClashMeta v2ray sing-box" in its User-Agent. Recognition is separate
# from application verification in client-verification.json.
CLIENT_SIGNATURES = (
    (r"\bnodera\b", "Nodera", ("mihomo",)),
    (r"\bv2rage\b", "v2RAGE", ("uri",)),
    (r"\brocketvpn\b", "RocketVPN", ("uri",)),
    (r"\bhapp\b", "Happ", ("xray",)),
    (r"\bv2rayn\b", "v2rayN", ("xray",)),
    (r"\bkaring\b", "Karing", ("mihomo", "singbox")),
    (r"\bhiddify(?:nextx?|app)?\b", "Hiddify", ("mihomo", "singbox")),
    (r"\bflclash[- ]?x\b", "FlClashX", ("mihomo",)),
    (r"\bflclash\b", "FlClash", ("mihomo",)),
    (r"\bprizrak[- ]?box\b", "Prizrak-Box", ("mihomo",)),
    (r"\b(?:clash[- ]?)?nyanpasu\b", "Clash Nyanpasu", ("mihomo",)),
    (r"\bkoala[- ]?clash\b", "Koala Clash", ("mihomo",)),
    (r"\bsparkle\b", "Sparkle", ("mihomo",)),
    (r"\b(?:clash|mihomo)[- ]?party\b", "Clash Party", ("mihomo",)),
    (r"\bclash[- ]?verge(?:[- ]?rev)?\b", "Clash Verge Rev", ("mihomo",)),
    (r"\bclash[- ]?mi\b", "Clash Mi", ("mihomo",)),
    (r"\b(?:clashmetaforandroid|clash[- ]meta[- ]for[- ]android|cfa|cmfa)\b", "Clash Meta for Android", ("mihomo",)),
    (r"\bsing[- ]?box[- ]launcher\b", "Sing-Box Launcher", ("singbox",)),
    (r"\bsing[- ]?box[- ]?mt\b", "sing-box MT", ("singbox",)),
    (r"\bsfa\b", "sing-box for Android", ("singbox",)),
    (r"\bsf[imt]\b", "sing-box for Apple", ("singbox",)),
    (r"\bsf[wd]\b", "sing-box for Desktop", ("singbox",)),
)


def client_identity(metadata: dict[str, Any]) -> tuple[str, tuple[str, ...]]:
    import_client = metadata.get("import_client")
    if import_client in CLIENT_HINTS:
        format = {"happ": "xray", "singbox": "singbox", "v2rage": "uri"}[import_client]
        return CLIENT_HINTS[import_client], (format,)
    identities = [str(metadata.get(key) or "").lower() for key in ("user_agent", "client_name")]
    for identity in identities:
        for pattern, name, formats in CLIENT_SIGNATURES:
            if re.search(pattern, identity):
                return name, formats
    for identity in identities:
        if re.search(r"\b(?:clash(?:meta)?|mihomo)\b", identity):
            return "Mihomo / Clash", ("mihomo",)
        if re.search(r"\bsing[- ]?box\b", identity):
            return "sing-box", ("singbox",)
    return "", ()


def client_formats(metadata: dict[str, Any]) -> tuple[str, ...]:
    """Recognized exporter families, not verified application compatibility."""
    return client_identity(metadata)[1]


def observed_client_versions(user_agent: str, client_name: str) -> dict[str, str]:
    result = {"client_version": "", "core_name": "", "core_version": ""}
    for pattern, name, _ in CLIENT_SIGNATURES:
        if name != client_name:
            continue
        match = re.search(pattern + r"[/ ]v?([0-9]+(?:\.[0-9]+){0,3}(?:[-+][A-Za-z0-9.-]+)?)", user_agent, re.IGNORECASE)
        if match:
            result["client_version"] = match.group(1)
            break
    core = re.search(r"\b(mihomo|sing[- ]box|xray)[/ ]v?([0-9]+(?:\.[0-9]+){0,3}(?:[-+][A-Za-z0-9.-]+)?)", user_agent, re.IGNORECASE)
    if core:
        name = core.group(1).casefold()
        result.update(core_name="sing-box" if name.startswith("sing") else "Xray" if name == "xray" else "Mihomo", core_version=core.group(2))
    return result


def client_identity_key(metadata: dict[str, Any]) -> str:
    name = client_identity(metadata)[0]
    if name:
        return name.casefold()
    # Ignore versions: updating an application must preserve its credentials.
    agent = str(metadata.get("user_agent") or metadata.get("client_name") or "").strip()
    return re.split(r"[/\s]", agent, maxsplit=1)[0].casefold() or "undefined"


def device_matches_client(device: dict[str, Any], metadata: dict[str, Any]) -> bool:
    saved = device.get("client_identity_key") or client_identity_key(device)
    # Before Nodera was recognized, its Mihomo UA used the generic family key.
    # Only migrate devices whose retained metadata proves they already used Nodera.
    if saved == "mihomo / clash" and client_identity_key(device) == "nodera" and client_identity_key(metadata) == "nodera":
        return True
    return saved == client_identity_key(metadata) or (saved == "undefined" and not device.get("client_identity_key"))


def verification_routing(profile: dict[str, Any], device_id: str) -> dict[str, Any]:
    """Include exporter inheritance without inheriting device-only switches."""
    values = device_routing(profile, device_id)
    routing = routing_policy.merge_routing(routing_settings(), values)
    routing["_personal_rule_lines"] = personal_rule_lines_for_device(profile, device_id, routing)
    for key in (*DIRECT_RULE_PRESETS.keys(), "direct_games_enabled", "direct_games_udp_enabled", "direct_p2p_enabled", "tunnel_ech", "tunnel_privacy"):
        routing[key] = bool(values.get(key, False))
    return routing


def verification_digest(value: Any) -> str:
    """Detect content changes without exposing private rules or resolver URLs."""
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def client_verification_scenario(profile: dict[str, Any], device_id: str) -> dict[str, Any]:
    """Public protocol requirements, never keys, tokens, target hosts or HWID."""
    profile = normalize_profile(deepcopy(profile))
    profile["connections"] = subscription_limits.client_connections(profile, profile["connections"])
    connections = []
    for connection in profile["connections"]:
        if str(connection.get("device_id")) != device_id:
            continue
        credential = connection.get("credential", {})
        settings = connection.get("settings", {})
        component = connection["component"]
        value = {"component": component}
        if component == "transport-reality":
            if xray_protocols.protocol(credential) != 'vless':
                value['xray_protocol'] = xray_protocols.protocol(credential)
            mode = settings.get("route_mode") or credential.get("route_mode") or "direct"
            variants = ["direct", "cdn"] if mode == "both" and (settings.get("cdn_enabled") or credential.get("cdn_enabled")) else ["direct" if mode == "both" else mode]
            value["routes"] = [{"kind": variant, "transport": (settings.get("transport") or credential.get("transport") or reality_connection_settings().get("transport", "xhttp")) if variant == "direct" else (settings.get(f"{variant}_transport") or credential.get(f"{variant}_transport") or ("websocket" if variant == "cdn" else "xhttp"))} for variant in variants]
            value["encryption"] = bool(credential.get("encryption"))
        # Settings which change protocol behaviour; endpoints/identities do not
        # define a different application capability scenario.
        effective_options = {**{key: credential[key] for key in client_compatibility.PROTOCOL_OPTIONS if key in credential}, **settings}
        value["options"] = {key: effective_options[key] for key in sorted(effective_options) if key in client_compatibility.PROTOCOL_OPTIONS}
        pin_credential = {**credential, **{key: value for key, value in settings.items() if key in client_connection_keys(component)}}
        pin_credential = mihomo_quic_certificate(component, pin_credential)
        value["certificate_pinning"] = bool(pin_credential.get("certificate_fingerprint"))
        if component == "transport-awg":
            value["amnezia"] = {key: credential.get("amnezia", {}).get(key) for key in ("version", "jc", "jmin", "jmax", "s1", "s2", "h1", "h2", "h3", "h4")}
        if component == "transport-shadowsocks":
            value["cipher"] = settings.get("method") or credential.get("method", "chacha20-ietf-poly1305")
        connections.append(value)
    routing = verification_routing(profile, device_id)
    dns = dns_settings()
    return {"connections": sorted(connections, key=lambda value: json.dumps(value, sort_keys=True)),
            "features": sorted(key for key in FEATURES | RULES if routing.get(key)),
            "strategy": routing.get("strategy", ""),
            "custom_rules": bool(routing.get("rules")),
            "rules_revision": verification_digest(profile_rules(routing)),
            "personal_rule_kinds": sorted({rule["kind"] for rule in personal_rules_for_device(profile, device_id)}),
            "dns": {key: dns.get(key) for key in ("enhanced_mode", "ipv6", "prefer_h3")},
            "dns_revision": verification_digest(dns),
            "routing_revision": verification_digest({key: value for key, value in {**routing_defaults(), **routing}.items() if key not in {"_personal_rule_lines", "client_config_format"}})}


def verified_profile_clients(profile: dict[str, Any], device_id: str) -> list[dict[str, Any]]:
    records = client_compatibility.verified_records()
    if not records:
        return []
    scenario = client_verification_scenario(profile, device_id)
    routing = verification_routing(profile, device_id)
    selected = [connection for connection in normalize_profile(deepcopy(profile))["connections"] if str(connection.get("device_id")) == device_id]
    result = []
    for record in client_compatibility.matching_records(scenario, records):
        format = record["format"]
        if format != "mihomo":
            continue
        compatible = compatible_routing(routing, record["os"])
        if any(routing.get(key) and compatible.get(key) != routing[key] for key in FEATURES | RULES | {"strategy", "rules"}):
            continue
        if any(not connection_supported(connection, reality_connection_settings) or connection.get("credential", {}).get("encryption") and "tunnel_privacy" not in device_capabilities()["features"] for connection in selected):
            continue
        result.append(record)
    return result


@app.get("/api/mihomo/profiles/{profile_id}/client-verification", dependencies=[Depends(auth_required)])
def profile_client_verification(profile_id: str, device_id: str | None = None) -> dict[str, Any]:
    profile = next((item for item in profiles() if item.get("id") == profile_id), None)
    if profile is None:
        raise HTTPException(status_code=404, detail="Profile not found")
    profile = normalize_profile(deepcopy(profile))
    selected = device_id or str(profile["common_device_id"])
    if not any(str(device["id"]) == selected for device in profile["devices"]):
        raise HTTPException(status_code=404, detail="Profile device not found")
    return {"profile_id": profile_id, "device_id": selected,
            "scenario": client_verification_scenario(profile, selected),
            "verified_clients": [client_compatibility.public_record(record) for record in verified_profile_clients(profile, selected)]}


def validate_profile_devices(devices: list[dict[str, Any]], common_id: str, existing: list[dict[str, Any]] | None = None) -> None:
    known = {str(device["id"]): device for device in (existing or [])}
    for device in devices:
        device_id = str(device["id"])
        device["routing"] = yaml_profile_routing(device.get("routing"))
        if device.get("manual"):
            if device_id == common_id or not known.get(device_id, {}).get("manual"):
                raise HTTPException(status_code=422, detail="Клиенты без HWID используют общий профиль")
            device["hwid_hash"] = None
        elif device_id != common_id and device_id not in known:
            raise HTTPException(status_code=422, detail="Индивидуальные устройства регистрируются автоматически по HWID")


def validate_profile_inputs(payload: ProfileCreate):
    from mihomo_sources import resolve_copy
    payload = resolve_copy(sys.modules[__name__], payload)
    definitions = validate_connection_inputs(payload.connections) if payload.connections is not None else legacy_connection_inputs(payload.channels)
    validate_cdn_delivery(definitions)
    devices = [{**device.model_dump(), "routing": validate_routing(device.routing, current={})} for device in payload.devices]
    if payload.connections is None:
        for definition in definitions:
            definition["device_id"] = devices[0]["id"]
    validate_profile_devices(devices, str(devices[0]["id"]))
    validate_personal_rule_ids(devices)
    validate_client_capabilities({"devices": devices, "connections": definitions, "common_device_id": devices[0]["id"]})
    device_ids = {device["id"] for device in devices}
    if len(device_ids) != len(devices) or any(definition.get("device_id", "device-1") not in device_ids for definition in definitions):
        raise HTTPException(status_code=422, detail="Profile devices are invalid or a connection references a missing device")
    routing = validate_routing(payload.routing, current={})
    return definitions, devices, routing


@app.post("/api/mihomo/profiles/validate", dependencies=[Depends(auth_required)])
def preview_profile(payload: ProfileCreate) -> dict[str, Any]:
    definitions, _, _ = validate_profile_inputs(payload)
    return {"valid": True, **({'copy_preview': {'source_profile_id': payload.copy_from.profile_id,
            'source_device_id': payload.copy_from.device_id, 'target_name': payload.name,
            'connection_count': len(definitions), 'new_credentials': True,
            'copy_routing': payload.copy_from.copy_routing, 'copy_personal_rules': False,
            'copy_hwid': False, 'copy_source_limits': False}} if payload.copy_from else {})}


@serialized_profile_mutation
def create_profile(payload: ProfileCreate) -> dict[str, Any]:
    if payload.operation_id:
        existing = next((entry for entry in profiles() if entry.get("create_operation_id") == payload.operation_id), None)
        if existing:
            return profile_response(existing)
    definitions, devices, routing = validate_profile_inputs(payload)
    profile_id = uuid.uuid4().hex[:12]
    write_action(f"profile-create:{profile_id}", f"Создание профиля «{payload.name}»…", progress=15)
    try:
        with profile_runtime_transaction({definition["component"] for definition in definitions}):
            connections = provision_connections(profile_id, definitions, profile={"devices": devices, "routing": routing})
            item = {
                "id": profile_id,
                "name": payload.name.strip(),
                "connections": connections,
                "devices": devices,
                "common_device_id": devices[0]["id"],
                "subscriptions": {},
                "subscription_token": secrets.token_urlsafe(32),
                "routing": routing,
                "create_operation_id": payload.operation_id or "",
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
            if payload.limits is not None:
                subscription_limits.set_limits(item, payload.limits.model_dump())
            sync_legacy_profile_fields(item)
            item["create_revision"] = profile_revision(item)
            data = profiles()
            data.append(item)
            save_profiles(data)
    except Exception as exc:
        write_action(f"profile-create:{profile_id}", str(exc), state="failed", progress=100)
        if isinstance(exc, HTTPException):
            raise
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    write_action(f"profile-create:{profile_id}", f"Профиль «{item['name']}» создан", state="done", progress=100)
    return profile_response(item)


def require_subscription_panel_path(data):
    mode = cdn_security.read_env(cdn_security.ENV).get('ACCESS_MODE', os.getenv('ACCESS_MODE'))
    if mode == 'vpn' and not subscription_access.available(DATA_ROOT.parent, profiles=data):
        raise HTTPException(409, "Сначала откройте публичный доступ: нельзя удалить последний действующий канал подписки Mihomo")


@serialized_profile_mutation
@transactional_profile_mutation
def update_profile(profile_id: str, payload: ProfileUpdate) -> dict[str, Any]:
    data = profiles()
    previous_connections = deepcopy(next((item.get('connections', []) for item in data if item.get('id') == profile_id), []))
    item = next((entry for entry in data if entry.get("id") == profile_id), None)
    if not item:
        raise HTTPException(status_code=404, detail="Profile not found")
    if payload.operation_id and item.get("last_operation_id") == payload.operation_id:
        return profile_response(item)
    candidate = deepcopy(data)
    preview = next(entry for entry in candidate if entry['id'] == profile_id)
    if payload.limits is not None:
        subscription_limits.set_limits(preview, payload.limits.model_dump())
    if payload.devices is not None:
        preview['devices'] = [device.model_dump() for device in payload.devices]
    if payload.connections is not None:
        requested = {definition.id: definition for definition in payload.connections}
        preview['connections'] = [connection for connection in preview.get('connections', [])
                                  if connection['id'] in requested and connection['component'] == requested[connection['id']].component]
    elif payload.channels is not None:
        preview['connections'] = [connection for connection in preview.get('connections', []) if connection['component'] in payload.channels]
    require_subscription_panel_path(candidate)
    write_action(f"profile-update:{profile_id}", f"Обновление профиля «{item.get('name', '')}»…", progress=15)
    if payload.name is not None:
        item["name"] = payload.name.strip()
    if payload.limits is not None:
        subscription_limits.set_limits(item, payload.limits.model_dump())
    if payload.routing is not None:
        item["routing"] = validate_routing(payload.routing, current=item.get("routing", {}))
    if payload.devices is not None:
        devices = [{**device.model_dump(), "routing": validate_routing(device.routing, current={})} for device in payload.devices]
        saved_devices = {str(device["id"]): device for device in item.get("devices", [])}
        for device in devices:
            saved = saved_devices.get(str(device["id"]), {})
            if saved.get("hwid_hash"):
                device["hwid_hash"] = saved["hwid_hash"]
                device["last_seen_at"] = saved.get("last_seen_at")
                for key in ("user_agent", "client_name", "client_version", "core_name", "core_version", "client_identity_key", "import_client", "os", "os_version"):
                    device[key] = saved.get(key)
        if len({device["id"] for device in devices}) != len(devices):
            raise HTTPException(status_code=422, detail="Duplicate profile device id")
        common_device_id = str(item.get("common_device_id") or item.get("devices", [{}])[0].get("id", ""))
        if common_device_id not in {device["id"] for device in devices}:
            raise HTTPException(status_code=422, detail="Общие настройки профиля нельзя удалить")
        validate_profile_devices(devices, common_device_id, item.get("devices", []))
        validate_personal_rule_ids(devices)
        item["devices"] = devices
        item["subscriptions"] = {}
    if payload.connections is not None:
        reality_changed = False
        definitions = validate_connection_inputs(payload.connections, item.get("connections", []))
        validate_cdn_delivery(definitions, profile_id)
        device_ids = {str(device.get("id")) for device in item.get("devices", [])}
        if any(definition.get("device_id") not in device_ids for definition in definitions):
            raise HTTPException(status_code=422, detail="A connection references a missing profile device")
        current_connections = {str(connection.get("id")): connection for connection in item.get("connections", [])}
        next_ids = {definition["id"] for definition in definitions}
        for connection_id, connection in current_connections.items():
            if connection_id not in next_ids:
                defer = connection["component"] == "transport-reality"
                reality_changed = reality_changed or defer
                remove_retiring_connections(item, connection_id)
                deprovision(profile_id, connection["component"], connection.get("credential", {}), defer_reality_restart=defer)
        next_connections: list[dict[str, Any]] = []
        for definition in definitions:
            current_connection = current_connections.get(definition["id"])
            client_keys = client_connection_keys(definition["component"])
            current_server_settings = {key: value for key, value in (current_connection or {}).get("settings", {}).items() if key not in {"cdn_ech", "privacy_mode"} | client_keys}
            next_server_settings = {key: value for key, value in definition.get("settings", {}).items() if key not in {"cdn_ech", "privacy_mode"} | client_keys}
            if current_connection and current_connection.get("component") == definition["component"] and current_server_settings == next_server_settings:
                next_connections.append({**definition, "credential": current_connection.get("credential", {})})
            else:
                if current_connection:
                    defer = current_connection["component"] == "transport-reality"
                    reality_changed = reality_changed or defer
                    remove_retiring_connections(item, definition["id"])
                    deprovision(profile_id, current_connection["component"], current_connection.get("credential", {}), defer_reality_restart=defer)
                defer = definition["component"] == "transport-reality"
                reality_changed = reality_changed or defer
                next_connections.append({**definition, "credential": provision(profile_id, definition["component"], definition["id"], definition.get("settings", {}), defer_reality_restart=defer, privacy_enabled=bool(device_routing(item, str(definition.get("device_id", "device-1"))).get("tunnel_privacy", False)))})
        if reality_changed:
            apply_batched_reality_runtime()
        item["connections"] = next_connections
        sync_legacy_profile_fields(item)
    device_ids = {str(device.get("id")) for device in item.get("devices", [])}
    if any(connection.get("device_id", "device-1") not in device_ids for connection in item.get("connections", [])):
        raise HTTPException(status_code=422, detail="A connection references a missing profile device")
    elif payload.channels is not None:
        next_channels = validate_channels(payload.channels)
        current_connections = list(item.get("connections", []))
        next_connections = []
        for connection in current_connections:
            if connection["component"] in next_channels:
                next_connections.append(connection)
            else:
                remove_retiring_connections(item, connection["id"])
                deprovision(profile_id, connection["component"], connection.get("credential", {}))
        retained_modules = {connection["component"] for connection in next_connections}
        try:
            for module_id in next_channels:
                if module_id not in retained_modules:
                    connection_id = uuid.uuid4().hex
                    device_id = item["common_device_id"]
                    next_connections.append({
                        "id": connection_id, "component": module_id,
                        "name": manifest(module_id).get("name", module_id),
                        "device_id": device_id, "settings": {},
                        "credential": provision(profile_id, module_id, connection_id,
                                                privacy_enabled=bool(device_routing(item, device_id).get("tunnel_privacy", False))),
                    })
        except Exception as exc:
            write_action(f"profile-update:{profile_id}", str(exc), state="failed", progress=100)
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        # Keep modern instances, device ownership and credentials intact even
        # when an older API client edits the legacy channel selection.
        item["connections"] = next_connections
        sync_legacy_profile_fields(item)
    prepare_profile_relays(item, payload.operation_id, previous_connections)
    reconcile_profile_encryption(item)
    item["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    item["last_operation_id"] = payload.operation_id or ""
    item["last_operation_revision"] = profile_revision(item) if payload.operation_id else ""
    save_profiles(data)
    write_action(f"profile-update:{profile_id}", f"Профиль «{item['name']}» обновлён", state="done", progress=100)
    return profile_response(item)


@serialized_profile_mutation
@transactional_profile_mutation
def delete_profile_device(profile_id: str, device_id: str) -> dict[str, Any]:
    data = profiles()
    index = next((index for index, entry in enumerate(data) if entry.get("id") == profile_id), None)
    if index is None:
        raise HTTPException(status_code=404, detail="Profile not found")
    item = normalize_profile(data[index])
    if device_id == item["common_device_id"]:
        raise HTTPException(status_code=422, detail="Общие настройки профиля нельзя удалить")
    if not any(device["id"] == device_id for device in item["devices"]):
        return {"removed": device_id, "already_removed": True}
    candidate = deepcopy(data)
    preview = next(entry for entry in candidate if entry['id'] == profile_id)
    preview['devices'] = [device for device in item['devices'] if device['id'] != device_id]
    require_subscription_panel_path(candidate)
    operation = f"device-delete:{profile_id}:{device_id}"
    write_action(operation, "Удаление устройства и его подключений…", progress=20)
    reality_changed = False
    for connection in [*item["connections"], *item.get("retiring_connections", [])]:
        if connection.get("device_id") != device_id:
            continue
        defer = connection["component"] == "transport-reality"
        reality_changed = reality_changed or defer
        deprovision(profile_id, connection["component"], connection.get("credential", {}), defer_reality_restart=defer)
    if reality_changed:
        apply_batched_reality_runtime()
    item["devices"] = [device for device in item["devices"] if device["id"] != device_id]
    item["connections"] = [entry for entry in item["connections"] if entry.get("device_id") != device_id]
    if "retiring_connections" in item:
        item["retiring_connections"] = [entry for entry in item["retiring_connections"] if entry.get("device_id") != device_id]
    item["subscriptions"] = {}
    item["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    sync_legacy_profile_fields(item)
    data[index] = item
    save_profiles(data)
    write_action(operation, "Устройство удалено", state="done", progress=100)
    return {"removed": device_id}


@serialized_profile_mutation
@transactional_profile_mutation
def delete_profile(profile_id: str, expected_revision: str | None = None) -> dict[str, Any]:
    data = profiles()
    item = next((entry for entry in data if entry.get("id") == profile_id), None)
    if not item:
        return {"removed": profile_id, "already_removed": True}
    check_profile_revision(item, expected_revision)
    require_subscription_panel_path([entry for entry in data if entry.get('id') != profile_id])
    write_action(f"profile-delete:{profile_id}", f"Удаление профиля «{item.get('name', '')}»…", progress=20)
    errors: list[str] = []
    reality_changed = False
    for connection in [*item.get("connections", []), *item.get("retiring_connections", [])]:
        try:
            defer = connection.get("component") == "transport-reality"
            reality_changed = reality_changed or defer
            deprovision(profile_id, connection.get("component", ""), connection.get("credential", {}), defer_reality_restart=defer)
        except Exception as exc:
            errors.append(f"{connection.get('name') or connection.get('component')}: {exc}")
    if errors:
        detail = "; ".join(errors)
        write_action(f"profile-delete:{profile_id}", detail, state="failed", progress=100)
        # Keep profile metadata visible. Some adapters are idempotent, so the
        # administrator can retry deletion instead of losing track of a live
        # credential that failed to deprovision.
        raise HTTPException(status_code=500, detail=f"Не удалось полностью удалить профиль: {detail}")
    if reality_changed:
        apply_batched_reality_runtime()
    save_profiles([entry for entry in data if entry.get("id") != profile_id])
    write_action(f"profile-delete:{profile_id}", "Профиль удалён", state="done", progress=100)
    return {"removed": profile_id}


def q(value: Any) -> str:
    return json.dumps(str(value), ensure_ascii=False)


def client_connection_keys(component: str) -> set[str]:
    advanced = {field["key"] for field in MIHOMO_CLIENT_FIELDS.get(component, ())}
    return advanced | {"relay_host_id", "relay_address", "udp_domain"} | {
        "transport-wg": {"mtu", "keepalive"}, "transport-awg": {"mtu", "keepalive", "jc", "jmin", "jmax"},
        "transport-reality": {"fingerprint"},
        "transport-hysteria2": {"up_mbps", "down_mbps", "sni", "skip_cert_verify"},
        "transport-tuic": {"congestion_control", "heartbeat", "udp_relay_mode", "sni", "skip_cert_verify", "zero_rtt"},
        "transport-snell": {"udp", "reuse", "carrier_connection_id", "relay_transport"},
    }.get(component, set())


def effective_client_connections(connections: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Export applied shared listener settings, not a credential's creation-time copy."""
    result = []
    for connection in connections:
        module = connection.get("component")
        credential = dict(connection.get("credential", {}))
        if module in {"transport-hysteria2", "transport-tuic"}:
            config = load_json(quic_root(module) / "config.json", {})
            inbound = next((row for row in config.get("inbounds", []) if row.get("type") == quic_module_name(module)), {})
            if inbound.get("listen_port"):
                credential["port"] = inbound["listen_port"]
                for key in ("up_mbps", "down_mbps", "congestion_control", "heartbeat"):
                    if key in inbound:
                        credential[key] = inbound[key]
                if module == "transport-hysteria2":
                    obfs = inbound.get("obfs", {})
                    credential["obfs"] = obfs.get("type") == "salamander"
                    if credential["obfs"]:
                        credential["obfs_password"] = obfs["password"]
        elif module in WG_CONFIG_BY_MODULE:
            try:
                source = WG_CONFIG_BY_MODULE[module].read_text(encoding="utf-8").split("[Peer]", 1)[0]
            except OSError:
                source = ""
            for name, key in (("ListenPort", "port"), ("MTU", "mtu")):
                match = re.search(r"(?mi)^" + name + r"\s*=\s*(\d+)", source)
                if match:
                    credential[key] = int(match[1])
            if module == "transport-awg" and source:
                amnezia = dict(credential.get("amnezia", {}))
                for key in ("jc", "jmin", "jmax", "s1", "s2", "h1", "h2", "h3", "h4"):
                    match = re.search(r"(?mi)^" + key + r"\s*=\s*(\d+)", source)
                    if match:
                        amnezia[key] = int(match[1])
                credential["amnezia"] = amnezia
        credential.update({key: value for key, value in connection.get("settings", {}).items() if key in client_connection_keys(str(module))})
        if connection.get('settings', {}).get('udp_domain') and not connection.get('settings', {}).get('relay_host_id'):
            credential['server_address'] = connection['settings']['udp_domain']
        if module == "transport-awg":
            credential["amnezia"] = {**credential.get("amnezia", {}), **{key: value for key, value in connection.get("settings", {}).items() if key in {"jc", "jmin", "jmax"}}}
        result.append({**connection, "credential": credential})
    return result


def mihomo_client_options(component: str, credential: dict[str, Any]) -> list[str]:
    lines = []
    for field in MIHOMO_CLIENT_FIELDS.get(component, ()):
        key = field.get("export_key")
        value = credential.get(field["key"])
        if key and value not in (None, "", 0, False):
            lines.append(f"    {key}: {json.dumps(value, ensure_ascii=False)}")
    return lines


def render_proxy(module_id: str, credential: dict[str, Any], proxy_name: str) -> list[str]:
    credential = mihomo_quic_certificate(module_id, credential)
    return _render_proxy(module_id, credential, proxy_name) + mihomo_client_options(module_id, credential)


def mihomo_quic_certificate(module_id: str, credential: dict[str, Any]) -> dict[str, Any]:
    """Pin the applied QUIC listener's leaf certificate instead of trusting any certificate.

    The configured SNI and explicit PKI/pin choices remain intact. The exported
    fingerprint performs verification even when skip-cert-verify is selected.
    Other exporters do not inherit this Mihomo-only certificate option.
    """
    if module_id not in {"transport-hysteria2", "transport-tuic"} or credential.get("certificate_fingerprint") or not credential.get("skip_cert_verify", True):
        return credential
    config = load_json(quic_root(module_id) / "config.json", {})
    inbound = next((row for row in config.get("inbounds", []) if row.get("type") == quic_module_name(module_id)), {})
    certificate = inbound.get("tls", {}).get("certificate_path")
    if not certificate:
        return credential
    try:
        source = Path(certificate).read_text(encoding="utf-8")
        leaf = re.search(r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", source, re.S)
        if not leaf or len(source) > 1024 * 1024:
            raise ValueError("Invalid certificate")
        fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(leaf[0])).hexdigest()
    except (OSError, ValueError, UnicodeError) as exc:
        raise HTTPException(status_code=409, detail="Не удалось прочитать сертификат QUIC для проверки отпечатка. Проверьте установленный компонент.") from exc
    return {**credential, "certificate_fingerprint": fingerprint}


def relay_connection_control():
    return RelayManager(DATA_ROOT.parent, public_endpoint())


def with_relay_labels(connections, *, unavailable=None):
    """Use current ROUTES names only in the exported copy of each connection."""
    selected = {relay_connections.host_id(item.get('settings', {})) for item in connections} - {''}
    names = {host['id']: host['name'] for host in relay_connection_control().read()['hosts']} if selected else {}
    result = []
    for item in connections:
        settings = item.get('settings', {})
        selected = relay_connections.host_id(settings)
        if selected and selected not in names:
            from relay_private_transport import active as private_transport
            try:
                if private_transport(relay_connection_control(), selected):
                    raise ValueError('Защищённый Relay отсутствует в реестре; обновите настройки подключения')
            except RelayNotVerified:
                if unavailable is None:raise
                unavailable.add(str(item.get('id') or selected));continue
            # An after-CDN route also needs a Cloudflare origin change. It
            # cannot be turned into a direct route by changing client fields.
            if relay_cdn.after(settings):
                continue
            settings = {key: value for key, value in settings.items()
                        if key not in {'relay_host_id', 'relay_address', 'relay_cdn', 'relay_cdn_mode'}}
        result.append({**item, 'settings': settings, '_relay_name': names.get(selected, '')})
    if unavailable is not None:
        while True:
            dependent = {item['id'] for item in result if item.get('id')
                         and item.get('settings', {}).get('carrier_connection_id') in unavailable}
            if not dependent:
                break
            unavailable.update(dependent)
            result = [item for item in result if item.get('id') not in dependent]
    return result


def prepare_profile_relays(item, identity=None, previous=(), *, partial=False):
    return relay_profile_status.prepare(
        relay_connection_control(), item['id'], effective_client_connections(item.get('connections', [])),
        (identity or uuid.uuid4().hex).replace('-', ''), reality_connection_settings, previous, partial=partial)


def relay_client_lines(connection, lines):
    if not relay_connections.host_id(connection.get('settings', {})):
        return lines
    return relay_connections.redirect_mihomo_lines(relay_connection_control(), connection['component'], connection['settings'], lines)


def _render_proxy(module_id: str, credential: dict[str, Any], proxy_name: str) -> list[str]:
    server = str(credential.get("server_address") or public_endpoint())
    if module_id == "transport-snell":
        import snell_runtime
        return snell_runtime.render(credential, proxy_name or 'Snell v6', server)
    if module_id in ("transport-wg", "transport-awg"):
        name = "AWG" if module_id == "transport-awg" else "WG"
        lines = [
            f"  - name: {q(proxy_name or name)}",
            "    type: wireguard",
            f"    server: {q(server)}",
            f"    port: {int(credential['port'])}",
            f"    ip: {q(str(credential['ip']).split('/', 1)[0])}",
            f"    private-key: {q(credential['private_key'])}",
            f"    public-key: {q(credential['server_public_key'])}",
            "    allowed-ips: [\"0.0.0.0/0\"]",
            "    udp: true",
            f"    mtu: {int(credential['mtu'])}",
            f"    persistent-keepalive: {int(credential.get('keepalive', 25))}",
        ]
        if module_id == "transport-awg":
            awg = credential["amnezia"]
            lines += [
                "    amnezia-wg-option:",
                "      version: 2",
                f"      jc: {awg['jc']}",
                f"      jmin: {awg['jmin']}",
                f"      jmax: {awg['jmax']}",
                f"      s1: {awg['s1']}",
                f"      s2: {awg['s2']}",
                f"      h1: {awg['h1']}",
                f"      h2: {awg['h2']}",
                f"      h3: {awg['h3']}",
                f"      h4: {awg['h4']}",
            ]
        return lines
    if module_id == "transport-shadowsocks":
        return [
            f"  - name: {q(proxy_name or 'SS')}",
            "    type: ss",
            f"    server: {q(server)}",
            f"    port: {int(credential['port'])}",
            f"    cipher: {q(credential['method'])}",
            f"    password: {q(credential['password'])}",
            "    udp: true",
        ]
    if module_id == "transport-reality":
        # Read transport/SNI/path from the current module configuration. A
        # settings change applies to all profiles served by this Xray instance.
        # UUID remains profile-specific and comes from the stored credential.
        effective = dict(credential)
        if not effective.get("direct_tag"):
            effective = {**effective, **reality_connection_settings()}
        transport = str(effective.get("transport", "xhttp"))
        lines = [
            f"  - name: {q(proxy_name or 'VLESS')}",
            "    type: vless",
            f"    server: {q(server)}",
            f"    port: {int(effective['port'])}",
            f"    uuid: {q(credential['uuid'])}",
            "    udp: true",
            "    tls: true",
            f"    servername: {q(effective['servername'])}",
            f"    client-fingerprint: {q(credential.get('fingerprint', 'chrome'))}",
            f"    network: {'tcp' if transport == 'raw' else transport}",
            "    reality-opts:",
            f"      public-key: {q(effective['public_key'])}",
            f"      short-id: {q(effective['short_id'])}",
        ]
        if transport == "xhttp":
            lines += [
                "    xhttp-opts:",
                f"      path: {q(effective.get('path', '/'))}",
                f"      mode: {q(effective.get('xhttp_mode', 'auto'))}",
            ]
        elif transport == "grpc":
            lines += [
                "    grpc-opts:",
                f"      grpc-service-name: {q(str(effective.get('path', '/vless')).lstrip('/'))}",
            ]
        if credential.get("encryption"):
            lines.insert(6, f"    encryption: {q(credential['encryption'])}")
        return lines
    if module_id == "transport-hysteria2":
        lines = [
            f"  - name: {q(proxy_name or 'HY2')}",
            "    type: hysteria2",
            f"    server: {q(server)}",
            f"    port: {int(credential['port'])}",
            f"    password: {q(credential['password'])}",
            f"    up: {q(str(credential['up_mbps']) + ' Mbps')}",
            f"    down: {q(str(credential['down_mbps']) + ' Mbps')}",
            f"    sni: {q(credential.get('sni', 'gate.312'))}",
            f"    skip-cert-verify: {str(bool(credential.get('skip_cert_verify', True))).lower()}",
            "    alpn: [h3]",
        ]
        if credential.get("obfs"):
            lines += ["    obfs: salamander", f"    obfs-password: {q(credential['obfs_password'])}"]
        return lines
    if module_id == "transport-tuic":
        heartbeat_ms = int(str(credential.get("heartbeat", "10s")).removesuffix("s")) * 1000
        return [
            f"  - name: {q(proxy_name or 'TUIC')}",
            "    type: tuic",
            f"    server: {q(server)}",
            f"    port: {int(credential['port'])}",
            f"    uuid: {q(credential['uuid'])}",
            f"    password: {q(credential['password'])}",
            f"    heartbeat-interval: {heartbeat_ms}",
            f"    reduce-rtt: {str(bool(credential.get('zero_rtt', False))).lower()}",
            f"    udp-relay-mode: {q(credential.get('udp_relay_mode', 'native'))}",
            f"    congestion-controller: {q(credential.get('congestion_control', 'bbr'))}",
            f"    sni: {q(credential.get('sni', 'gate.312'))}",
            f"    skip-cert-verify: {str(bool(credential.get('skip_cert_verify', True))).lower()}",
            "    alpn: [h3]",
        ]
    return []


def render_vless_cdn(credential: dict[str, Any], proxy_name: str) -> list[str]:
    return _render_vless_cdn(credential, proxy_name) + mihomo_client_options("transport-reality", credential)


def _render_vless_cdn(credential: dict[str, Any], proxy_name: str) -> list[str]:
    transport = str(credential.get("cdn_transport", "websocket"))
    kind = xray_protocols.protocol(credential)
    lines = [
        f"  - name: {q(proxy_name)}",
        f"    type: {kind}",
        f"    server: {q(credential['cdn_domain'])}",
        "    port: 443",
        f"    uuid: {q(credential['uuid'])}",
        "    udp: true",
        "    tls: true",
        f"    {'sni' if kind == 'trojan' else 'servername'}: {q(credential['cdn_domain'])}",
        f"    client-fingerprint: {q(credential.get('fingerprint', 'chrome'))}",
        f"    network: {'ws' if transport in {'websocket', 'httpupgrade'} else transport}",
    ]
    lines = [line for line in lines if not line.startswith("    uuid:")]
    lines[5:5] = [f"    {key}: {q(value) if isinstance(value, str) else value}" for key, value in xray_protocols.mihomo_auth(credential).items()]
    if credential.get("cdn_ech", False):
        lines += ["    ech-opts:", "      enable: true"]
    if transport == "xhttp":
        lines += ["    xhttp-opts:", f"      path: {q(credential['cdn_path'])}", f"      mode: {q(credential.get('cdn_xhttp_mode', 'auto'))}"]
    elif transport == "grpc":
        lines += ["    grpc-opts:", f"      grpc-service-name: {q(str(credential['cdn_path']).lstrip('/'))}"]
    else:
        lines += ["    ws-opts:", f"      path: {q(credential['cdn_path'])}", "      headers:", f"        Host: {q(credential['cdn_domain'])}"]
        if transport == "httpupgrade":
            lines += ["      v2ray-http-upgrade: true"]
    return lines


def render_vless_tls(credential: dict[str, Any], proxy_name: str) -> list[str]:
    return render_vless_cdn({**credential, "cdn_domain": credential.get("tls_domain", ""), "cdn_path": credential.get("tls_path", "/"), "cdn_transport": credential.get("tls_transport", "xhttp"), "cdn_xhttp_mode": credential.get("tls_xhttp_mode", "auto")}, proxy_name)


def render_profile(item: dict[str, Any], device_id: str | None = None, *, resolve_relays: bool = True, unavailable_relays=None) -> str:
    default_names = {
        "transport-awg": "AWG",
        "transport-wg": "WG",
        "transport-reality": "VRX",
        "transport-shadowsocks": "SS",
        "transport-hysteria2": "HY2",
        "transport-tuic": "TUIC",
        "transport-snell": "Snell v6",
    }
    normalized = normalize_profile(deepcopy(item))
    normalized["connections"] = subscription_limits.client_connections(normalized, effective_client_connections(normalized.get("connections", [])))
    selected_device = device_id or str(normalized["common_device_id"])
    connections = [connection for connection in normalized.get("connections", []) if connection.get("component") in default_names and connection.get("device_id", "device-1") == selected_device]
    configured_connections = bool(connections)
    connections = compatible_connections(connections, reality_connection_settings)
    connections = with_relay_labels(connections, **({'unavailable':unavailable_relays} if unavailable_relays is not None else {})) if resolve_relays else connections
    redirect = relay_client_lines if resolve_relays else lambda connection, lines: lines
    if not connections and not configured_connections:
        raise HTTPException(status_code=409, detail="У профиля нет подключений Mihomo")
    profile_routing = device_routing(normalized, selected_device)
    privacy = bool(profile_routing.get("tunnel_privacy", False))
    used_names: set[str] = set()
    rendered: list[tuple[dict[str, Any], str | None, str | None, str | None]] = []
    for index, connection in enumerate(connections):
        component = str(connection["component"])
        if privacy and component == "transport-reality" and xray_protocols.protocol(connection.get('credential', {})) == 'vless' and not connection.get("credential", {}).get("encryption"):
            raise HTTPException(status_code=409, detail="Шифрование отмечено в настройках, но ещё не применено к подключениям. Сохраните профиль в панели, затем обновите подписку в клиенте.")
        mode = connection.get("settings", {}).get("route_mode") or connection.get("credential", {}).get("route_mode")
        base = connection_label(connection, index + 1, mode if mode in {"cdn", "tls"} else "direct", reality_connection_settings)
        name = base
        suffix = 2
        while name in used_names:
            name = f"{base} {suffix}"
            suffix += 1
        used_names.add(name)
        direct_name: str | None = name
        tls_name: str | None = None
        cdn_name: str | None = None
        credential = connection.get("credential", {})
        if component == "transport-reality" and credential.get("cdn_enabled"):
            route_mode = str(connection.get("settings", {}).get("route_mode") or credential.get("route_mode") or "both")
            if route_mode == "cdn":
                direct_name = None
                cdn_name = connection_label(connection, index + 1, "cdn")
            elif route_mode == "both":
                cdn_name = connection_label(connection, index + 1, "cdn")
                used_names.add(cdn_name)
        if component == "transport-reality" and str(connection.get("settings", {}).get("route_mode") or credential.get("route_mode")) == "tls":
            direct_name, cdn_name, tls_name = None, None, connection_label(connection, index + 1, "tls")
        rendered.append((connection, direct_name, cdn_name, tls_name))
    import snell_delivery
    try:
        rendered = snell_delivery.transport_names(rendered)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    carrier_ids = {connection.get('settings', {}).get('carrier_connection_id') for connection, *_ in rendered} - {None, ''}
    routing = routing_policy.merge_routing(routing_settings(), profile_routing)
    routing["_device_os"] = next((device.get("os") for device in normalized.get("devices", []) if device["id"] == selected_device), None)
    routing["_personal_rule_lines"] = personal_rule_lines_for_device(normalized, selected_device, routing)
    ech_requested = bool(profile_routing.get("tunnel_ech", False))
    # The client resolves current ECH parameters through encrypted DNS. A
    # server-side DNS outage must not silently disable the requested protection.
    ech_enabled = ech_requested and any(cdn_name for _, _, cdn_name, _ in rendered)
    # Ready-made bypass lists are selected per profile. Never inherit legacy
    # global switches from routing settings; that would silently affect every
    # existing subscription.
    for key in (*DIRECT_RULE_PRESETS.keys(), "direct_games_enabled", "direct_games_udp_enabled", "direct_p2p_enabled"):
        routing[key] = bool(profile_routing.get(key, False))
    mode = "rule" if routing.get('routing_scope') in ('all', 'selected') else str(routing.get("mode", "rule"))
    tun_enabled = connection_mode(routing) == 'tun'
    explicit_proxy = routing.get('connection_mode') == 'proxy'
    rules = [f"DOMAIN,{subscription_access.PANEL_HOST},{MIHOMO_PROXY_GROUP}", *profile_final_rules(routing)]
    if not connections:
        # A valid replacement must revoke old subscription nodes on refresh.
        # Returning an error would leave the client's previous nodes in use.
        rules = ["MATCH,REJECT"]
        mode = "rule"
    dns = client_dns_settings(profile_routing, ech_enabled)
    if explicit_proxy:
        dns = {**dns, 'enhanced_mode': 'redir-host'}
    lines = [
        "mixed-port: 7890",
        "allow-lan: false",
        f"mode: {mode}",
        "log-level: warning",
        f"ipv6: {str(bool(dns.get('ipv6', False))).lower()}",
        f"tcp-concurrent: {str(bool(routing.get('tcp_concurrent', True))).lower()}",
        "sniffer:",
        f"  enable: {str(bool(routing.get('sniffer', True))).lower()}",
        "  force-dns-mapping: true",
        "  parse-pure-ip: true",
        "  override-destination: false",
        "  sniff:",
        "    TLS:",
        "      ports: [443, 8443]",
        "    HTTP:",
        "      ports: [80, 8080, 8880]",
        "    QUIC:",
        "      ports: [443, 8443]",
        "tun:",
        # Preserve legacy capture flags until a mode is explicitly selected.
        # TUN still requires client permission; mixed-port is available in both modes.
        f"  enable: {str(tun_enabled).lower()}",
        "  stack: mixed",
        f"  auto-route: {str(not explicit_proxy).lower()}",
        f"  strict-route: {str(not explicit_proxy and bool(routing.get('tun_strict_route', True))).lower()}",
    ]
    if not explicit_proxy and bool(routing.get("dns_hijack_force", True)):
        lines += ["  dns-hijack:", '    - "any:53"']
    explicit_modes = routing.get('connection_mode') in ('tun', 'proxy') or routing.get('routing_scope') in ('all', 'selected')
    needs_process = (any('PROCESS-' in rule for rule in rules) if explicit_modes else
                     routing.get('direct_games_enabled', False) or any(str(rule).startswith('PROCESS-NAME') for rule in routing.get('_personal_rule_lines', [])))
    if not explicit_proxy and needs_process:
        lines.insert(4, "find-process-mode: strict")
    lines += [
        "dns:",
        "  enable: true",
        "  use-hosts: true",
        f"  ipv6: {str(bool(dns.get('ipv6', False))).lower()}",
        f"  enhanced-mode: {dns['enhanced_mode']}",
        f"  prefer-h3: {str(bool(dns.get('prefer_h3', False))).lower()}",
        f"  cache-algorithm: {dns.get('cache_algorithm', 'lru')}",
        "  nameserver:",
        f"    - {q(dns['nameserver'])}",
        "  fallback:",
        f"    - {q(dns['fallback'])}",
        # Avoid Mihomo's implicit CN filter and GeoIP download for DNS alone.
        "  fallback-filter:",
        "    geoip: false",
    ]
    if dns.get('route_dns'):
        # Replace the legacy common resolver pool only when explicitly enabled.
        dns_start = lines.index('  nameserver:')
        del lines[dns_start:]
        for key, value in mihomo_route_dns(dns, rules, MIHOMO_PROXY_GROUP, mode).items():
            if isinstance(value, bool):
                lines.append(f'  {key}: {str(value).lower()}')
            elif isinstance(value, dict):
                lines.append(f'  {key}:' if value else f'  {key}: {{}}')
                for domain, resolvers in value.items():
                    lines.append(f'    {q(domain)}:')
                    lines.extend(f'      - {q(resolver)}' for resolver in resolvers)
            else:
                lines.append(f'  {key}:')
                lines.extend(f'    - {q(resolver)}' for resolver in value)
    elif ech_enabled:
        resolvers = ech_dns_resolvers(dns)
        # ECH needs HTTPS DNS records. Resolve the proxy hostname explicitly
        # over the user's encrypted resolvers, never via an implicit OS DNS.
        lines.append("  proxy-server-nameserver:")
        lines.extend(f"    - {q(value)}" for value in resolvers)
    if dns.get("enhanced_mode") == "fake-ip":
        fake_ip_filter = [line.strip() for line in str(dns.get("fake_ip_filter", "")).replace("\r", "").split("\n") if line.strip()]
        if fake_ip_filter:
            lines.append("  fake-ip-filter:")
            lines.extend(f"    - {q(line)}" for line in fake_ip_filter)
    if connections:
        try:
            panel_address = str(ipaddress.ip_address(public_endpoint().strip('[]')))
        except ValueError:
            panel_address = None
        if panel_address:
            lines += ['hosts:', f'  {q(subscription_access.PANEL_HOST)}: {q(panel_address)}']
    lines.append("proxies:" if rendered else "proxies: []")
    for connection, name, cdn_name, tls_name in rendered:
        if name:
            lines.extend(redirect(connection, render_proxy(str(connection["component"]), connection.get("credential", {}), name)))
            if connection.get('id'):
                lines.append(f"    x-nodera-connection-id: {q(connection['id'])}")
        if cdn_name:
            credential = connection.get("credential", {})
            lines.extend(redirect(connection, render_vless_cdn({**credential, "cdn_ech": ech_enabled}, cdn_name)))
            if connection.get('id'):
                lines.append(f"    x-nodera-connection-id: {q(connection['id'])}")
        if tls_name:
            lines.extend(redirect(connection, render_vless_tls(connection.get("credential", {}), tls_name)))
            if connection.get('id'):
                lines.append(f"    x-nodera-connection-id: {q(connection['id'])}")
    group_type = str(routing.get("strategy", "fallback")) if rendered else "select"
    lines += [
        "proxy-groups:",
        f"  - name: {q(MIHOMO_PROXY_GROUP)}",
        f"    type: {group_type}",
        "    proxies:",
    ]
    for connection, name, cdn_name, tls_name in rendered:
        if connection.get('id') in carrier_ids:
            continue
        if name:
            lines.append(f"      - {q(name)}")
        if cdn_name:
            lines.append(f"      - {q(cdn_name)}")
        if tls_name:
            lines.append(f"      - {q(tls_name)}")
    if not rendered:
        lines.append('      - "REJECT"')
    if group_type in ("fallback", "url-test", "load-balance"):
        lines += [
            f"    url: {q(routing.get('test_url', 'https://www.gstatic.com/generate_204'))}",
            f"    interval: {int(routing.get('interval', 30))}",
            "    lazy: false",
            f"    timeout: {int(routing.get('health_timeout', 3000))}",
            f"    max-failed-times: {int(routing.get('max_failed_times', 2))}",
        ]
        if group_type == "url-test":
            lines.append(f"    tolerance: {int(routing.get('tolerance', 0))}")
        if group_type == 'load-balance':
            lines.append('    strategy: ' + str(routing.get('load_balance_strategy', 'consistent-hashing')))
    for group in routing_policy.groups(routing_policy.effective(routing), rendered, routing):
        lines.extend('  ' + line for line in yaml.safe_dump([group], allow_unicode=True, sort_keys=False).splitlines())
    providers = {**SECURITY_PROVIDERS, **routing_policy.GEO_CATALOG}
    used_providers = {name: definition for name, definition in providers.items() if any(
        rule.startswith(f'RULE-SET,{name},') or f'(RULE-SET,{name})' in rule for rule in rules)}
    # Read-only legacy installations cannot build a cache, and IP-only panels
    # have no portable HTTPS rule URL. Preserve their existing subscriptions.
    automatic_mrs = bool(os.getenv('PUBLIC_DOMAIN', '').strip()) and component_is_managed()
    if profile_routing.get('mrs_rule_sets', automatic_mrs):
        used_providers = {name: mrs_provider(name, definition) for name, definition in used_providers.items()}
    else:
        used_providers = {name: mrs_provider(name, definition) if name in routing_policy.GEO_CATALOG else definition for name, definition in used_providers.items()}
    if used_providers:
        lines.append('rule-providers:')
        for name, definition in used_providers.items():
            lines += [f'  {name}:', '    type: http', '    behavior: ' + definition.get('behavior', 'domain'),
                      f"    format: {definition['format']}", f"    url: {q(definition['url'])}",
                      f"    path: ./rule-providers/{name}.{'txt' if definition['format'] == 'text' else definition['format']}",
                      f"    interval: {definition['interval']}", '    size-limit: 16777216',
                      f'    proxy: {q(MIHOMO_PROXY_GROUP)}']
    lines.append("rules:")
    for rule in rules:
        lines.append(f"  - {q(rule.replace(',GATE.312', ',' + MIHOMO_PROXY_GROUP))}")
    text = "\n".join(lines) + "\n"
    try:
        text = snell_delivery.apply(text, rendered)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    if resolve_relays:
        selections = {name: connection for connection, direct, cdn, tls in rendered for name in (direct, cdn, tls) if name}
        text = relay_privacy.protect_subscription(relay_connection_control(), text, selections,
                                                **({'unavailable':unavailable_relays} if unavailable_relays is not None else {}))
        import relay_ingress
        text = relay_ingress.protect_subscription(relay_connection_control(), text, selections,
                                                **({'unavailable': unavailable_relays} if unavailable_relays is not None else {}))
    return text


def preflight_client_export_update(current: dict[str, Any], payload: ProfileUpdate) -> None:
    """Reject incompatible client-only edits before entering the runtime transaction."""
    candidate = deepcopy(current)
    if payload.devices is not None:
        candidate["devices"] = [device.model_dump() for device in payload.devices]
    if payload.routing is not None:
        candidate["routing"] = {**candidate.get("routing", {}), **payload.routing}
    if payload.connections is not None:
        existing = {entry["id"]: entry for entry in candidate.get("connections", [])}
        candidate["connections"] = [
            {**connection.model_dump(), "credential": existing.get(connection.id, {}).get("credential", {})}
            for connection in payload.connections
        ]
    # Metadata comes from the saved request, never from editable API fields.
    saved = {entry["id"]: entry for entry in current.get("devices", [])}
    for device in candidate.get("devices", []):
        if device["id"] in saved:
            for key in ("client_name", "user_agent", "import_client", "os", "hwid_hash"):
                device[key] = saved[device["id"]].get(key)
    validate_client_capabilities(candidate)


def validate_client_capabilities(profile, defaults=None):
    common_id = profile.get("common_device_id") or profile.get("devices", [{}])[0].get("id")
    for device in profile.get("devices", []):
        routing = yaml_profile_routing(device.get("routing", {}))
        effective = routing_policy.merge_routing(routing_settings() if defaults is None else defaults, device_routing(profile, device['id']))
        policy = routing_policy.effective(effective)
        routing_policy.rules(policy, mode=connection_mode(effective), os=device.get('os') if device['id'] != common_id else None)
        selected = [entry for entry in subscription_limits.client_connections(profile, effective_client_connections(profile.get('connections', []))) if entry.get('device_id', common_id) == device['id']]
        routing_policy.groups(policy, [(entry, str(entry.get('id', entry.get('component', 'legacy'))), None, None) for entry in selected], effective)
        if routing.get("windows_geolocation") and (device["id"] == common_id or device.get("os") != "windows" or not device.get("hwid_hash")):
            raise HTTPException(status_code=422, detail="Геолокация Windows доступна только зарегистрированному по HWID устройству Windows")
        if device["id"] == common_id:
            continue
        caps = device_capabilities(device.get("os", "unknown"))
        if routing.get("windows_geolocation") and device.get("os") != "windows":
            raise HTTPException(status_code=422, detail=f"{caps['label']}: правило геолокации доступно только для Windows")
        for key in FEATURES | RULES:
            if routing.get(key) and key not in caps["features"] + caps["rules"]:
                raise HTTPException(status_code=422, detail=f"{caps['label']}: функция {key} недоступна")
        if routing.get("strategy") and routing["strategy"] not in caps["strategies"]:
            raise HTTPException(status_code=422, detail=f"{caps['label']}: стратегия недоступна")
        for connection in profile.get("connections", []):
            if connection.get("device_id") == device["id"] and not connection_supported(connection):
                raise HTTPException(status_code=422, detail=f"{caps['label']}: несовместимое подключение {connection.get('name') or connection.get('component')}")


def require_yaml_export(requested_format: str | None = None, metadata: dict[str, Any] | None = None) -> None:
    retired = {"singbox", "sing-box", "xray", "uri", "json", "txt"}
    if requested_format is not None and requested_format not in {"mihomo", "yaml"}:
        if requested_format not in retired:
            raise ProfileFormatError(422, "unsupported_profile_format",
                                     "Неизвестный формат профиля. Используйте Mihomo/Clash YAML.")
        incompatible = True
    else:
        formats = client_formats(metadata or {})
        incompatible = bool(formats) and "mihomo" not in formats
    if incompatible:
        raise ProfileFormatError(410, "profile_format_retired",
                                 "Экспорт sing-box/Xray JSON и URI-подписок удалён. Используйте клиент с поддержкой Mihomo/Clash YAML и добавьте общую ссылку профиля заново.")


def require_available_client_routes(config, unavailable):
    if unavailable and not any(
            not node['name'].startswith('__312_transport_')
            and node.get('type') not in {'direct', 'reject', 'reject-drop'}
            for node in yaml.safe_load(config).get('proxies', [])):
        raise HTTPException(503, 'Маршруты Relay временно недоступны. Повторите обновление позже.',
                            headers={'Retry-After': '60', 'Cache-Control': 'no-store'})


def render_client_profile(item: dict[str, Any], device_id: str, requested_format: str | None = None, *, selected_channels=True, core_version=None, unavailable_relays=None) -> tuple[str, str]:
    require_yaml_export(requested_format)
    # Every delivery surface uses the same partial export policy. Keep the
    # low-level renderer strict for configuration validation and diagnostics.
    if unavailable_relays is None:
        unavailable_relays = set()
    profile = normalize_profile(item)
    profile["connections"] = subscription_limits.client_connections(profile, effective_client_connections(profile.get("connections", [])))
    if core_version is None:
        core_version = next((device.get('core_version', '') for device in profile['devices'] if device['id'] == device_id), '')
    if any(entry['component'] == 'transport-snell' and not snell_supported(core_version, entry.get('credential', {}).get('version', 6))
           for entry in profile['connections'] if entry.get('device_id') == device_id):
        selected_connections = [entry for entry in profile['connections'] if entry.get('device_id') == device_id]
        profile['connections'] = [entry for entry in profile['connections'] if entry.get('device_id') != device_id
                                  or entry['component'] != 'transport-snell' or snell_supported(core_version, entry.get('credential', {}).get('version', 6))]
        if selected_connections and not any(entry.get('device_id') == device_id for entry in profile['connections']):
            raise HTTPException(409, 'Обновите Mihomo: Snell v4 требует 1.19.26+, v6 — 1.19.34+. Либо добавьте совместимый канал.')
    record = application_operation.read(client_channels.path(DATA_ROOT, str(profile['id']), device_id)) if selected_channels else {}
    selected = client_channels.active(record)
    if selected_channels and not selected:
        profile['connections'] = [entry for entry in profile['connections'] if not entry.get('selection_candidate')]
    options={'unavailable_relays':unavailable_relays}
    config = render_profile(profile, device_id, **options)
    if selected_channels:
        import yaml
        if selected and selected.get('source_digest') == client_channels.digest(yaml.safe_load(config)):
            config = client_channels.render(config, record)
        elif any(entry.get('selection_candidate') for entry in profile['connections']):
            profile['connections'] = [entry for entry in profile['connections'] if not entry.get('selection_candidate')]
            if unavailable_relays is not None:unavailable_relays.clear()
            config = render_profile(profile, device_id, **options)
    require_available_client_routes(config, unavailable_relays)
    validate_rendered_profile(config)
    return config, "yaml"


def validate_rendered_profile(config: str) -> None:
    if not core_binary().is_file():
        return
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", encoding="utf-8", delete=False) as handle:
        handle.write(config)
        temp_path = handle.name
    try:
        CORE_HOME.mkdir(parents=True, exist_ok=True)
        result = run(str(core_binary()), "-t", "-d", str(CORE_HOME), "-f", temp_path)
        if result.returncode:
            raise HTTPException(status_code=500, detail=(result.stderr or result.stdout).strip() or "Mihomo rejected generated config")
    finally:
        Path(temp_path).unlink(missing_ok=True)


@app.get(
    "/api/mihomo/profiles/{profile_id}/config",
    response_class=PlainTextResponse,
    dependencies=[Depends(auth_required)],
)
def profile_config(profile_id: str, device_id: str | None = None, format: str | None = None) -> PlainTextResponse:
    item = next((entry for entry in profiles() if entry.get("id") == profile_id), None)
    if not item:
        raise HTTPException(status_code=404, detail="Profile not found")
    normalized = normalize_profile(item)
    selected_device = device_id or str(normalized["common_device_id"])
    if selected_device not in {str(device.get("id")) for device in normalized.get("devices", [])}:
        raise HTTPException(status_code=404, detail="Profile device not found")
    unavailable = set()
    config, extension = render_client_profile(normalized, selected_device, format, unavailable_relays=unavailable)
    return PlainTextResponse(config, headers={
        "Cache-Control": "no-store",
        **({'X-Subscription-Warning': 'relay_not_verified', 'X-Subscription-Omitted-Nodes': str(len(unavailable))} if unavailable else {}),
        "Content-Disposition": f'attachment; filename="{Path(profile_export_filename(item)).stem}.{extension}"',
    })


@app.get(
    "/api/mihomo/profiles/{profile_id}/subscription",
    dependencies=[Depends(auth_required)],
)
@serialized_profile_mutation
def profile_subscription(profile_id: str, device_id: str | None = None) -> dict[str, str]:
    data = profiles()
    item = next((entry for entry in data if entry.get("id") == profile_id), None)
    if not item:
        raise HTTPException(status_code=404, detail="Profile not found")
    if device_id is not None and device_id not in {str(device["id"]) for device in normalize_profile(item)["devices"]}:
        raise HTTPException(status_code=404, detail="Profile device not found")
    token = str(item.get("subscription_token", ""))
    if not token:
        require_mihomo_management()
        token = secrets.token_urlsafe(32)
        item["subscription_token"] = token
        item["subscriptions"] = {}
        item["subscription_migrated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        save_profiles(data)
    path = f"/s/{device_subscription_token(token, device_id) if device_id is not None else token}"
    public_domain = os.getenv("PUBLIC_DOMAIN", "").strip()
    result = {"path": path}
    if public_domain:
        result["url"] = f"https://{public_domain}{path}"
    return result


def device_subscription_token(token: str, device_id: str) -> str:
    return hmac.new(token.encode(), f"device-config:{device_id}".encode(), hashlib.sha256).hexdigest()


@serialized_profile_mutation
def rotate_profile_subscription(profile_id: str, expected_revision: str, operation_id: str) -> dict[str, Any]:
    data = profiles()
    item = next((entry for entry in data if entry.get("id") == profile_id), None)
    if item is None:
        raise HTTPException(404, "Профиль не найден")
    if item.get("subscription_rotation_operation_id") == operation_id:
        return profile_response(item)
    check_profile_revision(item, expected_revision)
    # HWID identity must outlive delivery URLs: rotating a link must not register
    # every existing client as a new device or lose its personal routing.
    item.setdefault("device_identity_secret", item.get("subscription_token") or secrets.token_urlsafe(32))
    item["subscription_token"] = secrets.token_urlsafe(32)
    item["subscriptions"] = {}
    item["subscription_generation"] = int(item.get("subscription_generation", 0)) + 1
    item["subscription_rotation_operation_id"] = operation_id
    item["last_operation_id"] = operation_id
    item["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    item["last_operation_revision"] = profile_revision(item)
    save_profiles(data)
    return profile_response(item)


def subscription_device_metadata(request: Request) -> dict[str, str]:
    def clean(value: str | None, limit: int) -> str:
        return " ".join((value or "").split())[:limit]

    user_agent = clean(request.headers.get("user-agent"), 256)
    requested_os = clean(request.headers.get("x-device-os"), 16).lower()
    aliases = {
        "iphone": "ios", "ipad": "ios", "ios": "ios", "android": "android",
        "mac": "macos", "macos": "macos", "osx": "macos", "darwin": "macos",
        "win": "windows", "windows": "windows", "linux": "linux",
    }
    device_os = aliases.get(requested_os, "")
    if not device_os:
        ua = user_agent.lower()
        if "android" in ua:
            device_os = "android"
        elif "iphone" in ua or "ipad" in ua or "ios" in ua:
            device_os = "ios"
        elif "windows" in ua:
            device_os = "windows"
        elif "macintosh" in ua or "mac os" in ua:
            device_os = "macos"
        elif "linux" in ua:
            device_os = "linux"
        else:
            device_os = "unknown"
    os_version = clean(request.headers.get("x-os-version") or request.headers.get("x-ver-os"), 40)
    if not os_version:
        version_patterns = {
            "ios": r"(?:CPU (?:iPhone )?OS|iPhone OS|iOS)[ /]([0-9]+(?:[_\.][0-9]+){0,3})",
            "android": r"Android[ /]([0-9]+(?:\.[0-9]+){0,3})",
            "macos": r"Mac OS X[ /]([0-9]+(?:[_\.]\d+){0,3})",
            "windows": r"Windows NT[ /]([0-9]+(?:\.\d+){0,3})",
        }
        version_pattern = version_patterns.get(device_os)
        version_match = re.search(version_pattern, user_agent, re.IGNORECASE) if version_pattern else None
        if version_match:
            os_version = version_match.group(1).replace("_", ".")
    client_name = clean(request.headers.get("x-client-name"), 80)
    hint = CLIENT_HINTS.get(request.query_params.get("client", ""))
    if hint:
        # Explicit import handoff also works when an app uses a generic HTTP UA.
        client_name = hint
    if not client_name:
        client_name = client_identity({"user_agent": user_agent})[0]
    versions = observed_client_versions(user_agent, client_name)
    return {
        "os": device_os,
        "os_version": os_version,
        "device_name": clean(request.headers.get("x-device-name") or request.headers.get("x-device-model"), 80),
        "client_name": client_name,
        "import_client": request.query_params.get("client", "") if hint else "",
        "client_version": clean(request.headers.get("x-client-version"), 40) or versions["client_version"],
        "core_name": clean(request.headers.get("x-core-name"), 40) or versions["core_name"],
        "core_version": clean(request.headers.get("x-core-version"), 40) or versions["core_version"],
        "user_agent": user_agent,
    }


def save_subscription_profile(profile: dict[str, Any]) -> None:
    if not component_is_managed():
        return
    data = profiles()
    for index, saved in enumerate(data):
        if saved.get("id") == profile.get("id"):
            data[index] = profile
            save_profiles(data)
            return


def record_common_subscription_access(profile: dict[str, Any], metadata: dict[str, str], *, read_only=False) -> dict[str, Any]:
    normalized = normalize_profile(profile)
    if read_only or not component_is_managed():
        return normalized
    normalized["common_access"] = {
        **{key: value for key, value in metadata.items() if value and key != "device_name"},
        "last_seen_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "reason": "hwid_missing",
    }
    save_subscription_profile(normalized)
    return normalized


def subscription_identity_secret(profile: dict[str, Any], subscription_token: str) -> str:
    return str(profile.get("device_identity_secret") or subscription_token)


def subscription_device(profile: dict[str, Any], raw_hwid: str, token: str, metadata: dict[str, str], *, read_only=False) -> tuple[dict[str, Any], str]:
    identity_secret = subscription_identity_secret(profile, token)
    hwid_hash = hmac.new(identity_secret.encode(), raw_hwid.encode(), hashlib.sha256).hexdigest()
    normalized = normalize_profile(profile)
    existing = next((device for device in normalized["devices"] if hmac.compare_digest(str(device.get("hwid_hash") or ""), hwid_hash) and device_matches_client(device, metadata)), None)
    if read_only or not component_is_managed():
        if existing:
            return normalized, str(existing["id"])
        if read_only:
            raise HTTPException(status_code=409, detail="Сейчас доступна только выдача конфигураций существующим устройствам")
        require_mihomo_management()
    if existing:
        existing["client_identity_key"] = client_identity_key(metadata)
        existing.update({key: value for key, value in metadata.items() if value and key != "device_name"})
        if metadata.get("device_name") and not existing.get("manual"):
            existing["name"] = metadata["device_name"]
        existing["last_seen_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        save_subscription_profile(normalized)
        return normalized, str(existing["id"])
    template_id = str(normalized["common_device_id"])
    identity_hash = hmac.new(identity_secret.encode(), f"{hwid_hash}:{client_identity_key(metadata)}".encode(), hashlib.sha256).hexdigest()
    device_id = f"hwid-{identity_hash[:16]}"
    definitions = []
    identities = {}
    for connection in compatible_connections(normalized["connections"], reality_connection_settings):
        if str(connection.get("device_id", template_id)) != template_id:
            continue
        identity = f"hwid-{hwid_hash[:10]}-{uuid.uuid4().hex[:8]}"
        if connection.get('id'):
            identities[connection['id']] = identity
        definitions.append({
            "id": identity,
            "component": connection["component"], "name": connection.get("name", ""),
            "device_id": device_id, "settings": dict(connection.get("settings", {})),
        })
    if not definitions:
        raise HTTPException(status_code=409, detail="В общем профиле нет совместимых подключений для этого клиента")
    import snell_delivery
    try:
        snell_delivery.remap(definitions, identities)
        snell_delivery.validate(definitions)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    components = {str(definition["component"]) for definition in definitions}
    with profile_runtime_transaction(components):
        inherited_routing = yaml_profile_routing(device_routing(normalized, template_id))
        provisioned = provision_connections(str(profile["id"]), definitions, privacy_enabled=bool(inherited_routing.get("tunnel_privacy", False)))
        profile.setdefault("devices", []).append({
            "id": device_id, "name": metadata.get("device_name") or f"HWID {hwid_hash[:8].upper()}",
            "hwid_hash": hwid_hash, "scope": "hwid", "client_identity_key": client_identity_key(metadata), "routing": inherited_routing,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "last_seen_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            **{key: value for key, value in metadata.items() if value and key != "device_name"},
        })
        profile.setdefault("connections", []).extend(provisioned)
        profile["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        sync_legacy_profile_fields(profile)
        save_subscription_profile(profile)
    return normalize_profile(profile), device_id


def subscription_delivery_path(profile_id: str) -> Path:
    return DATA_ROOT / 'subscription-deliveries' / (hashlib.sha256(str(profile_id).encode()).hexdigest() + '.json')


def subscription_delivery_record(file: Path) -> dict:
    record = application_operation.read(file)
    if not record:
        return {}
    if record.get('schema') != 1 or not isinstance(record.get('devices'), dict):
        raise ValueError('Invalid subscription delivery metadata')
    timestamps = [record.get('last_subscription_fetched_at'), *record['devices'].values()]
    if any(not isinstance(at, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z', at)
           or datetime.fromisoformat(at.replace('Z', '+00:00')).tzinfo is None for at in timestamps):
        raise ValueError('Invalid subscription delivery timestamp')
    return record


def subscription_delivery(profile_id: str) -> dict:
    try:
        return subscription_delivery_record(subscription_delivery_path(profile_id))
    except (OSError, ValueError, TypeError, AttributeError):
        logger.error('Could not read subscription delivery metadata')
        return {}


def record_subscription_delivery(profile_id: str, device_id: str) -> None:
    """Persist successful ASGI YAML delivery, independently of profile edits."""
    if not component_is_managed():
        return
    file = subscription_delivery_path(profile_id)
    try:
        with application_operation.locked(file.parent):
            # Use the strict reader when writing: preserve a damaged file for recovery.
            record = subscription_delivery_record(file)
            at = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
            devices = dict(record.get('devices', {}))
            devices[device_id] = at
            # Keep concurrent deliveries even if their profile snapshots differ.
            devices = dict(sorted(devices.items(), key=lambda item: item[1])[-256:])
            application_operation.atomic_json(file, {'schema': 1, 'last_subscription_fetched_at': at, 'devices': devices})
    except (OSError, ValueError, TypeError, AttributeError):
        # The response is already sent; telemetry failure must not retry delivery.
        logger.error('Could not record subscription delivery metadata')


@serialized_profile_mutation
def record_transition_delivery(profile_id: str, device_id: str, revision: str) -> None:
    if not component_is_managed():
        return
    # Runs after ASGI sends the YAML body. A short settling period lets the
    # client apply it before the existing worker removes the old listeners.
    try:
        data = profiles()
        item = next((entry for entry in data if entry.get("id") == profile_id), None)
        if item and mark_transition_delivered(item, device_id, revision, time.time()):
            save_profiles(data)
    except Exception:
        # The response was already sent. Preserve the original grace period
        # if recording delivery fails; another subscription refresh can retry.
        logger.error("Could not record updated subscription delivery")


def subscription_mutation_access():
    with ExitStack() as stack:
        allowed = component_is_managed()
        if allowed:
            try:
                stack.enter_context(application_operation.short_mutation(DATA_ROOT.parent))
            except application_operation.OperationConflict:
                allowed = False
        yield allowed


@app.get("/s/{token}", response_class=PlainTextResponse)
@app.get("/api/mihomo/subscriptions/{token}", response_class=PlainTextResponse)
def public_profile_subscription(token: str, request: Request, allow_changes: bool = Depends(subscription_mutation_access)) -> PlainTextResponse:
    if not token.isascii() or len(token) > 512:
        raise HTTPException(status_code=404, detail="Subscription not found")
    try:
        nonce = subscription_signing.validate_nonce(request.headers.get('x-subscription-nonce', ''))
    except ValueError:
        request.state.evidence_reason = 'subscription_invalid_nonce'
        raise HTTPException(400, 'Некорректный nonce подписки') from None
    try:
        signer = subscription_signing.server_signer()
    except (OSError, ValueError, TypeError):
        request.state.evidence_reason = 'subscription_signer_unavailable'
        raise HTTPException(503, 'Подпись подписки временно недоступна') from None
    selected_profile: dict[str, Any] | None = None
    bound_device: str | None = None
    for item in profiles():
        saved_token = item.get("subscription_token")
        if isinstance(saved_token, str) and hmac.compare_digest(saved_token, token):
            selected_profile = item
            break
        if isinstance(saved_token, str) and saved_token:
            bound_device = next((str(device["id"]) for device in normalize_profile(item)["devices"]
                                 if hmac.compare_digest(device_subscription_token(saved_token, str(device["id"])), token)), None)
            if bound_device is not None:
                selected_profile = item
                break
    if not selected_profile:
        raise HTTPException(status_code=404, detail="Subscription not found")
    request.state.observed_profile = str(selected_profile['id'])
    access = subscription_limits.status(selected_profile, DATA_ROOT / "subscription-limits")
    if access["state"] in {"expired", "exhausted"}:
        request.state.evidence_reason = 'subscription_' + access['state']
        raise HTTPException(status_code=403, detail="Срок подписки истёк" if access["state"] == "expired" else "Объём трафика подписки исчерпан")
    metadata = subscription_device_metadata(request)
    # Reject retired clients before recording access, binding HWID or provisioning.
    for requested_format in request.query_params.getlist("format") or [None]:
        require_yaml_export(requested_format, metadata)
    if "text/html" in request.headers.get("accept", "").lower() and not request.query_params.get("client") and not client_formats(subscription_device_metadata(request)):
        import_device = bound_device or str(normalize_profile(selected_profile)["common_device_id"])
        apps = [client_compatibility.public_record(record) for record in verified_profile_clients(selected_profile, import_device)]
        return HTMLResponse(import_page(str(request.url).split("?", 1)[0], apps), headers={
            "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
            "X-Robots-Tag": "noindex, nofollow", "Vary": "Accept, User-Agent",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'",
        })
    raw_hwid = (request.headers.get("x-device-id") or request.headers.get("x-hwid") or request.query_params.get("hwid") or "").strip()
    if len(raw_hwid) > 256:
        request.state.evidence_reason = 'subscription_invalid_device'
        raise HTTPException(status_code=422, detail="HWID is too long")
    selected_device = bound_device or str(normalize_profile(selected_profile)["common_device_id"])
    if bound_device is not None:
        with profile_mutation_lock:
            latest = next((item for item in profiles() if item.get("id") == selected_profile.get("id")), None)
            if latest is None or bound_device not in {str(device["id"]) for device in normalize_profile(latest)["devices"]}:
                raise HTTPException(status_code=404, detail="Profile device not found")
            selected_profile = normalize_profile(latest)
            if not hmac.compare_digest(device_subscription_token(str(latest.get("subscription_token", "")), bound_device), token):
                raise HTTPException(status_code=404, detail="Subscription not found")
            for device in selected_profile["devices"]:
                if str(device["id"]) == bound_device:
                    if bound_device != str(selected_profile["common_device_id"]) and not device.get("manual"):
                        metadata = subscription_device_metadata(request)
                        if not device_matches_client(device, metadata):
                            request.state.evidence_reason = 'subscription_client_mismatch'
                            raise HTTPException(status_code=403, detail="Ссылка привязана к другому приложению. Добавьте общую ссылку профиля")
                        saved_hash = device.get("hwid_hash")
                        identity_secret = subscription_identity_secret(latest, latest["subscription_token"])
                        hwid_hash = hmac.new(identity_secret.encode(), raw_hwid.encode(), hashlib.sha256).hexdigest() if raw_hwid else None
                        if saved_hash and (not hwid_hash or not hmac.compare_digest(str(saved_hash), hwid_hash)):
                            raise HTTPException(status_code=403, detail="Ссылка привязана к другому HWID или клиент не передал HWID")
                        if hwid_hash and not saved_hash:
                            if allow_changes is False:
                                raise HTTPException(status_code=409, detail="Привязка нового устройства временно недоступна")
                            require_mihomo_management()
                            if any(other.get("hwid_hash") == hwid_hash and device_matches_client(other, metadata) and str(other["id"]) != bound_device for other in selected_profile["devices"]):
                                raise HTTPException(status_code=409, detail="Этот HWID уже привязан к другому устройству профиля")
                            device["hwid_hash"] = hwid_hash
                            device["scope"] = "hwid"
                        metadata = subscription_device_metadata(request)
                        device["client_identity_key"] = client_identity_key(metadata)
                        device.update({key: value for key, value in metadata.items() if value and value != "unknown" and key != "device_name"})
                    device["last_seen_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            if allow_changes is not False:
                save_subscription_profile(selected_profile)
    elif raw_hwid:
        with profile_mutation_lock:
            latest = next((item for item in profiles() if item.get("id") == selected_profile.get("id")), None)
            if latest is None or not hmac.compare_digest(str(latest.get("subscription_token", "")), token):
                raise HTTPException(404, "Subscription not found")
            selected_profile, selected_device = subscription_device(latest, raw_hwid, token, subscription_device_metadata(request), read_only=allow_changes is False)
    else:
        with profile_mutation_lock:
            latest = next((item for item in profiles() if item.get("id") == selected_profile.get("id")), None)
            if latest is None or not hmac.compare_digest(str(latest.get("subscription_token", "")), token):
                raise HTTPException(404, "Subscription not found")
            selected_profile = record_common_subscription_access(latest, subscription_device_metadata(request), read_only=allow_changes is False)
    unavailable_relays = set()
    try:
        config, extension = render_client_profile(selected_profile, selected_device,
            core_version=metadata.get('core_version', ''), unavailable_relays=unavailable_relays)
        require_available_client_routes(config, unavailable_relays)
    except Exception:
        request.state.evidence_reason = 'subscription_render_failed'
        raise
    delivery = BackgroundTasks()
    delivery.add_task(record_subscription_delivery, selected_profile['id'], selected_device)
    if allow_changes is not False and any(entry.get("device_id") == selected_device for entry in selected_profile.get("retiring_connections", [])):
        delivery.add_task(record_transition_delivery, selected_profile["id"], selected_device,
                          transition_delivery_revision(selected_profile, selected_device))
    return PlainTextResponse(
        config,
        media_type="text/yaml; charset=utf-8",
        background=delivery,
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": f'inline; filename="{Path(profile_export_filename(selected_profile)).stem}.{extension}"',
            "Profile-Update-Interval": "24",
            "X-Subscription-Source": "pro",
            **({'X-Subscription-Warning':'relay_not_verified','X-Subscription-Omitted-Nodes':str(len(unavailable_relays))} if unavailable_relays else {}),
            "X-Nodera-Reports-Version": "1" if signer is not None else "0",
            "X-Nodera-Reports-Features": "diagnostics" if signer is not None else "",
            **subscription_signing.proof_headers(signer, config.encode('utf-8'), str(request.url), nonce),
            "Subscription-Userinfo": subscription_limits.userinfo(selected_profile, DATA_ROOT / "subscription-limits"),
            "X-Nodera-Selection-State": client_channels.state(application_operation.read(
                client_channels.path(DATA_ROOT, selected_profile['id'], selected_device))),
        },
    )


client_channel_slots = threading.BoundedSemaphore(2)


def require_client_channel_selection():
    if not client_channels.SELECTION_ENABLED:
        raise HTTPException(404, 'Авто-маршруты временно недоступны')


class ChannelSelectionRequest(BaseModel):
    # Keep the public command bounded and independent of administrative operations.
    require_udp: bool = False

    model_config = {"extra": "forbid"}


def client_route_definitions(profile, device_id, core_version=None):
    """Build bounded proposals from PRO inventory, never from client-supplied settings."""
    try:
        settings = load_json(NETWORK_ENDPOINTS_FILE, {})
        bindings = [row for row in network_routes.migrate(settings)['bindings'] if row['state'] == 'active']
        hosts = [host for host in relay_connection_control().read()['hosts'] if host.get('enabled', True)]
    except (OSError, ValueError, KeyError, TypeError):
        raise ValueError('Invalid route inventory') from None
    existing = [row for row in profile['connections'] if row['device_id'] == device_id]
    definitions = []
    seen = set()
    for row in existing:
        seen.add(client_channels.digest([row['component'], {**connection_defaults(row['component']), **row.get('settings', {})}]))
    for component in sorted(TRANSPORTS):
        if not module_is_installed(component) or not module_is_ready(component):
            continue
        variants = [{}]
        if component == 'transport-snell':
            variants = [{'version': str(version)} for version in (6, 4) if snell_supported(core_version, version)]
            if not variants:
                continue
        if component == 'transport-reality':
            variants = [{'route_mode': 'direct', 'transport': transport} for transport in ('xhttp', 'raw', 'grpc')]
        for binding in bindings:
            kind, address = binding['kind'], binding['address']
            if component == 'transport-reality' and kind in {'cdn', 'tls_relay'}:
                mode = 'cdn' if kind == 'cdn' else 'tls'
                for protocol in ('vless', 'vmess', 'trojan'):
                    for transport in ('websocket', 'xhttp', 'grpc', 'httpupgrade'):
                        variants.append({'route_mode': mode, mode + '_domain': address,
                                         mode + '_transport': transport, 'xray_protocol': protocol})
            elif kind == 'udp_relay' and component in relay_connections.UDP_COMPONENTS | {'transport-shadowsocks'}:
                variants.append({'udp_domain': address})
        # Direct Relay forwarding does not change CDN DNS or shared delivery policy.
        direct = list(variants if component == 'transport-snell' else variants[:3] if component == 'transport-reality' else variants[:1])
        variants.extend({**values, 'relay_host_id': host['id']} for host in hosts for values in direct)
        for values in variants:
            if len(existing) + len(definitions) >= 64:
                return definitions
            try:
                validated = validate_connection(component, values)
            except HTTPException:
                # Local prerequisites may rule out a proposal; client reachability
                # is deliberately not inferred from the server's network.
                continue
            signature = client_channels.digest([component, validated])
            if signature in seen:
                continue
            seen.add(signature)
            identity = 'nodera-' + client_channels.digest([device_id, signature])[:24]
            if any(row['id'] == identity for row in existing):
                continue
            definitions.append({'id': identity,
                                'component': component, 'device_id': device_id,
                                'name': manifest(component).get('name', component),
                                'settings': validated, 'selection_candidate': True})
    return definitions


def provision_client_routes(profile, device_id, core_version=None):
    record = application_operation.read(client_channels.path(DATA_ROOT, profile['id'], device_id))
    # A retry must not change the source of an awaiting client decision.
    if client_channels.state(record) == 'pending':
        return profile
    definitions = client_route_definitions(profile, device_id, core_version)
    if not definitions:
        return profile
    import yaml
    old_base, _ = render_client_profile(profile, device_id, selected_channels=False, core_version=core_version)
    old_digest = client_channels.digest(yaml.safe_load(old_base))
    updated = deepcopy(record)
    target = client_channels.path(DATA_ROOT, profile['id'], device_id)
    try:
        with profile_runtime_transaction({row['component'] for row in definitions}):
            provisioned = provision_connections(profile['id'], definitions, profile=profile)
            profile['connections'].extend(provisioned)
            # Preserve an accepted selection when merely extending its catalog.
            # Existing names and credentials stay unchanged as candidates append.
            base, _ = render_client_profile(profile, device_id, selected_channels=False, core_version=core_version)
            for selection in (updated, updated.get('previous') or {}):
                if selection.get('source_digest') == old_digest:
                    selection['source_digest'] = client_channels.digest(yaml.safe_load(base))
                    selection['revision'] = profile_revision(profile)
            if updated != record:
                application_operation.atomic_json(target, updated)
            save_subscription_profile(profile)
    except BaseException:
        if updated != record:
            application_operation.atomic_json(target, record)
        raise
    return profile


def registered_command_device(token: str, request: Request):
    """Subscription bearer + previously registered HWID; never register on command."""
    if not token.isascii() or not 1 <= len(token) <= 512:
        raise HTTPException(404, "Subscription not found")
    raw_hwid = (request.headers.get("x-device-id") or request.headers.get("x-hwid") or "").strip()
    if not raw_hwid or len(raw_hwid) > 256:
        raise HTTPException(403, "Требуется зарегистрированный HWID устройства")
    metadata = subscription_device_metadata(request)
    for stored in profiles():
        subscription_token = stored.get("subscription_token")
        if not isinstance(subscription_token, str) or not subscription_token:
            continue
        profile = normalize_profile(deepcopy(stored))
        common = hmac.compare_digest(subscription_token, token)
        bound = None if common else next((str(d["id"]) for d in profile["devices"]
            if hmac.compare_digest(device_subscription_token(subscription_token, str(d["id"])), token)), None)
        if not common and bound is None:
            continue
        access = subscription_limits.status(profile, DATA_ROOT / "subscription-limits")
        if access["state"] in {"expired", "exhausted"}:
            raise HTTPException(403, "Подписка истекла или исчерпан лимит трафика")
        identity_secret = subscription_identity_secret(profile, subscription_token)
        hwid_hash = hmac.new(identity_secret.encode(), raw_hwid.encode(), hashlib.sha256).hexdigest()
        device = next((d for d in profile["devices"] if d.get("hwid_hash")
            and hmac.compare_digest(str(d["hwid_hash"]), hwid_hash)
            and (bound is None or str(d["id"]) == bound)
            and device_matches_client(d, metadata)), None)
        if device is None:
            raise HTTPException(403, "HWID не зарегистрирован для этой подписки и приложения")
        return profile, str(device["id"])
    raise HTTPException(404, "Subscription not found")


def client_report_access():
    # Reports write only their own SQLite store. Runtime maintenance and profile
    # operations must not discard observations by taking the global worker lock.
    # Update recovery can restore that store; keep its writer disabled until done.
    recovery = DATA_ROOT.parent / 'recovery/application-update'
    if not component_is_managed() or recovery.exists() or recovery.is_symlink():
        return False
    try:
        current = application_operation.read(DATA_ROOT.parent / 'application-action.json')
    except (OSError, ValueError):
        return False
    restoring = {'update', 'test-update', 'test-rollback', 'safe-update', 'auto-safe-update', 'kernel-update'}
    return not (current and current.get('state') not in application_operation.TERMINAL
                and current.get('action') in restoring)


@app.post('/s/{token}/reports')
@app.post('/api/mihomo/subscriptions/{token}/reports')
def receive_client_report(token: str, request: Request, payload: client_reports.Report,
                          allow_reports: bool = Depends(client_report_access)):
    if allow_reports is not True:
        raise HTTPException(409, 'Приём статистики временно недоступен')
    require_client_reports_pro()
    with profile_mutation_lock:
        profile, device_id = registered_command_device(token, request)
        try:
            result = client_reports.accept(DATA_ROOT, str(profile['id']), device_id, payload)
        except client_reports.TooFrequent:
            raise HTTPException(429, 'Отчёт можно отправлять раз в 15 секунд', headers={'Retry-After': '15'}) from None
        except (OSError, client_reports.sqlite3.Error):
            raise HTTPException(503, 'Хранилище статистики временно недоступно') from None
    return JSONResponse(result, headers={'Cache-Control': 'no-store'})


def require_client_reports_pro():
    try: signer = subscription_signing.server_signer()
    except (OSError, ValueError, TypeError): raise HTTPException(503, 'Проверка PRO временно недоступна') from None
    if signer is None: raise HTTPException(403, 'Диагностика клиента доступна только для PRO')


@app.get('/api/mihomo/profiles/{profile_id}/client-reports', dependencies=[Depends(auth_required)])
def profile_client_reports(profile_id: str, device_id: str | None = None):
    require_client_reports_pro()
    with profile_mutation_lock:
        profile = next((row for row in profiles() if str(row['id']) == profile_id), None)
        if profile is None: raise HTTPException(404, 'Profile not found')
        allowed = {str(row['id']) for row in normalize_profile(profile)['devices']}
        if device_id is not None and device_id not in allowed: raise HTTPException(404, 'Profile device not found')
    try: result = client_reports.read(DATA_ROOT, profile_id, device_id)
    except (OSError, ValueError, client_reports.sqlite3.Error): raise HTTPException(503, 'История диагностики клиента недоступна') from None
    result['items'] = [row for row in result['items'] if row['device_id'] in allowed]
    result['state'] = ('recent' if result['items'][0]['fresh'] else 'stale') if result['items'] else 'no_reports'
    return JSONResponse(result, headers={'Cache-Control': 'no-store'})


@app.post("/s/{token}/commands/select-channels", dependencies=[Depends(require_client_channel_selection)], include_in_schema=client_channels.SELECTION_ENABLED)
@app.post("/api/mihomo/subscriptions/{token}/commands/select-channels", dependencies=[Depends(require_client_channel_selection)], include_in_schema=client_channels.SELECTION_ENABLED)
def select_client_channels(token: str, request: Request, payload: ChannelSelectionRequest,
                           allow_changes: bool = Depends(subscription_mutation_access)):
    if allow_changes is not True:
        raise HTTPException(409, 'Изменения подписки временно недоступны')
    with profile_mutation_lock:
        registered_command_device(token, request)
    if not client_channel_slots.acquire(blocking=False):
        raise HTTPException(429, "Сервер занят подготовкой каналов", headers={"Retry-After": "10"})
    try:
        with profile_mutation_lock:
            profile, device_id = registered_command_device(token, request)
            core_version = subscription_device_metadata(request).get('core_version', '')
            profile = provision_client_routes(profile, device_id, core_version)
            config, _ = render_client_profile(profile, device_id, selected_channels=False, core_version=core_version)
    except (ValueError, OSError, RuntimeError, HTTPException):
        raise HTTPException(409, "Не удалось подготовить каналы. Проверьте настройки профиля и Relay") from None
    finally:
        client_channel_slots.release()
    return JSONResponse({
        "version": 1, "command": "select-channels", "config": config,
        "revision": profile_revision(profile), "require_udp": payload.require_udp,
        "expires_at": int(time.time()) + 600,
        "server_checks": {"configuration": "validated" if core_binary().is_file() else "rendered",
                          "client_reachability": "required"},
        "subscription_userinfo": subscription_limits.userinfo(profile, DATA_ROOT / "subscription-limits"),
    }, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


class ChannelReport(BaseModel):
    name: str = Field(min_length=1, max_length=256)
    state: Literal['passed', 'failed']
    seconds: float = Field(default=0, ge=0, le=86400, allow_inf_nan=False)
    transfers: int = Field(default=0, ge=0, le=100000)
    bytes: int = Field(default=0, ge=0, le=2**40)
    udp: bool = False
    model_config = {'extra': 'forbid'}


class ChannelPreparation(BaseModel):
    operation_id: str = Field(pattern=r'^[a-f0-9]{32}$')
    revision: str = Field(pattern=r'^[a-f0-9]{64}$')
    source_digest: str = Field(pattern=r'^[a-f0-9]{64}$')
    duration: Literal[30, 60, 120]
    require_udp: bool = False
    reports: list[ChannelReport] = Field(min_length=1, max_length=64)
    model_config = {'extra': 'forbid'}


class ChannelDecision(BaseModel):
    action: Literal['accept', 'reject', 'rollback']
    model_config = {'extra': 'forbid'}


def channel_command_response(record, base, profile, device_id, core_version):
    result = client_channels.response(record, base)
    result['config'], _ = render_client_profile(profile, device_id, core_version=core_version)
    return JSONResponse(result, headers={'Cache-Control': 'no-store'})


@app.post('/s/{token}/commands/select-channels/prepare', dependencies=[Depends(require_client_channel_selection)], include_in_schema=client_channels.SELECTION_ENABLED)
@app.post('/api/mihomo/subscriptions/{token}/commands/select-channels/prepare', dependencies=[Depends(require_client_channel_selection)], include_in_schema=client_channels.SELECTION_ENABLED)
def prepare_client_channels(token: str, request: Request, payload: ChannelPreparation,
                            allow_changes: bool = Depends(subscription_mutation_access)):
    if allow_changes is not True:
        raise HTTPException(409, 'Изменения подписки временно недоступны')
    with profile_mutation_lock:
        profile, device_id = registered_command_device(token, request)
        core_version = subscription_device_metadata(request).get('core_version', '')
        base, _ = render_client_profile(profile, device_id, selected_channels=False, core_version=core_version)
        import yaml
        config = yaml.safe_load(base)
        try:
            # Validate before committing the prepared subscription.
            names = [row.name for row in payload.reports if row.state == 'passed']
            filtered = client_channels.filter_config(config, names)
            validate_rendered_profile(yaml.safe_dump(filtered, allow_unicode=True))
            record = client_channels.prepare(DATA_ROOT, profile['id'], device_id, payload.model_dump(),
                                             config, profile_revision(profile))
        except (ValueError, OSError):
            raise HTTPException(409, 'Профиль изменился или отчёт проверки не соответствует каналам устройства') from None
        return channel_command_response(record, base, profile, device_id, core_version)


@app.get('/s/{token}/commands/select-channels/{identity}', include_in_schema=client_channels.SELECTION_ENABLED)
@app.get('/api/mihomo/subscriptions/{token}/commands/select-channels/{identity}', include_in_schema=client_channels.SELECTION_ENABLED)
@app.get('/s/{token}/commands/select-channels', include_in_schema=client_channels.SELECTION_ENABLED)
@app.get('/api/mihomo/subscriptions/{token}/commands/select-channels', include_in_schema=client_channels.SELECTION_ENABLED)
def client_channels_status(token: str, request: Request, identity: str | None = None):
    with profile_mutation_lock:
        profile, device_id = registered_command_device(token, request)
        record = application_operation.read(client_channels.path(DATA_ROOT, profile['id'], device_id))
        if not record.get('id') or identity is not None and record.get('id') != identity:
            raise HTTPException(404, 'Подготовленный профиль не найден')
        core_version = subscription_device_metadata(request).get('core_version', '')
        base, _ = render_client_profile(profile, device_id, selected_channels=False, core_version=core_version)
        return channel_command_response(record, base, profile, device_id, core_version)


@app.post('/s/{token}/commands/select-channels/{identity}/decision', include_in_schema=client_channels.SELECTION_ENABLED)
@app.post('/api/mihomo/subscriptions/{token}/commands/select-channels/{identity}/decision', include_in_schema=client_channels.SELECTION_ENABLED)
def decide_client_channels(token: str, identity: str, request: Request, payload: ChannelDecision,
                           allow_changes: bool = Depends(subscription_mutation_access)):
    if payload.action == 'accept':
        require_client_channel_selection()
    if allow_changes is not True:
        raise HTTPException(409, 'Изменения подписки временно недоступны')
    with profile_mutation_lock:
        profile, device_id = registered_command_device(token, request)
        core_version = subscription_device_metadata(request).get('core_version', '')
        base, _ = render_client_profile(profile, device_id, selected_channels=False, core_version=core_version)
        import yaml
        try:
            record = client_channels.decision(DATA_ROOT, profile['id'], device_id, identity,
                                              payload.action, yaml.safe_load(base))
        except (ValueError, OSError):
            raise HTTPException(409, 'Не удалось изменить подготовленный профиль. Проверьте его состояние') from None
        return channel_command_response(record, base, profile, device_id, core_version)


def execute_module_operation(action: str, module_id: str, identity: str, unit: str) -> bool:
    from types import SimpleNamespace
    from service_worker import execute_operation
    functions = {"install": install_module, "update": update_module, "remove": remove_module, "recover": lambda _: recover_profile_runtime()}
    if action not in functions:
        raise ValueError("Unknown module operation")
    name = f"mihomo-module-{action}:{module_id}"
    adapter = SimpleNamespace(DATA_DIR=DATA_ROOT.parent, ACTION_FILE=DATA_ROOT.parent / "application-action.json", logger=logger)
    stored = application_operation.read(adapter.DATA_DIR / "operations" / f"{application_operation.operation_id(identity)}.json")
    if stored.get("action") != name or stored.get("unit") != unit:
        raise application_operation.OperationConflict("Module command does not match admission")
    if stored.get("state") in application_operation.TERMINAL:
        return stored["state"] == "succeeded"
    def perform():
        require_mihomo_management()
        if action != "recover":
            manifest(module_id)
        functions[action](module_id)
    success = execute_operation(adapter, name, perform, identity, unit)
    final = application_operation.read(adapter.DATA_DIR / "operations" / f"{identity}.json")
    payload = {**final, "action": f"module-{action}:{module_id}", "state": "done" if success else "failed"}
    atomic_json(ACTION_FILE, payload)
    application_operation.atomic_json(ACTION_FILE.parent / "operations" / f"{identity}.json", {**final, "source": "mihomo"})
    from operation_log import append
    append(DATA_ROOT, payload, "mihomo")
    return success


def execute_profile_operation(action: str, path: Path, digest: str, identity: str, unit: str) -> bool:
    from types import SimpleNamespace
    from service_worker import execute_operation
    adapter = SimpleNamespace(DATA_DIR=DATA_ROOT.parent, ACTION_FILE=DATA_ROOT.parent / "application-action.json", logger=logger)
    def perform():
        require_mihomo_management()
        application_operation.require_recovery_clear(adapter.DATA_DIR, f"mihomo-profile-{action}")
        payload = application_operation.load_payload(adapter.DATA_DIR, identity, path, digest)
        if action == "relay-prepare":
            relay_connection_control().checked(payload["relay_revision"])
            item = next((item for item in profiles() if item["id"] == payload["profile_id"]), None)
            if item is None:
                raise HTTPException(status_code=404, detail="Профиль не найден")
            if prepare_profile_relays(item, identity):
                raise HTTPException(status_code=409, detail="Не удалось настроить пересылку Relay. Подробности на странице Сеть → ROUTES")
        elif action == "create":
            create_profile(ProfileCreate.model_validate(payload["settings"]))
        elif action == "update":
            update_profile(payload["profile_id"], ProfileUpdate.model_validate(payload["settings"]))
        elif action == "subscription-rotate":
            rotate_profile_subscription(payload["profile_id"], payload["expected_revision"], identity)
        elif action == "delete":
            delete_profile(payload["profile_id"], expected_revision=payload.get("expected_revision"))
        elif action == "device-delete":
            delete_profile_device(payload["profile_id"], payload["device_id"])
        elif action == "personal-delete":
            delete_personal_rule(payload["rule_id"])
        elif action == "reconcile":
            repair_reconciliation()
        elif action == "module-settings":
            patch_module_settings(payload["module_id"], ModuleSettingsPatch.model_validate(payload["settings"]))
        else:
            raise ValueError("Unknown profile operation")
    stored = application_operation.read(adapter.DATA_DIR / "operations" / f"{application_operation.operation_id(identity)}.json")
    if stored.get("action") != f"mihomo-profile-{action}" or stored.get("unit") != unit:
        raise application_operation.OperationConflict("Profile command does not match admission")
    if stored.get("state") in application_operation.TERMINAL:
        return stored["state"] == "succeeded"
    success = execute_operation(adapter, f"mihomo-profile-{action}", perform, identity, unit)
    final = application_operation.read(adapter.DATA_DIR / "operations" / f"{identity}.json")
    atomic_json(ACTION_FILE, {**final, "state": "done" if success else "failed"})
    application_operation.atomic_json(ACTION_FILE.parent / "operations" / f"{identity}.json", {**final, "source": "mihomo"})
    from operation_log import append
    append(DATA_ROOT, final, "mihomo")
    return success


if __name__ == "__main__":
    identity = application_operation.operation_id(os.environ["VPS_CONTROL_OPERATION_ID"])
    os.environ["VPS_CONTROL_MIHOMO_OPERATION_ID"] = identity
    unit = os.environ["VPS_CONTROL_OPERATION_UNIT"]
    if len(sys.argv) == 4 and sys.argv[1] == "--module-operation":
        success = execute_module_operation(sys.argv[2], sys.argv[3], identity, unit)
    elif len(sys.argv) == 5 and sys.argv[1] == "--profile-operation":
        success = execute_profile_operation(sys.argv[2], Path(sys.argv[3]), sys.argv[4], identity, unit)
    else:
        raise SystemExit("Unsupported worker invocation")
    raise SystemExit(0 if success else 1)
