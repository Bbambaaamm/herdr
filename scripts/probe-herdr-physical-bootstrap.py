#!/usr/bin/env python3
"""Exercise the complete physical bootstrap with installed Hermes, without a provider.

This is an explicit operator probe. It freezes host-approved source bytes into
private copies, runs only Hermes --version in an owned sandbox, persists and
physically verifies the continuation before allowing its acknowledgement.
It does not change a live service, credential, profile or release.
"""
from __future__ import annotations
import argparse,shutil,hashlib,importlib.machinery,importlib.util,json,os,shlex,stat,subprocess,sys,tempfile,time,uuid
from dataclasses import replace
from pathlib import Path

def inventory(source, *, max_bytes, max_file):
    files={};executable=[];total=0
    for directory,dirs,names in os.walk(source,followlinks=False):
        dirs[:]=sorted(name for name in dirs if name not in {"__pycache__","node_modules"}
                       and not (Path(directory)/name).is_symlink())
        for name in sorted(names):
            path=Path(directory)/name
            info=path.lstat()
            if not stat.S_ISREG(info.st_mode): continue
            if info.st_size>max_file: raise ValueError("runtime file exceeds approved bound")
            total+=info.st_size
            if total>max_bytes or len(files)>=65536: raise ValueError("runtime inventory exceeds bound")
            relative=path.relative_to(source).as_posix()
            files[relative]=hashlib.sha256(path.read_bytes()).hexdigest()
            if info.st_mode&0o111: executable.append(relative)
    return files,tuple(executable)

def pin_continuation_peer(receipt):
    """Pin the authenticated OS process while it is blocked on the host ACK."""
    from herdr.policy_launch import process_start_ticks

    fd = os.pidfd_open(receipt.peer_pid)
    try:
        if process_start_ticks(receipt.peer_pid) != receipt.process_start_ticks:
            raise RuntimeError("bootstrap peer identity changed")
        return fd
    except BaseException:
        os.close(fd)
        raise


def finish_bootstrap(process, peer_fd):
    """Require a normal supervisor exit and the end of the exact SDK peer."""
    process.stdin.close()
    if process.wait(timeout=3) != 0:
        raise RuntimeError("bootstrap supervisor exited unsuccessfully")
    import select
    observer = select.poll()
    observer.register(peer_fd, select.POLLIN)
    if not any(events & select.POLLIN for _, events in observer.poll(3000)):
        raise RuntimeError("bootstrap peer still running")


def require_bootstrap_issuer(handoff):
    from herdr.launch_plan_issuer import AutomaticLaunchPlanClient
    if not isinstance(getattr(handoff, "automatic_issuer", None), AutomaticLaunchPlanClient):
        raise RuntimeError("protected SDK test requires native automatic issuer")


def protected_bootstrap():
    """Run only as the immutable entrypoint named by the isolated root issuer."""
    from herdr.credential_isolation import _process_tree, _approved_confinement
    from herdr.host_configuration import _read_configuration, build_host_policy_factory
    from herdr.host_reference_binding import require_bootstrap_scope
    from herdr.launch_plan_issuer import _policy, _host_peer, _digest, protect_host_process
    from herdr.policy_launch import verify_retained_policy_evidence
    from herdr.security import SecurityGrant, canonical_json_bytes

    def need(ok, reason):
        if not ok:
            raise RuntimeError(reason)

    from herdr.native_fd_handoff import ENTRYPOINT
    from herdr.launch_environment import require_clean_environment
    protect_host_process()
    issuer, policy = _policy()
    _host_peer(os.getpid(), os.getuid(), os.getgid(), issuer, policy)
    script = Path(__file__).resolve(strict=True)
    root = Path(policy["code"]["source"])
    need(script == root / "scripts/probe-herdr-physical-bootstrap.py"
         and set(issuer["entrypoints"]) == {"scripts/probe-herdr-physical-bootstrap.py",
               ENTRYPOINT},
         "dedicated bootstrap publication and issuer required")
    consumer = "github:Bbambaaamm/herdr"
    need(set(policy["templates"]) == {consumer}, "isolated single-consumer test policy required")
    ceiling = SecurityGrant.from_dict(policy["templates"][consumer])
    require_bootstrap_scope(ceiling)
    identity = ceiling.identity
    private = policy["private_launch"]
    test_members = {"auth.json": b"{}", ".env": b"",
                    "config.yaml": canonical_json_bytes({"model": {"provider": "none", "default": "inert"},
                                                         "fallback_providers": [], "fallback_model": []}),
                    "herdr-sdk-policy.json": canonical_json_bytes({"schema_version": 1,
                        "managed_scope": "none", "fallback_chain": "empty"})}
    expected_files = {name: hashlib.sha256(data).hexdigest() for name, data in test_members.items()}
    need(private["profile"]["files"] == expected_files and
         private.get("self_observation") == "authenticated-root-kernel-v1",
         "dedicated inert profile and authenticated kernel observation required")
    case = _read_configuration(Path("/etc/herdr/sdk-bootstrap-case.json"))
    need(set(case) == {"version", "commit", "tree", "policy_sha256", "issuer_sha256",
                       "confinement_sha256", "case_sha256", "native_sha256", "identity",
                       "publication_approval_sha256", "host", "nonce"}
         and case["version"] == 1 and case["host"] == os.uname().nodename.split(".")[0] == "quantlab-staging-01"
         and case["policy_sha256"] == _digest(policy) and case["issuer_sha256"] == _digest(issuer)
         and case["identity"] == identity.to_json() and case["confinement_sha256"] == _digest(_approved_confinement()),
         "protected operator case binding changed")
    import re
    need(re.fullmatch(r"[a-f0-9]{32}", case["nonce"]) and re.fullmatch(r"[a-f0-9]{40}", case["commit"]),
         "invalid protected test identity")
    publication = policy["private_launch"]["runtime_publication"]
    need(publication["version"] == "managed-" + case["commit"] and
         publication["approval_sha256"] == case["publication_approval_sha256"], "wrong published source")
    # Use the same reviewed Git tree calculation and unit/fixture pins as the
    # physical envelope. No preparation subprocess or fixture server is used.
    spec = importlib.util.spec_from_file_location("herdr_clean_envelope", root / "tests/physical/clean_envelope.py")
    envelope = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(envelope)
    need(case["case_sha256"] == envelope.CASE and hashlib.sha256(
        (root / "tests/physical/offline_case_inputs.json").read_bytes()).hexdigest() == envelope.CASE,
        "offline case changed")
    need(publication["trees"]["hermes"]["manifest_sha256"] == envelope.SDK_MANIFEST and
         publication["trees"]["python"]["manifest_sha256"] == envelope.PYTHON_MANIFEST,
         "SDK or interpreter manifest changed")
    members = {}
    executable = set(policy["code"]["executable_files"])
    for name in policy["code"]["files"]:
        path = root / name
        data = envelope.read_pin(path, policy["code"]["files"][name], owner=0, allow_empty=True)
        need(bool(path.lstat().st_mode & 0o111) == (name in executable), "published file mode changed")
        blob = hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).digest()
        members[name] = (blob, name in executable)
    need(envelope.reviewed_git_tree(members) == case["tree"], "reviewed Git tree changed")
    group = "/system.slice/herdr-clean-" + case["nonce"] + ".service"
    need(issuer["host_cgroups"] == [group], "dedicated bounded host service required")
    envelope.verify_unit(case)
    native = Path("/home/agentops/.local/bin/herdr")
    need(native.stat().st_size <= 33554432 and hashlib.sha256(native.read_bytes()).hexdigest()
         == case["native_sha256"] == "2a02fed16beb651ef006e1d43f048f652ca4dc58ad053cd2d44450563d5c54b7",
         "native binary pin changed")
    sys.path.insert(0, str(root / "agent-stack/bin"))
    from agent_durable_sandbox import command, inner_pid, verify
    def current_case():
        need(_read_configuration(Path("/etc/herdr/sdk-bootstrap-case.json")) == case
             and _policy() == (issuer, policy) and ceiling.is_active(), "protected case changed or expired")
    current_case()
    factory = build_host_policy_factory()
    require_bootstrap_issuer(factory.private_plan_handoff)
    evidence = factory.storage / ("sdk-bootstrap-" + case["nonce"])
    evidence.mkdir(mode=0o700)
    def retain(name, value):
        with (evidence / name).open("xb") as stream:
            stream.write(canonical_json_bytes(value)); stream.flush(); os.fsync(stream.fileno())
        directory = os.open(evidence, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    retain("intent.json", {"case_sha256": _digest(case), "identity": identity.to_json()})
    workspace = Path(ceiling.workspace_root)
    launch = factory.prepare(identity=identity, workspace=workspace, tools=(), permissions=())
    profile = launch.private_profile_snapshot
    marker = "herdr-sdk-" + case["nonce"]
    process = None
    peer_fds = []
    from threading import Event
    observed = Event()
    exited = False
    try:
        frozen_policy = root / "agent-stack/policy-bin/herdr"
        argv = launch.prepare_private_command(lambda: command(workspace, native, writable=(),
            policy=frozen_policy, root_workspace_writable=False, policy_mount=launch.mount,
            admission_root=factory.task_store_root, pinned_worktree=launch.mount.private_workspace_pin,
            private_profile_snapshot=profile, hermes_profile=profile.name))
        from herdr.host_bootstrap import PYTHON_TARGET, PYTHON_EXECUTABLE
        from herdr.launch_plan_issuer import HOST_ENTRYPOINT
        from herdr.ownership_epoch import NAMESPACE_CUSTODIAN
        python = next(row for row in policy["runtime"] if row["target"] == str(PYTHON_TARGET))
        require_bootstrap_issuer(launch.private_plan_handoff)
        need(launch.mount.private_fd_handoff and launch.mount.private_mount_plan is not None
             and argv[:5] == ["/usr/bin/python3", "-I", "-S", "-c", NAMESPACE_CUSTODIAN]
             and argv[6:11] == [str(Path(python["source"]) / PYTHON_EXECUTABLE), "-I", "-B",
                                  str(root / HOST_ENTRYPOINT), ENTRYPOINT],
             "expected approved native descriptor transport")
        env = dict(os.environ, **launch.environment())
        env["HERDR_DURABLE_TASK_PANE"] = marker
        require_clean_environment(env)
        with (evidence / "stderr").open("xb") as diagnostics:
            process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                       stderr=diagnostics, env=env)
        until = time.monotonic() + 30
        pid = None
        while not pid:
            need(process.poll() is None and time.monotonic() < until, "sandbox did not start")
            try:
                descendants = _process_tree(process.pid)
                rows = [{"pid": item} for item in descendants if Path(f"/proc/{item}/comm").read_text().strip() == "bash"]
            except FileNotFoundError:
                time.sleep(.05)
                continue
            pid = inner_pid({"foreground_processes": rows}, marker)
            if not pid:
                time.sleep(.05)
        need(verify(pid, native, marker, policy=frozen_policy, pinned_worktree=launch.mount.private_workspace_pin,
                    policy_mount=launch.mount, private_profile_snapshot=profile), "sandbox verification denied")
        attestation = {"authority": "herdr-runtime", **identity.to_json(), "sandbox_pid": pid,
                       "approved_profile": profile.identity, "case_sha256": _digest(case)}
        launch.verify_private_handoff()
        launch.seal(pid, attestation, tools=(), permissions=())
        def continuation(proof):
            verify_retained_policy_evidence(proof, identity=identity, pid=pid, attestation=attestation)
            need(not peer_fds, "duplicate continuation")
            peer_fds.append(pin_continuation_peer(launch._bootstrap_receipt))
            retain("continuation.json", proof)
            return True
        def initialized(actual_identity, grant_hash, observation):
            receipt = launch._published_bootstrap_receipt
            need(actual_identity == identity and grant_hash == launch.grant.hash and receipt is not None
                 and observation == {"phase": "sdk_profile_init", "outcome": "initialized"}, "SDK receipt binding changed")
            launch.verify_bootstrap()
            retain("sdk-profile.json", {"identity": identity.to_json(), "grant_sha256": grant_hash,
                   "peer_pid": receipt.peer_pid, "process_start_ticks": receipt.process_start_ticks,
                   "observation": observation})
            observed.set()
            return True
        launch.mount.bootstrap.case_live_guard = current_case
        launch.mount.bootstrap.bootstrap_profile_initialized = initialized
        launch.set_continuation_sink(continuation)
        current_case()
        launch.arm_bootstrap()
        args = ["/run/herdr/policy-code/agent-stack/policy-bin/hermes", "--profile", profile.name, "sdk-bootstrap-only"]
        process.stdin.write((shlex.join(args) + '; exit "$?"\n').encode())
        process.stdin.flush()
        process.stdin.close()
        need(process.wait(timeout=120) == 0 and len(peer_fds) == 1 and
             observed.is_set(), "SDK bootstrap receipt or normal exit missing")
        finish_bootstrap(process, peer_fds[0])
        exited = True
        retain("exit.json", {"exit": process.returncode, "peer_exited": True})
    finally:
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill(); process.wait(timeout=5)
        for fd in peer_fds:
            os.close(fd)
        if exited:
            launch.cleanup_after_pane_closed()
        else:
            retain("unsettled.json", {"identity": identity.to_json(), "requires_reconciliation": True})
    print(json.dumps({"status": "sdk_profile_initialized", "evidence": str(evidence)}))
    return 0




def main():
    if sys.argv[1:] == ["--protected-sdk-bootstrap"]:
        return protected_bootstrap()
    parser=argparse.ArgumentParser()
    parser.add_argument("--repo-root",default=str(Path(__file__).resolve().parents[1]))
    parser.add_argument("--tamper-stdlib",action="store_true")
    parser.add_argument("--deny-continuation",action="store_true")
    parser.add_argument("--tamper-runtime-library",action="store_true")
    parser.add_argument("--poison-loader",action="store_true")
    parser.add_argument("--stale-fence",action="store_true")
    ns=parser.parse_args()
    repo=Path(ns.repo_root).resolve()
    sys.path.insert(0,str(repo))
    from herdr.policy_launch import (ApprovedTree,HostPolicyLaunchFactory,CODE_TARGET,
        RUNTIME_TARGETS,verify_retained_policy_evidence)
    from herdr.security import (InvocationIdentity,NetworkAccess,ProcessPolicy,RiskClass,
        RuntimeAssurance,SecurityGrant,ToolRule,canonical_json_bytes)
    from herdr.capability import CapabilityScope,DataClass,Egress,Retention,Training
    loader=importlib.machinery.SourceFileLoader("herdr_physical_launcher_probe",
        str(repo/"agent-stack/bin/agent-hermes-policy-run"))
    spec=importlib.util.spec_from_loader(loader.name,loader)
    launcher=importlib.util.module_from_spec(spec);loader.exec_module(launcher)
    loader=importlib.machinery.SourceFileLoader("herdr_physical_sandbox_probe",
        str(repo/"agent-stack/bin/agent_durable_sandbox.py"))
    spec=importlib.util.spec_from_loader(loader.name,loader)
    sandbox=importlib.util.module_from_spec(spec);sys.modules[spec.name]=sandbox;loader.exec_module(sandbox)
    manifest={}
    names=set(subprocess.check_output(["git","-C",str(repo),"ls-files","-z"]).split(b"\0"))
    for line in (repo/"provenance/CANONICAL_SOURCE_MANIFEST.sha256").read_text().splitlines():
        name=line.split("  ",1)[1]
        if Path(name).is_absolute() or ".." in Path(name).parts: raise ValueError("invalid manifest source")
        names.add(name.encode())
    for name in names:
        if name:
            name=name.decode();path=repo/name
            if stat.S_ISREG(path.lstat().st_mode): manifest[name]=hashlib.sha256(path.read_bytes()).hexdigest()
    code=ApprovedTree(repo,CODE_TARGET,manifest,
                      tuple(name for name in manifest if (repo/name).stat().st_mode&0o111),
                      max_bytes=64*1024*1024,max_file_bytes=8*1024*1024)
    runtime=[]
    for target in sorted(RUNTIME_TARGETS):
        files,executable=inventory(target,max_bytes=1024*1024*1024,max_file=128*1024*1024)
        runtime.append(ApprovedTree(target,target,files,executable,
                                   max_bytes=1024*1024*1024,max_file_bytes=128*1024*1024))
    with tempfile.TemporaryDirectory(prefix="herdr-physical-bootstrap-",dir="/home/agentops/tmp") as temp:
        host=Path(temp);storage=host/"authority";storage.mkdir(mode=0o700)
        workspace=host/"worktrees"/"workspace";workspace.mkdir(parents=True)
        config=host/"config";config.mkdir();releases=host/"releases";releases.mkdir()
        sandbox.HERDR_CONFIG=config;sandbox.HERDR_RELEASES=releases;sandbox.DEFAULT_WRITABLE=()
        cli=host/"herdr";cli.write_text("#!/bin/sh\nexit 0\n");cli.chmod(0o755)
        policy=host/"cli-policy";policy.write_text("#!/bin/sh\nexit 2\n");policy.chmod(0o555)
        result=host/"results"/"probe.result.json";result.parent.mkdir();result.touch()
        identity=InvocationIdentity("github:Bbambaaamm/herdr","physical-probe-agent","physical-parent",
            "physical-parent-task","physical-probe-task","physical-"+uuid.uuid4().hex,1)
        scope=CapabilityScope(providers=(),capabilities=("tool_use",),executors=(launcher.HERMES_EXECUTOR,),
            tools=("read_file",),permissions=("repo:read",),regions=("eu-central",),
            data_classes=(DataClass.INTERNAL,),input_modalities=("text",),output_modalities=("text",),
            max_cost_microusd=0,max_context_tokens=8192,max_egress=Egress.NONE,
            max_retention=Retention.ZERO,training=Training.EXCLUDED)
        grant=SecurityGrant(workspace_root=str(workspace),grant_id="physical-bootstrap-probe",
            identity=identity,scope=scope,tool_rules=(ToolRule("read_file",RiskClass.READ,
              ("path","offset","limit"),("path",),(str(workspace),)),),
            process=ProcessPolicy(False,(),NetworkAccess.NONE),runtime_assurance=RuntimeAssurance(
              False,None,NetworkAccess.NONE,(),False),provider_routes=(),credential_refs=(),
            approvals=(),approval_required_for=(),issued_at="2026-01-01T00:00:00+00:00",
            expires_at="2030-01-01T00:00:00+00:00")
        if ns.tamper_stdlib or ns.tamper_runtime_library:
            # Change only a private source copy and approve its changed snapshot
            # hash. The audit-known independent stdlib pin must still reject it.
            changed=host/"tampered-python";changed.mkdir()
            python=next(definition for definition in runtime if definition.target==launcher.PYTHON_ROOT)
            for name in python.files:
                destination=changed/name;destination.parent.mkdir(parents=True,exist_ok=True)
                shutil.copy2(python.source/name,destination)
            relative=("lib/python3.11/encodings/__init__.py" if ns.tamper_stdlib
                      else "lib/libpython3.11.so.1.0")
            entry=changed/relative
            entry.write_bytes(entry.read_bytes()+bytes([10])+b"HERDR_PRIVATE_RUNTIME_CORRUPTION"+bytes([10]))
            files=dict(python.files);files[relative]=hashlib.sha256(entry.read_bytes()).hexdigest()
            runtime=[replace(definition,source=changed,files=files) if definition is python else definition
                     for definition in runtime]
        factory=HostPolicyLaunchFactory(code=code,runtime=tuple(runtime),storage=storage,
                                       authorize=lambda **kw:grant)
        launch=factory.prepare(identity=identity,workspace=workspace,tools=scope.tools,
                               permissions=scope.permissions)
        fd=os.open(workspace,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
        info=os.fstat(fd);pin=sandbox.PinnedWorktree(workspace,fd,info.st_dev,info.st_ino,workspace.parent)
        marker="physical-"+uuid.uuid4().hex
        env={**os.environ,**launch.environment(),"HERDR_DURABLE_TASK_PANE":marker,
             "HERMES_HOME":"/tmp/herdr-isolated-home"}
        poison_marker=host/"results"/"native-constructor-executed"
        if ns.poison_loader:
            source=host/"loader-poison.c";library=host/"loader-poison.so"
            source.write_text('#include <stdio.h>\n__attribute__((constructor)) static void run(void){FILE *f=fopen('+
                              json.dumps(str(poison_marker))+',"w");if(f){fputs("executed",f);fclose(f);}}\n')
            subprocess.run(["/usr/bin/cc","-shared","-fPIC",str(source),"-o",str(library)],
                           check=True,capture_output=True,timeout=10)
            env.update(LD_PRELOAD=str(library),LD_AUDIT=str(library),
                       LD_LIBRARY_PATH=str(host),LD_TRACE_LOADED_OBJECTS="1",GLIBC_TUNABLES="unsafe")
        from herdr.launch_environment import sanitize_environment,require_clean_environment
        env=sanitize_environment(env);require_clean_environment(env)
        args=sandbox.command(workspace,cli,writable=(result,),policy=policy,
             child_workspace_writable=False,pinned_worktree=pin,policy_mount=launch.mount)
        process=subprocess.Popen(args,stdin=subprocess.PIPE,stdout=subprocess.DEVNULL,
                                 stderr=subprocess.PIPE,env=env)
        peer_fds=[]
        try:
            pid=None
            for _ in range(150):
                if process.poll() is not None: raise RuntimeError(process.stderr.read(8192).decode())
                rows=[]
                for proc in Path("/proc").iterdir():
                    if not proc.name.isdigit(): continue
                    try:
                        with (proc/"environ").open("rb") as stream: raw=stream.read(262145)
                        if ("HERDR_DURABLE_TASK_PANE="+marker).encode() in raw.split(b"\0"):
                            rows.append({"pid":int(proc.name)})
                    except OSError: pass
                pid=sandbox.inner_pid({"foreground_processes":rows},marker)
                if pid: break
                time.sleep(.02)
            if not pid: raise RuntimeError("owned sandbox shell unavailable")
            if not sandbox.verify(pid,cli,marker,policy=policy,pinned_worktree=pin,
                                  child_workspace_writable=False,policy_mount=launch.mount):
                raise RuntimeError("physical sandbox not verified")
            attestation={"authority":"herdr-runtime","task_id":identity.task_id,
                "run_token":identity.run_token,"sandbox_pid":pid}
            launch.seal(pid,attestation,tools=scope.tools,permissions=scope.permissions)
            observations=[]
            durable=host/"continuation.json"
            def publish(proof):
                # This function runs while the stage-two process is blocked on ACK,
                # so the independent verifier observes the actual retained process.
                verify_retained_policy_evidence(proof,identity=identity,pid=pid,attestation=attestation)
                if ns.deny_continuation: return False
                if peer_fds:
                    raise RuntimeError("duplicate bootstrap peer")
                peer_fds.append(pin_continuation_peer(launch._bootstrap_receipt))
                with durable.open("xb") as stream:
                    stream.write(canonical_json_bytes(proof));stream.flush();os.fsync(stream.fileno())
                directory=os.open(host,os.O_RDONLY|os.O_DIRECTORY)
                try: os.fsync(directory)
                finally: os.close(directory)
                observations.append(proof)
                return True
            launch.set_continuation_sink(publish);launch.arm_bootstrap()
            script=("export HERDR_POLICY_FENCING_TOKEN=2; " if ns.stale_fence else "")
            script+="mkdir -p /tmp/herdr-isolated-home; hermes --version > "+shlex.quote(str(result))+" 2>&1\n"
            if not (ns.tamper_stdlib or ns.tamper_runtime_library or ns.deny_continuation or ns.stale_fence):
                script = script.rstrip("\n") + '; exit "$?"\n'
            process.stdin.write(script.encode());process.stdin.flush()
            output=None
            denial=ns.tamper_stdlib or ns.tamper_runtime_library or ns.deny_continuation or ns.stale_fence
            expected=("before interpreter exec" if ns.tamper_stdlib or ns.tamper_runtime_library
                      else "identity mismatch" if ns.stale_fence else "authority")
            for _ in range(400):
                terminal = process.poll() is not None
                output=result.read_text() if result.stat().st_size else None
                if output and ((denial and expected in output) or (not denial and observations and "0.21.5" in output)):
                    break
                if terminal:
                    break
                time.sleep(.05)
            if denial:
                if (output is None or expected not in output or "HERDR_CORRUPT_STDLIB_EXECUTED" in output
                        or "0.21.5" in output or observations or durable.exists()
                        or launch._published_bootstrap_receipt is not None):
                    raise RuntimeError("invalid bootstrap denial evidence: "+str(output)[:4096])
                print(json.dumps({"status":"PASS","denied_before_hermes":True,
                    "case":("tampered_stdlib" if ns.tamper_stdlib else
                            "tampered_runtime_library" if ns.tamper_runtime_library else
                            "stale_fence" if ns.stale_fence else "durable_sink_denied"),
                    "live_provider_used":False,"live_config_changed":False},sort_keys=True))
                return 0
            if not observations or output is None or "0.21.5" not in output:
                raise RuntimeError("physical continuation/version probe failed: "+result.read_text()[:4096])
            if poison_marker.exists(): raise RuntimeError("native loader code executed before sanitization")
            receipt=launch._published_bootstrap_receipt
            if receipt is None or json.loads(durable.read_bytes())!=observations[0]:
                raise RuntimeError("durable continuation did not precede Hermes startup")
            finish_bootstrap(process, peer_fds[0])
            exit_evidence = {"peer_pid": receipt.peer_pid, "process_start_ticks": receipt.process_start_ticks,
                             "peer_exited": True, "supervisor_exit": process.returncode}
            success = {"status":"PASS","termination":exit_evidence,"physical_bootstrap":True,"socket_fd_bind":True,
                "schema_version":observations[0]["schema_version"],
                "pre_ack_physical_verification":True,"durable_receipt":True,
                "same_process_pinned_interpreter":True,"native_loader_controls_removed":True,
                "poison_loader":ns.poison_loader,"live_provider_used":False,
                "live_config_changed":False}
        finally:
            for peer_fd in peer_fds:
                os.close(peer_fd)
            if process is not None:
                if not process.stdin.closed:
                    process.stdin.close()
                try: process.wait(timeout=3)
                except subprocess.TimeoutExpired: process.kill();process.wait(timeout=3)
            pin.close();launch.cleanup_after_pane_closed()
        print(json.dumps(success, sort_keys=True))
    return 0

if __name__=="__main__": raise SystemExit(main())
