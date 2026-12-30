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
(potentially slow), so the step may be gone by the time a verdict arrives. Consequences:

* A verdict goes only to the exact step it was given for, and only while that step still
  asks the same. A retry step is a new request, even with the same text: the reader's
  re-scan after each bridge gives it its own card. A verdict may carry a standing rule.
* ``HTTP 500 "input not registered for step N"`` means that agy did not take the answer.
  It is sent again for a moment while the step still waits.
* An answer that did not certainly arrive is reported in the chat, and a step that still
  waits is asked again under a new elicitation id (see :func:`bridge_interaction`).

Seam design (so the timeout logic is unit-testable without a live agy):

* ``get_steps`` — re-reads the trajectory steps (production wraps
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
menu themselves, and the RPC carries the always-allow choices too.

Known limit: early releases may end the step but leave their menu open. The chat does not say
so; the person closes that menu in the Terminal. Upstream still types into the menu for them
(#1200, #1207, #6653), so a merge conflicts here, in ``reader.py`` and in ``bridge.py``: keep
this side, without ``to_tui_selection_keys``, ``InjectTui`` and ``send_interaction_keys_via_tui``.

The deterministic elicitation id (:func:`agy_elicitation_id`) differs for every step, request
and repeated card, so none replays the verdict cached for an earlier one.
"""

from __future__ import annotations

import asyncio
import enum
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
from omnigent.harnesses.antigravity_native.steps import (
    PendingInteraction,
    is_step,
    is_waiting,
    pending_interaction,
)
from omnigent.server.routes._antigravity_elicitation import (
    SUGGESTED_RULE,
    to_elicitation_params,
    to_interaction_payload,
)
from omnigent.server.schemas import ElicitationRequestParams, ElicitationResult

_logger = logging.getLogger(__name__)

# Length of the hex digest slice used in the deterministic elicitation id.
# Mirrors ``codex_native_elicitation._CODEX_ELICITATION_ID_DIGEST_LENGTH`` so the
# two harnesses produce ids of the same shape/cardinality.
_AGY_ELICITATION_ID_DIGEST_LENGTH = 32

# Substring agy returns (inside an HTTP 500 body) when it did not take the answer for a step:
# a missing ``trajectoryId`` or a step that is over. Matched case-INSENSITIVELY, since it
# alone tells such a refusal from a call that agy may have acted on.
_INPUT_NOT_REGISTERED = "input not registered"


# A re-reader of the trajectory steps (production wraps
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


# Tells the person in the chat that their answer did not arrive: elicitation id, message.
# Must not wait for the server: the next card and a stopping reader wait for it.
ReportUndelivered = Callable[[str, str], Awaitable[None]]

# How long agy may take to end the step it was answered, and how long a refused answer is
# sent again or a step that cannot be read is read again; 1.6.1 and 1.6.5 took under 0.1 s.
_ANSWER_TAKEN_WAIT_S = 3.0
_ANSWER_TAKEN_POLL_S = 0.1


def agy_elicitation_id(cascade_id: str, pending: PendingInteraction) -> str:
    """
    Build the Omnigent elicitation id for one agy WAITING interaction.

    Deterministic over the step, what it asks and how often it was asked again, since the
    server replays the verdict it has for an id: a timeout-retry step, another request in
    the same step and a repeated card each get their OWN id and verdict, also after the
    reader restarts. Mirrors
    :func:`omnigent.harnesses.codex_native.elicitation.codex_elicitation_id`.

    :param cascade_id: agy cascade id (equal to the conversation id).
    :param pending: The WAITING interaction.
    :returns: Stable elicitation id beginning with ``"elicit_agy_"``.
    """
    identity = {"cascade_id": cascade_id, "attempt": 0, **pending}
    payload = json.dumps(identity, sort_keys=True, separators=(",", ":")).encode("utf-8")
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


class _Step(enum.Enum):
    """What agy does with the step a person answered."""

    OVER = "over"  # it no longer waits
    WAITS = "waits"  # it waits for the answered request
    ASKS_OTHER = "asks_other"  # it waits for a different request
    UNKNOWN = "unknown"


async def _read_step(get_steps: GetSteps, interaction: PendingInteraction) -> _Step:
    """Read what agy does with the step of *interaction*; ``UNKNOWN`` unless agy shows it."""
    try:
        for step in await get_steps():
            if not is_step(step, interaction["trajectory_id"], interaction["step_index"]):
                continue
            if not is_waiting(step):
                # A step without a status says nothing.
                return _Step.OVER if step.get("status") else _Step.UNKNOWN
            waiting = pending_interaction(step)
            if waiting is None:
                return _Step.UNKNOWN
            same = (waiting["kind"], waiting["spec"]) == (interaction["kind"], interaction["spec"])
            return _Step.WAITS if same else _Step.ASKS_OTHER
    except Exception as exc:
        _logger.warning("agy step %d state unreadable: %r", interaction["step_index"], exc)
    return _Step.UNKNOWN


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


_WHAT_NOW = {
    _Step.WAITS: "agy still waits for it, so Omnigent asks again.",
    _Step.ASKS_OTHER: "agy now waits for a different request, which Omnigent asks separately.",
    _Step.UNKNOWN: "Omnigent could not check whether agy still waits for it: "
    "look in the Terminal.",
}


def _undelivered_message(
    interaction: PendingInteraction, step: _Step, *, taken: bool | None
) -> str:
    """
    What the chat says about an answer that is not known to have reached agy.

    :param step: What agy does with the answered step now.
    :param taken: Whether agy took the answer, ``None`` when that is unknown.
    """
    asked = " ".join(_requested_text(interaction).split()) or "a permission"
    if len(asked) > _QUOTED_REQUEST_CHARS:
        asked = f"{asked[:_QUOTED_REQUEST_CHARS]}…"
    over = (
        "it was answered elsewhere or timed out. If agy asks again, so does Omnigent."
        if taken is False
        else "look in the Terminal for what it did."
    )
    state = _WHAT_NOW.get(step, f"agy no longer waits for it: {over}")
    lost = taken is False or (taken and step is _Step.WAITS)
    outcome = "did not reach" if lost else "may not have reached"
    return f"Your answer to this request {outcome} agy: {asked}\n\n{state}"


async def _send_answer(
    send: Callable[[], Awaitable[None]], read_step: Callable[[], Awaitable[_Step]]
) -> tuple[bool | None, _Step]:
    """
    Send one answer once agy is seen to wait for it, and see what agy does with the step.

    An answer agy refused is sent again while agy still waits. After a lost reply it is not,
    since agy may have acted on it.

    :returns: Whether agy took the call, ``None`` when that is unknown, and its step then.
    """
    give_up = time.monotonic() + _ANSWER_TAKEN_WAIT_S
    taken: bool | None = False
    while True:
        step = await read_step()
        if step in (_Step.OVER, _Step.ASKS_OTHER):
            return taken, step
        if step is _Step.WAITS and taken is False:
            try:
                await send()
                taken = True
            except Exception as exc:
                _logger.warning("agy interaction delivery failed: %r", exc)
                refused = (
                    isinstance(exc, AntigravityRpcError)
                    and _INPUT_NOT_REGISTERED in str(exc).lower()
                )
                taken = False if refused else None
            if taken is not False:
                give_up = time.monotonic() + _ANSWER_TAKEN_WAIT_S
                continue
        if time.monotonic() >= give_up:
            return taken, step
        await asyncio.sleep(_ANSWER_TAKEN_POLL_S)


def _without_rule(pending: PendingInteraction) -> PendingInteraction:
    """*pending* as agy asks it when it suggests no rule to remember."""
    spec = {key: value for key, value in pending["spec"].items() if key != SUGGESTED_RULE}
    return {**pending, "spec": spec}


async def bridge_interaction(
    cascade_id: str,
    pending: PendingInteraction,
    *,
    port: int,
    get_steps: GetSteps,
    request_elicitation: RequestElicitation,
    deliver: Deliver = _deliver_via_rpc,
    report_undelivered: ReportUndelivered | None = None,
    remembers_rules: bool = False,
) -> bool:
    """
    Surface an agy WAITING interaction, await the verdict, and deliver it.

    A ``None`` verdict (the human timed out or cancelled, or the hook was rejected) is not
    delivered: agy's own WAITING timeout reclaims the step. Any other verdict goes to the
    step it was given for while that still asks the same, and to nothing else. It arrived
    when agy took the call and the step is over; in every other case
    *report_undelivered* is called once.

    :param cascade_id: agy cascade id (equal to the conversation id).
    :param pending: The :class:`PendingInteraction` detected by the read driver.
    :param port: Validated agy connect-RPC port.
    :param get_steps: Re-reads the trajectory steps (production wraps
        :func:`omnigent.harnesses.antigravity_native.rpc.get_trajectory_steps`).
    :param request_elicitation: Publishes the elicitation under a deterministic
        id and long-poll-awaits the verdict; ``None`` on timeout/cancel.
    :param deliver: Delivers the built payload to agy; defaults to
        :func:`_deliver_via_rpc`, which offloads the blocking
        :func:`omnigent.harnesses.antigravity_native.rpc.handle_user_interaction` to a
        worker thread.
    :param report_undelivered: Tells the person that their answer did not reach agy.
    :param remembers_rules: Whether this agy is known to remember a rule sent over RPC.
        Without it the card offers to allow once only.
    :returns: Whether the step may still wait, so that it must be asked again.
    """
    shown = pending if remembers_rules else _without_rule(pending)
    eid = agy_elicitation_id(cascade_id, pending)
    result = await request_elicitation(eid, to_elicitation_params(dict(shown)))
    if result is None:
        _logger.info(
            "agy elicitation %s returned no verdict (human timeout/cancel, or "
            "hook rejection — see reader warnings); not delivering "
            "(cascade=%s, kind=%s, step=%d)",
            eid,
            cascade_id,
            pending["kind"],
            pending["step_index"],
        )
        return False

    async def _send() -> None:
        await deliver(
            port,
            cascade_id,
            trajectory_id=pending["trajectory_id"],
            step_index=pending["step_index"],
            payload=to_interaction_payload(shown["kind"], result, shown["spec"]),
        )

    async def _step() -> _Step:
        return await _read_step(get_steps, pending)

    try:
        taken, step = await _send_answer(_send, _step)
    except asyncio.CancelledError:
        # The reader stops, so nobody will learn what agy did.
        if report_undelivered is not None:
            message = _undelivered_message(pending, _Step.UNKNOWN, taken=None)
            await report_undelivered(eid, message)
        raise
    if taken and step is _Step.OVER:
        return False
    _logger.warning(
        "answer to agy elicitation %s not known to have arrived (cascade=%s, kind=%s, step=%d, "
        "taken=%s, now=%s)",
        eid,
        cascade_id,
        pending["kind"],
        pending["step_index"],
        taken,
        step.value,
    )
    if report_undelivered is not None:
        message = _undelivered_message(pending, step, taken=taken)
        await report_undelivered(eid, message)
    return step is not _Step.OVER
