import assert from 'node:assert/strict';
import test, { after } from 'node:test';
import { createTestLoader } from "./vite-test-loader.mjs";
const loader = await createTestLoader(import.meta.url);
after(() => loader.close());
const { relayConnection, relaySnapshot, relayClientResult } = await loader.ssrLoadModule('/src/features/network/relay-state.ts');

const connection = { api_version: 1, agent_url: 'https://85.209.155.229:9443', token: 's'.repeat(48), certificate_sha256: 'a'.repeat(64) };
const host = { id: 'b'.repeat(32), name: 'Relay', agent_url: connection.agent_url, certificate_sha256: connection.certificate_sha256, api_version: 1, token_configured: true, state: 'connected', version: '1.0.0', agent_revision: 0, foreign_routes: 0, routes: [] };
const status = { revision: 'c'.repeat(32), hosts: [host], pending: false, origin_ip: '195.14.118.112', origin_hosts: ['195.14.118.112'], targets: [{ transport: 'tcp', port: 443 }] };

test('filtering evidence is validated independently of API reachability', () => {
  const health = {state:'suspected_filtering',address:'1.1.1.1',checked_at:100,samples:2,attribution:'unconfirmed'};
  const value = {...status,hosts:[{...host,path_health:health}]};
  assert.equal(relaySnapshot(value).hosts[0].path_health.state,'suspected_filtering');
  assert.throws(()=>relaySnapshot({...value,hosts:[{...host,path_health:{...health,checked_at:NaN}}]}));
  assert.throws(()=>relaySnapshot({...value,hosts:[{...host,path_health:{...health,attribution:'confirmed'}}]}));
});

test('disabled data plane and exact activation recovery preserve the host contract', () => {
  const route = {id:'pro-'+'d'.repeat(32),host_id:host.id,transport:'tcp',listen_port:20001,target_ip:status.origin_ip,target_port:443,state:'disabled',sessions:0,target_verified:false};
  const disabled = {...status,hosts:[{...host,enabled:false,routes:[route]}]};
  assert.equal(relaySnapshot(disabled).hosts[0].routes[0].state,'disabled');
  assert.equal(relaySnapshot(disabled).hosts[0].enabled,false);
  const offline = {...disabled,hosts:[host,{...disabled.hosts[0],id:'f'.repeat(32),state:'unknown',routes:[{...route,host_id:'f'.repeat(32)}]}]};
  assert.equal(relaySnapshot(offline).hosts.length,2);
  assert.equal(relaySnapshot(offline).hosts[1].routes[0].state,'disabled');
  assert.throws(()=>relaySnapshot({...offline,hosts:[{...offline.hosts[1],enabled:true}]}));
  assert.throws(()=>relaySnapshot({...offline,hosts:[{...offline.hosts[1],routes:[{...offline.hosts[1].routes[0],state:'listening'}]}]}));
  const pending = {...disabled,pending:true,recovery:{action:'activation',enabled:false,host_id:host.id,operation_id:'e'.repeat(32),error:'response_unknown'}};
  assert.equal(relaySnapshot(pending).recovery.action,'activation');
  assert.throws(()=>relaySnapshot({...pending,recovery:{...pending.recovery,enabled:'false'}}));
  assert.throws(()=>relaySnapshot({...disabled,hosts:[{...host,enabled:'false'}]}));
});

test('Relay security keeps legacy exposure explicit and rejects credential leaks', () => {
  const security = {state:'legacy_exposed',controller_ip:status.origin_ip,api_source_restricted:true,unauthenticated_external_routes:['legacy']};
  const route = {id:'pro-'+'d'.repeat(32),host_id:host.id,transport:'tcp',listen_port:20001,target_ip:'104.16.1.2',target_port:443,state:'listening',target_verified:false,auth:{type:'tls-connect',username:'fixture_username',credential_id:'e'.repeat(32)}};
  const value = {...status,hosts:[{...host,security,routes:[route]}]};
  assert.equal(relaySnapshot(value).hosts[0].security.state,'legacy_exposed');
  for(const changed of [{state:'safe'},{controller_ip:null},{api_source_restricted:false},{unauthenticated_external_routes:['../bad'] }]) assert.throws(()=>relaySnapshot({...status,hosts:[{...host,security:{...security,...changed}}]}));
  for(const changed of [{password:'private'},{password_sha256:'a'.repeat(64)},{credential_id:'invalid'}])assert.throws(()=>relaySnapshot({...value,hosts:[{...value.hosts[0],routes:[{...route,auth:{...route.auth,...changed}}]}]}));
});

test('Relay country override accepts ISO countries and automatic mode',()=>{
 for(const code of ['DE','US',''])assert.equal(relaySnapshot({...status,hosts:[{...host,country_code_override:code}]}).hosts[0].country_code_override,code);
 for(const code of ['ZZ','EU','de','Germany',null,42])assert.throws(()=>relaySnapshot({...status,hosts:[{...host,country_code_override:code}]}));
});

test('minute statistics and shared budgets allow larger pools but reject invalid observations', () => {
  const route = { id: 'pro-'+'d'.repeat(32), host_id: host.id, transport: 'udp', listen_port: 20001, target_ip: status.origin_ip, target_port: 443, state: 'listening', target_verified: false, sessions: 300 };
  const diagnostics = { sent_packets: 100, received_packets: 90, dropped_packets: 0, last_sent_at: 100, last_received_at: 100, last_error_at: null, last_error: null, error_counts: {}, return_state: 'no_return', no_return_sessions: 300, udp_receive_budget_bytes: 536870912, udp_receive_budget_used_bytes: 1024, session_budget_used: 300, session_budget_limit:4096, interval: { seconds:60, errors:1, dropped_packets:1, new_sessions:300, error_counts:{session_limit:1} } };
  const snapshot = changed => ({ ...status, hosts:[{ ...host, routes:[{...route, diagnostics:{...diagnostics,...changed}}] }] });
  assert.equal(relaySnapshot(snapshot({})).hosts[0].routes[0].diagnostics.no_return_sessions,300);
  for (const changed of [{session_budget_used:4097},{udp_receive_budget_used_bytes:536870913},{no_return_sessions:65537},{interval:{...diagnostics.interval,seconds:61}},{interval:{...diagnostics.interval,errors:2}}]) assert.throws(()=>relaySnapshot(snapshot(changed)));
});

test('private transport observation cannot expose keys or accept invented readiness', () => {
  const snapshot = private_transport => ({ ...status, hosts: [{ ...host, private_transport }] });
  const value = { state: 'ready', generation: 'a'.repeat(32), verified_at: 123456 };
  assert.equal(relaySnapshot(snapshot(value)).hosts[0].private_transport, value);
  for (const changed of [{ state: 'encrypted' }, { generation: '../private' }, { verified_at: -1 }, { password: 'private' }, { targets: [] }]) {
    assert.throws(() => relaySnapshot(snapshot({ ...value, ...changed })));
  }
});

test('profile preparation failures are explicit and reject unknown reasons', () => {
  const profile = { id: 'abcdef123456', name: 'Phone', channels: [], relay_failures: [{ host_id: host.id, reason: 'preparation_failed' }] };
  assert.equal(relaySnapshot({ ...status, profiles: [profile] }).profiles[0].relay_failures.length, 1);
  assert.throws(() => relaySnapshot({ ...status, profiles: [{ ...profile, relay_failures: [{ host_id: host.id, reason: 'raw agent output' }] }] }));
  assert.throws(() => relaySnapshot({ ...status, hosts: [{ ...host, profile_failures: -1 }] }));
});

test('release discovery and manual update results require known states and verified metadata', () => {
  const agent_release = { state: 'outdated', version: '1.5.0', digest: 'sha256:'+'a'.repeat(64) };
  const snapshot = fields => ({ ...status, hosts: [{ ...host, ...fields }] });
  assert.equal(relaySnapshot(snapshot({ agent_release, agent_update: { state: 'queued', polling: true } })).hosts[0].agent_release.state, 'outdated');
  for (const change of [{ digest: 'missing' }, { version: 'latest' }, { state: 'verified by HTTP 200' }]) assert.throws(() => relaySnapshot(snapshot({ agent_release: { ...agent_release, ...change } })));
  assert.throws(() => relaySnapshot(snapshot({ agent_update: { state: 'raw command output' } })));
});

test('optional Agent update status stays compatible with old agents and rejects unknown state', () => {
  assert.equal(relaySnapshot(status).hosts[0].updates, undefined);
  const updates = { enabled: true, interval_hours: 24, state: 'updated', version: '1.2.0' };
  assert.equal(relaySnapshot({ ...status, hosts: [{ ...host, updates }] }).hosts[0].updates.state, 'updated');
  assert.throws(() => relaySnapshot({ ...status, hosts: [{ ...host, updates: { ...updates, state: 'raw command output' } }] }));
  assert.throws(() => relaySnapshot({ ...status, hosts: [{ ...host, updates: { ...updates, enabled: 'yes' } }] }));
});

test('client tests and loss evidence reject malformed counters and states before rendering', () => {
  const route = { id: 'pro-' + 'a'.repeat(32), host_id: host.id, transport: 'udp', listen_port: 20001, target_ip: status.origin_ip, target_port: 443, state: 'listening', target_verified: false };
  const device = { id: 'b'.repeat(32), state: 'awaiting_client', reason: 'awaiting_client', created_at: 1000, expires_at: 1600, consumer_id: 'mihomo:p:c', vantage_point: 'client', verification: 'client_report_with_udp_witness' };
  const snapshot = data => ({ ...status, hosts: [{ ...host, routes: [{ ...route, device_test: data }] }] });
  assert.equal(relaySnapshot(snapshot(device)).hosts[0].routes[0].device_test.state, 'awaiting_client');
  for (const changed of [{ state: 'fake verified' }, { created_at: NaN }, { measurement: { state: 'ready', reason: 'udp_verified', sent: 100, loss_percent: -1 } }, { measurement: { state: 'ready', reason: 'udp_verified', rtt_ms: {} } }]) assert.throws(() => relaySnapshot(snapshot({ ...device, ...changed })));
});
test('connection import requires a complete explicit API v1 identity', () => {
  assert.deepEqual(relayConnection(JSON.stringify(connection)), connection);
  for (const changed of [{ api_version: 2 }, { token: '' }, { certificate_sha256: '' }, { agent_url: 'http://85.209.155.229:9443' }]) assert.throws(() => relayConnection(JSON.stringify({ ...connection, ...changed })));
});
test('relay state rejects secrets, malformed counters and false readiness', () => {
  assert.deepEqual(relaySnapshot(status), status);
  for (const changed of [{ token: connection.token }, { agent_revision: null }, { state: 'running' }, { foreign_routes: -1 }]) assert.throws(() => relaySnapshot({ ...status, hosts: [{ ...host, ...changed }] }));
  const route = { id: 'pro-'+'d'.repeat(32), host_id: host.id, transport: 'udp', listen_port: 20001, target_ip: status.origin_ip, target_port: 8444, state: 'listening', target_verified: false };
  assert.equal(relaySnapshot({ ...status, hosts: [{ ...host, routes: [route] }] }).hosts[0].routes[0].target_verified, false);
  for (const changed of [{ target_verified: true }, { sent_bytes: -1 }, { listen_port: 443 }]) assert.throws(() => relaySnapshot({ ...status, hosts: [{ ...host, routes: [{ ...route, ...changed }] }] }));
  assert.throws(() => relaySnapshot({ ...status, hosts: [{ ...host, state: 'unknown', routes: [route] }] }));
});
test('automatic client delivery requires a complete native result and valid variants', () => {
  const result = { config: 'native config', filename: 'phone.conf' };
  assert.equal(relayClientResult(result), result);
  const variant = { id: 'direct', name: 'VLESS', filename: 'phone.txt', config: 'vless://native' };
  assert.equal(relayClientResult({ ...result, profiles: [variant] }).profiles[0], variant);
  for (const value of [null, {}, { config: '' }, { ...result, filename: '../secret' }, { ...result, profiles: {} },
    { ...result, profiles: [variant, variant] }, { ...result, profiles: [{ ...variant, config: {} }] }]) assert.throws(() => relayClientResult(value));
  for (const client_address of [null, {}, '', 'a'.repeat(254)]) assert.throws(() => relaySnapshot({ ...status, hosts: [{ ...host, client_address }] }));
  assert.equal(relaySnapshot({ ...status, hosts: [{ ...host, client_address: 'relay.example' }] }).hosts[0].client_address, 'relay.example');
});

test('recovery metadata names the exact pending Relay without exposing credentials', () => {
  const recovery = { operation_id:'e'.repeat(32),host_id:host.id,action:'put',transport:'udp',listen_port:20001,target_ip:status.origin_ip,target_port:51831,error:'response_unknown' };
  assert.equal(relaySnapshot({...status,pending:true,recovery}).recovery.host_id,host.id);
  for (const changed of [{operation_id:''},{action:'replay'},{listen_port:22},{error:'raw secret'}]) assert.throws(()=>relaySnapshot({...status,pending:true,recovery:{...recovery,...changed}}));
  assert.throws(()=>relaySnapshot({...status,pending:false,recovery}));
});
