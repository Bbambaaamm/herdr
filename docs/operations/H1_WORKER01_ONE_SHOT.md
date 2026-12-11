# Worker01 H1 constructor operator procedure

The accepted Hermes and Python payloads are identified by the retained publication
record at /opt/herdr-h1-worker01-9300bde6/publication.json, digest
8c368ba6b3d3e2baf571a636cf5c1df6549285030852ffaecf59f12fbc7eb5cf.

For the H1 variant apply h1-worker01-outer.patch.txt to a fresh copy of the
tools/offline_case_source inputs (the case anchor unit has CRLF context; git apply
--ignore-space-change accepts that file). Apply the H1 launcher patch to the code
tree and include herdr/h1_outer_case.py. Preserve the frozen historical package.
The code comparison allows the reviewed host bridge and operator module only.
The SDK and Python inventories must still equal the retained publication.
The operator uses the separately pinned Worker01 distro interpreter. The SDK
uses the published Python 3.14. Recompute the installed package and unit
inventories via the existing composition and root publisher before activation.
No package is installable on the strength of the source patches alone.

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
