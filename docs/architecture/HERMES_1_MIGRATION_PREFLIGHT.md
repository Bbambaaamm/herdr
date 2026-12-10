# Hermes 1.0 migration – offline candidate, not deployment authority

Refs #76, #103, #268, #78 and #53. Existing PRs #274/#275/#283 retain their ownership. One installed production Hermes per host; no additional permanent SDK. Do not retry the superseded source-archive transfer.

Candidate: Staging checkout a0f71f4bfe8001a08ef4df7d7b1cf06906a55662 (observed version 1.0.0+1106). Worker01 currently 0.21.5 with a non-Git runtime. The production executor pin and TUI hash remain unchanged.

This draft adds offline source observations and candidate-specific dispatch shape, canonical owner and connector forwarding primitives. These are preparation for integration, not a fully ported guard. Never wire them into live execution without the missing host-authenticated task/turn binding and full source/venv/stdlib attestation. The candidate must not become trusted on the strength of seven observed hashes. No approval or policy changes.

Known drift:
- tools.calls.handle_function_call is the actual function; model_tools is a legacy re-export. Patch the canonical owner plus alias and verify cached/imported call sites.
- Middleware and authorized-dispatch add keyword-only emit_tool_start=True. Preserve exact guarded callback/one-dispatch semantics; verify new hosted_tool_refusal path.
- Connector call adds turn_id/task_id and data_use/account response metadata; validate both against host-bound live context; audit direct and batch dispatch and data flow.
- Terminal and task path definitions moved to terminal_backends; audit canonical imports, hosted_scope and device route before enabling. Do not simply replace the TUI hash.
- Group driver runs new gateway-owned work; require existing #82 admission, task/attempt/fence and idempotency, budget, #85 evidence, no unmanaged delegation.
- Source/venv/Python/stdlib, import closures, plugin/provider/credential/host-reference/physical sandbox paths must be independently re-attested; review #274/#275 composition before cutover.

Acceptance sequence: exact candidate source + dependencies; offline negative tests; existing legacy regressions; real candidate guarded execution with synthetic provider and no consumer access; independently reviewed exact candidate and approved signed host runtime; verified rollback scope; capacity gate; single existing runtime cutover; scoped gateway then two-profile read-only room; cross-host peer after approved transport. No false DONE, no duplicate execution, no credential crossover. Gateway start, merge, production activation and profile migration are not performed by this draft.
