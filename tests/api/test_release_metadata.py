import unittest

from tests.api import support  # Adds the API directory to the import path.
from release_metadata import parse_metadata, validate_metadata


class ReleaseMetadataTests(unittest.TestCase):
    def metadata(self, **changes):
        return {'schema': '1', 'edition': 'pro', 'platform': 'linux', 'channel': 'test', 'architecture': 'amd64',
                'version': 'v4.10.0', 'release_version': 'v4.10.0-rc.1', 'commit': 'a' * 40,
                'application_tree': 'b' * 40, **changes}

    def test_same_application_version_and_tree_can_be_tested_then_promoted(self):
        candidate = self.metadata()
        production = self.metadata(channel='production', release_version='v4.10.0')
        for value in (candidate, production):
            validate_metadata(value, package_version='4.10.0', tree='b' * 40)
        self.assertEqual(candidate['version'], production['version'])

    def test_legacy_archives_remain_valid_even_with_historical_package_version(self):
        old = self.metadata(version='v0.3.23', channel='production')
        old.pop('release_version'); old.pop('application_tree')
        validate_metadata(old, package_version='0.3.0')

    def test_invalid_identity_is_rejected_before_application_swap(self):
        for changes in ({'release_version': 'v5.0.0-rc.1'}, {'release_version': 'v4.10.0-rc.01'},
                        {'release_version': 'v4.10.0'}, {'application_tree': 'bad'}, {'channel': 'unknown'},
                        {'commit': '../bad'}, {'schema': '2'}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                validate_metadata(self.metadata(**changes), package_version='4.10.0')
        for expected in ({'package_version': '4.9.0'}, {'channel': 'production'}, {'tree': 'c' * 40}, {'commit': 'c' * 40}):
            with self.subTest(expected=expected), self.assertRaises(ValueError):
                validate_metadata(self.metadata(), **expected)

    def test_duplicate_fields_cannot_override_trusted_metadata(self):
        with self.assertRaises(ValueError): parse_metadata('version=v4.10.0\nversion=v0.3.23\n')

    def test_new_fields_preserve_the_old_schema_one_installer_contract(self):
        # These are the fields read by already installed 0.3.x managers.
        value = parse_metadata('\n'.join(key + '=' + item for key, item in self.metadata().items()))
        self.assertEqual({key: value[key] for key in ('schema', 'edition', 'channel', 'architecture', 'commit')},
                         {'schema': '1', 'edition': 'pro', 'channel': 'test', 'architecture': 'amd64', 'commit': 'a' * 40})


if __name__ == '__main__': unittest.main()
