"""Optional no-provider Hermes 1.0 native TUI gesture acceptance.

The exact candidate must be mounted read-only and the test container must have
no network or credential mounts. No agent.run, model transport, or SDK chat occurs.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import queue
import socket
import subprocess
import sys
import types
from pathlib import Path

import pytest

from herdr.capability import CapabilityScope, DataClass, Egress, Retention, Training
from herdr.hermes_sdk_migration import CANDIDATE_COMMIT, observe_candidate
from herdr.private_profile_namespace import PrivateSDKPolicy
from herdr.security import (
    InvocationGuard, InvocationIdentity, NetworkAccess, ProcessPolicy,
    RuntimeAssurance, SecurityGrant,
)


class Buffer:
    def __init__(self, owner):
        self.owner = owner
        self._text = ""
        self.cursor_position = 0

    @property
    def text(self):
        return self._text

    @text.setter
    def text(self, value):
        self._text = value
        self.cursor_position = min(self.cursor_position, len(value))
        self.owner._tui_on_text_changed(self)

    @property
    def document(self):
        return self.text

    @document.setter
    def document(self, value):
        self.text = value

    def insert_text(self, value):
        cursor = self.cursor_position
        self.text = self.text[:cursor] + value + self.text[cursor:]
        self.cursor_position = cursor + len(value)

    def reset(self, **kwargs):
        self.text = ""
        self.cursor_position = 0


def key_event(app, key, data=""):
    from prompt_toolkit.key_binding.key_processor import KeyPress, KeyPressEvent
    event = KeyPressEvent.__new__(KeyPressEvent)
    event._app, event._arg = app, None
    event.key_sequence = [KeyPress(key, data)]
    event.previous_key_sequence = []
    event.is_repeat = False
    return event


def guard_at(root):
    scope = CapabilityScope(
        providers=(), capabilities=("reasoning",), executors=("hermes-runtime",),
        tools=(), permissions=(), regions=("eu-central",),
        data_classes=(DataClass.PUBLIC,), input_modalities=("text",),
        output_modalities=("text",), max_cost_microusd=0, max_context_tokens=8192,
        max_egress=Egress.REGION_BOUND, max_retention=Retention.LIMITED,
        training=Training.EXCLUDED,
    )
    identity = InvocationIdentity("github:unit/repo", "agent", "parent", "parent-task",
                                  "task", "run", 1)
    return InvocationGuard(SecurityGrant(
        "unit", str(root), identity, scope, (),
        ProcessPolicy(False, (), NetworkAccess.NONE),
        RuntimeAssurance(True, "a" * 64, NetworkAccess.NONE, (), True),
        (), (), (), (), "2026-01-01T00:00:00+00:00",
        "2030-01-01T00:00:00+00:00",
    ))


def test_exact_candidate_native_gestures_no_provider(tmp_path, monkeypatch):
    root_value = os.environ.get("HERDR_HERMES_CANDIDATE_ROOT")
    if not root_value or sys.version_info < (3, 14):
        pytest.skip("exact Hermes 1.0 candidate and Python 3.14 are required")
    root = Path(root_value).resolve(strict=True)
    assert observe_candidate(root, CANDIDATE_COMMIT).status == "MATCHED_UNATTESTED"

    def forbidden(*args, **kwargs):
        raise AssertionError("network or child process forbidden")
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.syspath_prepend(str(root))

    import cli
    from prompt_toolkit.keys import Keys
    from herdr import hermes_terminal_transport as transport
    from herdr import private_profile_namespace as private

    monkeypatch.setattr(cli, "_should_auto_attach_clipboard_image_on_paste",
                        lambda text: False)
    monkeypatch.setattr(private, "_HOME", tmp_path)

    instance = object.__new__(cli.HermesCLI)
    instance.config = {"display": {"cli_multiline_shortcuts": False}}
    instance._app = None
    instance._agent_running = False
    instance._attached_images = []
    instance._pending_input = queue.Queue()
    instance._tui_last_text_change = 0.0
    instance._tui_prev_text_len = 0
    instance._tui_prev_newline_count = 0
    instance._tui_paste_just_collapsed = False
    instance._skip_paste_collapse = False
    instance._tui_multiline_shortcuts = False
    instance._tui_paste_over_threshold = lambda *args: False
    instance._tui_enter_overlay = lambda event: False
    instance._tui_enter_inline_command = lambda *args: False
    instance._inline_pastes = lambda buf: None
    for name in transport._OVERLAYS:
        setattr(instance, name, None)

    config_path = tmp_path / ".hermes/profiles/native/config.yaml"
    config_path.parent.mkdir(parents=True)
    config_bytes = json.dumps(instance.config).encode()
    config_path.write_bytes(config_bytes)
    policy = PrivateSDKPolicy("native", "b" * 64,
                              hashlib.sha256(config_bytes).hexdigest())
    original = {name: getattr(instance, name).__func__ for name in transport._METHODS}
    handle = transport.install_native_cli_transport(
        instance, guard_at(tmp_path), private_sdk_policy=policy,
    )

    async def exercise():
        loop = asyncio.get_running_loop()
        buffer = Buffer(instance)
        app = types.SimpleNamespace(
            current_buffer=buffer, loop=loop, is_running=True, is_done=False,
            invalidate=lambda: None,
            key_processor=types.SimpleNamespace(input_queue=[]),
        )
        instance._app = app

        # A bracketed multiline paste is one prompt. Herdr defers exactly one
        # original Enter evaluation beyond the candidate's 50 ms burst window.
        instance._tui_handle_paste(key_event(app, Keys.BracketedPaste,
                                            "first line\nsecond line"))
        instance._tui_handle_enter(key_event(app, Keys.ControlJ, "\n"))
        assert buffer.text == "first line\nsecond line"
        assert instance._pending_input.empty()
        await asyncio.sleep(0.09)
        assert instance._pending_input.get_nowait() == "first line\nsecond line"
        assert instance._pending_input.empty()

        # Unbracketed rapid input stays with Hermes' own burst behavior.
        buffer.insert_text("rapid")
        instance._tui_handle_enter(key_event(app, Keys.ControlJ, "\n"))
        assert instance._pending_input.empty()
        await asyncio.sleep(0.32)
        assert instance._pending_input.get_nowait() == "rapid"
        assert instance._pending_input.empty()

        # Editing the composer interrupts a deferred Enter without submission.
        instance._tui_handle_paste(key_event(app, Keys.BracketedPaste, "edit"))
        instance._tui_handle_enter(key_event(app, Keys.ControlJ, "\n"))
        buffer.insert_text("ed")
        await asyncio.sleep(0.09)
        assert instance._pending_input.empty()
        assert buffer.text == "edited"
        buffer.text = ""

        # Uninstall interrupts a deferred Enter and restores all SDK handlers.
        instance._tui_handle_paste(key_event(app, Keys.BracketedPaste, "cancel"))
        instance._tui_handle_enter(key_event(app, Keys.ControlJ, "\n"))
        handle.uninstall()
        await asyncio.sleep(0.09)
        assert instance._pending_input.empty()
        assert buffer.text == "cancel"
        for name, function in original.items():
            assert getattr(instance, name).__func__ is function

    asyncio.run(exercise())
