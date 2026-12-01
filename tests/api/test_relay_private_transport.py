import copy
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import yaml
from tests.api.test_relay_manager import FakeAgent, AGENT, ORIGIN, TOKEN, PIN
from tests.api import test_relay_privacy as pure
from relay_manager import RelayManager
import relay_private_transport as private
import relay_privacy


class PrivateAgent(FakeAgent):
    def __init__(self):
        super().__init__()
        self.profile = None
        self.lost = False

    def request(self, method, path, body=None, revision=None):
        if path == '/v1/status':
            return {**super().request(method, path), 'capabilities': ['private-transport-v1']}
        if '/private-transports/' not in path:
            return super().request(method, path, body, revision)
        self.calls.append((method, path))
        if method == 'PUT':
            self.profile = copy.deepcopy(body)
            if self.lost: raise OSError('ack lost')
        if method == 'DELETE': self.profile = None
        return {'generation': path.rsplit('/', 1)[1], 'state': 'listening' if self.profile else 'absent',
                **({'transport': 'hysteria2', 'listen_port': self.profile['listen_port']} if self.profile else {})}


class PrivateOperationsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        pure.PrivateTransportTests.setUpClass()

    @classmethod
    def tearDownClass(cls):
        pure.PrivateTransportTests.tearDownClass()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.agent = PrivateAgent()
        self.control = RelayManager(Path(self.temp.name), ORIGIN, lambda *_: self.agent)
        self.host = 'b'*32
        self.control.write({'schema': 1, 'hosts': [{'id': self.host, 'name': 'Relay', 'agent_url': 'https://'+AGENT+':9443', 'token': TOKEN, 'certificate_sha256': PIN}],
                            'routes': [{'id': 'pro-'+'c'*32, 'host_id': self.host, 'transport': 'tcp', 'listen_port': 20005, 'target_ip': ORIGIN, 'target_port': 443}]})
        self.api = SimpleNamespace(relay_control=lambda: self.control)
        self.payload = {'host_id': self.host, 'expected_revision': self.control.read()['revision'], 'enabled': True}
        self.enterContext(patch.object(private, 'runtime', return_value=Path('/synthetic/sing-box')))
        self.install = self.enterContext(patch.object(private, 'install_origin'))
        self.probe = self.enterContext(patch.object(private, 'probe'))
        self.enterContext(patch.object(private.port_allocation, 'allocate', side_effect=[19443, 34000]))
        def cert(folder, name, address):
            (folder/(name+'.crt')).write_text(pure.PrivateTransportTests.certificate)
            (folder/(name+'.key')).write_text(pure.PrivateTransportTests.key)
        self.enterContext(patch.object(private, 'certificate', side_effect=cert))

    def enable(self):
        self.payload['expected_revision'] = self.control.read()['revision']
        private.perform(self.api, self.payload, 'a'*32)

    def test_only_end_to_end_proof_commits_ready_and_secrets_stay_private(self):
        self.probe.side_effect = lambda *_: self.assertNotEqual(private.record(self.control, self.host)['state'], 'ready')
        self.enable()
        self.assertEqual(private.record(self.control, self.host)['state'], 'ready')
        public = [{'id': self.host}];private.annotate(self.control, public)
        self.assertEqual(set(public[0]['private_transport']), {'state', 'generation', 'verified_at'})
        self.assertEqual(len([row for row in self.agent.calls if row[0] == 'PUT']), 1)
        self.assertNotIn('origin_private_key', self.agent.profile)
        self.assertNotEqual(self.agent.profile['origin_password'], self.agent.profile['ingress_password'])

    def test_lost_ack_and_recheck_do_not_repeat_remote_put(self):
        self.agent.lost = True;self.enable();self.enable()
        self.assertEqual(len([row for row in self.agent.calls if row[0] == 'PUT']), 1)
        self.assertEqual(self.probe.call_count, 2)

    def test_failed_proof_blocks_export_until_explicit_recheck(self):
        self.probe.side_effect = OSError('synthetic failure')
        with self.assertRaises(private.PrivateTransportError) as error: self.enable()
        self.assertEqual(error.exception.stage, 'traffic_probe')
        self.assertIn('TCP/UDP', str(error.exception))
        self.assertNotIn('synthetic failure', str(error.exception))
        with self.assertRaises(ValueError): private.active(self.control, self.host)
        self.assertEqual(private.record(self.control, self.host)['state'], 'unknown')
        self.probe.side_effect = None;self.enable()
        self.assertEqual(private.active(self.control, self.host)['generation'], 'a'*32)
        self.assertEqual(len([row for row in self.agent.calls if row[0] == 'PUT']), 1)

    def test_failed_probe_persists_actionable_reason_and_successful_recheck_clears_it(self):
        self.probe.side_effect = TimeoutError('secret=do-not-publish')
        with self.assertRaises(private.PrivateTransportError): self.enable()
        value = private.record(self.control, self.host)
        self.assertEqual(value.get('failure_stage'), 'traffic_probe')
        public = [{'id': self.host}]
        private.annotate(self.control, public)
        self.assertNotIn('failure_stage', public[0]['private_transport'])
        with self.assertRaises(private.RelayNotVerified) as failure: private.active(self.control, self.host)
        self.assertIn('TCP/UDP', str(failure.exception))
        self.assertNotIn('secret', str(failure.exception))
        self.probe.side_effect = None; self.enable()
        self.assertNotIn('failure_stage', private.record(self.control, self.host))

    def test_empty_route_set_is_rejected_before_intent_with_an_actionable_message(self):
        registry = self.control.read(); registry['routes'] = []; self.control.write(registry)
        self.payload['expected_revision'] = registry['revision']
        with self.assertRaisesRegex(ValueError, 'маршрут'):
            self.enable()
        self.assertIsNone(private.record(self.control, self.host))
        self.assertFalse(any(method == 'PUT' for method, _ in self.agent.calls))
        self.install.assert_not_called()

    def test_malformed_failure_stage_cannot_escape_the_export_readiness_guard(self):
        private.save(self.control, self.host, {'state': 'unknown', 'generation': 'a'*32, 'failure_stage': {'secret': 'hidden'}})
        with self.assertRaises(private.RelayNotVerified) as failure:
            private.active(self.control, self.host)
        self.assertNotIn('hidden', str(failure.exception))

    def test_failed_agent_runtime_has_an_actionable_reason_without_remote_secrets(self):
        request = self.agent.request
        def failed_runtime(method, path, body=None, revision=None):
            result = request(method, path, body, revision)
            if method == 'GET' and '/private-transports/' in path:
                return {**result, 'state': 'failed', 'error': 'password=remote-secret'}
            return result
        with patch.object(self.agent, 'request', side_effect=failed_runtime):
            for _ in range(2):
                with self.assertRaises(private.PrivateTransportError) as error: self.enable()
                self.assertEqual(error.exception.stage, 'agent_runtime')
                self.assertIn('Обновите Relay Agent', str(error.exception))
                self.assertNotIn('remote-secret', str(error.exception))
        self.assertEqual(private.record(self.control, self.host)['state'], 'unknown')
        self.probe.assert_not_called()
        self.assertEqual(len([row for row in self.agent.calls if row[0] == 'PUT']), 1)

    def test_origin_start_failure_is_distinct_from_remote_or_traffic_failure(self):
        with patch.object(private, 'install_origin', side_effect=RuntimeError('token=local-secret')):
            with self.assertRaises(private.PrivateTransportError) as error: self.enable()
        self.assertEqual(error.exception.stage, 'origin_runtime')
        self.assertIn('основном VPS', str(error.exception))
        self.assertNotIn('local-secret', str(error.exception))
        self.assertFalse(any(row[0] == 'PUT' for row in self.agent.calls))
        self.assertEqual(private.record(self.control, self.host)['state'], 'unknown')

    def test_subscription_preserves_keys_adds_one_helper_and_no_group_fallback(self):
        self.enable()
        node = {'name': 'TLS', 'type': 'trojan', 'server': AGENT, 'port': 20005, 'password': 'inner-secret', 'sni': 'inner.example'}
        config = {'proxies': [node, dict(node, name='second')], 'proxy-groups': [{'name': 'VPN', 'type': 'fallback', 'proxies': ['TLS', 'second']}]}
        selections = {name: {'settings': {'relay_host_id': self.host}} for name in ('TLS', 'second')}
        result = yaml.safe_load(relay_privacy.protect_subscription(self.control, yaml.safe_dump(config), selections))
        self.assertEqual(len(result['proxies']), 3)
        self.assertEqual(result['proxy-groups'], config['proxy-groups'])
        self.assertEqual((result['proxies'][0]['password'], result['proxies'][0]['sni']), ('inner-secret', 'inner.example'))
        self.assertEqual((result['proxies'][0]['server'], result['proxies'][0]['port']), (ORIGIN, 443))
        self.assertEqual(result['proxies'][0]['dialer-proxy'], result['proxies'][2]['name'])
        self.assertEqual(result['proxies'][2]['fingerprint'], relay_privacy.fingerprint(pure.PrivateTransportTests.certificate))
        registry = self.control.read();registry['hosts'][0]['enabled'] = False;self.control.write(registry)
        disabled = yaml.safe_load(relay_privacy.protect_subscription(self.control, yaml.safe_dump(config), selections))
        self.assertEqual(disabled, result)

    def test_stale_policy_blocks_export_with_relay_not_verified_without_changing_it(self):
        self.enable()
        registry = self.control.read()
        route = dict(registry['routes'][0], id='pro-'+'b'*32, listen_port=20006, target_port=33013)
        registry['routes'].append(route)
        self.control.write(registry)
        profile = private.active(self.control, self.host)
        node = {'name': 'Snell', 'type': 'snell', 'server': AGENT, 'port': 20006,
                'version': 6, 'psk': 'inner-secret', 'udp': True}
        selections = {'Snell': {'settings': {'relay_host_id': self.host}}}
        with self.assertRaises(private.RelayNotVerified):
            relay_privacy.protect_subscription(self.control, yaml.safe_dump({'proxies': [node]}), selections)
        self.assertEqual(private.active(self.control, self.host), profile)
        self.assertEqual(len([row for row in self.agent.calls if row[0] == 'PUT']), 1)

    def test_missing_protected_route_is_reported_as_relay_not_verified(self):
        self.enable()
        node = {'name': 'TLS', 'type': 'trojan', 'server': AGENT, 'port': 20999, 'password': 'inner-secret'}
        with self.assertRaises(private.RelayNotVerified):
            relay_privacy.protect_subscription(self.control, yaml.safe_dump({'proxies': [node]}),
                                                {'TLS': {'settings': {'relay_host_id': self.host}}})

    def test_partial_refresh_omits_unknown_route_and_keeps_other_nodes_without_raw_fallback(self):
        private.save(self.control,self.host,{'state':'unknown','generation':'a'*32})
        blocked={'name':'Moscow TUIC','type':'tuic','server':AGENT,'port':20005,'uuid':'inner-user','password':'inner-secret'}
        healthy={'name':'Germany','type':'tuic','server':'192.0.2.5','port':443,'uuid':'healthy-user','password':'healthy-secret'}
        config={'proxies':[blocked,healthy], 'proxy-groups':[
            {'name':'VPN','type':'fallback','proxies':['Moscow TUIC','Germany'],'url':'https://example.com','interval':30},
            {'name':'Only Moscow','type':'fallback','proxies':['Moscow TUIC'],'url':'https://example.com','interval':30}],
            'rules':['DOMAIN,example.org,Only Moscow','MATCH,VPN']}
        selections={'Moscow TUIC':{'settings':{'relay_host_id':self.host}}}
        unavailable=set()
        result=yaml.safe_load(relay_privacy.protect_subscription(self.control,yaml.safe_dump(config),selections,unavailable=unavailable))
        self.assertEqual(result['proxies'],[healthy])
        self.assertEqual(result['proxy-groups'][0]['proxies'],['Germany'])
        self.assertEqual(result['proxy-groups'][1],{'name':'Only Moscow','type':'select','proxies':['REJECT']})
        self.assertEqual(result['rules'],config['rules'])
        self.assertEqual(unavailable,{'Moscow TUIC'})
        self.assertEqual(config['proxies'][0],blocked)
        self.assertEqual(private.record(self.control,self.host)['state'],'unknown')
        self.assertFalse(self.agent.calls)
        with self.assertRaises(private.RelayNotVerified):relay_privacy.protect_subscription(self.control,yaml.safe_dump(config),selections)

    def test_partial_refresh_prunes_dependent_dialers_and_does_not_weaken_empty_groups(self):
        config={'proxies':[{'name':'carrier'},{'name':'snell','dialer-proxy':'carrier'},{'name':'nested','dialer-proxy':'snell'},{'name':'healthy'}],
                'proxy-groups':[{'name':'VPN','type':'fallback','proxies':['nested','healthy']},{'name':'Private','type':'url-test','proxies':['snell']} ]}
        self.assertEqual(relay_privacy.omit_unavailable_nodes(config,{'carrier'}),{'carrier','snell','nested'})
        self.assertEqual(config['proxies'],[{'name':'healthy'}])
        self.assertEqual(config['proxy-groups'][1],{'name':'Private','type':'select','proxies':['REJECT']})

    def test_partial_refresh_omits_stale_policy_but_recovers_when_policy_is_verified(self):
        self.enable()
        node={'name':'TLS','type':'trojan','server':AGENT,'port':20999,'password':'inner-secret'}
        text=yaml.safe_dump({'proxies':[node],'proxy-groups':[{'name':'VPN','type':'select','proxies':['TLS']}]})
        selections={'TLS':{'settings':{'relay_host_id':self.host}}};unavailable=set()
        result=yaml.safe_load(relay_privacy.protect_subscription(self.control,text,selections,unavailable=unavailable))
        self.assertEqual(result['proxies'],[]);self.assertEqual(unavailable,{'TLS'})
        node['port']=20005;unavailable=set()
        restored=yaml.safe_load(relay_privacy.protect_subscription(self.control,yaml.safe_dump({'proxies':[node]}),selections,unavailable=unavailable))
        self.assertEqual(len(restored['proxies']),2);self.assertEqual(unavailable,set())

    def test_shadowsocks_udp_requires_both_destinations_in_protected_policy(self):
        self.enable()
        route = self.control.read()['routes'][0]
        node = {'name': 'SS', 'type': 'ss', 'server': AGENT, 'port': route['listen_port'],
                'cipher': 'aes-128-gcm', 'password': 'inner-secret', 'udp': True}
        with self.assertRaises(private.RelayNotVerified):
            relay_privacy.protect_subscription(self.control, yaml.safe_dump({'proxies': [node]}),
                                                {'SS': {'settings': {'relay_host_id': self.host}}})

    def test_failed_recheck_revokes_previous_readiness(self):
        self.enable()
        self.probe.side_effect = OSError('path failed')
        with self.assertRaises(ValueError): self.enable()
        with self.assertRaises(ValueError): private.active(self.control, self.host)
        self.assertEqual(private.record(self.control, self.host)['state'], 'unknown')

    def test_unverified_udp_does_not_block_independently_authenticated_tcp_export(self):
        import relay_ingress
        registry = self.control.read()
        route = registry['routes'][0]
        route['auth'] = relay_ingress.provision(self.control, route)
        self.control.write(registry)
        private.save(self.control, self.host, {'state': 'unknown', 'generation': 'a'*32})
        node = {'name': 'TLS', 'type': 'trojan', 'server': AGENT, 'port': route['listen_port'], 'password': 'inner-secret'}
        selections = {'TLS': {'settings': {'relay_host_id': self.host}}}
        config = {'proxies': [node], 'proxy-groups': [{'name': 'VPN', 'type': 'select', 'proxies': ['TLS']}]}
        text = relay_privacy.protect_subscription(self.control, yaml.safe_dump(config), selections)
        unavailable=set()
        self.assertEqual(relay_privacy.protect_subscription(self.control,yaml.safe_dump(config),selections,unavailable=unavailable),text)
        self.assertEqual(unavailable,set())
        result = yaml.safe_load(relay_ingress.protect_subscription(self.control, text, selections))
        inner, helper = result['proxies']
        self.assertEqual(inner['dialer-proxy'], helper['name'])
        self.assertEqual((helper['type'], helper['tls']), ('http', True))
        self.assertEqual(helper['fingerprint'], PIN)
        self.assertFalse(helper['skip-cert-verify'])
        self.assertEqual((helper['server'], helper['port']), (AGENT, route['listen_port']))
        self.assertIn('password', helper)
        self.assertEqual(inner['password'], 'inner-secret')
        self.assertEqual(result['proxy-groups'], config['proxy-groups'])
        for transport, kind in (('tcp', 'trojan'), ('udp', 'tuic')):
            with self.subTest(transport=transport):
                registry['routes'][0].pop('auth', None)
                registry['routes'][0]['transport'] = transport
                self.control.write(registry)
                blocked = {'proxies': [dict(node, type=kind)]}
                with self.assertRaises(private.RelayNotVerified):
                    relay_privacy.protect_subscription(self.control, yaml.safe_dump(blocked), selections)

    def test_disable_fences_remote_and_erases_keys_before_raw_export_is_allowed(self):
        self.enable()
        self.payload.update(enabled=False, expected_revision=self.control.read()['revision'])
        with patch.object(private.port_allocation, 'release_prefix') as release:
            private.perform(self.api, self.payload, 'd'*32)
        self.assertIsNone(self.agent.profile)
        self.assertIsNone(private.active(self.control, self.host))
        self.assertFalse((private.root(self.control)/('a'*32)).exists())
        self.assertEqual(private.record(self.control, self.host)['state'], 'disabled')
        release.assert_called_once_with('relay-private:'+'a'*32+':')

    def test_restricted_native_export_and_host_deletion_cannot_bypass_protection(self):
        self.enable()
        import relay_connections
        with self.assertRaises(ValueError): relay_connections.direct_result(self.control, 'wg', {'relay_host_id': self.host}, {'config': ''})
        with self.assertRaises(ValueError): self.control.delete_host({'host_id': self.host}, 'd'*32)

if __name__ == '__main__': unittest.main()
