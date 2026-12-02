"""Component rehearsal with the real clean peer, host transport, budget journal and settlement.

Socketpair replaces the isolated TLS link. Route admission, bootstrap peer and filesystem
ownership are test inputs. Physical SDK execution requires separate admission.
"""
import hashlib
import http.client
import json
import os
from dataclasses import replace
from pathlib import Path
import socket
import time
from types import SimpleNamespace

import pytest

from herdr import host_configuration, host_model_transport as transport
from herdr.evidence import canonical, digest
from tests.herdr.test_host_model_transport import prepared
from tests.herdr.test_offline_provider import load


def model_only_factory(tmp_path):
    # This component test has no code validation task. Use the existing explicit
    # baseline-omission contract; the model transport and budget remain real.
    from herdr.check_runner import CheckEnvironment
    from herdr.work_contract_host import HostWorkContractFactory
    from tests.herdr.test_security import grant
    from test_work_cycle import setup, trusted_git
    from herdr.evidence import binding
    _, root, plan, log = setup(tmp_path, baseline_policy='host-approved-omission',
                               baseline_omission_reason='model transport component only')
    binary = Path('/usr/bin/true').resolve(strict=True)
    manifest = ((str(binary), hashlib.sha256(binary.read_bytes()).hexdigest()),)
    profile = CheckEnvironment('model-component', manifest, (str(binary),))
    approved = replace(grant(root), identity=plan.identity)
    plan = replace(plan, grant_sha256=approved.hash, environment_sha256=profile.hash)
    task = dict(id=plan.identity.task_id, run_token=plan.identity.run_token,
                fencing_token=plan.identity.fencing_token, idempotency_key='fixture')
    storage = tmp_path / 'home/.local/state/herdr-clean/work-contracts' / digest(binding(task)) / 'checks'
    factory = HostWorkContractFactory(approve=lambda **kw: plan, environment=profile,
                                      storage=storage, audit_log=log, git=trusted_git(root))
    return factory, root, plan, approved, log


@pytest.mark.parametrize('lose_second', [False, True])
def test_clean_peer_and_host_ledger(tmp_path, monkeypatch, lose_second):
    envelope = load('clean_envelope.py')
    provider = load('offline_provider.py')
    tools = [{'type': 'function', 'function': {'name': name}}
             for name in ('read_file', 'herdr_delegate_child')]
    monkeypatch.setattr(envelope, 'HOME', tmp_path / 'home')
    storage = envelope.HOME / '.local/state/herdr-clean'
    factory, owner, first, body, allocation = prepared(
        tmp_path, monkeypatch, tools=tools, build_factory=model_only_factory, storage=storage)
    identity = owner.launch.identity.to_json()
    monkeypatch.setattr(envelope, 'CONSUMER', identity['consumer'])
    task = dict(identity, id=identity['task_id'], idempotency_key='fixture')
    proof = {'root_task': task['id'], 'max_operations': 2}
    bundle = {'version': 2}
    proof['bundle_sha256'] = digest(bundle)
    model = json.loads(body)['model']
    route = SimpleNamespace(decision_sha256=digest('route'), attempt=1,
                            selected_provider='nous', selected_model=model,
                            budget_allocation_id=allocation.allocation_id)
    def authorize(**request):
        assert request == {'identity': owner.launch.identity, 'provider': 'nous', 'model': model}
    route.authorize_identity = authorize
    factory.host_admission = {'definition': {'managed_routing': {}}}
    factory.issued_work_route = route
    factory.managed_work_route = lambda *a, **k: route
    owner.launch._published_bootstrap_receipt = SimpleNamespace(peer_pid=123, process_start_ticks=456,
                                                              proof_sha256=digest('test bootstrap'))
    monkeypatch.setattr(transport, '_fresh_clean_transport', lambda *args: True)
    monkeypatch.setattr(transport, '_clean_authority', lambda *args: proof)
    monkeypatch.setattr(envelope, 'ROOT', tmp_path)
    monkeypatch.setattr(transport, '_CLEAN_RECEIPTS', tmp_path / 'fixture-receipts')
    def read_config(path):
        if Path(path) == Path('/etc/herdr/clean-fixture-admission.json'):
            return proof
        assert path.parent == transport._CLEAN_RECEIPTS
        return json.loads(path.read_bytes())
    monkeypatch.setattr(host_configuration, '_read_configuration', read_config)
    original_write = envelope.write
    monkeypatch.setattr(envelope, 'write', lambda path, data, **kw:
                        original_write(path, data, owner=os.geteuid(), **kw))
    monkeypatch.setattr(envelope, 'import_harness', lambda name: provider)
    monkeypatch.setattr(envelope, 'fixture_catalogue', lambda *args: {model: 65536})
    proposal = {'task_seed': {'workspace': '/test-work'}, 'workspace_files': ['input']}
    now = int(time.time())
    admission = {'version': 1, 'nonce': 'a'*32, 'bundle_sha256': digest(bundle),
                 'started_epoch': now, 'deadline_epoch': now + envelope.CAPS['envelope_seconds']}
    handler, peer, observed = envelope.fixture_handler(proposal, {}, admission, bundle, digest(proof))
    def local_http(bearer, payload, seconds, *, fixture_intent, fixture_challenge):
        if lose_second and peer.intents:
            return {'kind': 'unknown', 'http_status': None, 'error_type': 'TimeoutError'}
        raw = transport._json(payload)
        headers = ['POST /v1/chat/completions HTTP/1.0', 'Host: localhost',
                   'Authorization: Bearer ' + bearer, 'Content-Length: ' + str(len(raw)),
                   'X-Herdr-Fixture-Intent: ' + fixture_intent,
                   'X-Herdr-Fixture-Challenge: ' + fixture_challenge]
        client, server = socket.socketpair()
        with client, server:
            client.sendall(('\r\n'.join(headers) + '\r\n\r\n').encode() + raw)
            handler(server, ('127.0.0.1', 0), None)
            resp = http.client.HTTPResponse(client)
            resp.begin()
            assert resp.status == 200 and not observed['errors']
            return {'kind': 'http_response', 'http_status': resp.status, 'body': json.loads(resp.read())}
    monkeypatch.setattr(transport, '_perform_http', local_http)
    def send(header, raw):
        answer = transport.execute_host_model(owner, header, raw)
        result = factory.budget_effect(owner.launch.identity, owner.launch.grant.hash, 'returned',
                                       {'operation_id': header['operation_id']})
        return answer, result
    first_answer, settled = send(first, body)
    assert settled['settled']
    request = json.loads(body)
    msg = first_answer['body']['choices'][0]['message']
    request['messages'].extend([msg, {'role': 'tool', 'content': 'sample',
                                      'tool_call_id': msg['tool_calls'][0]['id']}])
    body2 = canonical(request)
    start = {'request_id': 'sdk:transport:two', 'provider': 'nous', 'model': model,
             'api_mode': 'chat_completions', 'base_url': transport.ENDPOINT,
             'request_sha256': digest(request), 'request_bytes': len(body2), 'output_tokens': 50}
    operation = factory.budget_effect(owner.launch.identity, owner.launch.grant.hash, 'start', start)
    second = dict(first, operation_id=operation['operation_id'], request_id=start['request_id'],
                  body_sha256=start['request_sha256'], body_bytes=len(body2))
    _, result = send(second, body2)
    assert result['settled'] == (not lose_second)
    with factory.budget_authority._serialized():
        records = list(factory.budget_authority._state()['operations'].values())
    monkeypatch.setattr(envelope, 'budgets', lambda _: ({'allocation': {
        'lineage_key': allocation.lineage_key, 'allocation_id': allocation.allocation_id}}, {}))
    report = envelope.observe_settled_pair(bundle, task)
    def observe():
        return envelope.settled_sdk_pair(records, allocation.allocation_id, task,
                                         factory.storage / 'model-transport', proof)
    if lose_second:
        assert report is None and not peer.complete
        assert sum(op['started'] and op['usage'] is None for op in records) == 1
        return
    assert report == observe()
    assert len({row['settlement_sha256'] for row in report['settlements']}) == 2
    assert peer.complete and observed['managed_operations'] == 2
    assert {row['operation_id'] for row in report['settlements']} == {first['operation_id'], second['operation_id']}
    assert {row['intent_sha256'] for row in report['settlements']} == peer.intents
    records[1]['usage']['proof_sha256'] = '0'*64
    with pytest.raises(envelope.Denied, match='settlement'):
        observe()
