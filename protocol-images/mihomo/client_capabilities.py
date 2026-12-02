"""Mihomo YAML capabilities shared with the profile editor."""
import json
import re
from pathlib import Path

CAPABILITIES = json.loads(Path(__file__).with_name("client-capabilities.json").read_text(encoding="utf-8"))
FEATURES = {key for caps in CAPABILITIES.values() for key in caps["features"]}
RULES = set(CAPABILITIES["mihomo"]["rules"])


def snell_v6_supported(core_version):
    return snell_supported(core_version, 6)


def snell_supported(core_version, snell_version):
    version = re.fullmatch(r'v?(\d+)\.(\d+)\.(\d+)(?:[+.-][0-9A-Za-z.-]+)?', core_version or '')
    minimum = {'4': (1, 19, 26), '6': (1, 19, 34)}.get(str(snell_version))
    return minimum is not None and version is not None and tuple(map(int, version.groups())) >= minimum


def device_capabilities(os=None):
    caps = {key: list(value) if isinstance(value, list) else value for key, value in CAPABILITIES["mihomo"].items()}
    if os is not None and os != "windows":
        caps["rules"] = [key for key in caps["rules"] if key != "windows_geolocation"]
    if os is not None and os not in {"windows", "macos", "linux"}:
        caps["rules"] = [key for key in caps["rules"] if key not in {"direct_games_enabled", "direct_p2p_enabled"}]
    return caps


def compatible_routing(routing, os=None):
    result = dict(routing)
    caps = device_capabilities(os)
    for key in FEATURES | RULES:
        if key in result and key not in caps["features"] + caps["rules"]:
            result[key] = False
    if "strategy" in result and result.get("strategy", "") not in caps["strategies"]:
        result["strategy"] = next(iter(caps["strategies"]), "")
    return result


def connection_supported(connection, direct_settings=None):
    caps = device_capabilities()
    if connection.get("component") not in caps["components"]:
        return False
    if connection.get("component") != "transport-reality":
        return True
    credential = connection.get("credential", {})
    settings = connection.get("settings", {})
    protocol = settings.get("xray_protocol") or credential.get("xray_protocol") or "vless"
    transports = caps.get("protocol_transports", {}).get(protocol, caps["transports"])
    mode = settings.get("route_mode") or credential.get("route_mode") or "both"
    variants = ["tls"] if mode == "tls" else ["cdn"] if mode == "cdn" else ["direct", "cdn"] if mode == "both" and (settings.get("cdn_enabled") or credential.get("cdn_enabled")) else ["direct"]
    for variant in variants:
        if variant == "direct":
            kind = settings.get("transport") or credential.get("transport")
            if not credential.get("direct_tag") and direct_settings and not settings.get("transport"):
                kind = direct_settings().get("transport", kind)
            kind = kind or "xhttp"
        else:
            kind = settings.get(f"{variant}_transport") or credential.get(f"{variant}_transport") or ("websocket" if variant == "cdn" else "xhttp")
        if kind not in transports:
            return False
    return True


def compatible_connections(connections, direct_settings=None):
    unsupported = {row.get('id') for row in connections if not connection_supported(row, direct_settings)}
    return [row for row in connections if row.get('id') not in unsupported
            and row.get('settings', {}).get('carrier_connection_id') not in unsupported]
