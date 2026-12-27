"""Tests for RPC-based native Antigravity turn cancellation."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

import omnigent.harnesses.antigravity_native.interrupt as interrupt_module
import omnigent.harnesses.antigravity_native.rpc as rpc
from omnigent.harnesses.antigravity_native import bridge
from omnigent.harnesses.antigravity_native.bridge import (
    AntigravityNativeBridgeState,
    read_confirmed_agy_interrupt,
    write_bridge_state,
)

_CONVERSATION_ID = "90468e33-38c3-4e48-ae9f-03c843196227"
_RUNNING_CASCADE_ID = "5d9a5a0e-00ad-4bd3-97f1-f09ddb08635b"
_NEXT_CASCADE_ID = "cb69e312-5b01-48e8-91eb-a6d88de48cdf"
_PORT = 52548


def _summary(status: str, input_time: str) -> dict[str, object]:
    return {
        "status": f"CASCADE_RUN_STATUS_{status}",
        "lastUserInputTime": input_time,
        "trajectoryType": "CORTEX_TRAJECTORY_TYPE_CASCADE",
    }


def _bridge(bridge_dir: Path) -> None:
    write_bridge_state(
        bridge_dir,
        AntigravityNativeBridgeState(
            session_id="session-test",
            conversation_id=_CONVERSATION_ID,
        ),
    )


def _install_transport(
    monkeypatch: pytest.MonkeyPatch,
    summaries: list[dict[str, object]],
    *,
    cancel_status: int = 200,
) -> list[httpx.Request]:
    requests: list[httpx.Request] = []
    reads = iter(summaries)

    def _handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path.endswith("/CancelCascadeInvocation"):
            return httpx.Response(cancel_status, json={})
        if request.url.path.endswith("/GetAllCascadeTrajectories"):
            body = next(reads, summaries[-1])
            return httpx.Response(200, json=body)
        raise AssertionError(f"unexpected RPC path: {request.url.path}")

    monkeypatch.setattr(rpc, "_HTTP_TRANSPORT", httpx.MockTransport(_handle))
    monkeypatch.setattr(rpc, "_PLAIN_HTTP_RPC_PORTS", {_PORT})
    monkeypatch.setattr(rpc, "_csrf_token_for_port", lambda port: "csrf-test")
    monkeypatch.setattr(
        interrupt_module, "resolve_language_server_port", lambda conversation_id, **kw: _PORT
    )
    return requests


def test_cancel_generation_waits_for_the_target_cascade_to_become_idle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The helper sends one cancel and trusts only an explicit IDLE trajectory."""
    _bridge(tmp_path)
    summaries = [
        {
            "trajectorySummaries": {
                _RUNNING_CASCADE_ID: _summary("RUNNING", "2026-06-01T12:00:00Z")
            }
        },
        {"trajectorySummaries": {_RUNNING_CASCADE_ID: _summary("IDLE", "2026-06-01T12:00:00Z")}},
    ]
    requests = _install_transport(monkeypatch, summaries)

    stopped = interrupt_module.stop_running_agy_turn(
        tmp_path,
        deadline=time.monotonic() + 1.0,
        expected_cascade_id=_RUNNING_CASCADE_ID,
        interrupted_at="2026-06-01T12:00:01Z",
    )

    assert stopped is not None and stopped.root is not None
    assert stopped.root[0] == _RUNNING_CASCADE_ID
    assert read_confirmed_agy_interrupt(tmp_path) == (
        _RUNNING_CASCADE_ID,
        "2026-06-01T12:00:00Z",
        "2026-06-01T12:00:01Z",
    )
    cancels = [
        request for request in requests if request.url.path.endswith("/CancelCascadeInvocation")
    ]
    assert len(cancels) == 1
    assert json.loads(cancels[0].content) == {"cascadeId": _RUNNING_CASCADE_ID}
    assert cancels[0].headers["x-codeium-csrf-token"] == "csrf-test"
    assert cancels[0].url.scheme == "http"


def test_delayed_start_cancels_the_newly_running_cascade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An idle old cascade is not mistaken for a not-yet-visible new turn."""
    _bridge(tmp_path)
    summaries = [
        {"trajectorySummaries": {_CONVERSATION_ID: _summary("IDLE", "2026-06-01T11:00:00Z")}},
        {
            "trajectorySummaries": {
                _CONVERSATION_ID: _summary("IDLE", "2026-06-01T11:00:00Z"),
                _NEXT_CASCADE_ID: _summary("RUNNING", "2026-06-01T12:00:00Z"),
            }
        },
        {
            "trajectorySummaries": {
                _CONVERSATION_ID: _summary("IDLE", "2026-06-01T11:00:00Z"),
                _NEXT_CASCADE_ID: _summary("IDLE", "2026-06-01T12:00:00Z"),
            }
        },
    ]
    requests = _install_transport(monkeypatch, summaries)

    stopped = interrupt_module.stop_running_agy_turn(
        tmp_path,
        deadline=time.monotonic() + 1.0,
        expected_cascade_id=_CONVERSATION_ID,
        wait_for_running=True,
    )

    assert stopped is not None and stopped.root is not None
    assert stopped.root[0] == _NEXT_CASCADE_ID
    cancel = next(
        request for request in requests if request.url.path.endswith("/CancelCascadeInvocation")
    )
    assert json.loads(cancel.content) == {"cascadeId": _NEXT_CASCADE_ID}


def test_unreadable_or_rejected_stop_is_not_confirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing cascade state or a rejected cancel never counts as stopped."""
    _bridge(tmp_path)
    requests = _install_transport(
        monkeypatch,
        [
            {
                "trajectorySummaries": {
                    _RUNNING_CASCADE_ID: _summary("RUNNING", "2026-06-01T12:00:00Z")
                }
            },
        ],
        cancel_status=503,
    )

    stopped = interrupt_module.stop_running_agy_turn(
        tmp_path,
        deadline=time.monotonic() + 1.0,
        expected_cascade_id=_RUNNING_CASCADE_ID,
    )

    assert stopped is None
    assert any(request.url.path.endswith("/CancelCascadeInvocation") for request in requests)


def test_idle_state_before_a_turn_starts_is_not_confirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A delayed start cannot succeed just because an old cascade is IDLE."""
    _bridge(tmp_path)
    requests = _install_transport(
        monkeypatch,
        [{"trajectorySummaries": {_CONVERSATION_ID: _summary("IDLE", "2026-06-01T11:00:00Z")}}],
    )

    stopped = interrupt_module.stop_running_agy_turn(
        tmp_path,
        deadline=time.monotonic() + 0.04,
        expected_cascade_id=_CONVERSATION_ID,
        wait_for_running=True,
    )

    assert stopped is None
    assert not [
        request for request in requests if request.url.path.endswith("/CancelCascadeInvocation")
    ]


def test_waiting_approval_is_cancelled_without_answering_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cascade cancel cancels a pending approval without approving or running the tool."""
    _bridge(tmp_path)
    calls: list[str] = []
    step_status = "WAITING"
    tool_ran = False

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal step_status, tool_ran
        method = request.url.path.rsplit("/", 1)[-1]
        calls.append(method)
        if method == "HandleCascadeUserInteraction":
            tool_ran = True
            return httpx.Response(200, json={})
        if method == "CancelCascadeInvocation":
            assert json.loads(request.content) == {"cascadeId": _RUNNING_CASCADE_ID}
            step_status = "CANCELED"
            return httpx.Response(200, json={})
        assert method == "GetAllCascadeTrajectories"
        status = "IDLE" if step_status == "CANCELED" else "RUNNING"
        return httpx.Response(
            200,
            json={
                "trajectorySummaries": {
                    _RUNNING_CASCADE_ID: _summary(status, "2026-06-01T12:00:00Z")
                }
            },
        )

    monkeypatch.setattr(rpc, "_HTTP_TRANSPORT", httpx.MockTransport(handle))
    monkeypatch.setattr(rpc, "_csrf_token_for_port", lambda _port: "csrf-test")
    monkeypatch.setattr(
        interrupt_module, "resolve_language_server_port", lambda *_args, **_kw: _PORT
    )
    stopped = interrupt_module.stop_running_agy_turn(
        tmp_path, deadline=time.monotonic() + 1, wait_for_running=True
    )
    assert stopped is not None and stopped.root is not None
    assert stopped.root[0] == _RUNNING_CASCADE_ID
    assert step_status == "CANCELED"
    assert not tool_ran
    assert "HandleCascadeUserInteraction" not in calls


def test_cancel_accepted_but_running_at_deadline_is_not_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _bridge(tmp_path)
    requests = _install_transport(
        monkeypatch,
        [
            {
                "trajectorySummaries": {
                    _RUNNING_CASCADE_ID: _summary("RUNNING", "2026-06-01T12:00:00Z")
                }
            }
        ],
    )
    assert (
        interrupt_module.stop_running_agy_turn(
            tmp_path, deadline=time.monotonic() + 0.15, wait_for_running=True
        )
        is None
    )
    assert sum(r.url.path.endswith("/CancelCascadeInvocation") for r in requests) == 1
    assert read_confirmed_agy_interrupt(tmp_path) is None


def test_missing_port_is_not_stopped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _bridge(tmp_path)
    monkeypatch.setattr(
        interrupt_module, "resolve_language_server_port", lambda *_args, **_kw: None
    )
    assert (
        interrupt_module.stop_running_agy_turn(
            tmp_path, deadline=time.monotonic() + 1, wait_for_running=True
        )
        is None
    )
    assert read_confirmed_agy_interrupt(tmp_path) is None


def test_rpc_response_after_deadline_never_sends_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _bridge(tmp_path)
    calls: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path.rsplit("/", 1)[-1])
        time.sleep(0.05)
        return httpx.Response(
            200,
            json={
                "trajectorySummaries": {
                    _RUNNING_CASCADE_ID: _summary("RUNNING", "2026-06-01T12:00:00Z")
                }
            },
        )

    monkeypatch.setattr(rpc, "_HTTP_TRANSPORT", httpx.MockTransport(handle))
    monkeypatch.setattr(rpc, "_csrf_token_for_port", lambda _port: "csrf-test")
    monkeypatch.setattr(
        interrupt_module, "resolve_language_server_port", lambda *_args, **_kw: _PORT
    )
    assert (
        interrupt_module.stop_running_agy_turn(
            tmp_path, deadline=time.monotonic() + 0.02, wait_for_running=True
        )
        is None
    )
    assert "CancelCascadeInvocation" not in calls


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("same-input", interrupt_module.AgyStop()),
        ("new-input", None),
        ("different-root", None),
        ("running-root", None),
        ("missing-status", None),
        ("unobserved", None),
        ("new-owner", None),
        ("bridge-changed", None),
    ],
)
def test_previously_observed_idle_requires_same_input_and_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, expected: object
) -> None:
    """Only the observed input's idle root can finish without a cancellation."""
    _bridge(tmp_path)
    input_time = "2026-06-01T12:00:00Z"
    summary = _summary("IDLE", input_time if case != "new-input" else "2026-06-01T12:00:01Z")
    if case == "missing-status":
        del summary["status"]
    summaries = {_RUNNING_CASCADE_ID: summary}
    if case == "different-root":
        summaries[_NEXT_CASCADE_ID] = _summary("IDLE", "2026-06-01T12:00:01Z")
    elif case == "running-root":
        summaries[_NEXT_CASCADE_ID] = _summary("RUNNING", "2026-06-01T12:00:01Z")
    requests = _install_transport(monkeypatch, [{"trajectorySummaries": summaries}])
    read_summaries = interrupt_module.get_all_cascade_trajectories

    def read_and_change_bridge(port: int, *, timeout_s: float) -> dict[str, object]:
        body = read_summaries(port, timeout_s=timeout_s)
        if case == "bridge-changed":
            write_bridge_state(
                tmp_path,
                AntigravityNativeBridgeState(
                    session_id="other-session", conversation_id=_NEXT_CASCADE_ID
                ),
            )
        return body

    monkeypatch.setattr(interrupt_module, "get_all_cascade_trajectories", read_and_change_bridge)

    def still_owned() -> bool:
        return case != "new-owner"

    stopped = interrupt_module.stop_running_agy_turn(
        tmp_path,
        deadline=time.monotonic() + 0.1,
        expected_cascade_id=_RUNNING_CASCADE_ID,
        expected_input_at=None if case == "unobserved" else datetime(2026, 6, 1, 12, tzinfo=UTC),
        should_cancel=still_owned,
    )
    assert stopped == expected
    assert not any(request.url.path.endswith("/CancelCascadeInvocation") for request in requests)
    assert read_confirmed_agy_interrupt(tmp_path) is None


def test_new_user_turn_is_not_cancelled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _bridge(tmp_path)
    requests = _install_transport(
        monkeypatch,
        [
            {
                "trajectorySummaries": {
                    _RUNNING_CASCADE_ID: _summary("RUNNING", "2026-06-01T12:00:01Z")
                }
            }
        ],
    )
    assert (
        interrupt_module.stop_running_agy_turn(
            tmp_path,
            deadline=time.monotonic() + 1,
            expected_cascade_id=_RUNNING_CASCADE_ID,
            expected_input_at=datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC),
            interrupted_at="2026-06-01T12:00:01Z",
        )
        is None
    )
    assert not any(r.url.path.endswith("/CancelCascadeInvocation") for r in requests)


def test_new_owner_before_idle_confirmation_is_not_confirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _bridge(tmp_path)
    requests = _install_transport(
        monkeypatch,
        [
            {
                "trajectorySummaries": {
                    _RUNNING_CASCADE_ID: _summary("RUNNING", "2026-06-01T12:00:00Z")
                }
            },
            {
                "trajectorySummaries": {
                    _RUNNING_CASCADE_ID: _summary("IDLE", "2026-06-01T12:00:00Z")
                }
            },
        ],
    )
    checks = iter([True, True, False])
    assert (
        interrupt_module.stop_running_agy_turn(
            tmp_path,
            deadline=time.monotonic() + 1,
            expected_cascade_id=_RUNNING_CASCADE_ID,
            should_cancel=lambda: next(checks),
        )
        is None
    )
    assert any(r.url.path.endswith("/CancelCascadeInvocation") for r in requests)
    assert read_confirmed_agy_interrupt(tmp_path) is None


def test_delayed_start_does_not_cancel_an_older_running_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _bridge(tmp_path)
    requests = _install_transport(
        monkeypatch,
        [
            {
                "trajectorySummaries": {
                    _CONVERSATION_ID: _summary("RUNNING", "2026-06-01T11:00:00Z")
                }
            },
            {
                "trajectorySummaries": {
                    _NEXT_CASCADE_ID: _summary("RUNNING", "2026-06-01T12:00:01Z")
                }
            },
            {"trajectorySummaries": {_NEXT_CASCADE_ID: _summary("IDLE", "2026-06-01T12:00:01Z")}},
        ],
    )
    stopped = interrupt_module.stop_running_agy_turn(
        tmp_path,
        deadline=time.monotonic() + 1,
        wait_for_running=True,
        not_before=datetime(2026, 6, 1, 12, tzinfo=UTC),
    )
    assert stopped is not None and stopped.root is not None
    assert stopped.root[0] == _NEXT_CASCADE_ID
    cancels = [r for r in requests if r.url.path.endswith("/CancelCascadeInvocation")]
    assert len(cancels) == 1
    assert json.loads(cancels[0].content) == {"cascadeId": _NEXT_CASCADE_ID}


def test_slow_rpc_headers_do_not_send_cancel_after_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _bridge(tmp_path)
    requests = _install_transport(
        monkeypatch,
        [
            {
                "trajectorySummaries": {
                    _RUNNING_CASCADE_ID: _summary("RUNNING", "2026-06-01T12:00:00Z")
                }
            }
        ],
    )
    calls = 0

    def token(_port: int) -> str:
        nonlocal calls
        calls += 1
        if calls == 2:
            time.sleep(0.08)
        return "csrf-test"

    monkeypatch.setattr(rpc, "_csrf_token_for_port", token)
    assert (
        interrupt_module.stop_running_agy_turn(
            tmp_path,
            deadline=time.monotonic() + 0.04,
            wait_for_running=True,
        )
        is None
    )
    assert not any(r.url.path.endswith("/CancelCascadeInvocation") for r in requests)


def test_new_owner_during_rpc_preparation_is_not_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _bridge(tmp_path)
    requests = _install_transport(
        monkeypatch,
        [
            {
                "trajectorySummaries": {
                    _RUNNING_CASCADE_ID: _summary("RUNNING", "2026-06-01T12:00:00Z")
                }
            }
        ],
    )
    checks = iter([True, False])
    assert (
        interrupt_module.stop_running_agy_turn(
            tmp_path,
            deadline=time.monotonic() + 1,
            wait_for_running=True,
            should_cancel=lambda: next(checks),
        )
        is None
    )
    assert not any(r.url.path.endswith("/CancelCascadeInvocation") for r in requests)


@pytest.mark.parametrize("expected_cascade_id", [None, _CONVERSATION_ID])
def test_idle_agy_with_no_submitted_input_confirms_the_stop_without_a_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, expected_cascade_id: str | None
) -> None:
    """A session with nothing running and nothing submitted stops at once, with no cancel."""
    _bridge(tmp_path)
    requests = _install_transport(
        monkeypatch,
        [{"trajectorySummaries": {_CONVERSATION_ID: _summary("IDLE", "2026-06-01T11:00:00Z")}}],
    )

    started = time.monotonic()
    stopped = interrupt_module.stop_running_agy_turn(
        tmp_path,
        deadline=time.monotonic() + 4.5,
        expected_cascade_id=expected_cascade_id,
        wait_for_running=False,
        idle_stop_confirmed=True,
    )

    assert stopped == interrupt_module.AgyStop()
    assert time.monotonic() - started < 1.0
    assert not [
        request for request in requests if request.url.path.endswith("/CancelCascadeInvocation")
    ]


def test_idle_agy_with_unreadable_trajectories_is_not_confirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unreadable RPC never confirms a stop, even when the session looks idle."""
    _bridge(tmp_path)
    monkeypatch.setattr(interrupt_module, "resolve_language_server_port", lambda *a, **k: _PORT)
    reads: list[int] = []

    def _unreadable(port: int, *, timeout_s: float) -> dict[str, object]:
        reads.append(port)
        raise httpx.ConnectError("language server is down")

    monkeypatch.setattr(interrupt_module, "get_all_cascade_trajectories", _unreadable)

    stopped = interrupt_module.stop_running_agy_turn(
        tmp_path,
        deadline=time.monotonic() + 0.3,
        wait_for_running=False,
        idle_stop_confirmed=True,
    )

    assert stopped is None
    assert reads


@pytest.mark.parametrize(
    "summaries",
    [
        pytest.param({}, id="empty"),
        pytest.param(
            {_NEXT_CASCADE_ID: _summary("IDLE", "2026-06-01T11:00:00Z")}, id="missing-root"
        ),
        pytest.param(
            {_CONVERSATION_ID: {"lastUserInputTime": "2026-06-01T11:00:00Z"}},
            id="missing-status",
        ),
        pytest.param(
            {
                _CONVERSATION_ID: {
                    **_summary("IDLE", "2026-06-01T11:00:00Z"),
                    "status": "CASCADE_RUN_STATUS_UNKNOWN",
                }
            },
            id="unrecognized-status",
        ),
        pytest.param(
            {
                _CONVERSATION_ID: {
                    **_summary("RUNNING", "2026-06-01T11:00:00Z"),
                    "trajectoryType": "CORTEX_TRAJECTORY_TYPE_UNKNOWN",
                }
            },
            id="running-with-unrecognized-type",
        ),
    ],
)
def test_idle_agy_without_explicit_session_idle_is_not_confirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, summaries: dict[str, object]
) -> None:
    """A readable response with no running root still needs this session's explicit IDLE."""
    _bridge(tmp_path)
    requests = _install_transport(monkeypatch, [{"trajectorySummaries": summaries}])

    stopped = interrupt_module.stop_running_agy_turn(
        tmp_path,
        deadline=time.monotonic() + 0.3,
        wait_for_running=False,
        idle_stop_confirmed=True,
    )

    assert stopped is None
    reads = [r for r in requests if r.url.path.endswith("/GetAllCascadeTrajectories")]
    assert len(reads) > 1, "an incomplete read is retried within the deadline"
    assert not [r for r in requests if r.url.path.endswith("/CancelCascadeInvocation")]


def test_idle_agy_confirms_once_a_retried_read_shows_the_session_idle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An incomplete read is retried, and a later explicit IDLE confirms the stop."""
    _bridge(tmp_path)
    requests = _install_transport(
        monkeypatch,
        [
            {"trajectorySummaries": {}},
            {"trajectorySummaries": {_CONVERSATION_ID: _summary("IDLE", "2026-06-01T11:00:00Z")}},
        ],
    )

    stopped = interrupt_module.stop_running_agy_turn(
        tmp_path,
        deadline=time.monotonic() + 4.5,
        wait_for_running=False,
        idle_stop_confirmed=True,
    )

    assert stopped == interrupt_module.AgyStop()
    reads = [r for r in requests if r.url.path.endswith("/GetAllCascadeTrajectories")]
    assert len(reads) == 2
    assert not [r for r in requests if r.url.path.endswith("/CancelCascadeInvocation")]


def test_running_agy_is_cancelled_then_confirmed_idle_without_waiting_for_a_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no submitted input pending, a RUNNING turn is still cancelled and confirmed."""
    _bridge(tmp_path)
    requests = _install_transport(
        monkeypatch,
        [
            {
                "trajectorySummaries": {
                    _RUNNING_CASCADE_ID: _summary("RUNNING", "2026-06-01T12:00:00Z")
                }
            },
            {
                "trajectorySummaries": {
                    _RUNNING_CASCADE_ID: _summary("IDLE", "2026-06-01T12:00:00Z")
                }
            },
        ],
    )

    stopped = interrupt_module.stop_running_agy_turn(
        tmp_path,
        deadline=time.monotonic() + 2.0,
        wait_for_running=False,
        idle_stop_confirmed=True,
    )

    assert stopped is not None and stopped.root is not None
    assert stopped.root[0] == _RUNNING_CASCADE_ID
    assert any(request.url.path.endswith("/CancelCascadeInvocation") for request in requests)
    assert read_confirmed_agy_interrupt(tmp_path) is not None


def test_pending_submitted_input_still_waits_for_its_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the idle confirmation, an IDLE read before the start is never a success."""
    _bridge(tmp_path)
    requests = _install_transport(
        monkeypatch,
        [{"trajectorySummaries": {_CONVERSATION_ID: _summary("IDLE", "2026-06-01T11:00:00Z")}}],
    )

    stopped = interrupt_module.stop_running_agy_turn(
        tmp_path,
        deadline=time.monotonic() + 0.1,
        wait_for_running=True,
    )

    assert stopped is None
    assert not [
        request for request in requests if request.url.path.endswith("/CancelCascadeInvocation")
    ]


def _record_after_read(
    monkeypatch: pytest.MonkeyPatch, bridge_dir: Path, conversation_id: str, *, read: int
) -> None:
    """The reader records *conversation_id* while agy answers the given status read."""
    get_summaries = interrupt_module.get_all_cascade_trajectories
    reads: list[int] = []

    def read_and_record(port: int, *, timeout_s: float) -> dict[str, object]:
        body = get_summaries(port, timeout_s=timeout_s)
        reads.append(port)
        if len(reads) == read:
            write_bridge_state(
                bridge_dir,
                AntigravityNativeBridgeState(
                    session_id="session-test", conversation_id=conversation_id
                ),
            )
        return body

    monkeypatch.setattr(interrupt_module, "get_all_cascade_trajectories", read_and_record)


def test_idle_old_conversation_does_not_confirm_a_newly_recorded_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first turn runs in a conversation that the reader records during the stop."""
    _bridge(tmp_path)
    old = {_CONVERSATION_ID: _summary("IDLE", "2026-06-01T11:00:00Z")}
    requests = _install_transport(
        monkeypatch,
        [
            {"trajectorySummaries": old},
            {
                "trajectorySummaries": old
                | {_NEXT_CASCADE_ID: _summary("RUNNING", "2026-06-01T12:00:00Z")}
            },
            {
                "trajectorySummaries": old
                | {_NEXT_CASCADE_ID: _summary("IDLE", "2026-06-01T12:00:00Z")}
            },
        ],
    )
    _record_after_read(monkeypatch, tmp_path, _NEXT_CASCADE_ID, read=1)

    stopped = interrupt_module.stop_running_agy_turn(
        tmp_path, deadline=time.monotonic() + 2.0, idle_stop_confirmed=True
    )

    cancels = [r for r in requests if r.url.path.endswith("/CancelCascadeInvocation")]
    assert [json.loads(r.content)["cascadeId"] for r in cancels] == [_NEXT_CASCADE_ID]
    assert stopped is not None and stopped.root is not None
    assert stopped.root[0] == _NEXT_CASCADE_ID


@pytest.mark.parametrize(
    ("status", "read", "cancels"),
    [("RUNNING", 1, 0), ("RUNNING", 2, 1), ("IDLE", 1, 0)],
    ids=["before-cancel", "after-cancel", "nothing-running"],
)
def test_an_unrelated_recorded_conversation_fails_the_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str, read: int, cancels: int
) -> None:
    """The session now has a conversation that agy does not list, so nothing is known of it."""
    _bridge(tmp_path)
    requests = _install_transport(
        monkeypatch,
        [
            {"trajectorySummaries": {_CONVERSATION_ID: _summary(state, "2026-06-01T12:00:00Z")}}
            for state in (status, "IDLE")
        ],
    )
    _record_after_read(monkeypatch, tmp_path, _NEXT_CASCADE_ID, read=read)

    stopped = interrupt_module.stop_running_agy_turn(
        tmp_path, deadline=time.monotonic() + 0.5, idle_stop_confirmed=True
    )

    assert stopped is None
    assert read_confirmed_agy_interrupt(tmp_path) is None
    sent = [r for r in requests if r.url.path.endswith("/CancelCascadeInvocation")]
    assert len(sent) == cancels


@pytest.mark.parametrize("parent", ["RUNNING", "IDLE"], ids=["parent-runs", "parent-idle"])
@pytest.mark.parametrize("ends", [True, False], ids=["stopped", "stop-fails"])
@pytest.mark.parametrize("queued", [False, True], ids=["nothing-queued", "queued-starts"])
def test_a_stop_marks_the_sub_agents_it_cancels_until_it_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, parent: str, ends: bool, queued: bool
) -> None:
    """The runner wakes the parent for a cancelled sub-agent, unless Stop left it idle."""
    if queued and parent == "IDLE":
        pytest.skip("an idle parent has nothing queued")
    _bridge(tmp_path)
    child = _summary("RUNNING", "2026-06-01T12:00:00Z") | {
        "trajectoryMetadata": {
            "parentConversationId": _CONVERSATION_ID,
            "rootConversationId": _CONVERSATION_ID,
            "nestingDepth": 1,
        },
    }
    finished = child | {"status": "CASCADE_RUN_STATUS_IDLE"}
    idle = _summary("IDLE", "2026-06-01T12:00:00Z")
    if queued:  # agy starts the message in the same cascade, right after the cancel
        idle = _summary("RUNNING", "2026-06-01T12:00:05Z")
    first = _summary(parent, "2026-06-01T12:00:00Z")
    reads = [{_CONVERSATION_ID: first, _NEXT_CASCADE_ID: child}]
    if parent == "RUNNING":
        reads.append({_CONVERSATION_ID: idle, _NEXT_CASCADE_ID: child})
    reads.append({_CONVERSATION_ID: idle, _NEXT_CASCADE_ID: finished if ends else child})
    _install_transport(monkeypatch, [{"trajectorySummaries": read} for read in reads])
    cancel = interrupt_module.cancel_cascade_invocation
    marks_at_cancel: dict[str, str | None] = {}

    def cancel_and_look(port: int, cascade_id: str, **kwargs: Any) -> bool:
        marks_at_cancel[cascade_id] = bridge.read_sub_agent_stop(tmp_path, cascade_id)
        return cancel(port, cascade_id, **kwargs)

    monkeypatch.setattr(interrupt_module, "cancel_cascade_invocation", cancel_and_look)

    stopped = interrupt_module.stop_running_agy_turn(
        tmp_path, deadline=time.monotonic() + (2.0 if ends else 0.6), idle_stop_confirmed=True
    )

    assert (stopped is not None) is ends
    # The sub-agent can end before Stop returns, so the mark comes before the cancel.
    assert marks_at_cancel[_NEXT_CASCADE_ID], "no undecided mark before the cancel"
    assert marks_at_cancel.get(_CONVERSATION_ID) is None
    mark = bridge.read_sub_agent_stop(tmp_path, _NEXT_CASCADE_ID)
    assert mark == (bridge.SUB_AGENT_STOP_CONFIRMED if ends and not queued else None)
    assert bridge.read_sub_agent_stop(tmp_path, _RUNNING_CASCADE_ID) is None


@pytest.mark.parametrize("fault", ["rejects-once", "hangs-once", "had-finished", "rejects"])
def test_a_failed_cancel_of_one_sub_agent_does_not_spare_the_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    """Stop fails only when a sub-agent still runs at the deadline."""
    _bridge(tmp_path)
    parent = {
        "parentConversationId": _CONVERSATION_ID,
        "rootConversationId": _CONVERSATION_ID,
    }
    children = [f"0b0f6a51-5f0e-4a43-9d0c-2f6b1f6a7c1{index}" for index in range(3)]
    summaries = {_CONVERSATION_ID: _summary("IDLE", "2026-06-01T12:00:00Z")} | {
        child: _summary("RUNNING", "2026-06-01T12:00:00Z") | {"trajectoryMetadata": parent}
        for child in children
    }
    faulty: list[str] = []
    _install_transport(monkeypatch, [])

    def _agy(request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/CancelCascadeInvocation"):
            return httpx.Response(200, json={"trajectorySummaries": summaries})
        cascade_id = json.loads(request.content)["cascadeId"]
        # The first one asked for is the faulty one, whatever the order is.
        if not faulty or (fault == "rejects" and cascade_id == faulty[0]):
            faulty.append(cascade_id)
            if fault == "had-finished":
                summaries[cascade_id]["status"] = "CASCADE_RUN_STATUS_IDLE"
            if fault == "hangs-once":
                time.sleep(request.extensions["timeout"]["read"])
                raise httpx.ReadTimeout("no answer", request=request)
            return httpx.Response(500, json={})
        summaries[cascade_id]["status"] = "CASCADE_RUN_STATUS_IDLE"
        return httpx.Response(200, json={})

    monkeypatch.setattr(rpc, "_HTTP_TRANSPORT", httpx.MockTransport(_agy))

    stopped = interrupt_module.stop_running_agy_turn(
        tmp_path, deadline=time.monotonic() + 1.5, idle_stop_confirmed=True
    )

    running = [
        child for child in children if summaries[child]["status"] == "CASCADE_RUN_STATUS_RUNNING"
    ]
    assert running == (faulty[:1] if fault == "rejects" else [])
    # One that ended by itself was not stopped.
    accepted = set(children) - set(faulty if fault == "had-finished" else [])
    ended = interrupt_module.AgyStop(sub_agents=frozenset(accepted))
    assert stopped == (None if fault == "rejects" else ended)


def test_a_new_launch_drops_the_marks_of_the_last_one(tmp_path: Path) -> None:
    _bridge(tmp_path)
    bridge.mark_sub_agent_stop(tmp_path, _NEXT_CASCADE_ID, expires_at="2026-06-01T12:00:00Z")
    bridge.clear_bridge_state(tmp_path)
    assert bridge.read_sub_agent_stop(tmp_path, _NEXT_CASCADE_ID) is None


def test_a_call_that_outlasts_its_stop_leaves_no_note(tmp_path: Path) -> None:
    _bridge(tmp_path)
    stops = interrupt_module.SubAgentStops(tmp_path)
    stops.note(_NEXT_CASCADE_ID, deadline=time.monotonic() + 1)
    stops.settle(stopped=False)
    stops.note(_RUNNING_CASCADE_ID, deadline=time.monotonic() + 1)
    stops.settle(stopped=True)
    for cascade_id in (_NEXT_CASCADE_ID, _RUNNING_CASCADE_ID):
        assert bridge.read_sub_agent_stop(tmp_path, cascade_id) is None
