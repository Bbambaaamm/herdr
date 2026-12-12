"""Issuer-side restrictions for the isolated Worker01 H1 constructor."""
import hashlib
import os
from datetime import datetime

from .capability import Egress
from .security import InvocationIdentity, NetworkAccess, SecurityError, canonical_json_bytes

CAPABILITY = "h1_gateway_init_only"
EXECUTOR = "hermes:1.0.gateway-bootstrap:sha256:a7fd71ae047b5fa9fcd4bd729731194c34f2ad8f0dd91b1a60fd5a20908b634a"
STAGE_TWO = "31d5aa12d4beb06428f652b67c93b25b56239ee9b1ec58ec479e6454348385f4"
REFERENCE = "pool:nous:h1-offline"


def require(ok, reason):
    if not ok:
        raise SecurityError(reason)


def require_bootstrap_scope(grant):
    scope = grant.scope
    routes = grant.provider_routes
    duration = datetime.fromisoformat(grant.expires_at) - datetime.fromisoformat(grant.issued_at)
    require(grant.is_active() and 0 < duration.total_seconds() <= 1500
            and grant.identity.consumer == "github:Bbambaaamm/herdr"
            and scope.capabilities == (CAPABILITY,) and scope.executors == (EXECUTOR,)
            and scope.providers == ("nous",) and grant.credential_refs == (REFERENCE,)
            and len(routes) == 1 and routes[0].credential_refs == (REFERENCE,)
            and routes[0].api_mode == "chat_completions"
            and routes[0].base_url == "https://inference-api.nousresearch.com/v1"
            and routes[0].max_egress == scope.max_egress == Egress.NONE
            and not (scope.tools or scope.permissions or grant.tool_rules or grant.approvals
                     or grant.parent_grant_hash or grant.process.enabled)
            and grant.runtime_assurance.network_access == NetworkAccess.NONE
            and scope.max_cost_microusd == 0, "H1 offline constructor grant required")


def measured_mode(request, raw, grant, peer):
    """Derive the expected v3 fields from the original live case and the kernel."""
    from . import host_configuration as host
    from .bootstrap_self_observation import MODE, measured_confinement
    from .case_roster import capture_context, digest
    from .trusted_observer import LinuxObserverOps

    require(os.uname().nodename.split(".")[0] == "herdr-worker-01"
            and raw["private_launch"].get("self_observation") == MODE
            and raw["code"]["files"].get("agent-stack/bin/agent-hermes-policy-run") == STAGE_TWO,
            "H1 Worker01 publication and authenticated kernel policy required")
    ops = LinuxObserverOps(host._read_configuration, InvocationIdentity)
    roster = ops.roster()
    roster.live(now=ops.now(), boot_id=ops.boot_id())
    ops.case_live(roster)
    require(roster.roles == ("root",) and roster.role_for(grant.identity) == "root"
            and ops.controller() == roster.document["controller"], "original H1 controller required")
    capture_context(roster, "root", request, peer)
    from .launch_plan_issuer import _proc_bytes
    argv = _proc_bytes(peer[0], "cmdline", 32768).rstrip(b"\0").split(b"\0")
    require(argv[4:] == [b"agent-stack/bin/offline-case-host-entry"],
            "exact roster controller entrypoint required")
    # The host-only pool entry is synthetic. No API key, token or password can
    # be introduced through these two profile members.
    files = request["proposal"]["approved_profile"]["files"]
    auth = canonical_json_bytes({"credential_pool": {"nous": [{"id": "h1-offline"}]}})
    require(files.get("auth.json") == hashlib.sha256(auth).hexdigest()
            and files.get(".env") == hashlib.sha256(b"").hexdigest(), "inert H1 profile required")
    record, source, loaded, program = measured_confinement()
    return {"mode": MODE, "role": "root", "roster_sha256": roster.sha256,
            "worker_source_sha256": source, "loaded_policy_sha256": loaded,
            "filter_program_sha256": program, "system_files_sha256": digest(record["system_files"])}


def consume(parent_fd, identity):
    """Durably spend the identity before ticket visibility, including ambiguous failures."""
    name = ".h1-consumed-" + hashlib.sha256(canonical_json_bytes(identity.to_json())).hexdigest()
    fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, 0o400, dir_fd=parent_fd)
    try:
        os.fsync(fd)
        os.fsync(parent_fd)
    finally:
        os.close(fd)
