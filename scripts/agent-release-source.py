#!/usr/bin/env python3
"""Prepare a controller-only, read-only SSH identity for private Agent updates."""
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import urllib.request

ROOT = Path('/etc/vps-control')


def prepare():
    if os.geteuid() != 0:
        raise SystemExit('Run as root')
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = ROOT/'agent-release-key'
    if not os.path.lexists(key):
        subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-C',
                        'agent-release-read-only', '-f', str(key)], check=True)
    info = key.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0:
        raise ValueError('Expected a root-owned regular deploy key')
    key.chmod(0o600)
    # Pin host keys obtained over certificate-verified HTTPS, never SSH TOFU.
    with urllib.request.urlopen('https://api.github.com/meta', timeout=15) as response:
        keys = [value for value in json.load(response)['ssh_keys'] if value.startswith('ssh-ed25519 ')]
    if len(keys) != 1:
        raise ValueError('Expected GitHub Ed25519 host key')
    known = ROOT/'agent-release-known-hosts'
    with tempfile.NamedTemporaryFile(mode='w', dir=ROOT, prefix='.agent-release-known-hosts-', delete=False) as stream:
        temporary = Path(stream.name)
        stream.write('github.com '+keys[0]+'\n')
    try:
        temporary.chmod(0o600)
        os.replace(temporary, known)
    finally:
        temporary.unlink(missing_ok=True)
    print(key.with_suffix('.pub').read_text(encoding='ascii').strip())


if __name__ == '__main__': prepare()
