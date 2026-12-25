"""Opt-in real Hermes constructor. Peer IPC is real, mount and admission are fixtures."""
import os
import socket
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest


def test_gateway_constructor_offline(tmp_path, monkeypatch):
    root = os.environ.get("HERDR_HERMES_GATEWAY_CANDIDATE_ROOT")
    if not root or sys.version_info[:2] != (3, 14):
        pytest.skip("isolated patched Hermes 1.0 and Python 3.14 required")
    root = Path(root).resolve(strict=True)
    monkeypatch.syspath_prepend(str(root))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    attempts = []
    original = socket.socket.connect

    def local_only(sock, address):
        if sock.family != socket.AF_UNIX:
            attempts.append(sock.family)
            raise AssertionError("offline constructor attempted a network connection")
        return original(sock, address)

    monkeypatch.setattr(socket.socket, "connect", local_only)
    from agent import host_reference
    from gateway import session_execution
    from run_agent import AIAgent
    from herdr import work_authority
    from herdr.work_contract_host import WorkInvocationGuard
    from test_security import grant as make_grant
    from test_work_authority import owner_for

    assert Path(session_execution.__file__).resolve() == root / "gateway/session_execution.py"
    assert host_reference._host_process_reference is None
    monkeypatch.setattr(host_reference, "_host_process_reference", None)
    grant = make_grant(tmp_path)
    ref = host_reference.HostCredentialReference(
        "nous", "approved", "pool:nous:approved", "https://inference-api.nousresearch.com/v1",
        "chat_completions", "Hermes-4:free", "a" * 64, "b" * 64, grant.hash,
        grant.workspace_root, str(grant.identity.fencing_token), grant.identity.parent_task_id,
        "host_reference",
    )
    guard = WorkInvocationGuard(grant, work_authority=work_authority.WorkAuthorityClient())
    guard._admitted_host_reference = ref
    owner, mounts = owner_for(SimpleNamespace(authorize_invocation=None), grant)
    owner.launch._published_bootstrap_receipt.identity = grant.identity.to_json()
    owner.case_live_guard = lambda: None
    path = tmp_path / "host.sock"
    monkeypatch.setattr(work_authority, "SOCKET_PATH", path)
    checks = []
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(str(path))
        server.listen(2)
        server.settimeout(8)

        def serve():
            for _ in range(2):
                connection, _ = server.accept()
                checks.append(work_authority.dispatch_work_connection(owner, connection))

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        agent = session_execution.GatewaySessionAgentMixin.initialize_herdr_executor(guard, ref)
        thread.join(10)
        assert not thread.is_alive() and checks == [True, True] and len(mounts) == 4
    assert type(agent) is AIAgent and agent._host_reference is ref
    assert agent.client is None and not agent.tools and not attempts
    with pytest.raises(host_reference.HostReferenceDenied):
        session_execution.GatewaySessionAgentMixin._resolve_turn_agent(None, None, None, None, None, None, None)
