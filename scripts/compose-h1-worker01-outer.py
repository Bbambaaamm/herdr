#!/usr/bin/env python3
"""Materialize reviewed outer source for the existing immutable-reference builder."""
import argparse
import ast
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

REPO = Path(__file__).resolve().parents[1]
SOURCE = REPO / "tools/offline_case_source"
PATCHES = REPO / "integrations/hermes-patches"


def compose(output, policy):
    from herdr.h1_outer_case import OUTER_BRIDGE
    from herdr.h1_issuer import EXECUTOR

    output.mkdir(mode=0o700, parents=False, exist_ok=False)
    build = json.loads((SOURCE / "integration-manifest.json").read_bytes())
    for name in build["files"]:
        src = SOURCE / name
        raw = src.read_bytes()
        if hashlib.sha256(raw).hexdigest() != build["files"][name]:
            raise ValueError(f"historical input changed: {name}")
        dst = output / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(raw)
    for name in ("accepted-source-index.json", "canonical-core-index.json", "runtime-input-index.json",
                 "verify_runtime_history.py"):
        shutil.copyfile(SOURCE / name, output / name)
    subprocess.run(["git", "apply", "--ignore-space-change", str(PATCHES / "h1-worker01-outer.patch.txt")],
                   cwd=output, env={"PATH": os.defpath, "GIT_CEILING_DIRECTORIES": str(output.parent)}, check=True)
    # This subprocess uses the same bounded, protected policy reader and the
    # freshly composed deterministic renderers. Import no reference inputs.
    code = """import sys
from pathlib import Path
sys.path[:0]=[sys.argv[1], sys.argv[2]]
from herdr.host_configuration import _read_configuration
from offline_case.publication import source_runtime_outputs
p=_read_configuration(Path(sys.argv[3]))
for name, data in source_runtime_outputs(p).items():
    (Path(sys.argv[1])/name).write_bytes(data)
"""
    subprocess.run([sys.executable, "-I", "-B", "-c", code, str(output), str(REPO), str(policy)], check=True)
    # The patch to the production core contains its immutable bridge inventory.
    import tempfile
    bridge_rel = Path("agent-stack/bin/offline-case-host-entry")
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / bridge_rel
        target.parent.mkdir(parents=True)
        shutil.copyfile(REPO / bridge_rel, target)
        subprocess.run(["git", "apply", "--include=" + bridge_rel.as_posix(),
                        str(PATCHES / "h1-gateway-launcher.patch.txt")], cwd=tmp, check=True)
        raw = target.read_bytes()
    if hashlib.sha256(raw).hexdigest() != OUTER_BRIDGE:
        raise ValueError("reviewed H1 bridge changed")
    table = next(ast.literal_eval(n.value) for n in ast.parse(raw).body if isinstance(n, ast.Assign)
                 and getattr(n.targets[0], "id", None) == "EXPECTED_PACKAGE")
    for name, digest in table.items():
        if hashlib.sha256((output / name).read_bytes()).hexdigest() != digest:
            raise ValueError(f"H1 bridge rejects {name}")
    files = {name: hashlib.sha256((output / name).read_bytes()).hexdigest() for name in build["files"]}
    build["executor"] = EXECUTOR
    build["files"] = files
    build["host_source"] = files["overlays/host-profile.apparmor"]
    for target, name in build["overlay_targets"].items():
        build["core_files"][target.removeprefix("composed-core/")] = files[name]
    data = json.dumps(build, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")
    (output / "integration-manifest.json").write_bytes(data)
    return hashlib.sha256(data).hexdigest()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    sys.path.insert(0, str(REPO))
    print("SOURCE_MANIFEST_SHA256=" + compose(args.output.absolute(), Path("/etc/herdr/host-policy.json")))
