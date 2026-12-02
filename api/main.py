from __future__ import annotations

import asyncio
import hmac
import hashlib
import fcntl
import base64
import ipaddress
import json
import csv
import logging
import os
import re
import secrets
import socket
import ssl
import struct
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import uuid
import platform
import sqlite3
from contextlib import asynccontextmanager
from importlib.metadata import PackageNotFoundError, version as installed_python_package_version
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Request, Header, Query
from fastapi.exceptions import RequestValidationError
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))
from request_limits import RequestBodyLimit
import cdn_security
import port_allocation
from dns_policy import build_xray_dns, probe_xray_dns, successful_dns_response
import cdn_operation
import application_operation
import application_recovery
import operation_policy
import assistant_control
import component_checks
import assistant_jobs
import assistant_privacy
import assistant_personalization
import assistant_contacts
import assistant_campaigns
import assistant_campaign_schedule
import assistant_support
import assistant_support_delivery
import assistant_campaign_delivery
import assistant_access_notifications
import telegram_alerts
import assistant_commands
import assistant_chat_commands
import assistant_bot_history
import assistant_confirmations
import assistant_telegram_setup
import observability
import diagnostic_tools
import network_routes
import network_probe
import network_check_targets
import resource_country
import server_addresses
import relay_manager
import relay_media
import relay_device_test
import relay_test_peer
import relay_measurement
import relay_update
import relay_release_delivery
import relay_test_runner
import relay_connections
import relay_client_creation
import native_client_creation
import xray_native
import xray_core
from version_comparison import newer_release
from read_cache import StampedReadCache, file_stamp
import yaml
import ech_settings
from protocol_health import TrafficSampler, protocol_health
from service_state import observe_service, ssh_observation, observed_active, observed_enabled, failed_unit_count, observation_scope, prime_services
from component_state import image_files, component_state
from component_registry import ComponentRegistry, RegistryError, paths_from_manifest, inventory, fingerprint
from direct_retirement import DIRECT_IMAGES
import subscription_access
from system_metrics import CpuSampler, collect_resources
from metrics_history import MetricsHistory, MetricsMonitor, SettingsConflict
from schemas import (
    ResourceCountryRequest,
    RelayDeviceReport,
    RelayAgentUpdate,
    ComponentPurge,
    BootstrapRequest,
    AdminPasswordChange,
    SshPublicKeyInstall,
    SshKeyDelete,
    ApplicationAction,
    ServiceAction,
    PanelAccessSettings,
    CdnSecuritySettings,
    EchSettings,
    ServiceModeSettings,
    LoggingSettings,
    MetricsSettings,
    ComponentAdoption,
    OperationHistorySettings,
    OperationResolution,
    AutomationSchedule,
    AutomationSettings,
    DnsCustomResolver,
    DnsSettingsUpdate,
    DnsCheckRequest,
    NetworkEndpointSettings,
    NetworkEndpointCheck,
    ServerAddressRoleSettings,
    ClientConnectionSettings,
    ClientCreate,
    ProtocolSettingsUpdate,
    RelayHostSettings,
    RelayPrivateTransport,
    RelayActivation,
    RelayRouteSettings,
    RelayRecoverySettings,
    RelayExportRequest,
    RelayClientCreate,
    RelayClientResume,
)

@asynccontextmanager
async def lifespan(_: FastAPI):
    global metrics_monitor
    migration_task = None
    relay_recovery_task = None
    relay_delivery_task = None
    component_health_task = None
    owner_alert_task = None
    access_notice_task = None
    campaign_task = None
    support_task = None
    chat_queue_task = None
    # Linux is the supported server runtime. Importing the API starts no threads.
    if platform.system() == "Linux":
        await asyncio.to_thread(assistant_privacy.migrate, DATA_DIR)
        migration_task = asyncio.create_task(migrate_legacy_components())
        relay_recovery_task = asyncio.create_task(recover_relay_tests())
        relay_delivery_task = asyncio.create_task(relay_release_delivery.monitor(sys.modules[__name__]))
        metrics_monitor = MetricsMonitor(metrics_history_store, collect_system_resources)
        metrics_monitor.start()
        component_health_task = asyncio.create_task(component_checks.monitor(sys.modules[__name__]))
        owner_alert_task = asyncio.create_task(telegram_alerts.monitor(sys.modules[__name__]))
        access_notice_task = asyncio.create_task(assistant_access_notifications.monitor(sys.modules[__name__]))
        campaign_task = asyncio.create_task(assistant_campaign_delivery.monitor(sys.modules[__name__]))
        support_task = asyncio.create_task(assistant_support_delivery.monitor(sys.modules[__name__]))
        chat_queue_task = asyncio.create_task(assistant_jobs.monitor(sys.modules[__name__]))
    try:
        yield
    finally:
        if relay_delivery_task is not None:
            relay_delivery_task.cancel()
            try: await relay_delivery_task
            except asyncio.CancelledError: pass
        if support_task is not None:
            support_task.cancel()
            try: await support_task
            except asyncio.CancelledError: pass
        if campaign_task is not None:
            campaign_task.cancel()
            try: await campaign_task
            except asyncio.CancelledError: pass
        if access_notice_task is not None:
            access_notice_task.cancel()
            try: await access_notice_task
            except asyncio.CancelledError: pass
        if chat_queue_task is not None:
            chat_queue_task.cancel()
            try: await chat_queue_task
            except asyncio.CancelledError: pass
        if owner_alert_task is not None:
            owner_alert_task.cancel()
            try: await owner_alert_task
            except asyncio.CancelledError: pass
        if component_health_task is not None:
            component_health_task.cancel()
            try: await component_health_task
            except asyncio.CancelledError: pass
        if relay_recovery_task is not None:
            relay_recovery_task.cancel()
            try: await relay_recovery_task
            except asyncio.CancelledError: pass
        if migration_task is not None:
            migration_task.cancel()
            try:
                await migration_task
            except asyncio.CancelledError:
                pass
        if metrics_monitor is not None:
            metrics_monitor.stop()
            metrics_monitor = None


async def migrate_legacy_components():
    from component_migration import migrate
    # Retry admission when an existing worker/recovery gate temporarily owns
    # the data. Migration never runs as a side effect of reading component state.
    import sys
    try:
        while not await asyncio.to_thread(migrate, sys.modules[__name__]):
            await asyncio.sleep(5)
    except Exception:
        logger.warning("Legacy component migration unavailable; manual adoption remains available")


async def recover_relay_tests():
    while True:
        await asyncio.to_thread(relay_device_test.recover, sys.modules[__name__])
        await asyncio.sleep(60)


app = FastAPI(title="Infrastructure API", version="0.2.0", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
app.add_middleware(RequestBodyLimit)
logger = logging.getLogger("vps-control.api")
CORS_ORIGINS = [origin.strip() for origin in os.getenv("CORS_ORIGINS", "http://localhost:3000").split(",") if origin.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    allow_headers=["*"],
    expose_headers=['X-Request-ID', 'X-Trace-ID'],
)

PUBLIC_COMMAND_ERROR = "Команда завершилась с ошибкой. Технические сведения сохранены в журнале."
TECHNICAL_ERROR_MARKERS = ("traceback", "systemctl", "journalctl", "apt-get", "dpkg", "stderr", "stdout", "command failed", "exit status", "failed to start")


def public_http_error(status_code: int, detail: object) -> str:
    message = str(detail or "").strip()
    technical = "\n" in message or any(marker in message.lower() for marker in TECHNICAL_ERROR_MARKERS)
    return PUBLIC_COMMAND_ERROR if status_code >= 500 or technical else (message or "Команда не выполнена.")


@app.exception_handler(HTTPException)
async def public_http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
    if exc.status_code == 409 and isinstance(exc.detail, dict) and exc.detail.get('code') == 'relay_not_verified':
        detail = {'code': 'relay_not_verified', 'message': 'Защищённый Relay ещё не проверен. Прочитайте relay_read; исправление требует штатной проверки и подтверждения. Открытая пересылка не используется.'}
    else:
        detail = public_http_error(exc.status_code, exc.detail)
    if detail == PUBLIC_COMMAND_ERROR:
        logger.error("Suppressed technical API error status=%s request_id=%s", exc.status_code, observability.request_id.get())
    return JSONResponse(status_code=exc.status_code, content={"detail": detail, **observability.error_fields(request, exc.status_code, 'panel')}, headers=exc.headers)


@app.exception_handler(Exception)
async def unexpected_http_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    return JSONResponse(status_code=500, content={'detail': PUBLIC_COMMAND_ERROR, **observability.error_fields(request, 500, 'panel')},
                        headers={'X-Request-ID': getattr(request.state, 'request_id', ''), 'X-Trace-ID': getattr(request.state, 'trace_id', '')})


@app.exception_handler(RequestValidationError)
async def request_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    return observability.validation_response(request, exc, 'panel')

ADMIN_USER = os.getenv("ADMIN_USER", "admin")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")
basic_auth = HTTPBasic(auto_error=False)
SERVER_NAME = os.getenv("SERVER_NAME", "Unknown location")
PUBLIC_IP = os.getenv("PUBLIC_IP", "")
PUBLIC_IPV4 = os.getenv("PUBLIC_IPV4", PUBLIC_IP)
PUBLIC_IPV6 = os.getenv("PUBLIC_IPV6", "")
PUBLIC_DOMAIN = os.getenv("PUBLIC_DOMAIN", "")
PUBLIC_ENDPOINT = os.getenv("PUBLIC_ENDPOINT", PUBLIC_DOMAIN or PUBLIC_IPV4 or (f"[{PUBLIC_IPV6}]" if PUBLIC_IPV6 else PUBLIC_IP))
INTERNAL_PANEL_HOST = "admin.312.net"
PUBLIC_IP_ENDPOINT = os.getenv("PUBLIC_IP_ENDPOINT", PUBLIC_IPV4 or (f"[{PUBLIC_IPV6}]" if PUBLIC_IPV6 else PUBLIC_IP))
PUBLIC_DOMAIN_ENDPOINT = os.getenv("PUBLIC_DOMAIN_ENDPOINT", PUBLIC_DOMAIN)
PUBLIC_ENDPOINTS = tuple(value for value in os.getenv("PUBLIC_ENDPOINTS", "").split(",") if value) or tuple(dict.fromkeys(value for value in (PUBLIC_IP_ENDPOINT, PUBLIC_DOMAIN_ENDPOINT) if value))
DOMAIN_ROUTE_MODE = os.getenv("DOMAIN_ROUTE_MODE", "direct" if PUBLIC_DOMAIN else "none")
SERVER_CITY = os.getenv("SERVER_CITY", "Unknown")
SERVER_COUNTRY = os.getenv("SERVER_COUNTRY", "Unknown")
SERVER_COUNTRY_CODE = os.getenv("SERVER_COUNTRY_CODE", "")
WG_INTERFACE = os.getenv("WG_INTERFACE", "wg0")
AWG_INTERFACE = os.getenv("AWG_INTERFACE", "awg0")
WG_PORT = int(os.getenv("WG_PORT", "51820"))
AWG_PORT = int(os.getenv("AWG_PORT", "51822"))
AWG_CLIENT_PORT = int(os.getenv("AWG_CLIENT_PORT", "53020"))
WG_SUBNET = ipaddress.ip_network(os.getenv("WG_SUBNET", "10.72.0.0/24"))
AWG_SUBNET = ipaddress.ip_network(os.getenv("AWG_SUBNET", "10.73.0.0/24"))
WG_CONFIG = Path(os.getenv("WG_CONFIG", f"/etc/wireguard/{WG_INTERFACE}.conf"))
AWG_CONFIG = Path(os.getenv("AWG_CONFIG", f"/etc/amnezia/amneziawg/{AWG_INTERFACE}.conf"))
try:
    WG_MTU = int(os.getenv("WG_MTU", "1280"))
except ValueError:
    WG_MTU = 1280
if not 1280 <= WG_MTU <= 1420:
    WG_MTU = 1280
AWG_MTU = int(os.getenv("AWG_MTU", "1280"))
WG_DNS = os.getenv("WG_DNS", "1.1.1.1, 1.0.0.1")
AWG_DNS = os.getenv("AWG_DNS", "1.1.1.1, 1.0.0.1")
WG_KEEPALIVE = int(os.getenv("WG_KEEPALIVE", "25"))
AWG_KEEPALIVE = int(os.getenv("AWG_KEEPALIVE", "25"))
try:
    SHADOWSOCKS_PORT_START = int(os.getenv("SHADOWSOCKS_PORT_START", "30000"))
except ValueError:
    SHADOWSOCKS_PORT_START = 30000
if not 1024 <= SHADOWSOCKS_PORT_START <= 55535:
    SHADOWSOCKS_PORT_START = 30000
# A stream proxy has no WireGuard-style handshake.  Consider it online only
# while its byte counters or authenticated requests were observed recently;
# this prevents iOS keepalive sockets from being reported as usable traffic.
STREAM_ACTIVITY_WINDOW_S = 30
SHADOWSOCKS_CONFIG_DIR = Path("/etc/vps-control/shadowsocks/clients")
VLESS_CONFIG_DIR = Path("/etc/vps-control/vless-reality-xhttp")
VLESS_CONFIG = VLESS_CONFIG_DIR / "config.json"
VLESS_ENV = VLESS_CONFIG_DIR / "reality.env"
VLESS_CDN_DOMAIN = os.getenv("VLESS_CDN_DOMAIN", "")
VLESS_CDN_SNIPPET = Path("/etc/caddy/vps-control.d/vless-cdn.caddy")
MIHOMO_VLESS_CDN_ROUTES = Path("/etc/vps-control/mihomo/reality/caddy-routes")
VLESS_CDN_PORT = int(os.getenv("VLESS_CDN_PORT", "10087"))
VLESS_TLS_PORT = int(os.getenv("VLESS_TLS_PORT", "10088"))
HYSTERIA2_DIR = Path("/etc/vps-control/hysteria2")
HYSTERIA2_SETTINGS = HYSTERIA2_DIR / "settings.json"
HYSTERIA2_USERS = HYSTERIA2_DIR / "users.json"
HYSTERIA2_CONFIG = HYSTERIA2_DIR / "config.yaml"
TUIC_DIR = Path("/etc/vps-control/tuic")
TUIC_SETTINGS = TUIC_DIR / "settings.json"
TUIC_CONFIG = TUIC_DIR / "config.json"
TROJAN_DIR = Path("/etc/vps-control/trojan")
TROJAN_SETTINGS = TROJAN_DIR / "settings.json"
TROJAN_CONFIG = TROJAN_DIR / "config.json"
OPENVPN_DIR = Path("/etc/vps-control/openvpn")
OPENVPN_SETTINGS = OPENVPN_DIR / "settings.json"
OPENVPN_CONFIG = OPENVPN_DIR / "server.conf"
OPENVPN_PKI = OPENVPN_DIR / "pki"
OPENVPN_STATUS = Path("/run/vps-control-openvpn/status")
IKEV2_DIR = Path("/etc/vps-control/ikev2")
IKEV2_SETTINGS = IKEV2_DIR / "settings.json"
IKEV2_USERS = IKEV2_DIR / "users.json"
IKEV2_SWANCTL_DIR = Path("/etc/swanctl")
IKEV2_USERS_CONFIG = IKEV2_SWANCTL_DIR / "users.conf"
IKEV2_CONFIG = IKEV2_SWANCTL_DIR / "swanctl.conf"
AWG_PROFILE = {
    "Jc": os.getenv("AWG_JC", "6"), "Jmin": os.getenv("AWG_JMIN", "8"), "Jmax": os.getenv("AWG_JMAX", "80"),
    "S1": os.getenv("AWG_S1", "64"), "S2": os.getenv("AWG_S2", "112"),
    "H1": os.getenv("AWG_H1", "150000000"), "H2": os.getenv("AWG_H2", "600000000"),
    "H3": os.getenv("AWG_H3", "1000000000"), "H4": os.getenv("AWG_H4", "1400000000"),
}
DATA_DIR = Path(os.getenv("DATA_DIR", "/var/lib/vps-control"))
app.add_middleware(observability.RequestEvidence, root=lambda: DATA_DIR, service='panel')
metrics_history_store = MetricsHistory(DATA_DIR / "metrics" / "history.sqlite3")
metrics_monitor: MetricsMonitor | None = None
ENV_FILE = Path(os.getenv("ENV_FILE", "/etc/vps-control/environment"))
CLIENTS_FILE = DATA_DIR / "clients.json"
ACTION_FILE = DATA_DIR / "application-action.json"
AUTOMATION_FILE = DATA_DIR / "automation.json"
SERVICE_MODE_FILE = DATA_DIR / "service-mode.json"
TEST_BACKUP_DIR = DATA_DIR / "test-app-backup"
UPDATES_FILE = DATA_DIR / "security-updates.json"
APP_VERSION_FILE = DATA_DIR / "application-version.json"
LOGGING_CONFIG_FILE = Path("/etc/vps-control-logging.conf")
INSTALL_DIR = Path(os.getenv("INSTALL_DIR", "/opt/vps-control"))
CONTROL_COMMAND = os.getenv("CONTROL_COMMAND", "/usr/local/sbin/vps-control")
SSH_ACCESS_FILE = DATA_DIR / "ssh-access.json"
PROTOCOL_IMAGES_DIR = INSTALL_DIR / "protocol-images"
MONITOR_DIR = DATA_DIR / "monitor"
DNS_SETTINGS_FILE = DATA_DIR / "dns-settings.json"
NETWORK_ENDPOINTS_FILE = DATA_DIR / "network-endpoints.json"
NETWORK_ENDPOINT_RETIREMENTS_FILE = DATA_DIR / "network-endpoint-retirements.json"
PROTECTED_CHANNELS_FILE = DATA_DIR / "protected-channels.json"
SYSTEM_RESOLVED_DROPIN = Path("/etc/systemd/resolved.conf.d/312-net.conf")
SYSTEM_RESOLV_CONF = Path("/etc/resolv.conf")
updates_refresh_lock = threading.Lock()
app_version_refresh_lock = threading.Lock()
resource_check_lock = threading.Lock()
network_diagnostic_lock = threading.Lock()
resource_check_cache: dict[str, dict] = {}
network_diagnostic_cache: dict[str, dict] = {}
direct_diagnostic_cache: dict[str, dict] = {}
protocol_traffic = TrafficSampler()
protocol_diagnostic_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="direct-diagnostics")
protocol_diagnostic_pending: set[str] = set()
protocol_diagnostic_pending_lock = threading.Lock()
network_identity_cache: dict[str, dict] = {}
client_quality_cache: dict[str, dict] = {}
stream_stats_cache: dict[str, dict] = {}
XRAY_BIN = "/usr/local/lib/vps-control-vless-reality-xhttp/xray"
XRAY_GITHUB_REPO = "XTLS/Xray-core"
github_release_lock = threading.Lock()
github_release_cache: dict[str, dict] = {}
github_release_refreshing: set[str] = set()
github_release_retry_after: dict[str, float] = {}
version_reads = StampedReadCache()
DPKG_STATUS_FILE = Path("/var/lib/dpkg/status")
client_mutation_lock = threading.Lock()
RESOURCE_TARGETS = (
    ("Google", "https://www.google.com/generate_204"),
    ("YouTube", "https://www.youtube.com/"),
    ("Instagram", "https://www.instagram.com/"),
    ("Facebook", "https://www.facebook.com/"),
    ("WhatsApp", "https://www.whatsapp.com/"),
    ("X / Twitter", "https://x.com/"),
    ("Reddit", "https://www.reddit.com/"),
    ("Wikipedia", "https://www.wikipedia.org/"),
    ("Yandex", "https://ya.ru/"),
    ("VK", "https://vk.com/"),
    ("Telegram", "https://telegram.org/"),
    ("Rutube", "https://rutube.ru/"),
    ("Mail.ru", "https://mail.ru/"),
    ("Cloudflare", "https://1.1.1.1/"),
    ("GitHub", "https://github.com/"),
    ("Microsoft", "https://www.microsoft.com/"),
)

DNS_PROVIDERS = (
    {"id": "dns-sb", "name": "DNS.SB", "country": "GLOBAL", "addresses": ["185.222.222.222", "45.11.45.11"], "doh_url": "https://doh.dns.sb/dns-query", "filter": "Без контент-фильтрации"},
    {"id": "adguard-unfiltered", "name": "AdGuard Unfiltered", "country": "GLOBAL", "addresses": ["94.140.14.140", "94.140.14.141"], "doh_url": "https://unfiltered.adguard-dns.com/dns-query", "filter": "Без фильтрации"},
    {"id": "adguard-family", "name": "AdGuard Family", "country": "GLOBAL", "addresses": ["94.140.14.15", "94.140.15.16"], "doh_url": "https://family.adguard-dns.com/dns-query", "filter": "Семейный, без рекламы и трекеров"},
    {"id": "controld-unfiltered", "name": "Control D", "country": "GLOBAL", "addresses": ["76.76.2.0", "76.76.10.0"], "doh_url": "https://freedns.controld.com/p0", "filter": "Без фильтрации"},
    {"id": "controld-malware", "name": "Control D Malware", "country": "GLOBAL", "addresses": ["76.76.2.1", "76.76.10.1"], "doh_url": "https://freedns.controld.com/p1", "filter": "Вредоносные сайты"},
    {"id": "controld-ads", "name": "Control D Ads", "country": "GLOBAL", "addresses": ["76.76.2.2", "76.76.10.2"], "doh_url": "https://freedns.controld.com/p2", "filter": "Реклама и трекеры"},
    {"id": "controld-family", "name": "Control D Family", "country": "GLOBAL", "addresses": ["76.76.2.4", "76.76.10.4"], "doh_url": "https://freedns.controld.com/family", "filter": "Семейный"},
    {"id": "dns4eu-unfiltered", "name": "DNS4EU", "country": "EU", "addresses": ["86.54.11.100", "86.54.11.200"], "doh_url": "https://unfiltered.joindns4.eu/dns-query", "filter": "Без контент-фильтра; правовые ограничения ЕС"},
    {"id": "dns4eu-protective", "name": "DNS4EU Protective", "country": "EU", "addresses": ["86.54.11.1", "86.54.11.201"], "doh_url": "https://protective.joindns4.eu/dns-query", "filter": "Вредоносные сайты и фишинг"},
    {"id": "dns4eu-noads", "name": "DNS4EU No Ads", "country": "EU", "addresses": ["86.54.11.13", "86.54.11.213"], "doh_url": "https://noads.joindns4.eu/dns-query", "filter": "Вредоносные сайты, реклама и трекеры"},
    {"id": "dns4eu-family", "name": "DNS4EU Family", "country": "EU", "addresses": ["86.54.11.11", "86.54.11.211"], "doh_url": "https://child-noads.joindns4.eu/dns-query", "filter": "Семейный, без рекламы"},
    {"id": "yandex-basic", "name": "Яндекс DNS — базовый", "country": "RU", "addresses": ["77.88.8.8", "77.88.8.1"], "doh_url": "https://common.dot.dns.yandex.net/dns-query", "filter": "Без фильтрации"},
    {"id": "yandex-safe", "name": "Яндекс DNS — безопасный", "country": "RU", "addresses": ["77.88.8.88", "77.88.8.2"], "filter": "Вредоносные сайты"},
    {"id": "yandex-family", "name": "Яндекс DNS — семейный", "country": "RU", "addresses": ["77.88.8.7", "77.88.8.3"], "filter": "Вредоносные и взрослые сайты"},
    {"id": "skydns", "name": "SkyDNS", "country": "RU", "addresses": ["193.58.251.251"], "filter": "Российская фильтрация"},
    {"id": "nsdi", "name": "НСДИ", "country": "RU", "addresses": ["195.208.4.1", "195.208.5.1"], "filter": "Национальная система доменных имён"},
    {"id": "safedns", "name": "SafeDNS", "country": "INT", "addresses": ["195.46.39.39", "195.46.39.40"], "filter": "Безопасность и категории"},
    {"id": "cloudflare", "name": "Cloudflare", "country": "INT", "addresses": ["1.1.1.1", "1.0.0.1"], "doh_url": "https://cloudflare-dns.com/dns-query", "filter": "Без фильтрации"},
    {"id": "cloudflare-malware", "name": "Cloudflare Malware", "country": "INT", "addresses": ["1.1.1.2", "1.0.0.2"], "filter": "Вредоносные сайты"},
    {"id": "google", "name": "Google Public DNS", "country": "INT", "addresses": ["8.8.8.8", "8.8.4.4"], "doh_url": "https://dns.google/dns-query", "filter": "Без фильтрации"},
    {"id": "quad9", "name": "Quad9 Secure", "country": "INT", "addresses": ["9.9.9.9", "149.112.112.112"], "doh_url": "https://dns.quad9.net/dns-query", "filter": "Вредоносные сайты"},
    {"id": "adguard", "name": "AdGuard DNS", "country": "INT", "addresses": ["94.140.14.14", "94.140.15.15"], "doh_url": "https://dns.adguard-dns.com/dns-query", "filter": "Реклама и трекеры"},
    {"id": "opendns", "name": "OpenDNS", "country": "INT", "addresses": ["208.67.222.222", "208.67.220.220"], "filter": "Базовая защита"},
    {"id": "cleanbrowsing", "name": "CleanBrowsing Security", "country": "INT", "addresses": ["185.228.168.9", "185.228.169.9"], "filter": "Вредоносные сайты"},
)


def require_token(credentials: HTTPBasicCredentials | None = Depends(basic_auth)) -> None:
    if credentials is None or not ADMIN_PASSWORD:
        raise HTTPException(status_code=401, detail="Administrator credentials are required", headers={"WWW-Authenticate": "Basic"})
    valid_user = hmac.compare_digest(credentials.username.encode("utf-8"), ADMIN_USER.encode("utf-8"))
    valid_password = hmac.compare_digest(credentials.password.encode("utf-8"), ADMIN_PASSWORD.encode("utf-8"))
    if not (valid_user and valid_password):
        raise HTTPException(status_code=401, detail="Invalid administrator credentials", headers={"WWW-Authenticate": "Basic"})


# Direct is retired as a product entry point. Keep legacy implementation helpers
# for recovery/shared network code; subscription routes live in the Mihomo manager.
DIRECT_IMAGE_IDS = frozenset(DIRECT_IMAGES)


def require_subscription_component(image_id: str, _: None = Depends(require_token)):
    if image_id in assistant_control.MODULES:
        raise HTTPException(410, 'Откройте компонент Nodera')
    if image_id in DIRECT_IMAGE_IDS:
        raise HTTPException(410, 'Отдельные подключения Direct удалены. Используйте профили Mihomo.', headers={'Cache-Control': 'no-store'})


def require_active_client_api(_: None = Depends(require_token)):
    raise HTTPException(410, 'Отдельные подключения Direct удалены. Используйте профили Mihomo.', headers={'Cache-Control': 'no-store'})


async def require_short_mutation(_: None = Depends(require_token)):
    try:
        with application_operation.short_mutation(DATA_DIR):
            yield
    except application_operation.OperationConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


async def require_mutation_admission(request: Request, _: None = Depends(require_token)):
    identity = request.headers.get("X-Operation-ID")
    if identity and replay_application_operation(identity):
        return
    try:
        with application_operation.short_mutation(DATA_DIR):
            pass
    except application_operation.OperationConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


@app.get('/api/assistant')
def assistant_status(_: None = Depends(require_token)) -> dict:
    try:
        return assistant_control.status(sys.modules[__name__])
    except (OSError, ValueError) as exc:
        raise HTTPException(503, 'Не удалось прочитать состояние MCP') from exc


@app.put('/api/assistant', dependencies=[Depends(require_short_mutation)])
def assistant_settings(payload: assistant_control.Settings, _: None = Depends(require_token)) -> dict:
    try:
        return assistant_control.configure(sys.modules[__name__], payload)
    except application_operation.OperationConflict as exc:
        raise HTTPException(409, str(exc)) from None


@app.post('/api/assistant/action', status_code=202)
def assistant_action(payload: assistant_control.Action, _: None = Depends(require_token),
                     operation_id: str | None = Header(default=None, alias='X-Operation-ID')) -> dict:
    action = 'assistant:' + payload.action
    replay = replay_application_operation(operation_id, action)
    if replay:
        return replay
    return start_application_operation(action, [sys.executable, str(Path(__file__).with_name('assistant_worker.py')), payload.action],
        operation_id=operation_id, properties=(f'--property=EnvironmentFile={ENV_FILE}', '--property=RuntimeMaxSec=15min'))


@app.post('/api/assistant/check/{module}')
def assistant_check(module: Literal['telegram-mcp', 'vps-controller-mcp', 'mihomo-mcp', 'nodera-bot', 'ai-agent'],
                    payload: assistant_control.Check, _: None = Depends(require_token)) -> dict:
    if module != 'nodera-bot' and payload.bot_token is not None:
        raise HTTPException(422, 'Токен бота можно передать только для проверки NoderaBot')
    return assistant_control.runtime_request(sys.modules[__name__], '--check',
        {'module': module, 'actor': str(payload.telegram_id) if payload.telegram_id else 'panel',
         **({'bot_token': payload.bot_token} if module == 'nodera-bot' else {})})


@app.post('/api/assistant/chat')
def assistant_chat(payload: assistant_control.Chat, _: None = Depends(require_token)) -> dict:
    return assistant_control.chat_request(sys.modules[__name__], payload, assistant_privacy.panel_actor(payload.telegram_id))


@app.get('/api/assistant/queue')
def assistant_queue(request_id: str | None = None, telegram_id: int | None = None, _: None = Depends(require_token)) -> dict:
    import assistant_broker
    actor = assistant_privacy.panel_actor(telegram_id)
    return assistant_broker.broker.status(actor, request_id)


@app.post('/api/assistant/requests', status_code=202)
def assistant_submit(payload: assistant_control.Chat, _: None = Depends(require_token)) -> dict:
    import assistant_jobs
    assistant_privacy.panel_actor(payload.telegram_id)
    return assistant_jobs.submit(sys.modules[__name__], payload)


@app.get('/api/assistant/requests/{identity}')
def assistant_result(identity: str, telegram_id: int | None = None, _: None = Depends(require_token)) -> dict:
    import assistant_jobs
    return assistant_jobs.get(sys.modules[__name__], identity, assistant_privacy.panel_actor(telegram_id))


@app.delete('/api/assistant/requests/{identity}', dependencies=[Depends(require_token)])
def assistant_request_cancel(identity: str, telegram_id: int | None = None) -> dict:
    return assistant_jobs.cancel(sys.modules[__name__], identity, assistant_privacy.panel_actor(telegram_id))


@app.get('/api/assistant/requests/{identity}/trace')
def assistant_request_trace(identity: str, telegram_id: int | None = None, _: None = Depends(require_token)) -> dict:
    import assistant_trace
    actor = assistant_privacy.panel_actor(telegram_id)
    return assistant_trace.read(sys.modules[__name__], identity, actor)


@app.get('/api/assistant/requests/{identity}/stream')
def assistant_stream(identity: str, request: Request, telegram_id: int | None = None, _: None = Depends(require_token)):
    import assistant_jobs
    actor = assistant_privacy.panel_actor(telegram_id)
    assistant_jobs.get(sys.modules[__name__], identity, actor)
    return StreamingResponse(assistant_jobs.events(sys.modules[__name__], identity, actor, request),
                             media_type='text/event-stream', headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'})


@app.get('/api/assistant/context')
def assistant_context(telegram_id: int | None = None, _: None = Depends(require_token)) -> dict:
    import assistant_personalization as context
    api = sys.modules[__name__]
    return context.snapshot(api, assistant_control.read(api), assistant_privacy.panel_actor(telegram_id))


@app.post('/api/assistant/context')
def assistant_context_update(payload: assistant_personalization.MemoryAction, telegram_id: int | None = None, _: None = Depends(require_token)) -> dict:
    import assistant_personalization as context
    api = sys.modules[__name__]
    return context.update(api, assistant_control.read(api), assistant_privacy.panel_actor(telegram_id), payload)


def require_context_token(authorization: str | None = Header(default=None)):
    if not authorization:
        raise HTTPException(401, 'Нужен служебный токен ассистента', headers={'WWW-Authenticate': 'Bearer'})
    value = assistant_control.read(sys.modules[__name__])
    if not hmac.compare_digest(authorization, 'Bearer ' + value.get('control_token', '')):
        raise HTTPException(401, 'Неверный служебный токен ассистента', headers={'WWW-Authenticate': 'Bearer'})


@app.post('/api/assistant/context-tool', dependencies=[Depends(require_context_token)])
def assistant_context_tool(payload: assistant_personalization.MemoryAction, authorization: str | None = Header(default=None), actor: str = Header(default='', alias='X-MCP-Actor'), proof: str | None = Header(default=None, alias='X-Context-Permit')) -> dict:
    import assistant_personalization as context
    api = sys.modules[__name__]
    action = payload
    settings = context.authorize(api, authorization, actor, action, proof)
    return context.update(api, settings, actor, action)


@app.get('/api/assistant/conversations')
def assistant_conversations(telegram_id: int | None = None, _: None = Depends(require_token)) -> dict:
    return assistant_control.assistant_memory.listing(sys.modules[__name__], assistant_control.read(sys.modules[__name__]), assistant_privacy.panel_actor(telegram_id))


@app.get('/api/assistant/conversations/{identity}')
def assistant_conversation(identity: str, telegram_id: int | None = None, _: None = Depends(require_token)) -> dict:
    api = sys.modules[__name__]
    return assistant_control.assistant_memory.get(api, identity, assistant_privacy.panel_actor(telegram_id), settings=assistant_control.read(api))


@app.delete('/api/assistant/conversations/{identity}')
def assistant_conversation_delete(identity: str, telegram_id: int | None = None, _: None = Depends(require_token)) -> dict:
    return assistant_control.assistant_memory.remove(sys.modules[__name__], identity, assistant_privacy.panel_actor(telegram_id))


@app.post('/api/assistant/models')
def assistant_models(payload: assistant_control.Catalog, _: None = Depends(require_token)) -> dict:
    return assistant_control.model_catalog(sys.modules[__name__], payload)


def require_nodera_bot_transport(request: Request, authorization: str | None = Header(default=None),
                                 actor: str = Header(default='', alias='X-MCP-Actor')) -> dict:
    settings = assistant_control.authorize_bot_transport(sys.modules[__name__], authorization)
    if request.url.path != '/api/assistant/bot-contact':
        assistant_contacts.require_unblocked(sys.modules[__name__], settings, actor)
    return settings


@app.post('/api/assistant/bot-chat')
def nodera_chat(payload: assistant_control.Chat, settings: dict = Depends(require_nodera_bot_transport),
                actor: str = Header(default='', alias='X-MCP-Actor')) -> dict:
    assistant_control.require_bot_actor(settings, actor, chat=True)
    return assistant_control.chat_request(sys.modules[__name__], payload, actor, 'bot', settings=settings)


@app.post('/api/assistant/bot-requests', status_code=202)
def nodera_request_submit(payload: assistant_control.Chat, settings: dict = Depends(require_nodera_bot_transport),
                          actor: str = Header(default='', alias='X-MCP-Actor')) -> dict:
    assistant_control.require_bot_actor(settings, actor, chat=True)
    if not payload.request_id: raise HTTPException(422, 'Нужен ID сообщения')
    return assistant_jobs.submit(sys.modules[__name__], payload, actor=actor, channel='bot')


@app.get('/api/assistant/bot-requests/{identity}')
def nodera_request_get(identity: str, settings: dict = Depends(require_nodera_bot_transport),
                       actor: str = Header(default='', alias='X-MCP-Actor')) -> dict:
    assistant_control.require_bot_actor(settings, actor, chat=True)
    return assistant_jobs.get(sys.modules[__name__], identity, actor, channel='bot')


@app.get('/api/assistant/bot-queue')
def nodera_queue(request_id: str | None = None, settings: dict = Depends(require_nodera_bot_transport),
                 actor: str = Header(default='', alias='X-MCP-Actor')) -> dict:
    import assistant_broker
    assistant_control.require_bot_actor(settings, actor, chat=True)
    return assistant_broker.broker.status(actor, request_id)


@app.post('/api/assistant/bot-history/message')
def nodera_history_message(payload: assistant_bot_history.Message, settings: dict = Depends(require_nodera_bot_transport),
                           actor: str = Header(default='', alias='X-MCP-Actor'), bot: str = Header(default='', alias='X-Nodera-Bot')) -> dict:
    if not hmac.compare_digest(bot, assistant_bot_history.bot_key(settings)):
        raise HTTPException(403, 'Сообщение принадлежит другому боту')
    return assistant_bot_history.append(sys.modules[__name__], settings, actor, payload)


def require_nodera_history_reader(authorization: str | None = Header(default=None), actor: str = Header(default='', alias='X-MCP-Actor')) -> dict:
    return assistant_bot_history.authorize(sys.modules[__name__], authorization, actor)


def require_confirmation_requester(authorization: str | None = Header(default=None), actor: str = Header(default='', alias='X-MCP-Actor')) -> dict:
    return assistant_confirmations.authorize(sys.modules[__name__], authorization, actor)


@app.post('/api/assistant/confirmation-request')
def assistant_confirmation_request(payload: assistant_confirmations.Request, settings: dict = Depends(require_confirmation_requester),
                                   actor: str = Header(default='', alias='X-MCP-Actor')) -> dict:
    return assistant_confirmations.present(sys.modules[__name__], actor, payload)


@app.post('/api/assistant/bot-history/read')
def nodera_history_read(payload: assistant_bot_history.Read, settings: dict = Depends(require_nodera_history_reader),
                        actor: str = Header(default='', alias='X-MCP-Actor')) -> dict:
    api = sys.modules[__name__]
    return assistant_bot_history.read(api, settings, actor, payload)


@app.post('/api/assistant/bot-telegram')
def nodera_telegram_settings(payload: assistant_contacts.ProfileDialog, settings: dict = Depends(require_nodera_bot_transport),
                            actor: str = Header(default='', alias='X-MCP-Actor')) -> dict:
    import assistant_bot_telegram
    return assistant_bot_telegram.view(sys.modules[__name__], actor, '/telegram input ' + payload.text, payload.request_id)


@app.get('/telegram-mcp-setup')
def telegram_setup_page():
    return assistant_telegram_setup.page()


def require_telegram_setup_owner(init_data: str | None = Header(default=None, alias='X-Telegram-Init-Data')):
    actor = assistant_telegram_setup.authorize(sys.modules[__name__], init_data)
    return init_data, actor


@app.post('/api/assistant/telegram-setup')
def telegram_setup_save(payload: assistant_telegram_setup.Credentials, auth: tuple[str, str] = Depends(require_telegram_setup_owner)):
    init_data, actor = auth
    return assistant_telegram_setup.save(sys.modules[__name__], init_data, actor, payload)

@app.post('/api/assistant/bot-command')
def nodera_command(payload: assistant_commands.Command, settings: dict = Depends(require_nodera_bot_transport),
                   actor: str = Header(default='', alias='X-MCP-Actor')) -> dict:
    if (payload.command.strip().split() or [''])[0].split('@')[0].lower() == '/support':
        return assistant_support.dialog(sys.modules[__name__], settings, actor, payload.command, payload.request_id)
    import assistant_bot_views
    presentation = assistant_bot_views.view(sys.modules[__name__], actor, payload.command, payload.request_id)
    if presentation is not None: return presentation
    command = payload.command.strip().split(maxsplit=1)
    confirmation_command = bool(command and command[0].split('@')[0].lower() in ('/confirm', '/cancel', '/operation'))
    import assistant_roles
    model_command = bool(command and command[0].split('@')[0].lower() in ('/models', '/model'))
    if command and command[0].split('@')[0].lower() in ('/subscription', '/profile', '/profiles', '/devices', '/traffic', '/apps', '/connect'):
        assistant_roles.require(settings, actor, 'subscription_read')
    elif not confirmation_command:
        assistant_control.require_bot_actor(settings, actor, chat=model_command)
    elif not assistant_roles.effective(settings, actor):
        raise HTTPException(403, 'Доступ к подтверждению не выдан')
    return {'text': assistant_commands.execute(sys.modules[__name__], actor, payload.command)}


@app.post('/api/assistant/bot-contact')
def nodera_contact(payload: assistant_contacts.Contact, settings: dict = Depends(require_nodera_bot_transport),
                   actor: str = Header(default='', alias='X-MCP-Actor')) -> dict:
    return assistant_contacts.remember(sys.modules[__name__], settings, payload, actor)


@app.post('/api/assistant/bot-profile')
def nodera_profile_dialog(payload: assistant_contacts.ProfileDialog, settings: dict = Depends(require_nodera_bot_transport),
                          actor: str = Header(default='', alias='X-MCP-Actor')) -> dict:
    return assistant_contacts.profile_dialog(sys.modules[__name__], settings, actor, payload)


@app.get('/api/assistant/mihomo-profiles')
def assistant_mihomo_profiles(_: None = Depends(require_token)) -> dict:
    import assistant_mihomo
    data = assistant_mihomo.profiles(sys.modules[__name__])
    return {'items': [{key: item.get(key) for key in ('id', 'name')} for item in data['items']]}


@app.post('/api/assistant/bot-users/lookup')
def nodera_user_lookup(payload: assistant_contacts.Lookup, _: None = Depends(require_token)) -> dict:
    return assistant_contacts.lookup(sys.modules[__name__], payload.username)


@app.get('/api/assistant/bot-users')
def nodera_bot_users(_: None = Depends(require_token)) -> dict:
    return {'items': assistant_contacts.list_recent(sys.modules[__name__])}


# The authenticated panel is the installation owner. These routes are never
# registered as AI tools or granted by Telegram administrator permissions.
@app.get('/api/assistant/campaigns')
def campaign_list(_: None = Depends(require_token)) -> dict:
    return assistant_campaigns.overview(sys.modules[__name__])


@app.get('/api/assistant/support')
def support_list(status: str = Query(default='', pattern='^(|new|in_progress|resolved)$'),
                 search: str = Query(default='', max_length=120), offset: int = Query(default=0, ge=0, le=10000),
                 _: None = Depends(require_token)) -> dict:
    return assistant_support.overview(sys.modules[__name__], status, search, offset)


@app.patch('/api/assistant/support/{identity}')
def support_update(identity: str, payload: assistant_support.Update, _: None = Depends(require_token)) -> dict:
    return assistant_support.update(sys.modules[__name__], identity, payload)


@app.get('/api/assistant/support/{identity}')
def support_thread(identity: str, before: int = Query(default=0, ge=0), _: None = Depends(require_token)) -> dict:
    return assistant_support.thread(sys.modules[__name__], identity, before)


@app.post('/api/assistant/support/{identity}/reply')
def support_reply(identity: str, payload: assistant_support.Reply, _: None = Depends(require_token)) -> dict:
    return assistant_support.reply(sys.modules[__name__], identity, payload)


@app.get('/api/assistant/support/{identity}/messages/{message}')
def support_message(identity: str, message: str, _: None = Depends(require_token)) -> dict:
    return assistant_support.get_message(sys.modules[__name__], identity, message)


@app.post('/api/assistant/support/{identity}/messages/{message}/attachments/{index}')
def support_download(identity: str, message: str, index: int, _: None = Depends(require_token)) -> dict:
    import assistant_support_delivery
    return assistant_support_delivery.download(sys.modules[__name__], identity, message, index)


@app.post('/api/assistant/bot-support')
def support_input(payload: assistant_support.Input, settings: dict = Depends(require_nodera_bot_transport),
                  actor: str = Header(default='', alias='X-MCP-Actor')) -> dict:
    return assistant_support.dialog(sys.modules[__name__], settings, actor, payload.text, payload.request_id,
                                    [file.model_dump() for file in payload.attachments],payload.reply_to,payload.in_dialog,payload.ticket_hint)


@app.post('/api/assistant/campaigns')
def campaign_save(payload: assistant_campaigns.Draft, _: None = Depends(require_token)) -> dict:
    return assistant_campaigns.save(sys.modules[__name__], payload)


@app.get('/api/assistant/campaigns/{identity}')
def campaign_detail(identity: str, offset: int = Query(default=0, ge=0, le=100000), history_offset: int = Query(default=0, ge=0, le=100000), _: None = Depends(require_token)) -> dict:
    return assistant_campaigns.detail(sys.modules[__name__], identity, offset, history_offset)


@app.post('/api/assistant/campaigns/{identity}/preview')
def campaign_preview(identity: str, payload: assistant_campaigns.Revision, _: None = Depends(require_token)) -> dict:
    return assistant_campaigns.preview(sys.modules[__name__], identity, payload)


@app.post('/api/assistant/campaigns/{identity}/send')
def campaign_send(identity: str, payload: assistant_campaigns.Launch, _: None = Depends(require_token)) -> dict:
    return assistant_campaigns.launch(sys.modules[__name__], identity, payload)


@app.post('/api/assistant/campaigns/{identity}/close')
def campaign_close(identity: str, _: None = Depends(require_token)) -> dict:
    return assistant_campaigns.close(sys.modules[__name__], identity)


@app.post('/api/assistant/campaigns/{identity}/schedule')
def campaign_schedule(identity: str, payload: assistant_campaign_schedule.Configure, _: None = Depends(require_token)) -> dict:
    return assistant_campaign_schedule.configure(sys.modules[__name__], identity, payload)


@app.delete('/api/assistant/campaigns/{identity}/schedule')
def campaign_pause(identity: str, payload: assistant_campaigns.Revision, _: None = Depends(require_token)) -> dict:
    return assistant_campaign_schedule.pause(sys.modules[__name__], identity, payload)


@app.delete('/api/assistant/campaigns/{identity}')
def campaign_delete(identity: str, _: None = Depends(require_token)) -> dict:
    return assistant_campaigns.remove(sys.modules[__name__], identity)


@app.post('/api/assistant/bot-campaigns')
def campaign_event(payload: assistant_campaigns.Event, settings: dict = Depends(require_nodera_bot_transport),
                   actor: str = Header(default='', alias='X-MCP-Actor')) -> dict:
    return assistant_campaigns.receive(sys.modules[__name__], settings, actor, payload)


@app.get('/api/assistant/usage')
def nodera_usage(days: int = Query(default=30, ge=1, le=90), _: None = Depends(require_token)) -> dict:
    import assistant_usage
    return assistant_usage.report(sys.modules[__name__], days)


@app.patch('/api/assistant/bot-users/{identity}')
def nodera_user_edit(identity: int, payload: assistant_contacts.ProfileEdit, _: None = Depends(require_token)) -> dict:
    return assistant_contacts.edit_profile(sys.modules[__name__], identity, payload)


@app.delete('/api/assistant/bot-users/{identity}')
def nodera_user_delete(identity: int, _: None = Depends(require_token)) -> dict:
    return assistant_contacts.edit_profile(sys.modules[__name__], identity, delete=True)


def require_assistant_control(authorization: str | None = Header(default=None),
                              actor: str = Header(default='', alias='X-MCP-Actor'),
                              module: str | None = Header(default=None, alias='X-MCP-Module')) -> None:
    assistant_control.authorize_control(sys.modules[__name__], authorization, actor, module)


@app.post('/api/assistant/control-tool', dependencies=[Depends(require_assistant_control)])
def assistant_control_tool(payload: assistant_control.ToolCall,
                           actor: str = Header(default='', alias='X-MCP-Actor'),
                           module: str | None = Header(default=None, alias='X-MCP-Module'),
                           source_request_id: str | None = Header(default=None, alias='X-Nodera-Request-ID')) -> dict:
    assistant_control.require_tool_module(sys.modules[__name__], payload.name, module)
    if isinstance(source_request_id, str) and re.fullmatch(r'[a-f0-9]{32}', source_request_id):
        job = application_operation.read(assistant_jobs.path(sys.modules[__name__], source_request_id))
        if job.get('actor') == actor and job.get('cancel_requested'):
            raise HTTPException(409, 'Запрос ИИ остановлен; новые команды запрещены')
    token = assistant_commands.source_request.set(source_request_id)
    try:
        return assistant_control.control_tool(sys.modules[__name__], payload.name, payload.model_dump(exclude={'name'}, exclude_none=True), actor)
    finally:
        assistant_commands.source_request.reset(token)


@app.get('/api/assistant/pending-action')
def assistant_pending_action(telegram_id: int | None = Query(default=None, gt=0, le=2**52), all_actors: bool = False, _: None = Depends(require_token)) -> dict:
    api = sys.modules[__name__]
    settings = assistant_control.read(api)
    actor = assistant_privacy.panel_actor(telegram_id)
    actors = [actor]  # Panel administration does not include private client confirmations.
    pending = [item for identity in actors for item in assistant_commands.pending_actions(api, identity, settings=settings)]
    operations = [{'id': record['operation_id'], 'service': record['service'], 'action': record['action'], 'actor': identity,
                   'created_at': record.get('created_at', record.get('expires', 0) - 600)}
                  for identity in actors for _, record in assistant_commands.pending_records(api, identity)
                  if record.get('submitted') and record.get('created_at', record.get('expires', 0) - 600) > time.time() - 86400
                  and not (record.get('kind') == 'mihomo' and (record.get('completion_state') == 'saved' or record.get('completed_text') == 'Изменения Mihomo сохранены.'))]
    operations.sort(key=lambda row: row['created_at'], reverse=True)
    return {'pending_action': pending[-1] if pending else None, 'pending_actions': pending, 'operations': operations[:64]}


@app.get('/api/assistant/commands', dependencies=[Depends(require_token)])
def assistant_command_catalog(telegram_id: int | None = Query(default=None, gt=0, le=2**52)) -> dict:
    import assistant_chat_commands
    return {'items': assistant_chat_commands.catalog(sys.modules[__name__], assistant_privacy.panel_actor(telegram_id))}


@app.post('/api/assistant/commands', dependencies=[Depends(require_token)])
def assistant_chat_command(payload: 'assistant_chat_commands.Request') -> dict:
    assistant_privacy.panel_actor(payload.telegram_id)
    return assistant_chat_commands.execute(sys.modules[__name__], payload)



@app.post('/api/assistant/service-confirm')
def assistant_service_confirm(payload: assistant_control.ServiceConfirmation, _: None = Depends(require_token)) -> dict:
    api = sys.modules[__name__]
    actor = assistant_privacy.panel_actor(payload.telegram_id)
    value = assistant_control.read(api)
    record = assistant_control.operations.read(assistant_commands.pending_path(api, actor, code=payload.code))
    if not record:
        raise HTTPException(409, 'Это подтверждение не найдено или уже закрыто')
    module = 'mihomo-mcp' if record.get('kind') == 'mihomo' else 'telegram-mcp' if record.get('kind') == 'telegram' else 'vps-controller-mcp'
    scoped_token = assistant_control.mcp_transport_token(value['control_token'], module, actor)
    if payload.decision == 'confirm' and not (record.get('source') in ('bot', 'panel') and not record.get('kind')):
        assistant_control.authorize_control(api, 'Bearer ' + scoped_token, actor, module)
    text = assistant_commands.execute(api, actor, ('/confirm ' if payload.decision == 'confirm' else '/cancel ') + payload.code)
    operation = None
    if record.get('operation_id'):
        try: operation = get_application_operation(record['operation_id'], None)
        except HTTPException: pass
    from assistant_messages import styled_message
    return {'text': text, 'display_text': styled_message('/confirm' if payload.decision == 'confirm' else '/cancel', text), 'operation': operation}



def system_boot_time() -> datetime | None:
    try:
        value = next(line.split()[1] for line in Path("/proc/stat").read_text().splitlines() if line.startswith("btime "))
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    except (OSError, StopIteration, ValueError):
        return None


def run(*args: str, timeout: int = 8, check: bool = False) -> str:
    try:
        import operation_log
        with operation_log.command(DATA_DIR, args) as completed:
            result = subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)
            completed(result.returncode)
    except FileNotFoundError:
        if check:
            observability.tracing.failure('command_missing')
            raise HTTPException(status_code=409, detail=f"{args[0]} is not installed")
        return ""
    except subprocess.TimeoutExpired:
        if check:
            observability.tracing.failure('command_timeout')
            raise HTTPException(status_code=504, detail=f"{args[0]} timed out")
        return ""
    if check and result.returncode:
        observability.tracing.failure('command_failed')
        raise HTTPException(status_code=500, detail=result.stderr.strip() or f"{args[0]} failed")
    return result.stdout.strip()


def validate_caddy_config(timeout: int = 15) -> str:
    """Validate with Caddy's service identity and persistent storage paths."""
    return run(
        "runuser", "-u", "caddy", "--", "env",
        "HOME=/var/lib/caddy", "XDG_DATA_HOME=/var/lib/caddy/.local/share",
        "caddy", "validate", "--config", "/etc/caddy/Caddyfile", timeout=timeout, check=True,
    )


def command_succeeds(*args: str, timeout: int = 8) -> bool:
    try:
        return subprocess.run(
            args, capture_output=True, text=True, timeout=timeout, check=False
        ).returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False


def run_with_input(args: list[str], value: str) -> str:
    try:
        result = subprocess.run(args, input=value, capture_output=True, text=True, timeout=8, check=False)
    except FileNotFoundError:
        raise HTTPException(status_code=409, detail=f"{args[0]} is not installed")
    if result.returncode:
        raise HTTPException(status_code=500, detail=result.stderr.strip() or f"{args[0]} failed")
    return result.stdout.strip()


def cached_resource_availability(
    protocol: Literal["wg", "awg", "shadowsocks", "vless-reality-xhttp", "hysteria2", "tuic", "trojan", "openvpn", "ikev2"],
) -> dict:
    cached = resource_check_cache.get(protocol)
    return {key: value for key, value in (cached or {}).items() if not key.startswith("_")}


def check_resource_availability(
    protocol: Literal["wg", "awg", "shadowsocks", "vless-reality-xhttp", "hysteria2", "tuic", "trojan", "openvpn", "ikev2"],
) -> dict:
    cached = resource_check_cache.get(protocol)
    if not resource_check_lock.acquire(blocking=False):
        return cached_resource_availability(protocol)

    def check(target: tuple[str, str]) -> dict:
        name, url = target
        started = time.monotonic()
        try:
            result = subprocess.run(
                [
                    "curl", "--silent", "--show-error", "--location", "--output", "/dev/null",
                    "--write-out", "%{http_code}", "--connect-timeout", "2", "--max-time", "4", url,
                ],
                capture_output=True, text=True, timeout=5, check=False,
            )
            code = int(result.stdout.strip() or 0)
            available = result.returncode == 0 and 100 <= code < 500
        except (FileNotFoundError, subprocess.TimeoutExpired, ValueError):
            code = 0
            available = False
        return {
            "name": name,
            "available": available,
            "status_code": code or None,
            "latency_ms": round((time.monotonic() - started) * 1000),
        }

    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            items = list(pool.map(check, RESOURCE_TARGETS))
        result = {
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "items": items,
            "_cached_at": time.time(),
        }
        resource_check_cache[protocol] = result
        return {key: value for key, value in result.items() if not key.startswith("_")}
    finally:
        resource_check_lock.release()


def read_clients() -> list[dict]:
    if not CLIENTS_FILE.exists():
        return []
    try:
        return json.loads(CLIENTS_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return []


CHANNEL_MODE_PROTOCOLS = {"wg", "awg", "shadowsocks", "hysteria2", "tuic", "trojan", "openvpn", "ikev2"}
CHANNEL_MODE_LABELS = {"direct": "Прямой маршрут", "tls_relay": "TLS relay", "udp_relay": "UDP relay"}


def read_network_endpoint_settings() -> dict[str, object]:
    defaults = {"cdn_domain": VLESS_CDN_DOMAIN.strip().lower(), "tls_relay_domain": "", "udp_relay_domain": ""}
    try:
        stored = json.loads(NETWORK_ENDPOINTS_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        stored = {}
    if not isinstance(stored, dict):
        stored = {}
    result: dict[str, object] = {key: str(stored.get(key, default) or "").strip().lower() for key, default in defaults.items()}
    for key, list_key in (("cdn_domain", "cdn_domains"), ("tls_relay_domain", "tls_relay_domains"), ("udp_relay_domain", "udp_relay_domains")):
        raw = stored.get(list_key, [])
        values = raw if isinstance(raw, list) else []
        domains = list(dict.fromkeys(str(value or "").strip().lower() for value in values if str(value or "").strip()))
        primary = str(result[key])
        if primary and primary not in domains:
            domains.insert(0, primary)
        result[list_key] = domains[:32]
    return result


def write_network_endpoint_settings(settings: dict[str, object]) -> dict[str, object]:
    normalized = {key: str(settings.get(key, "") or "").strip().lower() for key in ("cdn_domain", "tls_relay_domain", "udp_relay_domain")}
    for key, list_key in (("cdn_domain", "cdn_domains"), ("tls_relay_domain", "tls_relay_domains"), ("udp_relay_domain", "udp_relay_domains")):
        raw = settings.get(list_key, [])
        values = raw if isinstance(raw, list) else []
        domains = list(dict.fromkeys(str(value or "").strip().lower() for value in values if str(value or "").strip()))
        if normalized[key] and normalized[key] not in domains:
            domains.insert(0, normalized[key])
        normalized[list_key] = domains[:32]
    try:
        previous = json.loads(NETWORK_ENDPOINTS_FILE.read_text(encoding="utf-8")) if NETWORK_ENDPOINTS_FILE.exists() else read_network_endpoint_settings()
        if not isinstance(previous, dict):
            raise ValueError("Invalid Network settings")
        normalized["route_registry"] = network_routes.synchronize(previous, normalized, network_consumers())
        application_operation.atomic_json(NETWORK_ENDPOINTS_FILE, normalized)
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="Не удалось сохранить реестр маршрутов; проверьте текущее состояние") from exc
    return {key: value for key, value in normalized.items() if key != "route_registry"}


def network_consumers() -> list[dict]:
    """References only: never copy credentials into the shared registry."""
    result = []
    path = DATA_DIR / "mihomo" / "profiles.json"
    profiles = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    if not isinstance(profiles, list):
        raise ValueError("Invalid Mihomo profiles")
    for profile in profiles:
        for connection in [*profile.get("connections", []), *profile.get("retiring_connections", [])]:
            direct_udp = connection.get('settings', {}).get('udp_domain')
            if direct_udp and not connection.get('settings', {}).get('relay_host_id') and connection.get('component') in relay_connections.UDP_COMPONENTS | {'transport-shadowsocks'}:
                result.append({"id": f"mihomo:{profile['id']}:{connection['id']}", "owner": "mihomo", "label": str(profile.get("name") or profile["id"]),
                               "kind": "udp_relay", "address": str(direct_udp).strip().lower(), "reference": "snapshot"})
            if connection.get("component") != "transport-reality":
                continue
            mode = connection.get("settings", {}).get("route_mode") or connection.get("credential", {}).get("route_mode") or "direct"
            for kind, key in (("cdn", "cdn_domain"), ("tls_relay", "tls_domain")):
                if (kind == "cdn" and mode not in {"cdn", "both"}) or (kind == "tls_relay" and mode != "tls"):
                    continue
                address = connection.get("settings", {}).get(key) or connection.get("credential", {}).get(key)
                if address:
                    result.append({"id": f"mihomo:{profile['id']}:{connection['id']}", "owner": "mihomo", "label": str(profile.get("name") or profile["id"]),
                                   "kind": kind, "address": str(address).strip().lower(), "reference": "snapshot"})
    return result


def read_route_registry() -> dict:
    try:
        stored = json.loads(NETWORK_ENDPOINTS_FILE.read_text(encoding="utf-8")) if NETWORK_ENDPOINTS_FILE.exists() else read_network_endpoint_settings()
        return network_routes.migrate(stored)
    except (OSError, ValueError, TypeError):
        raise HTTPException(status_code=503, detail="Реестр маршрутов недоступен") from None


def read_network_endpoint_retirements() -> list[dict[str, object]]:
    try:
        value = json.loads(NETWORK_ENDPOINT_RETIREMENTS_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        value = []
    return [item for item in value if isinstance(item, dict) and item.get("kind") and item.get("domain")] if isinstance(value, list) else []


def save_network_endpoint_retirements(value: list[dict[str, object]]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    temporary = NETWORK_ENDPOINT_RETIREMENTS_FILE.with_suffix(".tmp")
    temporary.write_text(json.dumps(value[-64:], ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(temporary, 0o600)
    temporary.replace(NETWORK_ENDPOINT_RETIREMENTS_FILE)


def forget_network_endpoint_retirement(kind: str, domain: str) -> None:
    normalized = domain.strip().lower()
    stored = read_network_endpoint_retirements()
    remaining = [
        item for item in stored
        if not (item.get("kind") == kind and str(item.get("domain", "")).strip().lower() == normalized)
    ]
    if len(remaining) != len(stored):
        save_network_endpoint_retirements(remaining)


def endpoint_connection_usages(kind: str, domain: str) -> list[str]:
    usages: list[str] = []
    domain = domain.strip().lower()
    try:
        profiles = json.loads((DATA_DIR / "mihomo" / "profiles.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        profiles = []
    if isinstance(profiles, list):
        for profile in profiles:
            if not isinstance(profile, dict):
                continue
            profile_name = str(profile.get("name") or profile.get("id") or "Mihomo")
            for connection in [*profile.get("connections", []), *profile.get("retiring_connections", [])]:
                if not isinstance(connection, dict) or connection.get("component") != "transport-reality":
                    continue
                settings = connection.get("settings") if isinstance(connection.get("settings"), dict) else {}
                credential = connection.get("credential") if isinstance(connection.get("credential"), dict) else {}
                route_domain = {"cdn": settings.get("cdn_domain", credential.get("cdn_domain", "")), "tls_relay": settings.get("tls_domain", credential.get("tls_domain", ""))}.get(kind, "")
                if route_domain and str(route_domain).strip().lower() == domain:
                    connection_name = str(connection.get("id") or connection.get("device_id") or "соединение")
                    usages.append(f"Mihomo «{profile_name}» / {connection_name}")
    return list(dict.fromkeys(usages))


def remember_network_endpoint_retirement(kind: str, domain: str) -> None:
    usages = endpoint_connection_usages(kind, domain)
    if not usages:
        return
    items = [item for item in read_network_endpoint_retirements() if not (item.get("kind") == kind and str(item.get("domain", "")).lower() == domain)]
    items.append({"kind": kind, "domain": domain, "usages": usages, "retired_at": datetime.now(timezone.utc).isoformat()})
    save_network_endpoint_retirements(items)


def read_protected_channel_modes() -> dict[str, str]:
    try:
        stored = json.loads(PROTECTED_CHANNELS_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        stored = {}
    if not isinstance(stored, dict):
        return {}
    return {str(protocol): str(mode) for protocol, mode in stored.items() if protocol in CHANNEL_MODE_PROTOCOLS and mode in CHANNEL_MODE_LABELS}


def channel_mode_for(protocol: str) -> str:
    return read_protected_channel_modes().get(protocol, "direct")


def supported_channel_modes(protocol: str) -> set[str]:
    modes = {"direct"}
    if protocol in {"shadowsocks", "trojan", "openvpn"}:
        modes.add("tls_relay")
    if protocol in {"wg", "awg", "shadowsocks", "hysteria2", "tuic", "openvpn", "ikev2"}:
        modes.add("udp_relay")
    return modes


def channel_mode_endpoint(protocol: str, fallback: str, requested_mode: str | None = None) -> tuple[str, str]:
    """Resolve an endpoint for one client, with legacy global fallback.

    ``requested_mode`` is supplied by new client creation.  The optional
    fallback keeps old API callers and already stored global preferences
    readable without making them affect newly created connections.
    """
    mode = requested_mode if requested_mode is not None else channel_mode_for(protocol)
    if mode not in supported_channel_modes(protocol):
        raise HTTPException(status_code=422, detail="Неизвестный режим защищённого канала")
    if mode == "direct":
        return fallback, mode
    settings = read_network_endpoint_settings()
    key = "tls_relay" if mode == "tls_relay" else "udp_relay"
    primary = str(settings.get(f"{key}_domain", "") or "")
    values = settings.get(f"{key}_domains", [])
    domains = list(dict.fromkeys([primary, *(values if isinstance(values, list) else [])]))
    kind = "tls_relay" if key == "tls_relay" else "udp_relay"
    domain = next((value for value in domains if value and network_route_admission(protocol, kind, str(value))), "")
    if not domain:
        raise HTTPException(status_code=409, detail=f"Для режима {CHANNEL_MODE_LABELS[mode]} сначала настройте соответствующий домен на странице «Сеть»")
    return domain, mode


def save_channel_mode(protocol: str, mode: str) -> None:
    if protocol not in CHANNEL_MODE_PROTOCOLS:
        raise HTTPException(status_code=422, detail="Защищённый маршрут недоступен для этого протокола")
    if mode not in supported_channel_modes(protocol):
        raise HTTPException(status_code=422, detail="Неизвестный режим защищённого канала")
    if mode != "direct":
        endpoint_key = "tls_relay_domain" if mode == "tls_relay" else "udp_relay_domain"
        settings = read_network_endpoint_settings()
        primary = str(settings.get(endpoint_key, "") or "")
        values = settings.get(endpoint_key.replace("_domain", "_domains"), [])
        domains = [primary, *(values if isinstance(values, list) else [])]
        kind = "tls_relay" if mode == "tls_relay" else "udp_relay"
        if not any(value and network_route_admission(protocol, kind, str(value)) for value in domains):
            raise HTTPException(status_code=409, detail="Сначала настройте домен relay на странице «Сеть»")
    modes = read_protected_channel_modes()
    modes[protocol] = mode
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    temporary = PROTECTED_CHANNELS_FILE.with_suffix(".tmp")
    temporary.write_text(json.dumps(modes, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(temporary, 0o600)
    temporary.replace(PROTECTED_CHANNELS_FILE)


def configured_panel_channels() -> list[str]:
    """Return protocols that can carry a request to the internal panel host."""
    return subscription_access.labels(DATA_DIR)


def internal_panel_url() -> str:
    return f"http://{INTERNAL_PANEL_HOST}"


def external_panel_url() -> str:
    if PUBLIC_DOMAIN:
        return f"https://{PUBLIC_DOMAIN}"
    return f"http://{PUBLIC_IP_ENDPOINT or PUBLIC_ENDPOINT}:{os.getenv('HTTP_PORT', '80')}"


def write_clients(items: list[dict]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CLIENTS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(CLIENTS_FILE)


def interface_dump(protocol: Literal["wg", "awg"], include_quality: bool = True) -> list[dict]:
    command = "wg" if protocol == "wg" else "awg"
    interface = WG_INTERFACE if protocol == "wg" else AWG_INTERFACE
    output = run(command, "show", interface, "dump")
    rows = output.splitlines()
    if len(rows) < 2:
        return []
    clients = read_clients()
    by_key = {item["public_key"]: item for item in clients if item["protocol"] == protocol}
    now = int(time.time())
    peers = []
    for row in rows[1:]:
        columns = row.split("\t")
        if len(columns) < 8:
            continue
        key, _, endpoint, allowed, handshake, rx, tx, keepalive = columns[:8]
        meta = by_key.get(key, {})
        peers.append({
                "id": meta.get("id", key[:12]),
                "name": meta.get("name", f"Клиент {key[:8]}"),
                "protocol": protocol,
                "public_key": key,
                "endpoint": endpoint or None,
                "address": allowed.split(",")[0],
                "handshake_age_s": now - int(handshake) if int(handshake) else None,
                "rx_bytes": int(rx),
                "tx_bytes": int(tx),
                "keepalive": 0 if keepalive == "off" else int(keepalive),
                "enabled": True,
        })
    online_peers = [peer for peer in peers if peer["handshake_age_s"] is not None and peer["handshake_age_s"] < 180]
    if include_quality and online_peers:
        with ThreadPoolExecutor(max_workers=min(6, len(online_peers))) as pool:
            qualities = dict(pool.map(lambda peer: (peer["id"], client_connection_quality(peer)), online_peers))
        for peer in online_peers:
            peer.update(qualities[peer["id"]])
    for peer in peers:
        if include_quality and peer not in online_peers:
            peer.update({"quality": "offline", "latency_ms": None, "jitter_ms": None, "packet_loss_percent": None, "latency_source": "server_icmp_tunnel_ip", "quality_reason": "Нет активного handshake"})
    return peers


def recent_xray_activity() -> dict[str, int]:
    """Return seconds since the latest authenticated request for each Xray user."""
    output = run(
        "journalctl", "-u", "vps-control-vless-reality-xhttp.service", "--since", "24 hours ago",
        "--no-pager", "-o", "short-unix", "-n", "2000", timeout=4,
    )
    now = time.time()
    activity: dict[str, int] = {}
    for line in output.splitlines():
        match = re.search(r"^(\d+(?:\.\d+)?)\s+.*\bemail:\s*([^\s]+)", line)
        if match:
            activity[match.group(2)] = max(0, int(now - float(match.group(1))))
    return activity


def stream_sample(key: str, rx: int, tx: int, fallback_age: int | None = None) -> tuple[int | None, float, float]:
    now = time.time()
    previous = stream_stats_cache.get(key)
    # Journal activity is only a bootstrap value.  Do not re-apply it on every
    # poll: an old accepted request (or a long-lived idle socket) must not keep
    # the connection permanently online.  Once sampled, only byte deltas move
    # last_activity forward.
    last_activity = (
        (previous or {}).get("last_activity", 0)
        if previous
        else (now - fallback_age if fallback_age is not None else 0)
    )
    rx_bps = tx_bps = 0.0
    if previous:
        elapsed = max(now - previous["sampled_at"], 0.1)
        rx_delta = max(0, rx - previous["rx"])
        tx_delta = max(0, tx - previous["tx"])
        rx_bps, tx_bps = rx_delta / elapsed, tx_delta / elapsed
        if rx_delta or tx_delta:
            last_activity = now
    stream_stats_cache[key] = {
        "rx": rx, "tx": tx, "sampled_at": now, "last_activity": last_activity,
        "rx_bps": rx_bps, "tx_bps": tx_bps,
    }
    return (int(now - last_activity) if last_activity else None), round(rx_bps, 2), round(tx_bps, 2)


def xray_user_stats(email: str, journal_age: int | None = None) -> tuple[int, int, int | None, float, float]:
    server = port_allocation.read_json(VLESS_CONFIG).get("api", {}).get("listen", "127.0.0.1:10085")
    output = run(XRAY_BIN, "api", "statsquery", f"-server={server}", "-pattern", f"user>>>{email}>>>traffic>>>", timeout=3)
    uplink = downlink = 0
    try:
        payload = json.loads(output)
        for item in payload.get("stat", []):
            name = str(item.get("name", ""))
            value = int(item.get("value", 0))
            if name.endswith(">>>uplink"):
                uplink = value
            elif name.endswith(">>>downlink"):
                downlink = value
    except (TypeError, ValueError, json.JSONDecodeError):
        # Older Xray builds returned human-readable lines instead of JSON.
        for line in output.splitlines():
            match = re.search(r"(?:uplink|downlink):\s*(\d+)", line)
            if match:
                if "uplink" in line:
                    uplink = int(match.group(1))
                else:
                    downlink = int(match.group(1))
    age, rx_bps, tx_bps = stream_sample(f"vrx:{email}", uplink, downlink, journal_age)
    return uplink, downlink, age, rx_bps, tx_bps


def service_bytes(unit: str) -> tuple[int, int]:
    def value(name: str) -> int:
        try:
            return int(run("systemctl", "show", unit, "--property=" + name, "--value") or 0)
        except ValueError:
            return 0
    return value("IPIngressBytes"), value("IPEgressBytes")


def shadowsocks_connection_details(port: int) -> tuple[int, list[str]]:
    output = run("ss", "-Htn", "state", "established", f"( sport = :{port} )")
    sources: set[str] = set()
    count = 0
    for line in output.splitlines():
        columns = line.split()
        if len(columns) < 4:
            continue
        count += 1
        source = columns[3].rsplit(":", 1)[0]
        sources.add(source.strip("[]"))
    return count, sorted(sources)


def shadowsocks_connections(port: int) -> int:
    return shadowsocks_connection_details(port)[0]


def hysteria2_stats() -> tuple[dict[str, dict], dict[str, int]]:
    def request(path: str) -> dict:
        try:
            port = int(port_allocation.read_json(HYSTERIA2_SETTINGS).get("stats_port", 18082))
            call = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers={"Authorization": "vps-control-local"})
            with urllib.request.urlopen(call, timeout=2) as response:
                value = json.loads(response.read(1024 * 1024))
                return value if isinstance(value, dict) else {}
        except (OSError, ValueError, json.JSONDecodeError):
            return {}
    return request("/traffic"), request("/online")


def openvpn_stats() -> dict[str, dict[str, int | str]]:
    """Read OpenVPN status-version 3 without coupling client lifecycle to management TCP."""
    result: dict[str, dict[str, int | str]] = {}
    try:
        with OPENVPN_STATUS.open(encoding="utf-8", errors="replace", newline="") as handle:
            for row in csv.reader(handle):
                if len(row) < 7 or row[0] != "CLIENT_LIST":
                    continue
                result[row[1]] = {
                    "remote": row[2], "virtual": row[3],
                    "rx": int(row[5] or 0), "tx": int(row[6] or 0),
                }
    except (OSError, ValueError, csv.Error):
        return {}
    return result


def run_easyrsa(*args: str) -> subprocess.CompletedProcess[str]:
    executable = OPENVPN_DIR / "easy-rsa" / "easyrsa"
    env = {**os.environ, "EASYRSA_BATCH": "1", "EASYRSA_PKI": str(OPENVPN_PKI)}
    return subprocess.run(
        [str(executable), *args], cwd=executable.parent, env=env,
        capture_output=True, text=True, timeout=120, check=False,
    )


def revoke_openvpn_certificate(common_name: str) -> None:
    revoked = run_easyrsa("revoke", common_name)
    # EasyRSA reports an already-revoked/missing certificate as a failure. A
    # missing issued certificate is already the desired idempotent state.
    if revoked.returncode and (OPENVPN_PKI / "issued" / f"{common_name}.crt").exists():
        raise RuntimeError(revoked.stderr.strip() or "Unable to revoke OpenVPN certificate")
    generated = run_easyrsa("gen-crl")
    if generated.returncode:
        raise RuntimeError(generated.stderr.strip() or "Unable to update OpenVPN CRL")
    temporary = OPENVPN_DIR / ".crl.pem.tmp"
    temporary.write_bytes((OPENVPN_PKI / "crl.pem").read_bytes())
    os.chmod(temporary, 0o644)
    temporary.replace(OPENVPN_DIR / "crl.pem")


def render_ikev2_users(users: dict[str, str]) -> str:
    lines = ["secrets {"]
    for username, password in sorted(users.items()):
        if not re.fullmatch(r"[a-f0-9]{16}", username):
            raise ValueError("Invalid IKEv2 username")
        lines.extend([f"  eap-{username} {{", f"    id = {username}", f"    secret = {json.dumps(password)}", "  }"])
    lines.append("}")
    return "\n".join(lines) + "\n"


def reload_ikev2() -> None:
    result = subprocess.run(
        ["swanctl", "--load-all", "--file", str(IKEV2_CONFIG), "--noprompt"],
        capture_output=True, text=True, timeout=30, check=False,
    )
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "strongSwan rejected IKEv2 configuration")


def ikev2_sas() -> str:
    try:
        result = subprocess.run(["swanctl", "--list-sas"], capture_output=True, text=True, timeout=5, check=False)
        return result.stdout if result.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def stream_proxy_dump() -> list[dict]:
    peers = []
    xray_activity = recent_xray_activity()
    hysteria_traffic, hysteria_online = hysteria2_stats()
    openvpn_traffic = openvpn_stats()
    for item in read_clients():
        protocol = item.get("protocol")
        if protocol == "shadowsocks":
            unit = f'vps-control-shadowsocks@{item.get("id", "")}.service'
            active = run("systemctl", "is-active", unit) == "active"
            address = f'{PUBLIC_IP_ENDPOINT or PUBLIC_ENDPOINT}:{item.get("port", "—")}'
        elif protocol == "vless-reality-xhttp":
            active = run("systemctl", "is-active", "vps-control-vless-reality-xhttp.service") == "active"
            address = f"{next((value for value in item.get('route_endpoints', {}).values() if value), '')}:443" if item.get('xray_protocol') in {'vmess', 'trojan'} else f'{PUBLIC_IP_ENDPOINT or PUBLIC_ENDPOINT}:{item.get("port", 8443)}'
            email = f'{item.get("id", "")}@312.net'
            rx_bytes, tx_bytes, handshake_age, rx_bps, tx_bps = xray_user_stats(email, xray_activity.get(email))
            active_connections = 1 if handshake_age is not None and handshake_age < STREAM_ACTIVITY_WINDOW_S else 0
        elif protocol == "hysteria2":
            active = run("systemctl", "is-active", "vps-control-hysteria2.service") == "active"
            address = f'{item.get("domain") or PUBLIC_IP_ENDPOINT or PUBLIC_ENDPOINT}:{item.get("port", 8443)}'
            counters = hysteria_traffic.get(str(item.get("id", "")), {})
            rx_bytes, tx_bytes = int(counters.get("rx", 0) or 0), int(counters.get("tx", 0) or 0)
            active_connections = int(hysteria_online.get(str(item.get("id", "")), 0) or 0)
            handshake_age, rx_bps, tx_bps = stream_sample(f'hy2:{item.get("id", "")}', rx_bytes, tx_bytes)
            if not active_connections:
                handshake_age = None
        elif protocol in {"tuic", "trojan"}:
            active = run("systemctl", "is-active", f"vps-control-{protocol}.service") == "active"
            address = f'{PUBLIC_IP_ENDPOINT or PUBLIC_ENDPOINT}:{item.get("port", 8444 if protocol == "tuic" else 8445)}'
            rx_bytes = tx_bytes = active_connections = 0
            handshake_age = rx_bps = tx_bps = None
        elif protocol == "openvpn":
            active = run("systemctl", "is-active", "vps-control-openvpn.service") == "active"
            address = f'{PUBLIC_IP_ENDPOINT or PUBLIC_ENDPOINT}:{item.get("port", 1194)}'
            counters = openvpn_traffic.get(str(item.get("id", "")), {})
            rx_bytes, tx_bytes = int(counters.get("rx", 0)), int(counters.get("tx", 0))
            active_connections = 1 if counters else 0
            handshake_age, rx_bps, tx_bps = stream_sample(f'openvpn:{item.get("id", "")}', rx_bytes, tx_bytes)
            if not active_connections:
                handshake_age = None
        elif protocol == "ikev2":
            active = run("systemctl", "is-active", "vps-control-ikev2.service") == "active"
            address = str(item.get("endpoint") or PUBLIC_DOMAIN_ENDPOINT or PUBLIC_IP_ENDPOINT or PUBLIC_ENDPOINT)
            sas = ikev2_sas()
            active_connections = 1 if str(item.get("id", "")) in sas else 0
            rx_bytes = tx_bytes = 0
            handshake_age = rx_bps = tx_bps = None
        else:
            continue
        if protocol == "shadowsocks":
            rx_bytes, tx_bytes = service_bytes(unit)
            active_connections, active_sources = shadowsocks_connection_details(int(item.get("port", 0)))
            handshake_age, rx_bps, tx_bps = stream_sample(f'ss:{item.get("id", "")}', rx_bytes, tx_bytes)
            if not active_connections:
                handshake_age = None
        # For Shadowsocks, raw byte deltas also include unauthenticated scans.
        # Only an established TCP socket proves a live client. Xray activity is
        # authenticated and can safely use the recent-activity window.
        online = active and (
            active_connections > 0 if protocol in {"openvpn", "ikev2"} else
            active_connections > 0 and handshake_age is not None and handshake_age < STREAM_ACTIVITY_WINDOW_S
            if protocol == "shadowsocks" else
            handshake_age is not None and handshake_age < STREAM_ACTIVITY_WINDOW_S
        )
        peers.append({
            "id": item.get("id", ""), "name": item.get("name", "Подключение"), "protocol": protocol,
            **({'xray_protocol':item['xray_protocol']} if item.get('xray_protocol') in {'vmess', 'trojan'} else {}),
            "public_key": item.get("public_key", item.get("id", "")), "endpoint": address, "address": address,
            "handshake_age_s": handshake_age, "rx_bytes": rx_bytes, "tx_bytes": tx_bytes, "enabled": True,
            "rx_bps": rx_bps, "tx_bps": tx_bps, "active_connections": active_connections,
            "active_sources": active_sources if protocol == "shadowsocks" else [],
            "quality": "stable" if online else "offline", "latency_ms": None, "jitter_ms": None, "packet_loss_percent": None, "latency_source": "not_supported",
            "quality_reason": (f"Активных соединений: {active_connections}" if online else "Нет недавней активности") if active else "Служба подключения остановлена",
        })
    return peers


def all_client_dump(include_quality: bool = True) -> list[dict]:
    items = interface_dump("wg", include_quality) + interface_dump("awg", include_quality) + stream_proxy_dump()
    try:
        registry = read_route_registry()
        for item in items:
            item["route_state"] = network_routes.consumer_state(registry, f"direct:{item['id']}")
    except HTTPException:
        for item in items:
            item["route_state"] = {"state": "unknown", "reason": "Реестр маршрутов недоступен", "addresses": [], "bindings": []}
    saved = {item['id']: item for item in read_clients()}
    for item in items:
        item['route_state'] = relay_connections.consumer_state(relay_control(), saved.get(item['id'], {}).get('settings', {}), item['route_state'])
    return items


def client_connection_quality(peer: dict) -> dict:
    cache_key = f'{peer["protocol"]}:{peer["id"]}'
    cached = client_quality_cache.get(cache_key)
    if cached and time.time() - cached["_cached_at"] < 30:
        return {key: value for key, value in cached.items() if key != "_cached_at"}
    address = str(peer.get("address", "")).split("/")[0]
    output = run("ping", "-n", "-q", "-c", "5", "-i", "0.2", "-W", "1", address)
    loss_match = re.search(r"(\d+(?:\.\d+)?)%\s+packet loss", output)
    latency_match = re.search(r"=\s*[\d.]+/([\d.]+)/[\d.]+/([\d.]+)", output)
    loss = float(loss_match.group(1)) if loss_match else None
    latency = round(float(latency_match.group(1)), 1) if latency_match else None
    jitter = round(float(latency_match.group(2)), 1) if latency_match else None
    if latency is None:
        # A fresh WireGuard handshake proves the tunnel is active. Some clients
        # reject ICMP completely, which must not be reported as packet loss.
        loss = None
    if (loss is not None and loss >= 20) or (latency is not None and latency >= 500) or (jitter is not None and jitter >= 80):
        quality, reason = "error", "Существенные потери или критическая задержка"
    elif (loss is not None and loss > 0) or (latency is not None and latency >= 150) or (jitter is not None and jitter >= 30):
        quality, reason = "warning", "Небольшие потери или высокая задержка"
    elif latency is not None:
        quality, reason = "stable", "Соединение стабильно"
    else:
        quality, reason = "stable", "Туннель активен · ICMP недоступен"
    result = {
        "quality": quality, "latency_ms": latency, "jitter_ms": jitter, "packet_loss_percent": loss,
        "latency_source": "server_icmp_tunnel_ip", "sample_size": 5,
        "quality_reason": reason, "_cached_at": time.time(),
    }
    client_quality_cache[cache_key] = result
    return {key: value for key, value in result.items() if key != "_cached_at"}


def protocol_history(protocol: Literal["wg", "awg"], period_hours: int = 24) -> dict:
    path = MONITOR_DIR / f"{protocol}.csv"
    cutoff = int(time.time()) - period_hours * 3600
    rows: list[dict] = []
    if path.exists():
        try:
            with path.open(encoding="utf-8", newline="") as source:
                rows = [row for row in csv.DictReader(source) if int(row.get("epoch", 0)) >= cutoff]
        except (OSError, ValueError):
            rows = []
    if not rows:
        return {
            "period_hours": period_hours, "samples": 0, "availability_percent": None,
            "monitoring_gaps": 0, "service_interruptions": 0, "inactive_connection_periods": 0,
            "external_loss_percent": None, "latency_avg_ms": None, "latency_max_ms": None, "jitter_avg_ms": None,
            "interface_errors": 0, "interface_dropped": 0, "uplink_errors": 0, "uplink_dropped": 0,
            "conntrack_peak_percent": None,
            "received_bytes": 0, "transmitted_bytes": 0, "average_rx_bps": 0,
            "average_tx_bps": 0, "peak_rx_bps": 0, "peak_tx_bps": 0, "events": [],
        }

    # Installation samples describe setup time, not service downtime. Start the
    # availability window with the first observed active sample.
    first_active = next((index for index, row in enumerate(rows) if row.get("service_active") == "1"), None)
    if first_active is None:
        return {
            "period_hours": period_hours, "samples": 0, "availability_percent": None,
            "monitoring_gaps": 0, "service_interruptions": 0, "inactive_connection_periods": 0,
            "external_loss_percent": None, "latency_avg_ms": None, "latency_max_ms": None, "jitter_avg_ms": None,
            "interface_errors": 0, "interface_dropped": 0, "uplink_errors": 0, "uplink_dropped": 0,
            "conntrack_peak_percent": None,
            "received_bytes": 0, "transmitted_bytes": 0, "average_rx_bps": 0,
            "average_tx_bps": 0, "peak_rx_bps": 0, "peak_tx_bps": 0, "events": [],
        }
    rows = rows[first_active:]

    def number(row: dict, key: str, default: float = 0) -> float:
        try:
            return float(row.get(key, default))
        except (TypeError, ValueError):
            return default

    active_samples = sum(1 for row in rows if number(row, "service_active") == 1)
    service_interruptions = 0
    inactive_periods = 0
    monitoring_gaps = 0
    received = transmitted = peak_rx = peak_tx = 0.0
    latencies: list[float] = []
    jitters: list[float] = []
    loss_samples: list[float] = []
    conntrack_peak_percent = 0.0
    events: list[dict] = []
    previous = None
    for row in rows:
        for prefix in ("ping_1_1_1", "ping_8_8_8_8"):
            value = number(row, f"{prefix}_ms", -1)
            if value >= 0:
                latencies.append(value)
            jitter = number(row, f"{prefix}_jitter", -1)
            if jitter >= 0:
                jitters.append(jitter)
            explicit_loss = row.get(f"{prefix}_loss")
            if explicit_loss not in (None, ""):
                loss_samples.append(max(0, min(100, number(row, f"{prefix}_loss"))))
            elif value < 0:
                loss_samples.append(100)
            else:
                loss_samples.append(0)
        conntrack_max = number(row, "conntrack_max")
        if conntrack_max > 0:
            conntrack_peak_percent = max(
                conntrack_peak_percent, number(row, "conntrack_count") / conntrack_max * 100
            )
        if previous:
            elapsed = number(row, "epoch") - number(previous, "epoch")
            if elapsed > 150:
                monitoring_gaps += 1
                events.append({"at": row.get("timestamp"), "type": "monitor_gap", "seconds": int(elapsed)})
            if number(previous, "service_active") == 1 and number(row, "service_active") == 0:
                service_interruptions += 1
                events.append({"at": row.get("timestamp"), "type": "service_down"})
            if number(previous, "online_peers") > 0 and number(row, "online_peers") == 0:
                inactive_periods += 1
                events.append({"at": row.get("timestamp"), "type": "peers_offline"})
            if 0 < elapsed <= 150:
                rx_delta = max(0, number(row, "rx_bytes") - number(previous, "rx_bytes"))
                tx_delta = max(0, number(row, "tx_bytes") - number(previous, "tx_bytes"))
                received += rx_delta
                transmitted += tx_delta
                peak_rx = max(peak_rx, rx_delta / elapsed)
                peak_tx = max(peak_tx, tx_delta / elapsed)
        previous = row
    elapsed_total = max(1, number(rows[-1], "epoch") - number(rows[0], "epoch"))
    return {
        "period_hours": period_hours,
        "samples": len(rows),
        "availability_percent": round(active_samples / len(rows) * 100, 2),
        "monitoring_gaps": monitoring_gaps,
        "service_interruptions": service_interruptions,
        "inactive_connection_periods": inactive_periods,
        "external_loss_percent": round(sum(loss_samples) / len(loss_samples), 2) if loss_samples else None,
        "latency_avg_ms": round(sum(latencies) / len(latencies), 2) if latencies else None,
        "latency_max_ms": round(max(latencies), 2) if latencies else None,
        "jitter_avg_ms": round(sum(jitters) / len(jitters), 2) if jitters else None,
        "interface_errors": int(
            max(0, number(rows[-1], "rx_errors") - number(rows[0], "rx_errors"))
            + max(0, number(rows[-1], "tx_errors") - number(rows[0], "tx_errors"))
        ),
        "interface_dropped": int(
            max(0, number(rows[-1], "rx_dropped") - number(rows[0], "rx_dropped"))
            + max(0, number(rows[-1], "tx_dropped") - number(rows[0], "tx_dropped"))
        ),
        "uplink_errors": int(
            max(0, number(rows[-1], "uplink_rx_errors") - number(rows[0], "uplink_rx_errors"))
            + max(0, number(rows[-1], "uplink_tx_errors") - number(rows[0], "uplink_tx_errors"))
        ),
        "uplink_dropped": int(
            max(0, number(rows[-1], "uplink_rx_dropped") - number(rows[0], "uplink_rx_dropped"))
            + max(0, number(rows[-1], "uplink_tx_dropped") - number(rows[0], "uplink_tx_dropped"))
        ),
        "conntrack_peak_percent": round(conntrack_peak_percent, 2) if conntrack_peak_percent else None,
        "received_bytes": int(received),
        "transmitted_bytes": int(transmitted),
        "average_rx_bps": round(received / elapsed_total, 2),
        "average_tx_bps": round(transmitted / elapsed_total, 2),
        "peak_rx_bps": round(peak_rx, 2),
        "peak_tx_bps": round(peak_tx, 2),
        "events": events[-12:][::-1],
    }


def read_kernel_number(path: str) -> int:
    try:
        return int(Path(path).read_text().strip())
    except (OSError, ValueError):
        return 0


def network_diagnostics(protocol: Literal["wg", "awg"], history: dict, force: bool = False) -> dict:
    cached = network_diagnostic_cache.get(protocol)
    if cached and not force and time.time() - cached["_cached_at"] < 45:
        return {key: value for key, value in cached.items() if key != "_cached_at"}
    if not network_diagnostic_lock.acquire(blocking=False):
        return {
            key: value for key, value in (cached or {
                "checked_at": None, "status": "pending", "score": None, "checks": [], "findings": [],
            }).items() if key != "_cached_at"
        }
    try:
        interface = WG_INTERFACE if protocol == "wg" else AWG_INTERFACE
        port = WG_PORT if protocol == "wg" else AWG_PORT
        actual_port = run("wg" if protocol == "wg" else "awg", "show", interface, "listen-port")
        if actual_port.isdigit() and 0 < int(actual_port) < 65536:
            port = int(actual_port)
        route_rows: list[dict] = []
        try:
            route_rows = json.loads(run("ip", "-j", "-4", "route", "show", "default") or "[]")
        except json.JSONDecodeError:
            pass
        route = route_rows[0] if route_rows else {}
        uplink = str(route.get("dev", ""))
        gateway = str(route.get("gateway", ""))

        def link_stat(device: str, name: str) -> int:
            return read_kernel_number(f"/sys/class/net/{device}/statistics/{name}") if device else 0

        tunnel_mtu = 0
        uplink_mtu = 0
        try:
            links = json.loads(run("ip", "-j", "link", "show", "dev", interface) or "[]")
            tunnel_mtu = int(links[0].get("mtu", 0)) if links else 0
            uplinks = json.loads(run("ip", "-j", "link", "show", "dev", uplink) or "[]") if uplink else []
            uplink_mtu = int(uplinks[0].get("mtu", 0)) if uplinks else 0
        except (json.JSONDecodeError, ValueError):
            pass

        ping_output = run("ping", "-n", "-q", "-c", "5", "-i", "0.2", "-W", "1", "1.1.1.1", timeout=8)
        loss_match = re.search(r"(\d+(?:\.\d+)?)%\s+packet loss", ping_output)
        rtt_match = re.search(r"=\s*[\d.]+/([\d.]+)/[\d.]+/([\d.]+)", ping_output)
        live_loss = float(loss_match.group(1)) if loss_match else 100.0
        live_latency = round(float(rtt_match.group(1)), 2) if rtt_match else None
        live_jitter = round(float(rtt_match.group(2)), 2) if rtt_match else None

        dns_started = time.monotonic()
        dns_ok = command_succeeds("getent", "ahostsv4", "github.com", timeout=4)
        dns_ms = round((time.monotonic() - dns_started) * 1000)
        https_output = run(
            "curl", "--silent", "--show-error", "--output", "/dev/null",
            "--write-out", "%{http_code} %{time_connect} %{time_total}",
            "--connect-timeout", "3", "--max-time", "8", "https://www.google.com/generate_204",
            timeout=9,
        )
        https_parts = https_output.split()
        https_code = int(https_parts[0]) if https_parts and https_parts[0].isdigit() else 0
        https_connect_ms = round(float(https_parts[1]) * 1000) if len(https_parts) > 1 else None
        https_total_ms = round(float(https_parts[2]) * 1000) if len(https_parts) > 2 else None
        https_ok = 200 <= https_code < 400

        listener_output = run("ss", "-H", "-lun")
        udp_listening = any(
            re.search(rf"(?:^|[:.]){port}(?:\s|$)", line) for line in listener_output.splitlines()
        )
        unit = f"{'wg-quick' if protocol == 'wg' else 'awg-quick'}@{interface}.service"
        protocol_service_active = run("systemctl", "is-active", unit) == "active"
        forwarding = read_kernel_number("/proc/sys/net/ipv4/ip_forward") == 1
        conntrack_count = read_kernel_number("/proc/sys/net/netfilter/nf_conntrack_count")
        conntrack_max = read_kernel_number("/proc/sys/net/netfilter/nf_conntrack_max")
        conntrack_percent = round(conntrack_count / conntrack_max * 100, 1) if conntrack_max else None
        cpu_count = max(1, os.cpu_count() or 1)
        load1 = os.getloadavg()[0]
        load_percent = round(load1 / cpu_count * 100, 1)
        memory_total, memory_available = memory_info()
        memory_used_percent = round((memory_total - memory_available) / memory_total * 100, 1) if memory_total else None
        failed_units = len([line for line in run("systemctl", "--failed", "--no-legend", "--plain").splitlines() if line.strip()])

        safe_payload = max(1200, min(1472, (uplink_mtu or 1500) - 28))
        pmtu_ok = command_succeeds(
            "ping", "-n", "-c", "1", "-W", "2", "-M", "do", "-s", str(safe_payload), "1.1.1.1",
            timeout=4,
        )
        tunnel_budget = max(0, (uplink_mtu or 1500) - (80 if protocol == "awg" else 60))
        mtu_safe = bool(tunnel_mtu and tunnel_mtu <= tunnel_budget)

        uplink_errors = sum(link_stat(uplink, key) for key in ("rx_errors", "tx_errors"))
        uplink_dropped = sum(link_stat(uplink, key) for key in ("rx_dropped", "tx_dropped"))
        checks = [
            {"id": "route", "name": "Маршрут в интернет", "ok": bool(uplink), "value": f"{uplink or 'нет'} · gateway {gateway or '—'}"},
            {"id": "dns", "name": "DNS", "ok": dns_ok, "value": f"{dns_ms} мс" if dns_ok else "имя не разрешается"},
            {"id": "https", "name": "Внешний HTTPS", "ok": https_ok, "value": f"HTTP {https_code or '—'} · {https_total_ms or '—'} мс"},
            {"id": "protocol_service", "name": "Служба протокола", "ok": protocol_service_active, "value": "active" if protocol_service_active else "не запущена"},
            {"id": "udp", "name": f"UDP {port}", "ok": udp_listening, "value": "порт прослушивается" if udp_listening else "порт не найден"},
            {"id": "forwarding", "name": "Маршрутизация IPv4", "ok": forwarding, "value": "включена" if forwarding else "выключена"},
            {"id": "mtu", "name": "MTU туннеля", "ok": mtu_safe, "value": f"{tunnel_mtu or '—'} · бюджет до {tunnel_budget or '—'}"},
            {"id": "pmtu", "name": "Path MTU", "ok": pmtu_ok, "value": f"payload {safe_payload} B" if pmtu_ok else "крупный пакет не прошёл"},
            {"id": "load", "name": "Нагрузка VPS", "ok": load_percent < 90, "value": f"{load_percent}% · load {load1:.2f}/{cpu_count} CPU"},
            {"id": "services", "name": "Системные службы", "ok": failed_units == 0, "value": f"ошибок: {failed_units}"},
        ]
        for check in checks:
            check["severity"] = "critical" if check["id"] in {"route", "protocol_service", "udp", "forwarding"} else "warning"
        findings: list[dict] = []

        def finding(severity: str, code: str, title: str, detail: str, action: str) -> None:
            findings.append({"severity": severity, "code": code, "title": title, "detail": detail, "action": action})

        historical_loss = history.get("external_loss_percent")
        if live_loss >= 20 or (historical_loss is not None and historical_loss >= 10):
            finding("warning", "packet_loss", "Критические потери пакетов", f"Сейчас {live_loss:.1f}%, за 24 часа {historical_loss or 0:.1f}%.", "Проверить маршрут и канал провайдера VPS; сравнить MTR до 1.1.1.1 и 8.8.8.8.")
        elif live_loss > 0 or (historical_loss is not None and historical_loss >= 2):
            finding("warning", "packet_loss", "Нестабильная доставка пакетов", f"Сейчас {live_loss:.1f}%, за 24 часа {historical_loss or 0:.1f}%.", "Снять MTR в обе стороны и проверить, на каком участке начинается потеря.")
        historical_jitter = history.get("jitter_avg_ms")
        if (live_jitter is not None and live_jitter >= 30) or (historical_jitter is not None and historical_jitter >= 30):
            finding("warning", "rtt_variation", "Высокий разброс RTT", f"mdev сейчас {live_jitter or 0:.1f} мс, за 24 часа {historical_jitter or 0:.1f} мс.", "Проверить загрузку канала, очереди и регион размещения VPS.")
        if not mtu_safe or not pmtu_ok:
            finding("warning", "mtu", "Риск фрагментации или blackhole MTU", f"MTU туннеля {tunnel_mtu or 'не определён'}, внешний MTU {uplink_mtu or 'не определён'}.", "Уменьшить MTU туннеля и повторить проверку крупных пакетов с DF.")
        if history.get("uplink_dropped", 0) > 0 or uplink_dropped > 0:
            finding("warning", "uplink_drops", "Drops на внешнем интерфейсе", f"За 24 часа: {history.get('uplink_dropped', 0)}, всего на интерфейсе: {uplink_dropped}.", "Проверить перегрузку vNIC, qdisc, softnet и лимиты хостинга.")
        if history.get("interface_dropped", 0) > 0:
            finding("warning", "tunnel_drops", "Drops на интерфейсе туннеля", f"За 24 часа: {history.get('interface_dropped', 0)}.", "Проверить MTU, очереди и сетевые буферы UDP.")
        if uplink_errors > 0 or history.get("uplink_errors", 0) > 0:
            finding("warning", "uplink_errors", "Ошибки внешнего интерфейса", f"Текущее значение: {uplink_errors}.", "Передать показатели rx/tx errors провайдеру VPS.")
        if conntrack_percent is not None and conntrack_percent >= 80:
            finding("warning", "conntrack", "Таблица conntrack почти заполнена", f"{conntrack_count} из {conntrack_max} ({conntrack_percent}%).", "Найти всплеск соединений и увеличить nf_conntrack_max только после оценки памяти.")
        if load_percent >= 90:
            finding("warning", "server_load", "Высокая нагрузка VPS", f"Load1 {load1:.2f} при {cpu_count} CPU ({load_percent}%).", "Проверить процессы, CPU steal и конкуренцию за ресурсы на стороне хостинга.")
        if memory_used_percent is not None and memory_used_percent >= 90:
            finding("warning", "memory", "Недостаточно свободной памяти", f"Использовано {memory_used_percent}% памяти.", "Проверить OOM, swap и процессы с максимальным потреблением памяти.")
        if failed_units:
            finding("warning", "failed_services", "Есть службы в состоянии failed", f"Количество: {failed_units}.", "Открыть раздел «Службы» и проверить journalctl для отказавших unit.")
        if not dns_ok:
            finding("warning", "dns", "DNS не работает", "Сервер не смог разрешить github.com.", "Проверить resolv.conf, systemd-resolved и доступность DNS-серверов.")
        if not https_ok:
            finding("warning", "https", "Нет стабильного внешнего HTTPS", f"Ответ HTTP: {https_code or 'нет'}.", "Проверить DNS, маршрут, firewall и доступ провайдера.")
        if not protocol_service_active or not udp_listening or not forwarding:
            finding("critical", "protocol_path", "Трафик протокола не может проходить", f"Служба: {protocol_service_active}; UDP listener: {udp_listening}; IPv4 forwarding: {forwarding}.", "Восстановить службу протокола, UDP listener и net.ipv4.ip_forward.")

        critical = sum(1 for item in findings if item["severity"] == "critical")
        warnings = sum(1 for item in findings if item["severity"] == "warning")
        score = max(0, 100 - critical * 30 - warnings * 10)
        result = {
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "status": "critical" if critical else "warning" if warnings else "healthy",
            "score": score,
            "live": {
                "loss_percent": live_loss, "latency_ms": live_latency, "jitter_ms": live_jitter,
                "dns_ms": dns_ms, "https_connect_ms": https_connect_ms, "https_total_ms": https_total_ms,
            },
            "network": {
                "uplink": uplink, "gateway": gateway, "uplink_mtu": uplink_mtu,
                "tunnel_mtu": tunnel_mtu, "conntrack_count": conntrack_count,
                "conntrack_max": conntrack_max, "conntrack_percent": conntrack_percent,
                "load_percent": load_percent, "memory_used_percent": memory_used_percent,
                "failed_units": failed_units,
            },
            "checks": checks, "findings": findings, "_cached_at": time.time(),
        }
        network_diagnostic_cache[protocol] = result
        return {key: value for key, value in result.items() if key != "_cached_at"}
    finally:
        network_diagnostic_lock.release()


def cached_network_diagnostics(protocol: Literal["wg", "awg"]) -> dict:
    cached = network_diagnostic_cache.get(protocol)
    return {
        key: value for key, value in (cached or {
            "checked_at": None, "status": "pending", "score": None, "checks": [], "findings": [],
        }).items() if key != "_cached_at"
    }


DIRECT_DIAGNOSTIC_PROTOCOLS = frozenset({
    "shadowsocks", "vless-reality-xhttp", "hysteria2", "tuic", "trojan", "openvpn", "ikev2",
})


def _diagnostic_host(value: str) -> str:
    value = str(value or "").strip()
    return value[1:-1] if value.startswith("[") and "]" in value else value


def _diagnostic_resolve(host: str) -> list[str]:
    try:
        return list(dict.fromkeys(item[4][0] for item in socket.getaddrinfo(_diagnostic_host(host), None, type=socket.SOCK_STREAM)))
    except (OSError, ValueError):
        return []


def _diagnostic_port(value: object, fallback: int) -> int:
    try:
        port = int(str(value).strip())
    except (TypeError, ValueError):
        return fallback
    return port if 1 <= port <= 65535 else fallback


def _diagnostic_tcp_probe(host: str, port: int, tls: bool = False) -> tuple[bool, str]:
    try:
        with socket.create_connection((_diagnostic_host(host), port), timeout=4) as raw:
            if tls:
                context = ssl._create_unverified_context()
                with context.wrap_socket(raw, server_hostname=_diagnostic_host(host)):
                    return True, "TLS handshake завершён"
        return True, "TCP соединение установлено"
    except (OSError, ssl.SSLError) as exc:
        return False, str(exc)[:160] or "соединение не установлено"


def _diagnostic_listener(ports: list[int], udp: bool) -> tuple[bool, str]:
    output = run("ss", "-H", "-lun" if udp else "-ltn")
    found = [port for port in ports if re.search(rf"(?:^|\s)\S*:{port}(?:\s|$)", output, re.MULTILINE)]
    missing = sorted(set(ports) - set(found))
    return bool(ports) and not missing, ("прослушиваются: " + ", ".join(map(str, found)) if found else "порт не прослушивается") + ("; отсутствуют: " + ", ".join(map(str, missing)) if missing else "")


def _direct_diagnostic_target(protocol: str) -> tuple[str, list[int], bool, bool, str]:
    """Return endpoint, local ports, UDP flag, TLS flag and a human label."""
    if protocol == "ikev2":
        return PUBLIC_IP_ENDPOINT or PUBLIC_ENDPOINT, [500, 4500], True, False, "IKEv2 UDP"
    if protocol == "shadowsocks":
        ports: list[int] = []
        for path in sorted(SHADOWSOCKS_CONFIG_DIR.glob("*.json")):
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
                port = _diagnostic_port(value.get("server_port", value.get("port", 0)), 0)
                if port:
                    ports.append(port)
            except (OSError, ValueError, json.JSONDecodeError):
                continue
        return PUBLIC_IP_ENDPOINT or PUBLIC_ENDPOINT, list(dict.fromkeys(ports)), True, False, "Shadowsocks TCP/UDP"
    if protocol == "vless-reality-xhttp":
        try:
            reality = dict(line.split("=", 1) for line in VLESS_ENV.read_text(encoding="utf-8").splitlines() if "=" in line)
        except (OSError, ValueError):
            reality = {}
        ports = [_diagnostic_port(reality.get("PORT"), 8443)]
        if reality.get("CDN_ENABLED") == "yes":
            ports.append(_diagnostic_port(reality.get("CDN_PORT"), VLESS_CDN_PORT))
        if reality.get("TLS_ENABLED") == "yes":
            ports.append(_diagnostic_port(reality.get("TLS_PORT"), VLESS_TLS_PORT))
        return PUBLIC_IP_ENDPOINT or PUBLIC_ENDPOINT, list(dict.fromkeys(ports)), False, False, f"REALITY target {reality.get('TARGET', 'ya.ru:443')}"
    settings_file = {"hysteria2": HYSTERIA2_SETTINGS, "tuic": TUIC_SETTINGS, "trojan": TROJAN_SETTINGS, "openvpn": OPENVPN_SETTINGS}.get(protocol)
    try:
        values = json.loads(settings_file.read_text(encoding="utf-8")) if settings_file else {}
    except (OSError, ValueError, json.JSONDecodeError):
        values = {}
    udp = protocol in {"hysteria2", "tuic"} or (protocol == "openvpn" and values.get("protocol", "udp") == "udp")
    host = PUBLIC_IP_ENDPOINT or PUBLIC_ENDPOINT
    default_port = 8443 if protocol == "hysteria2" else 8444 if protocol == "tuic" else 8445 if protocol == "trojan" else 1194
    # OpenVPN TCP has its own framing; it is not a plain HTTPS/TLS socket.
    return host, [_diagnostic_port(values.get("port"), default_port)], udp, protocol == "trojan", protocol.upper()


def direct_protocol_diagnostics(protocol: str, force: bool = False) -> dict:
    if protocol not in DIRECT_DIAGNOSTIC_PROTOCOLS:
        raise HTTPException(status_code=422, detail="Для этого протокола используется диагностика туннеля")
    cached = direct_diagnostic_cache.get(protocol)
    if cached and not force and time.time() - cached["_cached_at"] < 45:
        return {key: value for key, value in cached.items() if key != "_cached_at"}
    if not network_diagnostic_lock.acquire(blocking=False):
        fallback = cached or {"checked_at": None, "status": "pending", "score": None, "checks": [], "findings": []}
        return {key: value for key, value in fallback.items() if key != "_cached_at"}
    try:
        unit = {
            "shadowsocks": "vps-control-shadowsocks.target", "vless-reality-xhttp": "vps-control-vless-reality-xhttp.service",
            "hysteria2": "vps-control-hysteria2.service", "tuic": "vps-control-tuic.service", "trojan": "vps-control-trojan.service",
            "openvpn": "vps-control-openvpn.service", "ikev2": "vps-control-ikev2.service",
        }[protocol]
        endpoint, ports, udp, tls, label = _direct_diagnostic_target(protocol)
        service_ok = run("systemctl", "is-active", unit) == "active"
        listener_ok, listener_value = _diagnostic_listener(ports, udp)
        if protocol == "shadowsocks":
            configs = list(SHADOWSOCKS_CONFIG_DIR.glob("*.json"))
            required = {True: [], False: []}
            valid = True
            for path in configs:
                try:
                    config = json.loads(path.read_text(encoding="utf-8"))
                    port = _diagnostic_port(config.get("server_port", config.get("port")), 0)
                    mode = config.get("mode", "tcp_only")
                    if not port or mode not in ("tcp_only", "udp_only", "tcp_and_udp"):
                        valid = False
                    for is_udp in required:
                        if mode == "tcp_and_udp" or mode == ("udp_only" if is_udp else "tcp_only"):
                            required[is_udp].append(port)
                except (OSError, ValueError, TypeError):
                    valid = False
            probes = [(is_udp, _diagnostic_listener(values, is_udp)) for is_udp, values in required.items() if values]
            listener_ok = valid and bool(probes) and all(probe[1][0] for probe in probes)
            listener_value = "; ".join(("UDP: " if is_udp else "TCP: ") + probe[1] for is_udp, probe in probes) if valid else "Некорректная конфигурация Shadowsocks"
            if not configs:
                listener_ok = service_ok and Path("/etc/systemd/system/vps-control-shadowsocks@.service").is_file() and bool(run("sh", "-c", "command -v ss-server"))
                listener_value = "Шаблон службы и ядро готовы; порты создаются с подключениями" if listener_ok else "Не найден шаблон службы или ядро Shadowsocks"
        addresses = _diagnostic_resolve(endpoint)
        if not endpoint:
            endpoint_ok, endpoint_value = False, "endpoint не задан"
        elif udp:
            endpoint_ok, endpoint_value = bool(addresses), f"адресов: {len(addresses)}"
        else:
            endpoint_ok, endpoint_value = _diagnostic_tcp_probe(endpoint, ports[0], tls=tls)
        checks = [
            {"id": "service", "name": "Служба протокола", "ok": service_ok, "value": "active" if service_ok else "не запущена"},
            {"id": "listener", "name": "Реальный порт", "ok": listener_ok, "value": listener_value},
            {"id": "endpoint_dns", "name": "DNS endpoint", "ok": bool(addresses), "value": ", ".join(addresses[:4]) if addresses else "имя не разрешается"},
            {"id": "endpoint", "name": "Адрес для UDP (без проверки сессии)" if udp else "TCP/TLS endpoint с VPS", "ok": endpoint_ok, "value": endpoint_value, "severity": "warning"},
        ]
        if protocol == "vless-reality-xhttp":
            try:
                reality = dict(line.split("=", 1) for line in VLESS_ENV.read_text(encoding="utf-8").splitlines() if "=" in line)
            except (OSError, ValueError):
                reality = {}
            target = reality.get("TARGET", "ya.ru:443")
            target_probe = run(XRAY_BIN, "tls", "ping", target, timeout=10)
            target_ok = "Handshake succeeded" in target_probe
            checks.append({"id": "reality_target", "name": "REALITY target TLS", "ok": target_ok, "value": "handshake завершён" if target_ok else "TLS handshake не прошёл"})
        failed = [item for item in checks if not item["ok"]]
        critical = [item for item in failed if item.get("severity", "critical") == "critical"]
        result = {
            "checked_at": datetime.now(timezone.utc).isoformat(), "status": "critical" if critical else "warning" if failed else "healthy", "score": max(0, 100 - len(critical) * 25 - (len(failed) - len(critical)) * 10),
            "live": {"endpoint": endpoint, "resolved": addresses, "ports": ports, "transport": label}, "checks": checks,
            "findings": [{"severity": item.get("severity", "critical"), "code": item["id"], "title": item["name"], "detail": item["value"], "action": "Проверить службу, firewall, DNS-запись и соответствие порта настройкам протокола."} for item in failed],
            "_cached_at": time.time(),
        }
        direct_diagnostic_cache[protocol] = result
        return {key: value for key, value in result.items() if key != "_cached_at"}
    finally:
        network_diagnostic_lock.release()


def memory_info() -> tuple[int, int]:
    values: dict[str, int] = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        key, value = line.split(":", 1)
        values[key] = int(value.strip().split()[0]) * 1024
    return values["MemTotal"], values["MemAvailable"]


def disk_info() -> tuple[int, int]:
    stat = os.statvfs("/")
    total = stat.f_blocks * stat.f_frsize
    available = stat.f_bavail * stat.f_frsize
    return total, available


def network_info() -> tuple[int, int]:
    received = transmitted = 0
    for line in Path("/proc/net/dev").read_text().splitlines()[2:]:
        interface, values = line.split(":", 1)
        if interface.strip() == "lo":
            continue
        columns = values.split()
        if len(columns) < 9:
            raise ValueError("Incomplete network counters")
        received += int(columns[0])
        transmitted += int(columns[8])
    return received, transmitted


cpu_sampler = CpuSampler()


def cpu_usage_percent() -> float | None:
    return cpu_sampler.sample()


def collect_system_resources() -> dict:
    return collect_resources({
        "cpu": lambda: (cpu_usage_percent(), os.cpu_count()),
        "load": lambda: os.getloadavg(),
        "memory": memory_info,
        "disk": disk_info,
        "network": network_info,
        "uptime": lambda: (float(Path("/proc/uptime").read_text().split()[0]),),
    })


def system_resources() -> dict:
    snapshot = metrics_monitor.snapshot() if metrics_monitor else None
    return snapshot if snapshot is not None else collect_system_resources()


@app.get("/api/metrics/history")
def get_metrics_history(period: Literal["live", "hour", "day", "week", "quarter"] = "live", _: None = Depends(require_token)) -> dict:
    try:
        return {**metrics_history_store.query(period), "error": metrics_monitor.error if metrics_monitor else ""}
    except (OSError, sqlite3.Error, ValueError):
        raise HTTPException(status_code=503, detail="История метрик временно недоступна") from None


@app.get("/api/services/metrics")
def get_metrics_settings(_: None = Depends(require_token)) -> dict:
    try:
        return {**metrics_history_store.settings(), "error": metrics_monitor.error if metrics_monitor else ""}
    except (OSError, sqlite3.Error, ValueError):
        raise HTTPException(status_code=503, detail="Настройки хранения метрик временно недоступны") from None


@app.put("/api/services/metrics")
def update_metrics_settings(payload: MetricsSettings, _: None = Depends(require_token)) -> dict:
    try:
        return metrics_history_store.configure(payload.model_dump(), payload.expected_revision)
    except SettingsConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except (OSError, sqlite3.Error):
        raise HTTPException(status_code=503, detail="Не удалось сохранить настройки хранения метрик") from None


def refresh_updates_cache() -> None:
    if not updates_refresh_lock.acquire(blocking=False):
        return
    try:
        status = {
            "available": None, "security": None, "kernel_available": None,
            "checked_at": None, "error": "Не удалось проверить обновления пакетов",
        }
        try:
            result = subprocess.run(
                ["apt-get", "-s", "-o", "Debug::NoLocking=1", "upgrade"],
                capture_output=True, text=True, timeout=150, check=False,
                env={**os.environ, "LC_ALL": "C"},
            )
            summary = re.search(r"(?m)^(\d+) upgraded, (\d+) newly installed, (\d+) to remove and (\d+) not upgraded\.$", result.stdout)
            lines = [line for line in result.stdout.splitlines() if line.startswith("Inst ")]
            if result.returncode != 0 or not summary or int(summary[3]) or int(summary[4]) \
                    or len(lines) != int(summary[1]) + int(summary[2]) \
                    or any(not re.match(r"^Inst \S+ (?:\[[^\]]+\] )?\(.+\)", line) for line in lines):
                raise ValueError("Unconfirmed apt simulation")
            status = {
                "available": len(lines),
                "security": sum(1 for line in lines if "security" in line.lower()),
                "kernel_available": any(re.search(r"^Inst linux-(image|headers|generic|virtual)", line) for line in lines),
                "checked_at": datetime.now(timezone.utc).isoformat(), "error": "",
            }
        except (OSError, subprocess.TimeoutExpired, ValueError):
            pass
        status["_observation_version"] = 1
        UPDATES_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = UPDATES_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(status), encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(UPDATES_FILE)
    finally:
        updates_refresh_lock.release()


def update_status() -> dict:
    cached: dict = {}
    try:
        candidate = json.loads(UPDATES_FILE.read_text(encoding="utf-8"))
        if isinstance(candidate, dict) and candidate.get("_observation_version") == 1:
            counts = (candidate.get("available"), candidate.get("security"))
            if candidate.get("error") and all(value is None for value in counts) and candidate.get("kernel_available") is None:
                cached = candidate
            elif all(type(value) is int and value >= 0 for value in counts) \
                    and counts[1] <= counts[0] and type(candidate.get("kernel_available")) is bool \
                    and isinstance(candidate.get("checked_at"), str) and candidate["checked_at"]:
                cached = candidate
        age = max(0, time.time() - UPDATES_FILE.stat().st_mtime) if cached else float("inf")
    except (OSError, json.JSONDecodeError):
        age = float("inf")
    refresh_due = age > (60 if cached.get("error") else 900)
    if refresh_due and not updates_refresh_lock.locked():
        threading.Thread(target=refresh_updates_cache, daemon=True).start()
    if cached:
        return {**{key: value for key, value in cached.items() if not key.startswith("_")},
                "source": "apt-get simulation", "refreshing": refresh_due or updates_refresh_lock.locked()}
    return {
        "available": None, "security": None, "kernel_available": None,
        "checked_at": None,
        "source": "apt-get simulation",
        "refreshing": True,
    }


@app.get("/api/health")
def health() -> dict:
    return {"ok": True}


@app.get("/api/auth/status")
def auth_status() -> dict:
    return {"configured": bool(ADMIN_USER and ADMIN_PASSWORD), "public_domain": PUBLIC_DOMAIN}


@app.put("/api/security/admin-password", dependencies=[Depends(require_short_mutation)])
def change_admin_password(payload: AdminPasswordChange, _: None = Depends(require_token)) -> dict:
    global ADMIN_PASSWORD
    if not hmac.compare_digest(payload.current_password.encode("utf-8"), ADMIN_PASSWORD.encode("utf-8")):
        raise HTTPException(status_code=400, detail="Текущий пароль указан неверно")
    if payload.new_password != payload.confirm_password:
        raise HTTPException(status_code=400, detail="Новые пароли не совпадают")
    password = payload.new_password
    if hmac.compare_digest(password.encode("utf-8"), ADMIN_PASSWORD.encode("utf-8")):
        raise HTTPException(status_code=400, detail="Новый пароль должен отличаться от текущего")
    if any(ord(character) < 33 or ord(character) > 126 for character in password):
        raise HTTPException(status_code=400, detail="Используйте печатные латинские символы без пробелов")
    categories = sum((
        any(character.islower() for character in password),
        any(character.isupper() for character in password),
        any(character.isdigit() for character in password),
        any(not character.isalnum() for character in password),
    ))
    if categories < 3:
        raise HTTPException(status_code=400, detail="Используйте минимум три группы: строчные, заглавные, цифры и спецсимволы")
    if password.lower() in {"password", "changeme", "change-me", "vpscontrol.312", "vpsadmin-2026-7qm!rk2#"}:
        raise HTTPException(status_code=400, detail="Choose a non-default administrator password")
    ENV_FILE.parent.mkdir(parents=True, exist_ok=True)
    try:
        lines = ENV_FILE.read_text(encoding="utf-8").splitlines() if ENV_FILE.exists() else []
        # EnvironmentFile is also sourced by the shell monitor. JSON quoting
        # protects quotes, but '$' and backticks still expand inside double
        # quotes, so escape them explicitly before persisting the value.
        encoded = json.dumps(password, ensure_ascii=False).replace("$", "\\$").replace("`", "\\`")
        replaced = False
        for index, line in enumerate(lines):
            if line.startswith("ADMIN_PASSWORD="):
                lines[index] = f"ADMIN_PASSWORD={encoded}"
                replaced = True
                break
        if not replaced:
            lines.append(f"ADMIN_PASSWORD={encoded}")
        temporary = ENV_FILE.with_name(f".{ENV_FILE.name}.{uuid.uuid4().hex}.tmp")
        try:
            with temporary.open("x", encoding="utf-8") as target:
                os.chmod(temporary, 0o600)
                target.write("\n".join(lines) + "\n")
                target.flush()
                os.fsync(target.fileno())
            temporary.replace(ENV_FILE)
        finally:
            temporary.unlink(missing_ok=True)
    except OSError as exc:
        raise HTTPException(status_code=500, detail="Unable to persist administrator password") from exc
    ADMIN_PASSWORD = password
    os.environ["ADMIN_PASSWORD"] = password
    return {"changed": True, "reauthenticate": True}


def ssh_authorized_keys(managed_fingerprint: str = "") -> list[dict[str, str | bool]]:
    """Return public-key metadata only; never expose authorized_keys contents."""
    try:
        result = subprocess.run(
            [
                "systemd-run", "--wait", "--collect", "--pipe", "--quiet",
                "--property=Type=oneshot", CONTROL_COMMAND, "ssh-key-list",
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if result.returncode:
            return []
        raw = result.stdout.strip()
        loaded = json.loads(raw) if raw else []
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError, TypeError):
        return []
    if not isinstance(loaded, list):
        return []
    return [
        {
            "fingerprint": str(item.get("fingerprint", "")),
            "type": str(item.get("type", "unknown")),
            "comment": str(item.get("comment", "")),
            "managed": bool(managed_fingerprint and item.get("fingerprint") == managed_fingerprint),
        }
        for item in loaded
        if isinstance(item, dict) and str(item.get("fingerprint", "")).startswith("SHA256:")
    ][:256]


def ssh_access_state() -> dict:
    state = {"phase": "password", "fingerprint": "", "rollback_deadline": None, "message": ""}
    try:
        loaded = json.loads(SSH_ACCESS_FILE.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            state.update({key: loaded.get(key, state[key]) for key in state})
    except (OSError, json.JSONDecodeError):
        pass
    public_key_login = run(
        "journalctl", "-u", "ssh.service", "--since", "-15 minutes", "--no-pager", "-o", "cat", timeout=5,
    )
    fingerprint = str(state.get("fingerprint") or "")
    state["key_login_observed"] = bool(
        fingerprint
        and re.search(rf"Accepted publickey for .* {re.escape(fingerprint)}(?: |$)", public_key_login)
    )
    state["keys"] = ssh_authorized_keys(fingerprint)
    return state


def run_ssh_access_action(action: str, *arguments: str, operation_id=None) -> dict:
    return start_control_task(action, action, *arguments, operation_id=operation_id)


@app.get("/api/security/ssh-access")
def get_ssh_access(_: None = Depends(require_token)) -> dict:
    return ssh_access_state()


@app.post("/api/security/ssh-access/key", status_code=202)
def install_ssh_public_key(payload: SshPublicKeyInstall, _: None = Depends(require_token), operation_id: str | None = Header(default=None, alias="X-Operation-ID")) -> dict:
    public_key = payload.public_key.strip()
    if "\n" in public_key or "\r" in public_key:
        raise HTTPException(status_code=400, detail="Публичный ключ должен занимать одну строку")
    return run_ssh_access_action("ssh-key-add", public_key, operation_id=operation_id)


@app.post("/api/security/ssh-access/key/reset", status_code=202)
def reset_ssh_public_key(_: None = Depends(require_token), operation_id: str | None = Header(default=None, alias="X-Operation-ID")) -> dict:
    return run_ssh_access_action("ssh-key-reset", operation_id=operation_id)


@app.post("/api/security/ssh-access/key/delete", status_code=202)
def delete_ssh_public_key(payload: SshKeyDelete, _: None = Depends(require_token), operation_id: str | None = Header(default=None, alias="X-Operation-ID")) -> dict:
    return run_ssh_access_action("ssh-key-delete", payload.fingerprint, operation_id=operation_id)


@app.post("/api/security/ssh-access/begin", status_code=202)
def begin_ssh_hardening(_: None = Depends(require_token), operation_id: str | None = Header(default=None, alias="X-Operation-ID")) -> dict:
    return run_ssh_access_action("ssh-access-begin", operation_id=operation_id)


@app.post("/api/security/ssh-access/confirm", status_code=202)
def confirm_ssh_hardening(_: None = Depends(require_token), operation_id: str | None = Header(default=None, alias="X-Operation-ID")) -> dict:
    return run_ssh_access_action("ssh-access-confirm", operation_id=operation_id)


@app.post("/api/security/ssh-access/rollback", status_code=202)
def rollback_ssh_hardening(_: None = Depends(require_token), operation_id: str | None = Header(default=None, alias="X-Operation-ID")) -> dict:
    return run_ssh_access_action("ssh-access-rollback", operation_id=operation_id)


@app.post("/api/security/ssh-access/disable", status_code=202)
def disable_ssh_protection(_: None = Depends(require_token), operation_id: str | None = Header(default=None, alias="X-Operation-ID")) -> dict:
    return run_ssh_access_action("ssh-access-disable", operation_id=operation_id)


@app.get("/api/overview")
def overview(_: None = Depends(require_token)) -> dict:
    resources = system_resources()
    return {
        "server": {
            "name": SERVER_NAME,
            "public_ip": PUBLIC_IP,
            "public_ipv4": PUBLIC_IPV4,
            "public_ipv6": PUBLIC_IPV6,
            "public_domain": PUBLIC_DOMAIN,
            "public_endpoint": PUBLIC_ENDPOINT,
            "public_ip_endpoint": PUBLIC_IP_ENDPOINT,
            "public_domain_endpoint": PUBLIC_DOMAIN_ENDPOINT,
            "public_endpoints": list(PUBLIC_ENDPOINTS),
            "domain_route_mode": DOMAIN_ROUTE_MODE,
            "city": SERVER_CITY,
            "country": SERVER_COUNTRY,
            "country_code": SERVER_COUNTRY_CODE,
            "uptime_s": resources["uptime_s"],
        },
        "resources": resources,
        "protocols": {
            "wg": {"interface": "mh-wg0", "port": 0, "active": Path("/sys/class/net/mh-wg0").exists()},
            "awg": {"interface": "mh-awg0", "port": 0, "active": Path("/sys/class/net/mh-awg0").exists()},
        },
    }


def network_domain_probe(domain: str, role: str) -> dict:
    resolved: list[str] = []
    try:
        for item in socket.getaddrinfo(domain, None, type=socket.SOCK_STREAM):
            address = str(item[4][0]).split("%", 1)[0]
            if address not in resolved:
                resolved.append(address)
    except (OSError, UnicodeError):
        pass
    origin = {value for value in (PUBLIC_IPV4, PUBLIC_IPV6, PUBLIC_IP) if value}
    matches = bool(resolved and origin.intersection(resolved))
    route = "direct" if matches else "proxy_or_cdn" if resolved else "unresolved"
    return {"value": domain, "role": role, "source": "environment", "resolved": resolved, "matches_origin": matches, "route": route}


def network_resolver_addresses() -> list[str]:
    addresses: list[str] = []
    try:
        lines = SYSTEM_RESOLV_CONF.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    for line in lines:
        parts = line.split()
        if len(parts) < 2 or parts[0] != "nameserver":
            continue
        address = parts[1].strip("[]").split("%", 1)[0]
        try:
            ipaddress.ip_address(address)
        except ValueError:
            continue
        if address not in addresses:
            addresses.append(address)
    return addresses


def _dns_wire_name(data: bytes, offset: int) -> tuple[str, int]:
    labels: list[str] = []
    cursor = offset
    end = offset
    visited: set[int] = set()
    while cursor < len(data):
        if cursor in visited:
            raise ValueError("DNS compression loop")
        visited.add(cursor)
        length = data[cursor]
        if length == 0:
            end = max(end, cursor + 1)
            break
        if length & 0xC0 == 0xC0:
            if cursor + 1 >= len(data):
                raise ValueError("Invalid DNS pointer")
            pointer = ((length & 0x3F) << 8) | data[cursor + 1]
            if end == offset:
                end = cursor + 2
            cursor = pointer
            continue
        if length > 63 or cursor + 1 + length > len(data):
            raise ValueError("Invalid DNS label")
        labels.append(data[cursor + 1:cursor + 1 + length].decode("idna"))
        cursor += 1 + length
    if not end:
        raise ValueError("Truncated DNS name")
    return ".".join(labels).rstrip("."), end


def network_dns_records(domain: str, record_type: int = 2) -> list[str]:
    """Read a small DNS record set without adding a runtime dependency."""
    normalized = domain.strip().rstrip(".").lower()
    labels = normalized.encode("idna").split(b".")
    if not normalized or any(not label or len(label) > 63 for label in labels):
        return []
    query = struct.pack("!6H", secrets.randbelow(65536), 0x0100, 1, 0, 0, 0)
    query += b"".join(bytes([len(label)]) + label for label in labels) + b"\x00"
    query += struct.pack("!HH", record_type, 1)
    query_id = struct.unpack("!H", query[:2])[0]
    for resolver in network_resolver_addresses():
        try:
            resolver_ip = ipaddress.ip_address(resolver)
            family = socket.AF_INET6 if resolver_ip.version == 6 else socket.AF_INET
            target = (resolver, 53, 0, 0) if family == socket.AF_INET6 else (resolver, 53)
            with socket.socket(family, socket.SOCK_DGRAM) as sock:
                sock.settimeout(2)
                sock.sendto(query, target)
                response, _ = sock.recvfrom(4096)
            if len(response) < 12:
                continue
            response_id, flags, questions, answers, _, _ = struct.unpack("!6H", response[:12])
            if response_id != query_id or not flags & 0x8000 or flags & 0x000F or questions != 1:
                continue
            offset = 12
            _, offset = _dns_wire_name(response, offset)
            offset += 4
            values: list[str] = []
            for _ in range(answers):
                _, offset = _dns_wire_name(response, offset)
                if offset + 10 > len(response):
                    break
                answer_type, answer_class, _, length = struct.unpack("!HHIH", response[offset:offset + 10])
                offset += 10
                if offset + length > len(response):
                    break
                if answer_class == 1 and answer_type == record_type:
                    if record_type == 1 and length == 4:
                        value = socket.inet_ntop(socket.AF_INET, response[offset:offset + length])
                    elif record_type == 28 and length == 16:
                        value = socket.inet_ntop(socket.AF_INET6, response[offset:offset + length])
                    elif record_type in (2, 5):
                        value, _ = _dns_wire_name(response, offset)
                    else:
                        value = ""
                    if value and value not in values:
                        values.append(value.lower() if record_type in (2, 5) else value)
                offset += length
            return values
        except (OSError, UnicodeError, ValueError, struct.error):
            continue
    return []


def network_dns_provider(nameservers: list[str]) -> str:
    normalized = [value.rstrip(".").lower() for value in nameservers]
    signatures = (
        ("Cloudflare", ("cloudflare.com",)),
        ("deSEC", ("desec.io", "desec.org", "desec.ch", "desec.cz", "desec.li", "dedyn.io")),
        ("Amazon Route 53", ("awsdns", "amazonaws.com")),
        ("Google Cloud DNS", ("googledomains.com", "google.com")),
        ("Azure DNS", ("azure-dns.com", "azure-dns.net", "azure-dns.org", "azure-dns.info")),
        ("DigitalOcean DNS", ("digitalocean.com",)),
        ("Hetzner DNS", ("hetzner.com",)),
        ("Namecheap DNS", ("registrar-servers.com",)),
        ("GoDaddy DNS", ("domaincontrol.com",)),
        ("Porkbun DNS", ("porkbun.com",)),
        ("Gandi LiveDNS", ("gandi.net",)),
        ("DNSimple", ("dnsimple.com",)),
        ("ClouDNS", ("cloudns.net",)),
        ("NS1", ("nsone.net",)),
        ("Vercel DNS", ("vercel-dns.com",)),
        ("DNS Made Easy", ("dnsmadeeasy.com",)),
    )
    for provider, markers in signatures:
        if any(any(marker in nameserver for marker in markers) for nameserver in normalized):
            return provider
    return "Unknown" if not normalized else "Unknown"


def network_edge_from_signals(cnames: list[str], ip_info: list[dict], cloudflare_ranges: set[str]) -> dict:
    normalized_cnames = [value.rstrip(".").lower() for value in cnames]
    cname_signatures = (
        ("Cloudflare", ("cloudflare.com", "cdn.cloudflare.net", "cf-ipfs.com")),
        ("Fastly", ("fastly.net",)),
        ("Amazon CloudFront", ("cloudfront.net",)),
        ("Akamai", ("akamaihd.net", "akamaiedge.net", "edgekey.net", "edgesuite.net", "akamaized.net")),
        ("Azure Front Door / CDN", ("azurefd.net", "azureedge.net")),
        ("Bunny CDN", ("b-cdn.net", "bunnycdn.com")),
        ("CDN77", ("cdn77.org",)),
        ("KeyCDN", ("kxcdn.com",)),
        ("Gcore CDN", ("gcore.com", "gcorelabs.net")),
        ("StackPath", ("stackpathcdn.com",)),
        ("QUIC.cloud", ("quic.cloud",)),
        ("Vercel Edge", ("vercel.app", "vercel-dns.com")),
        ("Netlify Edge", ("netlify.app", "netlify.com")),
    )
    for provider, markers in cname_signatures:
        if any(any(marker in cname for marker in markers) for cname in normalized_cnames):
            return {"provider": provider, "confidence": "high", "cnames": cnames, "source": "CNAME"}
    try:
        if any(any(ipaddress.ip_address(item["address"]) in ipaddress.ip_network(cidr) for cidr in cloudflare_ranges) for item in ip_info):
            return {"provider": "Cloudflare", "confidence": "high", "cnames": cnames, "source": "Диапазон IP Cloudflare"}
    except (KeyError, ValueError):
        pass
    return {"provider": "Unknown", "confidence": "unknown", "cnames": cnames, "source": ""}


def network_known_hoster(*values: str) -> str:
    text = " ".join(value.strip().lower() for value in values if value)
    signatures = (
        ("Beget", ("beget", "as198610")),
        ("Sweb / SpaceWeb", ("spaceweb", "sweb-as", "sweb.ru", "as44112")),
        ("Veesp", ("veesp", "as42532")),
        ("NIC.ru / RU-CENTER", ("ru-center", "ru-center-network", "nic.ru", "runic", "as48287", "as5537")),
        ("REG.RU", ("reg.ru", "regru", "hosting.reg.ru", "as197695")),
        ("Selectel", ("selectel", "as49505")),
        ("Timeweb", ("timeweb", "as9123")),
        ("RUVDS", ("ruvds", "rucloud")),
        ("DDoS-Guard", ("ddos-guard", "ddosguard")),
        ("Hostland", ("hostland",)),
        ("Sprinthost", ("sprinthost",)),
        ("NetAngels", ("netangels",)),
        ("FirstVDS", ("firstvds",)),
    )
    for provider, markers in signatures:
        if any(marker in text for marker in markers):
            return provider
    return "Unknown"


def network_rdap_identity(address: str, known_provider: str = "") -> dict:
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return {"address": address, "ptr": "", "provider": known_provider, "hoster": known_provider or "Unknown", "asn": "", "network": "", "source": ""}
    cache_key = f"ip:{parsed.compressed}"
    cached = network_identity_cache.get(cache_key)
    if cached and "hoster" in cached and time.time() - cached["_cached_at"] < 900:
        return {key: value for key, value in cached.items() if key != "_cached_at"}
    ptr = ""
    try:
        ptr = socket.gethostbyaddr(str(parsed))[0].rstrip(".")
    except (OSError, UnicodeError, socket.herror):
        pass
    result = {"address": str(parsed), "ptr": ptr, "provider": known_provider, "hoster": known_provider or "Unknown", "asn": "", "network": "", "source": ""}
    if parsed.is_global and not known_provider:
        try:
            request = urllib.request.Request(
                f"https://rdap.org/ip/{urllib.parse.quote(str(parsed), safe=':')}",
                headers={"Accept": "application/rdap+json, application/json", "User-Agent": "312-net-control/1"},
            )
            with urllib.request.urlopen(request, timeout=3) as response:
                payload = json.loads(response.read().decode("utf-8"))
            result["network"] = str(payload.get("name") or payload.get("handle") or "")
            entities = payload.get("entities") if isinstance(payload.get("entities"), list) else []
            entity_names: list[str] = []
            for entity in entities:
                if not isinstance(entity, dict):
                    continue
                handle = str(entity.get("handle") or "")
                if re.fullmatch(r"AS\d+", handle, flags=re.IGNORECASE):
                    result["asn"] = handle.upper()
                vcard = entity.get("vcardArray")
                if isinstance(vcard, list) and len(vcard) > 1 and isinstance(vcard[1], list):
                    for field in vcard[1]:
                        if isinstance(field, list) and len(field) > 3 and field[0] == "fn" and field[3]:
                            entity_names.append(str(field[3]))
                            break
            result["provider"] = result["provider"] or (entity_names[0] if entity_names else str(payload.get("name") or ""))
            result["hoster"] = network_known_hoster(result["provider"], result["network"], result["asn"])
            result["source"] = "RDAP"
        except (OSError, ValueError, UnicodeError, json.JSONDecodeError):
            result["source"] = ""
    elif known_provider:
        result["source"] = "Диапазон адресов Cloudflare"
    network_identity_cache[cache_key] = {**result, "_cached_at": time.time()}
    if known_provider:
        result["hoster"] = known_provider
    return result


def network_domain_identity(domain: str, resolved: list[str], cloudflare_ranges: set[str]) -> tuple[dict, dict, list[dict]]:
    cache_key = f"domain:{domain.lower().rstrip('.')}"
    cached = network_identity_cache.get(cache_key)
    if cached and "edge" in cached and time.time() - cached["_cached_at"] < 300:
        return cached["dns"], cached["edge"], cached["ip_info"]
    try:
        ipaddress.ip_address(domain)
        nameservers = []
        dns = {"provider": "DNS не используется", "nameservers": nameservers, "source": "Адрес указан напрямую"}
    except ValueError:
        nameservers = network_dns_records(domain, 2)
        dns = {
            "provider": network_dns_provider(nameservers),
            "nameservers": nameservers,
            "records": {
                "a": network_dns_records(domain, 1),
                "aaaa": network_dns_records(domain, 28),
                "cname": network_dns_records(domain, 5),
            },
            "source": "Авторитетные NS через DNS VPS",
        }
    cnames = dns.get("records", {}).get("cname", []) if dns["provider"] != "DNS не используется" else []
    ip_info: list[dict] = []
    for address in resolved:
        try:
            in_cloudflare = any(ipaddress.ip_address(address) in ipaddress.ip_network(cidr) for cidr in cloudflare_ranges)
        except ValueError:
            in_cloudflare = False
        ip_info.append(network_rdap_identity(address, "Cloudflare" if in_cloudflare else ""))
    edge = network_edge_from_signals(cnames, ip_info, cloudflare_ranges)
    network_identity_cache[cache_key] = {"dns": dns, "edge": edge, "ip_info": ip_info, "_cached_at": time.time()}
    return dns, edge, ip_info


def network_ipv6_state() -> dict[str, bool | str]:
    egress = server_addresses.ipv6_egress_state()
    address = egress['address'] or PUBLIC_IPV6
    default_route = egress['default_route']
    web_listener = False
    for line in run("ss", "-H", "-lnt6", timeout=4).splitlines():
        columns = line.split()
        if len(columns) >= 4 and columns[3].rsplit(":", 1)[-1] in {"80", "443"}:
            web_listener = True
            break
    return {"address": address, "default_route": default_route, "web_listener": web_listener,
            "ready": bool(egress['available'] and web_listener), "egress_ready": egress['available']}


def network_capabilities(ipv6: dict[str, bool | str] | None = None) -> dict:
    """Read-only checks that help choose a stable transport configuration."""
    default_route = run("ip", "route", "show", "default", timeout=3)
    uplink = ""
    for token_index, token in enumerate(default_route.split()):
        if token == "dev" and token_index + 1 < len(default_route.split()):
            uplink = default_route.split()[token_index + 1]
            break
    mtu_text = run("ip", "link", "show", "dev", uplink, timeout=3) if uplink else ""
    mtu_match = re.search(r"mtu (\d+)", mtu_text)
    mtu = int(mtu_match.group(1)) if mtu_match else None
    try:
        congestion = Path("/proc/sys/net/ipv4/tcp_congestion_control").read_text().strip()
    except OSError:
        congestion = ""
    try:
        fast_open = int(Path("/proc/sys/net/ipv4/tcp_fastopen").read_text().strip())
    except (OSError, ValueError):
        fast_open = 0
    qdisc = run("tc", "qdisc", "show", "dev", uplink, timeout=3) if uplink else ""
    ipv6 = ipv6 or network_ipv6_state()
    ipv6_address = str(ipv6["address"] or (PUBLIC_IP if ":" in PUBLIC_IP else ""))
    ipv6_ready = bool(ipv6["ready"])
    if ipv6_ready:
        ipv6_detail = "IPv6 origin готов; добавьте AAAA-запись в DNS"
    elif ipv6_address and bool(ipv6["default_route"]):
        ipv6_detail = "IPv6-адрес и маршрут есть, но веб-порт по IPv6 не подтверждён"
    elif ipv6_address:
        ipv6_detail = "IPv6-адрес назначен, но маршрут IPv6 не подтверждён"
    else:
        ipv6_detail = "Публичный IPv6 не обнаружен"
    checks = [
        {"id": "ipv6", "label": "IPv6", "status": "ready" if ipv6_ready else "warning", "value": ipv6_address or "не назначен", "detail": ipv6_detail},
        {"id": "congestion", "label": "TCP congestion control", "status": "ready" if congestion else "unsupported", "value": congestion or "неизвестно", "detail": "Алгоритм ядра активен" if congestion else "Параметр ядра недоступен"},
        {"id": "mtu", "label": "MTU uplink", "status": "ready" if mtu and 1280 <= mtu <= 9000 else "warning", "value": str(mtu) if mtu else "неизвестно", "detail": "MTU в допустимом диапазоне" if mtu and 1280 <= mtu <= 9000 else "Проверьте MTU перед настройкой туннелей"},
        {"id": "qdisc", "label": "Очередь пакетов", "status": "ready" if any(name in qdisc for name in ("fq", "cake", "fq_codel")) else "warning", "value": (qdisc.split()[1] if len(qdisc.split()) > 1 else "неизвестно"), "detail": "Очередь подходит для низкой задержки" if any(name in qdisc for name in ("fq", "cake", "fq_codel")) else "Активная очередь не подтверждена"},
        {"id": "fast_open", "label": "TCP Fast Open", "status": "ready" if fast_open else "warning", "value": str(fast_open), "detail": "Включён в ядре" if fast_open else "Выключен или недоступен"},
    ]
    return {"uplink": uplink, "checks": checks}


def direct_probe_sources() -> dict[str, Path]:
    return {"config": VLESS_CONFIG, "environment": VLESS_ENV, "clients": CLIENTS_FILE}


def network_route_admission(protocol: str, kind: str, domain: str) -> bool:
    check = network_endpoint_check(kind, domain)
    if protocol in {"tuic", "hysteria2"} and kind == "udp_relay":
        return bool(check.get("selectable"))
    scope = check.get("verified_connection", {})
    return bool(check["ready"] and scope.get("protocol") == protocol)


def network_probe_sources(producer: str, kind: str, consumer_id: str) -> dict[str, Path]:
    return network_probe.scoped_source_paths(producer, kind, consumer_id,
        direct_paths=direct_probe_sources(), mihomo_root=MIHOMO_VLESS_CDN_ROUTES.parent.parent, data_root=DATA_DIR,
        quic_roots={"hysteria2": HYSTERIA2_DIR, "tuic": TUIC_DIR})


def prepare_client_relay_probe(plan):
    """Bind the nonce client to the exact saved first-hop Relay socket."""
    if not plan.relay_target_domain:
        return plan
    import copy
    from dataclasses import replace
    control = relay_control()
    route = control.cdn_route(plan.relay_host_id, plan.relay_target_domain)
    host = control.host(control.read(), plan.relay_host_id)
    address, port = control.cdn_endpoint(plan.relay_host_id, plan.relay_target_domain, address=plan.relay_client_address or None)
    if route.get('auth'):
        exported = relay_media.mihomo_plan(sys.modules[__name__], route, host, plan.consumer_id,
                                          select_client=lambda node: network_probe.matches_mihomo_export(plan, node))
        if (exported.address, exported.port) != (address, port):
            raise network_probe.ProbeUnavailable('Экспорт использует другой вход Relay')
        material = [plan.fingerprint, route['id'], route['auth'], address, port, host['certificate_sha256']]
        fingerprint = hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()
        return replace(plan, address=address, port=port, client=exported.client, engine='mihomo',
                       fingerprint=fingerprint, relay_route_id=route['id'])
    client = copy.deepcopy(plan.client)
    client['settings']['servers' if client['protocol'] == 'trojan' else 'vnext'][0].update(address=address, port=port)
    material = [plan.fingerprint, {key: route[key] for key in ('id', 'cdn_domain', *relay_manager.CONFIG_KEYS)}, address, host['certificate_sha256']]
    fingerprint = hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()
    return replace(plan, address=address, port=port, client=client, fingerprint=fingerprint, relay_route_id=route['id'])


def prepare_network_probe(binding: dict, consumer_id: str | None = None):
    if not binding or binding.get("state") != "active":
        raise network_probe.ProbeUnavailable("Маршрут больше не активен")
    consumers = network_consumers()
    if consumer_id:
        consumers = [item for item in consumers if item.get("id") == consumer_id]
    if binding["kind"] in {"cdn", "tls_relay"}:
        for consumer in consumers:
            if consumer.get("owner") != "mihomo" or consumer.get("kind") != binding["kind"] or consumer.get("address") != binding["address"]:
                continue
            try:
                paths = network_probe_sources("mihomo_vless", binding["kind"], consumer["id"])
                sources = network_probe.source_revision(paths)
                profiles = json.loads(paths["profiles"].read_text(encoding="utf-8"))
                config = json.loads(paths["config"].read_text(encoding="utf-8"))
                descriptor = json.loads(paths["gateway_route"].read_text(encoding="utf-8"))
                plan = network_probe.prepare_mihomo_vless(binding, [consumer], profiles, config, {paths["gateway_route"].stem: descriptor})
                if sources != network_probe.source_revision(paths): raise network_probe.ProbeUnavailable("Конфигурация изменилась")
                return prepare_client_relay_probe(plan), sources
            except (OSError, ValueError, TypeError, KeyError):
                continue
    raise network_probe.ProbeUnavailable("Нет существующего совместимого consumer с live credentials, listener и маршрутом")


def execute_network_probe(plan):
    if plan.engine == "mihomo":
        return network_probe.execute_direct_vless(plan, str(DATA_DIR / 'mihomo' / 'bin' / 'mihomo'), PUBLIC_IPV4 or PUBLIC_IP)
    if plan.engine == "singbox":
        binary = next((path for path in (Path("/usr/local/bin/sing-box"), TUIC_BIN) if path.is_file()), TUIC_BIN)
        return network_probe.execute_quic(plan, str(binary), PUBLIC_IPV4 or PUBLIC_IP)
    binary = "/usr/local/lib/vps-control-mihomo-reality/xray" if plan.producer == "mihomo_vless" else XRAY_BIN
    return network_probe.execute_direct_vless(plan, str(binary), PUBLIC_IPV4 or PUBLIC_IP)


def network_endpoint_check(kind: str, domain: str, *, include_saved: bool = True, consumer_id: str | None = None) -> dict:
    labels = {"cdn": "CDN", "tls_relay": "TLS", "udp_relay": "UDP"}
    label = labels.get(kind, kind.upper())
    probe = network_domain_probe(domain, f"{label} route")
    if network_routes.retired(read_route_registry(), kind, domain):
        status, ready, message = "stale", False, "Маршрут удалён; недоступен для новых подключений"
    elif not probe["resolved"]:
        status, ready, message = "unresolved", False, "Адрес не разрешается через DNS с VPS"
    elif probe["matches_origin"] and kind in {"cdn", "tls_relay", "udp_relay"}:
        status, ready, message = "warning", False, "Адрес указывает на origin VPS, внешний маршрут не подтверждён"
    else:
        status, ready = "unchecked", False
        message = "DNS и внешний адрес определены, но listener, forwarding, handshake и обмен данными не проверены"
    result = {**probe, "domain": domain, "kind": kind, "status": status, "ready": ready, "verification": "dns_only", "message": message}
    # An explicit probe may have a stronger per-binding result than the
    # stateless DNS/origin observation (for example, the tenth failed check).
    try:
        if not include_saved:
            return result
        registry = network_routes.migrate(json.loads(NETWORK_ENDPOINTS_FILE.read_text(encoding="utf-8"))) if NETWORK_ENDPOINTS_FILE.exists() else {}
        binding = network_routes.active_binding(registry, kind, domain)
        if binding and consumer_id:
            binding = {**binding, "check": binding.get("consumer_checks", {}).get(consumer_id, {})}
        saved = binding.get("check", {}) if binding else {}
        if binding:
            result.update(binding_id=binding["id"], desired_revision=binding["desired_revision"],
                          selectable=bool(probe["resolved"]))
        proof = saved.get("proof") or {}
        paths = network_probe_sources(proof.get("producer", "direct_vless"), kind, proof.get("consumer_id", "")) if proof else direct_probe_sources()
        if network_routes.binding_ready(binding) and network_probe.evidence_current(saved, paths, binding=binding, key_root=NETWORK_ENDPOINTS_FILE.parent, prepare_plan=prepare_client_relay_probe):
            result.update(status="ready", ready=True,
                          verification="end_to_end",
                          message=saved.get("reason") or "Маршрут проверен до целевого listener")
        elif network_routes.check_is_current(binding) and saved.get("state") in {"warning", "error", "stale"}:
            result.update(status=saved["state"], ready=False,
                          message=saved.get("reason") or result["message"])
        elif saved.get("state") == "ready":
            result.update(status="unchecked", ready=False,
                          message="Маршрут или конфигурация проверенного подключения изменились; выполните новую проверку")
        if saved:
            result.update(check_id=saved.get("check_id"), checked_at=saved.get("checked_at"),
                          checked_revision=saved.get("checked_revision"),
                          failed_checks=int(saved.get("failed_checks", 0)) if network_routes.check_is_current(binding) else 0)
            # Failed checks intentionally have no success proof. Preserve their
            # exact consumer scope instead of coloring every sibling endpoint.
            owners = [identity for identity, check in binding.get("consumer_checks", {}).items()
                      if saved.get("check_id") and check.get("check_id") == saved["check_id"]
                      and check.get("checked_revision") == saved.get("checked_revision")]
            if consumer_id or len(owners) == 1:
                result["consumer_id"] = consumer_id or owners[0]
        if proof:
            result["verified_connection"] = {key: proof[key] for key in ("consumer_id", "producer", "protocol", "transport", "vantage_point") if key in proof}
        result["consumers"] = [{"id": item["id"], "label": item.get("label", item["id"])} for item in network_consumers()
                               if item.get("kind") == kind and item.get("address") == domain]
    except (OSError, ValueError, json.JSONDecodeError, TypeError):
        pass
    return result


def network_status() -> dict:
    settings_revision = network_settings_revision("network-settings")
    ipv6 = network_ipv6_state()
    domain_items: list[dict] = []
    endpoint_settings = read_network_endpoint_settings()
    endpoint_checks = {}
    endpoint_checks_by_domain = {}
    for kind, key, list_key in (("cdn", "cdn_domain", "cdn_domains"), ("tls_relay", "tls_relay_domain", "tls_relay_domains"), ("udp_relay", "udp_relay_domain", "udp_relay_domains")):
        values = endpoint_settings[list_key] or ([endpoint_settings[key]] if endpoint_settings[key] else [])
        for value in values:
            check = network_endpoint_check(kind, str(value))
            endpoint_checks_by_domain[f"{kind}:{value}"] = check
            endpoint_checks.setdefault(kind, check)
    direct_cdn_domain = VLESS_CDN_DOMAIN
    if VLESS_ENV.exists():
        try:
            direct_reality = dict(line.split("=", 1) for line in VLESS_ENV.read_text(encoding="utf-8").splitlines() if "=" in line)
            if direct_reality.get("CDN_ENABLED") != "yes":
                direct_cdn_domain = ""
        except OSError:
            pass
    candidates = [
        (PUBLIC_DOMAIN, "panel", "environment", None),
        (direct_cdn_domain, "VLESS CDN", "environment", "cdn"),
        *((value, "CDN endpoint", "settings", "cdn") for value in endpoint_settings["cdn_domains"]),
        *((value, "TLS relay", "settings", "tls_relay") for value in endpoint_settings["tls_relay_domains"]),
        *((value, "UDP relay", "settings", "udp_relay") for value in endpoint_settings["udp_relay_domains"]),
    ]
    for route in cdn_security.read_routes():
        candidates.append((route.get("domain", ""), "VLESS CDN" if route.get("cloudflare", True) else "VLESS TLS", "gateway", "cdn" if route.get("cloudflare", True) else "tls_relay"))
    active_endpoint_values = {str(value).strip().lower() for value in (*endpoint_settings["cdn_domains"], *endpoint_settings["tls_relay_domains"], *endpoint_settings["udp_relay_domains"], direct_cdn_domain) if value}
    retirements = read_network_endpoint_retirements()
    for retired in retirements:
        retired_domain = str(retired.get("domain", "")).strip().lower()
        if retired_domain and retired_domain not in active_endpoint_values:
            label = {"cdn": "CDN", "tls_relay": "TLS", "udp_relay": "UDP"}.get(str(retired.get("kind")), "Маршрут")
            candidates.append((retired_domain, f"{label} · УСТАРЕЛ", "connection", str(retired.get("kind"))))
    retired_keys = {(item["kind"], item["address"]) for item in read_route_registry()["bindings"] if item["state"] == "retired"}
    active_keys = network_routes.addresses(endpoint_settings)
    for domain, role, source, endpoint_kind in candidates:
        if (endpoint_kind, str(domain).strip().lower()) in retired_keys - active_keys:
            continue
        existing = next((item for item in domain_items if item['value'] == domain), None)
        if existing is not None:
            if role not in existing['role'].split(', '):
                existing['role'] += ', ' + role
            if endpoint_kind and not existing.get("endpoint_kind"):
                existing["endpoint_kind"] = endpoint_kind
        elif domain:
            item = network_domain_probe(domain, role)
            item["source"] = source
            if endpoint_kind in {"cdn", "tls_relay", "udp_relay"}:
                item["endpoint_kind"] = endpoint_kind
            retirement = next((entry for entry in retirements if str(entry.get("domain", "")).strip().lower() == str(domain).strip().lower()), None)
            if retirement and source == "connection":
                item["status"] = "stale"
                item["stale_usages"] = retirement.get("usages", [])
            domain_items.append(item)
    direct_domains = [item for item in domain_items if item["route"] == "direct"]
    proxy_domains = [item for item in domain_items if item["route"] == "proxy_or_cdn"]
    if direct_domains and not proxy_domains:
        route_mode, route_label = "direct", "Прямой доступ к origin"
    elif proxy_domains:
        route_mode, route_label = "proxy_or_cdn", "Внешний proxy или CDN"
    else:
        route_mode, route_label = "none", "Публичный домен не определён"
    evidence = []
    if domain_items:
        evidence.append("DNS домена проверен самим VPS")
        if direct_domains:
            evidence.append("Найден IP, совпадающий с origin VPS")
        if proxy_domains:
            evidence.append("IP домена не совпадает с origin VPS")
    else:
        evidence.append("PUBLIC_DOMAIN не задан")

    cloudflare_ranges: set[str] = set()
    for filename in ("cloudflare-ips-v4.txt", "cloudflare-ips-v6.txt"):
        try:
            cloudflare_ranges.update(line.strip() for line in (Path(__file__).parent / "resources" / filename).read_text().splitlines() if line.strip() and not line.startswith("#"))
        except OSError:
            pass
    edge_provider = "Unknown"
    edge_evidence = ["Определяется по DNS-ответам и конфигурации, API DNS-провайдера не используется"]
    if any(any(ipaddress.ip_address(ip) in ipaddress.ip_network(cidr) for cidr in cloudflare_ranges) for item in proxy_domains for ip in item["resolved"]):
        edge_provider = "Cloudflare"
        edge_evidence = ["DNS-ответ содержит адрес из диапазонов Cloudflare"]
    elif proxy_domains:
        edge_provider = "Внешний proxy/CDN"
    elif domain_items:
        edge_provider = "Нет внешнего proxy"

    if domain_items:
        def enrich_domain(item: dict) -> tuple[dict, dict, list[dict]]:
            return network_domain_identity(item["value"], item["resolved"], cloudflare_ranges)

        with ThreadPoolExecutor(max_workers=min(8, len(domain_items))) as pool:
            identities = list(pool.map(enrich_domain, domain_items))
        for item, (dns, edge, ip_info) in zip(domain_items, identities):
            item["dns"] = dns
            item["edge"] = edge
            item["ip_info"] = ip_info

        detected_edges = list(dict.fromkeys(item["edge"]["provider"] for item in domain_items if item.get("edge", {}).get("provider") != "Unknown"))
        if detected_edges:
            edge_provider = ", ".join(detected_edges)
            edge_evidence = [f"Сервис определён по DNS/IP-сигнатурам: {edge_provider}"]

    origin_addresses = list(dict.fromkeys(value for value in (PUBLIC_IPV4, str(ipv6["address"]), PUBLIC_IP) if value))
    origin_ip_info = [network_rdap_identity(address) for address in origin_addresses]
    edge_mode = "proxy/CDN" if proxy_domains or any(item.get("edge", {}).get("provider") != "Unknown" for item in domain_items) else "direct"

    listeners: list[dict] = []
    for line in run("ss", "-H", "-lnt", timeout=4).splitlines():
        columns = line.split()
        if len(columns) < 4:
            continue
        endpoint = columns[3].rsplit(":", 1)[-1]
        if endpoint.isdigit():
            listeners.append({"port": int(endpoint), "protocol": "TCP", "process": "system listener"})
    resolvers: list[str] = []
    try:
        for line in Path("/etc/resolv.conf").read_text().splitlines():
            if line.strip().startswith("nameserver "):
                address = line.split()[1]
                if address not in resolvers:
                    resolvers.append(address)
    except OSError:
        pass
    panel_url = f"https://{PUBLIC_DOMAIN}" if PUBLIC_DOMAIN else f"http://{PUBLIC_IP_ENDPOINT}:{os.getenv('HTTP_PORT', '80')}"
    direct_url = f"http://{PUBLIC_IP_ENDPOINT}:{os.getenv('HTTP_PORT', '80')}"
    return {
        "detected_at": datetime.now(timezone.utc).isoformat(),
        "server": {"name": SERVER_NAME, "public_ip": PUBLIC_IP, "public_ipv4": PUBLIC_IPV4, "public_ipv6": str(ipv6["address"]), "ip_info": origin_ip_info},
        "domains": domain_items,
        "route": {"mode": route_mode, "label": route_label, "evidence": evidence},
        "tls": {"mode": "Caddy ACME" if PUBLIC_DOMAIN else "Не используется", "certificate_source": "Автоматический сертификат Caddy" if PUBLIC_DOMAIN else "—", "https_expected": bool(PUBLIC_DOMAIN)},
        "edge": {"provider": edge_provider, "mode": edge_mode, "evidence": edge_evidence},
        "access": {"mode": "external" if PUBLIC_DOMAIN else "direct", "panel_url": panel_url, "direct_url": direct_url, "protected_url": f"https://{INTERNAL_PANEL_HOST}"},
        "listeners": listeners,
        "resolvers": resolvers,
        "transport_endpoints": {**endpoint_settings, "revision": network_settings_revision("network-settings", settings_revision)},
        "transport_endpoint_checks": endpoint_checks,
        "transport_endpoint_checks_by_domain": endpoint_checks_by_domain,
        "capabilities": network_capabilities(ipv6),
    }


@app.get("/api/network")
def get_network(_: None = Depends(require_token)) -> dict:
    return network_status()


resource_countries = resource_country.CountryLookup()


@app.post('/api/network/locations')
def get_resource_countries(payload: ResourceCountryRequest, _: None = Depends(require_token)):
    return JSONResponse(resource_countries.lookup([str(ip) for ip in payload.addresses]), headers={'Cache-Control': 'no-store'})


@app.get('/api/network/addresses')
def get_server_addresses(_: None = Depends(require_token), change_id: str | None = None) -> dict:
    try:
        return server_addresses.inventory(DATA_DIR, (PUBLIC_IPV4, PUBLIC_IPV6, PUBLIC_IP), change_id=change_id)
    except (OSError, ValueError):
        raise HTTPException(status_code=503, detail='Не удалось прочитать сохранённые назначения IP сервера') from None


@app.put('/api/network/addresses', dependencies=[Depends(require_short_mutation)])
def set_server_address_role(payload: ServerAddressRoleSettings, _: None = Depends(require_token)) -> dict:
    try:
        return server_addresses.configure(DATA_DIR, payload.address, payload.role, payload.expected_revision, payload.operation_id, (PUBLIC_IPV4, PUBLIC_IPV6, PUBLIC_IP))
    except application_operation.OperationConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except OSError:
        raise HTTPException(status_code=503, detail='Не удалось сохранить назначение IP; обновите таблицу для проверки результата') from None


def new_client_endpoint(fallback: str) -> str:
    try:
        if not fallback and not any(role == 'primary' for role in server_addresses.policy(DATA_DIR)['roles'].values()):
            return ''
        address = server_addresses.primary_for_new_config(DATA_DIR, fallback or PUBLIC_IP_ENDPOINT or PUBLIC_ENDPOINT)
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return f'[{address}]' if ':' in address and not address.startswith('[') else address


@app.get("/api/network/routes", dependencies=[Depends(require_token)])
def network_route_registry() -> dict:
    registry = read_route_registry()
    consumers = network_consumers()
    for binding in registry["bindings"]:
        if binding["state"] == "active":
            binding["consumers"] = [item for item in consumers if (item["kind"], item["address"]) == (binding["kind"], binding["address"])]
    return registry


def network_settings_revision(name: str, observed: str | None = None) -> str:
    path = DNS_SETTINGS_FILE if name == "dns-settings" else NETWORK_ENDPOINTS_FILE
    try:
        content = path.read_bytes() if path.exists() else b""
    except OSError:
        raise HTTPException(status_code=503, detail="Не удалось прочитать версию настроек") from None
    revision = hashlib.sha256(content).hexdigest()
    if observed is not None and observed != revision:
        raise HTTPException(status_code=409, detail="Настройки изменились во время чтения; обновите данные")
    return revision


def check_network_revision(name: str, payload: dict) -> None:
    revision = payload.get("expected_revision")
    if revision is not None and revision != network_settings_revision(name):
        raise HTTPException(status_code=409, detail="Настройки изменились. Обновите данные и проверьте свой черновик перед сохранением")


def start_network_mutation(name: str, payload: dict, identity: str | None) -> dict:
    try:
        identity = application_operation.operation_id(identity)
        with application_operation.locked(DATA_DIR):
            if name != "dns-recover" and not application_operation.read(DATA_DIR / "operations" / f"{identity}.json"):
                check_network_revision(name, payload)
            path, digest = application_operation.persist_payload(DATA_DIR, identity, payload)
        return start_application_operation(name,
            [sys.executable, str(Path(__file__).with_name("service_worker.py")), "--network", name, str(path), digest],
            operation_id=identity, properties=(f"--property=EnvironmentFile={ENV_FILE}",))
    except application_operation.OperationConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except (OSError, ValueError):
        raise HTTPException(status_code=503, detail="Не удалось сохранить запрос операции; проверьте историю перед повтором") from None


def relay_control():
    return relay_manager.RelayManager(DATA_DIR, PUBLIC_IPV4)


@app.get('/relay-agent/releases/{channel}/{filename}')
def relay_release_package(channel: str, filename: str, request: Request):
    api = sys.modules[__name__]
    # Authenticate before package lookup. No cookies, panel sessions or query tokens.
    if not relay_release_delivery.authenticate(api, request.headers.get('x-relay-id'), request.headers.get('authorization')):
        raise HTTPException(status_code=401, detail='Unauthorized')
    if channel not in ('stable', 'test'):
        raise HTTPException(status_code=404, detail='Not found')
    value = relay_release_delivery.cached(api, channel)
    if not value:
        raise HTTPException(status_code=503, detail='Verified Agent package unavailable')
    directory = relay_release_delivery.location(api, channel)
    headers = {'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff'}
    if filename == 'metadata':
        from fastapi.responses import Response
        raw = (directory/'metadata.json').read_bytes()
        relay_release_delivery.signed_metadata(json.loads(raw), channel)
        return Response(raw, media_type='application/json', headers=headers)
    if not re.fullmatch(r'[0-9a-f]{64}\.tar\.gz', filename) or not (directory/filename).is_file():
        raise HTTPException(status_code=404, detail='Not found')
    from fastapi.responses import FileResponse
    return FileResponse(directory/filename, media_type='application/gzip', headers=headers)


def relay_origin_hosts():
    hosts = [value for value in (PUBLIC_IPV4, PUBLIC_DOMAIN, PUBLIC_ENDPOINT) if value]
    hosts.extend(row['address'] for row in server_addresses.inventory(DATA_DIR, (PUBLIC_IPV4, PUBLIC_IPV6, PUBLIC_IP))['items'])
    routes = cdn_security.read_routes()
    cdn_domains = {route['domain'] for route in routes if route.get('cloudflare', True)}
    hosts.extend(route['domain'] for route in routes
                 if not route.get('cloudflare', True) and isinstance(route.get('domain'), str) and valid_hostname(route['domain']))
    if VLESS_ENV.is_file():
        values = dict(line.split('=', 1) for line in VLESS_ENV.read_text(encoding='utf-8').splitlines() if '=' in line)
        if values.get('CDN_ENABLED') == 'yes':
            cdn_domains.add(values.get('CDN_DOMAIN', ''))
        if values.get('TLS_ENABLED') == 'yes' and valid_hostname(values.get('TLS_DOMAIN', '')):
            hosts.append(values['TLS_DOMAIN'])
    return list(dict.fromkeys(host for host in hosts if host not in cdn_domains))


def relay_targets():
    """Only public protocol ports; never expose API, auth, metrics or local inbounds."""
    allowed = set()
    images = protocol_image_manifests()
    for protocol in ('wg', 'awg', 'vless-reality-xhttp', 'hysteria2', 'tuic', 'trojan', 'openvpn'):
        if not images.get(protocol, {}).get('installed'):
            continue
        ports = port_allocation.module_ports(protocol)
        if ports:
            _, transport, port, _ = ports[0]
            allowed.add((transport, port))
    # Public TLS gateway; backend/auth ports are deliberately excluded.
    if MIHOMO_VLESS_CDN_ROUTES.exists() and any(MIHOMO_VLESS_CDN_ROUTES.glob('*.json')) or images.get('vless-reality-xhttp', {}).get('installed'):
        allowed.add(('tcp', 443))
    for path in SHADOWSOCKS_CONFIG_DIR.glob('*.json'):
        value = json.loads(path.read_text(encoding='utf-8'))
        if type(value.get('server_port')) is int:
            allowed.update((transport, value['server_port']) for transport in ('tcp', 'udp'))
    # Mihomo's public transport listeners are declared by installed modules.
    for module_id in ('transport-wg', 'transport-awg', 'transport-reality', 'transport-hysteria2', 'transport-tuic'):
        settings_file = DATA_DIR / 'mihomo' / 'settings' / f'{module_id}.json'
        if settings_file.is_file():
            value = json.loads(settings_file.read_text(encoding='utf-8'))
            port = value.get('port')
            if type(port) is int and 1 <= port <= 65535:
                allowed.add(('tcp' if module_id == 'transport-reality' else 'udp', port))
    output = run('ss', '-H', '-lntu', check=True)
    listening = set()
    for line in output.splitlines():
        parts = line.split()
        if len(parts) < 5 or parts[0] not in ('tcp', 'udp'):
            continue
        address, _, port = parts[4].rpartition(':')
        if not port.isdigit():
            continue
        address = address.strip('[]')
        if address not in ('*', '0.0.0.0', '::', PUBLIC_IPV4):
            continue
        listening.add((parts[0], int(port)))
    return [{'transport': transport, 'port': port} for transport, port in sorted(allowed & listening)]


@app.get('/api/network/relays')
def get_relays(_: None = Depends(require_token), view: Literal['live', 'inventory', 'addresses'] = 'live'):
    try:
        control = relay_control()
        if view in ('inventory', 'addresses'):
            result = control.public(probe=False) if view == 'inventory' else control.public(addresses_only=True)
            result.update(targets=[], consumers=[], origin_hosts=[])
            return JSONResponse(result, headers={'Cache-Control': 'no-store'})
        result = control.public()
        import relay_path_health
        relay_path_health.annotate(control, result['hosts'])
        relay_update.annotate(sys.modules[__name__], result['hosts'])
        from relay_private_transport import annotate as annotate_private_transport
        annotate_private_transport(control, result['hosts'])
        private_hosts = {host['id']: host for host in control.read()['hosts']}
        result['targets'] = relay_targets()
        result['origin_hosts'] = relay_origin_hosts()
        candidates = [{'id': item['id'], 'label': item['label']} for item in network_consumers()]
        profiles_path = DATA_DIR / 'mihomo' / 'profiles.json'
        profiles = []
        if profiles_path.is_file():
            profiles = json.loads(profiles_path.read_text(encoding='utf-8'))
            for profile in profiles:
                for item in profile.get('connections', []):
                    relay_id = item.get('settings', {}).get('relay_host_id')
                    if relay_id and item.get('id'):
                        candidates.append({'id': f"mihomo:{profile['id']}:{item['id']}", 'label': f"{profile.get('name', profile['id'])} · {item.get('name') or item['id']}", 'host_id': relay_id})
        result['consumers'] = list({item['id']: item for item in candidates}.values())
        result['profiles'] = relay_connections.profile_summaries(profiles, result['hosts'], PUBLIC_IPV4)
        from relay_profile_status import failures
        for profile in result['profiles']:
            profile['relay_failures'] = failures(control, profile['id'])
        for host in result['hosts']:
            host['profile_failures'] = sum(any(error['host_id'] == host['id'] for error in profile['relay_failures']) for profile in result['profiles'])
        for host in result['hosts']:
            for route in host['routes']:
                check = route.get('check')
                if not isinstance(check, dict):
                    continue
                try:
                    plan = prepare_relay_media_probe(route, private_hosts[host['id']], check['consumer_id']) if check.get('mode') == 'media' else prepare_relay_probe(route, private_hosts[host['id']], check['consumer_id'])
                    current = network_probe.plan_seal(plan, network_probe.evidence_key(DATA_DIR))
                    valid = host['state'] == 'connected' and route['state'] == 'listening' and current == check.get('plan_seal')
                except (OSError, ValueError, KeyError, TypeError, HTTPException, subprocess.SubprocessError):
                    valid = False
                route['check'] = {key: check[key] for key in ('state', 'consumer_id', 'checked_at', 'vantage_point', 'mode', 'reason', 'verified_bytes', 'range_checks', 'seconds', 'measurement', 'cleanup_state') if key in check}
                if route['check'].get('cleanup_state') == 'pending' and check.get('measurement_id'):
                    try:
                        journal = relay_device_test.directory(sys.modules[__name__], check['measurement_id'])/'cleanup.json'
                        record = json.loads(journal.read_text())
                        if record.get('cleaned') and record.get('remote_cleaned'): route['check']['cleanup_state'] = 'cleaned'
                    except (OSError, ValueError): pass
                try:
                    if check.get('mode') == 'media' and (datetime.now(timezone.utc) - datetime.fromisoformat(check['checked_at'])).total_seconds() > 3600:
                        valid = False
                except (ValueError, KeyError, TypeError):
                    valid = False
                if not valid:
                    route['check']['state'] = 'unknown'
        relay_device_test.attach(sys.modules[__name__], result)
        import relay_correlation
        try:
            relay_correlation.remember(control, profiles)
            result['diagnostic_mapping_state'] = 'recorded'
        except (OSError, ValueError):
            result['diagnostic_mapping_state'] = 'unavailable'
        return JSONResponse(result, headers={'Cache-Control': 'no-store'})
    except (OSError, ValueError):
        raise HTTPException(status_code=503, detail='Реестр relay недоступен') from None


@app.post('/api/network/relays/{host_id}/path-check', status_code=202, dependencies=[Depends(require_mutation_admission)])
def check_relay_path(host_id: str, _: None = Depends(require_token), operation_id: str | None = Header(default=None, alias='X-Operation-ID'), expected_revision: str | None = Header(default=None, alias='If-Match')):
    return start_relay_mutation('relay-path-check', {'host_id': host_id, 'expected_revision': expected_revision}, operation_id)


@app.get('/api/network/relays/{host_id}/diagnostics/{route_ref}')
def resolve_relay_diagnostic(host_id: str, route_ref: str, _: None = Depends(require_token)):
    import relay_correlation
    try:
        path = DATA_DIR / 'mihomo' / 'profiles.json'
        profiles = json.loads(path.read_text(encoding='utf-8')) if path.is_file() else []
        result = relay_correlation.resolve(relay_control(), host_id, route_ref, profiles)
    except (OSError, ValueError):
        raise HTTPException(503, 'Relay diagnostic mapping unavailable') from None
    if result is None:
        raise HTTPException(404, 'Relay diagnostic reference not found in current configuration')
    return JSONResponse(result, headers={'Cache-Control': 'no-store'})


def start_relay_mutation(name, payload, identity):
    if 'consumer_id' in payload and not str(payload['consumer_id']).startswith('mihomo:'):
        raise HTTPException(410, 'PRO использует только подключения подписки Mihomo')
    try:
        identity = application_operation.operation_id(identity)
        with application_operation.locked(DATA_DIR):
            if not application_operation.read(DATA_DIR / 'operations' / f'{identity}.json'):
                if name not in ('relay-reconcile', 'relay-resume'):
                    if name != 'relay-reconnect':
                        relay_control().require_clear()
                    relay_control().checked(payload['expected_revision'])
            path, digest = application_operation.persist_payload(DATA_DIR, identity, payload)
        return start_application_operation(name,
            [sys.executable, str(Path(__file__).with_name('service_worker.py')), '--relay', name, str(path), digest],
            operation_id=identity, properties=(f'--property=EnvironmentFile={ENV_FILE}',))
    except application_operation.OperationConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except (ValueError, OSError):
        raise HTTPException(status_code=503, detail='Не удалось подготовить операцию relay; проверьте историю перед повтором') from None


@app.put('/api/network/relays', status_code=202, dependencies=[Depends(require_mutation_admission)])
def save_relay_host(payload: RelayHostSettings, _: None = Depends(require_token), operation_id: str | None = Header(default=None, alias='X-Operation-ID')):
    return start_relay_mutation('relay-host-save', payload.model_dump(), operation_id)


@app.post('/api/network/relays/{host_id}/update', status_code=202, dependencies=[Depends(require_mutation_admission)])
def update_relay_agent(host_id: str, payload: RelayAgentUpdate, _: None = Depends(require_token), operation_id: str | None = Header(default=None, alias='X-Operation-ID')):
    return start_relay_mutation('relay-agent-update', {**payload.model_dump(), 'host_id': host_id}, operation_id)


@app.put('/api/network/relays/{host_id}/private-transport', status_code=202, dependencies=[Depends(require_mutation_admission)])
def configure_relay_private_transport(host_id: str, payload: RelayPrivateTransport, _: None = Depends(require_token), operation_id: str | None = Header(default=None, alias='X-Operation-ID')):
    return start_relay_mutation('relay-private-transport', {**payload.model_dump(), 'host_id': host_id}, operation_id)


@app.put('/api/network/relays/{host_id}/activation', status_code=202, dependencies=[Depends(require_mutation_admission)])
def configure_relay_activation(host_id: str, payload: RelayActivation, _: None = Depends(require_token), operation_id: str | None = Header(default=None, alias='X-Operation-ID')):
    return start_relay_mutation('relay-host-activation', {**payload.model_dump(), 'host_id': host_id}, operation_id)


@app.put('/api/network/relays/reconnect', status_code=202)
def reconnect_relay_host(payload: RelayHostSettings, _: None = Depends(require_token), operation_id: str | None = Header(default=None, alias='X-Operation-ID')):
    if not payload.id:
        raise HTTPException(status_code=422, detail='Выберите существующий узел для восстановления подключения')
    return start_relay_mutation('relay-reconnect', payload.model_dump(), operation_id)


@app.delete('/api/network/relays/{host_id}', status_code=202, dependencies=[Depends(require_mutation_admission)])
def delete_relay_host(host_id: str, _: None = Depends(require_token), operation_id: str | None = Header(default=None, alias='X-Operation-ID'), expected_revision: str | None = Header(default=None, alias='If-Match'), local_only: bool = False):
    payload = {'host_id': host_id, 'expected_revision': expected_revision}
    if local_only:
        payload['local_only'] = True
    return start_relay_mutation('relay-host-delete', payload, operation_id)


@app.delete('/api/network/relays/{host_id}/address', status_code=202, dependencies=[Depends(require_mutation_admission)])
def delete_relay_address(host_id: str, address: str, restore: bool = False, _: None = Depends(require_token), operation_id: str | None = Header(default=None, alias='X-Operation-ID'), expected_revision: str | None = Header(default=None, alias='If-Match')):
    return start_relay_mutation('relay-address-delete', {'host_id': host_id, 'address': address, 'restore': restore, 'expected_revision': expected_revision}, operation_id)


@app.post('/api/network/relays/{host_id}/routes', status_code=202, dependencies=[Depends(require_mutation_admission)])
def add_relay_route(host_id: str, payload: RelayRouteSettings, _: None = Depends(require_token), operation_id: str | None = Header(default=None, alias='X-Operation-ID')):
    return start_relay_mutation('relay-route-create', {**payload.model_dump(), 'host_id': host_id}, operation_id)


@app.delete('/api/network/relays/{host_id}/routes/{route_id}', status_code=202, dependencies=[Depends(require_mutation_admission)])
def delete_relay_route(host_id: str, route_id: str, agent_revision: int, _: None = Depends(require_token), operation_id: str | None = Header(default=None, alias='X-Operation-ID'), expected_revision: str | None = Header(default=None, alias='If-Match')):
    return start_relay_mutation('relay-route-delete', {'host_id': host_id, 'route_id': route_id, 'agent_revision': agent_revision, 'expected_revision': expected_revision}, operation_id)


@app.post('/api/network/relays/reconcile', status_code=202)
def reconcile_relay(_: None = Depends(require_token), operation_id: str | None = Header(default=None, alias='X-Operation-ID')):
    return start_relay_mutation('relay-reconcile', {}, operation_id)


@app.post('/api/network/relays/resume', status_code=202)
def resume_relay(payload: RelayRecoverySettings, _: None = Depends(require_token), operation_id: str | None = Header(default=None, alias='X-Operation-ID')):
    return start_relay_mutation('relay-resume', payload.model_dump(), operation_id)


@app.post('/api/clients/relay', status_code=202, dependencies=[Depends(require_active_client_api), Depends(require_mutation_admission)])
def create_relay_client(payload: RelayClientCreate, _: None = Depends(require_token), operation_id: str | None = Header(default=None, alias='X-Operation-ID')):
    if payload.protocol == 'ikev2' or not payload.settings.relay_host_id or payload.settings.channel_mode != 'direct':
        raise HTTPException(status_code=422, detail='Протокол несовместим с выбранным Relay')
    try:
        ComponentRegistry(DATA_DIR).require_managed(payload.protocol)
    except RegistryError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return start_relay_mutation('relay-client-create', {'client': payload.model_dump(exclude={'expected_revision'}), 'expected_revision': payload.expected_revision}, operation_id)


@app.get('/api/clients/relay/{result_id}', dependencies=[Depends(require_active_client_api)])
def relay_client_result(result_id: str, _: None = Depends(require_token)):
    try:
        return JSONResponse(relay_client_creation.read_result(sys.modules[__name__], result_id), headers={'Cache-Control': 'no-store'})
    except (ValueError, OSError):
        raise HTTPException(status_code=404, detail='Результат подключения недоступен') from None


@app.post('/api/clients/relay/{result_id}/resume', status_code=202, dependencies=[Depends(require_active_client_api), Depends(require_mutation_admission)])
def resume_relay_client(result_id: str, payload: RelayClientResume, _: None = Depends(require_token), operation_id: str | None = Header(default=None, alias='X-Operation-ID')):
    try:
        if not relay_client_creation.read_result(sys.modules[__name__], result_id).get('can_resume'):
            raise ValueError('Создание клиента нельзя повторять')
    except (ValueError, OSError):
        raise HTTPException(status_code=409, detail='Нет подтверждённого результата создания клиента для продолжения') from None
    return start_relay_mutation('relay-client-resume', {'result_id': result_id, 'expected_revision': payload.expected_revision}, operation_id)


def prepare_relay_probe(route, host, consumer_id):
    if host.get('enabled', True) is False:
        raise network_probe.ProbeUnavailable('Relay отключён; проверки адреса приостановлены')
    if not consumer_id.startswith('mihomo:'):
        raise network_probe.ProbeUnavailable('PRO использует только подключения подписки Mihomo')
    from dataclasses import replace
    import copy
    if (route['target_ip'] != PUBLIC_IPV4 and not route.get('cdn_domain')) or not consumer_id:
        raise network_probe.ProbeUnavailable('Origin или consumer маршрута не совпадает с текущим VPS')
    def plans():
        registry = read_route_registry()
        for binding in registry['bindings']:
            if binding.get('state') != 'active':
                continue
            try:
                plan, _ = prepare_network_probe(binding, consumer_id)
                yield plan
            except (ValueError, OSError, HTTPException):
                continue
    for plan in plans():
        if route.get('cdn_domain'):
            if (plan.consumer_id == consumer_id and plan.relay_route_id == route['id'] and plan.relay_host_id == host['id']
                    and plan.relay_target_domain == route['cdn_domain']):
                return replace(plan, binding_id=route['id'])
            continue
        if plan.consumer_id != consumer_id or plan.port != route['target_port'] or route['transport'] != ('udp' if plan.engine == 'singbox' else 'tcp'):
            continue
        if plan.relay_host_id:
            if plan.relay_host_id != host['id']:
                continue
            # A public CDN nonce proves the consumer chain and the agent source,
            # but cannot identify which ingress port CF chose. Do not attribute
            # that evidence to this exact Relay rule without CF configuration.
            raise network_probe.ProbeUnavailable('CDN через Relay проверяется по CDN-домену в ROUTES; отдельный ingress-порт агента этим не подтверждается')
        address = relay_control().client(host).host
        client = copy.deepcopy(plan.client)
        if plan.engine == 'xray':
            client['settings']['servers' if client.get('protocol') == 'trojan' else 'vnext'][0].update(address=address, port=route['listen_port'])
        else:
            client.update(server=address, server_port=route['listen_port'])
        fingerprint = hashlib.sha256(json.dumps([plan.fingerprint, route['id'], address, route['listen_port'], route['target_ip'], host['certificate_sha256']], sort_keys=True).encode()).hexdigest()
        return replace(plan, binding_id=route['id'], address=address, port=route['listen_port'], client=client, fingerprint=fingerprint)
    raise network_probe.ProbeUnavailable('Для этого маршрута и consumer пока нет поддержанной нативной проверки')


def perform_relay_probe(payload):
    control = relay_control()
    control.require_clear()
    registry = control.checked(payload['expected_revision'])
    host = control.host(registry, payload['host_id'])
    route = next(item for item in registry['routes'] if item['id'] == payload['route_id'] and item['host_id'] == host['id'])
    def remote_current():
        observed = relay_manager.route_snapshot(control.client(host).request('GET', '/v1/routes'))
        actual = next((item for item in observed['items'] if item['id'] == route['id']), None)
        return actual and actual['state'] == 'listening' and relay_manager.same_route(actual, route)
    if not remote_current():
        raise ValueError('Listener relay не подтверждён')
    mode = payload.get('mode', 'exchange')
    prepare = prepare_relay_media_probe if mode == 'media' else prepare_relay_probe
    check = {'state': 'unknown', 'consumer_id': payload['consumer_id'], 'checked_at': datetime.now(timezone.utc).isoformat(), 'vantage_point': 'server', 'mode': mode}
    try:
        plan = prepare(route, host, payload['consumer_id'])
        key = network_probe.evidence_key(DATA_DIR, create=True)
        check['plan_seal'] = network_probe.plan_seal(plan, key)
        if mode == 'media':
            result = relay_device_test.execute_server(sys.modules[__name__], route, host, payload['consumer_id'])
        else:
            result = execute_network_probe(plan)
        after = prepare(route, host, payload['consumer_id'])
        if network_probe.plan_seal(after, key) == check['plan_seal'] and remote_current():
            check['state'] = 'ready' if result.get('state') in ('verified', 'ready') else 'failed' if result.get('state') == 'failed' else 'unknown'
            check.update({key: result[key] for key in ('reason', 'verified_bytes', 'range_checks', 'seconds', 'measurement', 'cleanup_state', 'measurement_id') if key in result})
            if mode == 'media':
                import relay_path_health
                relay_path_health.observe(control, host, plan, result)
        else:
            check['reason'] = 'configuration_changed'
    except (OSError, ValueError, HTTPException, relay_manager.AgentAPIError, subprocess.SubprocessError):
        check['reason'] = 'unsupported_or_unavailable'
    check['checked_at'] = datetime.now(timezone.utc).isoformat()
    route['check'] = check
    control.write(registry)
    if mode == 'media' and check['state'] != 'ready':
        raise HTTPException(status_code=409, detail='Медиатест не подтвердил работоспособность подключения. Причина и время проверки сохранены в ROUTES.')


@app.post('/api/network/relays/{host_id}/routes/{route_id}/check', status_code=202, dependencies=[Depends(require_mutation_admission)])
def check_relay_route(host_id: str, route_id: str, consumer_id: str, mode: Literal['exchange', 'media'] = 'exchange', _: None = Depends(require_token), operation_id: str | None = Header(default=None, alias='X-Operation-ID'), expected_revision: str | None = Header(default=None, alias='If-Match')):
    return start_relay_mutation('relay-route-check', {'host_id': host_id, 'route_id': route_id, 'consumer_id': consumer_id, 'expected_revision': expected_revision, 'mode': mode}, operation_id)


def prepare_relay_media_probe(route, host, consumer_id):
    if host.get('enabled', True) is False:
        raise network_probe.ProbeUnavailable('Relay отключён; проверки адреса приостановлены')
    if not consumer_id.startswith('mihomo:'):
        raise network_probe.ProbeUnavailable('PRO использует только подключения подписки Mihomo')
    return relay_test_peer.base_plan(sys.modules[__name__], route, host, consumer_id)


def execute_relay_media_probe(plan, *, directory=None):
    if plan.client.get('type') == 'wireguard' and not plan.server_behavior.get('diagnostic_peer'):
        raise network_probe.ProbeUnavailable('Для WG/AWG требуется отдельный временный peer')
    if plan.engine == 'mihomo':
        binary = DATA_DIR / 'mihomo' / 'bin' / 'mihomo'
    elif plan.engine == 'singbox':
        binary = next((path for path in (Path('/usr/local/bin/sing-box'), TUIC_BIN) if path.is_file()), TUIC_BIN)
    else:
        binary = '/usr/local/lib/vps-control-mihomo-reality/xray' if plan.producer == 'mihomo_vless' else XRAY_BIN
    return relay_media.execute(plan, str(binary), work_root=directory)


@app.post('/api/network/relays/{host_id}/routes/{route_id}/device-tests', status_code=202, dependencies=[Depends(require_mutation_admission)])
def start_relay_device_test(host_id: str, route_id: str, consumer_id: str, _: None = Depends(require_token), operation_id: str | None = Header(default=None, alias='X-Operation-ID'), expected_revision: str | None = Header(default=None, alias='If-Match')):
    return start_relay_mutation('relay-device-test-start', {'host_id': host_id, 'route_id': route_id, 'consumer_id': consumer_id, 'expected_revision': expected_revision}, operation_id)


@app.get('/api/network/relays/{host_id}/routes/{route_id}/device-tests/{test_id}/kit')
def get_relay_device_test_kit(host_id: str, route_id: str, test_id: str, _: None = Depends(require_token)):
    try:
        return JSONResponse(relay_device_test.kit(sys.modules[__name__], host_id, route_id, test_id), headers={'Cache-Control': 'no-store'})
    except (ValueError, OSError, KeyError):
        raise HTTPException(status_code=409, detail='Комплект теста ещё не готов или уже истёк. Обновите ROUTES.') from None


@app.post('/api/network/relays/{host_id}/routes/{route_id}/device-tests/{test_id}/report', status_code=202, dependencies=[Depends(require_mutation_admission)])
def report_relay_device_test(host_id: str, route_id: str, test_id: str, payload: RelayDeviceReport, _: None = Depends(require_token), operation_id: str | None = Header(default=None, alias='X-Operation-ID'), expected_revision: str | None = Header(default=None, alias='If-Match')):
    return start_relay_mutation('relay-device-test-report', {'host_id': host_id, 'route_id': route_id, 'test_id': test_id, 'report': payload.model_dump(), 'expected_revision': expected_revision}, operation_id)


@app.delete('/api/network/relays/{host_id}/routes/{route_id}/device-tests/{test_id}', status_code=202, dependencies=[Depends(require_mutation_admission)])
def cancel_relay_device_test(host_id: str, route_id: str, test_id: str, _: None = Depends(require_token), operation_id: str | None = Header(default=None, alias='X-Operation-ID'), expected_revision: str | None = Header(default=None, alias='If-Match')):
    return start_relay_mutation('relay-device-test-cancel', {'host_id': host_id, 'route_id': route_id, 'test_id': test_id, 'expected_revision': expected_revision}, operation_id)


@app.post('/api/network/relays/{host_id}/routes/{route_id}/export')
def export_relay_config(host_id: str, route_id: str, payload: RelayExportRequest, _: None = Depends(require_token)):
    import relay_export
    try:
        control = relay_control()
        control.require_clear()
        registry = control.read()
        host = control.host(registry, host_id)
        route = next(item for item in registry['routes'] if item['id'] == route_id and item['host_id'] == host_id)
        remote = relay_manager.route_snapshot(control.client(host).request('GET', '/v1/routes'))
        actual = next((item for item in remote['items'] if item['id'] == route_id), None)
        if not actual or actual['state'] != 'listening' or not relay_manager.same_route(actual, route):
            raise ValueError('Listener relay не подтверждён; сначала обновите состояние')
        config, count = relay_export.rewrite(payload.config, route, host.get('client_address') or control.client(host).host,
                                            relay_origin_hosts())
        return JSONResponse({'config': config, 'replaced': count}, headers={'Cache-Control': 'no-store'})
    except (ValueError, StopIteration, OSError, relay_manager.AgentAPIError):
        raise HTTPException(status_code=422, detail='Не удалось подготовить relay-копию. Нужен нативный файл одного подключения с адресом и портом текущего origin и совместимым TCP/UDP транспортом') from None


@app.put("/api/network/endpoints", status_code=202, dependencies=[Depends(require_mutation_admission)])
def submit_network_settings(payload: NetworkEndpointSettings, _: None = Depends(require_token), operation_id: str | None = Header(default=None, alias="X-Operation-ID")) -> dict:
    return start_network_mutation("network-settings", payload.model_dump(), operation_id)


@app.delete("/api/network/endpoints/{kind}/{domain}", status_code=202, dependencies=[Depends(require_mutation_admission)])
def submit_network_delete(kind: Literal["cdn", "tls_relay", "udp_relay"], domain: str, _: None = Depends(require_token), operation_id: str | None = Header(default=None, alias="X-Operation-ID"), expected_revision: str | None = Header(default=None, alias="If-Match")) -> dict:
    return start_network_mutation("network-delete", {"kind": kind, "domain": domain.strip().lower(), "expected_revision": expected_revision}, operation_id)


@app.post("/api/dns/recover", status_code=202)
def submit_dns_recovery(_: None = Depends(require_token), operation_id: str | None = Header(default=None, alias="X-Operation-ID")) -> dict:
    return start_network_mutation("dns-recover", {}, operation_id)


def require_dns_management(settings: DnsSettingsUpdate) -> None:
    images = protocol_image_manifests()
    for component, field in (("wg", "apply_wg"), ("awg", "apply_awg"), ("shadowsocks", "apply_shadowsocks"), ("vless-reality-xhttp", "apply_vrx"), ("openvpn", "apply_openvpn"), ("ikev2", "apply_ikev2")):
        if getattr(settings, field) and component in images and images[component]["component_state"]["installation"]["state"] != "not_installed":
            require_owned_components(component)


@app.put("/api/dns/settings", status_code=202, dependencies=[Depends(require_active_client_api), Depends(require_mutation_admission)])
def submit_dns_settings(payload: DnsSettingsUpdate, _: None = Depends(require_token), operation_id: str | None = Header(default=None, alias="X-Operation-ID")) -> dict:
    if not (operation_id and replay_application_operation(operation_id)):
        require_dns_management(payload)
    return start_network_mutation("dns-settings", payload.model_dump(), operation_id)


def update_network_endpoints(payload: NetworkEndpointSettings, _: None = Depends(require_token)) -> dict:
    raw = payload.model_dump()
    settings: dict[str, object] = {key: str(raw.get(key, "") or "").strip().lower() for key in ("cdn_domain", "tls_relay_domain", "udp_relay_domain")}
    for key, list_key in (("cdn_domain", "cdn_domains"), ("tls_relay_domain", "tls_relay_domains"), ("udp_relay_domain", "udp_relay_domains")):
        raw_values = raw.get(list_key) or ([settings[key]] if settings[key] else [])
        values = list(dict.fromkeys(str(value or "").strip().lower() for value in raw_values if str(value or "").strip()))
        label = "CDN" if key == "cdn_domain" else "TLS relay" if key == "tls_relay_domain" else "UDP relay"
        if not all((valid_hostname(value) if key == "cdn_domain" else valid_network_endpoint(value)) for value in values):
            raise HTTPException(status_code=422, detail=f"Укажите корректные адреса для {label}")
        settings[list_key] = values
        settings[key] = values[0] if values else ""
    for label, value in (("CDN", settings["cdn_domain"]), ("TLS relay", settings["tls_relay_domain"]), ("UDP relay", settings["udp_relay_domain"])):
        valid = valid_hostname(value) if label == "CDN" else valid_network_endpoint(value)
        if value and not valid:
            raise HTTPException(status_code=422, detail=f"Укажите корректный домен или IP для {label}")
    # A configured CDN endpoint is also the VLESS origin route on this VPS.
    # Relay endpoints only need to be consumed during client export; their
    # remote edge host is intentionally outside this node's control plane.
    cdn_domain = settings["cdn_domain"]
    # An unchanged registry address must not enable or repair a native CDN listener
    # while editing TLS/UDP (or an additional CDN address).
    cdn_changed = cdn_domain != read_network_endpoint_settings()["cdn_domain"]
    if cdn_changed and cdn_domain and VLESS_CONFIG.exists() and VLESS_ENV.exists():
        reality = dict(line.split("=", 1) for line in VLESS_ENV.read_text(encoding="utf-8").splitlines() if "=" in line)
        previous_domain = reality.get("CDN_DOMAIN", "").strip().lower()
        if previous_domain and previous_domain != cdn_domain and endpoint_connection_usages("cdn", previous_domain):
            raise HTTPException(status_code=409, detail="Текущий CDN используется подключениями. Смена общего listener требует перехода подключений; сохраните прежний основной адрес")
        if reality.get("CDN_DOMAIN", "").strip().lower() != cdn_domain or reality.get("CDN_ENABLED") != "yes":
            require_owned_components("vless-reality-xhttp")
            update_protocol_settings(
                "vless-reality-xhttp",
                ProtocolSettingsUpdate(cdn_enabled=True, cdn_domain=cdn_domain),
                None,
            )
    write_network_endpoint_settings(settings)
    return network_status()


@app.get('/api/network/endpoints/check-targets')
def get_network_check_targets(kind: Literal['cdn', 'tls_relay', 'udp_relay'], domain: str, _: None = Depends(require_token)):
    domain = domain.strip().lower()
    if not (valid_hostname(domain) if kind == 'cdn' else valid_network_endpoint(domain)):
        raise HTTPException(status_code=422, detail='Некорректный адрес')
    try:
        state = json.loads(MIHOMO_STATE_FILE.read_text(encoding='utf-8')) if MIHOMO_STATE_FILE.exists() else {}
        modules = state.get('modules', {})
        profiles_path = DATA_DIR / 'mihomo' / 'profiles.json'
        profiles = json.loads(profiles_path.read_text(encoding='utf-8')) if profiles_path.exists() else []
        if not isinstance(modules, dict) or not isinstance(profiles, list):
            raise ValueError('Invalid component inventory')
        items = network_check_targets.targets(protocol_image_manifests(include_versions=False), modules,
            network_consumers(), [], profiles, kind, domain)
        return {'kind': kind, 'domain': domain, 'items': [item for item in items if item['owner'] == 'mihomo'],
                'observation': network_endpoint_check(kind, domain, include_saved=False)}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        raise HTTPException(status_code=503, detail='Не удалось определить все установленные компоненты') from None


@app.post("/api/network/endpoints/check", dependencies=[Depends(require_mutation_admission)])
def check_network_endpoint(payload: NetworkEndpointCheck, _: None = Depends(require_token)) -> dict:
    domain = payload.domain.strip().lower()
    valid = valid_hostname(domain) if payload.kind == "cdn" else valid_network_endpoint(domain)
    if not valid:
        raise HTTPException(status_code=422, detail="Укажите корректный домен или IP без схемы https:// и порта")
    check_id = uuid.uuid4().hex
    try:
        with application_operation.locked(DATA_DIR):
            prepared_settings = json.loads(NETWORK_ENDPOINTS_FILE.read_text(encoding="utf-8")) if NETWORK_ENDPOINTS_FILE.exists() else read_network_endpoint_settings()
            prepared_registry = network_routes.migrate(prepared_settings)
            target = next((item for item in prepared_registry["bindings"]
                           if item.get("kind") == payload.kind and item.get("address") == domain
                           and item.get("state") == "active"), None)
    except (OSError, ValueError, json.JSONDecodeError, TypeError) as exc:
        raise HTTPException(status_code=503, detail="Не удалось подготовить проверку маршрута") from exc
    result = network_endpoint_check(payload.kind, domain, include_saved=False)
    result.update(check_id=check_id, checked_at=datetime.now(timezone.utc).isoformat())
    result["consumers"] = [{"id": item["id"], "label": item.get("label", item["id"])} for item in network_consumers()
                           if item.get("kind") == payload.kind and item.get("address") == domain]
    if payload.consumer_id:
        result["consumer_id"] = payload.consumer_id
    plan = None
    sources = None
    if target:
        result.update(binding_id=target["id"], desired_revision=target["desired_revision"],
                      checked_revision=target["desired_revision"])
        try:
            with application_operation.locked(DATA_DIR):
                plan, sources = prepare_network_probe(target, payload.consumer_id)
            execution = execute_network_probe(plan)
            result["probe"] = {**plan.summary(), **execution}
            result["consumer_id"] = plan.consumer_id
            if execution["state"] == "verified":
                label = next((item["label"] for item in result["consumers"] if item["id"] == plan.consumer_id), plan.consumer_id)
                result.update(status="ready", ready=True, verification="end_to_end",
                              message=f"Подключение «{label}» ({plan.transport}) проверено с VPS; доступность из сети пользователя требует отдельной проверки",
                              proof={**execution, **plan.evidence(network_probe.evidence_key(NETWORK_ENDPOINTS_FILE.parent, create=True))})
            else:
                result.update(status="warning" if execution["state"] == "failed" else "unchecked",
                              ready=False, message=execution["message"])
        except network_probe.ProbeUnavailable as exc:
            result["probe"] = {"state": "unavailable", "message": str(exc)}
            result.update(status="unresolved" if not result["resolved"] else "unchecked", ready=False)
            result["message"] = "Сначала создайте подключение к настроенному маршруту, затем проверьте его в разделе «Сеть»" if not payload.consumer_id else str(exc)
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            result["probe"] = {"state": "unavailable", "message": "Конфигурация существующего подключения недоступна для проверки"}
    else:
        return result
    try:
        with application_operation.locked(DATA_DIR):
            settings = json.loads(NETWORK_ENDPOINTS_FILE.read_text(encoding="utf-8")) if NETWORK_ENDPOINTS_FILE.exists() else read_network_endpoint_settings()
            if result["ready"]:
                try:
                    current_binding = network_routes.active_binding(network_routes.migrate(settings), payload.kind, domain)
                    current_plan, current_sources = prepare_network_probe(current_binding, plan.consumer_id)
                    current = sources == current_sources and network_probe.same_plan(plan, current_plan)
                except (OSError, ValueError, TypeError, KeyError, AttributeError):
                    current = False
                if not current:
                    result.update(status="stale", ready=False, verification="dns_only",
                                  message="Маршрут, listener или credentials изменились во время проверки; повторите проверку")
                    result["probe"]["state"] = "stale"
                    result.pop("proof", None)
            recorded_result = {**result, "binding_id": target["id"]}
            registry = network_routes.record_check(network_routes.migrate(settings), payload.kind, domain, recorded_result)
            settings["route_registry"] = registry
            application_operation.atomic_json(NETWORK_ENDPOINTS_FILE, settings)
            saved = next((item.get("check", {}) for item in registry["bindings"]
                          if item.get("id") == target["id"]), {})
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        # A check result is useful even for a legacy/unregistered address, but a
        # corrupt registry must remain visible instead of being replaced.
        if isinstance(exc, ValueError) and str(exc) == "Unknown route binding":
            result.update(status="stale", ready=False,
                          message="Маршрут изменился во время проверки; запустите новую проверку")
            return result
        raise HTTPException(status_code=503, detail="Не удалось сохранить результат проверки маршрута") from exc
    if saved.get("check_id") == check_id:
        result.update(status=("unchecked" if saved.get("state") == "unknown" else saved.get("state", result["status"])),
                      ready=bool(saved.get("ready")), failed_checks=int(saved.get("failed_checks", 0)),
                      message=saved.get("reason") or result["message"])
    else:
        result.update(status="stale", ready=False,
                      message="Маршрут изменился во время проверки; запустите новую проверку")
    return result


def delete_network_endpoint(kind: Literal["cdn", "tls_relay", "udp_relay"], domain: str, _: None = Depends(require_token)) -> dict:
    domain = domain.strip().lower()
    if kind in {"cdn", "tls_relay"}:
        require_route_management()
    key_by_kind = {"cdn": "cdn_domain", "tls_relay": "tls_relay_domain", "udp_relay": "udp_relay_domain"}
    list_key = f"{key_by_kind[kind]}s" if kind != "tls_relay" else "tls_relay_domains"
    settings = read_network_endpoint_settings()
    # Keep a retirement marker only while an existing client still references
    # the endpoint. Once the last reference is gone, an explicit delete must
    # also remove the old marker; otherwise Network renders the same domain
    # again as an obsolete route and it can never disappear from the panel.
    if endpoint_connection_usages(kind, domain):
        remember_network_endpoint_retirement(kind, domain)
    else:
        forget_network_endpoint_retirement(kind, domain)
    values = [str(value) for value in (settings.get(list_key) or []) if str(value).strip().lower() != domain]
    settings[list_key] = values
    settings[key_by_kind[kind]] = values[0] if values else ""
    # Registry + removed admission are committed together. Consumers and local
    # listeners remain untouched; external forwarding requires explicit teardown.
    write_network_endpoint_settings(settings)
    return network_status()


def security_route_interface(destination: str) -> str:
    lines = run("ip", "-o", "-4", "route", "show", destination, check=True).splitlines()
    if not lines:
        return ""
    parts = lines[0].split()
    if parts and parts[0] in {"blackhole", "unreachable", "prohibit", "throw"}:
        return ""
    if "dev" not in parts or parts.index("dev") + 1 >= len(parts):
        raise HTTPException(status_code=503, detail="Incomplete route security observation")
    interface = parts[parts.index("dev") + 1]
    if not re.fullmatch(r"[A-Za-z0-9_.:@-]+", interface):
        raise HTTPException(status_code=503, detail="Invalid route interface observation")
    return interface


def security_iptables_rule(*arguments: str) -> bool:
    try:
        result = subprocess.run(arguments, capture_output=True, text=True, timeout=8, check=False)
        if result.returncode == 0:
            return True
        if result.returncode == 1 and "Bad rule (does a matching rule exist in that chain?)" in result.stderr:
            return False
        if result.returncode == 1 and re.search(r"No chain/target/match by that name|chain.*does not exist", result.stderr, re.IGNORECASE):
            # A -C error can refer to a chain, target or match. Confirm the chain
            # itself is absent with a read having no target/match arguments.
            prefix = [arguments[0]]
            if "-t" in arguments:
                index = arguments.index("-t")
                prefix.extend(arguments[index:index + 2])
            chain = arguments[arguments.index("-C") + 1]
            missing = subprocess.run([*prefix, "-S", chain], capture_output=True, text=True, timeout=8, check=False)
            if missing.returncode == 1 and re.search(r"No chain/target/match by that name|chain.*does not exist", missing.stderr, re.IGNORECASE):
                return False
    except (OSError, subprocess.TimeoutExpired):
        pass
    raise HTTPException(status_code=503, detail="Firewall rule observation unavailable")


def security_user_accounts() -> tuple[list[str], list[str]]:
    accounts = [line.split(":") for line in run("getent", "passwd", check=True).splitlines()]
    groups = [line.split(":") for line in run("getent", "group", check=True).splitlines()]
    if not accounts or not groups or any(len(row) != 7 or not row[0] or not row[2].isdecimal() or not row[3].isdecimal() for row in accounts) \
            or any(len(row) != 4 or not row[0] or not row[2].isdecimal() for row in groups):
        raise HTTPException(status_code=503, detail="Invalid account security observation")
    sudo_groups = [row for row in groups if row[0] == "sudo"]
    if len(sudo_groups) > 1:
        raise HTTPException(status_code=503, detail="Conflicting administrator group observation")
    sudo_users = []
    if sudo_groups:
        group = sudo_groups[0]
        sudo_users = group[3].split(",") if group[3] else []
        if any(not name or name != name.strip() for name in sudo_users):
            raise HTTPException(status_code=503, detail="Invalid administrator group observation")
        sudo_users.extend(row[0] for row in accounts if row[3] == group[2])
    login_users = [row[0] for row in accounts if not re.search(r"(nologin|false)$", row[6])]
    return list(dict.fromkeys(sudo_users)), list(dict.fromkeys(login_users))


def security_apparmor() -> dict:
    if not Path("/sys/module").is_dir():
        raise HTTPException(status_code=503, detail="Kernel module security observation unavailable")
    enabled_file = Path("/sys/module/apparmor/parameters/enabled")
    try:
        enabled_file.stat()
        enabled = enabled_file.read_text().strip().lower()
    except FileNotFoundError:
        return {"active": False, "profiles": 0}
    except OSError:
        raise HTTPException(status_code=503, detail="AppArmor module observation unavailable") from None
    if enabled not in ("y", "n"):
        raise HTTPException(status_code=503, detail="Invalid AppArmor module observation")
    if enabled == "n":
        return {"active": False, "profiles": 0}
    try:
        result = subprocess.run(["aa-status", "--profiled"], capture_output=True, text=True, timeout=8, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise HTTPException(status_code=503, detail="AppArmor profile observation unavailable") from None
    profiles = result.stdout.strip()
    # aa-status uses exit 2 for enabled AppArmor with no loaded policy.
    if result.returncode not in (0, 2) or not profiles.isascii() or not profiles.isdecimal() \
            or (result.returncode == 2 and profiles != "0"):
        raise HTTPException(status_code=503, detail="Incomplete AppArmor profile observation")
    return {"active": True, "profiles": int(profiles)}


def ssh_listener_state(listeners: list[str]) -> tuple[bool, bool]:
    listening = False
    non_loopback = False
    for line in listeners:
        parts = line.split()
        if parts and parts[0].upper() == "LISTEN":
            parts.insert(0, "tcp")  # ss selecting only TCP omits the Netid column.
        if not parts or parts[0].lower() not in ("tcp", "tcp6"):
            continue
        if len(parts) < 6 or parts[1].upper() != "LISTEN":
            raise HTTPException(status_code=503, detail="Invalid TCP listener observation")
        host, separator, port = parts[4].rpartition(":")
        if not separator or not port.isdecimal() or not 0 <= int(port) <= 65535:
            raise HTTPException(status_code=503, detail="Invalid TCP listener address observation")
        if port != "22":
            continue
        listening = True
        host = host.strip("[]")
        if host == "*":
            non_loopback = True
        else:
            try:
                address = ipaddress.ip_address(host)
            except ValueError:
                raise HTTPException(status_code=503, detail="Invalid SSH listener address observation") from None
            mapped = getattr(address, "ipv4_mapped", None)
            non_loopback = non_loopback or not (mapped or address).is_loopback
    return listening, non_loopback


def security_kernel_settings() -> dict[str, int]:
    limits = {
        "net.ipv4.ip_forward": 1,
        "net.ipv4.tcp_syncookies": 2,
        "net.ipv4.conf.all.rp_filter": 2,
        "net.ipv4.conf.all.accept_redirects": 1,
        "net.ipv4.conf.default.accept_redirects": 1,
        "net.ipv4.conf.all.send_redirects": 1,
        "net.ipv4.conf.default.send_redirects": 1,
        "net.ipv4.conf.all.accept_source_route": 1,
        "net.ipv4.conf.default.accept_source_route": 1,
        "kernel.dmesg_restrict": 1,
    }
    lines = run("sysctl", "-n", *limits, check=True).splitlines()
    if len(lines) != len(limits):
        raise HTTPException(status_code=503, detail="Incomplete kernel security observation")
    values = {}
    for (key, maximum), line in zip(limits.items(), lines):
        value = line.strip()
        if value not in {str(number) for number in range(maximum + 1)}:
            raise HTTPException(status_code=503, detail="Invalid kernel security observation")
        values[key] = int(value)
    return values


def security_ssh_settings() -> tuple[dict[str, str], list[str]]:
    values = {}
    listen_addresses = []
    expected = {
        "passwordauthentication": {"yes", "no"},
        "permitrootlogin": {"yes", "no", "prohibit-password", "without-password", "forced-commands-only"},
        "x11forwarding": {"yes", "no"},
        "allowtcpforwarding": {"yes", "no", "all", "local", "remote"},
    }
    for line in run("/usr/sbin/sshd", "-T", check=True).splitlines():
        parts = line.split(maxsplit=1)
        if len(parts) != 2:
            raise HTTPException(status_code=503, detail="Invalid SSH security observation")
        key, value = parts
        if key == "listenaddress":
            listen_addresses.append(value)
        elif (key in expected or key == "maxauthtries") and key in values and values[key] != value:
            raise HTTPException(status_code=503, detail="Conflicting SSH security observation")
        else:
            values[key] = value
    if any(values.get(key) not in allowed for key, allowed in expected.items()):
        raise HTTPException(status_code=503, detail="Incomplete SSH security observation")
    max_auth_tries = values.get("maxauthtries", "")
    if not max_auth_tries.isascii() or not max_auth_tries.isdecimal():
        raise HTTPException(status_code=503, detail="Invalid SSH authentication limit observation")
    return values, listen_addresses


@app.get("/api/security")
def security(_: None = Depends(require_token)) -> dict:
    ssh_journal = run("journalctl", "--since", "24 hours ago", "-u", "ssh", "-u", "sshd", "--no-pager", check=True).splitlines()
    failed = sum(bool(re.search(r"Failed password|Invalid user|authentication failure", line)) for line in ssh_journal)
    accepted = sum("Accepted " in line for line in ssh_journal)
    listeners = run("ss", "-Hlntup", check=True).splitlines()
    ufw_config = Path("/etc/ufw/ufw.conf")
    ufw_rules_file = Path("/etc/ufw/user.rules")
    ufw_enabled = (
        ufw_config.exists()
        and any(line.strip() == "ENABLED=yes" for line in ufw_config.read_text(encoding="utf-8").splitlines())
    )
    ufw_rules = (
        [line.removeprefix("### tuple ###").strip() for line in ufw_rules_file.read_text(encoding="utf-8").splitlines()
         if line.startswith("### tuple ###")]
        if ufw_rules_file.exists()
        else []
    )
    ssh_values, ssh_listen_addresses = security_ssh_settings()
    updates_state = update_status()
    sudo_users, login_users = security_user_accounts()
    fail2ban_active = observed_active(observe_service("fail2ban.service"))
    fail2ban_output = ""
    if fail2ban_active is True:
        try:
            fail2ban_output = run("fail2ban-client", "status", "sshd", check=True)
        except HTTPException:
            pass  # Missing jail observation remains unknown, not a count of zero.
    currently_banned = re.search(r"Currently banned:\s*(\d+)", fail2ban_output)
    total_banned = re.search(r"Total banned:\s*(\d+)", fail2ban_output)
    apparmor = security_apparmor()
    ssh_active = observed_active(ssh_observation(observe_service("ssh.service"), observe_service("ssh.socket")))
    ufw_active = observed_active(observe_service("ufw.service"))
    ssh_listening, ssh_non_loopback = ssh_listener_state(listeners)
    ssh_active_connections = len(run(
        "ss", "-Htn", "state", "established", "( sport = :22 )", check=True,
    ).splitlines())
    ssh_public_rule = False
    for rule in ufw_rules:
        parts = rule.split()
        if len(parts) >= 6 and parts[0] == "allow" and parts[1] in ("tcp", "any") and parts[2] == "22":
            if parts[3] in ("0.0.0.0/0", "::/0") and parts[5] in ("0.0.0.0/0", "::/0") \
                    and not any(part.startswith("in_") for part in parts):
                ssh_public_rule = True
                break
    # A positive public allow is risk evidence. Its absence cannot prove that
    # every filtering layer denies access, especially while UFW is disabled.
    ssh_publicly_allowed = False if not ssh_listening or not ssh_non_loopback else (
        True if ssh_active is True and ufw_enabled and ufw_active is True and ssh_public_rule else None
    )
    access_mode = os.getenv("ACCESS_MODE", "external")
    http_port = str(os.getenv("HTTP_PORT", "80"))
    # With a public domain Caddy terminates the panel connection on HTTPS/443
    # and proxies it to the private application port.  Security posture must
    # observe that public gateway, not the internal HTTP_PORT.
    panel_port = "443" if PUBLIC_DOMAIN else http_port
    panel_listening = any(
        re.search(rf"(?:0\.0\.0\.0|\*|\[::\]):{re.escape(panel_port)}\b", line)
        for line in listeners
    )
    panel_public_rule = False
    panel_vpn_interfaces = set()
    panel_allowed_channels = set()
    if access_mode == "vpn":
        panel_allowed_channels.update(configured_panel_channels())
    mihomo_interfaces = subscription_access.interface_addresses()
    for rule in ufw_rules:
        parts = rule.split()
        if len(parts) < 6 or parts[2] != panel_port or parts[0] != "allow":
            continue
        interface_tokens = {
            part.removeprefix("in_")
            for part in parts
            if part.startswith("in_")
        }
        vpn_interfaces = interface_tokens.intersection(subscription_access.INTERFACES)
        panel_vpn_interfaces.update(vpn_interfaces)
        if "mh-wg0" in vpn_interfaces:
            panel_allowed_channels.add("Подписка Mihomo · WireGuard")
        if "mh-awg0" in vpn_interfaces:
            panel_allowed_channels.add("Подписка Mihomo · AmneziaWG")
        if parts[5] in ("0.0.0.0/0", "::/0") and not vpn_interfaces:
            panel_public_rule = True
    # Public transport hosts may legitimately keep TCP 80/443 open while the
    # panel itself is restricted by Caddy to managed connections.
    panel_publicly_accessible = (
        access_mode != "vpn" and ufw_enabled and panel_listening and panel_public_rule
    )
    panel_access_consistent = (
        panel_publicly_accessible
        if access_mode == "external"
        else not panel_publicly_accessible
        and bool(panel_allowed_channels)
    )
    legacy_services = {}
    for name in ("openvpn.service", "strongswan-starter.service", "xl2tpd.service"):
        observation = observe_service(name)
        legacy_services[name] = {
            "enabled": "not-found" if observation["unit_present"] is False else observation["unit_file_state"],
            "active": observed_active(observation),
        }
    auditd_active = observed_active(observe_service("auditd.service"))
    update_timers = [observe_service(unit) for unit in ("apt-daily-upgrade.timer", "vps-control-auto-update.timer")]
    update_states = [True if observed_active(item) is True or observed_enabled(item) is True else (
        False if observed_active(item) is False and observed_enabled(item) is False else None
    ) for item in update_timers]
    automatic_updates = True if True in update_states else False if all(item is False for item in update_states) else None
    env_file = ENV_FILE
    control_file = Path(CONTROL_COMMAND)
    env_mode = env_file.stat().st_mode & 0o777 if env_file.exists() else None
    control_mode = control_file.stat().st_mode & 0o777 if control_file.exists() else None
    api_local_listener = any(re.search(r"127\.0\.0\.1:8000\b", line) for line in listeners)
    api_public_listener = any(
        re.search(r"(?:0\.0\.0\.0|\*|\[::\]):8000\b", line)
        for line in listeners
    )
    weak_tokens = {"", "changeme", "change-me", "secret", "admin", "password"}
    kernel_settings = security_kernel_settings()
    forwarding_enabled = kernel_settings["net.ipv4.ip_forward"] == 1
    uplink_interface = security_route_interface("default")
    global_stateful_return = security_iptables_rule(
        "iptables", "-C", "ufw-before-forward", "-m", "conntrack",
        "--ctstate", "RELATED,ESTABLISHED", "-j", "ACCEPT",
    )
    protocol_policies = {}
    for protocol, interface, subnet in (
        ("wg", "mh-wg0", mihomo_interfaces.get("mh-wg0", {}).get("subnet", "10.82.0.0/24")),
        ("awg", "mh-awg0", mihomo_interfaces.get("mh-awg0", {}).get("subnet", "10.83.0.0/24")),
    ):
        installed = Path(f"/sys/class/net/{interface}").exists()
        direct_route_allowed = installed and bool(uplink_interface) and security_iptables_rule(
            "iptables", "-C", "FORWARD", "-i", interface, "-o", uplink_interface,
            "-s", str(subnet), "-j", "ACCEPT",
        )
        route_allowed = (
            not installed
            or bool(uplink_interface)
            and (
                security_iptables_rule(
                    "iptables", "-C", "ufw-user-forward",
                    "-i", interface, "-o", uplink_interface,
                    "-s", str(subnet), "-j", "ACCEPT",
                )
                or direct_route_allowed
                or security_iptables_rule(
                    "iptables", "-C", "FORWARD", "-i", interface, "-j", "ACCEPT",
                )
            )
        )
        return_allowed = not installed or global_stateful_return or security_iptables_rule(
            "iptables", "-C", "FORWARD", "-o", interface, "-m", "conntrack",
            "--ctstate", "RELATED,ESTABLISHED", "-j", "ACCEPT",
        )
        nat_enabled = (
            not installed
            or bool(uplink_interface)
            and security_iptables_rule(
                "iptables", "-t", "nat", "-C", "POSTROUTING",
                "-s", str(subnet), "-o", uplink_interface, "-j", "MASQUERADE",
            )
        )
        protocol_policies[protocol] = {
            "installed": installed,
            "return_allowed": return_allowed,
            "route_allowed": route_allowed,
            "nat_enabled": nat_enabled,
            "healthy": not installed or (
                forwarding_enabled and return_allowed and route_allowed and nat_enabled
            ),
        }
    stateful_return = global_stateful_return or all(
        not policy["installed"] or policy["return_allowed"]
        for policy in protocol_policies.values()
    )
    return {
        "failed_ssh_records_24h": int(failed or 0),
        "accepted_ssh_24h": int(accepted or 0),
        "fail2ban_active": fail2ban_active,
        "fail2ban": {
            "active": fail2ban_active,
            "jail_active": False if fail2ban_active is False else True if currently_banned and total_banned else None,
            "currently_banned": int(currently_banned.group(1)) if currently_banned else None,
            "total_banned": int(total_banned.group(1)) if total_banned else None,
        },
        "firewall": {
            "active": ufw_active if ufw_enabled else False,
            "backend": "ufw",
            "rules": ufw_rules,
            "forwarding_enabled": forwarding_enabled,
            "stateful_return": stateful_return,
            "uplink_interface": uplink_interface,
            "protocol_policies": protocol_policies,
            "panel_access": {
                "mode": access_mode,
                "port": int(panel_port),
                "listening": panel_listening,
                "public_rule": panel_public_rule,
                "publicly_accessible": panel_publicly_accessible,
                "vpn_only": not panel_publicly_accessible,
                "allowed_interfaces": sorted(panel_vpn_interfaces),
                "allowed_channels": sorted(panel_allowed_channels),
                "internal_url": internal_panel_url(),
                "consistent": panel_access_consistent,
            },
            "vpn_policy_healthy": (
                ufw_enabled
                and forwarding_enabled
                and stateful_return
                and all(policy["healthy"] for policy in protocol_policies.values())
            ),
        },
        "ssh": {
            "active": ssh_active,
            "password_authentication": ssh_values.get("passwordauthentication", "unknown"),
            "permit_root_login": ssh_values.get("permitrootlogin", "unknown"),
            "publicly_allowed": ssh_publicly_allowed,
            "active_connections": ssh_active_connections,
            "listen_addresses": ssh_listen_addresses,
            "max_auth_tries": ssh_values.get("maxauthtries", "unknown"),
            "x11_forwarding": ssh_values.get("x11forwarding", "unknown"),
            "tcp_forwarding": ssh_values.get("allowtcpforwarding", "unknown"),
        },
        "updates": {
            **updates_state,
            "reboot_required": Path("/var/run/reboot-required").exists(),
            "automatic": automatic_updates,
        },
        "application_version": application_version_status(),
        "application_security": {
            "admin_password_strong": len(ADMIN_PASSWORD) >= 16 and ADMIN_PASSWORD.lower() not in weak_tokens,
            "cors_restricted": bool(CORS_ORIGINS) and "*" not in CORS_ORIGINS,
            "secrets_protected": (
                env_mode is not None
                and env_mode & 0o077 == 0
                and env_file.stat().st_uid == 0
            ),
            "secrets_mode": f"{env_mode:04o}" if env_mode is not None else "missing",
            "api_local_only": api_local_listener and not api_public_listener,
            "control_command_protected": (
                control_mode is not None
                and control_mode & 0o022 == 0
                and control_file.stat().st_uid == 0
            ),
            "control_command_mode": f"{control_mode:04o}" if control_mode is not None else "missing",
        },
        "system": {
            "kernel": platform.release(),
            "ipv4_forwarding": forwarding_enabled,
            "syn_cookies": kernel_settings["net.ipv4.tcp_syncookies"] in (1, 2),
            "rp_filter": kernel_settings["net.ipv4.conf.all.rp_filter"] == 1,
            "rp_filter_mode": kernel_settings["net.ipv4.conf.all.rp_filter"],
            "rp_filter_valid": (
                kernel_settings["net.ipv4.conf.all.rp_filter"] in (1, 2)
                or (
                    forwarding_enabled
                    and any(Path(f"/sys/class/net/{interface}").exists() for interface in subscription_access.INTERFACES)
                )
            ),
            "redirects_disabled": all(
                kernel_settings[key] == 0
                for key in (
                    "net.ipv4.conf.all.accept_redirects",
                    "net.ipv4.conf.default.accept_redirects",
                    "net.ipv4.conf.all.send_redirects",
                    "net.ipv4.conf.default.send_redirects",
                )
            ),
            "source_route_disabled": all(
                kernel_settings[key] == 0
                for key in (
                    "net.ipv4.conf.all.accept_source_route",
                    "net.ipv4.conf.default.accept_source_route",
                )
            ),
            "dmesg_restricted": kernel_settings["kernel.dmesg_restrict"] == 1,
            "auditd_active": auditd_active,
            "sudo_users": sudo_users,
            "login_users": login_users,
            "apparmor": apparmor,
        },
        "listeners": listeners,
        "listener_summary": {
            "tcp": len([line for line in listeners if line.split(maxsplit=1)[0].lower() == "tcp"]),
            "udp": len([line for line in listeners if line.split(maxsplit=1)[0].lower() == "udp"]),
            "local_only": len([line for line in listeners if "127.0.0.1:" in line or "[::1]:" in line]),
        },
        "legacy_services": legacy_services,
    }


@app.get("/api/security/logs")
def security_logs(
    source: Literal["ssh", "firewall", "system"] = "ssh",
    lines: int = 120,
    _: None = Depends(require_token),
) -> dict:
    lines = max(20, min(lines, 400))
    commands = {
        "ssh": ["journalctl", "-r", "-u", "ssh", "-u", "sshd", "-n", str(lines), "--no-pager", "-o", "short-iso"],
        "firewall": ["journalctl", "-r", "-u", "ufw", "-n", str(lines), "--no-pager", "-o", "short-iso"],
        "system": ["journalctl", "-r", "-p", "warning", "-n", str(lines), "--no-pager", "-o", "short-iso"],
    }
    return {"source": source, "lines": run(*commands[source], timeout=12).splitlines()}


def apt_package_versions(package: str) -> tuple[str, str]:
    status_stamp = file_stamp(DPKG_STATUS_FILE)
    stamp = (status_stamp, file_stamp(Path("/var/cache/apt/pkgcache.bin")), file_stamp(Path("/var/lib/apt/lists"))) if status_stamp is not None else None
    return version_reads.get(("apt", package), stamp, lambda: _apt_package_versions(package), valid=any)


def _apt_package_versions(package: str) -> tuple[str, str]:
    """Return (installed, candidate) versions for an apt package. Cheap:
    reads apt's local index, no network."""
    # LC_ALL=C: a non-English locale (this server runs ru_RU) makes
    # apt-cache policy print "Установлен:"/"Кандидат:" instead of
    # "Installed:"/"Candidate:", which the parsing below would silently
    # never match, leaving both versions permanently blank.
    output = run("env", "LC_ALL=C", "apt-cache", "policy", package, timeout=10)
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
    # Best-effort leading numeral from a Debian version string (drop any
    # epoch prefix like "2:") or a plain semver-ish tag.
    match = re.match(r"\d+", value.split(":")[-1])
    return match.group(0) if match else ""


def xray_installed_version(binary: str) -> str:
    if not Path(binary).is_file():
        return ""
    def read():
        output = run(binary, "version", timeout=5)
        return xray_core.version(output)
    return version_reads.get(("xray", binary), file_stamp(Path(binary)), read)


def github_latest_tag(repo: str) -> str:
    """Version update discovery must not hold up local runtime observations."""
    with github_release_lock:
        cached = github_release_cache.get(repo)
        fresh = cached and time.time() - cached["_cached_at"] < 3600
        start = not fresh and repo not in github_release_refreshing and time.monotonic() >= github_release_retry_after.get(repo, 0)
        if start:
            github_release_refreshing.add(repo)
    if start:
        try:
            threading.Thread(target=refresh_github_latest_tag, args=(repo,), daemon=True, name="component-version-check").start()
        except RuntimeError:
            with github_release_lock:
                github_release_refreshing.discard(repo)
                github_release_retry_after[repo] = time.monotonic() + 60
    with github_release_lock:
        return github_release_cache.get(repo, {}).get("tag", "")


def refresh_github_latest_tag(repo: str) -> None:
    tag = ""
    try:
        output = run(
            "curl", "--silent", "--show-error", "--connect-timeout", "3", "--max-time", "6",
            f"https://api.github.com/repos/{repo}/releases/latest",
            timeout=8,
        )
        tag = ""
        try:
            payload = json.loads(output)
            candidate = payload.get("tag_name", "") if isinstance(payload, dict) else ""
            tag = candidate.lstrip("v") if isinstance(candidate, str) else ""
        except (ValueError, json.JSONDecodeError):
            pass
        if not re.fullmatch(r"[0-9][0-9A-Za-z._-]*", tag):
            tag = ""
        if tag:
            return
        latest_url = run(
            "curl", "--silent", "--show-error", "--location", "--connect-timeout", "3", "--max-time", "8",
            "--output", "/dev/null", "--write-out", "%{url_effective}",
            f"https://github.com/{repo}/releases/latest", timeout=10,
        )
        fallback_tag = latest_url.rstrip("/").rsplit("/", 1)[-1].lstrip("v")
        if re.fullmatch(r"[0-9][0-9A-Za-z._-]*", fallback_tag):
            tag = fallback_tag
    except (OSError, RuntimeError):
        pass
    finally:
        with github_release_lock:
            if tag:
                github_release_cache[repo] = {"tag": tag, "_cached_at": time.time()}
                github_release_retry_after.pop(repo, None)
            else:
                github_release_retry_after[repo] = time.monotonic() + 60
            github_release_refreshing.discard(repo)


MIHOMO_RUNTIME_CORE_BIN = Path("/var/lib/vps-control/mihomo/bin/mihomo")
MIHOMO_BUNDLED_CORE_BIN = INSTALL_DIR / "api" / "bin" / "mihomo"
MIHOMO_GITHUB_REPO = "MetaCubeX/mihomo"
HYSTERIA2_BIN = Path("/usr/local/lib/vps-control-hysteria2/hysteria")
HYSTERIA2_GITHUB_REPO = "apernet/hysteria"
TUIC_BIN = Path("/usr/local/lib/vps-control-tuic/sing-box")
TROJAN_BIN = Path("/usr/local/lib/vps-control-trojan/sing-box")
SING_BOX_GITHUB_REPO = "SagerNet/sing-box"


def mihomo_core_installed_version() -> str:
    core = MIHOMO_RUNTIME_CORE_BIN if MIHOMO_RUNTIME_CORE_BIN.is_file() else MIHOMO_BUNDLED_CORE_BIN
    if not core.is_file():
        return ""
    def read():
        output = run(str(core), "-v", timeout=5)
        match = re.search(r"\bv?(\d+\.\d+\.\d+)\b", output)
        return match.group(1) if match else ""
    return version_reads.get(("mihomo", str(core)), file_stamp(core), read)


def awg_installed_version() -> str:
    # The kernel module is AWG's actual dataplane and can be newer than the
    # userspace tools shipped by the same PPA. Prefer its reported protocol
    # build (for example 3.1.20260812), then fall back to awg tools.
    output = run("modinfo", "-F", "version", "amneziawg", timeout=5)
    match = re.search(r"\bv?(\d+\.\d+\.\d+)\b", output)
    if match:
        return match.group(1)
    output = run("awg", "--version", timeout=5)
    match = re.search(r"\bv?(\d+\.\d+\.\d+)\b", output)
    return match.group(1) if match else ""


def standalone_binary_version(binary: Path, *arguments: str) -> str:
    """Read a semantic version from a release binary without starting it."""
    if not binary.is_file():
        return ""
    def read():
        output = run(str(binary), *arguments, timeout=5)
        match = re.search(r"\bv?(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)\b", output)
        return match.group(1) if match else ""
    return version_reads.get(("binary", str(binary), arguments), file_stamp(binary), read)


def protocol_version_info(manifest: dict[str, Any], image_id: str, installed: bool) -> dict[str, Any]:
    package = str(manifest.get("package", ""))
    repo = {"vless-reality-xhttp": XRAY_GITHUB_REPO, "mihomo": MIHOMO_GITHUB_REPO,
            "hysteria2": HYSTERIA2_GITHUB_REPO, "tuic": SING_BOX_GITHUB_REPO, "trojan": SING_BOX_GITHUB_REPO}.get(image_id)
    update_available_override: bool | None = None
    if image_id == "nodera":
        try:
            installed_version = (assistant_control.runtime_directory() / 'nodera-version').read_text().strip() if installed else ''
        except FileNotFoundError:
            installed_version = ''
        available_version = str(manifest.get('version', ''))
        update_available_override = bool(installed and installed_version != available_version)
    elif image_id in assistant_control.MODULES:
        try:
            installed_version = (assistant_control.runtime_directory(image_id) / 'version').read_text().strip() if installed else ''
        except FileNotFoundError:
            installed_version = ''
        available_version = str(manifest.get('version', ''))
    elif image_id == "awg":
        # The PPA package is the installation/update channel. GitHub release
        # tags describe a different release stream and cannot be compared to
        # the version printed by the PPA's awg binary.
        installed_package, candidate_package = apt_package_versions(package)
        installed_version = awg_installed_version() if installed else ""
        available_version = ""
        update_available_override = bool(installed and not awg_packages_current())
    elif package:
        installed_version, available_version = apt_package_versions(package)
        if not installed:
            # The package can be installed system-wide via Mihomo's own
            # isolated channel while this direct protocol is not; don't
            # claim an installed version for a protocol that isn't.
            installed_version = ""
    elif image_id == "vless-reality-xhttp":
        installed_version = xray_installed_version(XRAY_BIN) if installed else ""
        available_version = xray_installed_version(str(xray_core.BUNDLED_BINARY))
    elif image_id == "mihomo":
        installed_version = mihomo_core_installed_version() if installed else ""
        available_version = github_latest_tag(MIHOMO_GITHUB_REPO)
    elif image_id == "hysteria2":
        installed_version = standalone_binary_version(HYSTERIA2_BIN, "version") if installed else ""
        available_version = github_latest_tag(HYSTERIA2_GITHUB_REPO)
    elif image_id in {"tuic", "trojan"}:
        binary = TUIC_BIN if image_id == "tuic" else TROJAN_BIN
        installed_version = standalone_binary_version(binary, "version") if installed else ""
        available_version = github_latest_tag(SING_BOX_GITHUB_REPO)
    else:
        installed_version = available_version = ""
    if not package and image_id in {"mihomo", "hysteria2", "tuic", "trojan"}:
        update_available_override = newer_release(installed_version, available_version)
    update_available = update_available_override if update_available_override is not None else bool(installed_version and available_version and installed_version != available_version)
    update_breaking = bool(installed_version and update_available and version_major(installed_version) != version_major(available_version))
    return {
        "installed_version": installed_version,
        "available_version": available_version,
        "update_available": update_available,
        "update_breaking": update_breaking,
        "update_via_release": False,
        "version_checking": bool(repo and repo in github_release_refreshing),
    }


@observation_scope()
def protocol_image_manifests(*, include_versions: bool = True, include_retired: bool = False) -> dict[str, dict]:
    images: dict[str, dict] = {}
    candidates = []
    if not PROTOCOL_IMAGES_DIR.exists():
        return images
    try:
        action = json.loads(ACTION_FILE.read_text(encoding="utf-8"))
        action = action if isinstance(action, dict) else None
    except FileNotFoundError:
        action = {}
    except (OSError, ValueError):
        action = None
    for manifest_path in PROTOCOL_IMAGES_DIR.glob("*/manifest.json"):
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        image_id = str(manifest.get("id", ""))
        if (image_id in DIRECT_IMAGE_IDS or image_id in assistant_control.MODULES) and not include_retired:
            continue
        installer = str(manifest.get("installer", ""))
        uninstaller = str(manifest.get("uninstaller", ""))
        installable = manifest.get("installable", True) is True
        if not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", image_id):
            continue
        if not re.fullmatch(r"[A-Za-z0-9._-]+", installer) or not (manifest_path.parent / installer).is_file():
            continue
        if uninstaller and (
            not re.fullmatch(r"[A-Za-z0-9._-]+", uninstaller)
            or not (manifest_path.parent / uninstaller).is_file()
        ):
            continue
        interface_env = str(manifest.get("interface_env", ""))
        interface = {"WG_INTERFACE": WG_INTERFACE, "AWG_INTERFACE": AWG_INTERFACE}.get(interface_env, os.getenv(interface_env, "")) if interface_env else ""
        service_template = str(manifest.get("service", ""))
        # Stream proxies do not create a tunnel interface. Their manifests use a
        # fixed systemd unit, while WG-like images may still interpolate one.
        service = service_template.replace("{interface}", interface) if service_template else ""
        candidates.append((manifest, image_id, uninstaller, installable, interface, service, service_template))
    prime_services([item[5] for item in candidates] + ([assistant_control.BOT_UNIT] if any(item[1] == "nodera" for item in candidates) else []))
    for manifest, image_id, uninstaller, installable, interface, service, service_template in candidates:
        # Shared wg/awg templates alone do not prove a Direct instance exists.
        # Legacy installed means detected; component_state carries the full
        # installation proof, and management separately controls mutations.
        unit = observe_service(service)
        if image_id == "nodera":
            bot_unit = observe_service(assistant_control.BOT_UNIT)
        else:
            bot_unit = {}
        files = image_files(manifest, interface, INSTALL_DIR)
        installed = (any(value is True for value in files) or unit["active"] or
                     ("@" not in service_template and unit["unit_present"] is True) or bot_unit.get("unit_present") is True)
        versions = protocol_version_info(manifest, image_id, installed) if include_versions else {}
        diagnostics = component_checks.cached(sys.modules[__name__]).get(image_id) if image_id in ('nodera', 'mihomo') else (network_diagnostic_cache if image_id in ("wg", "awg") else direct_diagnostic_cache).get(image_id)
        images[image_id] = {
            "id": image_id,
            "name": str(manifest.get("name", image_id)),
            "version": versions.get("installed_version") if image_id == "mihomo" and installed and versions.get("installed_version") else str(manifest.get("version", "")),
            "manifest_version": str(manifest.get("version", "")),
            "description": str(manifest.get("description", "")),
            "category": str(manifest.get("category", "network")),
            "category_name": str(manifest.get("category_name", "Сетевые модули")),
            "interface": interface,
            "service": service,
            "installed": installed,
            "active": unit["active"],
            "installable": installable,
            "removable": bool(uninstaller),
            **versions,
            "component_state": component_state(image_id, manifest, files, unit, versions.get("installed_version", ""), diagnostics, action),
            "management": ComponentRegistry(DATA_DIR).management(image_id),
        }
        if image_id == "nodera" and installed and bot_unit.get("unit_present") is not True:
            images[image_id]["component_state"]["installation"] = {
                "state": "incomplete" if bot_unit.get("unit_present") is False else None,
                "reason": "Регистрация службы Telegram не подтверждена",
                "checked_at": unit["runtime"]["checked_at"],
            }
        if images[image_id]["management"].get("retained") and not unit["active"]:
            images[image_id]["installed"] = False
            images[image_id]["component_state"]["installation"] = {
                "state": "not_installed", "reason": "Исполняемая часть удалена; настройки и подключения сохранены",
                "checked_at": unit["runtime"]["checked_at"],
            }
    return images


@app.get("/api/protocol-images")
def protocol_images(_: None = Depends(require_token)) -> dict:
    return {"items": [item for key, item in protocol_image_manifests().items()
                      if key not in DIRECT_IMAGE_IDS and key not in assistant_control.MODULES]}


def adoption_plan(image_id: str) -> tuple[dict, list[Path], dict]:
    image = protocol_image_manifests().get(image_id)
    if not image:
        raise HTTPException(status_code=404, detail="Компонент не найден")
    manifest = None
    for path in PROTOCOL_IMAGES_DIR.glob("*/manifest.json"):
        try:
            candidate = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(candidate, dict) and candidate.get("id") == image_id:
            manifest = candidate
            break
    if not manifest:
        raise HTTPException(status_code=404, detail="Описание компонента не найдено")
    blockers = []
    if image_id == "nodera" and image["installed"] and image["component_state"]["installation"]["state"] != "installed":
        from assistant_worker import assert_unit_owner, unit_name
        confirmed = []
        for component in assistant_control.MODULES:
            observed = observe_service(unit_name(component))
            owned = assert_unit_owner(component).is_file()
            if observed.get("unit_present") is True and owned and assistant_control.runtime_ready(component):
                confirmed.append(component)
            elif observed.get("unit_present") is not False or owned or assistant_control.runtime_ready(component):
                blockers.append("Не подтверждена принадлежность одной из служб Nodera")
        if not confirmed:
            blockers.append("Не найдено готовой службы Nodera")
    elif image["component_state"]["installation"]["state"] != "installed":
        blockers.append("Не подтверждены обязательные файлы, регистрация службы или версия")
    if image["component_state"]["operation"]:
        blockers.append("Дождитесь подтверждённого завершения текущей операции")
    try:
        os_info = platform.freedesktop_os_release()
    except OSError:
        os_info = {}
    supported = {"debian": {"12", "13"}, "ubuntu": {"22.04", "24.04", "26.04"}}
    system, release = os_info.get("ID", ""), os_info.get("VERSION_ID", "")
    arch = platform.machine().lower()
    if system not in manifest.get("supported_os", []) or release not in supported.get(system, set()) or arch not in {"x86_64", "aarch64", "amd64", "arm64"}:
        blockers.append("Совместимость с ОС и архитектурой сервера не подтверждена")
    paths = paths_from_manifest(manifest, image["interface"], INSTALL_DIR, DATA_DIR)
    context = {"id": image_id, "version": image.get("installed_version", ""), "service": image["service"],
               "os": system, "release": release, "arch": arch, "manifest": manifest}
    entries = inventory(paths)
    if not entries:
        blockers.append("Не найдена конфигурация для резервного копирования")
    return {"id": image_id, "name": image["name"], "management": image["management"], "compatible": not blockers,
            "blockers": blockers, "fingerprint": fingerprint(entries, context), "files": len(entries),
            "backup_bytes": sum(entry["size"] for entry in entries),
            "effects": ["Будет сохранена закрытая резервная копия конфигурации и подключений",
                        "Панель получит право изменять настройки, управлять службами, обновлять и удалять компонент",
                        "Принятие не переустанавливает, не запускает и не перезапускает компонент"]}, paths, context


@app.get("/api/protocol-images/{image_id}/adoption", dependencies=[Depends(require_subscription_component)])
def preview_component_adoption(image_id: str, _: None = Depends(require_token)) -> dict:
    try:
        return adoption_plan(image_id)[0]
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc) if isinstance(exc, RegistryError) else "Не удалось проверить конфигурацию компонента") from None


@app.post("/api/protocol-images/{image_id}/adoption", dependencies=[Depends(require_subscription_component)])
def adopt_component(image_id: str, payload: ComponentAdoption, _: None = Depends(require_token)) -> dict:
    try:
        registry = ComponentRegistry(DATA_DIR)
        if registry.receipt(image_id):
            return registry.management(image_id)
        with application_operation.mutation_lock(DATA_DIR), application_operation.locked(DATA_DIR):
            current = application_operation.read(ACTION_FILE)
            if current and current.get("state") not in application_operation.TERMINAL:
                raise HTTPException(status_code=409, detail="Дождитесь подтверждённого завершения текущей операции")
            plan, paths, context = adoption_plan(image_id)
            if not plan["compatible"]:
                raise HTTPException(status_code=409, detail="; ".join(plan["blockers"]))
            return registry.adopt(image_id, paths, context, payload.fingerprint)
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc) if isinstance(exc, RegistryError) else "Не удалось сохранить конфигурацию; компонент не принят под управление") from None


def require_owned_components(*image_ids: str) -> None:
    try:
        registry = ComponentRegistry(DATA_DIR)
        for image_id in image_ids:
            registry.require_managed(image_id)
    except RegistryError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


def require_route_management(domain: str | None = None) -> None:
    """Check every consumer before changing shared proxy configuration."""
    try:
        for path in MIHOMO_VLESS_CDN_ROUTES.glob("*.json"):
            value = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(value, dict):
                raise ValueError("Invalid route descriptor")
            if domain is None or str(value.get("domain", "")).strip().lower() == domain:
                require_owned_components("mihomo")
    except (OSError, ValueError):
        raise HTTPException(status_code=409, detail="Не удалось проверить владельцев маршрутов; изменение не запущено") from None


async def check_component_management(request: Request) -> None:
    """Enforce ownership at the API boundary, including indirect mutations."""
    image_id = request.path_params.get("image_id") or request.path_params.get("protocol")
    if "client_id" in request.path_params:
        client = next((item for item in read_clients() if item.get("id") == request.path_params["client_id"]), {})
        image_id = client.get("protocol")
    if "service_id" in request.path_params:
        image_id = managed_services().get(request.path_params["service_id"], {}).get("component_id")
    ids = [image_id] if image_id else []
    if request.url.path in {"/api/clients", "/api/dns/settings"}:
        try:
            data = await request.json()
            data = (ClientCreate if request.url.path == "/api/clients" else DnsSettingsUpdate).model_validate(data).model_dump()
        except ValueError:
            return  # The endpoint's schema returns 422 for an invalid body.
        if not isinstance(data, dict):
            return
        if request.url.path == "/api/clients":
            ids = [data.get("protocol")] if data.get("protocol") else []
        else:
            images = protocol_image_manifests()
            ids = [key for key, flag in (("wg", "apply_wg"), ("awg", "apply_awg"), ("shadowsocks", "apply_shadowsocks"),
                   ("vless-reality-xhttp", "apply_vrx"), ("openvpn", "apply_openvpn"), ("ikev2", "apply_ikev2"))
                   if data.get(flag) and key in images and images[key]["component_state"]["installation"]["state"] != "not_installed"]
    try:
        for image_id in ids:
            if request.url.path.endswith("/install"):
                image = protocol_image_manifests().get(image_id)
                if image and image.get("management", {}).get("state") != "unknown" and image["component_state"]["installation"]["state"] == "not_installed":
                    continue
            ComponentRegistry(DATA_DIR).require_managed(image_id)
    except RegistryError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


async def require_component_management(request: Request, _: None = Depends(require_token)):
    if request.headers.get("X-Operation-ID") and request.path_params.get("image_id"):
        operation = replay_application_operation(request.headers["X-Operation-ID"])
        if operation:
            # Returning a previous result is read-only. The endpoint verifies
            # that this identity belongs to exactly the requested action.
            yield
            return
    try:
        if request.path_params.get("image_id"):
            with application_operation.short_mutation(DATA_DIR):
                await check_component_management(request)
            yield
            return
        with application_operation.short_mutation(DATA_DIR):
            await check_component_management(request)
            yield
    except application_operation.OperationConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


def replay_application_operation(identity, expected_action: str | None = None) -> dict | None:
    if not isinstance(identity, str):
        return None
    try:
        identity = application_operation.operation_id(identity)
        existing = application_operation.read(DATA_DIR / "operations" / f"{identity}.json")
        if not existing:
            return None
        if expected_action and existing.get("action") != expected_action:
            raise HTTPException(status_code=409, detail="Идентификатор операции уже использован для другой команды")
        observability.tracing.operation(identity)
        return get_application_operation(identity, None)
    except ValueError:
        raise HTTPException(status_code=409, detail="Не удалось прочитать предыдущую операцию") from None


def start_application_operation(action: str, command: list[str], *, operation_id=None, properties=()) -> dict:
    try:
        return application_operation.start(DATA_DIR, ACTION_FILE, action, command, subprocess.run,
            request_id=operation_id if isinstance(operation_id, str) else None, properties=properties, observe=observe_service)
    except application_operation.OperationConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except OSError:
        raise HTTPException(status_code=503, detail="Не удалось сохранить операцию; команда не запущена") from None


@app.get("/api/application/operations")
def application_operations(_: None = Depends(require_token), kind: Literal['operations', 'checks', 'all'] = 'operations') -> dict:
    try:
        current = application_operation.read(ACTION_FILE)
        if current.get("id"):
            current = get_application_operation(current["id"], None)
        items = [{**item, "source": "system"} for item in application_operation.history(DATA_DIR, limit=None)]
        check_files = [file for file in (DATA_DIR / 'diagnostic-checks').glob('*.json') if re.fullmatch(r'[a-f0-9]{32}', file.stem)]
        if kind != 'operations':
            items.extend({**item, "source": "system"} for item in application_operation.history(DATA_DIR, limit=None, directory=DATA_DIR / 'diagnostic-checks'))
        items = [{**item, **current} if item.get("id") == current.get("id") else item for item in items]
        delegated = {(item.get("id"), item.get("action")) for item in items if item.get("id")}
        # A delegated worker shares its parent's identity. The parent owns the
        # final result, including failures after the Mihomo phase completed.
        items.extend({**item, "source": "mihomo"} for item in application_operation.history(DATA_DIR / "mihomo", limit=None)
                     if (item.get("id"), item.get("action")) not in delegated)
        for path in sorted(cdn_operation.DIRECTORY.glob("*.json"), key=lambda path: path.stat().st_mtime, reverse=True):
            if not re.fullmatch(r"[0-9a-f]{32}", path.stem):
                continue
            if any(item.get("id") == path.stem for item in items):
                continue  # CDN now shares admission; retain older records too.
            try:
                item = application_operation.read(path)
            except application_operation.OperationConflict:
                items.append({"id": path.stem, "source": "cdn", "state": "unknown", "message": "Запись операции недоступна"})
                continue
            items.append({"id": item.get("id", path.stem), "source": "cdn", "action": "ech" if item.get("kind") == "ech" else "cdn-security",
                          "state": item.get("state", "unknown"), "message": item.get("message", ""), "progress": item.get("progress"),
                          "resolved_at": item.get("resolved_at"),
                          "resolution_review": item.get("resolution_review"),
                          "started_at": datetime.fromtimestamp(item["created_at"], timezone.utc).isoformat() if isinstance(item.get("created_at"), (int, float)) else None})
        from operation_outcome import is_check, outcome
        checks = [item for item in items if is_check(item)]
        operations = [item for item in items if not is_check(item)]
        selected = checks if kind == 'checks' else items if kind == 'all' else operations
        return {"items": sorted(selected, key=lambda item: item.get("started_at") or item.get("updated_at") or "", reverse=True),
                "counts": {"operations": len(operations), "checks": len(checks) + (len(check_files) if kind == 'operations' else 0),
                           "errors": sum(outcome(item) == 'error' and not item.get('resolved_at') for item in operations)}}
    except (OSError, ValueError):
        raise HTTPException(status_code=503, detail="История операций временно недоступна") from None


@app.get("/api/application/operations/{operation_id}/log")
def get_operation_log(operation_id: str, source: Literal["system", "mihomo", "cdn"] = "system", _: None = Depends(require_token)) -> dict:
    from operation_log import get
    try:
        application_operation.operation_id(operation_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="Некорректный идентификатор операции") from None
    try:
        return get(DATA_DIR, source, operation_id)
    except (OSError, ValueError, KeyError, TypeError):
        raise HTTPException(status_code=503, detail="Журнал операции временно недоступен") from None


@app.put("/api/application/operations/{operation_id}/resolution")
def resolve_operation(operation_id: str, payload: OperationResolution,
                      source: Literal["system", "mihomo", "cdn"] = "system", _: None = Depends(require_token)) -> dict:
    import operation_resolution
    try:
        return operation_resolution.set_resolved(DATA_DIR, operation_id, source, payload.resolved)
    except LookupError:
        raise HTTPException(status_code=404, detail="Операция не найдена") from None
    except application_operation.OperationConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except ValueError:
        raise HTTPException(status_code=422, detail="Некорректная отметка операции") from None
    except OSError:
        raise HTTPException(status_code=503, detail="Не удалось сохранить отметку операции") from None


@app.get("/api/application/operations/{operation_id}")
def get_application_operation(operation_id: str, _: None = Depends(require_token)) -> dict:
    try:
        identity = application_operation.operation_id(operation_id)
        with application_operation.locked(DATA_DIR):
            value = application_operation.read(application_operation.record_path(DATA_DIR, identity))
            current = application_operation.read(ACTION_FILE)
            if current.get("id") == identity:
                value = application_operation.reconcile(DATA_DIR, ACTION_FILE, value, observe_service)
    except ValueError:
        raise HTTPException(status_code=409, detail="Не удалось прочитать операцию") from None
    if not value:
        raise HTTPException(status_code=404, detail="Операция не найдена")
    return application_operation.diagnostic_state(value)


@app.post("/api/protocol-images/{image_id}/install", dependencies=[Depends(require_subscription_component), Depends(require_component_management)])
def install_protocol_image(image_id: str, _: None = Depends(require_token), operation_id: str | None = Header(default=None, alias="X-Operation-ID")) -> dict:
    previous = replay_application_operation(operation_id, f"protocol-install:{image_id}")
    if previous:
        return previous
    image = protocol_image_manifests().get(image_id)
    if not image:
        raise HTTPException(status_code=404, detail="Protocol image not found")
    if not image.get("installable"):
        raise HTTPException(status_code=409, detail="Protocol image is not available for installation")
    action = start_application_operation(f"protocol-install:{image_id}", [CONTROL_COMMAND, "protocol-install", image_id], operation_id=operation_id)
    return action


@app.post("/api/protocol-images/{image_id}/update", dependencies=[Depends(require_subscription_component), Depends(require_component_management)])
def update_protocol_image(image_id: str, _: None = Depends(require_token), operation_id: str | None = Header(default=None, alias="X-Operation-ID")) -> dict:
    previous = replay_application_operation(operation_id, f"protocol-update:{image_id}")
    if previous:
        return previous
    image = protocol_image_manifests().get(image_id)
    if not image:
        raise HTTPException(status_code=404, detail="Protocol image not found")
    if not image.get("installed"):
        raise HTTPException(status_code=409, detail="Protocol is not installed")
    if not image.get("update_available"):
        raise HTTPException(status_code=409, detail="No update available")
    action = start_application_operation(f"protocol-update:{image_id}", [CONTROL_COMMAND, "protocol-update", image_id], operation_id=operation_id)
    return action


@app.delete("/api/protocol-images/{image_id}", dependencies=[Depends(require_subscription_component), Depends(require_component_management)])
def remove_protocol_image(image_id: str, _: None = Depends(require_token), operation_id: str | None = Header(default=None, alias="X-Operation-ID")) -> dict:
    previous = replay_application_operation(operation_id, f"protocol-remove:{image_id}")
    if previous:
        return previous
    if image_id == "mihomo" and os.getenv("ACCESS_MODE", "external") == "vpn":
        raise HTTPException(409, "Сначала откройте публичный доступ к панели, затем удалите Mihomo")
    image = protocol_image_manifests().get(image_id)
    if not image:
        raise HTTPException(status_code=404, detail="Protocol image not found")
    if not image.get("removable"):
        raise HTTPException(status_code=409, detail="Protocol does not support removal")
    action = start_application_operation(f"protocol-remove:{image_id}", [CONTROL_COMMAND, "protocol-remove", image_id], operation_id=operation_id)
    return action


@app.post("/api/protocol-images/{image_id}/purge", dependencies=[Depends(require_subscription_component)])
def purge_component_data(image_id: str, payload: ComponentPurge, _: None = Depends(require_token),
                         operation_id: str | None = Header(default=None, alias="X-Operation-ID")) -> dict:
    if payload.confirmation != image_id:
        raise HTTPException(status_code=422, detail="Подтвердите идентификатор очищаемого компонента")
    previous = replay_application_operation(operation_id, f"protocol-purge:{image_id}")
    if previous:
        return previous
    try:
        registry = ComponentRegistry(DATA_DIR)
        registry.require_managed(image_id, allow_retained=True)
        if not registry.management(image_id).get("retained"):
            raise RegistryError("Сначала удалите исполняемую часть компонента")
    except RegistryError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return start_application_operation(f"protocol-purge:{image_id}", [CONTROL_COMMAND, "protocol-purge", image_id], operation_id=operation_id)


@app.get("/api/application/metadata")
def application_metadata(_: None = Depends(require_token)) -> dict:
    return {
        "application_version": application_version_status(),
        "updates": update_status(),
        "dependencies": application_dependency_versions(),
    }


@app.get("/api/application/status")
def application_status(_: None = Depends(require_token)) -> dict:
    action = {}
    if ACTION_FILE.exists():
        try:
            action = json.loads(ACTION_FILE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            action = {}
    unit = action.get("unit", "")
    if action.get("id"):
        try:
            with application_operation.locked(DATA_DIR):
                action = application_operation.reconcile(DATA_DIR, ACTION_FILE, application_operation.read(ACTION_FILE), observe_service)
        except (OSError, ValueError):
            action = {**action, "state": "unknown", "message": "Состояние операции временно недоступно"}
        unit = ""  # Legacy inference below is only for pre-migration markers.
    if unit:
        recorded_state = action.get("state", "")
        if recorded_state in ("rebooting", "powering-off"):
            started_at = action.get("started_at", "")
            try:
                started_time = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
            except (TypeError, ValueError):
                started_time = None
            boot_time = system_boot_time()
            resolved_state = "succeeded" if boot_time and started_time and boot_time > started_time else recorded_state
            # The transient unit is intentionally collected after completion;
            # do not query it again while the server is coming back online.
            result = action.get("result", "success")
        elif recorded_state in ("succeeded", "failed"):
            resolved_state = recorded_state
            result = action.get("result", "success" if recorded_state == "succeeded" else "failed")
            if recorded_state == "succeeded":
                active_state = run("systemctl", "is-active", unit)
                unit_result = run("systemctl", "show", unit, "--property=Result", "--value")
                if active_state in ("active", "activating", "deactivating", "reloading"):
                    resolved_state = "running"
                elif active_state == "failed" or unit_result not in ("", "success", "unknown"):
                    resolved_state = "failed"
                    result = unit_result or "failed"
        else:
            started_at = action.get("started_at", "")
            try:
                started_time = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
            except (TypeError, ValueError):
                started_time = None
            boot_time = system_boot_time()
            if boot_time and started_time and boot_time > started_time:
                action["state"] = "failed"
                action["result"] = "interrupted"
                action["message"] = "Операция прервана перезагрузкой; проверьте фактическое состояние"
                resolved_state = "failed"
                result = "interrupted"
            else:
                active_state = run("systemctl", "is-active", unit) or "unknown"
                result = run("systemctl", "show", unit, "--property=Result", "--value") or "unknown"
                updated_at = action.get("updated_at", "")
                try:
                    updated_time = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
                except (TypeError, ValueError):
                    updated_time = None
                awaiting_final_status = bool(
                    updated_time
                    and 0 <= (datetime.now(timezone.utc) - updated_time).total_seconds() < 30
                    and result == "unknown"
                    and active_state not in ("active", "activating", "failed")
                )
                if active_state in ("active", "activating"):
                    resolved_state = active_state
                elif active_state == "failed" or result not in ("success", "unknown"):
                    resolved_state = "failed"
                elif int(action.get("progress", 0) or 0) >= 100 and result == "success":
                    resolved_state = "succeeded"
                elif awaiting_final_status:
                    resolved_state = "activating"
                    action["message"] = "Подтверждаем результат операции"
                else:
                    resolved_state = "failed"
                    result = "interrupted"
                    action["message"] = "Операция завершилась без подтверждения; проверьте фактическое состояние"
        action["state"] = resolved_state
        action["result"] = result
        # Status reads must not overwrite the command's final marker (or a newer
        # operation) with a transient systemd snapshot.
    observed_units = {unit: observe_service(unit) for unit in (
        "vps-control-api.service", "vps-control-web.service", "caddy.service")}
    web_unit_loaded = observed_units["vps-control-web.service"]["unit_present"]
    caddy_unit_loaded = observed_units["caddy.service"]["unit_present"]
    legacy_container_names = run("docker", "ps", "--format", "{{.Names}}") if web_unit_loaded is False or caddy_unit_loaded is False else ""
    legacy_runtime = any(name.startswith(("vps-control-web-", "vps-control-gateway-")) for name in legacy_container_names.splitlines())
    containers = []
    for service, unit, component_name, purpose in (
        ("web", "vps-control-web.service", "Веб-интерфейс", "Отдаёт интерфейс управления сервером"),
        ("gateway", "caddy.service", "Сетевой шлюз", "Публикует панель и направляет запросы к API"),
    ):
        observed = observed_units[unit]
        containers.append({
            "Service": service, "State": observed["runtime"]["state"],
            "component_name": component_name, "purpose": purpose, "healthy": None,
            "runtime": observed["runtime"], "status_text": observed["runtime"]["reason"],
        })
    api_observation = observed_units["vps-control-api.service"]
    return {
        "api": {
            "active": None if api_observation["runtime"]["state"] == "unknown" else api_observation["active"],
            "enabled": None if api_observation["unit_file_state"] == "unknown" else api_observation["enabled"],
            "runtime": api_observation["runtime"],
        },
        "containers": containers,
        "component_health": component_checks.visible(sys.modules[__name__]),
        "cdn_security": {**cdn_security.settings(), "operation": cdn_operation.status()},
        "action": action,
        "service_mode": {
            "active": SERVICE_MODE_FILE.exists(),
            "rollback_available": (DATA_DIR / "test-app-backup").is_dir(),
        },
        "recovery": {
            "available": any((DATA_DIR / "recovery").glob("recovery-*.tar.gz.enc")),
            "report_available": (DATA_DIR / "recovery" / "safe-update-report.txt").is_file(),
            **application_recovery.status(DATA_DIR),
        },
        "runtime": {
            "mode": "systemd" if web_unit_loaded and caddy_unit_loaded else "legacy-docker" if legacy_runtime else "unknown" if web_unit_loaded is None or caddy_unit_loaded is None else "incomplete",
            "migration_required": legacy_runtime,
        },
    }


@app.post("/api/application/action")
def application_action(payload: ApplicationAction, _: None = Depends(require_token), operation_id: str | None = Header(default=None, alias="X-Operation-ID")) -> dict:
    if payload.action in ("test-update", "test-rollback") and not SERVICE_MODE_FILE.exists():
        raise HTTPException(status_code=409, detail="Test version requires active service mode")
    bundled_command = INSTALL_DIR / "scripts" / "vps-control.sh"
    command = (["/bin/bash", str(bundled_command), payload.action] if bundled_command.exists() else [CONTROL_COMMAND, payload.action])
    if payload.action == "direct-cleanup":
        command.append("--permanent")
    action = start_application_operation(payload.action, command, operation_id=operation_id,
        properties=(f"--property=RuntimeMaxSec={'60min' if payload.action in {'safe-update', 'kernel-update'} else '20min'}", "--property=TimeoutStopSec=45s"))
    return action


@app.delete("/api/application/action")
def cancel_application_action(_: None = Depends(require_token), expected_operation_id: str | None = Header(default=None, alias="X-Expected-Operation-ID")) -> dict:
    if not isinstance(expected_operation_id, str) or not re.fullmatch(r"[a-f0-9]{32}", expected_operation_id):
        raise HTTPException(status_code=409, detail="Обновите состояние выбранной операции перед остановкой: её идентификатор не подтверждён")
    if not ACTION_FILE.exists():
        raise HTTPException(status_code=404, detail="No application action is running")
    try:
        with application_operation.locked(DATA_DIR):
            action = application_operation.read(ACTION_FILE)
            if action.get("id") != expected_operation_id:
                raise HTTPException(status_code=409, detail="Выбранная операция уже сменилась; другая команда не будет остановлена")
            durable = application_operation.read(DATA_DIR / "operations" / f"{expected_operation_id}.json")
            if durable:
                if durable.get("id") != expected_operation_id or durable.get("unit") != action.get("unit") or durable.get("action") != action.get("action"):
                    raise HTTPException(status_code=409, detail="Данные выбранной операции не подтверждены; остановка не запускалась")
                action = durable  # History remains authoritative after a partial pointer write.
            unit = str(action.get("unit", ""))
            if not isinstance(action.get("action"), str) or action["action"] not in {"update", "test-rollback"}:
                raise HTTPException(status_code=409, detail="Эта операция не поддерживает безопасную остановку из панели")
            if not re.fullmatch(r"vps-control-action-[0-9]+\.service", unit):
                raise HTTPException(status_code=409, detail="This operation cannot be rolled back from the panel")
            if "cancel_requested" in action and not isinstance(action["cancel_requested"], bool):
                raise HTTPException(status_code=409, detail="Состояние остановки повреждено; команда не отправлялась")
            if action.get("cancel_requested") is True:
                return action  # The stop may already have been accepted; never send it again.
            if not isinstance(action.get("state"), str) or action["state"] not in {"queued", "active", "activating", "running"}:
                raise HTTPException(status_code=409, detail="No active application action is available to roll back")
            pending = {**action, "cancel_requested": True}
            # Persist intent before the external call so a lost reply cannot replay stop.
            application_operation.save(DATA_DIR, ACTION_FILE, pending)
            try:
                result = subprocess.run(["systemctl", "stop", "--no-block", unit],
                    capture_output=True, text=True, timeout=10, check=False)
            except (OSError, subprocess.TimeoutExpired):
                raise HTTPException(status_code=503, detail="Приём остановки не подтверждён. Проверьте прежний идентификатор без повторной команды") from None
            if result.returncode:
                application_operation.save(DATA_DIR, ACTION_FILE, action)
                raise HTTPException(status_code=409, detail="Сервер отклонил остановку выбранной операции")
            return pending
    except application_operation.OperationConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except OSError:
        raise HTTPException(status_code=503, detail="Состояние остановки недоступно. Проверьте выбранную операцию без повторной команды") from None


@app.get("/api/application/logs")
def application_logs(lines: int = 160, _: None = Depends(require_token)) -> dict:
    lines = max(20, min(lines, 400))
    units = ["vps-control-api.service"]
    if ACTION_FILE.exists():
        try:
            action_unit = json.loads(ACTION_FILE.read_text(encoding="utf-8")).get("unit")
            if action_unit:
                units.insert(0, action_unit)
        except (json.JSONDecodeError, OSError):
            pass
    args = ["journalctl", "-r"]
    for unit in units:
        args.extend(["-u", unit])
    args.extend(["-n", str(lines), "--no-pager", "-o", "short-iso"])
    return {"lines": run(*args, timeout=12).splitlines()}


@app.get("/api/application/update-report")
def application_update_report(_: None = Depends(require_token)) -> dict:
    report = DATA_DIR / "recovery" / "safe-update-report.txt"
    if not report.is_file():
        raise HTTPException(status_code=404, detail="Отчёт обновления ещё не создан")
    return {"filename": "vps-control-safe-update-report.txt", "lines": report.read_text(encoding="utf-8", errors="replace").splitlines()[-1200:]}


MIHOMO_STATE_FILE = Path("/var/lib/vps-control/mihomo/state.json")


def mihomo_module_services() -> dict[str, dict]:
    """Discover manageable services declared by Mihomo module manifests."""
    services: dict[str, dict] = {}
    module_root = PROTOCOL_IMAGES_DIR / "mihomo" / "modules"
    if not module_root.is_dir():
        return services
    for manifest_path in module_root.glob("*/manifest.json"):
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        module_id = str(manifest.get("id", ""))
        unit = str(manifest.get("service", ""))
        if manifest_path.parent.name != module_id or not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", module_id):
            continue
        if not re.fullmatch(r"[A-Za-z0-9@_.:-]+\.(?:service|target|timer|socket)", unit):
            continue
        services[module_id] = {
            "name": f"Mihomo · {manifest.get('name') or module_id}",
            "unit": unit,
            "controls": ["start", "stop", "restart"],
        }
    return services


def protocol_managed_services() -> dict[str, dict]:
    # Kernel/filesystem truth instead of a hand-maintained list: every
    # installed protocol image (wg, awg, shadowsocks, vless-reality-xhttp,
    # mihomo itself) shows up here automatically, so new protocol images
    # never need a matching entry added by hand.
    services: dict[str, dict] = {
        image["id"]: {"name": image["name"], "unit": image["service"], "controls": [] if image['id'] == 'nodera-bot' else ["start", "stop", "restart"], "component_id": image["id"]}
        for image in protocol_image_manifests(include_versions=False).values()
        if image.get("installed") and image.get("service")
    }
    try:
        mihomo_state = json.loads(MIHOMO_STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        mihomo_state = {}
    mihomo_modules = mihomo_state.get("modules") if isinstance(mihomo_state, dict) else {}
    mihomo_modules = mihomo_modules if isinstance(mihomo_modules, dict) else {}
    for module_id, service in mihomo_module_services().items():
        if mihomo_modules.get(module_id):
            services[f"mihomo-{module_id}"] = {**service, "component_id": "mihomo"}
    return services


def managed_services() -> dict[str, dict]:
    return {
        "api": {
            "name": f"API {PUBLIC_DOMAIN or '312.net'}", "unit": "vps-control-api.service",
            "controls": ["restart"], "disabled_controls": ["stop"],
        },
        "web": {"name": f"Web {PUBLIC_DOMAIN or '312.net'}", "unit": "vps-control-web.service", "controls": ["restart"], "disabled_controls": ["stop"]},
        "gateway": {"name": "Caddy", "unit": "caddy.service", "controls": ["restart"], "disabled_controls": ["stop"]},
        "fail2ban": {"name": "Fail2ban", "unit": "fail2ban.service", "controls": ["start", "stop", "restart"]},
        "updates": {
            "name": "Автообновление ОС", "unit": "vps-control-auto-update.timer",
            "controls": ["start", "stop", "restart"],
        },
        "ssh": {
            "name": "SSH · критическая служба", "unit": "ssh.service",
            "controls": ["start", "stop", "restart"], "disabled_controls": [],
        },
        **protocol_managed_services(),
    }


def installed_build_commit() -> str:
    try:
        return (INSTALL_DIR / ".build-commit").read_text(encoding="utf-8").strip()
    except OSError:
        return os.getenv("BUILD_COMMIT", "unknown").strip()


def expected_application_branch() -> str:
    return "test-pro" if SERVICE_MODE_FILE.exists() and TEST_BACKUP_DIR.is_dir() else "pro"


def application_repository_url() -> str:
    configured = os.getenv("APP_REPOSITORY_URL", "").strip()
    if configured:
        return configured
    manager_config = Path("/etc/vps-control-manager.conf")
    if not manager_config.exists():
        return ""
    return run(
        "bash", "-lc",
        'source /etc/vps-control-manager.conf 2>/dev/null; printf "%s" "${REMOTE_URL:-}"',
        timeout=3,
    )


def refresh_application_version_cache() -> None:
    if not app_version_refresh_lock.acquire(blocking=False):
        return
    try:
        current = installed_build_commit()
        branch = expected_application_branch()
        release_tag = "pro-test-latest" if branch == "test-pro" else "pro-latest"
        repository = application_repository_url()
        latest = ""
        error = ""
        if not repository:
            error = "Источник обновлений не настроен"
        else:
            reference = f"refs/tags/{release_tag}"
            output = run("git", "ls-remote", repository, reference, reference + "^{}", timeout=15)
            revisions = {parts[1]: parts[0] for line in output.splitlines()
                         if len(parts := line.split()) == 2 and re.fullmatch(r"[0-9a-f]{40}", parts[0])}
            latest = revisions.get(reference + "^{}", revisions.get(reference, ""))
            if not latest:
                error = f"Не удалось проверить опубликованный релиз {release_tag}"
        current_known = bool(current and current != "unknown")
        status = {
            "branch": branch,
            "release_tag": release_tag,
            "current_commit": current,
            "latest_commit": latest[:12],
            "outdated": (not latest.startswith(current)) if latest and current_known else None,
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "error": error or ("" if current_known else "Код установленной сборки неизвестен"),
        }
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp = APP_VERSION_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(status, ensure_ascii=False), encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(APP_VERSION_FILE)
    finally:
        app_version_refresh_lock.release()


def application_version_status() -> dict:
    cached: dict = {}
    age = float("inf")
    try:
        cached = json.loads(APP_VERSION_FILE.read_text(encoding="utf-8"))
        age = time.time() - APP_VERSION_FILE.stat().st_mtime
    except (OSError, json.JSONDecodeError):
        pass
    if (not isinstance(cached, dict)
            or any(not isinstance(cached.get(key), str) for key in ("branch", "current_commit", "latest_commit", "error"))
            or not (cached.get("outdated") is None or type(cached["outdated"]) is bool)
            or cached.get("checked_at") is not None and not isinstance(cached["checked_at"], str)):
        cached = {}
    expected_branch = expected_application_branch()
    expected_release_tag = "pro-test-latest" if expected_branch == "test-pro" else "pro-latest"
    installed_commit = installed_build_commit()
    if (cached.get("branch") != expected_branch or cached.get("current_commit") != installed_commit
            or cached.get("release_tag") != expected_release_tag):
        cached = {}  # A comparison for another installation cannot describe this one.
    refreshing = not cached or not 0 <= age <= 600
    if refreshing and not app_version_refresh_lock.locked():
        threading.Thread(target=refresh_application_version_cache, daemon=True).start()
    if cached:
        return {**cached, "outdated": None if refreshing else cached.get("outdated"), "refreshing": refreshing}
    return {
        "branch": expected_branch, "current_commit": installed_commit, "latest_commit": "",
        "outdated": None, "checked_at": None, "error": "", "refreshing": True,
    }


def installed_executable_version(command: str, *arguments: str) -> str:
    output = run(command, *arguments, timeout=5)
    match = re.search(r"\bv?(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)\b", output)
    return match.group(1) if match else ""


def installed_python_package_version_or_empty(package: str) -> str:
    try:
        return installed_python_package_version(package)
    except PackageNotFoundError:
        return ""


def installed_node_package_version(package: str) -> str:
    try:
        package_file = INSTALL_DIR / "node_modules" / package / "package.json"
        data = json.loads(package_file.read_text(encoding="utf-8"))
        return str(data.get("version", ""))
    except (OSError, TypeError, ValueError):
        return ""


def application_dependency_versions() -> list[dict[str, str]]:
    """Return versions actually installed in the application runtime."""
    return [
        {"id": "caddy", "name": "Caddy", "version": installed_executable_version("caddy", "version")},
        {"id": "node", "name": "Node.js", "version": installed_executable_version("node", "--version")},
        {"id": "python", "name": "Python", "version": platform.python_version()},
        {"id": "fastapi", "name": "FastAPI", "version": installed_python_package_version_or_empty("fastapi")},
        {"id": "uvicorn", "name": "Uvicorn", "version": installed_python_package_version_or_empty("uvicorn")},
        {"id": "pydantic-settings", "name": "Pydantic Settings", "version": installed_python_package_version_or_empty("pydantic-settings")},
        {"id": "vinext", "name": "Vinext", "version": installed_node_package_version("vinext")},
        {"id": "next", "name": "Next.js", "version": installed_node_package_version("next")},
        {"id": "react", "name": "React", "version": installed_node_package_version("react")},
        {"id": "react-dom", "name": "React DOM", "version": installed_node_package_version("react-dom")},
    ]


def service_details(service_id: str, definition: dict) -> dict:
    unit = definition["unit"]
    observation = observe_service(unit)
    if service_id == "ssh":
        observation = ssh_observation(observation, observe_service("ssh.socket"))
    details = {
        **observation,
        "id": service_id,
        "name": definition["name"],
        "unit": "ssh.service + ssh.socket" if service_id == "ssh" else unit,
        "controls": definition["controls"],
        "disabled_controls": definition.get("disabled_controls", []),
    }
    if definition.get("component_id"):
        details["management"] = ComponentRegistry(DATA_DIR).management(definition["component_id"])
        if details["management"]["state"] != "managed":
            details["controls"] = []
            details["disabled_controls"] = []
    return details


def default_automation() -> dict:
    from automation_schedule import default_settings
    return default_settings()


def read_automation() -> dict:
    try:
        stored = json.loads(AUTOMATION_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        stored = {}
    defaults = default_automation()
    return {key: {**defaults[key], **stored.get(key, {})} for key in defaults}


def timer_details(timer_id: str) -> dict:
    unit = f"vps-control-auto-{timer_id}.timer"
    observation = observe_service(unit, timer=True)
    return {
        "unit": unit,
        "installed": observation["unit_present"],
        "active": observed_active(observation),
        "last_trigger": observation.get("last_trigger"),
        "next_run": observation.get("next_run"),
        "runtime": observation["runtime"],
    }


@app.get('/api/observability/events')
def observability_events(minutes: int = 60, request_id: str | None = None, service: str | None = None,
                         errors: bool = False, limit: int = 60, trace_id: str | None = None, operation_id: str | None = None,
                         profile_id: str | None = None, _: None = Depends(require_token)) -> dict:
    import observability_control
    return observability_control.evidence(sys.modules[__name__], minutes, request_id, service, errors, limit, trace_id, operation_id, profile_id)


@app.post('/api/observability/diagnose/{tool}')
def diagnostic_report(tool: Literal['vps_incident', 'vps_changes', 'vps_probe', 'vps_compare'],
                      body: dict, _: None = Depends(require_token)) -> dict:
    return diagnostic_tools.call(sys.modules[__name__], tool, {'body': body}, 'panel')


@app.get('/api/observability/settings')
def observability_settings(_: None = Depends(require_token)) -> dict:
    import observability_control
    return observability_control.evidence(sys.modules[__name__])['settings']


@app.get('/api/assistant/alerts')
def owner_alert_status(_: None = Depends(require_token)) -> dict:
    import telegram_alerts
    return telegram_alerts.status(sys.modules[__name__])


@app.put('/api/assistant/alerts')
def owner_alert_config(payload: dict, _: None = Depends(require_token)) -> dict:
    import telegram_alerts
    from pydantic import ValidationError
    try: parsed = telegram_alerts.Settings.model_validate(payload)
    except ValidationError: raise HTTPException(422, 'Некорректные настройки алертов') from None
    return telegram_alerts.configure(sys.modules[__name__], parsed)


@app.post('/api/assistant/alerts/test')
def owner_alert_test(_: None = Depends(require_token)) -> dict:
    import telegram_alerts
    return telegram_alerts.test(sys.modules[__name__])


@app.get('/api/assistant/alerts/catalog')
def owner_alert_catalog(_: None = Depends(require_token)) -> dict:
    import alert_watches
    return alert_watches.catalog(sys.modules[__name__])


@app.get('/api/assistant/alerts/rules')
def owner_alert_rules(_: None = Depends(require_token)) -> dict:
    import diagnostic_rules
    return diagnostic_rules.read(sys.modules[__name__])


@app.put('/api/assistant/alerts/rules')
def owner_alert_rules_config(payload: dict, _: None = Depends(require_token)) -> dict:
    import diagnostic_rules
    from pydantic import ValidationError
    try: parsed = diagnostic_rules.Rules.model_validate(payload)
    except ValidationError: raise HTTPException(422, 'Некорректные правила диагностических алертов') from None
    return diagnostic_rules.save(sys.modules[__name__], parsed)


@app.put('/api/observability/settings')
def update_observability_settings(payload: observability.Settings, _: None = Depends(require_token)) -> dict:
    import observability_control
    return observability_control.configure(sys.modules[__name__], payload)


@app.get('/api/observability/connections')
def observability_connections(_: None = Depends(require_token)) -> dict:
    import observability_control
    return observability_control.connections(sys.modules[__name__])


@app.get('/api/observability/network')
def host_network_observation(source: str = 'ss', protocol: str = 'tcp', family: str = 'ipv4', state: str = 'established',
                             limit: int = 60, _: None = Depends(require_token)) -> dict:
    import network_observer
    return network_observer.collect(sys.modules[__name__], network_observer.parse({
        'source': source, 'protocol': protocol, 'family': family, 'state': state, 'limit': limit}))


@app.get('/api/observability/journal')
def observability_journal(service: str = 'application', minutes: int = 60, priority: str = 'info',
                          limit: int = 60, cursor: str | None = None, _: None = Depends(require_token)) -> dict:
    import observability_control
    return observability_control.journal(sys.modules[__name__], service, minutes, priority, limit, cursor=cursor)


@app.get('/api/observability/journal/stream')
async def observability_journal_stream(request: Request, service: str = 'application', minutes: int = 60,
                                        priority: str = 'info', cursor: str | None = None,
                                        _: None = Depends(require_token)):
    import hashlib
    import journal_stream
    import observability_control
    from pydantic import ValidationError
    try: query = observability_control.JournalQuery(service=service, minutes=minutes, priority=priority, cursor=cursor)
    except ValidationError: raise HTTPException(422, 'Некорректные фильтры журнала') from None
    observability_control.journal_arguments(sys.modules[__name__], **query.model_dump(), follow=True)
    user = hashlib.sha256(request.headers.get('authorization', '').encode()).hexdigest()
    lease = journal_stream.reserve(user)
    return journal_stream.Response(journal_stream.events(sys.modules[__name__], request, lease, query), lease)


@app.get("/api/services/operation-history")
def operation_history_settings(_: None = Depends(require_token)) -> dict:
    try:
        return operation_policy.status(DATA_DIR)
    except (OSError, ValueError):
        raise HTTPException(status_code=503, detail="Настройки хранения истории операций недоступны; очистка приостановлена") from None


@app.put("/api/services/operation-history")
def update_operation_history_settings(payload: OperationHistorySettings, _: None = Depends(require_token)) -> dict:
    try:
        operation_policy.configure(DATA_DIR, payload.model_dump(exclude_none=True), payload.expected_revision)
        return operation_policy.status(DATA_DIR)
    except application_operation.OperationConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except (OSError, ValueError):
        raise HTTPException(status_code=503, detail="Не удалось сохранить настройки истории; проверьте текущее состояние") from None


@app.get("/api/services")
@observation_scope()
def services_status(_: None = Depends(require_token)) -> dict:
    failed = failed_unit_count()
    items = []
    definitions = managed_services()
    prime_services([definition["unit"] for definition in definitions.values()] + ["ssh.socket"],
                   timers=[f"vps-control-auto-{name}.timer" for name in ("reboot", "cleanup", "update")])
    for service_id, definition in definitions.items():
        details = service_details(service_id, definition)
        if details["unit_present"] is not False:
            items.append(details)
    panel_channels = configured_panel_channels()
    vpn_urls = [internal_panel_url(), *['http://' + item['address'] for item in subscription_access.interface_addresses().values()]]
    logging_values = {}
    if LOGGING_CONFIG_FILE.exists():
        for line in LOGGING_CONFIG_FILE.read_text(encoding="utf-8").splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                logging_values[key.strip()] = value.strip().strip('"')
    try:
        retention_days = max(0, min(365, int(logging_values.get("LOG_RETENTION_DAYS", "30") or 30)))
    except ValueError:
        retention_days = 30
    return {
        "items": items,
        "failed_units": failed,
        "reboot_required": Path("/var/run/reboot-required").exists(),
        "automation": read_automation(),
        "automation_recovery_required": AUTOMATION_FILE.with_name("automation-recovery.json").exists(),
        "timers": {
            "reboot": timer_details("reboot"), "cleanup": timer_details("cleanup"),
            "update": timer_details("update"),
        },
        "panel_access": {
            "mode": os.getenv("ACCESS_MODE", "external"),
            "public": os.getenv("ACCESS_MODE", "external") != "vpn",
            "vpn_urls": vpn_urls,
            "internal_url": internal_panel_url(),
            "external_url": external_panel_url(),
            "available_channels": panel_channels,
            "can_enable": bool(panel_channels),
        },
        "service_mode": {"active": SERVICE_MODE_FILE.exists()},
        "logging": {
            "persistent": logging_values.get("LOG_PERSISTENT", "yes") == "yes",
            "retention_days": retention_days,
            "automatic_cleanup": retention_days > 0,
            "disk_usage": run("journalctl", "--disk-usage"),
        },
    }


@app.get("/api/live-status")
def live_status(_: None = Depends(require_token)) -> dict:
    """Cheap sub-second telemetry without diagnostics, package checks or ICMP."""
    resources = system_resources()
    ufw_config = Path("/etc/ufw/ufw.conf")
    unavailable = []

    def source(name, read):
        try:
            return read()
        except (OSError, ValueError, KeyError, subprocess.SubprocessError, HTTPException):
            unavailable.append(name)
            return None

    live_clients = []  # Standalone Direct clients are retired in PRO.

    def protocol_live(protocol: str, interface: str) -> dict:
        active = Path(f"/sys/class/net/{interface}").exists()
        peers = run(protocol, 'show', interface, 'peers', check=True).splitlines() if active else []
        handshakes = run(protocol, 'show', interface, 'latest-handshakes', check=True).splitlines() if active else []
        online = sum(1 for row in handshakes if len(row.split()) == 2 and row.split()[1].isdigit()
                     and 0 < time.time() - int(row.split()[1]) < 180)
        statistics = Path(f"/sys/class/net/{interface}/statistics")
        try:
            received = int((statistics / "rx_bytes").read_text())
            transmitted = int((statistics / "tx_bytes").read_text())
        except (OSError, ValueError):
            # A missing interface is stopped; unreadable counters on a present
            # interface are not a measurement of zero traffic.
            if Path(f"/sys/class/net/{interface}").exists():
                raise
            received = transmitted = 0
        return {
            "active": Path(f"/sys/class/net/{interface}").exists(),
            "peers": len(peers),
            "online_peers": online,
            "interface_rx_bytes": received,
            "interface_tx_bytes": transmitted,
        }

    return {
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "resources": resources,
        "protocols": {
            "wg": source("wg", lambda: protocol_live("wg", "mh-wg0")),
            "awg": source("awg", lambda: protocol_live("awg", "mh-awg0")),
        },
        "clients": live_clients,
        "security": source("security", lambda: {
            "firewall_active": (
                ufw_config.exists()
                and "ENABLED=yes" in ufw_config.read_text(encoding="utf-8")
            ),
            "fail2ban_active": Path("/run/fail2ban/fail2ban.sock").exists(),
            "ssh_listening": ssh_listener_state(run("ss", "-Hlnt", check=True).splitlines())[0],
        }),
        "unavailable": unavailable,
    }


def manage_ssh_units(action: Literal["start", "stop", "restart"]) -> None:
    """Control OpenSSH without starting its socket and service together."""
    if action == "stop":
        run("systemctl", "stop", "ssh.socket", "ssh.service", timeout=30, check=True)
        return

    socket_active = run("systemctl", "is-active", "ssh.socket") == "active"
    service_active = run("systemctl", "is-active", "ssh.service") == "active"
    socket_enabled = run("systemctl", "is-enabled", "ssh.socket") in (
        "enabled", "enabled-runtime", "static",
    )
    unit = "ssh.socket" if socket_active or (not service_active and socket_enabled) else "ssh.service"
    run("systemctl", action if (socket_active or service_active) else "start", unit, timeout=30, check=True)


def service_action_definition(service_id: str, payload: ServiceAction) -> dict:
    definition = managed_services().get(service_id)
    if not definition:
        raise HTTPException(status_code=404, detail="Unknown managed service")
    if definition.get("component_id"):
        require_owned_components(definition["component_id"])
    if payload.action not in definition["controls"]:
        raise HTTPException(status_code=409, detail="Action is not allowed for this service")
    if payload.action == "stop" and os.getenv("ACCESS_MODE", "external") == "vpn":
        module = service_id.removeprefix('mihomo-')
        if service_id == 'mihomo' or module in subscription_access.TRANSPORTS and not subscription_access.available(DATA_DIR, excluded={module}):
            raise HTTPException(409, "Сначала откройте публичный доступ: нельзя остановить последний канал подписки Mihomo")
    if service_id == "ssh" and payload.action == "stop":
        vpn_ready = bool(configured_panel_channels())
        panel_ready = (
            run("systemctl", "is-active", "vps-control-api.service") == "active"
            and run("systemctl", "is-active", "vps-control-web.service") == "active"
            and run("systemctl", "is-active", "caddy.service") == "active"
        )
        if not vpn_ready or not panel_ready:
            raise HTTPException(
                status_code=409,
                detail="SSH cannot be stopped until the VPN and control panel recovery path are active",
            )
    return definition


def perform_service_action(service_id: str, payload: ServiceAction) -> dict:
    definition = service_action_definition(service_id, payload)
    if service_id == 'updates':
        import automation_transaction
        if AUTOMATION_FILE.is_symlink(): raise HTTPException(409, 'Файл расписаний заменён ссылкой')
        if AUTOMATION_FILE.exists():
            try:
                value = json.loads(AUTOMATION_FILE.read_text(encoding='utf-8'))
                AutomationSettings.model_validate(value)
            except (OSError, ValueError): raise HTTPException(409, 'Сохранённые расписания повреждены; сначала восстановите настройки') from None
        settings = AutomationSettings.model_validate(read_automation()).model_dump()
        settings['update']['enabled'] = payload.action != 'stop'
        script = INSTALL_DIR / 'scripts' / 'vps-control.sh'
        command = ['/bin/bash', str(script)] if script.exists() else [CONTROL_COMMAND]
        automation_transaction.configure(settings, AUTOMATION_FILE, command)
    elif service_id == "ssh":
        manage_ssh_units(payload.action)
    else:
        run("systemctl", payload.action, definition["unit"], timeout=30, check=True)
    observed = service_details(service_id, definition)
    expected = "stopped" if payload.action == "stop" else "running"
    if observed.get("runtime", {}).get("state") != expected:
        raise HTTPException(status_code=409, detail="Команда отправлена, но ожидаемое состояние службы не подтверждено. Проверьте диагностику перед следующим действием.")
    return observed


@app.post("/api/services/{service_id}/action", status_code=202)
def manage_service(service_id: str, payload: ServiceAction, _: None = Depends(require_token), operation_id: str | None = Header(default=None, alias="X-Operation-ID")) -> dict:
    action = f"service-action:{service_id}:{payload.action}"
    replay = replay_application_operation(operation_id, action)
    if replay:
        return replay
    service_action_definition(service_id, payload)
    return start_application_operation(action,
        [sys.executable, str(Path(__file__).with_name("service_worker.py")), service_id, payload.action],
        operation_id=operation_id, properties=(f"--property=EnvironmentFile={ENV_FILE}",))


@app.get("/api/application/cdn-security")
def cdn_security_status(operation_id: str | None = None, _: None = Depends(require_token)) -> dict:
    try:
        operation = cdn_operation.status(operation_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Некорректный идентификатор операции") from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Операция пока не найдена") from exc
    try:
        domains = sorted({route['domain'] for route in cdn_security.read_routes() if route.get('cloudflare', True)})
        return {**cdn_security.settings(), "operation": operation, "cloudflare_domains": domains}
    except (OSError, ValueError, KeyError):
        raise HTTPException(status_code=503, detail="Не удалось прочитать настройки Cloudflare CDN") from None


@app.put("/api/application/cdn-security", status_code=202)
def update_cdn_security(payload: CdnSecuritySettings, _: None = Depends(require_token)) -> dict:
    require_route_management()
    if payload.authenticated_origin_pulls and not (cdn_security.RESOURCES / "cloudflare-origin-pull-ca.pem").is_file():
        raise HTTPException(status_code=409, detail="В установленном релизе отсутствует публичный сертификат Cloudflare. Обновите приложение до исправленного релиза; настройки Cloudflare менять не требуется для устранения этой ошибки.")
    try:
        operation = cdn_operation.start(payload.authenticated_origin_pulls, payload.operation_id, CONTROL_COMMAND)
    except cdn_operation.OperationConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {**cdn_security.settings(), "operation": operation}


@app.get('/api/application/ech')
def ech_status(domain: str, _: None = Depends(require_token)) -> dict:
    try:
        domain = ech_settings.hostname(domain)
        result = ech_settings.record(domain)
        operation = cdn_operation.status()
        if operation and (operation.get('kind') != 'ech' or operation.get('domain') != domain):
            operation = None
        return {'record': result, 'operation': operation, 'capability': ech_settings.capability()}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.put('/api/application/ech', status_code=202)
def prepare_ech(payload: EchSettings, _: None = Depends(require_token)) -> dict:
    require_route_management()
    try:
        ech_settings.require_support()
        domain = ech_settings.check_domain(payload.domain)
        operation = cdn_operation.start(True, payload.operation_id, CONTROL_COMMAND, domain=domain)
    except (ValueError, cdn_operation.OperationConflict) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {**cdn_security.settings(), 'operation': operation}


@app.put("/api/services/panel-access", status_code=202)
def update_panel_access(payload: PanelAccessSettings, _: None = Depends(require_token), operation_id: str | None = Header(default=None, alias="X-Operation-ID")) -> dict:
    require_route_management()
    if payload.mode == "vpn":
        channels = configured_panel_channels()
        if not channels:
            raise HTTPException(status_code=409, detail="Сначала создайте действующую подписку Mihomo с работающим каналом")
    action = start_application_operation("access-mode", [CONTROL_COMMAND, "access-mode", payload.mode], operation_id=operation_id)
    return {**action, "mode": payload.mode, "internal_url": internal_panel_url(), "external_url": external_panel_url(),
            "available_channels": configured_panel_channels()}



@app.put("/api/services/service-mode")
def update_service_mode(payload: ServiceModeSettings, _: None = Depends(require_token), operation_id: str | None = Header(default=None, alias="X-Operation-ID")) -> dict:
    return {**start_application_operation("service-mode", [CONTROL_COMMAND, "service-mode", "enable" if payload.active else "disable"], operation_id=operation_id), "active": payload.active}



def start_control_task(name: str, *arguments: str, operation_id=None) -> dict:
    bundled_command = INSTALL_DIR / "scripts" / "vps-control.sh"
    command = (["/bin/bash", str(bundled_command), *arguments]
               if bundled_command.exists() else [CONTROL_COMMAND, *arguments])
    return start_application_operation(name, command, operation_id=operation_id)


@app.put("/api/services/logging", status_code=202)
def update_logging(payload: LoggingSettings, _: None = Depends(require_token), operation_id: str | None = Header(default=None, alias="X-Operation-ID")) -> dict:
    return start_control_task("logging-config", "logging-config",
                              "enable" if payload.persistent else "disable",
                              str(payload.retention_days), operation_id=operation_id)


@app.post("/api/services/logging/clear", status_code=202)
def clear_logs(_: None = Depends(require_token), operation_id: str | None = Header(default=None, alias="X-Operation-ID")) -> dict:
    return start_control_task("logs-clear", "logs-clear", operation_id=operation_id)


@app.put("/api/services/automation", status_code=202)
def update_automation(payload: AutomationSettings, _: None = Depends(require_token), operation_id: str | None = Header(default=None, alias="X-Operation-ID")) -> dict:
    return start_application_operation("automation-config",
        [sys.executable, str(Path(__file__).with_name("service_worker.py")), "--automation",
         json.dumps(payload.model_dump(), sort_keys=True, separators=(",", ":"))],
        operation_id=operation_id, properties=(f"--property=EnvironmentFile={ENV_FILE}",))


@app.post("/api/services/automation/recover", status_code=202)
def recover_automation(_: None = Depends(require_token), operation_id: str | None = Header(default=None, alias="X-Operation-ID")) -> dict:
    return start_application_operation("automation-recover",
        [sys.executable, str(Path(__file__).with_name("service_worker.py")), "--automation-recover"],
        operation_id=operation_id, properties=(f"--property=EnvironmentFile={ENV_FILE}",))


@app.get("/api/clients", dependencies=[Depends(require_active_client_api)])
def clients(_: None = Depends(require_token)) -> dict:
    return {"items": all_client_dump()}


@app.get("/api/dns")
def dns_status(_: None = Depends(require_token)) -> dict:
    settings_revision = network_settings_revision("dns-settings")
    settings = read_dns_settings()
    providers = dns_provider_list(settings)
    expected = {scope: ", ".join(dns_resolvers_for(settings, providers, scope)[0]) for scope in ("wg", "awg", "shadowsocks")}
    expected_vrx, selected = dns_resolvers_for(settings, providers, "vless-reality-xhttp")
    try:
        expected_vrx = dns_vrx_servers(settings, providers)
    except HTTPException:
        expected_vrx = []  # Older mixed DoH/plain policies need an explicit correction.
    effects = {
        "wg": current_env_value("WG_DNS", WG_DNS),
        "awg": current_env_value("AWG_DNS", AWG_DNS),
        "shadowsocks": current_env_value("SHADOWSOCKS_DNS", "не настроен"),
        "vless-reality-xhttp": actual_vrx_dns(),
    }
    installed = {
        "wg": WG_CONFIG.exists() and run("systemctl", "is-enabled", f"wg-quick@{WG_INTERFACE}.service") == "enabled",
        "awg": AWG_CONFIG.exists() and run("systemctl", "is-enabled", f"awg-quick@{AWG_INTERFACE}.service") == "enabled",
        "shadowsocks": run("systemctl", "is-enabled", "vps-control-shadowsocks.target") == "enabled",
        "vless-reality-xhttp": VLESS_CONFIG.exists() and run("systemctl", "is-enabled", "vps-control-vless-reality-xhttp.service") == "enabled",
    }
    return {
        "recovery_required": (DATA_DIR / "dns-recovery.json").exists(),
        "settings": {**settings, "revision": network_settings_revision("dns-settings", settings_revision)},
        "providers": providers,
        "protocol_effect": effects,
        "protocol_effect_details": {
            **direct_dns_effects(settings, providers),
            "wg": {"installed": installed["wg"], "value": effects["wg"], "scope": "new_profiles", "changes_existing": False, "matches_selected": effects["wg"] == expected["wg"]},
            "awg": {"installed": installed["awg"], "value": effects["awg"], "scope": "new_profiles", "changes_existing": False, "matches_selected": effects["awg"] == expected["awg"]},
            "shadowsocks": {"installed": installed["shadowsocks"], "value": effects["shadowsocks"], "scope": "client_recommendation", "changes_existing": False, "matches_selected": effects["shadowsocks"] == expected["shadowsocks"]},
            "vless-reality-xhttp": {"installed": installed["vless-reality-xhttp"], "value": effects["vless-reality-xhttp"], "scope": "server_xray", "changes_existing": True, "matches_selected": effects["vless-reality-xhttp"] == ", ".join(expected_vrx)},
        },
        "system": system_dns_state(),
    }


def update_dns_settings(payload: DnsSettingsUpdate, _: None = Depends(require_token)) -> dict:
    data = payload.model_dump(exclude={"expected_revision"})
    if data.get("custom"):
        for address in data["custom"]["addresses"]:
            try:
                ipaddress.ip_address(address)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=f"Некорректный DNS-адрес: {address}") from exc
        doh_url = data["custom"].get("doh_url", "")
        if doh_url and not re.fullmatch(r"https://[^\s]+", doh_url):
            raise HTTPException(status_code=422, detail="DoH URL должен использовать HTTPS")
    providers = dns_provider_list(data)
    selected = next((item for item in providers if item["id"] == data["selected_id"]), None)
    if not selected:
        raise HTTPException(status_code=422, detail="Выбранный DNS-профиль не найден")
    profiles = data.get("profiles") or {}
    allowed_scopes = {"system", "wg", "awg", "shadowsocks", "vless-reality-xhttp", "openvpn", "ikev2"}
    if set(profiles) - allowed_scopes:
        raise HTTPException(status_code=422, detail="DNS этого компонента не управляется страницей Сеть. Mihomo настраивается отдельно")
    for profile_id in profiles.values():
        if not next((item for item in providers if item["id"] == profile_id), None):
            raise HTTPException(status_code=422, detail="Один из DNS-профилей не найден")
    if data.get("fallback_id") and not any(item["id"] == data["fallback_id"] for item in providers):
        raise HTTPException(status_code=422, detail="Резервный DNS-профиль не найден")
    def resolver_for(scope: str) -> tuple[list[str], dict]:
        return dns_resolvers_for(data, providers, scope)
    system_addresses, _ = resolver_for("system")
    wg_addresses, _ = resolver_for("wg")
    awg_addresses, _ = resolver_for("awg")
    ss_addresses, _ = resolver_for("shadowsocks")
    vrx_addresses, vrx_provider = resolver_for("vless-reality-xhttp")
    vrx_servers = dns_vrx_servers(data, providers) if data["apply_vrx"] else vrx_addresses
    tunnel_updates = []
    for scope, config, settings_file in (("openvpn", OPENVPN_CONFIG, OPENVPN_SETTINGS), ("ikev2", IKEV2_CONFIG, IKEV2_SETTINGS)):
        if data[f"apply_{scope}"] and config.exists():
            tunnel_updates.append((scope, config, settings_file, resolver_for(scope)[0]))
    for scope in ("wg", "awg", "openvpn", "ikev2"):
        if data[f"apply_{scope}"] and any(ipaddress.ip_address(address).version != 4 for address in resolver_for(scope)[0]):
            raise HTTPException(status_code=422, detail=f"{scope}: основной и резервный DNS должны быть IPv4, чтобы не выходить за IPv4-маршрут туннеля")
    addresses = ", ".join(wg_addresses)
    env_updates = {}
    if data["apply_wg"]:
        env_updates["WG_DNS"] = addresses
    if data["apply_awg"]:
        env_updates["AWG_DNS"] = ", ".join(awg_addresses)
    if data["apply_shadowsocks"]:
        env_updates["SHADOWSOCKS_DNS"] = ", ".join(ss_addresses)
    if data["apply_vrx"]:
        env_updates["VRX_DNS"] = ", ".join(vrx_servers)
    tunnel_originals = {path: path.read_bytes() for _, config, settings_file, _ in tunnel_updates for path in (config, settings_file)}
    # Preflight is deliberately before snapshots and mutations: failure leaves live state untouched.
    plain_addresses = set()
    for scope, enabled in (("system", data["apply_system"]), ("wg", data["apply_wg"]), ("awg", data["apply_awg"]), ("shadowsocks", data["apply_shadowsocks"]), ("openvpn", data["apply_openvpn"]), ("ikev2", data["apply_ikev2"])):
        if enabled:
            plain_addresses.update(resolver_for(scope)[0])
    with ThreadPoolExecutor(max_workers=8) as pool:
        reachable = list(pool.map(lambda address: dns_wire_query(address)[0], sorted(plain_addresses)))
    if not all(reachable):
        raise HTTPException(status_code=422, detail="Один из выбранных DNS не ответил на проверку. Рабочие настройки не изменены")
    if data["apply_vrx"] and VLESS_CONFIG.exists():
        try:
            for server in vrx_servers:
                probe_xray_dns(build_xray_dns([server], data["bootstrap_id"]), XRAY_BIN)
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            raise HTTPException(status_code=422, detail="Проверка DNS через Xray не прошла. Проверьте основной DNS, резерв и bootstrap. Рабочие настройки не изменены") from exc
    env_original = ENV_FILE.read_bytes() if ENV_FILE.exists() else None
    vrx_original = VLESS_CONFIG.read_bytes() if data["apply_vrx"] and VLESS_CONFIG.exists() else None
    settings_original = DNS_SETTINGS_FILE.read_bytes() if DNS_SETTINGS_FILE.exists() else None
    system_dropin_original = SYSTEM_RESOLVED_DROPIN.read_bytes() if SYSTEM_RESOLVED_DROPIN.exists() else None
    resolv_original = SYSTEM_RESOLV_CONF.read_bytes() if SYSTEM_RESOLV_CONF.exists() and not SYSTEM_RESOLV_CONF.is_symlink() else None
    temporary = DNS_SETTINGS_FILE.with_suffix(".tmp")
    try:
        if data["apply_system"]:
            apply_system_dns(system_addresses)
        elif SYSTEM_RESOLVED_DROPIN.exists():
            SYSTEM_RESOLVED_DROPIN.unlink()
            if run("systemctl", "is-active", "systemd-resolved.service") == "active":
                run("systemctl", "restart", "systemd-resolved", check=True)
        if env_updates:
            persist_env_values(env_updates)
        if vrx_original is not None:
            apply_vrx_dns(vrx_servers, bootstrap_id=data["bootstrap_id"])
        for scope, config, settings_file, resolvers in tunnel_updates:
            apply_tunnel_dns(scope, config, settings_file, resolvers)
        DNS_SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.chmod(temporary, 0o600)
        temporary.replace(DNS_SETTINGS_FILE)
    except Exception as exc:
        logger.exception("DNS settings transaction failed; restoring previous state")
        recovery_failed = False

        def restore_step(callback):
            nonlocal recovery_failed
            try:
                callback()
            except Exception:
                recovery_failed = True
                logger.exception("DNS rollback step failed; continuing remaining recovery steps")

        def restore_file(path, original, mode=None):
            if original is None:
                path.unlink(missing_ok=True)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(original)
                if mode is not None:
                    os.chmod(path, mode)

        for path, original in tunnel_originals.items():
            restore_step(lambda path=path, original=original: restore_file(path, original))
        for scope, _, _, _ in tunnel_updates:
            restore_step(lambda scope=scope: restart_dns_tunnel(scope))
        restore_step(lambda: restore_file(ENV_FILE, env_original, 0o600))
        restore_step(lambda: restore_file(DNS_SETTINGS_FILE, settings_original, 0o600))
        if vrx_original is not None:
            restore_step(lambda: restore_file(VLESS_CONFIG, vrx_original, 0o640))
            restore_step(lambda: os.chown(VLESS_CONFIG, 0, 65534))
            restore_step(restart_vless_service)
        restore_step(lambda: restore_file(SYSTEM_RESOLVED_DROPIN, system_dropin_original, 0o644))
        if resolv_original is not None:
            restore_step(lambda: restore_file(SYSTEM_RESOLV_CONF, resolv_original))

        def restore_system_runtime():
            observation = observe_service("systemd-resolved.service")
            if observation["unit_present"] is False:
                return
            if observation["runtime"]["state"] in {"unknown", "error"}:
                raise RuntimeError("System DNS runtime cannot be confirmed")
            if observation["runtime"]["state"] == "running":
                run("systemctl", "restart", "systemd-resolved", check=True)

        restore_step(restore_system_runtime)
        detail = ("Не удалось полностью восстановить DNS; проверьте настройки и службы перед повтором"
                  if recovery_failed else "Изменение DNS не применено. Файлы прежних настроек восстановлены; проверьте работоспособность подключений")
        raise HTTPException(status_code=500, detail=detail) from exc
    finally:
        temporary.unlink(missing_ok=True)
    return dns_status()


@app.post("/api/dns/check", dependencies=[Depends(require_active_client_api)])
def check_dns(payload: DnsCheckRequest, _: None = Depends(require_token)) -> dict:
    providers = dns_provider_list()
    if payload.provider_id:
        providers = [item for item in providers if item["id"] == payload.provider_id]
        if not providers:
            raise HTTPException(status_code=404, detail="DNS-профиль не найден")
    with ThreadPoolExecutor(max_workers=min(8, max(1, len(providers)))) as pool:
        results = list(pool.map(check_dns_provider, providers))
    return {"checked_at": datetime.now(timezone.utc).isoformat(), "items": results}


def configure_vless_transport(stream: dict, transport: str, path: str = "/") -> None:
    """Switch transport without disturbing REALITY settings or client UUIDs."""
    for key in ("xhttpSettings", "rawSettings", "grpcSettings"):
        stream.pop(key, None)
    stream["network"] = transport
    if transport == "xhttp":
        stream["xhttpSettings"] = {"path": path, "mode": "auto", "extra": {
            "xPaddingBytes": "100-1000", "xmux": {"maxConcurrency": "8-16", "hMaxRequestTimes": "600-900", "hMaxReusableSecs": "1800-3000"},
        }}
    elif transport == "grpc":
        stream["grpcSettings"] = {"serviceName": path.lstrip("/") or "vless", "multiMode": False}
    else:
        stream["rawSettings"] = {"header": {"type": "none"}}


def vless_reality_inbound(config: dict) -> dict:
    return next(
        (item for item in config.get("inbounds", []) if item.get("tag") == "vless-reality-xhttp"),
        config["inbounds"][0],
    )


def vless_client_query(
    config: dict,
    reality: dict,
    fingerprint: str = "chrome",
    transport: str | None = None,
    path: str | None = None,
    xhttp_mode: str | None = None,
    xpadding: str | None = None,
    xmux_concurrency: int | None = None,
    sni: str | None = None,
) -> dict[str, str]:
    stream = vless_reality_inbound(config)["streamSettings"]
    transport = transport or str(stream.get("network", "xhttp"))
    target_host = reality.get("TARGET", "ya.ru:443").rsplit(":", 1)[0]
    values = {"encryption": "none", "security": "reality", "sni": sni or target_host, "fp": fingerprint, "pbk": reality.get("PUBLIC_KEY", ""), "sid": reality.get("SHORT_ID", "")}
    if transport == "xhttp":
        settings = stream.get("xhttpSettings", {})
        extra = settings.get("extra", {})
        if xpadding:
            extra = {**extra, "xPaddingBytes": xpadding}
        if xmux_concurrency:
            extra = {**extra, "xmux": {**extra.get("xmux", {}), "maxConcurrency": str(xmux_concurrency)}}
        values.update({"type": "xhttp", "host": target_host, "path": path or str(settings.get("path", "/")), "mode": xhttp_mode or str(settings.get("mode", "auto")), "alpn": "h2", "extra": json.dumps(extra, separators=(",", ":"))})
    elif transport == "grpc":
        values.update({"type": "grpc", "serviceName": (path or str(stream.get("grpcSettings", {}).get("serviceName", "vless"))).lstrip("/"), "mode": "gun", "alpn": "h2"})
    else:
        values["type"] = "tcp"
    return values


def vless_cdn_client_query(reality: dict, fingerprint: str = "chrome", domain: str | None = None, transport: str | None = None, xhttp_mode: str | None = None, path: str | None = None) -> dict[str, str]:
    transport = transport or reality.get("CDN_TRANSPORT", "websocket")
    path = path or reality.get("CDN_PATH", reality.get("WS_PATH", "/"))
    endpoint_domain = domain or reality.get("CDN_DOMAIN", VLESS_CDN_DOMAIN)
    values = {
        "encryption": "none", "security": "tls", "sni": endpoint_domain,
        "fp": fingerprint, "host": endpoint_domain,
    }
    if transport == "xhttp":
        values.update({"type": "xhttp", "path": path, "mode": xhttp_mode or reality.get("CDN_XHTTP_MODE", "auto"), "alpn": "h2"})
    elif transport == "grpc":
        values.update({"type": "grpc", "serviceName": path.lstrip("/"), "mode": "gun", "alpn": "h2"})
    elif transport == "httpupgrade":
        values.update({"type": "httpupgrade", "path": path, "alpn": "http/1.1"})
    else:
        values.update({"type": "ws", "path": path, "alpn": "http/1.1"})
    return values


def vless_tls_client_query(reality: dict, fingerprint: str = "chrome", transport: str | None = None, xhttp_mode: str | None = None, path: str | None = None) -> dict[str, str]:
    mapped = dict(reality)
    mapped.update({"CDN_DOMAIN": reality.get("TLS_DOMAIN", ""), "CDN_PATH": reality.get("TLS_PATH", "/"), "CDN_TRANSPORT": reality.get("TLS_TRANSPORT", "xhttp"), "CDN_XHTTP_MODE": reality.get("TLS_XHTTP_MODE", "auto")})
    return vless_cdn_client_query(mapped, fingerprint, transport=transport, xhttp_mode=xhttp_mode, path=path)


def vless_stream_profile(inbound: dict) -> dict[str, str]:
    """Return the client-visible shape of one already configured listener."""
    stream = inbound.get("streamSettings", {})
    transport = str(stream.get("network", "xhttp"))
    if transport == "xhttp":
        settings = stream.get("xhttpSettings", {})
        return {"transport": transport, "path": str(settings.get("path", "/")), "xhttp_mode": str(settings.get("mode", "auto"))}
    if transport == "grpc":
        service = str(stream.get("grpcSettings", {}).get("serviceName", "vless")).lstrip("/") or "vless"
        return {"transport": transport, "path": f"/{service}", "xhttp_mode": "auto"}
    return {"transport": "raw" if transport in {"raw", "tcp"} else transport, "path": "", "xhttp_mode": "auto"}


def validate_vless_client_route(settings: ClientConnectionSettings, route: str, inbound: dict, reality: dict) -> dict[str, str]:
    """Reject exports that do not match the listener receiving the connection."""
    profile = vless_stream_profile(inbound)
    requested_transport = str(getattr(settings, {"direct": "transport", "tls": "tls_transport", "cdn": "cdn_transport"}[route]))
    if requested_transport != profile["transport"]:
        raise HTTPException(status_code=422, detail=f"Транспорт {route.upper()} не совпадает с активным listener: {profile['transport']}")
    if route == "direct":
        if profile["transport"] != "raw" and settings.transport_path != profile["path"]:
            raise HTTPException(status_code=422, detail=f"Путь Direct listener изменён; используйте {profile['path']}")
        stream = inbound.get("streamSettings", {})
        target_host = str(reality.get("TARGET", "ya.ru:443")).rsplit(":", 1)[0]
        server_names = stream.get("realitySettings", {}).get("serverNames", [])
        allowed_sni = {str(value).strip().lower() for value in server_names if value} or {target_host.lower()}
        if settings.sni and settings.sni.strip().lower() not in allowed_sni:
            raise HTTPException(status_code=422, detail="SNI не обслуживается активным REALITY listener")
        requested_mode = settings.xhttp_mode
    else:
        requested_mode = settings.tls_xhttp_mode if route == "tls" else settings.cdn_xhttp_mode
    if profile["transport"] == "xhttp" and requested_mode != profile["xhttp_mode"]:
        raise HTTPException(status_code=422, detail=f"Режим XHTTP {route.upper()} не совпадает с активным listener: {profile['xhttp_mode']}")
    return profile


def valid_hostname(value: str) -> bool:
    return bool(re.fullmatch(r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", value))


def valid_network_endpoint(value: str) -> bool:
    """External relay endpoints may be published as a hostname or an IP."""
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        return valid_hostname(value)


def direct_tls_domain_ready(domain: str) -> bool:
    try:
        resolved = {row[4][0] for row in socket.getaddrinfo(domain, 443, type=socket.SOCK_STREAM)}
    except socket.gaierror:
        return False
    expected = {value for value in (PUBLIC_IPV4, PUBLIC_IPV6) if value}
    return bool(expected and resolved & expected)


def update_key_value_file(path: Path, values: dict[str, str], quoted: bool) -> None:
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    for key, value in values.items():
        encoded = value.replace("\\", "\\\\").replace('"', '\\"') if quoted else value
        line = f'{key}="{encoded}"' if quoted else f"{key}={encoded}"
        if re.search(rf"(?m)^{re.escape(key)}=", text):
            text = re.sub(rf"(?m)^{re.escape(key)}=.*$", lambda _: line, text)
        else:
            text = text.rstrip() + "\n" + line + "\n"
    path.write_text(text, encoding="utf-8")
    os.chmod(path, 0o600)


def cdn_stream(transport: str, path: str, xhttp_mode: str = "auto") -> dict:
    stream = {"network": transport, "security": "none"}
    if transport == "xhttp":
        stream["xhttpSettings"] = {"path": path, "mode": xhttp_mode}
    elif transport == "grpc":
        stream["grpcSettings"] = {"serviceName": path.lstrip("/") or "vless", "multiMode": False}
    elif transport == "httpupgrade":
        stream["httpupgradeSettings"] = {"path": path}
    else:
        stream["network"] = "websocket"
        stream["wsSettings"] = {"path": path}
    return stream


def configure_vless_cdn(config: dict, reality: dict, enabled: bool, domain: str, transport: str = "websocket", xhttp_mode: str = "auto") -> None:
    """Add or remove the CDN inbound while preserving every VLESS UUID."""
    managed_tags = {"vless-cdn", "vless-cdn-websocket", "vless-tls-websocket"}
    inbounds = config.get("inbounds", [])
    existing = next((item for item in inbounds if item.get("tag") in managed_tags), None)
    reality["CDN_ENABLED"] = "yes" if enabled else "no"
    reality["CDN_DOMAIN"] = domain
    reality["CDN_PORT"] = str(VLESS_CDN_PORT)
    reality["CDN_TRANSPORT"] = transport
    reality["CDN_XHTTP_MODE"] = xhttp_mode
    if not enabled:
        config["inbounds"] = [item for item in inbounds if item.get("tag") not in managed_tags]
        return
    clients_by_id: dict[str, dict] = {}
    for inbound in inbounds:
        if inbound.get("protocol") != "vless":
            continue
        for client in inbound.get("settings", {}).get("clients", []):
            if client.get("id"):
                clients_by_id[str(client["id"])] = client
    cdn_path = reality.get("CDN_PATH") or reality.get("WS_PATH") or "/" + secrets.token_hex(16)
    cdn_inbound = existing or {}
    cdn_inbound.update({
        "tag": "vless-cdn", "listen": "127.0.0.1", "port": VLESS_CDN_PORT, "protocol": "vless",
        "settings": {"clients": list(clients_by_id.values()), "decryption": "none"},
        "streamSettings": cdn_stream(transport, cdn_path, xhttp_mode),
        "sniffing": {"enabled": True, "destOverride": ["http", "tls", "quic"], "routeOnly": True},
    })
    if existing is None:
        inbounds.append(cdn_inbound)
    reality["CDN_PATH"] = cdn_path
    reality["WS_PATH"] = cdn_path


def configure_vless_tls(config: dict, reality: dict, enabled: bool, domain: str, transport: str = "xhttp", xhttp_mode: str = "auto") -> None:
    """Configure a direct TLS hostname terminated by Caddy, independently from CDN."""
    inbounds = config.get("inbounds", [])
    existing = next((item for item in inbounds if item.get("tag") == "vless-tls"), None)
    reality.update({"TLS_ENABLED": "yes" if enabled else "no", "TLS_DOMAIN": domain, "TLS_PORT": str(VLESS_TLS_PORT), "TLS_TRANSPORT": transport, "TLS_XHTTP_MODE": xhttp_mode})
    if not enabled:
        config["inbounds"] = [item for item in inbounds if item.get("tag") != "vless-tls"]
        return
    clients = {str(client["id"]): client for inbound in inbounds if inbound.get("protocol") == "vless" for client in inbound.get("settings", {}).get("clients", []) if client.get("id")}
    path = reality.get("TLS_PATH") or "/" + secrets.token_hex(16)
    inbound = existing or {}
    inbound.update({"tag": "vless-tls", "listen": "127.0.0.1", "port": VLESS_TLS_PORT, "protocol": "vless", "settings": {"clients": list(clients.values()), "decryption": "none"}, "streamSettings": cdn_stream(transport, path, xhttp_mode), "sniffing": {"enabled": True, "destOverride": ["http", "tls", "quic"], "routeOnly": True}})
    if existing is None:
        inbounds.append(inbound)
    reality["TLS_PATH"] = path


def write_vless_cdn_snippet(enabled: bool, domain: str, path: str, transport: str = "websocket") -> None:
    routes: list[dict] = cdn_security.native_xray_routes(VLESS_CONFIG, CLIENTS_FILE)
    if enabled:
        configured = read_network_endpoint_settings().get("cdn_domains", [])
        domains = list(dict.fromkeys([domain, *(configured if isinstance(configured, list) else [])]))
        confirmed = [value for value in domains if value and network_endpoint_check("cdn", str(value))["ready"]]
        for value in confirmed or [domain]:
            routes.append({"domain": value, "path": path, "port": VLESS_CDN_PORT, "transport": transport})
    direct = dict(line.split("=", 1) for line in VLESS_ENV.read_text(encoding="utf-8").splitlines() if "=" in line) if VLESS_ENV.exists() else {}
    if direct.get("TLS_ENABLED") == "yes" and direct.get("TLS_DOMAIN") and direct.get("TLS_PATH"):
        routes.append({"domain": direct["TLS_DOMAIN"], "path": direct["TLS_PATH"], "port": int(direct.get("TLS_PORT", VLESS_TLS_PORT)), "transport": direct.get("TLS_TRANSPORT", "xhttp"), "cloudflare": False})
    if MIHOMO_VLESS_CDN_ROUTES.exists():
        for descriptor in MIHOMO_VLESS_CDN_ROUTES.glob("*.json"):
            try:
                value = json.loads(descriptor.read_text(encoding="utf-8"))
                if value.get("domain") and value.get("path") and value.get("port"):
                    value.setdefault("cloudflare", not descriptor.stem.startswith("tls-"))
                    routes.append(value)
            except (OSError, ValueError, TypeError):
                continue
    grouped: dict[str, list[dict]] = {}
    for route in routes:
        grouped.setdefault(str(route["domain"]), []).append(route)
    VLESS_CDN_SNIPPET.parent.mkdir(parents=True, exist_ok=True)
    with VLESS_CDN_SNIPPET.with_suffix(".lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not grouped:
            VLESS_CDN_SNIPPET.unlink(missing_ok=True)
            return
        lines = cdn_security.render_routes(routes).splitlines()
        temporary = VLESS_CDN_SNIPPET.with_suffix(".tmp")
        temporary.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.chmod(temporary, 0o644)
        temporary.replace(VLESS_CDN_SNIPPET)


def key(command: str) -> str:
    return run("bash", "-lc", command, check=True)


def current_env_value(name: str, fallback: str) -> str:
    try:
        line = next((row for row in reversed(ENV_FILE.read_text(encoding="utf-8").splitlines()) if row.startswith(name + "=")), "")
        value = line.split("=", 1)[1].strip() if line else ""
        if len(value) >= 2 and value[0] == value[-1] == '"':
            value = value[1:-1]
        return value or fallback
    except OSError:
        return fallback


def tunnel_interface_settings(config: Path) -> dict[str, str]:
    """Read the live [Interface] values used to build compatible clients."""
    values: dict[str, str] = {}
    try:
        section = ""
        for raw_line in config.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if line.startswith("[") and line.endswith("]"):
                section = line[1:-1].strip().lower()
                if section != "interface" and values:
                    break
                continue
            if section == "interface" and "=" in line and not line.startswith(("#", ";")):
                name, value = line.split("=", 1)
                values[name.strip()] = value.strip()
    except OSError:
        return {}
    return values


def configured_int(values: dict[str, str], name: str, fallback: int) -> int:
    try:
        return int(values.get(name, str(fallback)))
    except (TypeError, ValueError):
        return fallback


def read_dns_settings() -> dict:
    defaults = {"selected_id": "yandex-basic", "apply_wg": True, "apply_awg": True, "apply_shadowsocks": True, "apply_vrx": True, "apply_openvpn": True, "apply_ikev2": True, "prefer_encrypted": False, "bootstrap_id": "cloudflare", "fallback_enabled": True, "fallback_id": None, "apply_system": False, "profiles": {}, "custom": None}
    try:
        saved = json.loads(DNS_SETTINGS_FILE.read_text(encoding="utf-8"))
        # Keep only supported channel keys when reading older settings files.
        return {key: value for key, value in {**defaults, **saved}.items() if key in defaults}
    except (OSError, json.JSONDecodeError, TypeError):
        return defaults


def dns_resolvers_for(settings: dict, providers: list[dict], scope: str) -> tuple[list[str], dict]:
    """Resolve component primary and optional backup without changing provider data."""
    primary_id = (settings.get("profiles") or {}).get(scope) or settings["selected_id"]
    primary = next((item for item in providers if item["id"] == primary_id), None)
    if primary is None:
        raise HTTPException(status_code=422, detail="Основной DNS-профиль не найден")
    addresses = list(primary["addresses"])
    if not settings.get("fallback_enabled", True):
        addresses = addresses[:1]
    elif settings.get("fallback_id"):
        backup = next((item for item in providers if item["id"] == settings["fallback_id"]), None)
        if backup is None:
            raise HTTPException(status_code=422, detail="Резервный DNS-профиль не найден")
        addresses = addresses[:1] + list(backup["addresses"][:1])
    return list(dict.fromkeys(addresses)), primary


def dns_vrx_servers(settings: dict, providers: list[dict]) -> list[str]:
    addresses, primary = dns_resolvers_for(settings, providers, "vless-reality-xhttp")
    if not settings.get("prefer_encrypted"):
        return addresses
    selected = [primary]
    if settings.get("fallback_enabled", True) and settings.get("fallback_id"):
        selected.append(next(item for item in providers if item["id"] == settings["fallback_id"]))
    if any(not item.get("doh_url", "").startswith("https://") for item in selected):
        raise HTTPException(status_code=422, detail="Защищённый DNS VLESS требует HTTPS у основного и резервного провайдеров. Обычный DNS не будет добавлен вместо DoH")
    return list(dict.fromkeys(item["doh_url"] for item in selected))


def actual_vrx_dns() -> str:
    try:
        config = json.loads(VLESS_CONFIG.read_text(encoding="utf-8"))
        return ", ".join(str(item.get("address", "")) if isinstance(item, dict) else str(item) for item in config.get("dns", {}).get("servers", []) if not isinstance(item, dict) or not item.get("skipFallback")) or "Системный DNS"
    except (OSError, ValueError, TypeError):
        return "Нет данных"


def direct_dns_effects(settings: dict, providers: list[dict]) -> dict:
    effects = {}
    for scope, config, settings_file in (("openvpn", OPENVPN_CONFIG, OPENVPN_SETTINGS), ("ikev2", IKEV2_CONFIG, IKEV2_SETTINGS)):
        addresses = []
        try:
            contents = config.read_text(encoding="utf-8")
            if scope == "openvpn":
                addresses = re.findall(r'(?m)^\s*push "dhcp-option DNS ([^"\s]+)"\s*$', contents)
            else:
                match = re.search(r"(?m)^\s*dns\s*=\s*([^\n]+)", contents)
                addresses = [item.strip() for item in match[1].split(",")] if match else []
        except OSError:
            pass
        effects[scope] = {"installed": config.exists() and settings_file.exists(), "value": ", ".join(addresses), "scope": "reconnect", "changes_existing": True, "matches_selected": addresses == dns_resolvers_for(settings, providers, scope)[0]}
    state = system_dns_state()
    for scope, config in (("hysteria2", HYSTERIA2_CONFIG), ("tuic", TUIC_CONFIG), ("trojan", TROJAN_CONFIG)):
        effects[scope] = {"installed": config.exists(), "value": ", ".join(state["addresses"]), "scope": "server_system", "changes_existing": True, "matches_selected": False}
    return effects


def restart_dns_tunnel(scope: str) -> None:
    if scope == "ikev2":
        reload_ikev2()
    else:
        run("systemctl", "restart", "vps-control-openvpn.service", timeout=30, check=True)


def apply_tunnel_dns(scope: str, config: Path, settings_file: Path, addresses: list[str]) -> None:
    contents = config.read_text(encoding="utf-8")
    settings = json.loads(settings_file.read_text(encoding="utf-8"))
    settings["dns"] = ",".join(addresses)
    if scope == "openvpn":
        contents = re.sub(r'(?m)^\s*push "dhcp-option DNS [^"]+"\s*$', "", contents)
        contents = contents.rstrip() + "\n" + "\n".join(f'push "dhcp-option DNS {address}"' for address in addresses) + "\n"
    else:
        contents, count = re.subn(r"(?m)^(\s*dns\s*=\s*).+$", lambda match: match[1] + settings["dns"], contents)
        if count != 1:
            raise HTTPException(status_code=409, detail="Не удалось однозначно определить DNS-пул IKEv2")
    config.write_text(contents, encoding="utf-8")
    settings_file.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8")
    restart_dns_tunnel(scope)


def system_dns_state() -> dict:
    try:
        addresses = [line.split()[1] for line in SYSTEM_RESOLV_CONF.read_text(encoding="utf-8").splitlines() if line.startswith("nameserver ") and len(line.split()) > 1]
    except OSError:
        addresses = []
    source = "systemd-resolved" if SYSTEM_RESOLV_CONF.is_symlink() and "systemd" in str(SYSTEM_RESOLV_CONF.resolve()) else "resolv.conf"
    return {"addresses": addresses[:4], "source": source, "managed": SYSTEM_RESOLVED_DROPIN.exists()}


def apply_system_dns(addresses: list[str]) -> None:
    if not addresses:
        raise HTTPException(status_code=422, detail="Укажите хотя бы один DNS-резолвер для VPS")
    if run("systemctl", "is-active", "systemd-resolved.service") == "active":
        SYSTEM_RESOLVED_DROPIN.parent.mkdir(parents=True, exist_ok=True)
        SYSTEM_RESOLVED_DROPIN.write_text("[Resolve]\nDNS=" + " ".join(addresses) + "\nFallbackDNS=\n", encoding="utf-8")
        os.chmod(SYSTEM_RESOLVED_DROPIN, 0o644)
        run("systemctl", "restart", "systemd-resolved", check=True)
        return
    if SYSTEM_RESOLV_CONF.is_symlink():
        raise HTTPException(status_code=409, detail="На VPS не найден активный systemd-resolved для управления DNS")
    SYSTEM_RESOLV_CONF.write_text("# Managed by 312node.net\n" + "\n".join(f"nameserver {address}" for address in addresses) + "\n", encoding="utf-8")


def dns_provider_list(settings: dict | None = None) -> list[dict]:
    providers = [dict(item) for item in DNS_PROVIDERS]
    custom = (settings or read_dns_settings()).get("custom")
    if custom:
        providers.append({"id": "custom", "country": "CUSTOM", "filter": "Пользовательский", **custom})
    return providers


def apply_vrx_dns(addresses: list[str], *, bootstrap_id: str = "cloudflare") -> None:
    """Apply server-side Xray resolution without replacing a working config on validation failure."""
    original = VLESS_CONFIG.read_bytes()
    temporary = VLESS_CONFIG.with_suffix(".dns.tmp.json")
    try:
        config = json.loads(original.decode("utf-8"))
        config["dns"] = build_xray_dns(addresses, bootstrap_id)
        config.setdefault("routing", {})["domainStrategy"] = "IPIfNonMatch"
        direct_outbounds = [item for item in config.get("outbounds", []) if item.get("protocol") == "freedom"]
        if not direct_outbounds:
            raise RuntimeError("Direct Xray outbound is missing; cannot enforce DNS policy")
        for outbound in direct_outbounds:
            # ForceIP fails closed, whereas UseIP can fall back to the OS resolver.
            outbound.setdefault("settings", {})["domainStrategy"] = "ForceIP"
            outbound.setdefault("streamSettings", {}).setdefault("sockopt", {})["domainStrategy"] = "ForceIP"
        temporary.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
        os.chmod(temporary, 0o640)
        os.chown(temporary, 0, 65534)
        result = subprocess.run([XRAY_BIN, "run", "-test", "-config", str(temporary)], capture_output=True, text=True, timeout=15, check=False)
        if result.returncode:
            raise RuntimeError(result.stderr.strip() or "Xray rejected DNS configuration")
        temporary.replace(VLESS_CONFIG)
        restart_vless_service()
    except Exception as exc:
        VLESS_CONFIG.write_bytes(original)
        os.chmod(VLESS_CONFIG, 0o640)
        os.chown(VLESS_CONFIG, 0, 65534)
        raise HTTPException(status_code=500, detail="Не удалось применить DNS к VRX; рабочая конфигурация восстановлена") from exc
    finally:
        temporary.unlink(missing_ok=True)


def dns_wire_query(address: str, tcp: bool = False, timeout: float = 2.0) -> tuple[bool, float | None]:
    transaction = secrets.randbelow(65536)
    labels = b"".join(bytes([len(part)]) + part.encode("ascii") for part in "example.com".split(".")) + b"\0"
    packet = struct.pack("!HHHHHH", transaction, 0x0100, 1, 0, 0, 0) + labels + struct.pack("!HH", 1, 1)
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    started = time.monotonic()
    try:
        with socket.socket(family, socket.SOCK_STREAM if tcp else socket.SOCK_DGRAM) as sock:
            sock.settimeout(timeout)
            sock.connect((address, 53))
            if tcp:
                sock.sendall(struct.pack("!H", len(packet)) + packet)
                length = sock.recv(2)
                if len(length) != 2:
                    return False, None
                response = sock.recv(struct.unpack("!H", length)[0])
            else:
                sock.send(packet)
                response = sock.recv(4096)
        valid = successful_dns_response(response, packet)
        return valid, round((time.monotonic() - started) * 1000, 1) if valid else None
    except (OSError, socket.timeout):
        return False, None


def check_dns_provider(provider: dict) -> dict:
    address = str(provider.get("addresses", [""])[0])
    udp_ok, udp_ms = dns_wire_query(address)
    tcp_ok, tcp_ms = dns_wire_query(address, tcp=True)
    doh_ok, doh_ms = False, None
    doh_url = str(provider.get("doh_url", ""))
    if doh_url:
        started = time.monotonic()
        try:
            transaction = secrets.randbelow(65536)
            labels = b"".join(bytes([len(part)]) + part.encode("ascii") for part in "example.com".split(".")) + b"\0"
            doh_packet = struct.pack("!HHHHHH", transaction, 0x0100, 1, 0, 0, 0) + labels + struct.pack("!HH", 1, 1)
            result = subprocess.run(
                ["curl", "-fsS", "--max-time", "4", "-X", "POST", "-H", "content-type: application/dns-message", "-H", "accept: application/dns-message", "--data-binary", "@-", doh_url],
                input=doh_packet, capture_output=True, timeout=5, check=False,
            )
            doh_ok = result.returncode == 0 and successful_dns_response(result.stdout, doh_packet)
            doh_ms = round((time.monotonic() - started) * 1000, 1) if doh_ok else None
        except (FileNotFoundError, subprocess.TimeoutExpired):
            pass
    available = udp_ok or tcp_ok or doh_ok
    latencies = [value for value in (udp_ms, tcp_ms, doh_ms) if value is not None]
    return {"id": provider["id"], "available": available, "udp_ok": udp_ok, "udp_ms": udp_ms, "tcp_ok": tcp_ok, "tcp_ms": tcp_ms, "doh_ok": doh_ok, "doh_ms": doh_ms, "latency_ms": min(latencies) if latencies else None}


def shadowsocks_firewall(action: Literal["add", "delete"], port: int) -> None:
    result = subprocess.run(
        [
            "systemd-run", "--wait", "--collect", "--pipe", "--quiet", "--property=Type=oneshot",
            CONTROL_COMMAND, "client-firewall", action, str(port),
        ],
        capture_output=True, text=True, timeout=30, check=False,
    )
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "Unable to update Shadowsocks firewall rule")


def restart_vless_service() -> None:
    unit = "vps-control-vless-reality-xhttp.service"
    run("systemctl", "restart", unit, timeout=20, check=True)
    for _ in range(10):
        if run("systemctl", "is-active", unit) == "active":
            return
        time.sleep(0.2)
    raise RuntimeError("VLESS service did not become active")


def restore_vless_config(original: bytes, token: str) -> None:
    rollback = VLESS_CONFIG_DIR / f".config-{token}.rollback"
    try:
        rollback.write_bytes(original)
        os.chmod(rollback, 0o640)
        os.chown(rollback, 0, 65534)
        rollback.replace(VLESS_CONFIG)
        restart_vless_service()
    finally:
        rollback.unlink(missing_ok=True)


def next_address(protocol: Literal["wg", "awg"]) -> ipaddress.IPv4Address:
    network = WG_SUBNET if protocol == "wg" else AWG_SUBNET
    used = {
        ipaddress.ip_interface(item["address"]).ip
        for item in read_clients()
        if item["protocol"] == protocol and item.get("address")
    }
    interface = WG_INTERFACE if protocol == 'wg' else AWG_INTERFACE
    for lease in (DATA_DIR/'relay-tests').glob('*/cleanup.json'):
        record = json.loads(lease.read_text())
        if record.get('peer', {}).get('interface') == interface and not record.get('peer_removed'):
            used.add(ipaddress.ip_interface(record['peer']['allowed_ip']).ip)
    for address in list(network.hosts())[1:]:
        if address not in used:
            return address
    raise HTTPException(status_code=409, detail="No free client addresses")


def append_peer(config: Path, client_id: str, public_key: str, psk: str, address: str) -> None:
    if not config.exists():
        raise HTTPException(status_code=409, detail=f"Server config does not exist: {config}")
    block = (
        f"\n# vps-control:{client_id}:begin\n[Peer]\nPublicKey = {public_key}\n"
        f"PresharedKey = {psk}\nAllowedIPs = {address}/32\n# vps-control:{client_id}:end\n"
    )
    with config.open("a", encoding="utf-8") as handle:
        handle.write(block)


def certificate_server_name(path: Path) -> str:
    """Use the installed certificate identity, including on legacy servers."""
    extensions = run("openssl", "x509", "-in", str(path), "-noout", "-ext", "subjectAltName", check=True)
    match = re.search(r"DNS:([A-Za-z0-9.-]+)", extensions)
    if not match:
        raise HTTPException(status_code=409, detail="Server certificate has no DNS identity")
    return match.group(1)


@port_allocation.release_on_error(lambda payload, client_id, safe_name: f"panel:ss:{client_id}")
def create_shadowsocks_client(payload: ClientCreate, client_id: str, safe_name: str, *, on_mutation=None) -> dict:
    origin_endpoint = new_client_endpoint(PUBLIC_IP_ENDPOINT or PUBLIC_ENDPOINT)
    if run("systemctl", "show", "vps-control-shadowsocks.target", "--property=LoadState", "--value") != "loaded":
        raise HTTPException(status_code=409, detail="shadowsocks protocol is not installed")
    used_ports = {int(item["port"]) for item in read_clients() if item.get("protocol") == "shadowsocks" and item.get("port")}
    if on_mutation:
        on_mutation()
    try:
        port = port_allocation.allocate(f"panel:ss:{client_id}", SHADOWSOCKS_PORT_START, {"tcp", "udp"}, used=used_ports, count=10000)
    except port_allocation.PortConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    password = secrets.token_urlsafe(32)
    method = "chacha20-ietf-poly1305"
    config_path = SHADOWSOCKS_CONFIG_DIR / f"{client_id}.json"
    temporary_config = config_path.with_suffix(".tmp")
    try:
        SHADOWSOCKS_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        temporary_config.write_text(json.dumps({
            "server": ["0.0.0.0", "::"], "server_port": port, "password": password, "method": method,
            "timeout": payload.settings.timeout or 300, "mode": payload.settings.shadowsocks_mode, "fast_open": False,
            "no_delay": payload.settings.no_delay, "mtu": payload.settings.mtu or 1200,
        }, indent=2), encoding="utf-8")
        os.chmod(temporary_config, 0o600)
        temporary_config.replace(config_path)
        port_allocation.release(f"panel:ss:{client_id}")
    except OSError as exc:
        raise HTTPException(status_code=500, detail="Unable to save Shadowsocks client configuration") from exc
    finally:
        temporary_config.unlink(missing_ok=True)
    try:
        shadowsocks_firewall("add", port)
        run("systemctl", "enable", "--now", f"vps-control-shadowsocks@{client_id}.service", timeout=20, check=True)
        if run("systemctl", "is-active", f"vps-control-shadowsocks@{client_id}.service") != "active":
            raise RuntimeError("Shadowsocks client service did not become active")
    except Exception:
        run("systemctl", "disable", "--now", f"vps-control-shadowsocks@{client_id}.service")
        try:
            shadowsocks_firewall("delete", port)
        except Exception:
            pass
        config_path.unlink(missing_ok=True)
        raise HTTPException(status_code=500, detail="Unable to start Shadowsocks client service")
    userinfo = base64.urlsafe_b64encode(f"{method}:{password}".encode()).decode().rstrip("=")
    endpoint, channel_mode = channel_mode_endpoint("shadowsocks", origin_endpoint, payload.settings.channel_mode)
    client_config = f"ss://{userinfo}@{endpoint}:{port}#{urllib.parse.quote(payload.name)}"
    items = read_clients()
    items.append({"id": client_id, "name": payload.name, "protocol": payload.protocol, "public_key": client_id, "port": port, "channel_mode": channel_mode, "route_endpoint": endpoint, "settings": payload.settings.model_dump(exclude_none=True), "created_at": datetime.now(timezone.utc).isoformat()})
    write_clients(items)
    return {"id": client_id, "filename": f"{safe_name}.txt", "config": client_config}


@app.post('/api/clients/native', status_code=202, dependencies=[Depends(require_active_client_api), Depends(require_mutation_admission)])
def start_native_client(payload: ClientCreate, _: None = Depends(require_token), operation_id: str | None = Header(default=None, alias='X-Operation-ID')):
    if payload.settings.relay_host_id:
        raise HTTPException(status_code=422, detail='Для Relay используйте управляемое создание подключения')
    try:
        ComponentRegistry(DATA_DIR).require_managed(payload.protocol)
        identity = application_operation.operation_id(operation_id)
        with application_operation.locked(DATA_DIR):
            path, digest = application_operation.persist_payload(DATA_DIR, identity, payload.model_dump())
        return start_application_operation('native-client-create',
            [sys.executable, str(Path(__file__).with_name('service_worker.py')), '--native-client', str(path), digest],
            operation_id=identity, properties=(f'--property=EnvironmentFile={ENV_FILE}',))
    except (RegistryError, application_operation.OperationConflict) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except OSError:
        raise HTTPException(status_code=503, detail='Не удалось подготовить создание; проверьте историю операций') from None


@app.get('/api/clients/native/{result_id}', dependencies=[Depends(require_active_client_api)])
def native_client_result(result_id: str, _: None = Depends(require_token)):
    try:
        return JSONResponse(native_client_creation.read_result(sys.modules[__name__], result_id), headers={'Cache-Control': 'no-store'})
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


@app.post("/api/clients", dependencies=[Depends(require_active_client_api), Depends(require_component_management)])
def create_client(payload: ClientCreate, _: None = Depends(require_token)) -> dict:
    if payload.settings.relay_host_id:
        raise HTTPException(status_code=409, detail='Для Relay используйте управляемое создание подключения')
    return create_client_native(payload)


def create_client_native(payload: ClientCreate, *, client_identity=None, on_mutation=None) -> dict:
    selected_origin = new_client_endpoint("")
    origin_endpoint = selected_origin or PUBLIC_IP_ENDPOINT or PUBLIC_ENDPOINT
    client_id = client_identity or secrets.token_hex(8)
    safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "-", payload.name).strip(".-") or "client"
    if payload.protocol == "ikev2":
        if not IKEV2_CONFIG.exists() or run("systemctl", "is-enabled", "vps-control-ikev2.service") != "enabled":
            raise HTTPException(status_code=409, detail="IKEv2 protocol is not installed")
        with client_mutation_lock:
            original_users = IKEV2_USERS.read_bytes()
            original_config = IKEV2_USERS_CONFIG.read_bytes()
            temporary_users = IKEV2_USERS.with_suffix(".json.tmp")
            temporary_config = IKEV2_USERS_CONFIG.with_suffix(".conf.tmp")
            replaced = False
            try:
                users = json.loads(original_users)
                password = secrets.token_urlsafe(32)
                users[client_id] = password
                if on_mutation:
                    on_mutation()
                temporary_users.write_text(json.dumps(users, ensure_ascii=False, indent=2), encoding="utf-8")
                temporary_config.write_text(render_ikev2_users(users), encoding="utf-8")
                os.chmod(temporary_users, 0o600); os.chmod(temporary_config, 0o600)
                temporary_users.replace(IKEV2_USERS); temporary_config.replace(IKEV2_USERS_CONFIG); replaced = True
                reload_ikev2()
                settings = json.loads(IKEV2_SETTINGS.read_text(encoding="utf-8"))
                endpoint = str(selected_origin or settings.get("endpoint") or PUBLIC_DOMAIN_ENDPOINT or origin_endpoint)
                endpoint, channel_mode = channel_mode_endpoint("ikev2", endpoint, payload.settings.channel_mode)
                ca = (IKEV2_SWANCTL_DIR / "x509ca" / "caCert.pem").read_text(encoding="utf-8")
                client_config = "\n".join([
                    "Connection", f"Server: {endpoint}", "Remote ID: " + str(settings.get("endpoint") or PUBLIC_DOMAIN_ENDPOINT or PUBLIC_IP_ENDPOINT or PUBLIC_ENDPOINT),
                    f"Username: {client_id}", f"Password: {password}", "Authentication: EAP-MSCHAPv2",
                    "Install the CA certificate below as a trusted root certificate:", "", ca.strip(), "",
                ])
                items = read_clients()
                items.append({"id": client_id, "name": payload.name, "protocol": "ikev2", "public_key": client_id, "endpoint": endpoint, "channel_mode": channel_mode, "route_endpoint": endpoint, "settings": payload.settings.model_dump(exclude_none=True), "created_at": datetime.now(timezone.utc).isoformat()})
                write_clients(items)
                return {"id": client_id, "filename": f"{safe_name}.txt", "config": client_config}
            except HTTPException:
                raise
            except Exception as exc:
                if replaced:
                    try:
                        IKEV2_USERS.write_bytes(original_users); IKEV2_USERS_CONFIG.write_bytes(original_config); reload_ikev2()
                    except Exception:
                        logger.exception("IKEv2 client rollback failed for %s", client_id)
                raise HTTPException(status_code=500, detail="Unable to create IKEv2 connection") from exc
            finally:
                try:
                    temporary_users.unlink(missing_ok=True); temporary_config.unlink(missing_ok=True)
                except OSError:
                    pass
    if payload.protocol == "openvpn":
        if not OPENVPN_CONFIG.exists() or run("systemctl", "is-enabled", "vps-control-openvpn.service") != "enabled":
            raise HTTPException(status_code=409, detail="OpenVPN protocol is not installed")
        with client_mutation_lock:
            issued = False
            try:
                settings = json.loads(OPENVPN_SETTINGS.read_text(encoding="utf-8"))
                transport = settings.get("protocol", "udp")
                if transport not in {"udp", "tcp"}:
                    raise HTTPException(status_code=409, detail="Не удалось подтвердить транспорт OpenVPN listener")
                if payload.settings.vpn_transport != transport:
                    raise HTTPException(status_code=422, detail=f"Транспорт OpenVPN listener изменён; используйте {transport.upper()}")
                if on_mutation:
                    on_mutation()
                generated = run_easyrsa("build-client-full", client_id, "nopass")
                if generated.returncode:
                    raise RuntimeError(generated.stderr.strip() or "EasyRSA failed to issue a client certificate")
                issued = True
                ca = (OPENVPN_PKI / "ca.crt").read_text(encoding="utf-8")
                certificate = (OPENVPN_PKI / "issued" / f"{client_id}.crt").read_text(encoding="utf-8")
                private_key = (OPENVPN_PKI / "private" / f"{client_id}.key").read_text(encoding="utf-8")
                tls_crypt = (OPENVPN_DIR / "tls-crypt.key").read_text(encoding="utf-8")
                endpoint, channel_mode = channel_mode_endpoint("openvpn", selected_origin or PUBLIC_DOMAIN_ENDPOINT or origin_endpoint, payload.settings.channel_mode)
                port = int(settings.get("port", 1194))
                client_config = "\n".join([
                    "client", "dev tun", f"proto {'tcp-client' if transport == 'tcp' else 'udp'}",
                    f"remote {endpoint} {port}", "resolv-retry infinite", "nobind", "persist-key", "persist-tun",
                    "remote-cert-tls server", "auth SHA256",
                    "data-ciphers AES-256-GCM:AES-128-GCM:CHACHA20-POLY1305", "verb 3",
                    "<ca>", ca.strip(), "</ca>", "<cert>", certificate.strip(), "</cert>",
                    "<key>", private_key.strip(), "</key>", "<tls-crypt>", tls_crypt.strip(), "</tls-crypt>", "",
                ])
                items = read_clients()
                items.append({"id": client_id, "name": payload.name, "protocol": "openvpn", "public_key": client_id, "port": port, "transport": transport, "channel_mode": channel_mode, "route_endpoint": endpoint, "settings": payload.settings.model_dump(exclude_none=True), "created_at": datetime.now(timezone.utc).isoformat()})
                write_clients(items)
                return {"id": client_id, "filename": f"{safe_name}.ovpn", "config": client_config}
            except HTTPException:
                raise
            except Exception as exc:
                if issued:
                    try:
                        revoke_openvpn_certificate(client_id)
                    except Exception:
                        logger.exception("OpenVPN certificate rollback failed for %s", client_id)
                raise HTTPException(status_code=500, detail="Unable to create OpenVPN connection") from exc
    if payload.protocol == "hysteria2":
        if not HYSTERIA2_SETTINGS.exists() or run("systemctl", "is-enabled", "vps-control-hysteria2.service") != "enabled":
            raise HTTPException(status_code=409, detail="Hysteria2 protocol is not installed")
        with client_mutation_lock:
            try:
                settings = json.loads(HYSTERIA2_SETTINGS.read_text(encoding="utf-8"))
                tls_identity = str(settings.get("domain", "")).strip() or certificate_server_name(HYSTERIA2_DIR / "server.crt")
                users = json.loads(HYSTERIA2_USERS.read_text(encoding="utf-8")) if HYSTERIA2_USERS.exists() else {}
                password = secrets.token_urlsafe(32)
                users[client_id] = password
                temporary = HYSTERIA2_USERS.with_suffix(".tmp")
                if on_mutation:
                    on_mutation()
                temporary.write_text(json.dumps(users, ensure_ascii=False, indent=2), encoding="utf-8")
                os.chmod(temporary, 0o600)
                temporary.replace(HYSTERIA2_USERS)
                port = int(settings.get("port", 8443))
                domain = str(settings.get("domain", "")).strip()
                endpoint, channel_mode = channel_mode_endpoint("hysteria2", selected_origin or domain or origin_endpoint, payload.settings.channel_mode)
                tls_mode = payload.settings.tls_mode
                fingerprint = run("openssl", "x509", "-noout", "-fingerprint", "-sha256", "-in", str(HYSTERIA2_DIR / "server.crt")).partition("=")[2].strip()
                obfs_lines = (["obfs:", "  type: salamander", "  salamander:", f"    password: {json.dumps(payload.settings.obfs_password)}"] if payload.settings.obfs_enabled else [])
                client_config = "\n".join([
                    f"server: {endpoint}:{port}",
                    f"auth: {client_id}:{password}",
                    f"bandwidth:", "  up: %s mbps" % payload.settings.up_mbps, "  down: %s mbps" % payload.settings.down_mbps,
                    "tls:",
                    f"  sni: {tls_identity}",
                    f"  insecure: {'false' if tls_mode == 'acme' else 'true'}",
                    *([f"  pinSHA256: {fingerprint}"] if tls_mode != "acme" and fingerprint else []),
                    *obfs_lines,
                    "socks5:", "  listen: 127.0.0.1:1080", "  disableUDP: false",
                ]) + "\n"
                items = read_clients()
                items.append({"id": client_id, "name": payload.name, "protocol": payload.protocol, "public_key": client_id, "port": port, "domain": domain, "channel_mode": channel_mode, "route_endpoint": endpoint, "settings": payload.settings.model_dump(exclude_none=True), "created_at": datetime.now(timezone.utc).isoformat()})
                write_clients(items)
                return {"id": client_id, "filename": f"{safe_name}.yaml", "config": client_config}
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                raise HTTPException(status_code=500, detail="Unable to create Hysteria2 connection") from exc
    if payload.protocol == "tuic":
        if not TUIC_CONFIG.exists() or run("systemctl", "is-enabled", "vps-control-tuic.service") != "enabled":
            raise HTTPException(status_code=409, detail="TUIC protocol is not installed")
        with client_mutation_lock:
            original = TUIC_CONFIG.read_bytes()
            temporary = TUIC_CONFIG.with_suffix(".tmp.json")
            try:
                config = json.loads(original)
                inbound = next(item for item in config.get("inbounds", []) if item.get("type") == "tuic")
                user_uuid, password = str(uuid.uuid4()), secrets.token_urlsafe(32)
                inbound.setdefault("users", []).append({"name": client_id, "uuid": user_uuid, "password": password})
                if on_mutation:
                    on_mutation()
                temporary.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
                os.chmod(temporary, 0o600)
                result = subprocess.run(["/usr/local/lib/vps-control-tuic/sing-box", "check", "-c", str(temporary)], capture_output=True, text=True, timeout=15, check=False)
                if result.returncode:
                    raise RuntimeError(result.stderr.strip() or "sing-box rejected TUIC configuration")
                temporary.replace(TUIC_CONFIG)
                run("systemctl", "restart", "vps-control-tuic.service", timeout=20, check=True)
                settings = json.loads(TUIC_SETTINGS.read_text(encoding="utf-8"))
                endpoint, channel_mode = channel_mode_endpoint("tuic", origin_endpoint, payload.settings.channel_mode)
                certificate = (TUIC_DIR / "server.crt").read_text(encoding="utf-8")
                client = {
                    "log": {"level": "warn"},
                    "inbounds": [{"type": "mixed", "tag": "mixed-in", "listen": "127.0.0.1", "listen_port": 2080}],
                    "outbounds": [{"type": "tuic", "tag": "connection-out", "server": endpoint, "server_port": int(settings.get("port", 8444)), "uuid": user_uuid, "password": password, "congestion_control": payload.settings.congestion_control, "udp_relay_mode": "native", "zero_rtt_handshake": False, "heartbeat": payload.settings.heartbeat, "tls": {"enabled": True, "server_name": certificate_server_name(TUIC_DIR / "server.crt"), "certificate": certificate}}],
                    "route": {"final": "connection-out"},
                }
                items = read_clients(); items.append({"id": client_id, "name": payload.name, "protocol": payload.protocol, "public_key": user_uuid, "port": int(settings.get("port", 8444)), "channel_mode": channel_mode, "route_endpoint": endpoint, "settings": payload.settings.model_dump(exclude_none=True), "created_at": datetime.now(timezone.utc).isoformat()}); write_clients(items)
                return {"id": client_id, "filename": f"{safe_name}.json", "config": json.dumps(client, ensure_ascii=False, indent=2)}
            except HTTPException:
                raise
            except Exception as exc:
                TUIC_CONFIG.write_bytes(original); os.chmod(TUIC_CONFIG, 0o600)
                run("systemctl", "restart", "vps-control-tuic.service", timeout=20)
                raise HTTPException(status_code=500, detail="Unable to create TUIC connection") from exc
            finally:
                temporary.unlink(missing_ok=True)
    if payload.protocol == "trojan":
        if not TROJAN_CONFIG.exists() or run("systemctl", "is-enabled", "vps-control-trojan.service") != "enabled": raise HTTPException(status_code=409, detail="Trojan protocol is not installed")
        with client_mutation_lock:
            original = TROJAN_CONFIG.read_bytes(); temporary = TROJAN_CONFIG.with_suffix(".tmp.json")
            try:
                config = json.loads(original); inbound = next(row for row in config.get("inbounds", []) if row.get("type") == "trojan"); password = secrets.token_urlsafe(32)
                inbound.setdefault("users", []).append({"name": client_id, "password": password})
                if on_mutation:
                    on_mutation()
                temporary.write_text(json.dumps(config, ensure_ascii=False, indent=2)); os.chmod(temporary, 0o600)
                result = subprocess.run(["/usr/local/lib/vps-control-trojan/sing-box", "check", "-c", str(temporary)], capture_output=True, text=True, timeout=15, check=False)
                if result.returncode: raise RuntimeError(result.stderr.strip())
                temporary.replace(TROJAN_CONFIG); run("systemctl", "restart", "vps-control-trojan.service", timeout=20, check=True)
                settings=json.loads(TROJAN_SETTINGS.read_text()); endpoint, channel_mode=channel_mode_endpoint("trojan", origin_endpoint, payload.settings.channel_mode); certificate=(TROJAN_DIR/"server.crt").read_text()
                client={"log":{"level":"warn"},"inbounds":[{"type":"mixed","tag":"mixed-in","listen":"127.0.0.1","listen_port":2080}],"outbounds":[{"type":"trojan","tag":"connection-out","server":endpoint,"server_port":int(settings.get("port",8445)),"password":password,"tls":{"enabled":True,"server_name":certificate_server_name(TROJAN_DIR / "server.crt"),"certificate":certificate}}],"route":{"final":"connection-out"}}
                items=read_clients(); items.append({"id":client_id,"name":payload.name,"protocol":payload.protocol,"public_key":client_id,"port":int(settings.get("port",8445)),"channel_mode":channel_mode,"route_endpoint":endpoint,"settings":payload.settings.model_dump(exclude_none=True),"created_at":datetime.now(timezone.utc).isoformat()}); write_clients(items)
                return {"id":client_id,"filename":f"{safe_name}.json","config":json.dumps(client,ensure_ascii=False,indent=2)}
            except HTTPException:
                raise
            except Exception as exc:
                TROJAN_CONFIG.write_bytes(original); os.chmod(TROJAN_CONFIG,0o600); run("systemctl","restart","vps-control-trojan.service",timeout=20)
                raise HTTPException(status_code=500,detail="Unable to create Trojan connection") from exc
            finally: temporary.unlink(missing_ok=True)
    if payload.protocol == "shadowsocks":
        with client_mutation_lock:
            return create_shadowsocks_client(payload, client_id, safe_name, on_mutation=on_mutation)

    if payload.protocol == "vless-reality-xhttp":
        with client_mutation_lock:
            if payload.settings.xray_protocol != 'vless':
                return xray_native.create(sys.modules[__name__], payload, client_id, safe_name, on_mutation)
            if not VLESS_CONFIG.exists() or not VLESS_ENV.exists():
                raise HTTPException(status_code=409, detail="vless-reality-xhttp protocol is not installed")
            # Xray detects the input format from the filename extension.
            tmp = VLESS_CONFIG_DIR / f".config-{client_id}.tmp.json"
            replaced = False
            stage = "чтение конфигурации"
            try:
                original = VLESS_CONFIG.read_bytes()
                config_data = json.loads(original.decode("utf-8"))
                reality = dict(line.split("=", 1) for line in VLESS_ENV.read_text(encoding="utf-8").splitlines() if "=" in line)
                client_uuid = str(uuid.uuid4())
                vless_inbounds = [item for item in config_data.get("inbounds", []) if item.get("protocol") == "vless"]
                if not vless_inbounds:
                    raise KeyError("no VLESS inbound")
                route_inbounds = {
                    "direct": [vless_reality_inbound(config_data)],
                    "tls": [item for item in vless_inbounds if item.get("tag") == "vless-tls"],
                    "cdn": [item for item in vless_inbounds if item.get("tag") in {"vless-cdn", "vless-cdn-websocket", "vless-tls-websocket"}],
                }
                requested_routes = list(dict.fromkeys(payload.vless_routes)) if payload.vless_routes is not None else [route for route, inbounds in route_inbounds.items() if inbounds]
                if not requested_routes:
                    raise HTTPException(status_code=422, detail="Выберите хотя бы один маршрут VLESS")
                unavailable = [route for route in requested_routes if not route_inbounds[route]]
                if unavailable:
                    raise HTTPException(status_code=409, detail=f"Маршрут VLESS не настроен: {', '.join(unavailable)}")
                route_profiles = {
                    route: validate_vless_client_route(payload.settings, route, route_inbounds[route][0], reality)
                    for route in requested_routes
                }
                selected_cdn_domain = str(payload.settings.cdn_domain or reality.get("CDN_DOMAIN", VLESS_CDN_DOMAIN)).strip().lower()
                if "cdn" in requested_routes:
                    configured = read_network_endpoint_settings().get("cdn_domains", [])
                    allowed_cdn_domains = {str(value).strip().lower() for value in configured if isinstance(configured, list) and str(value).strip()}
                    if reality.get("CDN_DOMAIN"):
                        allowed_cdn_domains.add(str(reality["CDN_DOMAIN"]).strip().lower())
                    if selected_cdn_domain not in allowed_cdn_domains or not network_endpoint_check("cdn", selected_cdn_domain).get("selectable"):
                        raise HTTPException(status_code=409, detail="Выбранный CDN-домен отсутствует в активных маршрутах Network или не разрешается через DNS")
                if "tls" in requested_routes and not network_endpoint_check("tls_relay", reality.get("TLS_DOMAIN", "")).get("selectable"):
                    raise HTTPException(status_code=409, detail="TLS-маршрут отсутствует в активных маршрутах Network или не разрешается через DNS")
                selected_inbounds = [inbound for route in requested_routes for inbound in route_inbounds[route]]
                for inbound in selected_inbounds:
                    inbound.setdefault("settings", {}).setdefault("clients", []).append({"id": client_uuid, "email": f"{client_id}@312.net"})
                stage = "запись временной конфигурации"
                if on_mutation:
                    on_mutation()
                tmp.write_text(json.dumps(config_data, ensure_ascii=False, indent=2), encoding="utf-8")
                os.chmod(tmp, 0o640)
                os.chown(tmp, 0, 65534)
                stage = "проверка конфигурации Xray"
                xray = "/usr/local/lib/vps-control-vless-reality-xhttp/xray"
                result = subprocess.run([xray, "run", "-test", "-config", str(tmp)], capture_output=True, text=True, timeout=15, check=False)
                if result.returncode:
                    raise RuntimeError(result.stderr.strip() or "Xray rejected generated configuration")
                stage = "активация конфигурации"
                tmp.replace(VLESS_CONFIG)
                replaced = True
                restart_vless_service()
                port = int(reality.get("PORT", "443"))
                direct_query = urllib.parse.urlencode(vless_client_query(
                    config_data,
                    reality,
                    payload.settings.fingerprint,
                    xpadding=payload.settings.xpadding,
                    xmux_concurrency=payload.settings.xmux_concurrency,
                    sni=payload.settings.sni,
                ))
                direct_config = f"vless://{client_uuid}@{origin_endpoint}:{port}?{direct_query}#{urllib.parse.quote(payload.name + ' Direct')}"
                direct_transport = vless_stream_profile(vless_reality_inbound(config_data))["transport"].upper()
                profiles = []
                if "direct" in requested_routes:
                    profiles.append({"id": "direct", "name": f"Direct · REALITY/{direct_transport}", "filename": f"{safe_name}-direct.txt", "config": direct_config})
                tls_domain = reality.get("TLS_DOMAIN", "")
                if "tls" in requested_routes and tls_domain:
                    tls_profile = route_profiles["tls"]
                    tls_query = urllib.parse.urlencode(vless_tls_client_query(reality, payload.settings.fingerprint, tls_profile["transport"], tls_profile["xhttp_mode"], tls_profile["path"]))
                    tls_config = f"vless://{client_uuid}@{tls_domain}:443?{tls_query}#{urllib.parse.quote(payload.name + ' TLS')}"
                    profiles.append({"id": "tls", "name": f"TLS · {tls_profile['transport'].upper()}", "filename": f"{safe_name}-secure.txt", "config": tls_config})
                cdn_domain = selected_cdn_domain
                if "cdn" in requested_routes and cdn_domain:
                    cdn_profile = route_profiles["cdn"]
                    cdn_query = urllib.parse.urlencode(vless_cdn_client_query(reality, payload.settings.fingerprint, cdn_domain, cdn_profile["transport"], cdn_profile["xhttp_mode"], cdn_profile["path"]))
                    cdn_config = f"vless://{client_uuid}@{cdn_domain}:443?{cdn_query}#{urllib.parse.quote(payload.name + ' CDN')}"
                    profiles.append({"id": "cdn", "name": f"CDN · TLS/{cdn_profile['transport'].upper()}", "filename": f"{safe_name}-relay.txt", "config": cdn_config})
                client_config = "\n".join(profile["config"] for profile in profiles)
                stage = "сохранение подключения"
                items = read_clients()
                saved_settings = payload.settings.model_dump(exclude_none=True)
                for route, profile in route_profiles.items():
                    transport_key = {"direct": "transport", "tls": "tls_transport", "cdn": "cdn_transport"}[route]
                    mode_key = {"direct": "xhttp_mode", "tls": "tls_xhttp_mode", "cdn": "cdn_xhttp_mode"}[route]
                    saved_settings[transport_key] = profile["transport"]
                    saved_settings[mode_key] = profile["xhttp_mode"]
                    if route == "direct" and profile["path"]:
                        saved_settings["transport_path"] = profile["path"]
                items.append({"id": client_id, "name": payload.name, "protocol": payload.protocol, "public_key": client_uuid, "port": port, "vless_routes": requested_routes, "route_endpoints": {"cdn": selected_cdn_domain, "tls_relay": reality.get("TLS_DOMAIN", "")}, "settings": saved_settings, "created_at": datetime.now(timezone.utc).isoformat()})
                write_clients(items)
                return {"id": client_id, "filename": f"{safe_name}.txt", "config": client_config, "profiles": profiles}
            except HTTPException:
                if replaced:
                    try:
                        restore_vless_config(original, client_id)
                    except Exception:
                        pass
                raise
            except (OSError, json.JSONDecodeError, KeyError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                if replaced:
                    try:
                        restore_vless_config(original, client_id)
                    except Exception:
                        pass
                raise HTTPException(status_code=500, detail=f"Не удалось создать VLESS-подключение: {stage}") from exc
            except Exception as exc:
                # Do not turn an unexpected filesystem/systemd failure into a
                # blank HTTP 500. Keep the stage visible in the UI and retain
                # the traceback in the API journal for diagnosis.
                logger.exception("VLESS client creation failed at stage %s", stage)
                if replaced:
                    try:
                        restore_vless_config(original, client_id)
                    except Exception:
                        logger.exception("VLESS rollback failed for %s", client_id)
                raise HTTPException(status_code=500, detail=f"Не удалось создать VLESS-подключение: {stage}") from exc
            finally:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass

    command = "wg" if payload.protocol == "wg" else "awg"
    config_path = WG_CONFIG if payload.protocol == "wg" else AWG_CONFIG
    if not config_path.exists():
        raise HTTPException(status_code=409, detail=f"{payload.protocol} protocol is not installed")
    private_key = key(f"{command} genkey")
    public_key = key(f"printf '%s' '{private_key}' | {command} pubkey")
    psk = key(f"{command} genpsk")
    address = next_address(payload.protocol)
    interface = WG_INTERFACE if payload.protocol == "wg" else AWG_INTERFACE
    if on_mutation:
        on_mutation()
    append_peer(config_path, client_id, public_key, psk, str(address))
    run_with_input(
        [command, "set", interface, "peer", public_key, "preshared-key", "/dev/stdin", "allowed-ips", f"{address}/32"],
        psk,
    )

    server_public = run(command, "show", interface, "public-key", check=True)
    server_settings = tunnel_interface_settings(config_path)
    extra = ""
    default_port = WG_PORT if payload.protocol == "wg" else AWG_PORT
    default_mtu = WG_MTU if payload.protocol == "wg" else AWG_MTU
    port = configured_int(server_settings, "ListenPort", default_port)
    mtu = payload.settings.mtu or configured_int(server_settings, "MTU", default_mtu)
    client_listen_port = AWG_CLIENT_PORT if payload.protocol == "awg" else None
    client_listen_line = f"ListenPort = {client_listen_port}\n" if client_listen_port is not None else ""
    endpoint_host = selected_origin or PUBLIC_IP_ENDPOINT or PUBLIC_DOMAIN_ENDPOINT or PUBLIC_ENDPOINT
    endpoint_host, channel_mode = channel_mode_endpoint(payload.protocol, endpoint_host, payload.settings.channel_mode)
    if payload.protocol == "awg":
        extra = "".join(
            f"{name} = {getattr(payload.settings, name.lower()) if getattr(payload.settings, name.lower()) is not None else server_settings.get(name, fallback)}\n"
            for name, fallback in AWG_PROFILE.items()
        )
    client_config = (
        f"[Interface]\nAddress = {address}/32\nDNS = {(current_env_value('AWG_DNS', AWG_DNS) if payload.protocol == 'awg' else current_env_value('WG_DNS', WG_DNS))}\n"
        f"PrivateKey = {private_key}\n{client_listen_line}MTU = {mtu}\n{extra}\n[Peer]\n"
        f"PublicKey = {server_public}\nPresharedKey = {psk}\nAllowedIPs = {'0.0.0.0/0, ::/0' if payload.settings.route_mode == 'all' else '0.0.0.0/0'}\n"
        f"Endpoint = {endpoint_host}:{port}\nPersistentKeepalive = {payload.settings.keepalive if payload.settings.keepalive is not None else (current_env_value('AWG_KEEPALIVE', str(AWG_KEEPALIVE)) if payload.protocol == 'awg' else current_env_value('WG_KEEPALIVE', str(WG_KEEPALIVE)))}\n"
    )
    items = read_clients()
    items.append(
        {
            "id": client_id,
            "name": payload.name,
            "protocol": payload.protocol,
            "public_key": public_key,
            "address": f"{address}/32",
            "settings": payload.settings.model_dump(exclude_none=True),
            "channel_mode": channel_mode,
            "route_endpoint": endpoint_host,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
    )
    write_clients(items)
    return {"id": client_id, "filename": f"{safe_name}.conf", "config": client_config}


@app.delete("/api/clients/{client_id}", dependencies=[Depends(require_active_client_api), Depends(require_component_management)])
def delete_client(client_id: str, _: None = Depends(require_token)) -> dict:
    items = read_clients()
    item = next((entry for entry in items if entry["id"] == client_id), None)
    if not item:
        raise HTTPException(status_code=404, detail="Client not found")
    protocol = item["protocol"]
    if protocol == "ikev2":
        with client_mutation_lock:
            original_users = IKEV2_USERS.read_bytes(); original_config = IKEV2_USERS_CONFIG.read_bytes()
            temporary_users = IKEV2_USERS.with_suffix(".json.tmp"); temporary_config = IKEV2_USERS_CONFIG.with_suffix(".conf.tmp")
            try:
                users = json.loads(original_users); users.pop(client_id, None)
                temporary_users.write_text(json.dumps(users, ensure_ascii=False, indent=2), encoding="utf-8")
                temporary_config.write_text(render_ikev2_users(users), encoding="utf-8")
                os.chmod(temporary_users, 0o600); os.chmod(temporary_config, 0o600)
                temporary_users.replace(IKEV2_USERS); temporary_config.replace(IKEV2_USERS_CONFIG)
                reload_ikev2()
                write_clients([entry for entry in items if entry["id"] != client_id])
            except Exception as exc:
                IKEV2_USERS.write_bytes(original_users); IKEV2_USERS_CONFIG.write_bytes(original_config)
                try: reload_ikev2()
                except Exception: logger.exception("IKEv2 delete rollback failed for %s", client_id)
                raise HTTPException(status_code=500, detail="Unable to remove IKEv2 connection") from exc
            finally:
                try:
                    temporary_users.unlink(missing_ok=True); temporary_config.unlink(missing_ok=True)
                except OSError:
                    pass
        return {"deleted": client_id}
    if protocol == "openvpn":
        with client_mutation_lock:
            try:
                revoke_openvpn_certificate(str(item.get("public_key") or client_id))
                run("systemctl", "kill", "--signal=HUP", "vps-control-openvpn.service", timeout=20, check=True)
            except Exception as exc:
                raise HTTPException(status_code=500, detail="Unable to revoke OpenVPN connection") from exc
            write_clients([entry for entry in items if entry["id"] != client_id])
        return {"deleted": client_id}
    if protocol == "shadowsocks":
        port = int(item.get("port", 0))
        run("systemctl", "disable", "--now", f"vps-control-shadowsocks@{client_id}.service", timeout=20)
        (SHADOWSOCKS_CONFIG_DIR / f"{client_id}.json").unlink(missing_ok=True)
        port_allocation.release(f"panel:ss:{client_id}")
        if port:
            try:
                shadowsocks_firewall("delete", port)
            except Exception as exc:
                raise HTTPException(status_code=500, detail="Unable to remove Shadowsocks firewall rule") from exc
        write_clients([entry for entry in items if entry["id"] != client_id])
        return {"deleted": client_id}
    if protocol == "vless-reality-xhttp":
        if item.get('xray_protocol', 'vless') != 'vless':
            with client_mutation_lock:
                return xray_native.delete(sys.modules[__name__], item, read_clients())
        try:
            config_data = json.loads(VLESS_CONFIG.read_text(encoding="utf-8"))
            for inbound in config_data.get("inbounds", []):
                if inbound.get("protocol") != "vless":
                    continue
                inbound_clients = inbound.get("settings", {}).get("clients", [])
                inbound["settings"]["clients"] = [client for client in inbound_clients if client.get("id") != item.get("public_key")]
            tmp = VLESS_CONFIG.with_suffix(".tmp.json")
            tmp.write_text(json.dumps(config_data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.chmod(tmp, 0o640)
            os.chown(tmp, 0, 65534)
            tmp.replace(VLESS_CONFIG)
            run("systemctl", "restart", "vps-control-vless-reality-xhttp.service", timeout=20, check=True)
        except (OSError, json.JSONDecodeError, KeyError) as exc:
            raise HTTPException(status_code=409, detail="VLESS module configuration is invalid") from exc
        write_clients([entry for entry in items if entry["id"] != client_id])
        return {"deleted": client_id}
    if protocol == "hysteria2":
        with client_mutation_lock:
            try:
                users = json.loads(HYSTERIA2_USERS.read_text(encoding="utf-8"))
                users.pop(client_id, None)
                temporary = HYSTERIA2_USERS.with_suffix(".tmp")
                temporary.write_text(json.dumps(users, ensure_ascii=False, indent=2), encoding="utf-8")
                os.chmod(temporary, 0o600)
                temporary.replace(HYSTERIA2_USERS)
            except (OSError, json.JSONDecodeError) as exc:
                raise HTTPException(status_code=500, detail="Unable to remove Hysteria2 connection") from exc
        write_clients([entry for entry in items if entry["id"] != client_id])
        return {"deleted": client_id}
    if protocol == "tuic":
        with client_mutation_lock:
            try:
                config = json.loads(TUIC_CONFIG.read_text(encoding="utf-8"))
                inbound = next(row for row in config.get("inbounds", []) if row.get("type") == "tuic")
                inbound["users"] = [user for user in inbound.get("users", []) if user.get("name") != client_id]
                temporary = TUIC_CONFIG.with_suffix(".tmp.json")
                temporary.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8"); os.chmod(temporary, 0o600)
                result = subprocess.run(["/usr/local/lib/vps-control-tuic/sing-box", "check", "-c", str(temporary)], capture_output=True, text=True, timeout=15, check=False)
                if result.returncode: raise RuntimeError("invalid TUIC config")
                temporary.replace(TUIC_CONFIG); run("systemctl", "restart", "vps-control-tuic.service", timeout=20, check=True)
            except Exception as exc:
                raise HTTPException(status_code=500, detail="Unable to remove TUIC connection") from exc
        write_clients([entry for entry in items if entry["id"] != client_id])
        return {"deleted": client_id}
    if protocol == "trojan":
        with client_mutation_lock:
            try:
                config=json.loads(TROJAN_CONFIG.read_text()); inbound=next(row for row in config.get("inbounds",[]) if row.get("type")=="trojan"); inbound["users"]=[user for user in inbound.get("users",[]) if user.get("name")!=client_id]
                temporary=TROJAN_CONFIG.with_suffix(".tmp.json"); temporary.write_text(json.dumps(config,ensure_ascii=False,indent=2)); os.chmod(temporary,0o600)
                result=subprocess.run(["/usr/local/lib/vps-control-trojan/sing-box","check","-c",str(temporary)],capture_output=True,text=True,timeout=15,check=False)
                if result.returncode: raise RuntimeError("invalid Trojan config")
                temporary.replace(TROJAN_CONFIG); run("systemctl","restart","vps-control-trojan.service",timeout=20,check=True)
            except Exception as exc: raise HTTPException(status_code=500,detail="Unable to remove Trojan connection") from exc
        write_clients([entry for entry in items if entry["id"]!=client_id]); return {"deleted":client_id}
    command = "wg" if protocol == "wg" else "awg"
    interface = WG_INTERFACE if protocol == "wg" else AWG_INTERFACE
    config = WG_CONFIG if protocol == "wg" else AWG_CONFIG
    run(command, "set", interface, "peer", item["public_key"], "remove", check=True)
    text = config.read_text(encoding="utf-8")
    pattern = rf"\n?# vps-control:{re.escape(client_id)}:begin.*?# vps-control:{re.escape(client_id)}:end\n?"
    config.write_text(re.sub(pattern, "\n", text, flags=re.S), encoding="utf-8")
    write_clients([entry for entry in items if entry["id"] != client_id])
    return {"deleted": client_id}


def protocol_route_ready(kind: str) -> bool:
    """Return whether a route required by a direct channel is confirmed."""
    if kind == "tls":
        if not PUBLIC_DOMAIN:
            return False
        probe = network_domain_probe(PUBLIC_DOMAIN, "TLS")
        return bool(probe["resolved"] and probe["matches_origin"])
    endpoints = read_network_endpoint_settings()
    key = {"cdn": "cdn_domain", "udp": "udp_relay_domain"}.get(kind)
    if not key:
        return False
    list_key = key.replace("_domain", "_domains")
    values = [endpoints.get(key, ""), *(endpoints.get(list_key, []) if isinstance(endpoints.get(list_key), list) else [])]
    endpoint_kind = "cdn" if kind == "cdn" else "udp_relay"
    return any(value and network_endpoint_check(endpoint_kind, str(value))["ready"] for value in values)


def relay_route_ready(kind: str) -> bool:
    endpoints = read_network_endpoint_settings()
    key = {"tls": "tls_relay_domain", "udp": "udp_relay_domain"}.get(kind)
    if not key:
        return False
    list_key = key.replace("_domain", "_domains")
    values = [endpoints.get(key, ""), *(endpoints.get(list_key, []) if isinstance(endpoints.get(list_key), list) else [])]
    endpoint_kind = "tls_relay" if kind == "tls" else "udp_relay"
    return any(value and network_endpoint_check(endpoint_kind, str(value))["ready"] for value in values)


def _editable_protocol_settings(protocol: str, values: dict) -> list[dict]:
    if protocol in ("wg", "awg"):
        prefix = "WG" if protocol == "wg" else "AWG"
        fields = [{
            "key": "mtu", "label": "MTU туннеля", "type": "number",
            "value": int(values.get("mtu", 1280)), "min": 1280, "max": 1420,
            "help": "Применяется к серверному интерфейсу и новым клиентским конфигурациям.",
        }, {
            "key": "keepalive", "label": "Keepalive новых профилей, с", "type": "number",
            "value": int(values.get("keepalive", current_env_value(f"{prefix}_KEEPALIVE", "25"))), "min": 0, "max": 300,
            "help": "0 отключает keepalive; 25 секунд подходит для NAT и мобильных сетей.",
        }]
        if protocol == "awg":
            for key, label, default in (("jc", "Jc · junk-пакеты", 6), ("jmin", "Jmin · минимум junk", 8), ("jmax", "Jmax · максимум junk", 80), ("s1", "S1 · padding", 64), ("s2", "S2 · padding", 112), ("h1", "H1 · заголовок", 150000000), ("h2", "H2 · заголовок", 600000000), ("h3", "H3 · заголовок", 1000000000), ("h4", "H4 · заголовок", 1400000000)):
                fields.append({"key": key, "label": label, "type": "number", "value": int(values.get(key, AWG_PROFILE.get(key.title(), default))), "min": 0, "max": 4294967295 if key.startswith("h") else 128})
        return fields
    if protocol == "hysteria2":
        return [
            {"key": "port", "label": "UDP-порт", "type": "number", "value": int(values.get("port", 8443)), "min": 1024, "max": 65535},
            {"key": "tls_mode", "label": "TLS", "type": "select", "value": str(values.get("tls_mode", "pinned")), "options": [
                {"value": "pinned", "label": "Закреплённый сертификат · без домена"}, {"value": "acme", "label": "Публичный сертификат · домен"},
            ]},
            {"key": "domain", "label": "Домен Hysteria2", "type": "text", "value": str(values.get("domain", "")), "help": "Нужен только для ACME. A/AAAA-запись должна указывать прямо на этот VPS."},
            {"key": "obfs_enabled", "label": "Salamander obfuscation", "type": "boolean", "value": bool(values.get("obfs_enabled", False))},
            {"key": "obfs_password", "label": "Пароль obfuscation", "type": "text", "value": str(values.get("obfs_password", "")), "help": "Изменение требует повторного импорта существующих подключений."},
            {"key": "up_mbps", "label": "Лимит upload, Мбит/с", "type": "number", "value": int(values.get("up_mbps", 100)), "min": 1, "max": 10000},
            {"key": "down_mbps", "label": "Лимит download, Мбит/с", "type": "number", "value": int(values.get("down_mbps", 100)), "min": 1, "max": 10000},
        ]
    if protocol == "ikev2":
        return []
    if protocol == "openvpn":
        return [
            {"key": "port", "label": "OpenVPN port", "type": "number", "value": int(values.get("port", 1194)), "min": 1024, "max": 65535},
            {"key": "vpn_transport", "label": "Transport", "type": "select", "value": str(values.get("protocol", "udp")), "options": [{"value": "udp", "label": "UDP · recommended"}, {"value": "tcp", "label": "TCP"}]},
        ]
    if protocol == "trojan":
        return [{"key":"port","label":"TCP-порт","type":"number","value":int(values.get("port",8445)),"min":1024,"max":65535}]
    if protocol == "tuic":
        return [
            {"key": "port", "label": "UDP-порт", "type": "number", "value": int(values.get("port", 8444)), "min": 1024, "max": 65535},
            {"key": "congestion_control", "label": "Управление перегрузкой", "type": "select", "value": str(values.get("congestion_control", "bbr")), "options": [{"value": "bbr", "label": "BBR"}, {"value": "cubic", "label": "CUBIC"}, {"value": "new_reno", "label": "New Reno"}]},
            {"key": "heartbeat", "label": "Heartbeat QUIC", "type": "select", "value": str(values.get("heartbeat", "10s")), "options": [{"value": value, "label": value} for value in ("5s", "10s", "15s", "30s")], "help": "Поддерживает NAT-сессию на мобильных и нестабильных сетях."},
        ]
    if protocol == "shadowsocks":
        return [
            {"key": "timeout", "label": "Таймаут соединения, с", "type": "number", "value": int(values.get("timeout", 300)), "min": 30, "max": 3600},
            {"key": "udp_mtu", "label": "MTU UDP", "type": "number", "value": int(values.get("mtu", 1200)), "min": 576, "max": 1500},
            {"key": "mode", "label": "Транспорт", "type": "select", "value": str(values.get("mode", "tcp_and_udp")), "options": [
                {"value": "tcp_and_udp", "label": "TCP + UDP"}, {"value": "tcp_only", "label": "Только TCP"},
            ]},
            {"key": "no_delay", "label": "TCP no-delay", "type": "boolean", "value": bool(values.get("no_delay", True))},
        ]
    return [{
        "key": "transport", "label": "Транспорт прямого VLESS", "type": "select", "value": str(values.get("transport", "xhttp")),
        "options": [
            {"value": "xhttp", "label": "XHTTP · рекомендуемый"},
            {"value": "raw", "label": "RAW · TCP и UDP payload"},
            {"value": "grpc", "label": "gRPC · HTTP/2"},
        ],
        "help": "Только Direct. После смены импортируйте Direct-профили заново.",
    }, {
        "key": "transport_path", "label": "Путь прямого транспорта", "type": "text", "value": str(values.get("transportPath", "/")),
        "help": "Путь для XHTTP или service name для gRPC. В режиме RAW поле не используется.",
    }, {
        "key": "sni", "label": "SNI маскировки", "type": "text",
        "value": str(values.get("sni", "ya.ru")),
        "help": "Публичный HTTPS-домен без https:// и порта. Изменение требует заново импортировать существующие VRX-профили.",
    }, {
        "key": "xhttp_mode", "label": "Режим XHTTP", "type": "select",
        "value": str(values.get("mode", "auto")),
        "options": [
            {"value": "auto", "label": "Автоматически (рекомендуется)"},
            {"value": "stream-one", "label": "Один поток"},
            {"value": "stream-up", "label": "Раздельный upload"},
            {"value": "packet-up", "label": "Пакетный upload"},
        ],
        "help": "Клиенты с режимом auto согласуют выбранный серверный режим автоматически.",
    }, {
        "key": "loglevel", "label": "Уровень журнала", "type": "select", "value": str(values.get("loglevel", "warning")),
        "options": [{"value": value, "label": label} for value, label in (("debug", "Debug"), ("info", "Info"), ("warning", "Warning"), ("error", "Error"), ("none", "Отключён"))],
    }, {
        "key": "xpadding", "label": "XHTTP padding, байт", "type": "text", "value": str(values.get("xPaddingBytes", "100-1000")),
        "help": "Одно число или диапазон, например 100-1000.",
    }, {
        "key": "xmux_concurrency", "label": "Параллелизм XHTTP", "type": "number", "value": int(values.get("xmuxConcurrency", 12)), "min": 1, "max": 64,
        "help": "Количество одновременных запросов на HTTP-соединение. 8–16 устраняет секундные очереди; применяется к новым VRX-профилям.",
    }, {
        "key": "tls_enabled", "label": "Прямой VLESS TLS", "type": "boolean", "value": bool(values.get("tlsEnabled", False)),
        "help": "Отдельный TLS-маршрут по прямому DNS-домену без CDN.",
    }, {
        "key": "tls_domain", "label": "TLS-домен", "type": "text", "value": str(values.get("tlsDomain", "")),
        "help": "A/AAAA-запись должна указывать прямо на VPS; CDN-проксирование отключено.",
    }, {
        "key": "tls_transport", "label": "TLS-транспорт", "type": "select", "value": str(values.get("tlsTransport", "xhttp")),
        "options": [{"value": "xhttp", "label": "XHTTP · рекомендуемый"}, {"value": "websocket", "label": "WebSocket"}, {"value": "httpupgrade", "label": "HTTPUpgrade"}, {"value": "grpc", "label": "gRPC · HTTP/2"}],
    }, {
        "key": "tls_xhttp_mode", "label": "Режим TLS XHTTP", "type": "select", "value": str(values.get("tlsXhttpMode", "auto")),
        "options": [{"value": value, "label": value} for value in ("auto", "stream-one", "stream-up", "packet-up")],
    }, {
        "key": "cdn_enabled", "label": "Дополнительный маршрут через CDN", "type": "boolean", "value": bool(values.get("cdnEnabled", False)),
        "help": "Отдельный TLS-маршрут через WebSocket, XHTTP или gRPC. Direct не меняется.",
    }, {
        "key": "cdn_domain", "label": "CDN-домен", "type": "text", "value": str(values.get("cdnDomain", "")),
        "help": "Например cdn.vpn.example.com. Для Cloudflare запись A должна быть в режиме Proxied.",
    }, {
        "key": "cdn_transport", "label": "CDN-транспорт", "type": "select", "value": str(values.get("cdnTransport", "websocket")),
        "options": [{"value": "websocket", "label": "WebSocket · совместимый"}, {"value": "xhttp", "label": "XHTTP · рекомендуемый"}, {"value": "httpupgrade", "label": "HTTPUpgrade · HTTP/1.1"}, {"value": "grpc", "label": "gRPC · HTTP/2"}],
        "help": "Не влияет на Direct-транспорт. Для gRPC включите поддержку gRPC у CDN-провайдера.",
    }, {
        "key": "cdn_xhttp_mode", "label": "Режим CDN XHTTP", "type": "select", "value": str(values.get("cdnXhttpMode", "auto")),
        "options": [{"value": value, "label": value} for value in ("auto", "stream-one", "stream-up", "packet-up")],
    }]


def editable_protocol_settings(protocol: str, values: dict) -> list[dict]:
    fields = _editable_protocol_settings(protocol, values)
    cdn_ready = protocol_route_ready("cdn")
    tls_ready = protocol_route_ready("tls")
    udp_ready = protocol_route_ready("udp")
    # Domain values are owned by Network → ROUTES. Protocol pages expose only
    # the switch or transport choice after the corresponding route is READY.
    hidden_domain_keys = {"domain", "cdn_domain", "tls_domain", "sni"}
    fields = [field for field in fields if field.get("key") not in hidden_domain_keys]
    if protocol == "vless-reality-xhttp":
        fields = [field for field in fields if (
            (cdn_ready or not (str(field.get("key", "")).startswith("cdn_") or field.get("key") == "cdn_enabled"))
            and (tls_ready or not (str(field.get("key", "")).startswith("tls_") or field.get("key") == "tls_enabled"))
        )]
    if protocol not in CHANNEL_MODE_PROTOCOLS:
        return fields
    relay_options = [{"value": "direct", "label": "Прямой маршрут"}]
    if relay_route_ready("tls") and "tls_relay" in supported_channel_modes(protocol):
        relay_options.append({"value": "tls_relay", "label": "TLS relay · домен"})
    if udp_ready and "udp_relay" in supported_channel_modes(protocol):
        relay_options.append({"value": "udp_relay", "label": "UDP relay · домен"})
    current_mode = channel_mode_for(protocol)
    available_modes = {str(option["value"]) for option in relay_options}
    return [{
        "key": "channel_mode", "label": "Защищённый маршрут", "type": "select",
        "value": current_mode if current_mode in available_modes else "direct", "options": relay_options,
        "help": "Меняет только endpoint новых конфигураций. Сам relay должен быть настроен отдельно и принимать трафик на порту протокола.",
    }, *fields]


def persist_tunnel_mtu(protocol: Literal["wg", "awg"], mtu: int) -> None:
    config = WG_CONFIG if protocol == "wg" else AWG_CONFIG
    interface = WG_INTERFACE if protocol == "wg" else AWG_INTERFACE
    text = config.read_text(encoding="utf-8")
    interface_end = text.find("\n[Peer]")
    head = text if interface_end < 0 else text[:interface_end]
    tail = "" if interface_end < 0 else text[interface_end:]
    if re.search(r"(?im)^MTU\s*=", head):
        head = re.sub(r"(?im)^MTU\s*=.*$", f"MTU = {mtu}", head)
    else:
        head = head.rstrip() + f"\nMTU = {mtu}\n"
    temporary = config.with_suffix(config.suffix + ".tmp")
    temporary.write_text(head + tail, encoding="utf-8")
    os.chmod(temporary, 0o600)
    temporary.replace(config)
    run("ip", "link", "set", "dev", interface, "mtu", str(mtu), check=True)
    env_key = "WG_MTU" if protocol == "wg" else "AWG_MTU"
    env_text = ENV_FILE.read_text(encoding="utf-8") if ENV_FILE.exists() else ""
    if re.search(rf"(?m)^{env_key}=", env_text):
        env_text = re.sub(rf"(?m)^{env_key}=.*$", f'{env_key}="{mtu}"', env_text)
    else:
        env_text = env_text.rstrip() + f'\n{env_key}="{mtu}"\n'
    ENV_FILE.write_text(env_text, encoding="utf-8")
    os.chmod(ENV_FILE, 0o600)


def persist_env_values(values: dict[str, str | int | bool]) -> None:
    env_text = ENV_FILE.read_text(encoding="utf-8") if ENV_FILE.exists() else ""
    for key, value in values.items():
        encoded = str(value).replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")
        line = f'{key}="{encoded}"'
        if re.search(rf"(?m)^{re.escape(key)}=", env_text):
            env_text = re.sub(rf"(?m)^{re.escape(key)}=.*$", lambda _: line, env_text)
        else:
            env_text = env_text.rstrip() + "\n" + line + "\n"
    # The environment file lives in the writable /etc/vps-control directory;
    # /etc/vps-control.env is retained by the installer as a compatibility link.
    ENV_FILE.write_text(env_text, encoding="utf-8")
    os.chmod(ENV_FILE, 0o600)


def validate_reality_sni(host: str) -> None:
    try:
        addresses = {row[4][0] for row in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)}
    except socket.gaierror as exc:
        raise HTTPException(status_code=422, detail="SNI не разрешается через DNS") from exc
    if not addresses or any(not ipaddress.ip_address(address).is_global for address in addresses):
        raise HTTPException(status_code=422, detail="SNI должен указывать только на публичные IP-адреса")
    try:
        result = subprocess.run(
            ["openssl", "s_client", "-connect", f"{host}:443", "-servername", host, "-brief"],
            input="", capture_output=True, text=True, timeout=8, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise HTTPException(status_code=422, detail="Не удалось проверить TLS выбранного SNI") from exc
    if result.returncode != 0 or "Protocol version:" not in (result.stdout + result.stderr):
        raise HTTPException(status_code=422, detail="Адрес SNI не завершает корректное TLS-соединение на порту 443")


def persist_vrx_target(host: str) -> None:
    text = VLESS_ENV.read_text(encoding="utf-8")
    target = f"TARGET={host}:443"
    if re.search(r"(?m)^TARGET=", text):
        text = re.sub(r"(?m)^TARGET=.*$", target, text)
    else:
        text = text.rstrip() + "\n" + target + "\n"
    temporary = VLESS_ENV.with_suffix(".env.tmp")
    temporary.write_text(text, encoding="utf-8")
    os.chmod(temporary, 0o600)
    temporary.replace(VLESS_ENV)


@app.patch("/api/protocols/{protocol}/settings", dependencies=[Depends(require_active_client_api), Depends(require_component_management)])
def update_protocol_settings(
    protocol: Literal["wg", "awg", "shadowsocks", "vless-reality-xhttp", "hysteria2", "tuic", "trojan", "openvpn", "ikev2"],
    payload: ProtocolSettingsUpdate,
    _: None = Depends(require_token),
) -> dict:
    supplied = payload.model_dump(exclude_none=True)
    channel_mode = supplied.pop("channel_mode", None)
    allowed = {
        "wg": {"mtu", "keepalive"}, "awg": {"mtu", "keepalive", "jc", "jmin", "jmax", "s1", "s2", "h1", "h2", "h3", "h4"},
        "shadowsocks": {"timeout", "udp_mtu", "mode", "no_delay"},
        "hysteria2": {"port", "tls_mode", "domain", "obfs_enabled", "obfs_password", "up_mbps", "down_mbps"},
        "tuic": {"port", "congestion_control", "heartbeat"},
        "trojan": {"port"},
        "openvpn": {"port", "vpn_transport"},
        "ikev2": set(),
        "vless-reality-xhttp": {"transport", "transport_path", "xhttp_mode", "loglevel", "xpadding", "xmux_concurrency", "sni", "tls_enabled", "tls_domain", "tls_transport", "tls_xhttp_mode", "cdn_enabled", "cdn_domain", "cdn_transport", "cdn_xhttp_mode"},
    }[protocol]
    if (not supplied and channel_mode is None) or not set(supplied).issubset(allowed):
        raise HTTPException(status_code=422, detail="Настройки не соответствуют выбранному протоколу")
    if channel_mode is not None:
        save_channel_mode(protocol, channel_mode)
    if not supplied:
        return protocol_status(protocol)
    if protocol in ("wg", "awg"):
        config = WG_CONFIG if protocol == "wg" else AWG_CONFIG
        if not config.exists():
            raise HTTPException(status_code=409, detail="Конфигурация туннеля не установлена")
        if "mtu" in supplied:
            persist_tunnel_mtu(protocol, int(supplied["mtu"]))
        prefix = "WG" if protocol == "wg" else "AWG"
        persist_env_values({
            **({f"{prefix}_KEEPALIVE": supplied["keepalive"]} if "keepalive" in supplied else {}),
            **({f"AWG_{key.upper()}": supplied[key] for key in ("jc", "jmin", "jmax", "s1", "s2", "h1", "h2", "h3", "h4") if key in supplied} if protocol == "awg" else {}),
        })
        if protocol == "awg" and any(key in supplied for key in ("jc", "jmin", "jmax", "s1", "s2", "h1", "h2", "h3", "h4")):
            original = config.read_bytes()
            temporary = config.with_suffix(".settings.tmp")
            try:
                text = original.decode("utf-8")
                for key in ("jc", "jmin", "jmax", "s1", "s2", "h1", "h2", "h3", "h4"):
                    if key not in supplied:
                        continue
                    name = key.title()
                    replacement = f"{name} = {int(supplied[key])}"
                    text, count = re.subn(rf"(?m)^{re.escape(name)}\s*=.*$", replacement, text, count=1)
                    if count == 0:
                        text = text.rstrip() + f"\n{replacement}\n"
                temporary.write_text(text, encoding="utf-8")
                os.chmod(temporary, 0o600)
                temporary.replace(config)
                run("systemctl", "restart", f"awg-quick@{AWG_INTERFACE}.service", timeout=20, check=True)
            except Exception as exc:
                config.write_bytes(original)
                run("systemctl", "restart", f"awg-quick@{AWG_INTERFACE}.service", timeout=20)
                raise HTTPException(status_code=500, detail="Не удалось применить параметры маскировки AmneziaWG") from exc
            finally:
                temporary.unlink(missing_ok=True)
    elif protocol == "ikev2":
        if not IKEV2_CONFIG.exists() or not IKEV2_SETTINGS.exists():
            raise HTTPException(status_code=409, detail="IKEv2 is not installed")
        original_config, original_settings = IKEV2_CONFIG.read_bytes(), IKEV2_SETTINGS.read_bytes()
        temporary_config = IKEV2_CONFIG.with_suffix(".conf.tmp"); temporary_settings = IKEV2_SETTINGS.with_suffix(".json.tmp")
        replaced = False
        try:
            settings = json.loads(original_settings); settings.update(supplied)
            config_text = re.sub(r"(?m)^(\s*dns\s*=\s*).+$", rf"\g<1>{settings['dns']}", original_config.decode("utf-8"))
            temporary_config.write_text(config_text, encoding="utf-8"); temporary_settings.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8")
            os.chmod(temporary_config, 0o600); os.chmod(temporary_settings, 0o600)
            temporary_config.replace(IKEV2_CONFIG); temporary_settings.replace(IKEV2_SETTINGS); replaced = True
            reload_ikev2()
        except Exception as exc:
            if replaced:
                IKEV2_CONFIG.write_bytes(original_config); IKEV2_SETTINGS.write_bytes(original_settings)
                try: reload_ikev2()
                except Exception: logger.exception("IKEv2 settings rollback failed")
            raise HTTPException(status_code=500, detail="Unable to apply IKEv2 settings") from exc
        finally:
            temporary_config.unlink(missing_ok=True); temporary_settings.unlink(missing_ok=True)
    elif protocol == "openvpn":
        if not OPENVPN_CONFIG.exists() or not OPENVPN_SETTINGS.exists():
            raise HTTPException(status_code=409, detail="OpenVPN is not installed")
        original_config, original_settings = OPENVPN_CONFIG.read_bytes(), OPENVPN_SETTINGS.read_bytes()
        temporary_config = OPENVPN_CONFIG.with_suffix(".conf.tmp")
        temporary_settings = OPENVPN_SETTINGS.with_suffix(".json.tmp")
        firewall = "/usr/local/lib/vps-control-openvpn/firewall.sh"
        changed = False
        try:
            settings = json.loads(original_settings)
            if "vpn_transport" in supplied:
                settings["protocol"] = supplied["vpn_transport"]
            settings.update({key: value for key, value in supplied.items() if key != "vpn_transport"})
            config_text = original_config.decode("utf-8")
            config_text = re.sub(r"(?m)^port\s+\d+$", f"port {int(settings.get('port', 1194))}", config_text)
            config_text = re.sub(r"(?m)^proto\s+\S+$", f"proto {'tcp-server' if settings.get('protocol') == 'tcp' else 'udp'}", config_text)
            config_text = re.sub(r'(?m)^push "dhcp-option DNS [^"]+"$', "", config_text)
            config_text = config_text.rstrip() + "\n" + "\n".join(f'push "dhcp-option DNS {address.strip()}"' for address in settings.get("dns", "1.1.1.1").split(",") if address.strip()) + "\n"
            temporary_config.write_text(config_text, encoding="utf-8")
            temporary_settings.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8")
            os.chmod(temporary_config, 0o600); os.chmod(temporary_settings, 0o600)
            run(firewall, "delete", timeout=20)
            temporary_config.replace(OPENVPN_CONFIG); temporary_settings.replace(OPENVPN_SETTINGS); changed = True
            run("systemctl", "restart", "vps-control-openvpn.service", timeout=30, check=True)
            if run("systemctl", "is-active", "vps-control-openvpn.service") != "active":
                raise RuntimeError("OpenVPN service did not become active")
        except Exception as exc:
            if changed:
                try:
                    run(firewall, "delete", timeout=20)
                    OPENVPN_CONFIG.write_bytes(original_config); OPENVPN_SETTINGS.write_bytes(original_settings)
                    run("systemctl", "restart", "vps-control-openvpn.service", timeout=30)
                except Exception:
                    logger.exception("OpenVPN settings rollback failed")
            raise HTTPException(status_code=500, detail="Unable to apply OpenVPN settings") from exc
        finally:
            temporary_config.unlink(missing_ok=True); temporary_settings.unlink(missing_ok=True)
    elif protocol == "trojan":
        if not TROJAN_CONFIG.exists(): raise HTTPException(status_code=409,detail="Trojan не установлен")
        original_config,original_settings=TROJAN_CONFIG.read_bytes(),TROJAN_SETTINGS.read_bytes(); temporary=TROJAN_CONFIG.with_suffix(".tmp.json")
        try:
            settings=json.loads(original_settings); settings.update(supplied); config=json.loads(original_config); inbound=next(row for row in config.get("inbounds",[]) if row.get("type")=="trojan"); old_port=int(inbound.get("listen_port",8445)); inbound["listen_port"]=int(settings.get("port",old_port))
            temporary.write_text(json.dumps(config,ensure_ascii=False,indent=2)); os.chmod(temporary,0o600); result=subprocess.run(["/usr/local/lib/vps-control-trojan/sing-box","check","-c",str(temporary)],capture_output=True,text=True,timeout=15,check=False)
            if result.returncode: raise RuntimeError(result.stderr.strip())
            temporary.replace(TROJAN_CONFIG); stage=TROJAN_SETTINGS.with_suffix(".tmp"); stage.write_text(json.dumps(settings,ensure_ascii=False,indent=2)); os.chmod(stage,0o600); stage.replace(TROJAN_SETTINGS); run("systemctl","restart","vps-control-trojan.service",timeout=20,check=True)
            if old_port!=int(settings.get("port",old_port)): run("iptables","-D","INPUT","-p","tcp","--dport",str(old_port),"-m","comment","--comment","vps-control-trojan","-j","ACCEPT")
        except Exception as exc:
            TROJAN_CONFIG.write_bytes(original_config); TROJAN_SETTINGS.write_bytes(original_settings); run("systemctl","restart","vps-control-trojan.service",timeout=20); raise HTTPException(status_code=500,detail="Не удалось применить настройки Trojan") from exc
        finally: temporary.unlink(missing_ok=True)
    elif protocol == "tuic":
        if not TUIC_CONFIG.exists(): raise HTTPException(status_code=409, detail="TUIC не установлен")
        original_config, original_settings = TUIC_CONFIG.read_bytes(), TUIC_SETTINGS.read_bytes()
        temporary = TUIC_CONFIG.with_suffix(".tmp.json")
        try:
            settings = json.loads(original_settings); settings.update(supplied)
            config = json.loads(original_config); inbound = next(row for row in config.get("inbounds", []) if row.get("type") == "tuic")
            old_port = int(inbound.get("listen_port", 8444)); inbound["listen_port"] = int(settings.get("port", old_port)); inbound["congestion_control"] = settings.get("congestion_control", "bbr"); inbound["heartbeat"] = settings.get("heartbeat", "10s")
            temporary.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8"); os.chmod(temporary, 0o600)
            result = subprocess.run(["/usr/local/lib/vps-control-tuic/sing-box", "check", "-c", str(temporary)], capture_output=True, text=True, timeout=15, check=False)
            if result.returncode: raise RuntimeError(result.stderr.strip())
            temporary.replace(TUIC_CONFIG)
            stage = TUIC_SETTINGS.with_suffix(".tmp"); stage.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8"); os.chmod(stage, 0o600); stage.replace(TUIC_SETTINGS)
            run("systemctl", "restart", "vps-control-tuic.service", timeout=20, check=True)
            if old_port != int(settings.get("port", old_port)):
                run("iptables", "-D", "INPUT", "-p", "udp", "--dport", str(old_port), "-m", "comment", "--comment", "vps-control-tuic", "-j", "ACCEPT")
        except Exception as exc:
            TUIC_CONFIG.write_bytes(original_config); TUIC_SETTINGS.write_bytes(original_settings); run("systemctl", "restart", "vps-control-tuic.service", timeout=20)
            raise HTTPException(status_code=500, detail="Не удалось применить настройки TUIC") from exc
        finally: temporary.unlink(missing_ok=True)
    elif protocol == "hysteria2":
        if not HYSTERIA2_SETTINGS.exists():
            raise HTTPException(status_code=409, detail="Hysteria2 не установлен")
        original_settings = HYSTERIA2_SETTINGS.read_bytes()
        original_config = HYSTERIA2_CONFIG.read_bytes()
        temporary = HYSTERIA2_CONFIG.with_suffix(".tmp.yaml")
        try:
            settings = json.loads(original_settings)
            settings.update(supplied)
            tls_mode = str(settings.get("tls_mode", "pinned"))
            domain = str(settings.get("domain", "")).strip().lower()
            port = int(settings.get("port", 8443))
            if tls_mode == "acme":
                if not valid_hostname(domain):
                    raise HTTPException(status_code=422, detail="Для ACME укажите корректный домен Hysteria2")
                if not direct_tls_domain_ready(domain):
                    raise HTTPException(status_code=422, detail="Домен Hysteria2 должен напрямую указывать на IP этого VPS")
            if settings.get("obfs_enabled") and not str(settings.get("obfs_password", "")):
                raise HTTPException(status_code=422, detail="Укажите пароль Salamander obfuscation")
            tls = (f"acme:\n  domains:\n    - {json.dumps(domain)}\n" if tls_mode == "acme" else
                   f"tls:\n  cert: {HYSTERIA2_DIR}/server.crt\n  key: {HYSTERIA2_DIR}/server.key\n  sniGuard: disable\n")
            obfs = (f"obfs:\n  type: salamander\n  salamander:\n    password: {json.dumps(str(settings.get('obfs_password', '')))}\n" if settings.get("obfs_enabled") else "")
            auth_port = int(settings.get("auth_port", 18081))
            stats_port = int(settings.get("stats_port", 18082))
            bandwidth = f"bandwidth:\n  up: {int(settings.get('up_mbps', 100))} mbps\n  down: {int(settings.get('down_mbps', 100))} mbps\n"
            config_text = f"listen: :{port}\n{tls}{bandwidth}auth:\n  type: http\n  http:\n    url: http://127.0.0.1:{auth_port}/auth\ntrafficStats:\n  listen: 127.0.0.1:{stats_port}\n  secret: vps-control-local\n{obfs}masquerade:\n  type: string\n  string:\n    content: Not Found\n    statusCode: 404\n"
            temporary.write_text(config_text, encoding="utf-8")
            os.chmod(temporary, 0o600)
            old_port = int(json.loads(original_settings).get("port", 8443))
            temporary.replace(HYSTERIA2_CONFIG)
            atomic = HYSTERIA2_SETTINGS.with_suffix(".tmp")
            atomic.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8")
            os.chmod(atomic, 0o600); atomic.replace(HYSTERIA2_SETTINGS)
            if old_port != port:
                run("iptables", "-I", "INPUT", "-p", "udp", "--dport", str(port), "-m", "comment", "--comment", "vps-control-hysteria2", "-j", "ACCEPT", check=True)
            run("systemctl", "restart", "vps-control-hysteria2.service", timeout=20, check=True)
            if old_port != port:
                run("iptables", "-D", "INPUT", "-p", "udp", "--dport", str(old_port), "-m", "comment", "--comment", "vps-control-hysteria2", "-j", "ACCEPT")
        except HTTPException:
            raise
        except Exception as exc:
            HYSTERIA2_SETTINGS.write_bytes(original_settings)
            HYSTERIA2_CONFIG.write_bytes(original_config)
            run("systemctl", "restart", "vps-control-hysteria2.service", timeout=20)
            raise HTTPException(status_code=500, detail="Не удалось применить настройки Hysteria2") from exc
        finally:
            temporary.unlink(missing_ok=True)
    elif protocol == "shadowsocks":
        paths = sorted(SHADOWSOCKS_CONFIG_DIR.glob("*.json"))
        if not paths:
            raise HTTPException(status_code=409, detail="Нет настроенных каналов Shadowsocks")
        originals = {path: path.read_bytes() for path in paths}
        try:
            for path in paths:
                config = json.loads(originals[path])
                if "timeout" in supplied:
                    config["timeout"] = supplied["timeout"]
                if "udp_mtu" in supplied:
                    config["mtu"] = supplied["udp_mtu"]
                if "mode" in supplied:
                    config["mode"] = supplied["mode"]
                if "no_delay" in supplied:
                    config["no_delay"] = supplied["no_delay"]
                temporary = path.with_suffix(".tmp.json")
                temporary.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
                os.chmod(temporary, 0o600)
                temporary.replace(path)
            for item in read_clients():
                if item.get("protocol") == protocol:
                    run("systemctl", "restart", f'vps-control-shadowsocks@{item.get("id", "")}.service', timeout=20, check=True)
        except Exception as exc:
            for path, original in originals.items():
                path.write_bytes(original)
                os.chmod(path, 0o600)
            raise HTTPException(status_code=500, detail="Не удалось применить настройки Shadowsocks") from exc
    else:
        if not VLESS_CONFIG.exists():
            raise HTTPException(status_code=409, detail="VRX не установлен")
        original = VLESS_CONFIG.read_bytes()
        env_original = VLESS_ENV.read_bytes() if VLESS_ENV.exists() else None
        snippet_original = VLESS_CDN_SNIPPET.read_bytes() if VLESS_CDN_SNIPPET.exists() else None
        temporary = VLESS_CONFIG.with_suffix(".settings.tmp.json")
        try:
            config = json.loads(original)
            reality = dict(line.split("=", 1) for line in VLESS_ENV.read_text(encoding="utf-8").splitlines() if "=" in line)
            reality_inbound = vless_reality_inbound(config)
            stream = reality_inbound["streamSettings"]
            current_transport = str(stream.get("network", "xhttp"))
            current_path = str(stream.get("xhttpSettings", {}).get("path", "/")) if current_transport == "xhttp" else "/" + str(stream.get("grpcSettings", {}).get("serviceName", "vless"))
            if "transport" in supplied or "transport_path" in supplied:
                configure_vless_transport(stream, str(supplied.get("transport", current_transport)), str(supplied.get("transport_path", current_path)))
            if "sni" in supplied:
                validate_reality_sni(supplied["sni"])
                reality_settings = reality_inbound["streamSettings"]["realitySettings"]
                reality_settings["target"] = f'{supplied["sni"]}:443'
                reality_settings["serverNames"] = [supplied["sni"]]
            if "xhttp_mode" in supplied:
                if stream.get("network") == "xhttp": stream["xhttpSettings"]["mode"] = supplied["xhttp_mode"]
            if "xpadding" in supplied:
                if stream.get("network") == "xhttp": stream["xhttpSettings"].setdefault("extra", {})["xPaddingBytes"] = supplied["xpadding"]
            if "xmux_concurrency" in supplied:
                if stream.get("network") == "xhttp":
                    extra = stream["xhttpSettings"].setdefault("extra", {})
                    extra["xmux"] = {"maxConcurrency": str(supplied["xmux_concurrency"]), "hMaxRequestTimes": "600-900", "hMaxReusableSecs": "1800-3000"}
            if "loglevel" in supplied:
                config.setdefault("log", {})["loglevel"] = supplied["loglevel"]
            cdn_changed = bool({"cdn_enabled", "cdn_domain", "cdn_transport", "cdn_xhttp_mode"} & supplied.keys())
            tls_changed = bool({"tls_enabled", "tls_domain", "tls_transport", "tls_xhttp_mode"} & supplied.keys())
            current_cdn_enabled = reality.get("CDN_ENABLED", "yes" if reality.get("CDN_DOMAIN") else "no") == "yes"
            cdn_enabled = bool(supplied.get("cdn_enabled", current_cdn_enabled))
            if tls_changed:
                tls_enabled = bool(supplied.get("tls_enabled", reality.get("TLS_ENABLED", "no") == "yes"))
                tls_domain = str(supplied.get("tls_domain", reality.get("TLS_DOMAIN", ""))).strip().lower()
                tls_transport = str(supplied.get("tls_transport", reality.get("TLS_TRANSPORT", "xhttp")))
                tls_xhttp_mode = str(supplied.get("tls_xhttp_mode", reality.get("TLS_XHTTP_MODE", "auto")))
                if tls_enabled and not valid_hostname(tls_domain):
                    raise HTTPException(status_code=422, detail="Укажите корректный TLS-домен")
                if tls_enabled and not direct_tls_domain_ready(tls_domain):
                    raise HTTPException(status_code=422, detail=f"TLS-домен должен быть DNS only и указывать на IP этого VPS ({PUBLIC_IPV4 or PUBLIC_IPV6}) — отключите проксирование Cloudflare для этой записи")
                if tls_enabled and tls_domain == str(reality.get("CDN_DOMAIN", "")).lower():
                    raise HTTPException(status_code=422, detail="Для прямого TLS и CDN нужны разные домены")
                configure_vless_tls(config, reality, tls_enabled, tls_domain, tls_transport, tls_xhttp_mode)
            if cdn_changed:
                cdn_domain = str(supplied.get("cdn_domain", reality.get("CDN_DOMAIN", ""))).strip().lower()
                cdn_transport = str(supplied.get("cdn_transport", reality.get("CDN_TRANSPORT", "websocket")))
                cdn_xhttp_mode = str(supplied.get("cdn_xhttp_mode", reality.get("CDN_XHTTP_MODE", "auto")))
                if cdn_enabled and not valid_hostname(cdn_domain):
                    raise HTTPException(status_code=422, detail="Укажите корректный CDN-домен без схемы, пути и порта")
                configure_vless_cdn(config, reality, cdn_enabled, cdn_domain, cdn_transport, cdn_xhttp_mode)
            temporary.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
            os.chmod(temporary, 0o640)
            os.chown(temporary, 0, 65534)
            result = subprocess.run([XRAY_BIN, "run", "-test", "-config", str(temporary)], capture_output=True, text=True, timeout=15, check=False)
            if result.returncode:
                raise RuntimeError(result.stderr.strip() or "Xray rejected configuration")
            temporary.replace(VLESS_CONFIG)
            if "sni" in supplied:
                persist_vrx_target(supplied["sni"])
            if cdn_changed:
                update_key_value_file(VLESS_ENV, {
                    "WS_PATH": reality.get("WS_PATH", ""),
                    "CDN_ENABLED": "yes" if cdn_enabled else "no",
                    "CDN_DOMAIN": cdn_domain,
                    "CDN_PORT": str(VLESS_CDN_PORT),
                    "CDN_PATH": reality.get("CDN_PATH", reality.get("WS_PATH", "")),
                    "CDN_TRANSPORT": cdn_transport,
                    "CDN_XHTTP_MODE": cdn_xhttp_mode,
                }, quoted=False)
                write_vless_cdn_snippet(cdn_enabled, cdn_domain, reality.get("CDN_PATH", reality.get("WS_PATH", "/")), cdn_transport)
                validate_caddy_config()
            if tls_changed:
                update_key_value_file(VLESS_ENV, {key: reality.get(key, "") for key in ("TLS_ENABLED", "TLS_DOMAIN", "TLS_PORT", "TLS_PATH", "TLS_TRANSPORT", "TLS_XHTTP_MODE")}, quoted=False)
                write_vless_cdn_snippet(reality.get("CDN_ENABLED") == "yes", reality.get("CDN_DOMAIN", ""), reality.get("CDN_PATH", reality.get("WS_PATH", "/")), reality.get("CDN_TRANSPORT", "websocket"))
                validate_caddy_config()
            restart_vless_service()
            if cdn_changed or tls_changed:
                run("systemctl", "reload", "caddy.service", timeout=20, check=True)
                if cdn_enabled and Path("/usr/sbin/ufw").exists():
                    run(
                        "systemd-run", "--wait", "--collect", "--property=Type=exec",
                        CONTROL_COMMAND, "vless-cdn-firewall", timeout=60, check=True,
                    )
        except Exception as exc:
            # Input validation happens before any files are replaced. Do not restart
            # a healthy VLESS service just because a domain or field was rejected.
            if isinstance(exc, HTTPException):
                raise exc
            logger.exception("VLESS settings transaction failed")
            VLESS_CONFIG.write_bytes(original)
            os.chmod(VLESS_CONFIG, 0o640)
            os.chown(VLESS_CONFIG, 0, 65534)
            if env_original is not None:
                VLESS_ENV.write_bytes(env_original)
                os.chmod(VLESS_ENV, 0o600)
            if snippet_original is None:
                VLESS_CDN_SNIPPET.unlink(missing_ok=True)
            else:
                VLESS_CDN_SNIPPET.parent.mkdir(parents=True, exist_ok=True)
                VLESS_CDN_SNIPPET.write_bytes(snippet_original)
                os.chmod(VLESS_CDN_SNIPPET, 0o644)
            try:
                restart_vless_service()
                run("systemctl", "reload", "caddy.service", timeout=20, check=True)
            except Exception:
                pass
            raise HTTPException(status_code=500, detail="Не удалось применить настройки VRX") from exc
        finally:
            temporary.unlink(missing_ok=True)
    return protocol_status(protocol)


def protocol_status_data(protocol: str) -> dict:
    if protocol == "ikev2":
        unit = "vps-control-ikev2.service"
        try: values = json.loads(IKEV2_SETTINGS.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError): values = {}
        clients = [item for item in read_clients() if item.get("protocol") == protocol]
        sas = ikev2_sas(); active = run("systemctl", "is-active", unit) == "active"; rx, tx = service_bytes(unit)
        return {
            "protocol": protocol, "interface": "XFRM", "active": active, "service_active": active,
            "service_enabled": run("systemctl", "is-enabled", unit) == "enabled",
            "active_since": run("systemctl", "show", unit, "--property=ActiveEnterTimestamp", "--value"),
            "address": str(values.get("pool", "10.75.0.0/24")), "listen_port": 500, "mtu": 0,
            "peers": len(clients), "online_peers": sum(1 for item in clients if str(item.get("id", "")) in sas),
            "endpoints": sas.count("ikev2-eap:"), "last_handshake_age_s": None,
            "peer_rx_bytes": rx, "peer_tx_bytes": tx, "interface_rx_bytes": rx, "interface_tx_bytes": tx,
            "rx_errors": 0, "tx_errors": 0, "rx_dropped": 0, "tx_dropped": 0, "unit": unit,
            "transport": "IKEv2 / UDP 500 + 4500", "security": "EAP-MSCHAPv2 / X.509", "target": str(values.get("endpoint", "")),
            "settings": {"Authentication": "EAP-MSCHAPv2", "Server identity": str(values.get("endpoint", "")), "NAT traversal": "UDP 4500"},
            "editable_settings": editable_protocol_settings(protocol, values),
        }
    if protocol == "openvpn":
        unit = "vps-control-openvpn.service"
        try:
            values = json.loads(OPENVPN_SETTINGS.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            values = {}
        clients = [item for item in read_clients() if item.get("protocol") == protocol]
        traffic = openvpn_stats()
        rx = sum(int(traffic.get(str(item.get("id", "")), {}).get("rx", 0)) for item in clients)
        tx = sum(int(traffic.get(str(item.get("id", "")), {}).get("tx", 0)) for item in clients)
        active = run("systemctl", "is-active", unit) == "active"
        return {
            "protocol": protocol, "interface": "tun", "active": active, "service_active": active,
            "service_enabled": run("systemctl", "is-enabled", unit) == "enabled",
            "active_since": run("systemctl", "show", unit, "--property=ActiveEnterTimestamp", "--value"),
            "address": str(values.get("subnet", "10.74.0.0/24")), "listen_port": int(values.get("port", 1194)), "mtu": 0,
            "peers": len(clients), "online_peers": sum(1 for item in clients if str(item.get("id", "")) in traffic),
            "endpoints": len(traffic), "last_handshake_age_s": None,
            "peer_rx_bytes": rx, "peer_tx_bytes": tx, "interface_rx_bytes": rx, "interface_tx_bytes": tx,
            "rx_errors": 0, "tx_errors": 0, "rx_dropped": 0, "tx_dropped": 0, "unit": unit,
            "transport": str(values.get("protocol", "udp")).upper(), "security": "TLS / client certificate", "target": "",
            "settings": {"PKI": "EasyRSA", "Revocation": "CRL", "tls-crypt": "enabled"},
            "editable_settings": editable_protocol_settings(protocol, values),
        }
    if protocol in {"tuic", "trojan"}:
        unit = f"vps-control-{protocol}.service"; settings_file = TUIC_SETTINGS if protocol == "tuic" else TROJAN_SETTINGS
        try: values = json.loads(settings_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError): values = {}
        rx, tx = service_bytes(unit); active = run("systemctl", "is-active", unit) == "active"
        protocol_clients = [item for item in read_clients() if item.get("protocol") == protocol]
        is_tuic=protocol=="tuic"; return {"protocol":protocol,"interface":"QUIC/UDP" if is_tuic else "TCP/TLS","active":active,"service_active":active,"service_enabled":run("systemctl","is-enabled",unit)=="enabled","active_since":run("systemctl","show",unit,"--property=ActiveEnterTimestamp","--value"),"address":PUBLIC_IP_ENDPOINT or PUBLIC_ENDPOINT,"listen_port":int(values.get("port",8444 if is_tuic else 8445)),"mtu":0,"peers":len(protocol_clients),"online_peers":0,"endpoints":0,"last_handshake_age_s":None,"peer_rx_bytes":rx,"peer_tx_bytes":tx,"interface_rx_bytes":rx,"interface_tx_bytes":tx,"rx_errors":0,"tx_errors":0,"rx_dropped":0,"tx_dropped":0,"unit":unit,"transport":"QUIC / UDP" if is_tuic else "TCP / TLS","security":"TLS 1.3","target":"","settings":({"Версия":"TUIC v5","Congestion control":str(values.get("congestion_control","bbr")).upper(),"0-RTT":"выключен"} if is_tuic else {"TLS":"Pinned certificate","Протокол":"Trojan"}),"editable_settings":editable_protocol_settings(protocol,values)}
    if protocol == "hysteria2":
        unit = "vps-control-hysteria2.service"
        try:
            values = json.loads(HYSTERIA2_SETTINGS.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            values = {}
        traffic, online = hysteria2_stats()
        protocol_clients = [item for item in read_clients() if item.get("protocol") == protocol]
        rx = sum(int(traffic.get(str(item.get("id", "")), {}).get("rx", 0) or 0) for item in protocol_clients)
        tx = sum(int(traffic.get(str(item.get("id", "")), {}).get("tx", 0) or 0) for item in protocol_clients)
        active = run("systemctl", "is-active", unit) == "active"
        domain = str(values.get("domain", ""))
        return {
            "protocol": protocol, "interface": "QUIC/UDP", "active": active, "service_active": active,
            "service_enabled": run("systemctl", "is-enabled", unit) == "enabled",
            "active_since": run("systemctl", "show", unit, "--property=ActiveEnterTimestamp", "--value"),
            "address": domain or PUBLIC_IP_ENDPOINT or PUBLIC_ENDPOINT, "listen_port": int(values.get("port", 8443)), "mtu": 0,
            "peers": len(protocol_clients), "online_peers": sum(1 for item in protocol_clients if int(online.get(str(item.get("id", "")), 0) or 0) > 0),
            "endpoints": sum(int(value or 0) for value in online.values()), "last_handshake_age_s": None,
            "peer_rx_bytes": rx, "peer_tx_bytes": tx, "interface_rx_bytes": rx, "interface_tx_bytes": tx,
            "rx_errors": 0, "tx_errors": 0, "rx_dropped": 0, "tx_dropped": 0, "unit": unit,
            "transport": "QUIC / UDP", "security": "TLS 1.3", "target": domain,
            "settings": {"TLS": "ACME" if values.get("tls_mode") == "acme" else "Pinned certificate", "Домен": domain or "не требуется", "Obfuscation": "Salamander" if values.get("obfs_enabled") else "выключена"},
            "editable_settings": editable_protocol_settings(protocol, values),
        }
    if protocol in ("shadowsocks", "vless-reality-xhttp"):
        unit = "vps-control-shadowsocks.target" if protocol == "shadowsocks" else "vps-control-vless-reality-xhttp.service"
        protocol_clients = [item for item in read_clients() if item.get("protocol") == protocol]
        target = ""
        settings: dict[str, str | int | bool] = {}
        stats = []
        if protocol == "shadowsocks":
            config_values: dict = {}
            for config_path in sorted(SHADOWSOCKS_CONFIG_DIR.glob("*.json")):
                try:
                    config_values = json.loads(config_path.read_text(encoding="utf-8"))
                    break
                except (OSError, json.JSONDecodeError):
                    continue
            settings = {
                "Шифр": str(config_values.get("method", "chacha20-ietf-poly1305")),
                "Режим": str(config_values.get("mode", "tcp_and_udp")),
                "MTU UDP": int(config_values.get("mtu", 1200) or 1200),
                "Таймаут": f"{int(config_values.get('timeout', 300) or 300)} с",
                "TCP no-delay": bool(config_values.get("no_delay", True)),
            }
            editable_settings = editable_protocol_settings(protocol, config_values)
            for item in protocol_clients:
                rx, tx = service_bytes(f'vps-control-shadowsocks@{item.get("id", "")}.service')
                age, _, _ = stream_sample(f'ss:{item.get("id", "")}', rx, tx)
                connections = shadowsocks_connections(int(item.get("port", 0)))
                stats.append((rx, tx, age if connections else None, connections))
            active_clients = sum(
                1 for _, _, age, connections in stats
                if connections and age is not None and age < STREAM_ACTIVITY_WINDOW_S
            )
            listen_port = SHADOWSOCKS_PORT_START
        else:
            activity = recent_xray_activity()
            stats = [xray_user_stats(f'{item.get("id", "")}@312.net', activity.get(f'{item.get("id", "")}@312.net')) for item in protocol_clients]
            active_clients = sum(1 for _, _, age, _, _ in stats if age is not None and age < STREAM_ACTIVITY_WINDOW_S)
            try:
                reality = dict(line.split("=", 1) for line in VLESS_ENV.read_text(encoding="utf-8").splitlines() if "=" in line)
                listen_port = int(reality.get("PORT", "8443"))
                target = reality.get("TARGET", "")
                settings = {
                    "REALITY target": target,
                    "XHTTP path": reality.get("XHTTP_PATH", reality.get("PATH", "/")),
                    "SNI": target.rsplit(":", 1)[0] if ":" in target else target,
                    "CDN hostname": reality.get("CDN_DOMAIN", VLESS_CDN_DOMAIN) or "не настроен",
                    "CDN transport": f"TLS/{reality.get('CDN_TRANSPORT', 'websocket').upper()}" if reality.get("CDN_DOMAIN", VLESS_CDN_DOMAIN) else "отключён",
                    "TLS hostname": reality.get("TLS_DOMAIN", "") or "не настроен",
                    "TLS transport": reality.get("TLS_TRANSPORT", "xhttp").upper() if reality.get("TLS_ENABLED") == "yes" else "отключён",
                }
                config_data = json.loads(VLESS_CONFIG.read_text(encoding="utf-8"))
                direct_inbound = vless_reality_inbound(config_data)
                stream_values = direct_inbound["streamSettings"]
                cdn_inbound = next((item for item in config_data.get("inbounds", []) if item.get("tag") in {"vless-cdn", "vless-cdn-websocket", "vless-tls-websocket"}), None)
                transport = str(stream_values.get("network", "xhttp"))
                direct_profile = vless_stream_profile(direct_inbound)
                direct_server_names = stream_values.get("realitySettings", {}).get("serverNames", [])
                direct_server_name = str(next((value for value in direct_server_names if value), target.rsplit(":", 1)[0] if ":" in target else target))
                xhttp_values = dict(stream_values.get("xhttpSettings", {}))
                xhttp_values["transport"] = transport
                xhttp_values["transportPath"] = xhttp_values.get("path", "/") if transport == "xhttp" else "/" + str(stream_values.get("grpcSettings", {}).get("serviceName", "vless"))
                xhttp_values["sni"] = direct_server_name
                xhttp_values["loglevel"] = config_data.get("log", {}).get("loglevel", "warning")
                xhttp_values["xPaddingBytes"] = xhttp_values.get("extra", {}).get("xPaddingBytes", "100-1000")
                max_concurrency = xhttp_values.get("extra", {}).get("xmux", {}).get("maxConcurrency", "12")
                xhttp_values["xmuxConcurrency"] = int(str(max_concurrency).split("-", 1)[0])
                xhttp_values["cdnEnabled"] = cdn_inbound is not None and reality.get("CDN_ENABLED", "yes") == "yes"
                xhttp_values["cdnDomain"] = reality.get("CDN_DOMAIN", VLESS_CDN_DOMAIN)
                xhttp_values["cdnTransport"] = reality.get("CDN_TRANSPORT", "websocket")
                xhttp_values["cdnXhttpMode"] = reality.get("CDN_XHTTP_MODE", "auto")
                tls_inbound = next((item for item in config_data.get("inbounds", []) if item.get("tag") == "vless-tls"), None)
                tls_profile = vless_stream_profile(tls_inbound) if tls_inbound else {"transport": "xhttp", "path": "", "xhttp_mode": "auto"}
                cdn_profile = vless_stream_profile(cdn_inbound) if cdn_inbound else {"transport": "websocket", "path": "", "xhttp_mode": "auto"}
                xhttp_values["tlsEnabled"] = tls_inbound is not None and reality.get("TLS_ENABLED", "no") == "yes"
                xhttp_values["tlsDomain"] = reality.get("TLS_DOMAIN", "")
                xhttp_values["tlsTransport"] = reality.get("TLS_TRANSPORT", "xhttp")
                xhttp_values["tlsXhttpMode"] = reality.get("TLS_XHTTP_MODE", "auto")
                editable_settings = editable_protocol_settings(protocol, xhttp_values)
                cdn_enabled = cdn_inbound is not None and reality.get("CDN_ENABLED", "yes") == "yes"
                configured_cdn_domains = read_network_endpoint_settings().get("cdn_domains", [])
                cdn_domain_candidates = list(dict.fromkeys([
                    reality.get("CDN_DOMAIN", VLESS_CDN_DOMAIN),
                    *(configured_cdn_domains if isinstance(configured_cdn_domains, list) else []),
                ]))
                confirmed_cdn_domains = [
                    str(value).strip().lower() for value in cdn_domain_candidates
                    if value and network_endpoint_check("cdn", str(value))["ready"]
                ]
                tls_domain = reality.get("TLS_DOMAIN", "").strip().lower()
                confirmed_tls_domains = [tls_domain] if (tls_inbound and reality.get("TLS_ENABLED") == "yes"
                    and tls_domain and network_endpoint_check("tls_relay", tls_domain)["ready"]) else []
                available_tls_domains = [tls_domain] if (tls_inbound and reality.get("TLS_ENABLED") == "yes"
                    and tls_domain and network_endpoint_check("tls_relay", tls_domain).get("selectable")) else []
                available_cdn_domains = [str(value).strip().lower() for value in cdn_domain_candidates
                    if value and network_endpoint_check("cdn", str(value)).get("selectable")]
                routes = {
                    "direct": {
                        "enabled": True, "security": "REALITY", "transport": direct_profile["transport"],
                        "endpoint": f"{PUBLIC_IP_ENDPOINT or PUBLIC_ENDPOINT}:{listen_port}",
                        "server_name": direct_server_name,
                        "path": direct_profile["path"], "xhttp_mode": direct_profile["xhttp_mode"],
                    },
                    "tls": {"enabled": tls_inbound is not None and reality.get("TLS_ENABLED", "no") == "yes", "security": "TLS", "transport": tls_profile["transport"], "endpoint": f"{tls_domain}:443" if tls_inbound else "", "server_name": tls_domain if tls_inbound else "", "path": tls_profile["path"], "xhttp_mode": tls_profile["xhttp_mode"], "confirmed_domains": confirmed_tls_domains, "available_domains": available_tls_domains},
                    "cdn": {
                        "available_domains": available_cdn_domains,
                        "enabled": cdn_enabled, "security": "TLS",
                        "transport": cdn_profile["transport"],
                        "endpoint": f"{reality.get('CDN_DOMAIN', VLESS_CDN_DOMAIN)}:443" if cdn_enabled else "",
                        "server_name": reality.get("CDN_DOMAIN", VLESS_CDN_DOMAIN) if cdn_enabled else "",
                        "path": cdn_profile["path"],
                        "xhttp_mode": cdn_profile["xhttp_mode"],
                        "confirmed_domains": confirmed_cdn_domains,
                    },
                }
            except (OSError, ValueError, json.JSONDecodeError, KeyError, IndexError):
                listen_port = 8443
                editable_settings = editable_protocol_settings(protocol, {})
                routes = {}
        service_active = run("systemctl", "is-active", unit) == "active"
        return {
            "protocol": protocol, "interface": "systemd", "active": service_active,
            "service_active": service_active, "service_enabled": run("systemctl", "is-enabled", unit) == "enabled",
            "active_since": run("systemctl", "show", unit, "--property=ActiveEnterTimestamp", "--value"),
            "address": PUBLIC_ENDPOINT, "listen_port": listen_port, "mtu": 0,
            "peers": len(protocol_clients), "online_peers": active_clients, "endpoints": active_clients,
            "last_handshake_age_s": min((row[2] for row in stats if row[2] is not None), default=None),
            "peer_rx_bytes": sum(row[0] for row in stats),
            "peer_tx_bytes": sum(row[1] for row in stats),
            "interface_rx_bytes": sum(row[0] for row in stats), "interface_tx_bytes": sum(row[1] for row in stats), "rx_errors": 0, "tx_errors": 0,
            "rx_dropped": 0, "tx_dropped": 0,
            "unit": unit,
            "transport": "TCP + UDP" if protocol == "shadowsocks" else {"xhttp": "XHTTP over TCP", "raw": "RAW · TCP + UDP payload", "grpc": "gRPC over HTTP/2"}.get(locals().get("transport", "xhttp"), "XHTTP over TCP"),
            "security": "ChaCha20-IETF-Poly1305" if protocol == "shadowsocks" else "REALITY",
            "target": target,
            "routes": routes if protocol == "vless-reality-xhttp" else {},
            "settings": settings,
            "editable_settings": editable_settings,
        }
    command = "wg" if protocol == "wg" else "awg"
    interface = WG_INTERFACE if protocol == "wg" else AWG_INTERFACE
    unit = f"{'wg-quick' if protocol == 'wg' else 'awg-quick'}@{interface}.service"
    dump = run(command, "show", interface, "dump")
    rows = dump.splitlines()
    now = int(time.time())
    handshakes: list[int] = []
    peer_rx = peer_tx = 0
    endpoints = 0
    for row in rows[1:]:
        columns = row.split("\t")
        if len(columns) < 8:
            continue
        if columns[2]:
            endpoints += 1
        handshake = int(columns[4] or 0)
        if handshake:
            handshakes.append(now - handshake)
        peer_rx += int(columns[5] or 0)
        peer_tx += int(columns[6] or 0)

    stats_dir = Path("/sys/class/net") / interface / "statistics"
    def stat(name: str) -> int:
        try:
            return int((stats_dir / name).read_text().strip())
        except (OSError, ValueError):
            return 0

    address = ""
    mtu = 0
    try:
        link_data = json.loads(run("ip", "-j", "address", "show", "dev", interface) or "[]")
        if link_data:
            mtu = int(link_data[0].get("mtu", 0))
            ipv4 = next((item for item in link_data[0].get("addr_info", []) if item.get("family") == "inet"), None)
            if ipv4:
                address = f"{ipv4.get('local')}/{ipv4.get('prefixlen')}"
    except (json.JSONDecodeError, ValueError):
        pass

    listen_port = int(rows[0].split("\t")[2]) if rows and len(rows[0].split("\t")) >= 3 else 0
    history = protocol_history(protocol)
    interface_values = tunnel_interface_settings(WG_CONFIG if protocol == "wg" else AWG_CONFIG)
    settings_summary = {"MTU": mtu}
    if protocol == "awg":
        settings_summary.update({key: interface_values.get(key, str(AWG_PROFILE[key])) for key in AWG_PROFILE})
    return {
        "protocol": protocol,
        "interface": interface,
        "active": bool(dump),
        "service_active": run("systemctl", "is-active", unit) == "active",
        "service_enabled": run("systemctl", "is-enabled", unit) == "enabled",
        "active_since": run("systemctl", "show", unit, "--property=ActiveEnterTimestamp", "--value"),
        "address": address,
        "listen_port": listen_port,
        "mtu": mtu,
        "settings": settings_summary,
        "editable_settings": editable_protocol_settings(protocol, {"mtu": mtu, **interface_values}),
        "peers": len(rows) - 1 if rows else 0,
        "online_peers": sum(1 for age in handshakes if age < 180),
        "endpoints": endpoints,
        "last_handshake_age_s": min(handshakes) if handshakes else None,
        "peer_rx_bytes": peer_rx,
        "peer_tx_bytes": peer_tx,
        "interface_rx_bytes": stat("rx_bytes"),
        "interface_tx_bytes": stat("tx_bytes"),
        "rx_errors": stat("rx_errors"),
        "tx_errors": stat("tx_errors"),
        "rx_dropped": stat("rx_dropped"),
        "tx_dropped": stat("tx_dropped"),
        "resources": cached_resource_availability(protocol),
        "history": history,
        "diagnostics": cached_network_diagnostics(protocol),
      }


def schedule_protocol_diagnostics(protocol: str) -> bool:
    with protocol_diagnostic_pending_lock:
        if protocol in protocol_diagnostic_pending:
            return True
        protocol_diagnostic_pending.add(protocol)

    def diagnose() -> None:
        try:
            if protocol in ("wg", "awg"):
                network_diagnostics(protocol, protocol_history(protocol), force=True)
            else:
                direct_protocol_diagnostics(protocol, force=True)
        except Exception:
            cache = network_diagnostic_cache if protocol in ("wg", "awg") else direct_diagnostic_cache
            cache[protocol] = {
                "_cached_at": time.time(), "checked_at": datetime.now(timezone.utc).isoformat(),
                "status": "warning", "checks": [{"id": "diagnostic", "name": "Выполнение диагностики", "ok": False, "severity": "warning", "value": "Проверку не удалось завершить; повторим автоматически"}], "findings": [],
            }
        finally:
            with protocol_diagnostic_pending_lock:
                protocol_diagnostic_pending.discard(protocol)

    protocol_diagnostic_executor.submit(diagnose)
    return True


@app.get("/api/protocols/{protocol}/status", dependencies=[Depends(require_active_client_api)])
def protocol_status(protocol: Literal["wg", "awg", "shadowsocks", "vless-reality-xhttp", "hysteria2", "tuic", "trojan", "openvpn", "ikev2"], _: None = Depends(require_token)) -> dict:
    result = protocol_status_data(protocol)
    cache = network_diagnostic_cache if protocol in ("wg", "awg") else direct_diagnostic_cache
    cached = cache.get(protocol, {})
    age = time.time() - cached.get("_cached_at", 0)
    checking = schedule_protocol_diagnostics(protocol) if age >= 60 else protocol in protocol_diagnostic_pending
    diagnostics = {key: value for key, value in cached.items() if key != "_cached_at"}
    if not diagnostics:
        diagnostics = {"status": "pending", "checks": [], "findings": []}
    traffic = protocol_traffic.sample(protocol, result.get("interface_rx_bytes"), result.get("interface_tx_bytes"))
    result["diagnostics"] = diagnostics
    result["health"] = protocol_health(result, diagnostics, traffic, int(result.get("peers", 0)), stale=age > 180, checking=checking)
    return result


@app.post("/api/protocols/{protocol}/resources/check", dependencies=[Depends(require_active_client_api)])
def check_protocol_resources(
    protocol: Literal["wg", "awg", "shadowsocks", "vless-reality-xhttp", "hysteria2", "tuic", "trojan", "openvpn", "ikev2"],
    _: None = Depends(require_token),
) -> dict:
    return check_resource_availability(protocol)


@app.post("/api/protocols/{protocol}/diagnostics/check", dependencies=[Depends(require_active_client_api)])
def check_network_diagnostics(
    protocol: Literal["wg", "awg", "shadowsocks", "vless-reality-xhttp", "hysteria2", "tuic", "trojan", "openvpn", "ikev2"],
    _: None = Depends(require_token),
) -> dict:
    if protocol in ("wg", "awg"):
        return network_diagnostics(protocol, protocol_history(protocol), force=True)
    return direct_protocol_diagnostics(protocol, force=True)


@app.post("/api/protocols/{protocol}/restart", dependencies=[Depends(require_active_client_api), Depends(require_component_management)])
def restart_protocol(protocol: Literal["wg", "awg", "shadowsocks", "vless-reality-xhttp", "hysteria2", "tuic", "trojan", "openvpn", "ikev2"], _: None = Depends(require_token)) -> dict:
    if protocol == "shadowsocks":
        unit = "vps-control-shadowsocks.target"
        if run("systemctl", "show", unit, "--property=LoadState", "--value") != "loaded":
            raise HTTPException(status_code=409, detail="Shadowsocks protocol is not installed")
        for item in read_clients():
            if item.get("protocol") == protocol:
                run("systemctl", "restart", f'vps-control-shadowsocks@{item.get("id", "")}.service', timeout=20, check=True)
    else:
        unit = (
            f"wg-quick@{WG_INTERFACE}.service" if protocol == "wg"
            else f"awg-quick@{AWG_INTERFACE}.service" if protocol == "awg"
            else "vps-control-hysteria2.service" if protocol == "hysteria2"
            else "vps-control-tuic.service" if protocol == "tuic"
            else "vps-control-trojan.service" if protocol == "trojan"
            else "vps-control-openvpn.service" if protocol == "openvpn"
            else "vps-control-ikev2.service" if protocol == "ikev2"
            else "vps-control-vless-reality-xhttp.service"
        )
        if run("systemctl", "show", unit, "--property=LoadState", "--value") != "loaded":
            raise HTTPException(status_code=409, detail=f"{protocol} protocol is not installed")
        run("systemctl", "restart", unit, timeout=20, check=True)
    return {"protocol": protocol, "active": run("systemctl", "is-active", unit) == "active"}
