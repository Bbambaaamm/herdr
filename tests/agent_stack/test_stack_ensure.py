import importlib.machinery
import importlib.util
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "agent-stack" / "bin" / "agent-stack-ensure"


def load_module():
    loader = importlib.machinery.SourceFileLoader("herdr_stack_ensure_test", str(SCRIPT))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def test_herdr_origin_allowlist_is_exact_and_host_bound():
    ensure = load_module()
    repo = "Bbambaaamm/herdr"
    configured = "https://github.com/Bbambaaamm/herdr.git"

    assert ensure._origin_allowed(configured, repo, configured)
    assert ensure._origin_allowed("https://github.com/Bbambaaamm/herdr", repo, configured)
    assert ensure._origin_allowed("git@github.com:Bbambaaamm/herdr.git", repo, configured)
    assert ensure._origin_allowed("ssh://git@github.com/Bbambaaamm/herdr.git", repo, configured)

    assert not ensure._origin_allowed(
        "https://attacker.example/Bbambaaamm/herdr.git", repo, configured
    )
    assert not ensure._origin_allowed(
        "https://github.com.evil.example/Bbambaaamm/herdr.git", repo, configured
    )
    assert not ensure._origin_allowed(
        "https://github.com/Bbambaaamm/herdr-evil.git", repo, configured
    )


def test_loxxess_workspace_reuses_runtime_profile_with_separate_agent_identity():
    ensure = load_module()
    groups = [group for group in ensure.DESIRED if group["label"] == "LoxxessTechnicalAI"]
    assert len(groups) == 1
    group = groups[0]
    assert group["repository"] == "Bbambaaamm/loxxess-technical-ai-assistant"
    assert group["cwd"] == str(ensure.HOME / "workspaces/loxxess-technical-ai-assistant")
    hermes = [agent for agent in group["agents"] if agent["name"] == "loxxess-hermes"]
    assert hermes == [{"tab": "Hermes", "name": "loxxess-hermes", "kind": "hermes",
                       "args": ["-p", "quantlab", "chat"]}]


def test_heating_workspace_is_a_hermes_only_repository_pilot():
    ensure = load_module()
    groups = [group for group in ensure.DESIRED if group["label"] == "Heating"]
    assert len(groups) == 1
    group = groups[0]
    assert group["repository"] == "Bbambaaamm/heating"
    assert group["cwd"] == str(ensure.HOME / "workspaces/heating")
    assert group["agents"] == [
        {"tab": "Hermes", "name": "heating-hermes", "kind": "hermes",
         "args": ["-p", "quantlab", "chat"]}
    ]


def test_checkout_rejects_malicious_push_url(monkeypatch, tmp_path):
    ensure = load_module()
    calls = []

    def completed(args, stdout="", returncode=0):
        return ensure.subprocess.CompletedProcess(args, returncode, stdout=stdout, stderr="")

    def fake_run(args, timeout=30):
        calls.append(list(args))
        if args[-2:] == ["rev-parse", "--is-inside-work-tree"]:
            return completed(args, "true\n")
        if args[-4:] == ["remote", "get-url", "--all", "origin"]:
            return completed(args, "https://github.com/Bbambaaamm/herdr.git\n")
        if args[-5:] == ["remote", "get-url", "--push", "--all", "origin"]:
            return completed(args, "https://attacker.example/Bbambaaamm/herdr.git\n")
        if args[-3:] == ["rev-parse", "--verify", "HEAD"]:
            return completed(args, "a" * 40 + "\n")
        raise AssertionError(args)

    monkeypatch.setattr(ensure, "run", fake_run)
    with __import__("pytest").raises(RuntimeError, match="origin mismatch"):
        ensure._verify_repo_checkout(
            tmp_path,
            "Bbambaaamm/herdr",
            "https://github.com/Bbambaaamm/herdr.git",
        )
    assert any("--push" in call for call in calls)
    assert any("--all" in call for call in calls)


def test_watchdog_uses_same_inventory_on_start_and_poll():
    source = (
        Path(__file__).resolve().parents[2]
        / "agent-stack"
        / "systemd"
        / "agent-stack-watchdog.service"
    ).read_text(encoding="utf-8")
    template = (
        Path(__file__).resolve().parents[2]
        / "deploy"
        / "agent_platform"
        / "production"
        / "agent-stack-watchdog.service.in"
    ).read_text(encoding="utf-8")
    assert source == template
    assert "TimeoutStartSec=300" in source
    assert "ExecStartPre=/opt/herdr/current/agent-stack/bin/agent-stack-ensure" in source
    watchdog = SCRIPT.with_name("agent-stack-watchdog").read_text()
    assert 'ENSURE="$BIN_DIR/agent-stack-ensure"' in watchdog
    assert '"$STATE/ensure.lock" "$ENSURE"' in watchdog


def test_terminal_server_spawn_rejects_inherited_loader_controls(monkeypatch, tmp_path):
    from herdr.launch_environment import require_clean_environment
    ensure = load_module()
    ensure.ENV.update(LD_PRELOAD="/unapproved/lib.so", LD_FUTURE_CONTROL="", BASH_ENV="/unapproved/startup")
    states = iter((False, True))
    calls = []
    monkeypatch.setattr(ensure, "herdr_ready", lambda: next(states))
    monkeypatch.setattr(ensure, "HERDR_BOOT_LOG", tmp_path / "server.log")
    monkeypatch.setattr(ensure.time, "sleep", lambda _: None)
    monkeypatch.setattr(ensure, "log", lambda _: None)

    def spawn(args, **kwargs):
        require_clean_environment(kwargs["env"])
        calls.append((args, kwargs["env"]))

    monkeypatch.setattr(ensure.subprocess, "Popen", spawn)
    ensure.ensure_herdr_server()
    assert len(calls) == 1
    assert calls[0][0] == [str(ensure.HERDR), "server"]
    assert calls[0][1]["HOME"] == str(ensure.HOME)
    assert "LD_LIBRARY_PATH" in ensure.ENV  # Legacy browser helpers keep their own environment.


def test_watchdog_units_start_with_clean_native_loader_environment():
    import shlex
    from herdr.launch_environment import require_clean_environment
    root = Path(__file__).resolve().parents[2]
    paths = (
        root / "agent-stack/systemd/agent-stack-watchdog.service",
        root / "deploy/agent_platform/production/agent-stack-watchdog.service.in",
    )
    for path in paths:
        environment = {}
        for line in path.read_text().splitlines():
            if line.startswith("Environment="):
                for assignment in shlex.split(line.removeprefix("Environment=")):
                    key, value = assignment.split("=", 1)
                    environment[key] = value
        require_clean_environment(environment)


def _agent_fixture(monkeypatch, ensure):
    spec = {"name": "majak-codex", "tab": "Codex", "kind": "codex", "args": []}
    cwd = str(ensure.HOME / "workspaces/majak")
    agent = dict(name=spec["name"], workspace_id="w1", tab_id="w1:t1",
                 pane_id="w1:p1", terminal_id="term-original", agent="codex",
                 cwd=cwd, agent_status="blocked", launch_pending=True)
    pane = dict(tab_id="w1:t1", pane_id="w1:p1", terminal_id="term-original",
                cwd=cwd, agent="codex")
    monkeypatch.setattr(ensure, "list_tabs", lambda: [
        dict(workspace_id="w1", tab_id="w1:t1", label="Codex")])
    monkeypatch.setattr(ensure, "list_agents", lambda: [agent])
    monkeypatch.setattr(ensure, "list_panes", lambda _: [pane])
    monkeypatch.setattr(ensure, "log", lambda _: None)
    return spec, cwd, agent, pane


def test_blocked_original_without_readiness_is_preserved(monkeypatch):
    ensure = load_module()
    spec, cwd, agent, pane = _agent_fixture(monkeypatch, ensure)
    monkeypatch.setattr(ensure, "run", lambda *a, **k: __import__("pytest").fail("duplicate start"))
    assert ensure.ensure_agent("w1", spec, cwd) == "preserved_not_ready"
    agent.update(agent_status="idle", launch_pending=False, interactive_ready=True)
    assert ensure.ensure_agent("w1", spec, cwd) == "healthy"
    agent["agent_status"] = "blocked"
    assert ensure.ensure_agent("w1", spec, cwd) == "preserved_not_ready"


def test_existing_identity_conflicts_fail_closed(monkeypatch):
    ensure = load_module()
    spec, cwd, agent, pane = _agent_fixture(monkeypatch, ensure)
    monkeypatch.setattr(ensure, "run", lambda *a, **k: __import__("pytest").fail("unsafe start"))
    pytest = __import__("pytest")
    for field, wrong in (("workspace_id", "w9"), ("tab_id", "w9:t1"),
                         ("agent", "hermes"), ("cwd", "/wrong"), ("terminal_id", None)):
        original = agent[field]
        agent[field] = wrong
        with pytest.raises(RuntimeError, match="identity mismatch"):
            ensure.ensure_agent("w1", spec, cwd)
        agent[field] = original
    pane["terminal_id"] = "other"
    with pytest.raises(RuntimeError, match="pane identity mismatch"):
        ensure.ensure_agent("w1", spec, cwd)
    monkeypatch.setattr(ensure, "list_agents", lambda: [agent, agent])
    with pytest.raises(RuntimeError, match="ambiguous existing"):
        ensure.ensure_agent("w1", spec, cwd)


def test_absent_name_in_occupied_pane_does_not_start(monkeypatch):
    ensure = load_module()
    spec, cwd, agent, pane = _agent_fixture(monkeypatch, ensure)
    monkeypatch.setattr(ensure, "list_agents", lambda: [])
    monkeypatch.setattr(ensure, "run", lambda *a, **k: __import__("pytest").fail("unsafe start"))
    with __import__("pytest").raises(RuntimeError, match="occupied"):
        ensure.ensure_agent("w1", spec, cwd)


def test_missing_agent_never_starts_even_in_clear_pane(monkeypatch):
    ensure = load_module()
    spec, cwd, agent, pane = _agent_fixture(monkeypatch, ensure)
    monkeypatch.setattr(ensure, "list_agents", lambda: [])
    monkeypatch.setattr(ensure, "list_panes", lambda _: [dict(pane, agent=None)])
    monkeypatch.setattr(ensure, "run", lambda *a, **k: __import__("pytest").fail("unexpected launch"))
    assert ensure.ensure_agent("w1", spec, cwd) == "absent"


def test_repeated_central_recovery_does_not_create_project_sessions(tmp_path, monkeypatch):
    ensure = load_module()
    messages = []
    calls = []
    monkeypatch.setattr(ensure, "STATE", tmp_path)
    monkeypatch.setattr(ensure, "log", messages.append)
    monkeypatch.setattr(ensure, "ensure_desktop_commander", lambda: None)
    monkeypatch.setattr(ensure, "ensure_herdr_server", lambda: calls.append("central"))
    monkeypatch.setattr(ensure, "list_agents", lambda: [])
    monkeypatch.setattr(ensure, "list_workspaces", lambda: [])
    monkeypatch.setattr(ensure, "run", lambda *a, **k: __import__("pytest").fail("project mutation"))
    for _ in range(2):
        ensure.main()
    assert calls == ["central", "central"]
    for group in ensure.DESIRED:
        for spec in group["agents"]:
            assert messages.count(f"{spec['name']}: absent; automatic start disabled") == 2
    assert not any("Stack ready" in line for line in messages)


def test_registered_and_absent_agents_stay_distinct(tmp_path, monkeypatch):
    ensure = load_module()
    spec, cwd, agent, pane = _agent_fixture(monkeypatch, ensure)
    group = dict(label="Majak", cwd=cwd, agents=[spec, dict(spec, name="majak-hermes", tab="Hermes")])
    messages = []
    monkeypatch.setattr(ensure, "DESIRED", [group])
    monkeypatch.setattr(ensure, "STATE", tmp_path)
    monkeypatch.setattr(ensure, "log", messages.append)
    monkeypatch.setattr(ensure, "ensure_desktop_commander", lambda: None)
    monkeypatch.setattr(ensure, "ensure_herdr_server", lambda: None)
    monkeypatch.setattr(ensure, "list_workspaces", lambda: [dict(label="Majak", workspace_id="w1")])
    monkeypatch.setattr(ensure, "run", lambda *a, **k: __import__("pytest").fail("unexpected mutation"))
    ensure.main()
    assert "majak-hermes: absent; automatic start disabled" in messages
    assert any("majak-codex: preserved" in line for line in messages)
    assert not any("Stack ready" in line for line in messages)
    pane["terminal_id"] = "other"
    with __import__("pytest").raises(RuntimeError, match="pane identity mismatch"):
        ensure.main()


def test_watchdog_restart_budget_prevents_fast_infinite_loop():
    root = Path(__file__).resolve().parents[2]
    for path in ("agent-stack/systemd/agent-stack-watchdog.service",
                 "deploy/agent_platform/production/agent-stack-watchdog.service.in"):
        source = (root / path).read_text()
        assert "StartLimitIntervalSec=15min" in source
        assert "StartLimitBurst=5" in source
