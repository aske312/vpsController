"""Private Agent package cache and registered-node delivery; no GitHub tokens on nodes."""
import asyncio
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import time

from application_operation import atomic_json

KEY = Path('/etc/vps-control/agent-release-key')
KNOWN_HOSTS = Path('/etc/vps-control/agent-release-known-hosts')
REPOSITORY = 'git@github.com:aske312/agent-relay.git'
_lock = threading.Lock()


def credential(token):
    secret = hashlib.sha256(token.encode()).digest()
    return hmac.new(secret, b'agent-update-delivery-v1', hashlib.sha256).hexdigest()


def authenticate(api, identity, authorization):
    if not isinstance(identity, str) or not re.fullmatch(r'[0-9a-f]{32}', identity):
        return False
    if not isinstance(authorization, str) or not re.fullmatch(r'Bearer [0-9a-f]{64}', authorization):
        return False
    for host in api.relay_control().read()['hosts']:
        if host['id'] == identity and host.get('enabled', True):
            return hmac.compare_digest(credential(host['token']), authorization[7:])
    return False


def location(api, selected):
    if selected not in ('stable', 'test'):
        raise ValueError('Unknown Agent channel')
    return api.DATA_DIR/'relay'/'releases'/selected


def cached(api, selected='stable'):
    try:
        envelope = json.loads((location(api, selected)/'metadata.json').read_bytes())
        return signed_metadata(envelope, selected)
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        return None


def latest(api, selected='stable'):
    value = cached(api, selected)
    return {key: value[key] for key in ('version', 'digest')} if value else None


def git(repository, *args, data=None):
    command = ['git', '-C', str(repository), '-c',
        'core.sshCommand=ssh -F /dev/null -i '+str(KEY)+' -o IdentityAgent=none -o IdentitiesOnly=yes -o BatchMode=yes '
        '-o StrictHostKeyChecking=yes -o UserKnownHostsFile='+str(KNOWN_HOSTS), *args]
    return subprocess.run(command, input=data, check=True, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, timeout=30).stdout


def git_file(repository, reference, name, maximum):
    path = reference+':'+name
    size = int(git(repository, 'cat-file', '-s', path))
    if not 0 < size <= maximum:
        raise ValueError('Private release exceeds size limit')
    return git(repository, 'show', path)


def refresh(api):
    if not KEY.is_file() or not KNOWN_HOSTS.is_file():
        return False
    with _lock:
        repository = api.DATA_DIR/'relay'/'release-source.git'
        if not repository.exists():
            repository.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            subprocess.run(['git', 'init', '--bare', str(repository)], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        success = False
        for selected in ('stable', 'test'):
            try:
                reference = 'refs/agent-updates/'+selected
                git(repository, 'fetch', '--depth=1', '--no-tags', REPOSITORY,
                    '+refs/notes/agent-updates-'+selected+':'+reference)
                raw = git_file(repository, reference, 'metadata.json', 16384)
                value = signed_metadata(json.loads(raw), selected)
                previous = cached(api, selected)
                if previous and release_order(value['release_version']) < release_order(previous['release_version']):
                    raise ValueError('Private release would downgrade cached version')
                data = git_file(repository, reference, 'relay-agent.tar.gz', 5*1024*1024)
                if 'sha256:'+hashlib.sha256(data).hexdigest() != value['digest']:
                    raise ValueError('Private package checksum mismatch')
                directory = location(api, selected)
                directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                target = directory/(value['digest'][7:]+'.tar.gz')
                with tempfile.NamedTemporaryFile(dir=directory, delete=False) as stream:
                    temporary = Path(stream.name)
                    stream.write(data)
                try:
                    os.replace(temporary, target)
                finally:
                    temporary.unlink(missing_ok=True)
                atomic_json(directory/'metadata.json', json.loads(raw))
                success = True
            except Exception:
                # Keep the last signed package available during upstream outages.
                continue
        return success


def source(api, host):
    domain = api.PUBLIC_DOMAIN
    if not isinstance(domain, str) or not re.fullmatch(r'[a-zA-Z0-9](?:[a-zA-Z0-9.-]{0,251}[a-zA-Z0-9])?', domain):
        raise ValueError('Private Agent updates require the panel HTTPS domain')
    return {'url': 'https://'+domain+'/relay-agent/releases', 'host_id': host['id'],
            'credential': credential(host['token'])}


def configure(api, host, client):
    result = client.request('PUT', '/v1/update-source', source(api, host))
    if result != {'configured': True}:
        raise ValueError('Agent update source was not confirmed')


def reconcile(api):
    # An explicit controller loop handles migration; reading a view has no side effects.
    for host in api.relay_control().read()['hosts']:
        if not host.get('enabled', True):
            continue
        try:
            client = api.relay_control().client(host)
            status = client.request('GET', '/v1/status')
            selected = status.get('updates', {}).get('channel', 'stable')
            if 'panel-update-source-v1' in status.get('capabilities', []) and cached(api, selected):
                configure(api, host, client)
        except Exception:
            continue


async def monitor(api):
    while True:
        try:
            await asyncio.to_thread(refresh, api)
            await asyncio.to_thread(reconcile, api)
        except Exception:
            api.logger.warning('Private Agent update delivery is temporarily unavailable')
        await asyncio.sleep(300)


PUBLIC_KEY = b'''-----BEGIN PUBLIC KEY-----
MCowBQYDK2VwAyEAlR/19SHEhS8oCLvdw8lc6NAKt5rRCwALLbOR5RixSBI=
-----END PUBLIC KEY-----
'''


def signed_metadata(envelope, selected):
    import base64
    if not isinstance(envelope, dict) or set(envelope) != {'metadata', 'signature'}:
        raise ValueError('Invalid signed release')
    raw = base64.b64decode(envelope['metadata'], validate=True)
    signature = base64.b64decode(envelope['signature'], validate=True)
    if not 0 < len(raw) <= 4096 or len(signature) != 64:
        raise ValueError('Invalid release signature')
    with tempfile.TemporaryDirectory(prefix='relay-signature-') as name:
        directory = Path(name)
        for filename, data in [('key.pem', PUBLIC_KEY), ('metadata', raw), ('signature', signature)]:
            (directory/filename).write_bytes(data)
        subprocess.run(['openssl', 'pkeyutl', '-verify', '-pubin', '-rawin',
                        '-inkey', str(directory/'key.pem'), '-in', str(directory/'metadata'),
                        '-sigfile', str(directory/'signature')], check=True, timeout=5,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    value = json.loads(raw)
    base = value.get('version', '')
    if not isinstance(base, str) or not re.fullmatch(r'\d{1,6}\.\d{1,6}\.\d{1,6}', base):
        raise ValueError('Invalid signed version')
    pattern = re.escape('v'+base)+(r'-rc\.[1-9]\d*' if selected == 'test' else '')
    if (value.get('channel') != ('test' if selected == 'test' else 'production')
            or not re.fullmatch(pattern, value.get('release_version', ''))
            or not re.fullmatch(r'sha256:[0-9a-f]{64}', value.get('digest', ''))):
        raise ValueError('Signed release channel mismatch')
    return value

def release_order(value):
    match = re.fullmatch(r'v?(\d+)\.(\d+)\.(\d+)(?:-rc\.([1-9]\d*))?', value)
    if not match:
        raise ValueError('Invalid release version')
    return (*map(int, match.group(1, 2, 3)), 0 if match[4] else 1, int(match[4] or 0))
