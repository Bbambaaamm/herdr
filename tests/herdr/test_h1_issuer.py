from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json
import os

import pytest

from herdr import h1_issuer, launch_plan_issuer as issuer
from herdr.bootstrap_self_observation import MODE, MODE_KEYS, WORKER_SOURCE
from herdr.capability import Egress
from herdr.host_bootstrap import bootstrap_proof
from herdr.private_mount_plan import request_for
from herdr.security import NetworkAccess, SecurityError, canonical_json_bytes
from tests.herdr.test_launch_plan_issuer import physical, live
from tests.herdr.test_security import assurance, grant


def offline_grant(path):
    g = grant(path, providers=("nous",), tools=(), runtime=assurance(network_access=NetworkAccess.NONE))
    ref = h1_issuer.REFERENCE
    route = replace(g.provider_routes[0], base_url="https://inference-api.nousresearch.com/v1",
                    api_mode="chat_completions", credential_refs=(ref,), max_egress=Egress.NONE)
    now = datetime.now(UTC)
    return replace(g, identity=replace(g.identity, consumer="github:Bbambaaamm/herdr"),
                   scope=replace(g.scope, capabilities=(h1_issuer.CAPABILITY,), permissions=(),
                                 executors=(h1_issuer.EXECUTOR,), max_egress=Egress.NONE, max_cost_microusd=0),
                   credential_refs=(ref,), provider_routes=(route,), issued_at=now.isoformat(),
                   expires_at=(now + timedelta(minutes=5)).isoformat())


def test_constructor_scope(tmp_path):
    g = offline_grant(tmp_path)
    h1_issuer.require_bootstrap_scope(g)
    for scope in (replace(g.scope, max_cost_microusd=1), replace(g.scope, permissions=("repo:read",)),
                  replace(g.scope, capabilities=("reasoning",)), replace(g.scope, executors=("other",))):
        with pytest.raises(SecurityError):
            h1_issuer.require_bootstrap_scope(replace(g, scope=scope))


def test_identity_consumed_once_across_requests_and_reopen(tmp_path):
    identity = offline_grant(tmp_path).identity
    def take(_):
        parent = os.open(tmp_path, os.O_DIRECTORY)
        try:
            h1_issuer.consume(parent, identity)
            return True
        except FileExistsError:
            return False
        finally:
            os.close(parent)
    with ThreadPoolExecutor(max_workers=4) as threads:
        assert sum(threads.map(take, range(8))) == 1
    assert not take(None)


def test_physical_h1_requires_exact_v3_and_network_namespace(physical):
    p = physical
    g = offline_grant(p.live.work.logical)
    entries = [e for e in p.plan["descriptors"] if e["kind"] != "reserved-result"]
    argv = list(p.argv)
    at = argv.index("--bind-fd")
    del argv[at:at+3]
    argv.insert(argv.index("--unshare-user"), "--unshare-net")
    mode = dict.fromkeys(MODE_KEYS, "1"*64)
    mode.update(mode=MODE, role="root", worker_source_sha256=WORKER_SOURCE)
    proof_path = p.bootstrap.path / "immutable-trees.json"
    old = json.loads(proof_path.read_bytes())
    proof = bootstrap_proof(g.identity, old["trees"], approved_profile=p.profile, self_observation=mode)
    proof_path.chmod(0o600)
    proof_path.write_bytes(canonical_json_bytes(proof))
    proof_path.chmod(0o444)
    def validate(args, expected):
        issuer._physical(request_for(g.identity, entries, args), args, g, p.profile,
                         [e["fd"] for e in entries], p.raw, h1_mode=expected)
    validate(argv, mode)
    with pytest.raises(SecurityError):
        validate([a for a in argv if a != "--unshare-net"], mode)
    with pytest.raises(SecurityError):
        validate(argv, dict(mode, roster_sha256="0"*64))
