from copy import deepcopy
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tests.api.support import api
import relay_path_health as health
import relay_path_probe as probe
import relay_test_runner


class RelayPathHealthTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.control = SimpleNamespace(root=root, origin='8.8.8.8')
        self.hosts = [{'id': 'a' * 32, 'client_address': '1.1.1.1', 'certificate_sha256': 'c' * 64},
                      {'id': 'b' * 32, 'client_address': '9.9.9.9', 'certificate_sha256': 'd' * 64}]
        self.failed = {'state': 'failed', 'reason': 'timeout', 'received_bytes': 20000,
                       'measurement': {'scope': 'diagnostic_udp_path', 'state': 'failed', 'sent': 100,
                                       'client_to_relay_lost': 0, 'relay_to_vps_lost': 99,
                                       'agent_local_drops': 0, 'agent_socket_errors': 0, 'origin_local_drops': 0}}
        self.ready = {'state': 'ready', 'verified_bytes': 120217,
                      'measurement': {'scope': 'diagnostic_udp_path', 'state': 'ready'}}

    def observe(self, index, result, at, **changes):
        plan = SimpleNamespace(address=self.hosts[index]['client_address'], transport='tcp', client={'type': 'http'}, **changes)
        health.observe(self.control, self.hosts[index], plan, result, now=at)

    def snapshot(self, at):
        hosts = deepcopy(self.hosts)
        health.annotate(self.control, hosts, now=at)
        return hosts[0].get('path_health', {}).get('state')

    def test_requires_repetition_spacing_and_independent_control(self):
        self.observe(0, self.failed, 100)
        self.assertEqual(self.snapshot(100), 'unconfirmed')
        self.observe(0, self.failed, 110)
        self.observe(1, self.ready, 110)
        self.assertEqual(self.snapshot(110), 'unconfirmed')
        self.observe(0, self.failed, 140)
        self.assertEqual(self.snapshot(140), 'suspected_filtering')
        self.assertEqual(self.snapshot(4000), None)

    def test_complete_recovery_resets_streak_but_new_failure_needs_confirmation(self):
        self.observe(1, self.ready, 100)
        self.observe(0, self.failed, 100)
        self.observe(0, self.failed, 131)
        self.assertEqual(self.snapshot(131), 'suspected_filtering')
        self.observe(0, self.ready, 140)
        self.assertEqual(self.snapshot(140), 'ready')
        self.observe(0, self.failed, 150)
        self.assertEqual(self.snapshot(150), 'unconfirmed')

    def test_local_drops_zero_byte_errors_and_unrelated_paths_are_not_filtering(self):
        for key in ('agent_local_drops', 'agent_socket_errors', 'origin_local_drops', 'client_to_relay_lost'):
            bad = deepcopy(self.failed); bad['measurement'][key] = 1
            self.observe(0, bad, 100)
            self.assertEqual(self.snapshot(100), 'unconfirmed')
        for size in (0, 100000):
            self.observe(0, {**self.failed, 'received_bytes': size}, 100)
            self.assertEqual(self.snapshot(100), 'unconfirmed')
        plan = SimpleNamespace(address='1.1.1.1', transport='tcp', client={'type': 'snell'})
        health.observe(self.control, self.hosts[0], plan, self.failed, now=100)
        self.assertEqual(self.snapshot(100), 'unconfirmed')

    def test_address_origin_or_identity_change_invalidates_evidence(self):
        self.observe(1, self.ready, 100)
        self.observe(0, self.failed, 100)
        self.observe(0, self.failed, 131)
        self.hosts[0]['client_address'] = '8.8.4.4'
        self.assertIsNone(self.snapshot(131))
        self.hosts[0]['client_address'] = '1.1.1.1'
        self.control.origin = '8.8.4.4'
        self.assertIsNone(self.snapshot(131))

    def test_control_outage_never_marks_every_relay_as_filtered(self):
        self.observe(1, self.ready, 90)
        for index in (0, 1):
            self.observe(index, self.failed, 100)
            self.observe(index, self.failed, 131)
        self.assertEqual(self.snapshot(131), 'unconfirmed')

    def test_disabled_or_offline_control_does_not_confirm_current_filtering(self):
        self.observe(1, self.ready, 100)
        self.observe(0, self.failed, 100)
        self.observe(0, self.failed, 131)
        self.hosts[1]['enabled'] = False
        self.assertEqual(self.snapshot(131), 'unconfirmed')
        self.hosts[1]['enabled'] = True
        self.hosts[1]['state'] = 'unknown'
        self.assertEqual(self.snapshot(131), 'unconfirmed')

    def test_corrupt_cache_does_not_break_inventory_or_reuse_false_evidence(self):
        import json
        file = self.control.root / 'path-health' / (self.hosts[0]['id'] + '.json')
        file.parent.mkdir(parents=True)
        for value in ([], {'schema': 1, 'samples': 'invalid'}, {'schema': 1, 'samples': [{'at': float('nan')}]}):
            file.write_text(json.dumps(value))
            self.assertIsNone(self.snapshot(100))

    def test_partial_transfer_records_bytes_before_temporary_file_is_removed(self):
        with tempfile.TemporaryDirectory() as name:
            file = Path(name) / 'partial'; file.write_bytes(b'x' * 20000)
            with patch.object(relay_test_runner.subprocess, 'run', return_value=SimpleNamespace(returncode=28)):
                with self.assertRaises(TimeoutError) as error:
                    relay_test_runner.transfer(1234, file)
            self.assertEqual(error.exception.received_bytes, 20000)

    def test_cleanup_runs_if_measurement_fails_after_tcp_success(self):
        route = {'auth': None}; host = self.hosts[0]
        context = SimpleNamespace(DATA_DIR=Path(self.control.root))
        from contextlib import contextmanager
        @contextmanager
        def endpoint(*args): yield lambda: None
        with patch.object(probe.relay_test_peer, 'schedule_cleanup'), patch.object(probe, 'endpoint', endpoint), \
             patch.object(probe, 'fetch', return_value=(b'body', b'pin')), \
             patch.object(probe.relay_measurement, 'Measurement', side_effect=ValueError('bad measurement')), \
             patch.object(probe, 'cleanup') as cleanup:
            with self.assertRaises(ValueError):
                probe.sample(context, self.control, host, route, ('/asset', b'pin', b'body'))
        cleanup.assert_called_once()


if __name__ == '__main__': unittest.main()
