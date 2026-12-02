"""Validate release metadata without loading the API or changing server state."""
import argparse
import json
from pathlib import Path
import re

STABLE = r'v(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)'
SHA = r'[0-9a-f]{40}'


def read_metadata(path):
    return parse_metadata(Path(path).read_text(encoding='utf-8'))


def parse_metadata(text):
    result = {}
    for line in text.splitlines():
        if not line:
            continue
        key, separator, value = line.partition('=')
        if not separator or key in result or not re.fullmatch('[a-z_]+', key):
            raise ValueError('Invalid or duplicate release metadata field')
        result[key] = value
    return result


def validate_metadata(value, *, package_version=None, channel=None, commit=None, architecture=None, tree=None):
    if (value.get('schema') != '1' or value.get('edition') != 'pro'
            or value.get('channel') not in ('test', 'production') or value.get('platform') != 'linux'
            or value.get('architecture') not in ('amd64', 'arm64')
            or not re.fullmatch(STABLE, value.get('version', ''))
            or not re.fullmatch(SHA, value.get('commit', ''))):
        raise ValueError('Invalid release identity')
    for key, expected in (('channel', channel), ('commit', commit), ('architecture', architecture), ('application_tree', tree)):
        if expected is not None and value.get(key) != expected:
            raise ValueError('Release ' + key + ' does not match the verified candidate')
    # Legacy 0.x schema-1 archives are deliberately still valid for restoration.
    # Old installers ignore the added fields of new schema-1 archives.
    if 'release_version' in value:
        version = value['version']
        expected = re.escape(version) + (r'-rc\.[1-9]\d*' if value['channel'] == 'test' else '')
        if not re.fullmatch(expected, value['release_version']):
            raise ValueError('Release version does not match its application version and channel')
        if not re.fullmatch(SHA, value.get('application_tree', '')):
            raise ValueError('Missing application tree')
        if package_version is not None and 'v' + package_version != version:
            raise ValueError('Package and archive application versions differ')
    return value


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    for name in ('channel', 'commit', 'architecture', 'tree'):
        parser.add_argument('--' + name)
    args = parser.parse_args()
    try:
        package = json.loads((args.root / 'package.json').read_text(encoding='utf-8'))
        metadata = validate_metadata(read_metadata(args.root / '.prebuilt-release'), package_version=package['version'],
                                     **{key: getattr(args, key) for key in ('channel', 'commit', 'architecture', 'tree')})
    except (OSError, ValueError, KeyError) as exc:
        raise SystemExit(str(exc)) from None
    print('Release metadata verified: ' + metadata.get('release_version', metadata['version']))
