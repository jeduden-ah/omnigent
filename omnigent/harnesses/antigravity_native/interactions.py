"""Interaction bridge for the native Antigravity (agy) RPC harness.

This is the correctness-sensitive piece of the RPC core rework: it surfaces an
agy WAITING interaction (``ask_question`` / command ``permission``) as an
Omnigent elicitation, waits for the human's verdict, and delivers it back to agy
via ``HandleCascadeUserInteraction`` — handling agy's **WAITING-interaction
timeout gotcha** end-to-end.

The gotcha (design ``docs/antigravity-native-rpc-core-design.md`` §2.1, memory
``agy-rpc-interaction-bridge``): a WAITING interaction **times out** server-side
(→ ``CORTEX_STEP_STATUS_ERROR``), after which agy **auto-retries with a fresh
WAITING step at a HIGHER ``stepIndex``**. Omnigent elicitations wait on a human
(potentially slow), so by the time a verdict arrives the captured
``trajectoryId`` / ``stepIndex`` may be STALE. Consequences this module handles:

* The bridge **re-reads the freshest WAITING step at delivery time** and targets
  THAT step's ids — never the ones captured at detection.
* ``HTTP 500 "input not registered for step N"`` is **overloaded**: it means
  either a missing ``trajectoryId`` *or* a step that already timed out. After a
  delivery raises it, the bridge re-reads for a NEW (higher-index) WAITING step
  and re-surfaces the elicitation against it (so the retry step gets a fresh
  elicitation id and the web UI re-prompts).
* The whole loop is bounded by ``max_retries`` so a pathological retry storm
  cannot spin forever.

Seam design (so the timeout logic is unit-testable without a live agy):

* ``get_steps`` — re-reads the freshest trajectory steps (production wraps
  :func:`omnigent.harnesses.antigravity_native.rpc.get_trajectory_steps`).
* ``request_elicitation`` — publishes the elicitation under a deterministic id
  and long-poll-awaits the user's result; returns ``None`` on timeout/cancel
  (production, wired in Task 11, POSTs the
  ``antigravity-elicitation-request`` hook and long-polls — mirrors codex's
  ``_handle_codex_elicitation_request``).
* ``deliver`` — defaults to :func:`_deliver_via_rpc`, which offloads the blocking
  :func:`omnigent.harnesses.antigravity_native.rpc.handle_user_interaction` to a worker
  thread (the function is synchronous); injectable so tests don't need a live agy.
* ``inject_tui`` — defaults to :func:`_inject_via_tui`. Persistent approvals
  use ONLY this channel: the native menu both records the rule and answers the
  step. An RPC approval cannot save rules and can close the menu before its
  selection arrives. Other verdicts retain the RPC delivery followed by a
  best-effort keystroke to dismiss prompts left open by older agy versions.

The deterministic elicitation id is derived from
``(cascade_id, trajectory_id, step_index)`` (mirrors
:func:`omnigent.harnesses.codex_native.elicitation.codex_elicitation_id`), so a
timeout-retry step (new ``step_index``) yields a NEW id → a fresh elicitation is
surfaced for the retry rather than silently reusing the stale card.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import json
import logging
from collections.abc import Awaitable, Callable
from concurrent.futures import CancelledError
from pathlib import Path
from typing import Protocol

from omnigent.harnesses.antigravity_native.rpc import (
    AntigravityRpcError,
    handle_user_interaction,
)
from omnigent.harnesses.antigravity_native.steps import PendingInteraction, pending_interaction
from omnigent.server.routes._antigravity_elicitation import (
    AGY_QUESTION_PREFIX,
    to_elicitation_params,
    to_interaction_payload,
    to_tui_selection_keys,
)
from omnigent.server.schemas import ElicitationRequestParams, ElicitationResult

_logger = logging.getLogger(__name__)

# Length of the hex digest slice used in the deterministic elicitation id.
# Mirrors ``codex_native_elicitation._CODEX_ELICITATION_ID_DIGEST_LENGTH`` so the
# two harnesses produce ids of the same shape/cardinality.
_AGY_ELICITATION_ID_DIGEST_LENGTH = 32

# Substring agy returns (inside an HTTP 500 body) when the targeted step is no
# longer accepting input — either a missing ``trajectoryId`` or, the case this
# module retries, a step that already timed out (status ERROR) before delivery.
# Matched case-INSENSITIVELY against agy's raw body (see the delivery
# error-handling below): this substring is the SOLE discriminator between a
# retryable step-timeout race and a fatal delivery error, so a capitalization
# change in agy's message must not silently reclassify the race as fatal.
_INPUT_NOT_REGISTERED = "input not registered"

# Default bound on the detect→elicit→deliver loop. Each iteration surfaces one
# elicitation and attempts one delivery; a timeout-retry consumes one iteration.
# A handful covers any realistic chain of agy timeout-retries while guaranteeing
# the loop terminates even if every delivery keeps racing a fresh ERROR step.
_DEFAULT_MAX_RETRIES = 5


# A re-reader of the freshest trajectory steps (production wraps
# ``get_trajectory_steps(port, cascade_id)``).
GetSteps = Callable[[], Awaitable[list[dict[str, object]]]]

# Publishes one elicitation under ``elicitation_id`` and long-poll-awaits the
# user's verdict; ``None`` means timeout/cancel.
RequestElicitation = Callable[
    [str, ElicitationRequestParams],
    Awaitable[ElicitationResult | None],
]


class Deliver(Protocol):
    """
    Delivers a built interaction payload to agy.

    Matches :func:`omnigent.harnesses.antigravity_native.rpc.handle_user_interaction`
    exactly (``port``/``cascade_id`` positional, ids + payload keyword-only) so
    that function is the drop-in default; spelled as a ``Protocol`` rather than a
    ``Callable[..., ...]`` alias to keep the signature precise (the package bans
    explicit ``Any``).
    """

    async def __call__(
        self,
        port: int,
        cascade_id: str,
        *,
        trajectory_id: str,
        step_index: int,
        payload: dict[str, object],
    ) -> None:
        """Deliver one interaction answer to agy (see ``handle_user_interaction``)."""
        ...


# Tells the person in the chat that their answer did not arrive, with a message.
ReportUndelivered = Callable[[str], Awaitable[None]]

# How long a check of agy's steps may hold up the thread that types an answer.
_STEP_CHECK_TIMEOUT_S = 15.0


class InjectTui(Protocol):
    """
    Types the verdict's tmux key sequence into the agy TUI pane to answer its
    in-process prompt (see ``_inject_via_tui`` / the module's "attended TUI" note).
    """

    async def __call__(
        self,
        keys: list[str],
        *,
        command: str | None,
        still_waiting: Callable[[], Awaitable[bool | None]],
    ) -> None:
        """
        Type *keys* only into the prompt they answer; raise when that is not possible.

        :param command: What a permission is asked for, which its menu must show;
            ``None`` for a question, whose text is its first key.
        :param still_waiting: Whether the answered step still waits, ``None`` if unknown.
        """
        ...


def tui_injector_for(bridge_dir: Path) -> InjectTui:
    """
    Build an :class:`InjectTui` bound to an EXPLICIT bridge directory.

    Preferred over :func:`_inject_via_tui` for any caller that already knows its
    bridge dir. The runner-hosted reader does: it is handed ``bridge_dir`` and
    runs inside the RUNNER process, which never carries the harness spawn env var
    :func:`_inject_via_tui` resolves from — so the env-based default failed every
    web approval and left agy's own prompt open in the pane.

    :param bridge_dir: Native Antigravity bridge directory holding ``tmux.json``.
    :returns: An :class:`InjectTui` that types the keys into that bridge's pane.
    """

    async def _inject(
        keys: list[str],
        *,
        command: str | None,
        still_waiting: Callable[[], Awaitable[bool | None]],
    ) -> None:
        # Lazy import: keep this module importable from the lightweight CLI
        # process without eagerly pulling the bridge env helpers.
        from omnigent.harnesses.antigravity_native.bridge import send_interaction_keys_via_tui

        await asyncio.to_thread(
            send_interaction_keys_via_tui,
            bridge_dir,
            *keys,
            command=command,
            still_waiting=_from_a_thread(still_waiting),
        )

    return _inject


def _from_a_thread(
    still_waiting: Callable[[], Awaitable[bool | None]],
) -> Callable[[], bool | None]:
    """Make *still_waiting* callable from the worker thread that types the keys."""
    loop = asyncio.get_running_loop()

    async def _check() -> bool | None:
        return await still_waiting()

    def _call() -> bool | None:
        check = asyncio.run_coroutine_threadsafe(_check(), loop)
        try:
            return check.result(timeout=_STEP_CHECK_TIMEOUT_S)
        except (TimeoutError, CancelledError):
            check.cancel()
            return None

    return _call


async def _inject_via_tui(
    keys: list[str],
    *,
    command: str | None,
    still_waiting: Callable[[], Awaitable[bool | None]],
) -> None:
    """
    Default :class:`InjectTui`: type the verdict keys into the agy TUI pane.

    Resolves the bridge directory from the HARNESS SPAWN ENV, so it only works in
    a process that carries it. The runner-hosted reader does NOT — use
    :func:`tui_injector_for` there and pass the bridge dir explicitly.

    Offloads the blocking tmux ``send-keys`` (via
    :func:`omnigent.harnesses.antigravity_native.bridge.send_interaction_keys_via_tui`) to a
    worker thread — the same pattern :func:`_deliver_via_rpc` uses for the RPC —
    so the async bridge does not stall the event loop.

    A missing tmux target / exited pane raises ``RuntimeError``. Persistent
    approvals have no RPC fallback; other verdicts have already been delivered.

    :param keys: Ordered tmux key arguments (e.g. ``["1", "Enter"]`` to approve).
    :returns: None.
    :raises RuntimeError: Propagated from the bridge primitive (no target / pane
        exited / send-keys failed).
    """
    # Lazy import: resolve the bridge dir the same way the executor does.
    from omnigent.inner.antigravity_native_executor import _bridge_dir_from_env

    inject = tui_injector_for(_bridge_dir_from_env())
    await inject(keys, command=command, still_waiting=still_waiting)


def agy_elicitation_id(cascade_id: str, trajectory_id: str, step_index: int) -> str:
    """
    Build the Omnigent elicitation id for one agy WAITING interaction.

    Deterministic over ``(cascade_id, trajectory_id, step_index)`` so a
    timeout-retry step (which agy issues at a HIGHER ``step_index``) maps to a
    DIFFERENT id — surfacing a fresh elicitation for the retry rather than
    re-using the stale card. Mirrors
    :func:`omnigent.harnesses.codex_native.elicitation.codex_elicitation_id`.

    :param cascade_id: agy cascade id (equal to the conversation id).
    :param trajectory_id: agy trajectory id from the WAITING step.
    :param step_index: Trajectory step index of the WAITING step.
    :returns: Stable elicitation id beginning with ``"elicit_agy_"``.
    """
    payload = json.dumps(
        {
            "cascade_id": cascade_id,
            "trajectory_id": trajectory_id,
            "step_index": step_index,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    digest = hashlib.sha256(payload).hexdigest()[:_AGY_ELICITATION_ID_DIGEST_LENGTH]
    return f"elicit_agy_{digest}"


async def _deliver_via_rpc(
    port: int,
    cascade_id: str,
    *,
    trajectory_id: str,
    step_index: int,
    payload: dict[str, object],
) -> None:
    """
    Default :class:`Deliver`: offload the blocking RPC to a worker thread.

    :func:`omnigent.harnesses.antigravity_native.rpc.handle_user_interaction` is synchronous
    and uses a blocking ``httpx.Client``, so calling it directly from the async
    bridge would stall the event loop. This wraps it in
    :func:`asyncio.to_thread` — the same pattern the read driver uses for
    ``get_trajectory_steps`` — and preserves its :class:`AntigravityRpcError`
    (the bridge catches it to detect the timed-out-step race).

    :param port: Validated agy connect-RPC port.
    :param cascade_id: agy cascade id (equal to the conversation id).
    :param trajectory_id: agy trajectory id of the target WAITING step.
    :param step_index: Step index of the target WAITING step.
    :param payload: The interaction variant dict (``askQuestion`` / ``permission``).
    :returns: None.
    :raises AntigravityRpcError: Propagated from ``handle_user_interaction``.
    """
    await asyncio.to_thread(
        handle_user_interaction,
        port,
        cascade_id,
        trajectory_id=trajectory_id,
        step_index=step_index,
        payload=payload,
    )


def _freshest_waiting(
    steps: list[dict[str, object]],
    *,
    kind: str,
    after_index: int | None = None,
) -> PendingInteraction | None:
    """
    Return the highest-index WAITING interaction from a steps snapshot.

    The crux of the timeout handling: when several WAITING steps are present
    (agy left timed-out ones behind and issued retries), the freshest — highest
    ``step_index`` — is the live one to deliver against. Only steps of the
    requested ``kind`` are eligible: agy keys delivery on
    ``trajectoryId``+``stepIndex`` with no kind check, so pairing a payload built
    for one kind with a WAITING step of a different kind would mis-deliver (e.g.
    answer a question against a stray permission step). When no WAITING step of
    the requested kind exists, ``None`` is returned and the caller stops cleanly.

    :param steps: A trajectory steps snapshot (from ``get_steps``).
    :param kind: Required interaction kind (``"ask_question"`` / ``"permission"``).
    :param after_index: When set, only steps with ``step_index > after_index``
        are considered — used after a timeout to require a strictly NEWER step
        than the one that just failed, so the loop cannot re-target the same
        stale index.
    :returns: The freshest same-``kind`` :class:`PendingInteraction`, or ``None``
        when no WAITING step of that kind exists.
    """
    same_kind: PendingInteraction | None = None
    for step in steps:
        pending = pending_interaction(step)
        if pending is None:
            continue
        if after_index is not None and pending["step_index"] <= after_index:
            continue
        if pending["kind"] != kind:
            continue
        if same_kind is None or pending["step_index"] > same_kind["step_index"]:
            same_kind = pending
    return same_kind


def _waiting_step_at(
    steps: list[dict[str, object]],
    *,
    trajectory_id: str,
    step_index: int,
) -> PendingInteraction | None:
    """
    Return the WAITING interaction at an exact ``(trajectory_id, step_index)``.

    Pins verdict delivery to the step the elicitation was surfaced for rather than
    the freshest WAITING step (which could be a different gate that appeared
    meanwhile). Returns ``None`` when that step is no longer WAITING (timed out or
    answered), letting the caller inspect ``_freshest_waiting`` for a retry.

    :param steps: Trajectory steps snapshot.
    :param trajectory_id: The surfaced step's trajectory id.
    :param step_index: The surfaced step's index.
    :returns: The matching WAITING :class:`PendingInteraction`, or ``None``.
    """
    for step in steps:
        pending = pending_interaction(step)
        if pending is None:
            continue
        if pending["trajectory_id"] == trajectory_id and pending["step_index"] == step_index:
            return pending
    return None


async def _step_still_waiting(get_steps: GetSteps, interaction: PendingInteraction) -> bool | None:
    """
    Whether agy still waits for an answer to exactly *interaction*.

    :param get_steps: Re-reads the freshest trajectory steps.
    :param interaction: The interaction the person answered.
    :returns: ``True`` only when the same step is WAITING with the same request, ``False``
        when it is not, ``None`` when agy's steps cannot be read.
    """
    try:
        steps = await get_steps()
    except Exception as exc:
        _logger.warning(
            "agy step %d state unreadable; not typing into the pane: %r",
            interaction["step_index"],
            exc,
        )
        return None
    waiting = _waiting_step_at(
        steps,
        trajectory_id=interaction["trajectory_id"],
        step_index=interaction["step_index"],
    )
    return (
        waiting is not None
        and waiting["kind"] == interaction["kind"]
        and waiting["spec"] == interaction["spec"]
    )


def _requested_command(interaction: PendingInteraction) -> str | None:
    """What a permission is asked for, ``""`` when agy does not say; ``None`` for a question."""
    if interaction["kind"] != "permission":
        return None
    resource = interaction["spec"].get("resource")
    target = resource.get("target") if isinstance(resource, dict) else None
    return target if isinstance(target, str) else ""


# How much of a command or question an error in the chat quotes.
_QUOTED_REQUEST_CHARS = 200


def _undelivered_message(interaction: PendingInteraction, *, waits: bool | None) -> str:
    """
    What the chat says about an answer that did not reach agy.

    :param waits: Whether agy still waits for it, or ``None`` when that is unknown.
    """
    if interaction["kind"] == "permission":
        asked = _requested_command(interaction) or "a permission"
    else:
        asked = "".join(_question_key(interaction)).removeprefix(AGY_QUESTION_PREFIX)
    asked = " ".join(asked.split())
    if len(asked) > _QUOTED_REQUEST_CHARS:
        asked = f"{asked[:_QUOTED_REQUEST_CHARS]}…"
    if waits:
        state = "agy still waits for it: answer it in the Terminal."
    elif waits is None:
        state = "Omnigent could not check whether agy still waits for it: look in the Terminal."
    else:
        state = "agy no longer waits for it: it was answered elsewhere or timed out."
    outcome = "may not have reached" if waits is None else "did not reach"
    return f"Your answer to this request {outcome} agy: {asked}\n\n{state}"


def _question_key(interaction: PendingInteraction) -> list[str]:
    """The key that names a question, so its answer is typed into no other menu."""
    if interaction["kind"] != "ask_question":
        return []
    questions = interaction["spec"].get("questions")
    first = questions[0] if isinstance(questions, list) and questions else None
    text = first.get("question") if isinstance(first, dict) else None
    return [f"{AGY_QUESTION_PREFIX}{text if isinstance(text, str) else ''}"]


async def bridge_interaction(
    cascade_id: str,
    pending: PendingInteraction,
    *,
    port: int,
    get_steps: GetSteps,
    request_elicitation: RequestElicitation,
    deliver: Deliver = _deliver_via_rpc,
    inject_tui: InjectTui = _inject_via_tui,
    report_undelivered: ReportUndelivered | None = None,
    max_retries: int = _DEFAULT_MAX_RETRIES,
) -> None:
    """
    Surface an agy WAITING interaction, await the verdict, and deliver it.

    Runs the tight detect→elicit→deliver loop that absorbs agy's WAITING-timeout
    gotcha (see the module docstring / design §2.1). Each iteration:

    1. Publishes the elicitation under the deterministic id for ``current``'s
       ``(cascade_id, trajectory_id, step_index)`` and long-poll-awaits a verdict.
    2. If the verdict is ``None`` (the human timed out or cancelled), **returns
       without delivering** — agy's own WAITING timeout handles the dangling step;
       forcing a deny here is out of scope.
    3. Re-reads the WAITING step, preferring the captured ids. A retry at new
       ids may reuse the answer only when its kind and spec are unchanged;
       a changed prompt requires a new elicitation. If no WAITING step remains,
       returns without delivering.
    4. On the overloaded ``"input not registered"`` error (the targeted step
       timed out before delivery), re-reads for a NEW higher-index WAITING step;
       if found, re-surfaces the elicitation against it (next iteration). Any
       other :class:`AntigravityRpcError` is logged and ends the loop (no infinite
       retry on a genuine shape error).

    The loop is bounded by ``max_retries`` so a pathological timeout-retry storm
    terminates.

    :param cascade_id: agy cascade id (equal to the conversation id).
    :param pending: The :class:`PendingInteraction` detected by the read driver.
    :param port: Validated agy connect-RPC port.
    :param get_steps: Re-reads the freshest trajectory steps (production wraps
        :func:`omnigent.harnesses.antigravity_native.rpc.get_trajectory_steps`).
    :param request_elicitation: Publishes the elicitation under a deterministic
        id and long-poll-awaits the verdict; ``None`` on timeout/cancel.
    :param deliver: Delivers the built payload to agy; defaults to
        :func:`_deliver_via_rpc`, which offloads the blocking
        :func:`omnigent.harnesses.antigravity_native.rpc.handle_user_interaction` to a
        worker thread.
    :param inject_tui: Types the verdict into the native menu. This is the sole
        delivery channel for persistent approvals; other verdicts use it after
        RPC delivery only while the step is still WAITING, to dismiss legacy prompts.
        Failures are reported without retrying or falling back to RPC, since keys
        may have partially arrived.
    :param report_undelivered: Tells the person that their answer did not reach agy. Not
        called for a missing verdict, nor when agy took the answer over RPC.
    :param max_retries: Upper bound on detect→deliver iterations.
    :returns: None. Never raises on the expected timeout/cancel/RPC-error paths —
        all are logged and end the loop so the long-lived caller stays alive.
    """

    async def _undelivered(interaction: PendingInteraction, waits: bool | None) -> None:
        if report_undelivered is not None:
            await report_undelivered(_undelivered_message(interaction, waits=waits))

    current: PendingInteraction = pending
    for attempt in range(max_retries):
        eid = agy_elicitation_id(cascade_id, current["trajectory_id"], current["step_index"])
        params = to_elicitation_params(dict(current))

        result = await request_elicitation(eid, params)
        if result is None:
            # No verdict. Usually a human timeout/cancel (agy's own WAITING
            # timeout reclaims the step; forcing a deny is a separate policy), but
            # ``request_elicitation`` also returns ``None`` on a hook rejection
            # (a 4xx logged distinctly by the reader's elicitation poster), so the
            # cause is not exclusively timeout/cancel. Don't deliver either way.
            _logger.info(
                "agy elicitation %s returned no verdict (human timeout/cancel, or "
                "hook rejection — see reader warnings); not delivering "
                "(cascade=%s, kind=%s, step=%d)",
                eid,
                cascade_id,
                current["kind"],
                current["step_index"],
            )
            return

        # Prefer the surfaced step. A timed-out step may have a newer retry,
        # but being the same kind alone does not make it the same prompt.
        try:
            steps = await get_steps()
        except Exception as exc:
            _logger.warning("agy steps unreadable; elicitation %s not delivered: %r", eid, exc)
            await _undelivered(current, None)
            return
        fresh = _waiting_step_at(
            steps, trajectory_id=current["trajectory_id"], step_index=current["step_index"]
        ) or _freshest_waiting(steps, kind=current["kind"])
        if fresh is None:
            _logger.warning(
                "agy elicitation %s resolved but no WAITING step remains to "
                "deliver to (cascade=%s, kind=%s); the interaction likely timed "
                "out server-side",
                eid,
                cascade_id,
                current["kind"],
            )
            await _undelivered(current, False)
            return

        if fresh["kind"] != current["kind"] or fresh["spec"] != current["spec"]:
            if (fresh["trajectory_id"], fresh["step_index"]) == (
                current["trajectory_id"],
                current["step_index"],
            ):
                # Reusing this id could replay the old cached verdict.
                _logger.warning(
                    "agy interaction changed under elicitation %s; not delivering", eid
                )
                await _undelivered(current, False)
                return
            _logger.info(
                "agy interaction changed after elicitation %s; requesting fresh consent "
                "(cascade=%s, step=%d)",
                eid,
                cascade_id,
                fresh["step_index"],
            )
            current = fresh
            continue

        keys = to_tui_selection_keys(fresh["kind"], result, fresh["spec"])
        still_waiting = functools.partial(_step_still_waiting, get_steps, fresh)
        command = _requested_command(fresh)
        if (
            fresh["kind"] == "permission"
            and result.action == "accept"
            and result.meta is not None
            and result.meta.get("persist") in ("session", "always")
        ):
            # The native menu saves the rule and answers the step. RPC approval
            # first can close that menu, turning the selection into a chat message.
            try:
                await inject_tui(keys, command=command, still_waiting=still_waiting)
            except Exception as exc:
                _logger.warning(
                    "agy persistent approval TUI delivery failed; not falling back to RPC "
                    "(cascade=%s, step=%d): %r",
                    cascade_id,
                    fresh["step_index"],
                    exc,
                )
                await _undelivered(fresh, await still_waiting())
            return

        payload = to_interaction_payload(fresh["kind"], result, fresh["spec"])
        try:
            await deliver(
                port,
                cascade_id,
                trajectory_id=fresh["trajectory_id"],
                step_index=fresh["step_index"],
                payload=payload,
            )
            # Dismiss only an unchanged WAITING interaction; DONE does not prove
            # the terminal still has a menu that can safely consume these keys.
            waits = await still_waiting() if keys else False
            if waits is None:
                await _undelivered(fresh, None)
            elif waits:
                try:
                    await inject_tui(
                        [*_question_key(fresh), *keys],
                        command=command,
                        still_waiting=still_waiting,
                    )
                except Exception as tui_exc:
                    # Best-effort TUI dismissal — the backend step is already
                    # answered, so never undo a delivered verdict over a flaky pane.
                    _logger.warning(
                        "agy interaction delivered over RPC but TUI dismissal failed "
                        "(cascade=%s, kind=%s, step=%d, keys=%r): %r",
                        cascade_id,
                        current["kind"],
                        fresh["step_index"],
                        keys,
                        tui_exc,
                    )
                    waits = await still_waiting()
                    if waits is not False:  # else agy took the answer over RPC
                        await _undelivered(fresh, waits)
            return  # delivered successfully
        except AntigravityRpcError as exc:
            if _INPUT_NOT_REGISTERED not in str(exc).lower():
                # A genuine shape/transport error — not the timed-out-step race.
                # Log and stop; retrying would not help and could loop forever.
                _logger.warning(
                    "agy interaction delivery failed (cascade=%s, step=%d): %s",
                    cascade_id,
                    fresh["step_index"],
                    exc,
                )
                await _undelivered(fresh, await still_waiting())
                return
            # The targeted step timed out (status ERROR) before delivery. agy
            # auto-retries with a fresh WAITING step at a HIGHER index; find it
            # and re-surface the elicitation against that step next iteration.
            retry = _freshest_waiting(
                await get_steps(),
                kind=current["kind"],
                after_index=fresh["step_index"],
            )
            if retry is None:
                _logger.info(
                    "agy step %d timed out before delivery and no newer WAITING "
                    "step appeared (cascade=%s); giving up",
                    fresh["step_index"],
                    cascade_id,
                )
                await _undelivered(fresh, False)
                return
            _logger.info(
                "agy step %d timed out before delivery; re-surfacing against "
                "retry step %d (cascade=%s, attempt=%d)",
                fresh["step_index"],
                retry["step_index"],
                cascade_id,
                attempt + 1,
            )
            current = retry
    _logger.warning(
        "agy interaction bridge exhausted %d delivery attempts (cascade=%s); "
        "giving up on the timeout-retry chain",
        max_retries,
        cascade_id,
    )
    await _undelivered(current, await _step_still_waiting(get_steps, current))
