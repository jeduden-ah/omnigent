"""Confirm native Antigravity interruption through agy's connect-RPC."""

from __future__ import annotations

import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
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
    recorded_text,
)
from omnigent.harnesses.antigravity_native.reader import (
    _cascade_is_idle,
    _is_root_cascade,
    _is_user_turn_step,
    _parse_activity_timestamp,
    _running_root_cascade_id,
    _running_sub_agent_ids,
    _typed_root_cascade,
    pane_agy_pid,
)
from omnigent.harnesses.antigravity_native.rpc import (
    _answering_rpc_ports,
    _flag_value,
    _list_agy_pids,
    _pid_rpc_ports,
    cancel_cascade_invocation,
    get_all_cascade_trajectories,
    get_trajectory_steps,
    resolve_language_server_port,
)
from omnigent.harnesses.antigravity_native.steps import _user_input_text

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
    agy_pid = pane_agy_pid(bridge_dir)
    if agy_pid is None:
        return None
    ports = _pid_rpc_ports(agy_pid)
    return next(_answering_rpc_ports(ports, timeout_s=deadline - time.monotonic()), None)


@dataclass(frozen=True)
class AgyStop:
    """
    What a successful :func:`stop_running_agy_turn` stopped and left behind.

    :param root: The cancelled root cascade and its ``lastUserInputTime``, or ``None``.
    :param sub_agents: The sub-agents whose cancel agy accepted.
    :param idle: Whether no root runs. If not, agy runs a message that was queued behind
        the cancelled turn or typed after the Stop, or another conversation.
    :param exited: Whether agy has exited.
    """

    root: tuple[str, str] | None = None
    sub_agents: frozenset[str] = frozenset()
    idle: bool = True
    exited: bool = False


@dataclass(frozen=True)
class SubmittedMessage:
    """
    A message typed into agy.

    :param submitted_at: Before its submit key; agy records it no earlier.
    :param conversation_id: The session's conversation when it was typed.
    :param text: What was typed.
    """

    submitted_at: datetime
    conversation_id: str
    text: str

    def among(self, inputs: list[str]) -> bool:
        """Whether agy recorded the message as one of *inputs*, as :func:`inputs_since` reads."""
        return recorded_text(self.text) in inputs

    def cascade_id(self, summaries: dict[str, object]) -> str | None:
        """
        Return the cascade that runs the message, or ``None`` when that is not certain.

        agy runs a first message in a conversation of its own, not in the one that Omnigent
        made at launch, which never gets input. Then agy must have exactly one with input.
        """
        typed = [
            cascade_id
            for cascade_id, summary in summaries.items()
            if isinstance(summary, dict)
            and _is_root_cascade(cascade_id, summary)
            and summary.get("lastUserInputTime")
        ]
        if self.conversation_id in typed:
            return self.conversation_id
        return typed[0] if len(typed) == 1 else None


class SubAgentStops:
    """
    The notes on the sub-agents that one Stop cancels, settled once with its outcome.

    The runner wakes a parent whose sub-agent was cancelled. A confirmed note prevents
    that, so it needs a Stop that succeeded and left the parent idle. A Stop may take
    several :func:`stop_running_agy_turn` calls, which then share one instance; the last
    one that succeeds sets :attr:`parent_idle`.
    """

    def __init__(self, bridge_dir: Path) -> None:
        self.parent_idle = True
        self._bridge_dir = bridge_dir
        self._lock = threading.Lock()
        self._noted: set[str] = set()
        self._settled = False

    def note(self, cascade_id: str, *, deadline: float) -> None:
        """Note a sub-agent before its cancel; a Stop decides right after its *deadline*."""
        expires = datetime.now(UTC) + timedelta(seconds=deadline - time.monotonic() + 1)
        with self._lock:
            if not self._settled:  # a call that outlasts its Stop leaves nothing behind
                self._noted.add(cascade_id)
                mark_sub_agent_stop(self._bridge_dir, cascade_id, expires_at=expires.isoformat())

    def settle(self, *, stopped: bool) -> None:
        """Confirm the notes, or drop them when the parent may run or the Stop failed."""
        settle = confirm_sub_agent_stop if stopped and self.parent_idle else clear_sub_agent_stop
        with self._lock:
            self._settled = True
            while self._noted:
                settle(self._bridge_dir, self._noted.pop())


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
    message: SubmittedMessage | None = None,
    sub_agent_stops: SubAgentStops | None = None,
) -> AgyStop | None:
    """Return what was stopped, or None on failure.

    An agy that has certainly exited counts as idle. A stop also cancels every running
    sub-agent, and the root again if agy resumes it for one that completed meanwhile. A
    message agy had queued starts in the same cascade right after the
    cancel and is left running: the turn before it is over.

    A pending turn waits for a RUNNING cascade; idle or unreadable state alone
    cannot establish that a newly submitted turn was stopped. The lock prevents
    two concurrent callers from overwriting the reader's pending marker.

    :param idle_stop_confirmed: Caller knows no submitted turn is pending. One
        successful read showing no RUNNING root cascade, and this session's own
        cascade explicitly IDLE, then confirms the stop without a cancel. A read
        missing that IDLE entry is retried until the deadline.
    :param message: The latest submitted message that this stop is for. agy records a
        message only once it runs it, so an idle agy that recorded it is done with it. It may
        also be recorded only after the stop, as the one input since then.
    :param sub_agent_stops: Notes of a Stop that makes several calls and settles them
        itself. By default this call is the whole Stop.
    """
    if sub_agent_stops is None:
        sub_agent_stops = SubAgentStops(bridge_dir)
        stopped: AgyStop | None = None
        try:
            stopped = stop_running_agy_turn(
                bridge_dir,
                deadline=deadline,
                expected_cascade_id=expected_cascade_id,
                expected_session_id=expected_session_id,
                expected_input_at=expected_input_at,
                not_before=not_before,
                port=port,
                wait_for_running=wait_for_running,
                interrupted_at=interrupted_at,
                should_cancel=should_cancel,
                idle_stop_confirmed=idle_stop_confirmed,
                message=message,
                sub_agent_stops=sub_agent_stops,
            )
        finally:
            sub_agent_stops.settle(stopped=stopped is not None)
        return stopped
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
        sub_agent_stops.parent_idle = True
        return AgyStop(exited=True) if should_cancel is None or should_cancel() else None
    if is_placeholder_conversation_id(state.conversation_id):
        return None
    if expected_cascade_id is not None and not expected_cascade_id.strip():
        return None
    try:
        with agy_interrupt_lock(bridge_dir, timeout=0):
            return _stop_with_lock(
                bridge_dir,
                sub_agent_stops=sub_agent_stops,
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
                message=message,
            )
    except (OSError, Timeout):
        return None


def _cancel_running_sub_agents(
    port: int,
    summaries: dict[str, object],
    *,
    deadline: float,
    still_owned: Callable[[], bool],
    sub_agent_stops: SubAgentStops,
) -> tuple[set[str], dict[str, object]] | None:
    """
    Cancel each running sub-agent and wait until none runs.

    One whose cancel failed is tried again, after the others, while agy says it runs.

    :param port: agy's connect-RPC port.
    :param summaries: agy's latest ``trajectorySummaries``.
    :param deadline: When to give up, on :func:`time.monotonic`.
    :param still_owned: Whether this session still owns agy, asked before each cancel.
    :param sub_agent_stops: Where each sub-agent is noted before its cancel.
    :returns: The sub-agents that agy cancelled and its latest ``trajectorySummaries``, or ``None``
        when one may still run.
    """
    tried: set[str] = set()
    cancelled: set[str] = set()
    while running := _running_sub_agent_ids(summaries):
        pending = running - cancelled
        tried |= pending
        for left, cascade_id in zip(range(len(pending), 0, -1), pending, strict=True):
            sub_agent_stops.note(cascade_id, deadline=deadline)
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
    return cancelled, summaries


def _is_newer_input(summary: object, input_time: str | None) -> bool:
    """Whether *summary* shows a later user input than the cancelled one."""
    latest = summary.get("lastUserInputTime") if isinstance(summary, dict) else None
    latest_at, cancelled_at = (
        _parse_activity_timestamp(latest),
        _parse_activity_timestamp(input_time),
    )
    return latest_at is not None and cancelled_at is not None and latest_at > cancelled_at


def _input_of_finished_message(
    port: int, summaries: dict[str, object], message: SubmittedMessage, *, deadline: float
) -> tuple[str, str] | None:
    """Return the cascade and recorded input of *message* once agy is idle after running it."""
    cascade_id = message.cascade_id(summaries)
    if cascade_id is None or _running_root_cascade_id(summaries) is not None:
        return None
    summary = summaries.get(cascade_id)
    recorded = summary.get("lastUserInputTime") if isinstance(summary, dict) else None
    recorded_at = _parse_activity_timestamp(recorded)
    if (
        not isinstance(recorded, str)
        or recorded_at is None
        or recorded_at < message.submitted_at
        or not _cascade_is_idle(summaries, cascade_id)
        or not message.among(_read_inputs_since(port, cascade_id, message, deadline=deadline))
    ):
        return None
    return cascade_id, recorded


def _read_inputs_since(
    port: int, cascade_id: str, message: SubmittedMessage, *, deadline: float
) -> list[str]:
    """Read :func:`inputs_since` from agy; empty when it cannot be read."""
    try:
        steps = get_trajectory_steps(
            port, cascade_id, timeout_s=max(0.01, deadline - time.monotonic())
        )
    except (httpx.HTTPError, ValueError):
        return []
    return inputs_since(steps, message.submitted_at)


def inputs_since(steps: list[dict[str, object]], submitted_at: datetime) -> list[str]:
    """
    Return the text of each input that agy recorded since a message was submitted.

    None need be that message: a person types in the terminal too, and agy can answer a
    message with a notice instead of recording it. Only the text tells.
    """
    since: list[str] = []
    for step in steps:
        metadata = step.get("metadata")
        if not _is_user_turn_step(step) or not isinstance(metadata, dict):
            continue
        at = _parse_activity_timestamp(metadata.get("createdAt"))
        if at is None or at >= submitted_at:
            since.append(recorded_text(_user_input_text(step.get("userInput"))))
    return since


def _stop_with_lock(
    bridge_dir: Path,
    *,
    sub_agent_stops: SubAgentStops,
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
    message: SubmittedMessage | None,
) -> AgyStop | None:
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
    stop = AgyStop()
    marker_written = False
    # agy may have recorded the message, and finished it, only after the stop began.
    finished_input: str | None = None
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
            root_over = False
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
                root_over = True
            if (
                wait_for_running
                and not cancel_sent
                and message is not None
                and (
                    finished := _input_of_finished_message(
                        port, summaries, message, deadline=deadline
                    )
                )
                is not None
            ):
                target_cascade_id, finished_input = finished
                if not still_owned():
                    return None
                root_over = True
            summary = summaries.get(target_cascade_id) if target_cascade_id is not None else None
            status = summary.get("status") if isinstance(summary, dict) else None
            if (
                not root_over
                and status == _CASCADE_RUN_STATUS_IDLE
                and isinstance(summary, dict)
                and not cancel_sent
                and not wait_for_running
                and expected_cascade_id is not None
                and expected_input_at is not None
            ):
                observed_input = _parse_activity_timestamp(summary.get("lastUserInputTime"))
                if not (
                    observed_input == expected_input_at
                    and observed_input is not None
                    and observed_input < stop_time
                    and (not_before is None or expected_input_at >= not_before)
                    and _typed_root_cascade(summaries) == expected_cascade_id
                    and _running_root_cascade_id(summaries) is None
                    and time.monotonic() < deadline
                    and still_owned()
                ):
                    return None
                root_over = True
            observed_input = (
                summary.get("lastUserInputTime") if isinstance(summary, dict) else None
            )
            # Newer input means the cancelled turn is over and agy started a queued message.
            queued_started = cancel_sent and _is_newer_input(summary, input_time)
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
                stop = replace(stop, root=(target_cascade_id, input_time))
                root_over = True
            if root_over:
                ended = _cancel_running_sub_agents(
                    port,
                    summaries,
                    deadline=deadline,
                    still_owned=still_owned,
                    sub_agent_stops=sub_agent_stops,
                )
                if ended is None:
                    return None
                sub_agents, summaries = ended
                stop = replace(stop, sub_agents=stop.sub_agents | sub_agents)
                running = _running_root_cascade_id(summaries)
                # Another conversation that runs in agy's terminal is not this Stop's to end.
                root = summaries.get(target_cascade_id or running or "")
                root_runs = (
                    isinstance(root, dict) and root.get("status") == _CASCADE_RUN_STATUS_RUNNING
                )
                if root_runs and not _is_newer_input(
                    root, stop.root[1] if stop.root else finished_input or interrupted_at
                ):
                    # agy resumed the root, as it does for a sub-agent that completed.
                    cancel_sent = False
                    continue
                if stop.root is None and sub_agents and not still_owned():
                    return None
                sub_agent_stops.parent_idle = not root_runs
                return replace(stop, idle=running is None)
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
                    parsed_input is not None
                    and parsed_input >= stop_time
                    and message is not None
                    and target_cascade_id is not None
                    and target_cascade_id == message.cascade_id(summaries)
                ):
                    since = _read_inputs_since(port, target_cascade_id, message, deadline=deadline)
                    if not message.among(since):
                        # Not this Stop's to end. The message may still start after it.
                        time.sleep(
                            min(_STOP_POLL_INTERVAL_S, max(0.0, deadline - time.monotonic()))
                        )
                        continue
                    if message.among(since[-1:]) and not message.among(since[:-1]):
                        stop_time = datetime.now(UTC)
                        interrupted_at = stop_time.isoformat()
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
