"""Successful YAML delivery is durable telemetry, separate from profile edits."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.testclient import TestClient
from tests.api.support import manager
from tests.api import test_subscription_formats as fixtures
from relay_private_transport import RelayNotVerified


class SubscriptionDeliveryTests(unittest.TestCase):
    def test_real_partial_renderer_is_shared_by_admin_and_public_delivery(self):
        from copy import deepcopy
        from pathlib import Path
        from relay_manager import RelayManager
        from tests.api.test_relay_manager import FakeAgent, AGENT, ORIGIN, PIN, TOKEN
        import yaml
        agent = FakeAgent()
        control = RelayManager(Path(manager.DATA_ROOT).parent, ORIGIN, lambda *_: agent)
        control.save_host({'name': 'Relay', 'agent_url': f'https://{AGENT}:9443', 'token': TOKEN,
                           'certificate_sha256': PIN, 'expected_revision': '0' * 32})
        host = control.read()['hosts'][0]
        blocked = deepcopy(self.store[0]['connections'][0])
        blocked.update(id='blocked', settings={'relay_host_id': host['id']})
        control.ensure(host['id'], [[('tcp', blocked['credential']['port']), ('udp', blocked['credential']['port'])]], 'b' * 32)
        self.store[0]['connections'].append(blocked)
        before = deepcopy(self.store[0]['connections'])
        with patch.object(manager, 'relay_connection_control', return_value=control), \
             patch('relay_private_transport.active', side_effect=RelayNotVerified('unverified')):
            admin = manager.profile_config('profile', 'common', 'mihomo')
            public = self.fetch('Mihomo/1.19', hwid=None)
            for response in (admin, public):
                nodes = yaml.safe_load(response.body)['proxies']
                self.assertEqual(len(nodes), 1)
                self.assertNotEqual(nodes[0]['x-nodera-connection-id'], 'blocked')
                self.assertEqual(response.headers['X-Subscription-Warning'], 'relay_not_verified')
            self.store[0]['connections'] = [blocked]
            with self.assertRaises(HTTPException) as error:
                manager.profile_config('profile', 'common', 'mihomo')
            self.assertEqual(error.exception.status_code, 503)
        self.assertEqual(before[-1], blocked)

    fetch = fixtures.SubscriptionFormatTests.fetch

    def setUp(self):
        fixtures.SubscriptionFormatTests.setUp(self)
        self.enterContext(patch.object(manager.subscription_signing, 'server_signer', return_value=None))
        self.enterContext(patch.dict(manager.app.dependency_overrides, {manager.subscription_mutation_access: lambda: True}))
        self.client = TestClient(manager.app)

    def test_only_sent_yaml_records_profile_and_common_device_without_changing_revision(self):
        response = self.fetch('Mihomo/1.19', hwid=None)
        self.assertEqual(manager.subscription_delivery('profile'), {})
        revision = manager.profile_revision(self.store[0])
        saved = json.dumps(self.store)
        asyncio.run(response.background())
        record = manager.subscription_delivery('profile')
        at = record['last_subscription_fetched_at']
        self.assertEqual(record['devices'], {'common': at})
        self.assertEqual(manager.profile_revision(self.store[0]), revision)
        self.assertEqual(json.dumps(self.store), saved)
        self.assertEqual(manager.profile_response(self.store[0])['last_subscription_fetched_at'], at)
        self.assertEqual(manager.profile_response(self.store[0])['devices'][0]['last_subscription_fetched_at'], at)
        # Re-read from disk: there is no process-local timestamp cache.
        self.assertEqual(json.loads(manager.subscription_delivery_path('profile').read_text())['devices']['common'], at)

    def test_hwid_and_common_delivery_are_independent_and_failed_requests_do_not_advance_time(self):
        response = self.fetch('Mihomo/1.19', hwid='phone')
        device = next(row['id'] for row in self.store[0]['devices'] if row.get('hwid_hash'))
        asyncio.run(response.background())
        first = manager.subscription_delivery('profile')['devices'][device]
        response = self.fetch('Mihomo/1.19', hwid=None)
        with patch.object(manager.time, 'strftime', return_value='2030-01-02T03:04:05Z'):
            asyncio.run(response.background())
        record = manager.subscription_delivery('profile')
        self.assertEqual(record['devices'][device], first)
        self.assertEqual(record['devices']['common'], '2030-01-02T03:04:05Z')
        self.assertEqual(record['last_subscription_fetched_at'], '2030-01-02T03:04:05Z')
        self.assertEqual(manager.subscription_delivery('another-profile'), {})
        for headers, status in (({'Accept': 'text/html'}, 200), ({'User-Agent': 'Happ/3.0'}, 410)):
            self.assertEqual(self.client.get('/s/test-token', headers=headers).status_code, status)
            self.assertEqual(manager.subscription_delivery('profile'), record)
        self.assertEqual(self.client.get('/s/invalid-token').status_code, 404)
        with patch.object(manager, 'render_client_profile', side_effect=HTTPException(503, 'fixture failure')):
            self.assertEqual(self.client.get('/s/test-token', headers={'User-Agent': 'Mihomo/1.19'}).status_code, 503)
        self.assertEqual(manager.subscription_delivery('profile'), record)

    def test_http_aliases_record_successful_yaml_and_restarts_keep_metadata(self):
        for url in ('/s/test-token', '/api/mihomo/subscriptions/test-token'):
            response = self.client.get(url, headers={'User-Agent': 'Mihomo/1.19'})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertIn('last_subscription_fetched_at', manager.subscription_delivery('profile'))
        self.assertNotIn('test-token', manager.subscription_delivery_path('profile').read_text())

    def test_device_bound_link_records_its_device_without_marking_the_common_pool(self):
        response = self.fetch('Mihomo/1.19', hwid='phone')
        device = next(row['id'] for row in self.store[0]['devices'] if row.get('hwid_hash'))
        token = manager.device_subscription_token('test-token', device)
        # Registration alone has not completed the first response's background task.
        self.assertEqual(manager.subscription_delivery('profile'), {})
        response = self.client.get('/s/' + token, headers={'User-Agent': 'Mihomo/1.19', 'X-Hwid': 'phone'})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(set(manager.subscription_delivery('profile')['devices']), {device})

    def test_interrupted_body_and_signature_failure_are_not_recorded(self):
        response = self.fetch('Mihomo/1.19', hwid=None)
        async def receive(): return {'type': 'http.request', 'body': b''}
        async def send(message):
            if message['type'] == 'http.response.body': raise OSError('disconnected')
        with self.assertRaises(OSError):
            asyncio.run(response({'type': 'http', 'method': 'GET', 'path': '/s/test-token'}, receive, send))
        self.assertEqual(manager.subscription_delivery('profile'), {})
        with patch.object(manager.subscription_signing, 'proof_headers', side_effect=ValueError('signing failed')):
            with self.assertRaises(ValueError): self.fetch('Mihomo/1.19', hwid=None)
        self.assertEqual(manager.subscription_delivery('profile'), {})

    def test_concurrent_devices_keep_both_timestamps_and_corrupt_metadata_is_preserved(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda device: manager.record_subscription_delivery('profile', device), ['phone', 'desktop']))
        self.assertEqual(set(manager.subscription_delivery('profile')['devices']), {'phone', 'desktop'})
        file = manager.subscription_delivery_path('profile')
        file.write_text('{"schema": 999, "devices": {}}')
        damaged = file.read_bytes()
        with self.assertLogs(manager.logger, level='ERROR'):
            self.assertEqual(manager.subscription_delivery('profile'), {})
            manager.record_subscription_delivery('profile', 'phone')
        self.assertEqual(file.read_bytes(), damaged)

    def test_unverified_route_uses_partial_render_and_signs_the_partial_body(self):
        original=json.dumps(manager.normalize_profile(self.store[0])['connections'],sort_keys=True)
        body='proxies:\n  - {name: Germany, type: tuic, server: 192.0.2.5, port: 443}\n'
        def render(profile,device,**options):
            if options.get('unavailable_relays') is None:raise RelayNotVerified('private-debug-secret')
            options['unavailable_relays'].add('Moscow TUIC')
            return body,'yaml'
        for path in ('/s/test-token','/api/mihomo/subscriptions/test-token'):
            with patch.object(manager,'render_client_profile',side_effect=render) as export,patch.object(manager.subscription_signing,'proof_headers',return_value={'X-Subscription-Proof':'signed'}) as sign:
                response=self.client.get(path,headers={'User-Agent':'Mihomo/1.19'})
            self.assertEqual(response.status_code,200,response.text)
            self.assertEqual(response.text,body)
            self.assertEqual(response.headers['X-Subscription-Warning'],'relay_not_verified')
            self.assertEqual(response.headers['X-Subscription-Omitted-Nodes'],'1')
            self.assertEqual(sign.call_args.args[1],body.encode())
            self.assertEqual(export.call_count,1)
            self.assertNotIn('private-debug-secret',response.text)
        self.assertEqual(json.dumps(self.store[0]['connections'],sort_keys=True),original)

    def test_no_usable_routes_returns_retryable_503_without_recording_delivery(self):
        def render(profile,device,**options):
            if options.get('unavailable_relays') is None:raise RelayNotVerified('private-debug-secret')
            options['unavailable_relays'].add('Moscow TUIC')
            return 'proxies: []\nproxy-groups: [{name: VPN, type: select, proxies: [REJECT]}]\n','yaml'
        with patch.object(manager,'render_client_profile',side_effect=render):
            response=self.client.get('/s/test-token',headers={'User-Agent':'Mihomo/1.19'})
        self.assertEqual(response.status_code,503)
        self.assertEqual(response.headers['Retry-After'],'60')
        self.assertEqual(manager.subscription_delivery('profile'),{})
        self.assertNotIn('private-debug-secret',response.text)

    def test_removed_unknown_protected_host_is_omitted_in_partial_export_only(self):
        connection={'id':'blocked','settings':{'relay_host_id':'a'*32}}
        healthy={'id':'healthy','settings':{}}
        control=type('Control',(),{'read':lambda self:{'hosts':[]}})()
        with patch.object(manager,'relay_connection_control',return_value=control),patch('relay_private_transport.active',side_effect=RelayNotVerified('unverified')):
            with self.assertRaises(RelayNotVerified):manager.with_relay_labels([connection,healthy])
            unavailable=set()
            result=manager.with_relay_labels([connection,healthy],unavailable=unavailable)
        self.assertEqual([row['id'] for row in result],['healthy'])
        self.assertEqual(unavailable,{'blocked'})
