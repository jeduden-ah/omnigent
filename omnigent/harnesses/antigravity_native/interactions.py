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

No answer is ever typed into the pane: a key goes to whatever menu is on screen, and the
agent chooses that menu's text, while the RPC names the step. agy 1.5.25 to 1.6.5 close the
menu themselves, and the RPC carries the always-allow choices too. Early releases ended the
step but left their menu open; the person closes that one in the Terminal.

The deterministic elicitation id is derived from
``(cascade_id, trajectory_id, step_index)`` (mirrors
:func:`omnigent.harnesses.codex_native.elicitation.codex_elicitation_id`), so a
timeout-retry step (new ``step_index``) yields a NEW id → a fresh elicitation is
surfaced for the retry rather than silently reusing the stale card.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Protocol

from omnigent.harnesses.antigravity_native.rpc import (
    AntigravityRpcError,
    handle_user_interaction,
)
from omnigent.harnesses.antigravity_native.steps import PendingInteraction, pending_interaction
from omnigent.server.routes._antigravity_elicitation import (
    to_elicitation_params,
    to_interaction_payload,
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

# How long agy may take to end the step it was answered; 1.6.1 and 1.6.5 took under 0.1 s.
_ANSWER_TAKEN_WAIT_S = 3.0
_ANSWER_TAKEN_POLL_S = 0.1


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
            "agy step %d state unreadable: %r",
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


async def _still_waiting_after_answer(
    get_steps: GetSteps, interaction: PendingInteraction
) -> bool | None:
    """:func:`_step_still_waiting` once agy had time to act on the answer it was sent."""
    give_up = time.monotonic() + _ANSWER_TAKEN_WAIT_S
    while True:
        waits = await _step_still_waiting(get_steps, interaction)
        if waits is False or time.monotonic() >= give_up:
            return waits
        await asyncio.sleep(_ANSWER_TAKEN_POLL_S)


def _requested_text(interaction: PendingInteraction) -> str:
    """The command or question the person answered, ``""`` when agy does not say."""
    if interaction["kind"] == "permission":
        asked = interaction["spec"].get("resource")
        key = "target"
    else:
        questions = interaction["spec"].get("questions")
        asked = questions[0] if isinstance(questions, list) and questions else None
        key = "question"
    text = asked.get(key) if isinstance(asked, dict) else None
    return text if isinstance(text, str) else ""


# How much of a command or question an error in the chat quotes.
_QUOTED_REQUEST_CHARS = 200


def _undelivered_message(
    interaction: PendingInteraction, *, waits: bool | None, sent: bool
) -> str:
    """
    What the chat says about an answer that is not known to have reached agy.

    :param waits: Whether agy still waits for it, or ``None`` when that is unknown.
    :param sent: Whether agy may have received it.
    """
    asked = " ".join(_requested_text(interaction).split()) or "a permission"
    if len(asked) > _QUOTED_REQUEST_CHARS:
        asked = f"{asked[:_QUOTED_REQUEST_CHARS]}…"
    if waits:
        state = "agy still waits for it: answer it in the Terminal."
    elif waits is None:
        state = "Omnigent could not check whether agy still waits for it: look in the Terminal."
    elif sent:
        state = "agy no longer waits for it: look in the Terminal for what it did."
    else:
        state = "agy no longer waits for it: it was answered elsewhere or timed out."
    outcome = "may not have reached" if sent and not waits else "did not reach"
    return f"Your answer to this request {outcome} agy: {asked}\n\n{state}"


async def bridge_interaction(
    cascade_id: str,
    pending: PendingInteraction,
    *,
    port: int,
    get_steps: GetSteps,
    request_elicitation: RequestElicitation,
    deliver: Deliver = _deliver_via_rpc,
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
    :param report_undelivered: Tells the person that their answer did not reach agy. Not
        called for a missing verdict, nor when agy took the answer over RPC.
    :param max_retries: Upper bound on detect→deliver iterations.
    :returns: None. Never raises on the expected timeout/cancel/RPC-error paths —
        all are logged and end the loop so the long-lived caller stays alive.
    """

    async def _undelivered(
        interaction: PendingInteraction, waits: bool | None, *, sent: bool = False
    ) -> None:
        if report_undelivered is not None:
            await report_undelivered(_undelivered_message(interaction, waits=waits, sent=sent))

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

        payload = to_interaction_payload(fresh["kind"], result, fresh["spec"])
        try:
            await deliver(
                port,
                cascade_id,
                trajectory_id=fresh["trajectory_id"],
                step_index=fresh["step_index"],
                payload=payload,
            )
            waits = await _still_waiting_after_answer(get_steps, fresh)
            if waits is not False:
                _logger.warning(
                    "agy took the answer over RPC but its step has not ended "
                    "(cascade=%s, kind=%s, step=%d, waits=%s)",
                    cascade_id,
                    fresh["kind"],
                    fresh["step_index"],
                    waits,
                )
                await _undelivered(fresh, waits, sent=True)
            return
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
                # The reply may have got lost after agy acted on the answer.
                waits = await _step_still_waiting(get_steps, fresh)
                await _undelivered(fresh, waits, sent=True)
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
