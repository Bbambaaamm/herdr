"""Offline Hermes 1.0 migration contract; never a runtime grant.

This module is deliberately not imported by the production launcher. It
recognizes the observed candidate and supplies narrowly scoped adapter
primitives for review. A match is not SDK or gateway acceptance.
"""
from __future__ import annotations

import ast
import hashlib
import inspect
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping

CANDIDATE_COMMIT = "a0f71f4bfe8001a08ef4df7d7b1cf06906a55662"
SOURCE_HASHES = {
    "tools/calls.py": "d1ad9e8c5ea52be3ff8817d9aec4c5435ff52a0b8412c979c79b18f743bf0f40",
    "agent/tool_executor.py": "d37d828466a1a6307860a97bcd2da6e518f0dea0f51f84536533ca0c708fa2e0",
    "tools/connectors/dispatch.py": "72427ea209a00a327ecb613ed4326363f75081a38d5f5dbcbfaa7952803e3b1d",
    "terminal_backends/backends.py": "9ca6c167959b99bdc4fda898cbb27da30bfdab850edb8c158d6d263bc3ddcc10",
    "terminal_backends/workspace_paths.py": "601371836c4cdce94411e245ec807edd23c8ed5e039d34cfe620fb90c509bb85",
    "hermes_cli/cli_tui_mixin.py": "9482c69d57012ce89cde72b5e73c6f2257eac316fffe6f57e5f2d99ba5b4c744",
    "gateway/session_group_controls.py": "107769552b255f63ef813a752e8d2fcd823cec80a25eb9b69009955e4154d69f",
}
_MIDDLEWARE = ("agent", "function_name", "function_args", "effective_task_id",
               "tool_call_id", "execute", "scope_block", "display_index",
               "middleware_trace", "begin_execution", "authorization_gate")
_DISPATCH = ("agent", "state", "ref", "execute", "scope_block",
             "display_index", "begin_execution", "authorization_gate")
_CONNECTOR = ("name", "arguments", "tool_call_id", "turn_id", "task_id")


class MigrationContractError(ValueError):
    """The candidate surface is not the narrowly expected shape."""


@dataclass(frozen=True)
class SourceObservation:
    observed_commit: str
    mismatches: tuple[str, ...]

    @property
    def status(self) -> str:
        return "DRIFT" if self.mismatches else "MATCHED_UNATTESTED"


def _top_function(tree: ast.Module, name: str):
    matches = [node for node in tree.body
               if isinstance(node, ast.FunctionDef) and node.name == name]
    if len(matches) != 1:
        raise MigrationContractError("missing_or_ambiguous_function:" + name)
    return matches[0]


def _check_candidate_ast(data: bytes, path: str) -> None:
    tree = ast.parse(data)
    if path == "agent/tool_executor.py":
        for name, old, positional in (
            ("_run_agent_tool_execution_middleware", _MIDDLEWARE, 1),
            ("_dispatch_authorized_once", _DISPATCH, 3),
        ):
            args = _top_function(tree, name).args
            names = tuple(a.arg for a in args.args + args.kwonlyargs)
            if (names != old + ("emit_tool_start",)
                    or len(args.args) != positional or args.posonlyargs
                    or args.vararg is not None or args.kwarg is not None
                    or not isinstance(args.kw_defaults[-1], ast.Constant)
                    or args.kw_defaults[-1].value is not True):
                raise MigrationContractError("candidate_signature_drift:" + name)
    elif path == "tools/connectors/dispatch.py":
        args = _top_function(tree, "dispatch_connector_call").args
        if (tuple(a.arg for a in args.args) != _CONNECTOR
                or args.posonlyargs or args.kwonlyargs or args.vararg or args.kwarg
                or len(args.defaults) != 2
                or any(not isinstance(d, ast.Constant) or d.value is not None
                       for d in args.defaults)):
            raise MigrationContractError("candidate_connector_signature_drift")
    elif path == "tools/calls.py":
        _top_function(tree, "handle_function_call")


def observe_candidate(root: Path, observed_commit: str) -> SourceObservation:
    """Read only fixed source paths; no SDK import, subprocess, or credentials."""
    mismatches = []
    if observed_commit != CANDIDATE_COMMIT:
        mismatches.append("commit")
    for path, digest in SOURCE_HASHES.items():
        try:
            target = root / path
            # This is an offline observation, not an immutable-mount attestation.
            if target.is_symlink() or not target.is_file() or target.stat().st_size > 4_000_000:
                raise MigrationContractError("source_not_regular_or_bounded")
            data = target.read_bytes()
            if hashlib.sha256(data).hexdigest() != digest:
                mismatches.append(path + ":sha256")
                continue
            _check_candidate_ast(data, path)
        except (OSError, ValueError, SyntaxError) as exc:
            mismatches.append(path + ":" + type(exc).__name__)
    return SourceObservation(observed_commit, tuple(mismatches))


def validate_candidate_dispatch(middleware: Callable, dispatch_once: Callable,
                                connector: Callable) -> None:
    """Verify exact new call shapes; not a replacement for host source admission."""
    for fn, names, positional in (
        (middleware, _MIDDLEWARE + ("emit_tool_start",), 1),
        (dispatch_once, _DISPATCH + ("emit_tool_start",), 3),
    ):
        params = tuple(inspect.signature(fn).parameters.values())
        if (tuple(p.name for p in params) != names
                or any(p.kind is not (inspect.Parameter.POSITIONAL_OR_KEYWORD
                                      if i < positional else inspect.Parameter.KEYWORD_ONLY)
                       for i, p in enumerate(params))
                or params[-1].default is not True):
            raise MigrationContractError("candidate_dispatch_signature_drift")
    params = tuple(inspect.signature(connector).parameters.values())
    if (tuple(p.name for p in params) != _CONNECTOR
            or any(p.kind is not inspect.Parameter.POSITIONAL_OR_KEYWORD for p in params)
            or any(p.default is not inspect.Parameter.empty for p in params[:3])
            or any(p.default is not None for p in params[3:])):
        raise MigrationContractError("candidate_connector_signature_drift")


def candidate_tool_call_owners(legacy, canonical) -> tuple:
    """Resolve both module owners so a future guard patches the actual call path.

    Reject detached aliases rather than silently guarding only the legacy facade.
    This does not install a guard or patch cached imports.
    """
    original = getattr(canonical, "handle_function_call", None)
    if not callable(original) or getattr(legacy, "handle_function_call", None) is not original:
        raise MigrationContractError("candidate_tool_call_alias_drift")
    if getattr(original, "__module__", None) != "tools.calls":
        raise MigrationContractError("candidate_tool_call_origin_drift")
    return canonical, legacy


def candidate_connector_call(original: Callable, authorize: Callable, *,
                             name: str, arguments: Mapping | None, tool_call_id: str | None,
                             turn_id: str | None = None, task_id: str | None = None):
    """Preserve new SDK context only after host-supplied authorization.

    The host callback must validate the live task AND turn context; it returns
    checked arguments or raises. Until a host supplies this contract, do not
    wire this helper into the production invocation guard.
    """
    checked = authorize(name, arguments, task_id=task_id, turn_id=turn_id)
    return original(name, checked, tool_call_id, turn_id=turn_id, task_id=task_id)
