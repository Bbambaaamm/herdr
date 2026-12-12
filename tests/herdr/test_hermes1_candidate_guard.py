"""Optional zero-provider check against the exact Hermes 1.0 source candidate.

Run only in an isolated Python 3.14 test environment with no network or
profile/credential mounts. CI without that candidate skips this physical seam.
"""
import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from herdr.capability import CapabilityScope, DataClass, Egress, Retention, Training
from herdr.hermes_sdk_migration import CANDIDATE_COMMIT, observe_candidate
from herdr.security import (
    InvocationGuard, InvocationIdentity, NetworkAccess, ProcessPolicy,
    RiskClass, RuntimeAssurance, SecurityGrant, ToolRule,
)


def test_exact_candidate_canonical_guard_no_provider(tmp_path, monkeypatch):
    root_value = os.environ.get("HERDR_HERMES_CANDIDATE_ROOT")
    if not root_value or sys.version_info < (3, 14):
        pytest.skip("exact Hermes 1.0 candidate and Python 3.14 are required")
    root = Path(root_value).resolve(strict=True)
    assert observe_candidate(root, CANDIDATE_COMMIT).status == "MATCHED_UNATTESTED"

    def forbidden(*args, **kwargs):
        raise AssertionError("network or child process forbidden")
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.syspath_prepend(str(root))

    import model_tools
    from tools import calls
    from tools.connectors import dispatch as connector_dispatch
    from herdr.hermes_guard import install_hermes_guard

    target = tmp_path / "allowed.txt"
    target.write_text("allowed-content\n")
    identity = InvocationIdentity(
        "github:unit/repo", "agent", "parent-agent", "parent-task", "task", "run-1", 1,
    )
    scope = CapabilityScope(
        providers=(), capabilities=("reasoning",), executors=("hermes-runtime",),
        tools=("read_file",), permissions=("repo:read",), regions=("eu-central",),
        data_classes=(DataClass.PUBLIC,), input_modalities=("text",),
        output_modalities=("text",), max_cost_microusd=0, max_context_tokens=8192,
        max_egress=Egress.REGION_BOUND, max_retention=Retention.LIMITED,
        training=Training.EXCLUDED,
    )
    rules = (ToolRule(
        "read_file", RiskClass.READ, ("path", "offset", "limit"),
        path_fields=("path",), allowed_roots=(str(tmp_path),),
    ),)
    assurance = RuntimeAssurance(True, "a" * 64, NetworkAccess.NONE, (), True)
    grant = SecurityGrant(
        "unit-grant", str(tmp_path), identity, scope, rules,
        ProcessPolicy(False, (), NetworkAccess.NONE), assurance,
        (), (), (), (), "2026-01-01T00:00:00+00:00", "2030-01-01T00:00:00+00:00",
    )
    original = calls.handle_function_call
    installation = install_hermes_guard(InvocationGuard(grant))
    try:
        assert calls.handle_function_call is model_tools.handle_function_call
        assert calls.handle_function_call is not original
        allowed = calls.handle_function_call(
            "read_file", {"path": str(target)}, task_id="task",
        )
        assert "allowed-content" in str(allowed)
        for owner in (calls, model_tools):
            denied = owner.handle_function_call(
                "write_file", {"path": str(target), "content": "bad"}, task_id="task",
            )
            assert "HERDR_SECURITY_DENIED" in str(denied)
        denied = calls.handle_function_call(
            "read_file", {"path": str(target)}, task_id="forged",
        )
        assert "HERDR_SECURITY_DENIED" in str(denied)
        assert target.read_text() == "allowed-content\n"
        connector_denied = connector_dispatch.dispatch_connector_call(
            "connectors__x__y", {}, "call-1", turn_id="turn-1", task_id="task",
        )
        assert "HERDR_SECURITY_DENIED[connector_turn_binding_required]" in connector_denied
    finally:
        installation.uninstall()
    assert calls.handle_function_call is original
    assert model_tools.handle_function_call is original


def test_exact_candidate_tui_surface_and_burst_pin_no_provider(monkeypatch):
    root_value = os.environ.get("HERDR_HERMES_CANDIDATE_ROOT")
    if not root_value or sys.version_info < (3, 14):
        pytest.skip("exact Hermes 1.0 candidate and Python 3.14 are required")
    root = Path(root_value).resolve(strict=True)
    assert observe_candidate(root, CANDIDATE_COMMIT).status == "MATCHED_UNATTESTED"

    def forbidden(*args, **kwargs):
        raise AssertionError("network or child process forbidden")
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.syspath_prepend(str(root))

    import cli
    from herdr import hermes_terminal_transport as transport
    from herdr.security import PolicyDenied

    instance = object.__new__(cli.HermesCLI)
    originals, window = transport._surface(instance)
    assert set(originals) == set(transport._METHODS)
    assert window == 0.05

    monkeypatch.setattr(transport, "SDK_ENTER_BURST_HERMES1_SHA256", "0" * 64)
    with pytest.raises(PolicyDenied, match="native_cli_sdk_surface_changed"):
        transport._surface(instance)
