"""Public connection names shared by all subscription exporters."""
import xray_protocols


def connection_label(connection, index, variant="direct", direct_settings=None):
    label = _protocol_label(connection, index, variant, direct_settings)
    relay_name = connection.get("_relay_name")
    if relay_name and connection.get("settings", {}).get("relay_host_id"):
        label += f" · Relay: {relay_name}"
    return label


def _protocol_label(connection, index, variant, direct_settings):
    component = connection["component"]
    if component == 'transport-snell':
        return f"{index} · Snell v{connection.get('credential', {}).get('version', 6)} · TCP/UDP"
    protocols = {"transport-wg": "WireGuard · UDP", "transport-awg": "AmneziaWG · UDP",
                 "transport-shadowsocks": "Shadowsocks · TCP/UDP", "transport-hysteria2": "Hysteria2 · QUIC",
                 "transport-tuic": "TUIC · QUIC", "transport-snell": "Snell v6 · TCP/UDP"}
    if component != "transport-reality":
        return f"{index} · {protocols.get(component, component)}"
    credential = connection.get("credential", {})
    if variant == "direct":
        effective = dict(credential)
        if not credential.get("direct_tag") and direct_settings:
            effective.update(direct_settings())
        transport = effective.get("transport", "xhttp")
        security = "REALITY"
    else:
        transport = credential.get(f"{variant}_transport", "websocket" if variant == "cdn" else "xhttp")
        origin_relay = connection.get("settings", {}).get("relay_host_id") and connection.get("settings", {}).get("relay_cdn") is not True
        security = "TLS · CDN" if variant == "cdn" and not origin_relay else "TLS"
    transport = {"tcp": "TCP", "raw": "TCP", "websocket": "WebSocket", "grpc": "gRPC", "xhttp": "XHTTP", "httpupgrade": "HTTPUpgrade"}.get(transport, transport)
    name = {'vless': 'VLESS', 'vmess': 'VMess', 'trojan': 'Trojan'}[xray_protocols.protocol(credential)]
    return f"{index} · {name} · {transport} · {security}"
