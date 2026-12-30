"""Tests for the agy interaction bridge (detect → elicit → deliver).

These exercise :func:`omnigent.harnesses.antigravity_native.interactions.bridge_interaction`
with fakes for its three injectable seams (``get_steps``, ``request_elicitation``,
``deliver``), WITHOUT a live agy server. What happens to an answer that does not arrive, and
which card follows, is tested through the reader in ``test_antigravity_native_answer_target``.
"""

from __future__ import annotations

from typing import Any

import pytest

from omnigent.harnesses.antigravity_native import interactions
from omnigent.harnesses.antigravity_native.interactions import (
    agy_elicitation_id,
    bridge_interaction,
)
from omnigent.harnesses.antigravity_native.rpc import AntigravityRpcError
from omnigent.harnesses.antigravity_native.steps import PendingInteraction, pending_interaction
from omnigent.server.schemas import ElicitationRequestParams, ElicitationResult

_CASCADE = "test-cascade-id"
_TRAJ = "test-trajectory-id"


# ---------------------------------------------------------------------------
# Fixture / fake helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _short_wait_for_agy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Most fakes keep naming the answered step, which would be waited out each time."""
    monkeypatch.setattr(interactions, "_ANSWER_TAKEN_WAIT_S", 0.0)


def _question_step(
    *,
    step_index: int,
    status: str = "CORTEX_STEP_STATUS_WAITING",
    options: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """
    Build a WAITING ask_question step dict at a given trajectory index.

    Mirrors the live RPC shape consumed by
    :func:`omnigent.harnesses.antigravity_native.steps.pending_interaction`:
    ``status``, ``requestedInteraction.askQuestion``, and the
    ``metadata.sourceTrajectoryStepInfo`` ids.

    :param step_index: Trajectory ``stepIndex`` for this step.
    :param status: Step status; defaults to WAITING.
    :param options: Option id/text dicts; defaults to First=1, Second=2. A
        fallback gate can supply a different id/text map to prove the keys and
        the RPC payload stay bound to the same spec.
    :returns: A step dict suitable for ``pending_interaction``.
    """
    return {
        "type": "CORTEX_STEP_TYPE_ASK_QUESTION",
        "status": status,
        "requestedInteraction": {
            "askQuestion": {
                "questions": [
                    {
                        "question": "Pick one",
                        "options": options
                        or [
                            {"id": "1", "text": "First"},
                            {"id": "2", "text": "Second"},
                        ],
                    }
                ]
            }
        },
        "metadata": {
            "sourceTrajectoryStepInfo": {
                "trajectoryId": _TRAJ,
                "stepIndex": step_index,
                "cascadeId": _CASCADE,
            }
        },
    }


def _permission_step(*, step_index: int, persist_pattern: str | None = None) -> dict[str, Any]:
    """
    Build a WAITING command-permission step dict at a given trajectory index.

    :param step_index: Trajectory ``stepIndex`` for this step.
    :param persist_pattern: When set, the spec advertises agy's always-allow
        persist choice for this pattern.
    :returns: A step dict carrying ``requestedInteraction.permission``.
    """
    permission: dict[str, Any] = {
        "resource": {"action": "command", "target": "ls -la"},
        "actionDescription": "List files",
    }
    if persist_pattern is not None:
        permission["persistSuggestionType"] = "PERSIST_SUGGESTION_TYPE_SUGGESTED"
        permission["suggestedPersistPattern"] = persist_pattern
    return {
        "type": "CORTEX_STEP_TYPE_RUN_COMMAND",
        "status": "CORTEX_STEP_STATUS_WAITING",
        "requestedInteraction": {"permission": permission},
        "metadata": {
            "sourceTrajectoryStepInfo": {
                "trajectoryId": _TRAJ,
                "stepIndex": step_index,
                "cascadeId": _CASCADE,
            }
        },
    }


def _pending_question(*, step_index: int) -> PendingInteraction:
    """
    Build a captured ask_question :class:`PendingInteraction` at an index.

    :param step_index: The captured ``step_index`` (may be stale by delivery).
    :returns: A ``PendingInteraction`` of kind ``"ask_question"``.
    """
    pending = pending_interaction(_question_step(step_index=step_index))
    assert pending is not None
    return pending


def _pending_permission(
    *, step_index: int, persist_pattern: str | None = None
) -> PendingInteraction:
    """
    Build a captured permission :class:`PendingInteraction` at an index.

    :param step_index: The captured ``step_index``.
    :param persist_pattern: When set, the captured spec advertises agy's
        always-allow persist choice for this pattern.
    :returns: A ``PendingInteraction`` of kind ``"permission"``.
    """
    pending = pending_interaction(
        _permission_step(step_index=step_index, persist_pattern=persist_pattern)
    )
    assert pending is not None
    return pending


class _DeliverRecorder:
    """
    Records every ``deliver`` call and optionally raises a scripted error.

    Used in place of :func:`handle_user_interaction` so a test can assert the
    exact ``trajectory_id`` / ``step_index`` / ``payload`` each call received and
    drive the timeout branch by raising on the first call.
    """

    def __init__(self, *, errors: list[Exception | None] | None = None) -> None:
        """
        :param errors: Per-call outcomes; entry ``i`` (when not ``None``) is
            raised on call ``i``. ``None`` (or a short list) means success.
        """
        self.calls: list[dict[str, Any]] = []
        self._errors = errors or []

    async def __call__(
        self,
        port: int,
        cascade_id: str,
        *,
        trajectory_id: str,
        step_index: int,
        payload: dict[str, object],
    ) -> None:
        """Record one delivery, raising the scripted error for this call index."""
        idx = len(self.calls)
        self.calls.append(
            {
                "port": port,
                "cascade_id": cascade_id,
                "trajectory_id": trajectory_id,
                "step_index": step_index,
                "payload": payload,
            }
        )
        if idx < len(self._errors):
            err = self._errors[idx]
            if err is not None:
                raise err


def _steps_returner(*frames: list[dict[str, Any]]) -> Any:
    """
    Build a ``get_steps`` fake that returns successive snapshots per call.

    The last frame is repeated for any further calls so a re-read never runs off
    the end.

    :param frames: One steps-list per expected ``get_steps`` call.
    :returns: An async callable matching the ``get_steps`` seam.
    """
    state = {"i": 0}

    async def _get_steps() -> list[dict[str, Any]]:
        i = min(state["i"], len(frames) - 1)
        state["i"] += 1
        return list(frames[i])

    return _get_steps


def _elicitation_returner(
    *results: ElicitationResult | None,
) -> tuple[Any, list[tuple[str, ElicitationRequestParams]]]:
    """
    Build a ``request_elicitation`` fake plus a log of its calls.

    :param results: One result per expected ``request_elicitation`` call; the
        last is repeated for any further calls.
    :returns: ``(callable, calls)`` where ``calls`` accumulates
        ``(elicitation_id, params)`` tuples in call order.
    """
    calls: list[tuple[str, ElicitationRequestParams]] = []
    state = {"i": 0}

    async def _request(eid: str, params: ElicitationRequestParams) -> ElicitationResult | None:
        i = min(state["i"], len(results) - 1)
        state["i"] += 1
        calls.append((eid, params))
        return results[i]

    return _request, calls


# ---------------------------------------------------------------------------
# (a) happy path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_happy_path_delivers_selected_option_to_fresh_step() -> None:
    """Question resolved with option "2" → one delivery with that step's ids."""
    pending = _pending_question(step_index=3)
    waiting = _question_step(step_index=3)
    request, elicit_calls = _elicitation_returner(
        ElicitationResult(action="accept", content={"0": "Second"})
    )
    deliver = _DeliverRecorder()

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=_steps_returner([waiting]),
        request_elicitation=request,
        deliver=deliver,
    )

    assert len(deliver.calls) == 1
    call = deliver.calls[0]
    assert call["cascade_id"] == _CASCADE
    assert call["trajectory_id"] == _TRAJ
    assert call["step_index"] == 3
    ask = call["payload"]["askQuestion"]
    assert ask["responses"][0]["selectedOptionIds"] == ["2"]
    # The elicitation was published under the deterministic id for these ids.
    assert len(elicit_calls) == 1
    assert elicit_calls[0][0] == agy_elicitation_id(_CASCADE, pending)


# ---------------------------------------------------------------------------
# (b) permission accept
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_permission_accept_delivers_allow_true() -> None:
    """Permission accepted → deliver payload ``{"permission": {"allow": True}}``."""
    pending = _pending_permission(step_index=2)
    waiting = _permission_step(step_index=2)
    request, _ = _elicitation_returner(ElicitationResult(action="accept", content=None))
    deliver = _DeliverRecorder()

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=_steps_returner([waiting]),
        request_elicitation=request,
        deliver=deliver,
    )

    assert len(deliver.calls) == 1
    assert deliver.calls[0]["payload"] == {"permission": {"allow": True}}
    assert deliver.calls[0]["step_index"] == 2


@pytest.mark.asyncio
async def test_permission_reject_delivers_allow_false() -> None:
    """Permission rejected → deliver ``allow: False``."""
    pending = _pending_permission(step_index=2)
    waiting = _permission_step(step_index=2)
    request, _ = _elicitation_returner(ElicitationResult(action="decline", content=None))
    deliver = _DeliverRecorder()

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=_steps_returner([waiting]),
        request_elicitation=request,
        deliver=deliver,
    )

    assert deliver.calls[0]["payload"] == {"permission": {"allow": False}}


@pytest.mark.asyncio
async def test_changed_prompt_reusing_step_ids_does_not_deliver() -> None:
    """A changed prompt cannot inherit the verdict cached under the same ids."""
    pending = _pending_permission(step_index=2, persist_pattern="ls")
    changed = _permission_step(step_index=2, persist_pattern="rm")
    request, calls = _elicitation_returner(ElicitationResult(action="accept"))
    deliver = _DeliverRecorder()

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=_steps_returner([changed]),
        request_elicitation=request,
        deliver=deliver,
    )

    assert len(calls) == 1
    assert deliver.calls == []


# ---------------------------------------------------------------------------
# (c) only the answered step
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delivery_pins_to_captured_step_over_distinct_higher_gate() -> None:
    """Captured step STILL WAITING + a DISTINCT higher-index same-kind WAITING gate
    in the snapshot → deliver to the CAPTURED step, never the higher one.

    Guards the mis-delivery the #1472 review flagged: verdict-A must not land on gate-B
    if agy ever exposes two same-kind gates at once.
    """
    pending = _pending_question(step_index=5)  # the gate we surfaced
    captured = _question_step(step_index=5)  # still WAITING at verdict time
    distinct = _question_step(step_index=6)  # a DIFFERENT same-kind gate, higher index
    request, _ = _elicitation_returner(ElicitationResult(action="accept", content={"0": "First"}))
    deliver = _DeliverRecorder()

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=_steps_returner([captured, distinct]),
        request_elicitation=request,
        deliver=deliver,
    )

    assert len(deliver.calls) == 1
    assert deliver.calls[0]["step_index"] == 5  # pinned to captured, NOT the higher 6


# ---------------------------------------------------------------------------
# (d) elicitation returns None (timeout / cancel)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_elicitation_none_does_not_deliver() -> None:
    """A None elicitation result (timeout/cancel) → no delivery, no crash."""
    pending = _pending_question(step_index=3)
    waiting = _question_step(step_index=3)
    request, _ = _elicitation_returner(None)
    deliver = _DeliverRecorder()

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=_steps_returner([waiting]),
        request_elicitation=request,
        deliver=deliver,
    )

    assert deliver.calls == []


# ---------------------------------------------------------------------------
# Nothing to deliver to + errors that are not a refusal
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_fresh_waiting_step_skips_delivery() -> None:
    """No WAITING step at delivery time (all timed out) → no delivery, no crash."""
    pending = _pending_question(step_index=3)
    done = _question_step(step_index=3, status="CORTEX_STEP_STATUS_DONE")
    request, _ = _elicitation_returner(ElicitationResult(action="accept", content={"0": "Second"}))
    deliver = _DeliverRecorder()

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=_steps_returner([done]),
        request_elicitation=request,
        deliver=deliver,
    )

    assert deliver.calls == []


@pytest.mark.asyncio
async def test_other_rpc_error_does_not_loop() -> None:
    """A non-'input not registered' RPC error stops the loop after one attempt."""
    pending = _pending_question(step_index=3)
    waiting = _question_step(step_index=3)
    request, _ = _elicitation_returner(ElicitationResult(action="accept", content={"0": "Second"}))
    deliver = _DeliverRecorder(errors=[AntigravityRpcError("trajectory not found")])

    await bridge_interaction(
        _CASCADE,
        pending,
        port=52548,
        get_steps=_steps_returner([waiting]),
        request_elicitation=request,
        deliver=deliver,
    )

    assert len(deliver.calls) == 1  # tried once, did not retry on an unrelated error


# ---------------------------------------------------------------------------
# Deterministic id
# ---------------------------------------------------------------------------


def test_elicitation_id_names_the_step_its_request_and_its_repeat() -> None:
    """The server replays the verdict it has for an id, so nothing else may share one."""
    pending = _pending_permission(step_index=3)
    others = [
        _pending_permission(step_index=4),
        _pending_permission(step_index=3, persist_pattern="ls"),
        _pending_question(step_index=3),
        PendingInteraction(**{**pending, "attempt": 1}),
        PendingInteraction(**{**pending, "attempt": 2}),
    ]
    eid = agy_elicitation_id(_CASCADE, pending)
    assert eid.startswith("elicit_agy_")
    assert eid == agy_elicitation_id(_CASCADE, _pending_permission(step_index=3))
    assert eid == agy_elicitation_id(_CASCADE, PendingInteraction(**{**pending, "attempt": 0}))
    assert len({eid, *(agy_elicitation_id(_CASCADE, other) for other in others)}) == 6
