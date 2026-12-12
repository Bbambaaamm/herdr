"""Focused offline migration contract regression tests; never invoke Hermes."""
from types import SimpleNamespace
import pytest
from herdr import hermes_sdk_migration as m


def middleware(agent, *, function_name, function_args, effective_task_id, tool_call_id,
               execute, scope_block=None, display_index=None, middleware_trace=None,
               begin_execution=None, authorization_gate=None, emit_tool_start=True):
    pass


def dispatch(agent, state, ref, *, execute, scope_block, display_index,
             begin_execution, authorization_gate, emit_tool_start=True):
    pass


def connector(name, arguments, tool_call_id, turn_id=None, task_id=None):
    return name, arguments, tool_call_id, turn_id, task_id


def test_candidate_dispatch_accepts_only_expected_shape():
    m.validate_candidate_dispatch(middleware, dispatch, connector)


def test_legacy_or_variadic_dispatch_is_not_candidate():
    with pytest.raises(m.MigrationContractError):
        m.validate_candidate_dispatch(middleware, lambda *a, **k: None, connector)


def test_connector_legacy_signature_rejected():
    with pytest.raises(m.MigrationContractError):
        m.validate_candidate_dispatch(middleware, dispatch, lambda name, arguments, tool_call_id: None)


def test_emit_tool_start_default_must_be_true():
    def changed(agent, *, function_name, function_args, effective_task_id, tool_call_id,
                execute, scope_block=None, display_index=None, middleware_trace=None,
                begin_execution=None, authorization_gate=None, emit_tool_start=False):
        pass
    with pytest.raises(m.MigrationContractError):
        m.validate_candidate_dispatch(changed, dispatch, connector)


def test_both_alias_owners_are_selected_and_detached_alias_denied():
    def handle():
        pass
    handle.__module__ = "tools.calls"
    canonical = SimpleNamespace(handle_function_call=handle)
    legacy = SimpleNamespace(handle_function_call=handle)
    assert m.candidate_tool_call_owners(legacy, canonical) == (canonical, legacy)
    legacy.handle_function_call = lambda: None
    with pytest.raises(m.MigrationContractError):
        m.candidate_tool_call_owners(legacy, canonical)


def test_wrong_origin_rejected():
    def handle():
        pass
    module = SimpleNamespace(handle_function_call=handle)
    with pytest.raises(m.MigrationContractError):
        m.candidate_tool_call_owners(module, module)


def test_connector_context_bound_and_checked_arguments_forwarded():
    observed = []
    def authorize(name, args, *, task_id, turn_id):
        observed.append((name, args, task_id, turn_id))
        return {"checked": True}
    out = m.candidate_connector_call(connector, authorize, name="read",
                                     arguments={"raw": True}, tool_call_id="call",
                                     turn_id="turn", task_id="task")
    assert observed == [("read", {"raw": True}, "task", "turn")]
    assert out == ("read", {"checked": True}, "call", "turn", "task")


def test_connector_denial_never_calls_sdk():
    def deny(*a, **kw):
        raise m.MigrationContractError("task_mismatch")
    def original(*a, **kw):
        pytest.fail("SDK called after denial")
    with pytest.raises(m.MigrationContractError, match="task_mismatch"):
        m.candidate_connector_call(original, deny, name="read", arguments={},
                                   tool_call_id="call", turn_id="wrong", task_id="wrong")


def test_source_missing_or_wrong_commit_never_matches(tmp_path):
    result = m.observe_candidate(tmp_path, "wrong")
    assert result.status == "DRIFT"
    assert "commit" in result.mismatches
    assert len(result.mismatches) == 1 + len(m.SOURCE_HASHES)


def test_exact_source_observation_is_not_attestation(tmp_path, monkeypatch):
    import hashlib
    data = b"def handle_function_call(): pass\n"
    p = tmp_path / "tools" / "calls.py"
    p.parent.mkdir()
    p.write_bytes(data)
    monkeypatch.setattr(m, "SOURCE_HASHES", {"tools/calls.py": hashlib.sha256(data).hexdigest()})
    assert m.observe_candidate(tmp_path, m.CANDIDATE_COMMIT).status == "MATCHED_UNATTESTED"
    p.write_bytes(data + b"# changed\n")
    assert m.observe_candidate(tmp_path, m.CANDIDATE_COMMIT).status == "DRIFT"
