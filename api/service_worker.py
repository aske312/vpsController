"""Execute a managed service action outside the lifetime of its HTTP request."""
from __future__ import annotations

import os
import json
from pathlib import Path
import sys
from fastapi import HTTPException

import application_operation as operations


def execute(api, service_id: str, action: str, identity: str, unit: str) -> bool:
    return execute_operation(api, f"service-action:{service_id}:{action}",
                             lambda: api.perform_service_action(service_id, api.ServiceAction(action=action)), identity, unit)


def execute_operation(api, name: str, perform, identity: str, unit: str) -> bool:
    identity = operations.operation_id(identity)
    with operations.mutation_lock(api.DATA_DIR):
        stored = operations.read(api.DATA_DIR / "operations" / f"{identity}.json")
        if stored.get("action") != name or stored.get("unit") != unit:
            raise operations.OperationConflict("Service command does not match admission")
        if stored.get("state") in operations.TERMINAL:
            return stored["state"] == "succeeded"
        started = stored["started_at"]
        parts = name.split(':')
        if parts[0] == 'service-action' and len(parts) == 3 and hasattr(api, 'managed_services'):
            definition = api.managed_services().get(parts[1])
            if definition:
                try: stored['runtime_before'] = api.observe_service(definition['unit']).get('execution', {})
                except Exception: stored['runtime_before'] = {}
                stored['affected_components'] = [parts[1]]
                operations.atomic_json(api.DATA_DIR / 'operations' / (identity + '.json'), stored)
        operations.write_status(api.DATA_DIR, api.ACTION_FILE, name, "running", 10,
                                "Проверка условий выполнения", started, identity, unit)
        try:
            # Recheck ownership and the recovery path at execution time.
            import diagnostic_context as tracing
            context = tracing.current.set({**tracing.snapshot(), 'operation_id': identity})
            try: perform()
            finally: tracing.current.reset(context)
        except Exception as exc:
            message = "Операция не завершена успешно; проверьте диагностику и состояние перед повтором"
            if isinstance(exc, HTTPException) and 400 <= exc.status_code < 500 and isinstance(exc.detail, str) and exc.detail.strip():
                # These are the same public validation messages returned by the
                # synchronous API. Never publish arbitrary exception/command text.
                message = exc.detail.strip()[:1000]
                api.logger.warning("Managed operation rejected: %s (HTTP %s)", identity, exc.status_code)
            else:
                api.logger.exception("Managed service operation failed: %s", identity)
            operations.write_status(api.DATA_DIR, api.ACTION_FILE, name, "failed", 10,
                                    message,
                                    started, identity, unit, health_check=postcheck(api, name))
            return False
        operations.write_status(api.DATA_DIR, api.ACTION_FILE, name, 'running', 95,
                                'Проверка результата операции', started, identity, unit, stage='health_check')
        health = postcheck(api, name)
        if stored.get('affected_components'):
            component = stored['affected_components'][0]
            definition = api.managed_services().get(component)
            try: after = api.observe_service(definition['unit']).get('execution', {}) if definition else {}
            except Exception: after = {}
            before = stored.get('runtime_before', {})
            with operations.locked(api.DATA_DIR):
                current = operations.read(api.DATA_DIR / 'operations' / (identity + '.json'))
                current['runtime_after'] = after
                if before != after: current['runtime_changed_components'] = [component]
                operations.atomic_json(api.DATA_DIR / 'operations' / (identity + '.json'), current)
        operations.write_status(api.DATA_DIR, api.ACTION_FILE, name, "succeeded", 100,
                                "Результат операции подтверждён", started, identity, unit, health_check=health)
        return True


def postcheck(api, name):
    try:
        import diagnostic_checks
        return diagnostic_checks.operation_health(api, name)
    except Exception:
        return {'state': 'unknown', 'checks': []}


def apply_network_request(api, name: str, path: Path, digest: str, identity: str):
    payload = operations.load_payload(api.DATA_DIR, identity, path, digest)
    if name != "dns-recover":
        api.check_network_revision(name, payload)
    if name == "dns-settings":
        settings = api.DnsSettingsUpdate.model_validate(payload)
        api.require_dns_management(settings)
        from dns_transaction import configure
        configure(api, settings)
    elif name == "dns-recover":
        from dns_transaction import recover
        recover(api)
    elif name == "network-settings":
        api.update_network_endpoints(api.NetworkEndpointSettings.model_validate(payload))
    elif name == "network-delete":
        if payload["kind"] not in {"cdn", "tls_relay", "udp_relay"}:
            raise ValueError("Invalid route kind")
        api.delete_network_endpoint(payload["kind"], payload["domain"])
    else:
        raise ValueError("Unknown network operation")


def apply_relay_request(api, name, path, digest, identity):
    payload = operations.load_payload(api.DATA_DIR, identity, path, digest)
    operations.require_recovery_clear(api.DATA_DIR, name)
    control = api.relay_control()
    if name == 'relay-host-save':
        control.save_host(api.RelayHostSettings.model_validate(payload).model_dump())
    elif name == 'relay-host-activation':
        from relay_activation import perform
        api.RelayActivation.model_validate({key: payload[key] for key in ('enabled', 'expected_revision')})
        perform(control, payload, identity)
    elif name == 'relay-reconnect':
        control.save_host(api.RelayHostSettings.model_validate(payload).model_dump(), reconnect=True)
    elif name == 'relay-host-delete':
        control.delete_host(payload, identity)
    elif name == 'relay-address-delete':
        control.exclude_address(payload)
    elif name == 'relay-route-create':
        settings = api.RelayRouteSettings.model_validate(payload)
        if {'transport': settings.transport, 'port': settings.target_port} not in api.relay_targets():
            raise ValueError('Публичный listener протокола не подтверждён')
        control.mutate_route(payload, identity)
    elif name == 'relay-route-delete':
        control.mutate_route(payload, identity, delete=True)
    elif name == 'relay-reconcile':
        control.reconcile()
    elif name == 'relay-resume':
        settings = api.RelayRecoverySettings.model_validate(payload)
        control.resume(settings.pending_operation_id)
    elif name == 'relay-route-check':
        api.perform_relay_probe(payload)
    elif name == 'relay-path-check':
        import relay_path_probe
        relay_path_probe.perform(api, payload)
    elif name == 'relay-agent-update':
        api.RelayAgentUpdate.model_validate({key: payload[key] for key in ('version', 'digest', 'expected_revision')})
        api.relay_update.perform(api, payload, identity)
    elif name == 'relay-private-transport':
        from relay_private_transport import PrivateTransportError, perform
        api.RelayPrivateTransport.model_validate({key: payload[key] for key in ('enabled', 'expected_revision')})
        try:
            perform(api, payload, identity)
        except PrivateTransportError as exc:
            raise HTTPException(409, str(exc)) from None
    elif name == 'relay-device-test-start':
        api.relay_device_test.start(api, payload, identity)
    elif name == 'relay-device-test-report':
        payload['report'] = api.RelayDeviceReport.model_validate(payload['report']).model_dump()
        api.relay_device_test.accept(api, payload)
    elif name == 'relay-device-test-cancel':
        api.relay_device_test.cancel(api, payload)
    elif name in ('relay-client-create', 'relay-client-resume'):
        api.relay_client_creation.perform(api, payload, identity, resume_id=payload.get('result_id'))
    else:
        raise ValueError('Unknown relay operation')


if __name__ == "__main__":
    import main as api

    identity = os.environ["VPS_CONTROL_OPERATION_ID"]
    unit = os.environ["VPS_CONTROL_OPERATION_UNIT"]
    if sys.argv[1] == '--native-client':
        path, digest = sys.argv[2:4]
        def create_native():
            operations.require_recovery_clear(api.DATA_DIR, 'native-client-create')
            payload = operations.load_payload(api.DATA_DIR, identity, Path(path), digest)
            api.native_client_creation.perform(api, payload, identity)
        success = execute_operation(api, 'native-client-create', create_native, identity, unit)
    elif sys.argv[1] == '--relay':
        name, path, digest = sys.argv[2:5]
        success = execute_operation(api, name, lambda: apply_relay_request(api, name, Path(path), digest, identity), identity, unit)
    elif sys.argv[1] == "--network":
        name, path, digest = sys.argv[2:5]
        success = execute_operation(api, name, lambda: apply_network_request(api, name, Path(path), digest, identity), identity, unit)
    elif sys.argv[1] == "--automation-recover":
        from automation_transaction import recover

        success = execute_operation(api, "automation-recover", lambda: recover(api.AUTOMATION_FILE), identity, unit)
    elif sys.argv[1] == "--automation":
        from automation_transaction import configure

        settings = api.AutomationSettings.model_validate(json.loads(sys.argv[2])).model_dump()
        script = api.INSTALL_DIR / "scripts" / "vps-control.sh"
        command = ["/bin/bash", str(script)] if script.exists() else [api.CONTROL_COMMAND]
        success = execute_operation(api, "automation-config",
            lambda: configure(settings, api.AUTOMATION_FILE, command), identity, unit)
    else:
        success = execute(api, sys.argv[1], sys.argv[2], identity, unit)
    sys.exit(0 if success else 1)
