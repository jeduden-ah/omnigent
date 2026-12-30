"""Real hook/resolve transport with the production agy reader and interaction bridge."""

from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path

import httpx
import pytest

from omnigent.harnesses.antigravity_native.interactions import bridge_interaction
from omnigent.harnesses.antigravity_native.reader import _request_agy_elicitation
from omnigent.harnesses.antigravity_native.steps import pending_interaction
from omnigent.server.schemas import ElicitationRequestParams, ElicitationResult
from tests.server.helpers import create_test_session, start_session_stream_collector


@pytest.mark.parametrize(
    "persist, scope",
    [("session", "PERMISSION_SCOPE_CONVERSATION"), ("always", "PERMISSION_SCOPE_GLOBAL")],
)
@pytest.mark.parametrize("changed_command", [False, True])
async def test_permission_consent_through_reader_and_server(
    client: httpx.AsyncClient, persist: str, scope: str, changed_command: bool
) -> None:
    """An answer from the web UI reaches agy only for the step whose card was answered.

    agy asks again in a new step, so the first answer goes nowhere and that step's own card
    decides, also when the command is the same.
    """
    session = await create_test_session(client, "agy-consent-bridge")
    session_id = session["id"]
    step = json.loads(
        (
            Path(__file__).parents[2] / "fixtures/antigravity/steps/run_command_waiting.json"
        ).read_text()
    )
    retry = copy.deepcopy(step)
    retry["metadata"]["sourceTrajectoryStepInfo"]["stepIndex"] += 1
    if changed_command:
        retry["requestedInteraction"]["permission"]["resource"]["target"] = "pwd -P"
    delivered: list[dict[str, object]] = []

    async def get_steps() -> list[dict[str, object]]:
        now = "CORTEX_STEP_STATUS_DONE" if delivered else retry["status"]
        return [{**step, "status": "CORTEX_STEP_STATUS_ERROR"}, {**retry, "status": now}]

    async def request(eid: str, params: ElicitationRequestParams) -> ElicitationResult | None:
        return await _request_agy_elicitation(
            client, session_id, elicitation_id=eid, params=params
        )

    async def deliver(
        port: int,
        cascade_id: str,
        *,
        trajectory_id: str,
        step_index: int,
        payload: dict[str, object],
    ) -> None:
        delivered.append(payload)

    collector = await start_session_stream_collector(session_id)

    async def next_prompt() -> dict:
        async with asyncio.timeout(5):
            while True:
                event = await collector.next_event()
                if event["type"] == "response.elicitation_request":
                    return event

    async def answer_card(step_asking: dict[str, object], command: str) -> tuple[str, bool]:
        """Bridge one step, accept its card for good; return the card's id and the result."""
        interaction = pending_interaction(step_asking)
        assert interaction is not None
        task = asyncio.create_task(
            bridge_interaction(
                "test-cascade",
                interaction,
                port=1,
                get_steps=get_steps,
                request_elicitation=request,
                deliver=deliver,
                remembers_rules=True,
            )
        )
        try:
            prompt = await next_prompt()
            assert prompt["params"]["command"] == command
            assert prompt["params"]["always_allow_pattern"] == "pwd"
            response = await client.post(
                f"/v1/sessions/{session_id}/elicitations/{prompt['elicitation_id']}/resolve",
                json={"action": "accept", "_meta": {"persist": persist}},
            )
            assert response.status_code == 202, response.text
            return prompt["elicitation_id"], await asyncio.wait_for(task, timeout=5)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    try:
        first, _ = await answer_card(step, "pwd")
        assert delivered == []
        second, ask_again = await answer_card(retry, "pwd -P" if changed_command else "pwd")
        assert second != first
        assert not ask_again
        allowed = {"allow": True, "scope": scope, "persistGrants": {"allow": ["command(pwd)"]}}
        assert delivered == [{"permission": allowed}]
    finally:
        await collector.stop()
