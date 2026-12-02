"""Test and production publish the same version without moving pro back to test."""
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
import yaml

from tests.api.support import ROOT

spec = importlib.util.spec_from_file_location('release_version', ROOT / 'scripts/release-version.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class ReleaseVersionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.git('init', '--quiet')
        self.version('4.10.0')

    def git(self, *args):
        return subprocess.check_output(['git', '-c', 'user.name=Version test', '-c', 'user.email=test@example.invalid', *args],
                                       cwd=self.root, text=True, stderr=subprocess.STDOUT).strip()

    def commit(self, message):
        self.git('add', '.')
        self.git('commit', '--quiet', '--allow-empty', '-m', message)
        return self.git('rev-parse', 'HEAD')

    def version(self, version):
        (self.root / 'package.json').write_text(json.dumps({'version': version}))
        return self.commit('application version')

    def test_initial_migration_keeps_legacy_tags_and_explicit_version(self):
        self.git('tag', 'pro-v0.3.23')
        plan = module.release_plan(self.root)
        self.assertEqual((plan['version'], plan['release_version']), ('v4.10.0', 'v4.10.0-rc.1'))
        self.assertEqual(self.git('tag', '--list', 'pro-v0.3.23'), 'pro-v0.3.23')

    def test_new_code_gets_next_rc_but_identical_merge_reuses_canonical_commit(self):
        original = self.git('rev-parse', 'HEAD')
        self.git('tag', 'pro-v4.10.0-rc.1')
        self.commit('empty merge')
        plan = module.release_plan(self.root)
        self.assertEqual(plan['release_version'], 'v4.10.0-rc.1')
        self.assertEqual(plan['commit'], original)
        (self.root / 'feature').write_text('new feature')
        self.commit('next candidate')
        self.assertEqual(module.release_plan(self.root)['release_version'], 'v4.10.0-rc.2')

    def test_production_requires_exact_candidate_tree_and_keeps_base_version(self):
        with self.assertRaisesRegex(ValueError, 'tested RC'):
            module.release_plan(self.root, channel='production')
        self.git('tag', 'pro-v4.10.0-rc.1')
        self.commit('production merge')
        plan = module.release_plan(self.root, channel='production')
        self.assertEqual(plan['version'], 'v4.10.0')
        self.assertEqual(plan['release_version'], 'v4.10.0')
        self.assertEqual(plan['candidate_tag'], 'pro-v4.10.0-rc.1')
        (self.root / 'untested').write_text('change during promotion')
        self.commit('untested change')
        with self.assertRaisesRegex(ValueError, 'tested RC'):
            module.release_plan(self.root, channel='production')

    def test_published_version_cannot_identify_different_code(self):
        self.git('tag', 'pro-v4.10.0')
        (self.root / 'fix').write_text('fix')
        self.commit('forgotten version bump')
        with self.assertRaisesRegex(ValueError, 'bump'):
            module.release_plan(self.root)
        self.version('4.10.1')
        self.assertEqual(module.release_plan(self.root)['release_version'], 'v4.10.1-rc.1')

    def test_planner_reads_version_at_verified_revision_not_working_directory(self):
        original = self.git('rev-parse', 'HEAD')
        self.version('5.0.0')
        self.assertEqual(module.release_plan(self.root, original)['version'], 'v4.10.0')
        self.assertEqual(module.release_plan(self.root)['version'], 'v5.0.0')

    def test_downgrades_must_use_the_separate_rollback_mechanism(self):
        self.git('tag', 'pro-v4.10.0')
        self.version('0.3.24')
        with self.assertRaisesRegex(ValueError, 'rollback'):
            module.release_plan(self.root)

    def test_rc_counter_is_numeric_and_does_not_change_application_version(self):
        self.git('tag', 'pro-v4.10.0-rc.9')
        (self.root / 'fix').write_text('next')
        self.commit('next')
        plan = module.release_plan(self.root)
        self.assertEqual((plan['version'], plan['release_version']), ('v4.10.0', 'v4.10.0-rc.10'))

    def test_application_version_is_stable_and_cannot_contain_rc_or_leading_zeros(self):
        for version in ('4.10.0-rc.1', '04.10.0', '4.10', '4.10.0+build'):
            self.version(version)
            with self.subTest(version=version), self.assertRaises(ValueError):
                module.release_plan(self.root)


class ReleaseWorkflowVersionTests(unittest.TestCase):
    def test_architectures_and_publication_use_the_verified_version_snapshot(self):
        for name in ('ci.yml', 'release.yml'):
            with self.subTest(workflow=name):
                workflow = yaml.safe_load((ROOT / '.github/workflows' / name).read_text(encoding='utf-8'))
                jobs = workflow['jobs']
                verify = jobs['verify']
                self.assertEqual(verify['outputs']['version'], '${{ steps.version.outputs.version }}')
                selectors = [step for step in verify['steps'] if 'release-version.py' in step.get('run', '')]
                self.assertEqual(len(selectors), 1)
                self.assertEqual(selectors[0]['id'], 'version')
                checkout = next(step for step in verify['steps'] if step.get('uses', '').startswith('actions/checkout@'))
                self.assertEqual(checkout['with']['fetch-depth'], 0)
                self.assertLess(verify['steps'].index(checkout), verify['steps'].index(selectors[0]))
                build = next(step for step in jobs['package']['steps'] if 'RELEASE_VERSION' in step.get('env', {}))
                self.assertEqual(build['env']['RELEASE_VERSION'], '${{ needs.verify.outputs.version }}')
                for job_name, job in jobs.items():
                    if job_name != 'verify':
                        self.assertFalse(any('release-version.py' in step.get('run', '') for step in job['steps']))
                if 'publish' in jobs:
                    self.assertIn('verify', jobs['publish']['needs'])
                    publish = next(step for step in jobs['publish']['steps'] if 'PLAN_VERSION' in step.get('env', {}))
                    self.assertEqual(publish['env']['PLAN_VERSION'], build['env']['RELEASE_VERSION'])
