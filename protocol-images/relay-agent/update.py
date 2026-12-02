#!/usr/bin/env python3
"""Daily installation of CI-published Agent releases; never execute branch HEAD."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile
import time
import stat
import urllib.request
from datetime import datetime, timezone

ROOT = Path('/etc/vps-control-relay-agent')
STATE = Path('/var/lib/vps-control-relay-agent')
RELEASE = 'https://api.github.com/repos/aske312/vpsController/releases/tags/agent-latest'
ASSET_PREFIX = 'https://github.com/aske312/vpsController/releases/download/agent-latest/'
FILES = {'agent.py', 'addresses.py', 'credentials.py', 'manifest.json', 'install.sh', 'uninstall.sh', 'update.py'}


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


def validate_source(value):
    from urllib.parse import urlsplit
    if not isinstance(value, dict) or set(value) != {'url', 'host_id', 'credential'}:
        raise ValueError('Invalid update source')
    if any(not isinstance(item, str) for item in value.values()):
        raise ValueError('Invalid update source')
    url = urlsplit(value['url'])
    if (len(value['url']) > 1024 or url.scheme != 'https' or not url.hostname
            or url.username or url.password or url.query or url.fragment
            or url.path != '/relay-agent/releases' or url.port not in (None, 443)
            or not re.fullmatch(r'[0-9a-f]{32}', value['host_id'])
            or not re.fullmatch(r'[0-9a-f]{64}', value['credential'])):
        raise ValueError('Invalid update source')
    return dict(value)


def panel_source():
    path = STATE/'update-source.json'
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
    except FileNotFoundError:
        return None
    with os.fdopen(descriptor, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > 4096:
            raise ValueError('Invalid update source file')
        return validate_source(json.loads(stream.read(4097)))


class PanelRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        # A controller credential must never follow a redirect, even on the same host.
        raise ValueError('Controller update redirects are forbidden')


def panel_fetch(source, selected, suffix, limit):
    if selected not in ('stable', 'test') or not (suffix == 'metadata' or re.fullmatch(r'[0-9a-f]{64}\.tar\.gz', suffix)):
        raise ValueError('Invalid controller release path')
    request = urllib.request.Request(source['url']+'/'+selected+'/'+suffix,
        headers={'Authorization': 'Bearer '+source['credential'], 'X-Relay-ID': source['host_id'],
                 'User-Agent': 'relay-release-client'})
    with urllib.request.build_opener(PanelRedirect()).open(request, timeout=45) as response:
        data = response.read(limit+1)
    if len(data) > limit:
        raise ValueError('Controller release exceeds size limit')
    return data


def panel_piece(source, selected, suffix, start, end):
    if selected not in ('stable', 'test') or not re.fullmatch(r'[0-9a-f]{64}\.tar\.gz', suffix):
        raise ValueError('Invalid controller archive path')
    if not 0 <= start <= end < 5*1024*1024 or end-start >= 8192:
        raise ValueError('Invalid controller byte range')
    request = urllib.request.Request(source['url']+'/'+selected+'/'+suffix,
        headers={'Authorization':'Bearer '+source['credential'], 'X-Relay-ID':source['host_id'],
                 'User-Agent':'relay-release-client', 'Range':f'bytes={start}-{end}'})
    with urllib.request.build_opener(PanelRedirect()).open(request, timeout=15) as response:
        header = response.headers.get('Content-Range', '')
        match = re.fullmatch(r'bytes (\d+)-(\d+)/(\d+)', header)
        if response.status != 206 or not match:
            raise ValueError('Controller must return a bounded byte range')
        first, last, total = map(int, match.groups())
        if first != start or last != min(end, total-1) or not 0 < total <= 5*1024*1024:
            raise ValueError('Controller returned a different byte range')
        data = response.read(end-start+2)
        if len(data) != last-first+1:
            from http.client import IncompleteRead
            raise IncompleteRead(data, last-first+1-len(data))
        return data, total


def panel_archive(source, selected, digest):
    from http.client import HTTPException
    from urllib.error import HTTPError
    if not re.fullmatch(r'sha256:[0-9a-f]{64}', digest):
        raise ValueError('Invalid controller archive digest')
    data = bytearray()
    total = None
    while total is None or len(data) < total:
        for attempt in range(3):
            try:
                piece, observed = panel_piece(source, selected, digest[7:]+'.tar.gz', len(data),
                                              min(len(data)+8191, 5*1024*1024-1))
                break
            except HTTPError:
                raise
            except (OSError, HTTPException):
                if attempt == 2: raise
        if total is not None and observed != total:
            raise ValueError('Controller archive changed between ranges')
        if not piece or len(piece) > 8192:
            raise ValueError('Invalid controller archive chunk')
        total = observed
        data.extend(piece)
        if len(data) > total:
            raise ValueError('Controller archive exceeds declared size')
    if 'sha256:'+hashlib.sha256(data).hexdigest() != digest:
        raise ValueError('Controller archive checksum mismatch')
    return bytes(data)


def panel_release(source, selected):
    envelope = json.loads(panel_fetch(source, selected, 'metadata', 16384))
    return signed_metadata(envelope, selected)


def validate_panel_archive(stage, metadata):
    manifest = json.loads((stage/'manifest.json').read_text())
    if any(manifest.get(key) != metadata.get(other) for key, other in
           [('version', 'version'), ('release_version', 'release_version'),
            ('build_commit', 'commit'), ('application_tree', 'tree')]):
        raise ValueError('Signed runtime identity mismatch')


def release_order(value):
    match = re.fullmatch(r'v?(\d+)\.(\d+)\.(\d+)(?:-rc\.([1-9]\d*))?', value)
    if not match:
        raise ValueError('Invalid release version')
    return (*map(int, match.group(1, 2, 3)), 0 if match[4] else 1, int(match[4] or 0))


def channel():
    try: value = json.loads((ROOT/'channel.json').read_text())
    except FileNotFoundError: return 'stable'
    if value not in ({'channel': 'stable'}, {'channel': 'test'}): raise ValueError('Invalid Agent channel')
    return value['channel']


def fetch(url, limit):
    request = urllib.request.Request(url, headers={'User-Agent': 'vps-control-relay-updater', 'Accept': 'application/vnd.github+json'})
    with urllib.request.urlopen(request, timeout=45) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError('Release size limit')
    return data


def release_asset(release, selected='stable'):
    tag = 'agent-test-latest' if selected == 'test' else 'agent-latest'
    prefix = ASSET_PREFIX.replace('agent-latest/', tag+'/')
    if release.get('draft') or release.get('tag_name') != tag:
        raise ValueError('Invalid release')
    assets = [item for item in release.get('assets', []) if item.get('name') == 'relay-agent.tar.gz']
    if len(assets) != 1:
        raise ValueError('Missing release asset')
    asset = assets[0]
    if asset.get('browser_download_url') != prefix + 'relay-agent.tar.gz' or not re.fullmatch(r'sha256:[0-9a-f]{64}', asset.get('digest', '')):
        raise ValueError('Invalid release digest or source')
    return asset


def unpack(archive, destination, selected='stable'):
    with tarfile.open(archive, 'r:gz') as source:
        members = source.getmembers()
        if len(members) != len(FILES) or {item.name for item in members} != FILES:
            raise ValueError('Unexpected release files')
        for member in members:
            if not member.isfile() or member.size > 1024 * 1024:
                raise ValueError('Unsafe release member')
            (destination / member.name).write_bytes(source.extractfile(member).read())
    manifest = json.loads((destination / 'manifest.json').read_text())
    if manifest.get('id') != 'relay-agent' or manifest.get('source_branch') != ('test-agent' if selected == 'test' else 'agent') or not re.fullmatch(r'\d+\.\d+\.\d+', manifest.get('version', '')):
        raise ValueError('Invalid Agent manifest')
    subprocess.run(['python3', '-m', 'py_compile', *[str(destination / name) for name in FILES if name.endswith('.py')]], check=True, capture_output=True)
    subprocess.run(['bash', '-n', str(destination / 'install.sh')], check=True, capture_output=True)


def write_metadata(name, value):
    fd, temporary = tempfile.mkstemp(prefix='.update-', dir=ROOT)
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(value, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.chown(temporary, 0, (ROOT / 'config.json').stat().st_gid)
        os.chmod(temporary, 0o640)
        os.replace(temporary, ROOT / name)
    finally:
        Path(temporary).unlink(missing_ok=True)


def publish_status(value):
    write_metadata('update-status.json', {**value, 'checked_at': datetime.now(timezone.utc).isoformat()})


def read_request():
    path = STATE/'update-request.json'
    try: fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
    except FileNotFoundError: return None
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > 2048: raise ValueError('Invalid request file')
        value = json.loads(stream.read(2049))
    if not isinstance(value, dict) or set(value) != {'id', 'version', 'digest', 'requested_at'}:
        raise ValueError('Invalid request')
    for key, pattern in [('id', r'[0-9a-f]{32}'), ('version', r'\d{1,6}\.\d{1,6}\.\d{1,6}'), ('digest', r'sha256:[0-9a-f]{64}')]:
        if not isinstance(value[key], str) or not re.fullmatch(pattern, value[key]): raise ValueError('Invalid request metadata')
    if type(value['requested_at']) not in (float, int) or not 0 <= time.time()-value['requested_at'] <= 900:
        raise ValueError('Expired request')
    return value


def manual_status(request, state, reason=''):
    write_metadata('manual-update-status.json', {**request, 'state': state, 'reason': reason,
                   'checked_at': datetime.now(timezone.utc).isoformat()})


def main():
    import fcntl
    if os.geteuid() != 0:
        raise SystemExit('Updater requires root')
    with open('/run/lock/vps-control-relay-update.lock', 'w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            try:
                request = read_request()
                if request: manual_status(request, 'failed', 'update_busy')
            finally: (STATE/'update-request.json').unlink(missing_ok=True)
            return
        request = None
        request_seen = os.path.lexists(STATE/'update-request.json')
        try:
            request = read_request()
            if request:
                previous_status = ROOT/'manual-update-status.json'
                previous_request = json.loads(previous_status.read_text()) if previous_status.exists() else {}
                if previous_request.get('id') == request['id']:
                    (STATE/'update-request.json').unlink(missing_ok=True)
                    return  # A restarted systemd.path must never replay an accepted request.
                manual_status(request, 'running')
                (STATE/'update-request.json').unlink(missing_ok=True)
                version = json.loads(Path(__file__).with_name('manifest.json').read_text())['version']
                if tuple(map(int, request['version'].split('.'))) <= tuple(map(int, version.split('.'))):
                    raise ValueError('Agent is no longer outdated')
            settings = json.loads((ROOT / 'updates.json').read_text())
            if not request and settings.get('enabled') is not True:
                publish_status({'state': 'disabled'})
                return
            selected = channel()
            source = panel_source()
            if source:
                asset = panel_release(source, selected)
                current = json.loads(Path(__file__).with_name('manifest.json').read_text())
                installed = ROOT/'installed-release.json'
                receipt = json.loads(installed.read_text()) if installed.exists() else {}
                previous_version = receipt.get('release_version') or current.get('release_version') or current['version']
                if release_order(asset['release_version']) < release_order(previous_version):
                    raise ValueError('Controller update would downgrade the Agent')
            else:
                url = RELEASE.replace('/agent-latest', '/agent-test-latest') if selected == 'test' else RELEASE
                asset = release_asset(json.loads(fetch(url, 1024 * 1024)), selected)
            if request and request['digest'] != asset['digest']: raise ValueError('Published release changed')
            installed = ROOT / 'installed-release.json'
            previous = json.loads(installed.read_text()) if installed.exists() else {}
            if previous.get('digest') == asset['digest']:
                if request: raise ValueError('Installed package version is inconsistent')
                publish_status({'state': 'current', 'version': previous.get('version', '')})
                return
            data = panel_archive(source, selected, asset['digest']) if source else (fetch(asset['browser_download_url'], 5 * 1024 * 1024))
            if 'sha256:' + hashlib.sha256(data).hexdigest() != asset['digest']:
                raise ValueError('Release checksum mismatch')
            with tempfile.TemporaryDirectory(prefix='vps-relay-update-') as folder:
                directory = Path(folder)
                archive = directory / 'release.tar.gz'
                archive.write_bytes(data)
                stage = directory / 'source'
                stage.mkdir()
                unpack(archive, stage, selected)
                if source: validate_panel_archive(stage, asset)
                version = json.loads((stage / 'manifest.json').read_text())['version']
                if request and request['version'] != version: raise ValueError('Published version changed')
                # Existing installer preserves identity/routes and rolls back runtime files on failed health check.
                subprocess.run(['bash', str(stage / 'install.sh')], check=True, timeout=240,
                               env={**os.environ, 'RELAY_UPDATE_LOCKED': '1'}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                write_metadata('installed-release.json', {'digest': asset['digest'], 'version': version, **({'release_version': asset['release_version']} if source else {})})
                publish_status({'state': 'updated', 'version': version})
                if request: manual_status(request, 'updated')
        except Exception:
            # No remote response, credential, URL query or subprocess log is reflected.
            publish_status({'state': 'failed'})
            if request: manual_status(request, 'failed', 'update_failed')
            raise SystemExit('Relay update failed; existing installation retained or restored')
        finally:
            # Consume once. A lost API response must never replay an installation.
            if request_seen and request is None: (STATE/'update-request.json').unlink(missing_ok=True)


if __name__ == '__main__':
    main()
