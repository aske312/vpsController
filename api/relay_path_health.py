"""Conservative, address-scoped evidence of sustained network filtering.

This is a symptom classification, not attribution to a particular middlebox.
Only controller-run media + correlated UDP tests contribute evidence.
"""
import hashlib
import json
import math
import re
import time

from application_operation import atomic_json

TTL = 3600


def signature(control, host, address):
    return hashlib.sha256(json.dumps([control.origin, host['certificate_sha256'], address]).encode()).hexdigest()


def read(control, identity):
    try:
        value = json.loads((control.root / 'path-health' / (identity + '.json')).read_text())
        if not isinstance(value, dict) or value.get('schema') != 1 or not isinstance(value.get('samples'), list) or len(value['samples']) > 8:
            return {}
        for sample in value['samples']:
            if (not isinstance(sample, dict) or type(sample.get('at')) not in (int, float)
                    or not math.isfinite(sample['at']) or not 0 <= sample['at'] <= 253402300799
                    or sample.get('state') not in ('ready', 'filtered', 'unknown')
                    or not isinstance(sample.get('address'), str) or not 1 <= len(sample['address']) <= 253
                    or not isinstance(sample.get('signature'), str) or not re.fullmatch('[a-f0-9]{64}', sample['signature'])):
                return {}
        return value
    except (OSError, ValueError):
        return {}


def observe(control, host, plan, result, *, now=None):
    now = time.time() if now is None else now
    # Snell's known implementation EOFs and UDP-native protocol failures must
    # not be reclassified as TCP network filtering.
    if plan.transport != 'tcp' or plan.client.get('type') == 'snell':
        return
    measurement = result.get('measurement', {})
    correlated = measurement.get('scope') == 'diagnostic_udp_path'
    healthy = correlated and result.get('state') == 'ready' and measurement.get('state') == 'ready'
    sent = measurement.get('sent', 0)
    loss = measurement.get('relay_to_vps_lost', 0)
    filtered = (correlated and result.get('state') == 'failed' and result.get('reason') == 'timeout'
                and 0 < result.get('received_bytes', 0) <= 65536 and sent >= 20
                and loss >= sent * .9 and measurement.get('client_to_relay_lost') == 0
                and all(measurement.get(key) == 0 for key in
                        ('agent_local_drops', 'agent_socket_errors', 'origin_local_drops')))
    record = read(control, host['id'])
    seal = signature(control, host, plan.address)
    samples = [sample for sample in record.get('samples', [])
               if sample.get('signature') == seal and 0 <= now - sample.get('at', 0) <= TTL]
    samples.append({'at': now, 'signature': seal, 'address': plan.address,
                    'state': 'ready' if healthy else 'filtered' if filtered else 'unknown',
                    'received_bytes': result.get('received_bytes', result.get('verified_bytes', 0)),
                    'sent': sent, 'relay_to_vps_lost': loss})
    atomic_json(control.root / 'path-health' / (host['id'] + '.json'),
                {'schema': 1, 'samples': samples[-8:]})


def annotate(control, hosts, *, now=None):
    now = time.time() if now is None else now
    records = {host['id']: read(control, host['id']).get('samples', []) for host in hosts}
    for host in hosts:
        address = host.get('client_address') or control.client(host).host
        seal = signature(control, host, address)
        current = [sample for sample in records[host['id']]
                   if sample.get('signature') == seal and 0 <= now - sample.get('at', 0) <= TTL]
        if not current:
            continue
        # A successful complete check resets the streak. API reachability alone
        # never clears a data-plane failure.
        good = max((s['at'] for s in current if s['state'] == 'ready'), default=0)
        failures = [s for s in current if s['state'] == 'filtered' and s['at'] > good]
        control_ok = False
        for other in hosts:
            if other['id'] == host['id'] or other.get('enabled', True) is False or other.get('state', 'connected') != 'connected':
                continue
            other_seal = signature(control, other, other.get('client_address') or control.client(other).host)
            observations = [s for s in records[other['id']]
                            if s.get('signature') == other_seal and 0 <= now - s.get('at', 0) <= TTL]
            if observations and observations[-1]['state'] == 'ready':
                control_ok = True
                break
        suspected = (len(failures) >= 2 and failures[-1]['at'] - failures[0]['at'] >= 30 and control_ok)
        host['path_health'] = {'state': 'suspected_filtering' if suspected else 'ready' if current[-1]['state'] == 'ready' else 'unconfirmed',
                               'address': address, 'checked_at': failures[-1]['at'] if suspected else current[-1]['at'], 'samples': len(failures),
                               'attribution': 'unconfirmed'}
