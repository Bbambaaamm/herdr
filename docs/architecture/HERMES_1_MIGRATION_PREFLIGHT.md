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

### Worker01 offline Gateway constructor candidate

The two SDK patches in `integrations/hermes-patches/` apply in constructor, gateway order to upstream `a0f71f4bfe8001a08ef4df7d7b1cf06906a55662`. Decode each base64 file and apply it with Git in a clean SDK checkout. The resulting Git tree is `dd1d2c5a9f5223db85695d82e005114468aa7584`. The deployment inventory includes the tracked files outside the top-level tests and contributors directories. Its source digest is `ec5bcb23a368d0eb9f04c25222a8a07115afe7e05205ef4a55f692b3a3f7e84e`. Upstream pyproject declares the placeholder version 0.0.0. The runtime pin also covers the interpreter, standard library and dependencies.

In a **disposable H1 policy source copy** apply `git apply --check integrations/hermes-patches/h1-gateway-launcher.patch.txt` and then `git apply integrations/hermes-patches/h1-gateway-launcher.patch.txt`. Include `integrations/hermes-patches/h1-gateway-source-inventory.json` in the immutable policy payload. This builds the existing launcher for the isolated Worker01 case. Both stages and their host-side mount/peer expectations use the same fixed Python 3.14 target. The Python payload is the regular-file tree from the tested image with bytecode caches and aliases excluded. Its stage-one digest is `70b046c3b98a5f31bcd4482fe8d22e8ccf8eaa997607bc204c33f4b6aa54fc5d`. The dependency directory belongs inside the immutable Hermes tree at `venv/lib/python3.14/site-packages`.

The composed stage two accepts only `-p <approved-profile> --protected-h1-gateway-init` under the v3 bootstrap with an authenticated host reference, zero tool scope, disabled process capability, no network and zero cost ceiling. It checks the signed executor, installs the private guard, calls the real Gateway constructor and exits. A constructor failure ends the dedicated process. An initialized SDK object confers no conversational turn authority. Host publication, private issuer admission and the physical receipt must be verified separately.
