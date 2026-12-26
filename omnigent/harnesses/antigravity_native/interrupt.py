"""Confirm native Antigravity interruption through agy's connect-RPC."""

from __future__ import annotations

import subprocess
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import psutil
from filelock import Timeout

from omnigent.harnesses.antigravity_native.bridge import (
    agy_interrupt_lock,
    clear_pending_agy_interrupt,
    clear_sub_agent_stop,
    confirm_sub_agent_stop,
    is_placeholder_conversation_id,
    mark_sub_agent_stop,
    read_bridge_state,
    read_tmux_info,
    record_confirmed_agy_interrupt,
    record_pending_agy_interrupt,
)
from omnigent.harnesses.antigravity_native.reader import (
    _cascade_is_idle,
    _parse_activity_timestamp,
    _running_root_cascade_id,
    _running_sub_agent_ids,
    _typed_root_cascade,
)
from omnigent.harnesses.antigravity_native.rpc import (
    _agy_pid_in_pane_subtree,
    _answering_rpc_ports,
    _flag_value,
    _list_agy_pids,
    _pane_pid,
    _pid_rpc_ports,
    cancel_cascade_invocation,
    get_all_cascade_trajectories,
    resolve_language_server_port,
)

_CASCADE_RUN_STATUS_IDLE = "CASCADE_RUN_STATUS_IDLE"
_CASCADE_RUN_STATUS_RUNNING = "CASCADE_RUN_STATUS_RUNNING"
_STOP_POLL_INTERVAL_S = 0.1
_TMUX_QUERY_TIMEOUT_S = 1.0


def agy_has_exited(bridge_dir: Path) -> bool:
    """
    Return whether it is certain that this session's agy no longer runs.

    tmux starts agy as the pane's process, so agy is gone once tmux reports the pane
    dead or missing. tmux says the same when only its socket was deleted, so then no
    live agy may be logging into this session's bridge directory either.

    :param bridge_dir: Native Antigravity bridge directory, where its agy logs.
    :returns: ``False`` when agy runs or when that cannot be told.
    """
    from omnigent.inner.terminal import _tmux_reports_target_gone

    pane = read_tmux_info(bridge_dir)
    if pane is None:
        return False
    try:
        completed = subprocess.run(
            [
                *("tmux", "-S", pane["socket_path"]),
                *("display-message", "-p", "-t", pane["tmux_target"], "#{pane_dead}"),
            ],
            capture_output=True,
            text=True,
            timeout=_TMUX_QUERY_TIMEOUT_S,
            check=False,
        )
        if completed.returncode == 0:
            return completed.stdout.strip() == "1"
        if not _tmux_reports_target_gone(completed.stderr.strip()):
            return False
        logs = [
            _flag_value(psutil.Process(pid).cmdline(), "--log-file") for pid in _list_agy_pids()
        ]
    except (OSError, subprocess.SubprocessError, psutil.Error):
        return False
    return not any(log and Path(log).parent == bridge_dir for log in logs)


def _pane_agy_rpc_port(bridge_dir: Path, *, deadline: float) -> int | None:
    """
    Return the RPC port of the agy in this session's own pane, or ``None``.

    :func:`resolve_language_server_port` asks every agy on the host, which can take most
    of a stop's time; it stays the fallback for a port not attributable to the pane.
    """
    pane = read_tmux_info(bridge_dir)
    pane_pid = _pane_pid(Path(pane["socket_path"]), pane["tmux_target"]) if pane else None
    agy_pid = _agy_pid_in_pane_subtree(pane_pid) if pane_pid else None
    if agy_pid is None:
        return None
    ports = _pid_rpc_ports(agy_pid)
    return next(_answering_rpc_ports(ports, timeout_s=deadline - time.monotonic()), None)


def stop_running_agy_turn(
    bridge_dir: Path,
    *,
    deadline: float,
    expected_cascade_id: str | None = None,
    expected_session_id: str | None = None,
    expected_input_at: datetime | None = None,
    not_before: datetime | None = None,
    port: int | None = None,
    wait_for_running: bool = False,
    interrupted_at: str | None = None,
    should_cancel: Callable[[], bool] | None = None,
    idle_stop_confirmed: bool = False,
) -> str | None:
    """Return the cancelled cascade id, an empty string for already idle, or None on failure.

    An agy that has certainly exited counts as idle. A stop also cancels every running
    sub-agent. A message agy had queued starts in the same cascade right after the
    cancel and is left running: the turn before it is over.

    A pending turn waits for a RUNNING cascade; idle or unreadable state alone
    cannot establish that a newly submitted turn was stopped. The lock prevents
    two concurrent callers from overwriting the reader's pending marker.

    :param idle_stop_confirmed: Caller knows no submitted turn is pending. One
        successful read showing no RUNNING root cascade, and this session's own
        cascade explicitly IDLE, then confirms the stop without a cancel. A read
        missing that IDLE entry is retried until the deadline.
    """
    if time.monotonic() >= deadline:
        return None
    interrupted_at = interrupted_at or datetime.now(UTC).isoformat()
    state = read_bridge_state(bridge_dir)
    if (
        state is None
        or not state.conversation_id.strip()
        or (expected_session_id is not None and state.session_id != expected_session_id)
    ):
        return None
    if agy_has_exited(bridge_dir):
        return "" if should_cancel is None or should_cancel() else None
    if is_placeholder_conversation_id(state.conversation_id):
        return None
    if expected_cascade_id is not None and not expected_cascade_id.strip():
        return None
    try:
        with agy_interrupt_lock(bridge_dir, timeout=0):
            stopped: str | None = None
            sub_agents: set[str] = set()
            try:
                stopped = _stop_with_lock(
                    bridge_dir,
                    sub_agents=sub_agents,
                    conversation_id=state.conversation_id,
                    session_id=state.session_id,
                    deadline=deadline,
                    expected_cascade_id=expected_cascade_id,
                    expected_input_at=expected_input_at,
                    not_before=not_before,
                    port=port,
                    wait_for_running=wait_for_running,
                    interrupted_at=interrupted_at,
                    should_cancel=should_cancel,
                    idle_stop_confirmed=idle_stop_confirmed,
                )
            finally:
                settle = clear_sub_agent_stop if stopped is None else confirm_sub_agent_stop
                for cascade_id in sub_agents:
                    settle(bridge_dir, cascade_id)
            return stopped
    except (OSError, Timeout):
        return None


def _cancel_running_sub_agents(
    port: int,
    summaries: dict[str, object],
    *,
    deadline: float,
    still_owned: Callable[[], bool],
    mark: Callable[[str], None],
) -> bool | None:
    """
    Cancel each running sub-agent and wait until none runs.

    One whose cancel failed is tried again, after the others, while agy says it runs.

    :param port: agy's connect-RPC port.
    :param summaries: agy's latest ``trajectorySummaries``.
    :param deadline: When to give up, on :func:`time.monotonic`.
    :param still_owned: Whether this session still owns agy, asked before each cancel.
    :param mark: Notes a sub-agent as stopped with its parent, before its cancel.
    :returns: Whether any was cancelled, or ``None`` when one may still run.
    """
    tried: set[str] = set()
    cancelled: set[str] = set()
    while running := _running_sub_agent_ids(summaries):
        pending = running - cancelled
        tried |= pending
        for left, cascade_id in zip(range(len(pending), 0, -1), pending, strict=True):
            mark(cascade_id)
            # One that hangs leaves time for the others and for another try.
            timeout_s = (deadline - time.monotonic()) / (left + 1)
            if cancel_cascade_invocation(
                port,
                cascade_id,
                timeout_s=timeout_s,
                deadline=time.monotonic() + timeout_s,
                should_send=still_owned,
            ):
                cancelled.add(cascade_id)
            elif not still_owned():
                return None
        while True:
            time.sleep(min(_STOP_POLL_INTERVAL_S, max(0.0, deadline - time.monotonic())))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                body = get_all_cascade_trajectories(port, timeout_s=remaining)
            except (httpx.HTTPError, ValueError):
                continue
            answer = body.get("trajectorySummaries") if isinstance(body, dict) else None
            if isinstance(answer, dict) and tried <= answer.keys():
                summaries = answer
                break
    return bool(cancelled)


def _stop_with_lock(
    bridge_dir: Path,
    *,
    sub_agents: set[str],
    conversation_id: str,
    session_id: str,
    deadline: float,
    expected_cascade_id: str | None,
    expected_input_at: datetime | None,
    not_before: datetime | None,
    port: int | None,
    wait_for_running: bool,
    interrupted_at: str,
    should_cancel: Callable[[], bool] | None,
    idle_stop_confirmed: bool,
) -> str | None:
    if port is None:
        port = _pane_agy_rpc_port(bridge_dir, deadline=deadline)
    if port is None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        try:
            port = resolve_language_server_port(conversation_id, timeout_s=remaining)
        except (httpx.HTTPError, ValueError):
            return None
    if port is None or not 0 < port < 65536 or time.monotonic() >= deadline:
        return None

    target_cascade_id = expected_cascade_id
    input_time: str | None = None
    cancel_sent = False
    marker_written = False
    stop_time = _parse_activity_timestamp(interrupted_at)
    if stop_time is None:
        return None

    def still_owned() -> bool:
        current = read_bridge_state(bridge_dir)
        return bool(
            current is not None
            and current.session_id == session_id
            # The reader may find the first turn's cascade, the one being stopped, meanwhile.
            and current.conversation_id in (conversation_id, target_cascade_id)
            and (should_cancel is None or should_cancel())
        )

    def mark(cascade_id: str) -> None:
        sub_agents.add(cascade_id)
        # The outcome is settled right after the deadline.
        expires = datetime.now(UTC) + timedelta(seconds=deadline - time.monotonic() + 1)
        mark_sub_agent_stop(bridge_dir, cascade_id, expires_at=expires.isoformat())

    try:
        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            try:
                body = get_all_cascade_trajectories(port, timeout_s=remaining)
            except (httpx.HTTPError, ValueError):
                time.sleep(min(_STOP_POLL_INTERVAL_S, max(0.0, deadline - time.monotonic())))
                continue
            if time.monotonic() >= deadline:
                return None
            summaries = body.get("trajectorySummaries") if isinstance(body, dict) else None
            if not isinstance(summaries, dict):
                time.sleep(min(_STOP_POLL_INTERVAL_S, max(0.0, deadline - time.monotonic())))
                continue
            if target_cascade_id is None:
                target_cascade_id = _running_root_cascade_id(summaries)
            elif wait_for_running and not cancel_sent:
                target_cascade_id = _running_root_cascade_id(summaries) or target_cascade_id
            if (
                idle_stop_confirmed
                and not cancel_sent
                and _running_root_cascade_id(summaries) is None
            ):
                if not _cascade_is_idle(summaries, conversation_id):
                    # No running root is not evidence of idle: an empty or partial
                    # response, or a malformed entry, may hide this session's turn.
                    time.sleep(min(_STOP_POLL_INTERVAL_S, max(0.0, deadline - time.monotonic())))
                    continue
                current = read_bridge_state(bridge_dir)
                if current is None or current.session_id != session_id:
                    return None
                if current.conversation_id != conversation_id:
                    # The old conversation says nothing about the one recorded meanwhile.
                    conversation_id = current.conversation_id
                    continue
                # An input that registered during the RPC may still run, so idle is not a stop.
                if should_cancel is not None and not should_cancel():
                    return None
                stopped_sub_agents = _cancel_running_sub_agents(
                    port, summaries, deadline=deadline, still_owned=still_owned, mark=mark
                )
                if stopped_sub_agents is None or (stopped_sub_agents and not still_owned()):
                    return None
                # An empty result distinguishes already idle from a cancelled cascade.
                return conversation_id if stopped_sub_agents else ""
            summary = summaries.get(target_cascade_id) if target_cascade_id is not None else None
            status = summary.get("status") if isinstance(summary, dict) else None
            if (
                status == _CASCADE_RUN_STATUS_IDLE
                and isinstance(summary, dict)
                and not cancel_sent
                and not wait_for_running
                and expected_cascade_id is not None
                and expected_input_at is not None
            ):
                observed_input = _parse_activity_timestamp(summary.get("lastUserInputTime"))
                if (
                    observed_input == expected_input_at
                    and observed_input is not None
                    and observed_input < stop_time
                    and (not_before is None or expected_input_at >= not_before)
                    and _typed_root_cascade(summaries) == expected_cascade_id
                    and _running_root_cascade_id(summaries) is None
                    and time.monotonic() < deadline
                    and still_owned()
                ):
                    stopped_sub_agents = _cancel_running_sub_agents(
                        port, summaries, deadline=deadline, still_owned=still_owned, mark=mark
                    )
                    return None if stopped_sub_agents is None else ""
                return None
            cancelled_input = _parse_activity_timestamp(input_time)
            observed_input = (
                summary.get("lastUserInputTime") if isinstance(summary, dict) else None
            )
            latest_input = _parse_activity_timestamp(observed_input)
            # Newer input means the cancelled turn is over and agy started a queued message.
            queued_started = (
                cancel_sent
                and cancelled_input is not None
                and latest_input is not None
                and latest_input > cancelled_input
            )
            if cancel_sent and (status == _CASCADE_RUN_STATUS_IDLE or queued_started):
                if (
                    (observed_input != input_time and not queued_started)
                    or target_cascade_id is None
                    or input_time is None
                ):
                    return None
                if time.monotonic() >= deadline or not still_owned():
                    return None
                if not record_confirmed_agy_interrupt(
                    bridge_dir,
                    cascade_id=target_cascade_id,
                    last_user_input_time=input_time,
                    interrupted_at=interrupted_at,
                ):
                    return None
                stopped_sub_agents = _cancel_running_sub_agents(
                    port, summaries, deadline=deadline, still_owned=still_owned, mark=mark
                )
                return None if stopped_sub_agents is None else target_cascade_id
            if status == _CASCADE_RUN_STATUS_RUNNING and not cancel_sent:
                if not isinstance(observed_input, str) or not observed_input:
                    return None
                parsed_input = _parse_activity_timestamp(observed_input)
                if not_before is not None and (parsed_input is None or parsed_input < not_before):
                    if not wait_for_running:
                        return None
                    time.sleep(min(_STOP_POLL_INTERVAL_S, max(0.0, deadline - time.monotonic())))
                    continue
                if (
                    parsed_input is None
                    or parsed_input >= stop_time
                    or (expected_input_at is not None and parsed_input < expected_input_at)
                    or (
                        expected_cascade_id is not None
                        and not wait_for_running
                        and _running_root_cascade_id(summaries) != expected_cascade_id
                    )
                ):
                    return None
                input_time = observed_input
                remaining = deadline - time.monotonic()
                if remaining <= 0 or target_cascade_id is None:
                    return None
                expires_at = (datetime.now(UTC) + timedelta(seconds=remaining)).isoformat()
                marker_written = record_pending_agy_interrupt(
                    bridge_dir,
                    cascade_id=target_cascade_id,
                    last_user_input_time=input_time,
                    interrupted_at=interrupted_at,
                    expires_at=expires_at,
                )
                if not marker_written:
                    return None
                if not still_owned():
                    return None
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not cancel_cascade_invocation(
                    port,
                    target_cascade_id,
                    timeout_s=remaining,
                    deadline=deadline,
                    should_send=still_owned,
                ):
                    return None
                cancel_sent = True
            elif not wait_for_running and not cancel_sent:
                return None
            time.sleep(min(_STOP_POLL_INTERVAL_S, max(0.0, deadline - time.monotonic())))
        return None
    finally:
        if marker_written:
            clear_pending_agy_interrupt(bridge_dir)
