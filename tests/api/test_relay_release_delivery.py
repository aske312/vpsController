import base64
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
from tests.api.support import api
import relay_release_delivery as delivery
from relay_client import RelayClient, AgentAPIError


class DeliveryAuthorizationTests(unittest.TestCase):
    def test_controller_configures_source_through_real_pinned_client_admission(self):
        host = {'id':'a'*32, 'token':'s'*48}
        client = RelayClient('https://85.209.155.229:9443', host['token'], hashlib.sha256(b'certificate').hexdigest())
        connection = Mock()
        connection.sock.getpeercert.return_value = b'certificate'
        connection.getresponse.return_value.status = 200
        connection.getresponse.return_value.read.return_value = b'{"configured":true}'
        with patch('relay_client.http.client.HTTPSConnection', return_value=connection):
            delivery.configure(SimpleNamespace(PUBLIC_DOMAIN='panel.example'), host, client)
        method, path, body, headers = connection.request.call_args.args
        self.assertEqual((method, path), ('PUT', '/v1/update-source'))
        self.assertEqual(json.loads(body), delivery.source(SimpleNamespace(PUBLIC_DOMAIN='panel.example'), host))
        self.assertEqual(headers['Authorization'], 'Bearer '+host['token'])
        connection.close.assert_called_once()
        connection.reset_mock()
        connection.sock.getpeercert.return_value = b'wrong certificate'
        with patch('relay_client.http.client.HTTPSConnection', return_value=connection):
            with self.assertRaises(AgentAPIError):
                delivery.configure(SimpleNamespace(PUBLIC_DOMAIN='panel.example'), host, client)
        connection.request.assert_not_called()
        with patch('relay_client.http.client.HTTPSConnection') as transport:
            with self.assertRaises(ValueError): client.request('PUT', '/v1/update-source/other', {})
            transport.assert_not_called()

    def test_only_enabled_registered_nodes_receive_packages_and_tokens_are_domain_separated(self):
        host = {'id':'a'*32, 'token':'synthetic-controller-token', 'enabled':True}
        registry = {'hosts':[host]}
        context = SimpleNamespace(relay_control=lambda:SimpleNamespace(read=lambda:registry))
        token = delivery.credential(host['token'])
        self.assertNotEqual(token, hashlib.sha256(host['token'].encode()).hexdigest())
        self.assertTrue(delivery.authenticate(context, host['id'], 'Bearer '+token))
        for identity, authorization in [(host['id'], None), (host['id'], 'Bearer '+host['token']),
                ('b'*32, 'Bearer '+token), (host['id'], 'Bearer '+'c'*64)]:
            self.assertFalse(delivery.authenticate(context, identity, authorization))
        host['enabled'] = False
        self.assertFalse(delivery.authenticate(context, host['id'], 'Bearer '+token))
        registry['hosts'] = []
        self.assertFalse(delivery.authenticate(context, host['id'], 'Bearer '+token))

    def test_http_endpoint_requires_scoped_node_credential_before_cache_lookup(self):
        host = {'id':'a'*32, 'token':'synthetic-token'}
        control = SimpleNamespace(read=lambda:{'hosts':[host]})
        with patch.object(api, 'relay_control', return_value=control), patch.object(delivery, 'cached', return_value=None) as cached:
            client = TestClient(api.app)
            path = '/relay-agent/releases/stable/metadata'
            self.assertEqual(client.get(path).status_code, 401)
            self.assertEqual(client.get(path+'?token='+delivery.credential(host['token'])).status_code, 401)
            cached.assert_not_called()
            headers = {'X-Relay-ID':host['id'], 'Authorization':'Bearer '+delivery.credential(host['token'])}
            self.assertEqual(client.get(path, headers=headers).status_code, 503)
            host['enabled'] = False
            self.assertEqual(client.get(path, headers=headers).status_code, 401)

    def test_source_configuration_preserves_agent_settings_and_requires_https_domain(self):
        host = {'id':'a'*32, 'token':'synthetic-token'}
        context = SimpleNamespace(PUBLIC_DOMAIN='panel.example')
        value = delivery.source(context, host)
        self.assertEqual(set(value), {'url','host_id','credential'})
        self.assertEqual(value['url'], 'https://panel.example/relay-agent/releases')
        for domain in ('', 'https://panel.example', 'user@panel.example', 'panel.example/other'):
            with self.assertRaises(ValueError): delivery.source(SimpleNamespace(PUBLIC_DOMAIN=domain), host)


@unittest.skipUnless(shutil.which('openssl'), 'OpenSSL required')
class SignedDeliveryCacheTests(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.temp)
        self.api = SimpleNamespace(DATA_DIR=self.root)
        self.repository = self.root/'relay/release-source.git'
        self.repository.mkdir(parents=True)
        key = self.root/'key.pem'
        subprocess.run(['openssl','genpkey','-algorithm','ED25519','-out',str(key)],check=True,capture_output=True)
        public = subprocess.check_output(['openssl','pkey','-in',str(key),'-pubout'])
        self.enterContext(patch.object(delivery, 'PUBLIC_KEY', public))
        self.enterContext(patch.object(delivery, 'KEY', key))
        self.enterContext(patch.object(delivery, 'KNOWN_HOSTS', key))
        self.archive = b'verified-private-package'
        metadata = {'version':'1.6.13','release_version':'v1.6.13','channel':'production',
                    'digest':'sha256:'+hashlib.sha256(self.archive).hexdigest()}
        path = self.root/'metadata'; raw = json.dumps(metadata).encode(); path.write_bytes(raw)
        signature = subprocess.check_output(['openssl','pkeyutl','-sign','-rawin','-inkey',str(key),'-in',str(path)])
        self.envelope = json.dumps({'metadata':base64.b64encode(raw).decode(), 'signature':base64.b64encode(signature).decode()}).encode()

    def remote(self, repository, *args, **kwargs):
        if args[0] == 'fetch': return b''
        if args[-1].endswith('metadata.json'): data = self.envelope
        else: data = self.archive
        return str(len(data)).encode() if args[0] == 'cat-file' else data

    def test_verified_package_is_cached_atomically_and_upstream_outage_keeps_it_available(self):
        with patch.object(delivery, 'git', side_effect=self.remote):
            self.assertTrue(delivery.refresh(self.api))
        self.assertEqual(delivery.latest(self.api)['version'], '1.6.13')
        digest = hashlib.sha256(self.archive).hexdigest()
        self.assertEqual((delivery.location(self.api,'stable')/(digest+'.tar.gz')).read_bytes(), self.archive)
        with patch.object(delivery, 'git', side_effect=OSError('upstream unavailable')):
            self.assertFalse(delivery.refresh(self.api))
        self.assertEqual(delivery.latest(self.api)['version'], '1.6.13')
        self.assertIsNone(delivery.latest(self.api, 'test'))

    def test_tampered_package_and_metadata_are_not_published(self):
        self.archive = b'tampered'
        with patch.object(delivery, 'git', side_effect=self.remote):
            self.assertFalse(delivery.refresh(self.api))
        self.assertIsNone(delivery.latest(self.api))
        envelope = json.loads(self.envelope)
        envelope['signature'] = base64.b64encode(b'x'*64).decode()
        self.envelope = json.dumps(envelope).encode()
        with patch.object(delivery, 'git', side_effect=self.remote):
            self.assertFalse(delivery.refresh(self.api))
        self.assertFalse((delivery.location(self.api,'stable')/'metadata.json').exists())


if __name__ == '__main__': unittest.main()
