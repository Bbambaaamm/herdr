"""Resolver descriptor integration for the confinement approval.

The sealed resolver is not a generic root-owned runtime file: its parent and
data may be owned by the resolver service UID.  The descriptor namespace still
owns selector, target, ancestry, writability, and content binding.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat

import pytest

from herdr import credential_isolation, policy_launch, resolver_namespace
from herdr.credential_ingress_filter import filter_bytes
from herdr.security import SecurityError

RESOLVER_DATA = b"nameserver 192.0.2.53\n"
RESOLVER_TARGET = "/run/systemd/resolve/stub-resolv.conf"


def _make_approval(monkeypatch, tmp_path, *, resolver_data=RESOLVER_DATA,
                  resolver_target=RESOLVER_TARGET):
    approval_dir = tmp_path / "confinement"
    approval_dir.mkdir(mode=0o755)
    source_file = approval_dir / "worker-profile.apparmor"
    source_file.write_bytes((Path(__file__).resolve().parents[2]
        / "tools/offline_case_source/overlays/worker-profile.apparmor").read_bytes())
    source_file.chmod(0o444)
    loaded_digest = hashlib.sha256(b"isolated-loaded-policy-fixture").hexdigest()
    runtime_dir = approval_dir / "runtime-files"
    runtime_dir.mkdir(mode=0o755)
    runtime_paths = {}
    for name in credential_isolation.SYSTEM_RUNTIME_FILES:
        path = runtime_dir / hashlib.sha256(name.encode()).hexdigest()
        content = resolver_data if name == "/etc/resolv.conf" else (
            "approved-runtime:" + name).encode()
        path.write_bytes(content); path.chmod(0o444)
        runtime_paths[name] = path
    system_files = {name: hashlib.sha256(path.read_bytes()).hexdigest()
                    for name, path in runtime_paths.items()}
    record = {
        "schema_version": "herdr-worker-confinement-1",
        "profile": credential_isolation.WORKER_PROFILE,
        "source_sha256": hashlib.sha256(source_file.read_bytes()).hexdigest(),
        "loaded_sha256": loaded_digest,
        "filter_sha256": hashlib.sha256(filter_bytes()).hexdigest(),
        "system_files": system_files,
    }
    approval_file = approval_dir / "worker-confinement.json"
    approval_file.write_bytes(json.dumps(record, sort_keys=True,
                                         separators=(",", ":")).encode())
    approval_file.chmod(0o444)
    assert record["source_sha256"] == credential_isolation.WORKER_PROFILE_SOURCE_SHA256

    real_ancestry = policy_launch._verify_root_owned_ancestry
    def fixture_ancestry(path):
        if Path(path) in (approval_dir, runtime_dir):
            assert Path(path).is_dir() and not stat.S_IMODE(Path(path).stat().st_mode) & 0o022
        else:
            real_ancestry(path)
    monkeypatch.setattr(policy_launch, "_verify_root_owned_ancestry", fixture_ancestry)

    class FixturePath(type(Path())):
        def resolve(self, *args, **kwargs):
            if str(self) in runtime_paths:
                return FixturePath(runtime_paths[str(self)])
            return super().resolve(*args, **kwargs)
        def lstat(self, *args, **kwargs):
            info = super().lstat(*args, **kwargs)
            if self in (approval_file, source_file, *runtime_paths.values()):
                values = list(info); values[4] = 0
                return os.stat_result(values)
            return info
    monkeypatch.setattr(credential_isolation, "Path", FixturePath)
    monkeypatch.setattr(credential_isolation, "CONFINEMENT_APPROVAL", FixturePath(approval_file))
    monkeypatch.setattr(credential_isolation, "CONFINEMENT_SOURCE", FixturePath(source_file))
    monkeypatch.setattr(credential_isolation, "_loaded_profile_sha256", lambda: loaded_digest)
    monkeypatch.setattr(resolver_namespace, "read_host_resolver",
                        lambda *, host_uid=None: (resolver_target, resolver_data))
    return record, runtime_paths, FixturePath


def test_approved_confinement_accepts_resolver_990_descriptor(monkeypatch, tmp_path):
    record, _, _ = _make_approval(monkeypatch, tmp_path)
    assert credential_isolation._approved_confinement() == record


def test_approved_confinement_rejects_resolver_digest_drift(monkeypatch, tmp_path):
    _make_approval(monkeypatch, tmp_path)
    monkeypatch.setattr(resolver_namespace, "read_host_resolver",
                        lambda *, host_uid=None: (RESOLVER_TARGET, b"changed\n"))
    with pytest.raises(ValueError, match="approved resolver data changed"):
        credential_isolation._approved_confinement()


def test_approved_confinement_rejects_resolver_selector_990(monkeypatch, tmp_path):
    _make_approval(monkeypatch, tmp_path)
    def reject(*, host_uid=None):
        raise SecurityError("resolver selector must be root owned")
    monkeypatch.setattr(resolver_namespace, "read_host_resolver", reject)
    with pytest.raises(SecurityError, match="resolver selector must be root owned"):
        credential_isolation._approved_confinement()


def test_approved_confinement_rejects_non_resolver_990(monkeypatch, tmp_path):
    _, runtime_paths, FixturePath = _make_approval(monkeypatch, tmp_path)
    bash_path = str(runtime_paths["/bin/bash"])

    class NonResolver990(FixturePath):
        def resolve(self, *args, **kwargs):
            return NonResolver990(super().resolve(*args, **kwargs))
        def lstat(self, *args, **kwargs):
            info = super().lstat(*args, **kwargs)
            if str(self) == bash_path:
                values = list(info); values[4] = 990
                return os.stat_result(values)
            return info
    monkeypatch.setattr(credential_isolation, "Path", NonResolver990)
    with pytest.raises(ValueError, match="approved system runtime file changed"):
        credential_isolation._approved_confinement()