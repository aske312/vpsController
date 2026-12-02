"""Protocol-owned Relay sockets and client endpoint mapping; no credential changes."""
from collections import defaultdict
import copy
import json
import re
from urllib.parse import urlsplit, urlunsplit

import yaml
import relay_cdn
from relay_addresses import normalize_address, normalize_addresses, authority


UDP_COMPONENTS = {'transport-wg', 'transport-awg', 'transport-hysteria2', 'transport-tuic'}
COMPONENTS = UDP_COMPONENTS | {'transport-shadowsocks', 'transport-reality', 'transport-snell'}


def profile_summaries(profiles, hosts, origin):
    """Public channel references only; never return credentials or settings."""
    result = []
    for profile in profiles:
        channels = []
        for connection in profile.get('connections', []):
            if connection.get('component') not in COMPONENTS:
                continue
            settings = connection.get('settings', {})
            selected = settings.get('relay_host_id', '')
            transports = ('tcp', 'udp') if connection['component'] == 'transport-shadowsocks' else (
                'tcp' if connection['component'] in {'transport-reality', 'transport-snell'} else 'udp',)
            try:
                groups = connection_groups(connection)
                targets = {transport: {port for group in groups for kind, port in group if kind == transport}
                           for transport in transports}
            except (KeyError, ValueError, TypeError):
                # Old/incomplete snapshots still count as configured channels.
                targets = {kind: set() for kind in transports}
            host = next((item for item in hosts if item['id'] == selected), {})
            for transport, ports in targets.items():
                routes = [route['id'] for route in host.get('routes', [])
                          if route['transport'] == transport and route['target_port'] in ports
                          and (route.get('cdn_domain') == settings.get('cdn_domain') if relay_cdn.before(settings)
                               else not route.get('cdn_domain') and route['target_ip'] == origin)]
                if relay_cdn.before(settings):
                    protected = [route['id'] for route in host.get('routes', []) if route['id'] in routes and route.get('auth')]
                    if protected: routes = protected
                channels.append({'id': f"mihomo:{profile['id']}:{connection['id']}",
                                 'label': str(connection.get('name') or connection['id']),
                                 'transport': transport, 'host_id': selected, 'route_ids': routes})
        if channels:
            result.append({'id': str(profile['id']), 'name': str(profile.get('name') or profile['id']), 'channels': channels})
    return result


def host_id(settings):
    value = settings.get('relay_host_id', '')
    if not isinstance(value, str) or value and not re.fullmatch(r'[0-9a-f]{32}', value):
        raise ValueError('Некорректный Relay узел подключения')
    if value and settings.get('relay_address'):normalize_address(settings['relay_address'])
    return value


def selected_endpoint(control, settings, transport, port, **kwargs):
    if settings.get('relay_cdn') is True:
        if settings.get('route_mode') != 'cdn' or transport != 'tcp' or port != 443:
            raise ValueError('CDN через Relay требует Xray CDN на HTTPS 443')
        domain = normalize_address(settings.get('cdn_domain', ''))
        normalize_addresses({'domains': [domain]}, None)
        if relay_cdn.before(settings):
            return control.cdn_endpoint(host_id(settings), domain, address=settings.get('relay_address') or None)
        # Both rules must exist; their ingress ports belong to Cloudflare Origin
        # Rules and must never replace the public CDN port in a client export.
        control.endpoint(host_id(settings), 'tcp', 443)
        control.endpoint(host_id(settings), 'tcp', 80)
        return domain, 443
    if settings.get('relay_address'):kwargs['address'] = normalize_address(settings['relay_address'])
    if settings.get('relay_transport') == 'tcp':
        if transport != 'tcp':
            raise ValueError('Выбран TCP-транспорт Relay для UDP-подключения')
        kwargs['authenticated'] = True
    return control.endpoint(host_id(settings), transport, port, **kwargs)


def consumer_state(control, settings, fallback, *, registry=None):
    """Overlay missing saved Relay bindings without modifying consumer settings."""
    selected = host_id(settings)
    if not selected:
        return fallback
    try:
        snapshot = control.read() if registry is None else registry
        host = next((host for host in snapshot['hosts'] if host['id'] == selected), None)
        pending_host = snapshot.get('activation_pending')
        if control is not None and getattr(control, 'pending', None) is not None and control.pending.exists():
            intent = json.loads(control.pending.read_text())
            if intent.get('action') == 'activation':pending_host = intent.get('host_id')
    except (OSError, ValueError, KeyError, TypeError):
        return {'state': 'unknown', 'reason': 'Реестр Relay недоступен', 'addresses': [], 'bindings': []}
    if host is None:
        return {'state': 'stale', 'reason': 'Требует внимания: Relay отключён; обновите конфигурацию подключения', 'addresses': [], 'bindings': []}
    if host.get('enabled', True) is False:
        if pending_host == selected:
            return {**fallback, 'state': 'unknown', 'reason': 'Переключение Relay ещё не подтверждено. Привязка сохранена.'}
        return {**fallback, 'state': 'disabled', 'reason': 'Relay отключён. Маршруты сохранены, передача недоступна.'}
    return fallback


def connection_groups(connection, direct_settings=None):
    component = connection['component']
    if component not in COMPONENTS:
        raise ValueError('Протокол не поддерживает Relay Agent API v1')
    credential = connection.get('credential', {})
    if connection.get('settings', {}).get('relay_cdn') is True and component != 'transport-reality':
        raise ValueError('CDN через Relay поддерживает только компонент Xray')
    if component == 'transport-reality':
        mode = connection.get('settings', {}).get('route_mode') or credential.get('route_mode') or 'both'
        groups = []
        if mode in ('direct', 'both'):
            effective = credential if credential.get('direct_tag') else {**credential, **(direct_settings() if direct_settings else {})}
            groups.append([('tcp', int(effective['port']))])
        if mode in ('cdn', 'both') and credential.get('cdn_enabled') or mode == 'tls':
            groups.append([('tcp', 443)])
        if connection.get('settings', {}).get('relay_cdn') is True:
            if mode != 'cdn' or not credential.get('cdn_enabled'):
                raise ValueError('CDN через Relay требует отдельного CDN-подключения')
            if relay_cdn.after(connection.get('settings', {})):
                groups.append([('tcp', 80)])
        return groups
    port = int(credential['port'])
    if component == 'transport-snell':
        return [[('tcp', port)]]
    return [[('tcp', port), ('udp', port)]] if component == 'transport-shadowsocks' else [[('udp', port)]]


def prepare_mihomo(control, connections, identity, direct_settings=None, previous=()):
    by_host = defaultdict(list)
    acme_hosts = set()
    saved = {item['id']: item for item in previous}
    for connection in connections:
        selected = host_id(connection.get('settings', {}))
        if selected:
            old = saved.get(connection.get('id'), {})
            if (host_id(old.get('settings', {})) != selected
                    or old.get('settings', {}).get('relay_address', '') != connection.get('settings', {}).get('relay_address', '')):
                control.validate_client_address(selected, connection.get('settings', {}).get('relay_address'))
            groups = connection_groups(connection, direct_settings)
            host = control.host(control.read(), selected)
            if host.get('enabled', True) is False:
                if (old.get('component') != connection['component']
                        or host_id(old.get('settings', {})) != selected
                        or connection_groups(old, direct_settings) != groups
                        or any(old.get('settings', {}).get(key, default) != connection.get('settings', {}).get(key, default)
                               for key, default in (('relay_address', ''), ('relay_cdn', False),
                                                    ('relay_cdn_mode', 'after_cdn'), ('cdn_domain', ''), ('relay_transport', 'auto')))):
                    raise ValueError('Relay отключён; новые привязки к нему недоступны')
                # Existing profile settings stay intact; do not republish a listener.
                continue
            if connection.get('settings', {}).get('relay_transport') == 'tcp':
                control.ensure_tcp(selected, groups, identity)
                continue
            if relay_cdn.before(connection.get('settings', {})):
                control.ensure_cdn(selected, connection['settings']['cdn_domain'], identity)
                continue
            if not connection.get('settings', {}).get('relay_cdn') and any(port == 80 for group in groups for _, port in group):
                raise ValueError('HTTP 80 разрешён только для ACME CDN через Relay')
            if relay_cdn.after(connection.get('settings', {})):
                acme_hosts.add(selected)
            if old.get('component') == connection['component'] and not relay_cdn.before(old.get('settings', {})) and host_id(old.get('settings', {})) == selected and connection_groups(old, direct_settings) == groups:
                for group in groups:
                    for transport, port in group:
                        control.endpoint(selected, transport, port, paired=len(group) > 1)
                continue
            by_host[selected].extend(groups)
    for selected, groups in by_host.items():
        control.ensure(selected, groups, identity, **({'allow_acme': True} if selected in acme_hosts else {}))


def redirect_nodes(control, connection, nodes, endpoints=()):
    selected = host_id(connection.get('settings', {}))
    if not selected:
        return
    component = connection['component']
    transport = 'udp' if component in UDP_COMPONENTS else 'tcp'
    paired = component == 'transport-shadowsocks'
    for node in nodes:
        if 'server' in node:
            key = 'server_port' if 'server_port' in node else 'port'
            original = node['server']
            address, port = selected_endpoint(control, connection.get('settings', {}), transport, int(node[key]), paired=paired)
            if isinstance(node.get('tls'), dict) and node['tls'].get('enabled'):
                node['tls'].setdefault('server_name', original)
            elif node.get('tls') is True:
                node.setdefault('servername', original)
            node['server'], node[key] = address, port
        elif node.get('protocol') in ('vless', 'vmess', 'shadowsocks', 'trojan'):
            entries = node.get('settings', {}).get('vnext' if node['protocol'] in {'vless', 'vmess'} else 'servers', [])
            for entry in entries:
                entry['address'], entry['port'] = selected_endpoint(control, connection.get('settings', {}), transport, int(entry['port']), paired=paired)
    for node in endpoints:
        for peer in node.get('peers', []):
            peer['address'], peer['port'] = selected_endpoint(control, connection.get('settings', {}), 'udp', int(peer['port']))


def redirect_mihomo_lines(control, component, settings, lines):
    if not host_id(settings):
        return lines
    # Only top-level socket fields in this one producer's rendered proxy.
    port = next((int(line.split(':', 1)[1]) for line in lines if line.startswith('    port: ')), None)
    if port is None:
        raise ValueError('Порт подключения не определён')
    address, external = selected_endpoint(control, settings, 'udp' if component in UDP_COMPONENTS else 'tcp', port, paired=component == 'transport-shadowsocks')
    return [f'    server: {json.dumps(address)}' if line.startswith('    server: ') else f'    port: {external}' if line.startswith('    port: ') else line for line in lines]


def direct_groups(protocol, settings, result):
    if protocol == 'ikev2':
        raise ValueError('IKEv2 требует стандартные UDP 500/4500; диапазон Relay Agent v1 несовместим')
    profiles = result.get('profiles', [])
    texts = [item['config'] for item in profiles if not (protocol == 'vless-reality-xhttp' and item.get('id') == 'cdn')] if profiles else [result['config']]
    groups = []
    for text in texts:
        if protocol in ('wg', 'awg'):
            match = re.search(r'(?m)^Endpoint\s*=\s*(?:\[[^\]]+\]|[^\s:]+):(\d+)', text)
            if not match:
                raise ValueError('Не найден endpoint WG/AWG')
            groups.append([('udp', int(match[1]))])
        elif protocol == 'openvpn':
            match = re.search(r'(?m)^remote\s+\S+\s+(\d+)', text)
            if not match:
                raise ValueError('Не найден endpoint OpenVPN')
            groups.append([('tcp' if re.search(r'(?m)^proto\s+tcp', text) else 'udp', int(match[1]))])
        elif protocol in ('vless-reality-xhttp', 'shadowsocks'):
            if protocol == 'vless-reality-xhttp' and text.lstrip().startswith('{'):
                for node in json.loads(text).get('outbounds', []):
                    entries = node.get('settings', {}).get('vnext' if node.get('protocol') in {'vless', 'vmess'} else 'servers', [])
                    for entry in entries:
                        groups.append([('tcp', int(entry['port']))])
                continue
            for line in text.strip().splitlines():
                port = urlsplit(line).port
                if port is None:
                    raise ValueError('Не найден порт URI подключения')
                groups.append([('tcp', port), ('udp', port)] if protocol == 'shadowsocks' and settings.get('shadowsocks_mode', 'tcp_and_udp') == 'tcp_and_udp' else [('tcp', port)])
        else:
            value = yaml.safe_load(text)
            nodes = value.get('proxies', value.get('outbounds', []))
            groups.extend([('udp' if protocol in ('hysteria2', 'tuic') else 'tcp', int(node.get('server_port', node.get('port'))))] for node in nodes if 'server' in node)
    if not groups and not any(item.get('id') == 'cdn' for item in profiles):
        raise ValueError('Не удалось определить listener протокола')
    return groups


def direct_cdn_settings(settings, profile):
    """Use the protocol writer's final endpoint, including its default domain."""
    text = profile['config']
    if text.lstrip().startswith('{'):
        outbound = json.loads(text)['outbounds'][0]
        entries = outbound['settings']['servers' if outbound['protocol'] == 'trojan' else 'vnext']
        domain = entries[0]['address']
    else:
        domain = urlsplit(text.strip()).hostname
    return {**settings, 'relay_cdn': True, 'relay_cdn_mode': 'before_cdn', 'route_mode': 'cdn', 'cdn_domain': relay_cdn.domain(domain)}


def direct_result(control, protocol, settings, result):
    selected = host_id(settings)
    if not selected:
        return result
    if relay_cdn.before(settings) and control.cdn_route(selected, settings['cdn_domain']).get('auth'):
        raise ValueError('Защищённый TCP Relay доступен через подписку Mihomo')
    from relay_private_transport import active
    if active(control, selected):
        raise ValueError('Защищённый Relay доступен через подписку Mihomo; отдельный формат не поддерживает внешний транспорт')
    result = copy.deepcopy(result)
    def rewrite(text, settings=settings):
        if protocol in ('wg', 'awg'):
            def peer(match):
                address, port = selected_endpoint(control, settings, 'udp', int(match[2]))
                return match[1]+authority(address, port)
            return re.sub(r'(?m)^(Endpoint\s*=\s*)[^\s:]+:(\d+)', peer, text)
        if protocol == 'openvpn':
            transport = 'tcp' if re.search(r'(?m)^proto\s+tcp', text) else 'udp'
            def remote(match):
                address, port = selected_endpoint(control, settings, transport, int(match[1]))
                return f'remote {address} {port}'
            return re.sub(r'(?m)^remote\s+\S+\s+(\d+)', remote, text)
        if protocol in ('vless-reality-xhttp', 'shadowsocks'):
            if protocol == 'vless-reality-xhttp' and text.lstrip().startswith('{'):
                value = json.loads(text)
                redirect_nodes(control, {'component':'transport-reality', 'settings':settings}, value.get('outbounds', []))
                return json.dumps(value, ensure_ascii=False, indent=2)
            lines = []
            for line in text.strip().splitlines():
                uri = urlsplit(line)
                address, port = selected_endpoint(control, settings, 'tcp', uri.port, paired=protocol == 'shadowsocks' and settings.get('shadowsocks_mode', 'tcp_and_udp') == 'tcp_and_udp')
                user = uri.netloc.rsplit('@', 1)[0]+'@' if '@' in uri.netloc else ''
                lines.append(urlunsplit((uri.scheme, user+authority(address, port), uri.path, uri.query, uri.fragment)))
            return '\n'.join(lines)
        value = yaml.safe_load(text)
        component = {'hysteria2': 'transport-hysteria2', 'tuic': 'transport-tuic', 'trojan': 'transport-reality'}[protocol]
        redirect_nodes(control, {'component': component, 'settings': settings}, [node for node in value.get('proxies', value.get('outbounds', [])) if 'server' in node])
        try:
            json.loads(text)
            return json.dumps(value, ensure_ascii=False, indent=2)
        except ValueError:
            return yaml.safe_dump(value, allow_unicode=True, sort_keys=False)
    if result.get('profiles'):
        for profile in result['profiles']:
            effective = direct_cdn_settings(settings, profile) if protocol == 'vless-reality-xhttp' and profile.get('id') == 'cdn' else settings
            profile['config'] = rewrite(profile['config'], effective)
        if protocol == 'vless-reality-xhttp' and settings.get('xray_protocol', 'vless') != 'vless':
            configs = [json.loads(profile['config']) for profile in result['profiles']]
            result['config'] = json.dumps(configs if len(configs)>1 else configs[0], ensure_ascii=False, indent=2)
        else:
            result['config'] = '\n'.join(profile['config'] for profile in result['profiles'])
    else:
        result['config'] = rewrite(result['config'])
    return result
