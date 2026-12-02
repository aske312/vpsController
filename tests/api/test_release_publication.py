from copy import deepcopy
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from tests.api.support import ROOT

spec = importlib.util.spec_from_file_location('release_publisher', ROOT / 'scripts/publish-release.py')
publisher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(publisher)


class GitHubFixture:
    def __init__(self):
        self.refs = {}; self.releases = {}; self.files = {}; self.mutations = []
        self.fail_upload = False

    def request(self, path, method='GET', body=None, *, missing=False):
        if method != 'GET': self.mutations.append((method, path))
        if path.startswith('git/ref/tags/'):
            value = self.refs.get(path.removeprefix('git/ref/tags/'))
            return {'object': {'type': 'commit', 'sha': value}} if value else None
        if path == 'git/refs':
            self.refs[body['ref'].removeprefix('refs/tags/')] = body['sha']; return {}
        if path.startswith('git/refs/tags/'):
            self.refs.pop(path.removeprefix('git/refs/tags/')); return None
        if path.startswith('releases/tags/'):
            value = self.releases.get(path.removeprefix('releases/tags/'))
            if value and not value['draft']: return deepcopy(value)
            if missing: return None
            raise RuntimeError('Not Found (HTTP 404)')
        if path.startswith('releases?'):
            page = int(path.split('page=')[-1])
            return deepcopy(list(self.releases.values())[(page-1)*100:page*100])
        if path == 'releases':
            value = {**body, 'id': len(self.releases) + 1, 'published_at': None, 'assets': []}
            self.releases[body['tag_name']] = value
            return deepcopy(value)
        if path.startswith('releases/'):
            release = next(r for r in self.releases.values() if r['id'] == int(path.split('/')[1]))
            if method == 'GET': return deepcopy(release)
            if method == 'DELETE':
                self.releases.pop(release['tag_name']); return None
            release.update(body)
            if body.get('draft') is False: release['published_at'] = '2026-12-02T00:00:00Z'
            return deepcopy(release)
        raise AssertionError((path, method))

    def upload(self, tag, paths):
        self.mutations.append(('UPLOAD', tag))
        release = self.releases[tag]
        for path in paths:
            if any(a['name'] == path.name for a in release['assets']): raise AssertionError('Asset overwrite')
            body = path.read_bytes(); self.files[tag, path.name] = body
            release['assets'].append({'name': path.name, 'state': 'uploaded', 'size': len(body),
                'digest': 'sha256:' + hashlib.sha256(body).hexdigest(),
                'browser_download_url': f'https://github.com/aske312/vpsController/releases/download/{tag}/{path.name}'})
            if self.fail_upload:
                self.fail_upload = False
                raise RuntimeError('Lost upload response')

    def download(self, tag, folder):
        for asset in self.releases[tag]['assets']:
            (folder / asset['name']).write_bytes(self.files[tag, asset['name']])


class ReleasePublicationTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.plan = {'version': 'v4.10.0', 'release_version': 'v4.10.0-rc.1', 'channel': 'test',
                     'tag': 'pro-v4.10.0-rc.1', 'commit': 'a' * 40, 'tree': 'b' * 40,
                     'candidate_tag': 'pro-v4.10.0-rc.1'}
        self.github = GitHubFixture()
        self.archives()

    def archives(self, marker='first'):
        for architecture, name in zip(('amd64', 'arm64'), publisher.NAMES):
            metadata = {'schema': '1', 'edition': 'pro', 'platform': 'linux', 'channel': self.plan['channel'],
                        'architecture': architecture, 'version': self.plan['version'],
                        'release_version': self.plan['release_version'], 'commit': self.plan['commit'],
                        'application_tree': self.plan['tree'], 'built_at': marker}
            with tarfile.open(self.folder / name, 'w:gz') as archive:
                for path, body in (('.prebuilt-release', '\n'.join(key + '=' + value for key, value in metadata.items())),
                                   ('package.json', json.dumps({'version': self.plan['version'][1:]}))):
                    data = body.encode(); info = tarfile.TarInfo('vps-control-release/' + path); info.size = len(data)
                    archive.addfile(info, io.BytesIO(data))

    def test_publishes_canonical_archives_before_legacy_alias(self):
        publisher.publish(self.github, self.plan, self.folder)
        for tag in (self.plan['tag'], 'pro-test-latest'):
            release = self.github.releases[tag]
            self.assertFalse(release['draft']); self.assertTrue(release['prerelease'])
            self.assertEqual(len(release['assets']), 2)
        for name in publisher.NAMES:
            self.assertEqual(self.github.files[self.plan['tag'], name], self.github.files['pro-test-latest', name])

    def test_existing_draft_is_found_beyond_first_page_without_creating_a_duplicate(self):
        for index in range(101):
            self.github.request('releases', 'POST', {'tag_name': f'old-{index}', 'draft': True})
        tag = 'old-100'
        self.assertIsNone(self.github.request('releases/tags/' + tag, missing=True))
        count = len(self.github.mutations)
        found = publisher.find_release(self.github, tag)
        self.assertEqual(found['tag_name'], tag)
        self.assertTrue(found['draft'])
        self.assertEqual(len(self.github.mutations), count)

    def test_retry_reuses_published_bytes_even_if_rebuild_timestamp_changes(self):
        publisher.publish(self.github, self.plan, self.folder)
        original = deepcopy(self.github.files)
        count = len(self.github.mutations)
        self.archives('rebuilt')
        publisher.publish(self.github, self.plan, self.folder)
        self.assertEqual(self.github.files, original)
        self.assertEqual(len(self.github.mutations), count)

    def test_lost_upload_is_not_replayed_and_next_run_resumes_only_missing_assets(self):
        self.github.fail_upload = True
        with self.assertRaises(RuntimeError): publisher.publish(self.github, self.plan, self.folder)
        self.assertNotIn('pro-test-latest', self.github.releases)
        saved = self.github.files[self.plan['tag'], publisher.NAMES[0]]
        self.archives('second build')
        publisher.publish(self.github, self.plan, self.folder)
        self.assertEqual(self.github.files[self.plan['tag'], publisher.NAMES[0]], saved)
        self.assertFalse(self.github.releases[self.plan['tag']]['draft'])

    def test_interrupted_alias_publication_recovers_without_changing_canonical_assets(self):
        upload = self.github.upload
        def fail_alias_once(tag, paths):
            if tag == 'pro-test-latest': self.github.fail_upload = True
            upload(tag, paths)
        self.github.upload = fail_alias_once
        with self.assertRaises(RuntimeError): publisher.publish(self.github, self.plan, self.folder)
        canonical = deepcopy(self.github.releases[self.plan['tag']])
        self.github.upload = upload
        publisher.publish(self.github, self.plan, self.folder)
        self.assertEqual(self.github.releases[self.plan['tag']], canonical)
        self.assertFalse(self.github.releases['pro-test-latest']['draft'])

    def test_existing_tag_cannot_be_moved_to_other_code(self):
        self.github.refs[self.plan['tag']] = 'c' * 40
        with self.assertRaisesRegex(ValueError, 'different code'):
            publisher.publish(self.github, self.plan, self.folder)
        self.assertFalse(self.github.mutations)

    def test_incomplete_upload_stays_draft_and_does_not_replace_channel(self):
        upload = self.github.upload
        def partial(tag, paths):
            upload(tag, paths[:1])
        self.github.upload = partial
        with self.assertRaisesRegex(ValueError, 'both architecture'):
            publisher.publish(self.github, self.plan, self.folder)
        self.assertTrue(self.github.releases[self.plan['tag']]['draft'])
        self.assertNotIn('pro-test-latest', self.github.refs)

    def test_different_candidate_tree_cannot_authorize_production(self):
        publisher.publish(self.github, self.plan, self.folder)
        self.plan.update(channel='production', release_version='v4.10.0', tag='pro-v4.10.0')
        self.archives()
        count = len(self.github.mutations)
        with patch.object(publisher.subprocess, 'check_output', side_effect=['a' * 40, 'c' * 40]):
            with self.assertRaisesRegex(ValueError, 'differs from'):
                publisher.publish(self.github, self.plan, self.folder)
        self.assertEqual(len(self.github.mutations), count)

    def test_mixed_architecture_or_version_fails_before_remote_mutation(self):
        (self.folder / publisher.NAMES[1]).write_bytes((self.folder / publisher.NAMES[0]).read_bytes())
        with self.assertRaises(ValueError): publisher.publish(self.github, self.plan, self.folder)
        self.assertFalse(self.github.mutations)

    def test_unpublished_candidate_does_not_authorize_production(self):
        self.github.fail_upload = True
        with self.assertRaises(RuntimeError): publisher.publish(self.github, self.plan, self.folder)
        self.plan.update(channel='production', release_version='v4.10.0', tag='pro-v4.10.0')
        self.archives()
        with patch.object(publisher.subprocess, 'check_output', side_effect=['a' * 40, 'b' * 40]):
            with self.assertRaises((ValueError, RuntimeError)): publisher.publish(self.github, self.plan, self.folder)
        self.assertNotIn('pro-v4.10.0', self.github.refs)

    def test_production_promotes_same_code_and_retains_test_release(self):
        publisher.publish(self.github, self.plan, self.folder)
        self.plan.update(channel='production', release_version='v4.10.0', tag='pro-v4.10.0', commit='c' * 40)
        self.archives()
        with patch.object(publisher.subprocess, 'check_output', side_effect=['a' * 40, 'b' * 40]):
            publisher.publish(self.github, self.plan, self.folder)
        self.assertIn('pro-v4.10.0-rc.1', self.github.releases)
        self.assertFalse(self.github.releases['pro-latest']['prerelease'])
        self.assertEqual(self.github.refs['pro-v4.10.0'], 'c' * 40)


if __name__ == '__main__': unittest.main()
