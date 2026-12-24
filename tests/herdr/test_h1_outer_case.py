import hashlib
from pathlib import Path
from types import SimpleNamespace
import time

import pytest

from herdr import h1_outer_case as outer
from herdr.security import SecurityError, canonical_json_bytes


@pytest.fixture
def case(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "tools/offline_case_source"))
    from offline_case import case as native, custody as store

    selector = {"task_id": "issue-53", "run_token": "run", "fencing_token": 7}
    now = int(time.time())
    approval = dict(purpose=outer.PURPOSE, identity=dict(selector), boot_id="test-boot",
                    grant_sha256="b" * 64, not_before=now - 3, expires_at=now + 180,
                    selector_sha256=hashlib.sha256(canonical_json_bytes(selector)).hexdigest())
    budget = dict(native.BUDGET, managed_children=0, depth=1, fanout=0, fixture_http=0)
    authority = dict(purpose="H1_WORKER01_ONE_CONSTRUCTOR", boot_id="test-boot", not_before=now-3, deadline=now+180, budget=budget,
                     h1_approval=approval)
    binding = dict(boot_id="test-boot", nonce=native.NONCE, authority_sha256=native.sha(native.canonical(authority)))
    records = {store.ATTEMPT: binding}
    state = {"phase": "START_INTENT", "binding": binding}

    class Custody:
        def __init__(self, path): assert path == outer.CUSTODY
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def authority(self): return authority
        def state(self): return state
        def _read(self, key): return records[key]
        def _publish(self, key, value, *, exclusive):
            assert exclusive
            if key in records:
                raise FileExistsError(key)
            records[key] = value

    monkeypatch.setattr(store, "RootCustody", Custody)
    monkeypatch.setattr(outer, "operator_request", lambda: dict(approval))
    result = dict(binding=binding, identity=dict(selector), grant_sha256="b" * 64,
                  pid=123, start_ticks=321, outcome="H1_GATEWAY_INITIALIZED_AND_EXITED", exit=0)
    calls = []

    def rpc(operation, actual, *, phase, budget):
        assert outer.INTENT in records and operation == "run" and phase == "root" and actual == binding
        calls.append(phase)
        return result

    client = SimpleNamespace(selector=selector, _call=rpc)
    return SimpleNamespace(run=lambda: outer.run_root_phase(client, binding, budget), client=client,
                           approval=approval, budget=budget, result=result, calls=calls, records=records,
                           state=state)


def test_one_root_and_no_resend(case):
    assert case.run() == case.result
    with pytest.raises(FileExistsError): case.run()
    assert case.calls == ["root"]


def test_lost_reply_is_spent(case):
    def interrupted(*args, **kwargs):
        raise TimeoutError
    case.client._call = interrupted
    with pytest.raises(TimeoutError): case.run()
    with pytest.raises(FileExistsError): case.run()


@pytest.mark.parametrize("change", ["expired", "child", "fixture", "fence", "state"])
def test_denied_before_send_intent(case, change):
    if change == "expired": case.approval["expires_at"] = 0
    if change == "child": case.budget["managed_children"] = 1
    if change == "fixture": case.budget["fixture_http"] = False
    if change == "fence": case.client.selector["fencing_token"] += 1
    if change == "state": case.state["phase"] = "FENCE_INTENT"
    with pytest.raises(SecurityError): case.run()
    assert outer.INTENT not in case.records and not case.calls


@pytest.mark.parametrize("key,value", [("pid", True), ("start_ticks", 0), ("grant_sha256", "d"*64),
                                        ("exit", False), ("outcome", "STARTED")])
def test_unproven_exit_cannot_complete(case, key, value):
    case.result[key] = value
    with pytest.raises(SecurityError): case.run()
    assert outer.INTENT in case.records and "h1-9300bde6-exit.json" not in case.records


def check_h1_metadata_grammar(path):
    # Execute the actual composed metadata methods with inert synthetic input.
    # No /proc reads, mount, process, provider or root operations.
    import ast
    import re
    from pathlib import PurePosixPath
    tree = ast.parse(path.read_text())
    layout = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "layout_metadata")
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "MetadataOps")
    operation = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "operation")
    def require(ok, message):
        if not ok:
            raise ValueError(message)
    ns = dict(Path=Path, PurePosixPath=PurePosixPath, re=re, require=require)
    exec(compile(ast.Module(body=[layout, operation], type_ignores=[]), str(path), "exec"), ns)
    context = {"plan": {"descriptors": []}, "approved_profile": {"name": "herdr"},
               "argv": ["bwrap", "--unshare-user", "--unshare-pid", "--unshare-net",
                        "--dir", "/opt/agent-platform", "--", "/usr/bin/python3"]}
    targets, lists = ns["layout_metadata"](context)
    assert "/opt/agent-platform" in targets and lists["/opt/agent-platform"] == set()
    with pytest.raises(ValueError, match="closed_layout_grammar_required"):
        ns["layout_metadata"](dict(context, argv=["bwrap", "--unknown", "--", "python"]))
    argv = b"\0".join([b"/usr/bin/python3.13", b"-I", b"-S", b"-B",
        b"/run/herdr/policy-code/agent-stack/bin/agent-hermes-policy-stage1",
        b"-p", b"herdr", b"--protected-h1-gateway-init"]) + b"\0"
    def observe(raw):
        me = SimpleNamespace(observer=SimpleNamespace(read_bounded=lambda *_: raw))
        return ns["operation"](me, 123, "/cmdline", "read", context, None)
    assert observe(argv)["text"] == argv.decode()
    with pytest.raises(ValueError, match="noncanonical_bootstrap_argv"):
        observe(argv + b"unapproved-prompt\0")


def check_h1_native_preparer_grammar(path):
    import runpy

    native = runpy.run_path(str(path))

    class FixturePlan:
        identity = "fixture"
        sha256 = "a" * 64

        def authorize(self, descriptors, argv):
            return {"authority_sha256": self.sha256}

    api = SimpleNamespace(ApprovedPrivateMountPlan=FixturePlan, SYSTEM_RUNTIME_FILES=[])
    base = ["/usr/bin/bwrap", "--tmpfs", "/", "--unshare-pid", "--disable-userns",
            "--cap-drop", "ALL", "--die-with-parent", "--chdir", "/work",
            "--remount-ro", "/", "--", "/bin/bash", "--noprofile", "--norc", "-i"]

    def parse(argv):
        return native["recipe_from_approved"](FixturePlan(), [], argv, identity="fixture",
                                              api=api, system_fds={})

    historical = parse(base)
    h1 = parse(base[:1] + ["--unshare-net"] + base[1:])
    assert h1 == historical
    for invalid in (["--unshare-net", "unexpected"], ["--share-net"]):
        with pytest.raises(native["Denied"], match="unsupported_mount_operation"):
            parse(base[:1] + invalid + base[1:])


def test_external_variant_matches_published_source_and_wires_only_root(tmp_path):
    import ast
    import shutil
    import subprocess
    repo = Path(__file__).resolve().parents[2]
    source = repo / "tools/offline_case_source/offline_case"
    for folder in ("offline_case", "units", "overlays", "native", "observer"):
        shutil.copytree(source.parent / folder, tmp_path / folder)
    patch = repo / "integrations/hermes-patches/h1-worker01-outer.patch.txt"
    subprocess.run(["git", "apply", "--ignore-space-change", str(patch)], cwd=tmp_path, check=True)
    bridge = (repo / outer.BRIDGE).read_bytes()
    assert hashlib.sha256(bridge).hexdigest() == outer.OUTER_BRIDGE
    inventory = next(n for n in ast.parse(bridge).body if isinstance(n, ast.Assign)
                     and n.targets[0].id == "EXPECTED_PACKAGE")
    for path, expected in ast.literal_eval(inventory.value).items():
        source_path = tmp_path / path if path.startswith(("offline_case/", "native/", "observer/")) else source.parent / path
        assert hashlib.sha256(source_path.read_bytes()).hexdigest() == expected, path
    check_h1_native_preparer_grammar(tmp_path / "native/trusted_prepare.py")
    for name in ("observer/metadata_provider.py", "overlays/herdr/metadata_provider.py"):
        check_h1_metadata_grammar(tmp_path / name)
    for name in ("admission", "case", "driver", "native", "publisher", "outer_lifecycle"):
        ast.parse((tmp_path / "offline_case" / (name + ".py")).read_text())
    scope = {}
    tree = ast.parse((tmp_path / "offline_case/admission.py").read_text())
    client = next(c for c in tree.body if isinstance(c, ast.ClassDef) and c.name == "NativeAdmission")
    run = next(f for f in client.body if isinstance(f, ast.FunctionDef) and f.name == "run")
    exec(compile(ast.Module(body=[run], type_ignores=[]), "<composed admission>", "exec"), scope)
    from unittest.mock import patch as replace_method
    with replace_method("herdr.h1_outer_case.run_root_phase", return_value={"exit": 0}) as handoff:
        assert scope["run"]("client", "binding", "budget") == {"exit": 0}
        handoff.assert_called_once_with("client", "binding", "budget")


@pytest.mark.parametrize("peer_link,isolated", [("net:[2]", True), ("net:[1]", False), (None, None)])
def test_h1_network_namespace_uses_bound_observer(monkeypatch, peer_link, isolated):
    import os
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "tools/offline_case_source"))
    from herdr import observed_proc
    from herdr.canonical_case_runtime import _h1_network_namespace_isolated

    calls = []

    def direct_readlink(path):
        assert path == "/proc/self/ns/net", "external proc read bypassed observer"
        return "net:[1]"

    def rpc(pid, suffix, operation):
        calls.append((pid, suffix, operation))
        if peer_link is None:
            raise PermissionError("observer unavailable")
        return {"link": peer_link}, {}

    monkeypatch.setattr(observed_proc, "native_scope_enabled", lambda: True)
    monkeypatch.setattr(os, "getpid", lambda: 10)
    monkeypatch.setattr(os, "readlink", direct_readlink)
    monkeypatch.setattr(observed_proc, "rpc", rpc)
    if isolated is None:
        with pytest.raises(PermissionError):
            _h1_network_namespace_isolated(20)
    else:
        assert _h1_network_namespace_isolated(20) is isolated
    assert calls == [(20, "/ns/net", "readlink")]


def test_code_only_composition_cannot_substitute_sdk_or_other_code():
    from herdr.runtime_publication import _manifest_sha256
    files = {outer.BRIDGE: outer.ORIGINAL_BRIDGE, outer.WORKER: outer.ORIGINAL_WORKER, "unchanged": "a"*64}
    files.update({path: pair[0] for path, pair in outer.DEBIAN13_FILES.items()})
    files["herdr/canonical_case_claim.py"] = "06eb364ad012fb8caa54a2f95eaee33bd996081edcc9d008a0805f0780a86dc4"
    files["herdr/canonical_case_effects.py"] = "edc1ba35e746e79ac9ff33d8a363c8bcd5d5b2c262eea097078ffd5de7d4c424"
    files["herdr/canonical_case_runtime.py"] = "daf132f00d3bf5dce8b8114a0e4b42535fae4aaf0ef1393fdaea915fd1525a07"
    old = {"trees": {"code": {"manifest_sha256": _manifest_sha256(files)},
                     "hermes": {"manifest_sha256": "b"*64}, "python": {"manifest_sha256": "c"*64}}}
    files.update({outer.BRIDGE: outer.OUTER_BRIDGE, outer.WORKER: outer.CLAIM_WORKER,
                  "herdr/h1_outer_case.py": hashlib.sha256(Path(outer.__file__).read_bytes()).hexdigest()})
    for name in ("canonical_case_claim.py", "canonical_case_effects.py", "canonical_case_runtime.py", "h1_remote.py"):
        files["herdr/" + name] = hashlib.sha256(Path(outer.__file__).with_name(name).read_bytes()).hexdigest()
    files.update({path: pair[1] for path, pair in outer.DEBIAN13_FILES.items()})
    outer.require_outer_composition(files, old, old)
    for path, (previous, _) in outer.DEBIAN13_FILES.items():
        with pytest.raises(SecurityError):
            outer.require_outer_composition({**files, path: previous}, old, old)
    with pytest.raises(SecurityError):
        outer.require_outer_composition({**files, "herdr/canonical_case_runtime.py": "daf132f00d3bf5dce8b8114a0e4b42535fae4aaf0ef1393fdaea915fd1525a07"}, old, old)
    with pytest.raises(SecurityError):
        outer.require_outer_composition(dict(files, unchanged="d"*64), old, old)
    with pytest.raises(SecurityError):
        outer.require_outer_composition(files, old, {"trees": dict(old["trees"], hermes={"manifest_sha256": "e"*64})})


@pytest.mark.parametrize("legacy_challenge", [False, True])
def test_legacy_worker_cannot_allocate_h1(tmp_path, monkeypatch, legacy_challenge):
    import importlib.util
    from importlib.machinery import SourceFileLoader
    import json
    from herdr import host_configuration

    repo = Path(__file__).resolve().parents[2]
    monkeypatch.syspath_prepend(str(repo / "agent-stack/bin"))
    loader = SourceFileLoader("h1_claim_test_worker", str(repo / outer.WORKER))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    worker = importlib.util.module_from_spec(spec)
    loader.exec_module(worker)
    assert hashlib.sha256(Path(loader.path).read_bytes()).hexdigest() == outer.CLAIM_WORKER
    monkeypatch.setattr(worker, "ROOT", tmp_path)
    monkeypatch.setattr(worker, "RESULTS", tmp_path / "results")
    monkeypatch.setattr(worker, "decide_model_route", lambda *_: pytest.fail("ordinary delivery"))
    monkeypatch.setattr(outer.os, "uname", lambda: SimpleNamespace(nodename="herdr-worker-01"))
    monkeypatch.setattr(outer.os, "geteuid", lambda: 1001)
    original = {"repo": "Bbambaaamm/herdr", "id": outer.TASK, "max_attempts": 1}
    path = tmp_path / "running" / (outer.TASK + ".json")
    path.parent.mkdir()
    worker.write_json(path, original)
    enrollment = {"purpose": outer.PURPOSE, "task_id": outer.TASK, "publication": outer.RECORD_HASH,
                  "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                  "task_sha256": hashlib.sha256(canonical_json_bytes(original)).hexdigest()}
    monkeypatch.setattr(host_configuration, "_read_configuration", lambda p: enrollment if p == outer.ENROLLMENT else None)
    from herdr.evidence import EvidenceError
    if legacy_challenge:
        worker.write_json(path, dict(original, dispatch_admission_nonce="a"*32,
                                     dispatch_admission_parent_pid=outer.os.getppid()))
    before = path.read_bytes()
    monkeypatch.setattr(worker, "prepare_attempt", lambda *_: pytest.fail("second allocator"))
    with pytest.raises(EvidenceError, match="central dispatch"):
        worker._main_with_epoch(path)
    assert path.read_bytes() == before
    assert not (tmp_path / outer.MARKER).exists()


def test_compose_uses_pinned_remote_bridge_once(tmp_path, monkeypatch):
    import json
    import runpy
    import subprocess
    import sys

    repo = Path(__file__).resolve().parents[2]
    compose = runpy.run_path(str(repo / "scripts/compose-h1-worker01-outer.py"))["compose"]
    real_run = subprocess.run
    rendered = []

    def isolated_render(args, **kwargs):
        # Only the privileged-policy dependent render is outside this test.
        if args[:4] == [sys.executable, "-I", "-B", "-c"]:
            rendered.append(args[-1])
            return subprocess.CompletedProcess(args, 0)
        return real_run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", isolated_render)
    output = tmp_path / "source"
    policy = tmp_path / "unavailable-policy"
    digest = compose(output, policy)
    assert rendered == [str(policy)]
    raw = (output / "integration-manifest.json").read_bytes()
    assert hashlib.sha256(raw).hexdigest() == digest
    from herdr.h1_issuer import EXECUTOR
    build = json.loads(raw)
    assert build["executor"] == EXECUTOR
    for name, (_, expected) in outer.DEBIAN13_FILES.items():
        assert build["files"]["overlays/" + name] == expected
    for key, name in (("profile", "worker-profile"), ("observer", "observer-profile"),
                      ("prep", "trusted-preparation")):
        data = (output / "overlays" / (name + ".apparmor")).read_bytes()
        assert build[key + "_source"] == hashlib.sha256(data).hexdigest()
        assert b"libtinfo.so.6.5" in data and b"libtinfo.so.6.6" not in data
        assert b"abi <abi/5.0>" in data
    for name in ("observer-profile", "trusted-preparation"):
        helper = (output / "overlays" / (name + ".apparmor")).read_text()
        assert "/opt/herdr-h1-worker01-deb13-9300bde6/python/** rmix," in helper
        assert "/opt/herdr/releases/p0-5035d92-test/python/" not in helper
        code_root = "/opt/herdr-h1-worker01-deb13-9300bde6/code"
        code_rules = [line.strip() for line in helper.splitlines() if line.strip().startswith(code_root)]
        assert code_rules == [code_root + "/ r,", code_root + "/** r,"]
    controller = (output / "overlays/host-profile.apparmor").read_bytes()
    assert build["host_source"] == hashlib.sha256(controller).hexdigest()
    assert b"/proc/[0-9]*/ns/net r," in controller
    assert b"audit deny ptrace (read, trace, tracedby)," in controller
    profile = (output / "overlays/worker-profile.apparmor").read_text()
    assert "/usr/bin/python3.13 rix," in profile and "/usr/local/bin/python3.14 rix," in profile
    assert "peer=(addr=none)" in profile
    for data in (profile, (output / "overlays/observer-profile.apparmor").read_text()):
        assert "/usr/local/lib/**" not in data
        assert "/usr/local/lib/{libpython3.so,libpython3.14.so.1.0,python3.14/**}" in data
    for name in ("overlays/herdr/credential_isolation.py", "observer/case_roster.py",
                 "native/case_roster.py", "offline_case/case.py"):
        assert build["profile_source"] in (output / name).read_text()
    # Exercise the actual composed validator (not the historical import).
    # All source members and manifest bindings must validate before the
    # separate, root-owned immutable core assembly is inspected.
    candidate = runpy.run_path(str(output / "offline_case/case.py"))
    validate = candidate["validate_build"]
    baseline = output / "accepted-source"
    baseline.mkdir()
    original_read = validate.__globals__["pinned_bytes"]
    checked = set()

    class CoreAssemblyRequired(Exception):
        pass

    def source_read(path, *args, **kwargs):
        if path == output / "canonical-core-index.json":
            raise CoreAssemblyRequired
        data = original_read(path, *args, **kwargs)
        checked.add(str(path.relative_to(output)))
        return data

    monkeypatch.setitem(validate.__globals__, "pinned_bytes", source_read)
    with pytest.raises(CoreAssemblyRequired):
        validate(build, output, baseline=baseline)
    assert checked == set(build["files"])
    for key in ("observer", "prep"):
        stale = json.loads((repo / "tools/offline_case_source/integration-manifest.json").read_bytes())[key + "_source"]
        with pytest.raises(candidate["Denied"], match="build baseline mismatch"):
            validate(dict(build, **{key + "_source": stale}), output, baseline=baseline)
    for name in ("observer-profile", "trusted-preparation"):
        path = output / "overlays" / (name + ".apparmor")
        original = path.read_bytes()
        path.write_bytes(original + b"\n# modified without approval\n")
        try:
            with pytest.raises(candidate["Denied"], match="changed build file"):
                validate(build, output, baseline=baseline)
        finally:
            path.write_bytes(original)
    monkeypatch.setattr(outer, "OUTER_BRIDGE", "0" * 64)
    with pytest.raises(ValueError, match="reviewed H1 bridge changed"):
        compose(tmp_path / "rejected", policy)
    assert not (tmp_path / "rejected/integration-manifest.json").exists()


@pytest.mark.parametrize("legacy,v9,allowed", [
    (None, None, False), (b"no", None, False), (None, b"no", False),
    (b"yes", None, True), (None, b"yes\n", True), (b"yes", b"yes", True),
    (b"no", b"yes", False), (b"yes", b"no", False), (None, b"yes extra", False),
])
def test_worker_requires_unix_mediation(tmp_path, monkeypatch, legacy, v9, allowed):
    for interface, value in (("network", legacy), ("network_v9", v9), ("network_v8", b"yes")):
        if value is not None:
            (tmp_path / interface).mkdir()
            (tmp_path / interface / "af_unix").write_bytes(value)
    monkeypatch.setattr(outer, "Path", lambda _: tmp_path)
    if allowed:
        outer.require_socket_mediation()
    else:
        with pytest.raises(SecurityError):
            outer.require_socket_mediation()
