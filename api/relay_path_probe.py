"""Independent, bounded origin TLS transfer and correlated UDP path checks."""
import base64
from contextlib import contextmanager
import hashlib
import http.client
import json
from pathlib import Path
import re
import socket
import ssl
import struct
import subprocess
import tempfile
import time
from types import SimpleNamespace

import relay_ingress
import relay_measurement
import relay_path_health
import relay_test_peer
from relay_test_cleanup import cleanup
from relay_test_runner import udp_measurement, stop_client


class CleanupPending(RuntimeError):
    pass


def exact(channel, size):
    result = bytearray()
    while len(result) < size:
        value = channel.recv(size - len(result))
        if not value:
            raise OSError('Incomplete SOCKS response')
        result.extend(value)
    return bytes(result)


@contextmanager
def endpoint(api, control, host, route, folder):
    address = host.get('client_address') or control.client(host).host
    if not route.get('auth'):
        yield lambda: socket.create_connection((address, route['listen_port']), timeout=8)
        return
    secret = relay_ingress.credential(control, route)
    with socket.socket() as reserve:
        reserve.bind(('127.0.0.1', 0)); port = reserve.getsockname()[1]
    node = {'name': 'path-test', 'type': 'http', 'server': address, 'port': route['listen_port'],
            'tls': True, 'fingerprint': host['certificate_sha256'], 'skip-cert-verify': False,
            'username': secret['username'], 'password': secret['password'], 'udp': False}
    config = folder / 'client.json'
    config.write_text(json.dumps({'mixed-port': port, 'bind-address': '127.0.0.1', 'allow-lan': False,
                                 'mode': 'rule', 'proxies': [node], 'rules': ['MATCH,path-test']}))
    config.chmod(0o600)
    process = subprocess.Popen([str(api.DATA_DIR / 'mihomo/bin/mihomo'), '-d', str(folder), '-f', str(config)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    def connect():
        channel = socket.create_connection(('127.0.0.1', port), timeout=8)
        try:
            channel.sendall(b'\x05\x01\x00')
            if exact(channel, 2) != b'\x05\x00': raise OSError('SOCKS authentication failed')
            channel.sendall(b'\x05\x01\x00\x01' + socket.inet_aton(control.origin) + struct.pack('!H', 443))
            head = exact(channel, 4)
            if head[1] or head[3] not in (1, 4): raise OSError('SOCKS connection failed')
            exact(channel, 4 if head[3] == 1 else 16); exact(channel, 2)
            return channel
        except BaseException:
            channel.close(); raise
    try:
        deadline = time.monotonic() + 5
        while True:
            try:
                with socket.create_connection(('127.0.0.1', port), timeout=.1): break
            except OSError:
                if process.poll() is not None or time.monotonic() >= deadline: raise
                time.sleep(.05)
        yield connect
    finally:
        stop_client(process)


def fetch(api, connect, path, pin=None):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    # Trust is an exact certificate pin learned on the local origin socket,
    # checked before sending credentials, rather than a public PKI assumption.
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    received = bytearray()
    with connect() as raw, context.wrap_socket(raw, server_hostname=api.PUBLIC_DOMAIN or None) as channel:
        digest = hashlib.sha256(channel.getpeercert(binary_form=True)).digest()
        if pin is not None and digest != pin: raise ValueError('Origin certificate changed')
        token = base64.b64encode((api.ADMIN_USER + ':' + api.ADMIN_PASSWORD).encode()).decode()
        connection = http.client.HTTPConnection(api.PUBLIC_DOMAIN or api.PUBLIC_IPV4)
        connection.sock = channel
        channel.settimeout(8)
        connection.request('GET', path, headers={'Host': api.PUBLIC_DOMAIN or api.PUBLIC_IPV4,
                           'Authorization': 'Basic ' + token, 'Accept-Encoding': 'identity', 'Connection': 'close'})
        response = connection.getresponse()
        if response.status != 200: raise ValueError('Origin HTTP response unavailable')
        try:
            deadline = time.monotonic() + 12
            while len(received) <= 524288:
                if time.monotonic() > deadline: raise TimeoutError()
                data = response.read1(min(8192, 524289 - len(received)))
                if not data: return bytes(received), digest
                received.extend(data)
            raise ValueError('Origin response exceeds diagnostic limit')
        except TimeoutError as exc:
            exc.received_bytes = len(received)
            raise


def baseline(api):
    local = lambda: socket.create_connection(('127.0.0.1', 443), timeout=8)
    html, pin = fetch(api, local, '/')
    for path in re.findall(r'<script[^>]+src="(/_next/static/[^"?]+\.js)(?:\?[^\"]*)?"', html.decode(errors='replace'))[:8]:
        body, observed = fetch(api, local, path, pin)
        if observed == pin and 65536 <= len(body) <= 262144:
            return path, pin, body
    raise ValueError('Не найден контрольный файл приложения размером 64–256 КБ')


def sample(api, control, host, route, reference):
    import uuid
    folder = api.DATA_DIR / 'relay-tests' / uuid.uuid4().hex
    relay_test_peer.schedule_cleanup(api, folder)
    result = {'state': 'unknown', 'reason': 'path_unavailable'}
    measurement = None
    try:
        with tempfile.TemporaryDirectory(prefix='relay-path-') as name:
            try:
                with endpoint(api, control, host, route, Path(name)) as connect:
                    body, _ = fetch(api, connect, reference[0], reference[1])
                    result = {'state': 'ready' if body == reference[2] else 'unknown',
                              'reason': 'origin_verified' if body == reference[2] else 'content_mismatch',
                              'verified_bytes': len(body)}
            except TimeoutError as exc:
                result = {'state': 'failed', 'reason': 'timeout', 'received_bytes': getattr(exc, 'received_bytes', 0)}
            measurement = relay_measurement.Measurement(api, route, host, folder)
            with measurement:
                result['measurement'] = measurement.result(udp_measurement(measurement.settings()))
    finally:
        cleaned = cleanup(folder / 'cleanup.json')
        if not cleaned or measurement is not None and measurement.cleanup_pending:
            raise CleanupPending('Очистка диагностических ресурсов не подтверждена; проверьте журнал операции')
    address = host.get('client_address') or control.client(host).host
    relay_path_health.observe(control, host, SimpleNamespace(address=address, transport='tcp', client={'type': 'http'}), result)
    return result


def perform(api, payload):
    control = api.relay_control()
    control.require_clear()
    registry = control.checked(payload['expected_revision'])
    host = control.host(registry, payload['host_id'])
    if host.get('enabled', True) is False: raise ValueError('Relay отключён')
    def route_for(selected):
        routes = [r for r in registry['routes'] if r['host_id'] == selected['id'] and r['transport'] == 'tcp'
                  and r['target_ip'] == control.origin and r['target_port'] == 443]
        if not routes: raise ValueError('Для независимой проверки нужен существующий TCP-маршрут Relay → HTTPS этого VPS')
        route = max(routes, key=lambda row: bool(row.get('auth')))
        remote = api.relay_manager.route_snapshot(control.client(selected).request('GET', '/v1/routes'))
        if not any(r['id'] == route['id'] and r['state'] == 'listening' and api.relay_manager.same_route(r, route) for r in remote['items']):
            raise ValueError('TCP-маршрут Relay не подтверждён')
        return route
    route = route_for(host)
    reference = baseline(api)
    # One independent working Relay is required to distinguish a common origin
    # outage from address-specific impairment. No route is created or changed.
    for other in registry['hosts']:
        if other['id'] == host['id'] or other.get('enabled', True) is False: continue
        try:
            result = sample(api, control, other, route_for(other), reference)
            if result['state'] == 'ready' and result.get('measurement', {}).get('state') == 'ready': break
        except (OSError, ValueError, api.relay_manager.AgentAPIError, subprocess.SubprocessError): continue
    started = time.monotonic()
    sample(api, control, host, route, reference)
    time.sleep(max(0, 31 - (time.monotonic() - started)))
    sample(api, control, host, route, reference)
