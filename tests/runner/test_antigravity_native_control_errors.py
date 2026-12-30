"""agy model and effort switches answer a clear 503, never a bare 500.

Production (agy 1.5.25): a ``NameError`` inside the bridge escaped the handler,
which caught only ``RuntimeError``/``ValueError``, and the runner tunnel turned it
into an opaque 500 ("the runner returned status 500").
"""

from __future__ import annotations

import asyncio
import inspect
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

import omnigent.harnesses.antigravity_native.bridge as agy_bridge
from omnigent.runner import native_controls
from omnigent.runner.native_controls import NativeControls, build_native_controls
from omnigent.server.routes._sessions.helpers import _TUI_INJECT_FORWARD_TIMEOUT_S


def _controls(efforts: dict[str, str] | None = None) -> NativeControls:
    """Build the handlers with inert collaborators; only server_client is consulted."""
    return _controls_and_server(efforts)[0]


def _controls_and_server(
    efforts: dict[str, str] | None = None,
) -> tuple[NativeControls, MagicMock]:
    kwargs: dict[str, Any] = {
        name: MagicMock(name=name) for name in inspect.signature(build_native_controls).parameters
    }
    kwargs["_session_reasoning_effort"] = {} if efforts is None else efforts
    server = MagicMock(name="server_client")
    # The bridge-id lookup falls back to the session id on anything but a 200.
    server.get = AsyncMock(return_value=SimpleNamespace(status_code=404))
    kwargs["server_client"] = server
    return build_native_controls(**kwargs), server


def _boom(*_args: object, **_kwargs: object) -> None:
    raise NameError("name '_SOMETHING' is not defined")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("handler", "patched", "value", "code"),
    [
        (
            "handle_antigravity_native_model_change",
            "inject_model_command",
            "gemini-4-neon",
            "antigravity_native_model_failed",
        ),
        (
            "handle_antigravity_native_effort_change",
            "inject_effort_command",
            "high",
            "antigravity_native_effort_failed",
        ),
        (
            "handle_antigravity_native_permission_mode_change",
            "inject_permission_mode",
            "plan",
            "antigravity_native_permission_mode_failed",
        ),
    ],
    ids=["model", "effort", "permission-mode"],
)
async def test_any_bridge_failure_is_a_503_with_a_reason(
    monkeypatch: pytest.MonkeyPatch, handler: str, patched: str, value: str, code: str
) -> None:
    monkeypatch.setattr(agy_bridge, patched, _boom)
    response = await getattr(_controls(), handler)("sess-1", value)
    assert response.status_code == 503
    body = json.loads(response.body)
    assert body["error"] == code
    assert body.get("detail"), "the 503 must say what went wrong"


def _raising(message: str):
    def _raise(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError(message)

    return _raise


_APPROVAL = f"{agy_bridge.AGY_APPROVAL_PENDING}: a menu is open in its terminal"
_RUNNING = f"{agy_bridge.AGY_TURN_RUNNING}; retry when it finishes"
_DRAFT = f"{agy_bridge.AGY_DRAFT_IN_BOX}, so nothing was switched"
_NOT_READY = f"{agy_bridge.AGY_INPUT_NOT_READY}: no idle prompt within 5.0s"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("handler", "patched", "value"),
    [
        ("handle_antigravity_native_model_change", "inject_model_command", "gemini-4-neon"),
        ("handle_antigravity_native_effort_change", "inject_effort_command", "high"),
    ],
    ids=["model", "effort"],
)
@pytest.mark.parametrize(
    ("message", "waiting"),
    [(_APPROVAL, True), (_RUNNING, True), (_DRAFT, True), (_NOT_READY, False)],
    ids=["approval", "running", "draft", "not-ready"],
)
async def test_an_agy_refusal_asks_the_server_to_roll_back(
    monkeypatch: pytest.MonkeyPatch,
    handler: str,
    patched: str,
    value: str,
    message: str,
    waiting: bool,
) -> None:
    """A refused switch was not applied: the server must restore the stored value,
    and a refusal that only needs the person (a menu, a running turn, a draft) is a notice."""
    monkeypatch.setattr(agy_bridge, patched, _raising(message))
    response = await getattr(_controls(), handler)("sess-1", value)
    body = json.loads(response.body)
    assert response.status_code == 503
    assert body.get("rollback_on_refusal") is True
    assert body.get("waiting_on_person", False) is waiting
    assert body["detail"].startswith(message)


@pytest.mark.asyncio
async def test_a_bug_is_not_marked_as_a_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only agy's own refusals ask for a rollback; an unexpected error does not."""
    monkeypatch.setattr(agy_bridge, "inject_model_command", _boom)
    body = json.loads((await _controls().handle_antigravity_native_model_change("s", "m")).body)
    assert "rollback_on_refusal" not in body
    assert "waiting_on_person" not in body


@pytest.mark.asyncio
async def test_a_refused_effort_is_not_remembered_and_an_applied_one_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The runner keeps the effort agy is really on, not the refused request."""
    efforts = {"sess-1": "low"}
    controls = _controls(efforts)
    monkeypatch.setattr(agy_bridge, "inject_effort_command", _raising(_APPROVAL))
    await controls.handle_antigravity_native_effort_change("sess-1", "high")
    assert efforts == {"sess-1": "low"}
    monkeypatch.setattr(agy_bridge, "inject_effort_command", lambda *a, **k: None)
    await controls.handle_antigravity_native_effort_change("sess-1", "high")
    assert efforts == {"sess-1": "high"}


@pytest.mark.asyncio
async def test_a_mode_cycle_refused_midway_reports_where_agy_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The 503 carries the mode agy settled in, so the server stores the truth."""

    def _refuse(*_args: object, **_kwargs: object) -> None:
        raise agy_bridge.AgyPermissionModeRefused(_APPROVAL, settled_mode="accept-edits")

    monkeypatch.setattr(agy_bridge, "inject_permission_mode", _refuse)
    response = await _controls().handle_antigravity_native_permission_mode_change("s", "plan")
    body = json.loads(response.body)
    assert response.status_code == 503
    assert body["permission_mode"] == "accept-edits"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("handler", "value"),
    [
        ("handle_antigravity_native_model_change", "gemini-4-neon"),
        ("handle_antigravity_native_effort_change", "high"),
    ],
    ids=["model", "effort"],
)
async def test_a_draft_in_agys_box_refuses_the_switch_until_the_person_clears_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, handler: str, value: str
) -> None:
    """Nothing is typed, the stored value goes back, and the reason is a notice."""
    typed: list[tuple[str, ...]] = []
    agy_bridge.write_tmux_target(tmp_path, socket_path=Path("/tmp/s"), tmux_target="main")
    monkeypatch.setattr(agy_bridge, "bridge_dir_for_bridge_id", lambda _id: tmp_path)
    monkeypatch.setattr(agy_bridge, "_session_alive", lambda *_args: True)
    monkeypatch.setattr(agy_bridge, "_run_tmux", lambda _socket, *args: typed.append(args))
    rule = "─" * 40
    pane = f"{rule}\n> half a thought\n{rule}\nGemini 3.1 Pro · low"
    monkeypatch.setattr(agy_bridge, "_capture_pane", lambda *_args, **_kwargs: pane)
    monkeypatch.setattr(native_controls, "_AGY_CONTROL_READY_TIMEOUT_S", 0.1)

    body = json.loads((await getattr(_controls(), handler)("sess-1", value)).body)

    assert "clear it in the Terminal" in body["detail"]
    assert (body.get("rollback_on_refusal"), body.get("waiting_on_person")) == (True, True)
    assert typed == []


@pytest.mark.asyncio
@pytest.mark.parametrize("slow", ["lookup", "presses"])
async def test_a_mode_switch_sends_no_key_once_its_time_is_up(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, slow: str
) -> None:
    """The server stops waiting after 20 s and keeps the old mode, so agy must not move later."""
    budget = 0.5
    pressed: list[float] = []

    def press(_socket: str, *_args: str) -> None:
        pressed.append(time.monotonic())
        time.sleep(0.2)

    async def look_up(*_args: object, **_kwargs: object) -> SimpleNamespace:
        await asyncio.sleep(budget * 2 if slow == "lookup" else 0)
        return SimpleNamespace(status_code=404)

    controls, server = _controls_and_server()
    server.get = look_up
    agy_bridge.write_tmux_target(tmp_path, socket_path=Path("/tmp/s"), tmux_target=slow)
    monkeypatch.setattr(agy_bridge, "bridge_dir_for_bridge_id", lambda _id: tmp_path)
    monkeypatch.setattr(agy_bridge, "_session_alive", lambda *_args: True)
    monkeypatch.setattr(agy_bridge, "_run_tmux", press)
    rule = "─" * 40
    pane = f"{rule}\n>\n{rule}\n? for shortcuts    accept-edits · Gemini 3.1 Pro · low"
    monkeypatch.setattr(agy_bridge, "_capture_pane", lambda *_args, **_kwargs: pane)
    monkeypatch.setattr(native_controls, "_AGY_MODE_SWITCH_BUDGET_S", budget, raising=False)

    started = time.monotonic()
    response = await controls.handle_antigravity_native_permission_mode_change("s", "plan")

    assert [at - started for at in pressed if at - started > budget] == []
    assert response.status_code == 503
    if slow == "presses":
        assert pressed, "the switch never started"
        assert json.loads(response.body)["permission_mode"] == "accept-edits"


def test_the_mode_switch_ends_before_the_server_stops_waiting() -> None:
    longest_wait = native_controls._AGY_MODE_SWITCH_BUDGET_S
    assert longest_wait + 2 < _TUI_INJECT_FORWARD_TIMEOUT_S, "no time is left for the answer"
