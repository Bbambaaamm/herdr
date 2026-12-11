# Worker01 H1 constructor operator procedure

The accepted Hermes and Python payloads are identified by the retained publication
record at /opt/herdr-h1-worker01-9300bde6/publication.json, digest
8c368ba6b3d3e2baf571a636cf5c1df6549285030852ffaecf59f12fbc7eb5cf.

After publishing the root-approved H1 host policy, run
`python3 -I -B scripts/compose-h1-worker01-outer.py --output /fresh/source`
as the unprivileged builder, with a new output directory. It verifies the
original file digests, renders the Worker01 units and checks the bridge's
complete module table before deriving the outer manifest. Use its result as
the source directory in an isolated copy of the existing reference builder.
Full materialization requires the original reference-context.json, its verified
origin tree and the pinned native CLI input. Source preparation alone grants
no execution authority.

The exact new code destination is /opt/herdr-h1-worker01-outer-9300bde6/code.
The H1 comparison allows the reviewed bridge and operator module only over
the previously published code. Both SDK and Python file inventories must
match the retained publication. The privileged OS operator uses the separately
measured distro Python 3.13. The SDK uses the published Python 3.14.

The host-policy operator supplies a protected schema-2 policy, the automatic
issuer policy, original claimed root identity, verified confinement and the
systemd case package. With a matching installation, the read-only
scripts/prepare-h1-worker01-request.py prints the complete time-bound proposal
and its SHA-256. Inside the reviewed installed operator, the driver action
--confirm-h1-authority-sha256 takes that digest, repeats the measurements and
publishes authority.json once in the original locked root custody. An existing
decision, spent attempt or uncertain publication stops the operation.

Use the existing operator unit exactly once, with its independent cleanup timer
already armed. After the root claim, seal and cgroup binding, the consumed
START_INTENT permits one root RPC. A separate durable send intent precedes
the RPC. The original controller must attest the authenticated constructor and
observe termination of its pinned process. Retain the identity, grant hash,
PID, start ticks, exit code and cleanup state. A lost reply or incomplete
cleanup requires reconciliation in the original custody. Never clear a marker
or submit a second run to obtain a receipt.

The reserved root task is h1-worker01-03414499dd0d1986968b2393d44275d0.
On its original dispatcher admission the reviewed worker reads the root-owned
/etc/herdr/h1-worker01-enrollment.json. It must bind the current boot, the
original publication record, purpose, exact task ID and canonical SHA-256 of
the admitted task excluding only the dispatcher nonce, parent PID, handshake
and claimed-at timestamp. The worker spends its one opportunity under the
existing queue lock, before allocating the normal root attempt. It persists
the ownership epoch in the canonical running task and returns to the operator.
An existing claim file, changed enrollment or interrupted write requires
reconciliation. The durable running task is the controller's original input.
No prompt, pane delivery or routing action is part of this worker path.
