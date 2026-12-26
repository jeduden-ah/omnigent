"""The server's side of agy's model, effort and permission-mode switches.

* The permission-mode forward must outlast the runner's own budget, or the
  server gives up and records the old mode while agy switches anyway.
* A refused switch was not applied: the stored value is rolled back, and a mode
  cycle refused part-way stores the mode agy actually settled in.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from omnigent.factory.role_launch import ROLE_PERMISSION_MODE_LABEL_KEY
from omnigent.harness_plugins import ANTIGRAVITY_NATIVE_CODING_AGENT
from omnigent.server.routes._sessions.helpers import (
    _TUI_INJECT_FORWARD_TIMEOUT_S,
    _RunnerForwardResult,
)
from omnigent.server.routes.sessions import routes_core
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests.server.helpers import create_test_agent

pytestmark = pytest.mark.asyncio

_PERMISSION_LABEL = "omnigent.claude_native.permission_mode"
_REVISION_LABEL = "omnigent.claude_native.permission_mode_revision"


@pytest.fixture(autouse=True)
def _runner_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    """The session has a live runner; without one the server only stores the change."""

    async def _resolvable(*_args: object, **_kwargs: object) -> bool:
        return True

    monkeypatch.setattr(routes_core, "_session_change_runner_resolvable", _resolvable)


async def _agy_session(client: httpx.AsyncClient, **fields: Any) -> str:
    agent = await create_test_agent(client)
    response = await client.post(
        "/v1/sessions",
        json={
            "agent_id": agent["id"],
            "labels": {"omnigent.wrapper": ANTIGRAVITY_NATIVE_CODING_AGENT.wrapper_label},
            **fields,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


class _Forward:
    """Stands in for the runner: records each forward and answers with *reply*."""

    def __init__(self, status: int, body: dict[str, Any] | None = None) -> None:
        self.status = status
        self.body = body
        self.calls: list[tuple[dict[str, Any], float | None]] = []

    async def __call__(
        self, session_id: str, router: object, event: dict[str, Any], **kwargs: Any
    ) -> _RunnerForwardResult:
        del session_id, router
        self.calls.append((event, kwargs.get("timeout_s")))
        return _RunnerForwardResult(
            status_code=self.status, body=json.dumps(self.body) if self.body else ""
        )


def test_the_runner_finishes_a_permission_switch_inside_the_servers_budget() -> None:
    """Two readiness waits plus a full Shift+Tab cycle fit, with room to spare."""
    from omnigent.harnesses.antigravity_native import bridge
    from omnigent.runner import native_controls

    runner_worst_case = (
        2 * native_controls._AGY_CONTROL_READY_TIMEOUT_S
        + bridge._AGY_PERMISSION_CYCLE_MAX_PRESSES * bridge._AGY_PERMISSION_SETTLE_S
        + bridge._TMUX_TYPE_SETTLE_S
    )
    assert runner_worst_case + 5.0 <= _TUI_INJECT_FORWARD_TIMEOUT_S


async def test_an_agy_permission_switch_is_forwarded_with_the_tui_budget(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same budget as agy's model and effort forwards, not the 5s default."""
    session_id = await _agy_session(client)
    forward = _Forward(200, {"permission_mode": "plan"})
    monkeypatch.setattr(routes_core, "_forward_session_change_to_runner", forward)

    response = await client.patch(f"/v1/sessions/{session_id}", json={"permission_mode": "plan"})

    assert response.status_code == 200, response.text
    sent = [
        timeout for event, timeout in forward.calls if event["type"] == "permission_mode_change"
    ]
    assert sent == [_TUI_INJECT_FORWARD_TIMEOUT_S]


async def test_a_mode_cycle_refused_midway_stores_where_agy_settled(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The switch fails, but the label shows the mode agy is really in."""
    session_id = await _agy_session(client)
    forward = _Forward(
        503,
        {
            "error": "antigravity_native_permission_mode_failed",
            "detail": "agy is waiting for a tool approval: a menu opened",
            "permission_mode": "accept-edits",
        },
    )
    monkeypatch.setattr(routes_core, "_forward_session_change_to_runner", forward)

    response = await client.patch(f"/v1/sessions/{session_id}", json={"permission_mode": "plan"})

    assert response.status_code >= 400
    labels = (await client.get(f"/v1/sessions/{session_id}")).json()["labels"]
    assert labels.get(_PERMISSION_LABEL) == "accept-edits"


_REFUSAL = {
    "detail": "agy is waiting for a tool approval: a menu is open in its terminal",
    "rollback_on_refusal": True,
    "waiting_on_person": True,
}


async def test_a_refused_agy_effort_is_rolled_back(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await _agy_session(client, reasoning_effort="low")
    forward = _Forward(503, {"error": "antigravity_native_effort_failed", **_REFUSAL})
    monkeypatch.setattr(routes_core, "_forward_session_change_to_runner", forward)

    response = await client.patch(f"/v1/sessions/{session_id}", json={"reasoning_effort": "high"})

    assert response.status_code >= 400
    assert [event["type"] for event, _ in forward.calls] == ["effort_change"]
    snapshot = (await client.get(f"/v1/sessions/{session_id}")).json()
    assert snapshot["reasoning_effort"] == "low"


async def test_a_refused_agy_model_is_rolled_back(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await _agy_session(client, model_override="gemini-3.1-pro")
    forward = _Forward(503, {"error": "antigravity_native_model_failed", **_REFUSAL})
    monkeypatch.setattr(routes_core, "_forward_session_change_to_runner", forward)

    response = await client.patch(
        f"/v1/sessions/{session_id}", json={"model_override": "gemini-4-neon"}
    )

    assert response.status_code >= 400
    snapshot = (await client.get(f"/v1/sessions/{session_id}")).json()
    assert snapshot["model_override"] == "gemini-3.1-pro"


async def test_a_refused_effort_in_a_combined_change_rolls_back_the_model_too(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The model part was never forwarded, so it must not stay stored either."""
    session_id = await _agy_session(
        client, model_override="gemini-3.1-pro", reasoning_effort="low"
    )
    forward = _Forward(503, {"error": "antigravity_native_effort_failed", **_REFUSAL})
    monkeypatch.setattr(routes_core, "_forward_session_change_to_runner", forward)

    response = await client.patch(
        f"/v1/sessions/{session_id}",
        json={"model_override": "gemini-4-neon", "reasoning_effort": "high"},
    )

    assert response.status_code >= 400
    assert "model_change" not in [event["type"] for event, _ in forward.calls]
    snapshot = (await client.get(f"/v1/sessions/{session_id}")).json()
    assert snapshot["model_override"] == "gemini-3.1-pro"
    assert snapshot["reasoning_effort"] == "low"


async def test_a_settled_mode_is_pinned_into_the_launch_args(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A relaunch reopens agy in the mode the label names, as on a confirmed switch."""
    from omnigent.server.routes._sessions.helpers import _pin_antigravity_permission_launch_args

    session_id = await _agy_session(client)
    forward = _Forward(
        503,
        {
            "error": "antigravity_native_permission_mode_failed",
            "detail": "agy is waiting for a tool approval: a menu opened",
            "permission_mode": "accept-edits",
        },
    )
    monkeypatch.setattr(routes_core, "_forward_session_change_to_runner", forward)

    await client.patch(f"/v1/sessions/{session_id}", json={"permission_mode": "plan"})

    snapshot = (await client.get(f"/v1/sessions/{session_id}")).json()
    assert snapshot["labels"].get(_PERMISSION_LABEL) == "accept-edits"
    assert snapshot["terminal_launch_args"] == _pin_antigravity_permission_launch_args(
        [], "accept-edits"
    )


@pytest.mark.parametrize("sub_agent", [False, True])
@pytest.mark.parametrize("refused", [False, True])
async def test_a_role_records_the_mode_agy_is_in_even_when_the_switch_is_refused(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    refused: bool,
    sub_agent: bool,
) -> None:
    """The role label follows the permission label, but only on the role's own session."""
    session_id = await _agy_session(client)
    store = SqlAlchemyConversationStore(db_uri)
    if sub_agent:
        parent = store.create_conversation()
        session_id = store.create_conversation(
            parent_conversation_id=parent.id,
            agent_id=store.get_conversation(session_id).agent_id,
            labels={"omnigent.wrapper": ANTIGRAVITY_NATIVE_CODING_AGENT.wrapper_label},
        ).id
    store.set_labels(
        session_id,
        {
            PROJECT_IDENTITY_LABEL_KEY: "a" * 32,
            ROLE_PERMISSION_MODE_LABEL_KEY: "default",
            _REVISION_LABEL: "before",
        },
    )
    settled = {"permission_mode": "accept-edits"}
    forward = _Forward(503, {"detail": "a menu opened", **settled}) if refused else None
    monkeypatch.setattr(
        routes_core, "_forward_session_change_to_runner", forward or _Forward(200, settled)
    )

    response = await client.patch(
        f"/v1/sessions/{session_id}", json={"permission_mode": "accept-edits"}
    )

    assert (response.status_code >= 400) is refused, response.text
    labels = store.get_conversation(session_id).labels
    assert labels[_PERMISSION_LABEL] == "accept-edits"
    assert labels[ROLE_PERMISSION_MODE_LABEL_KEY] == ("default" if sub_agent else "accept-edits")
    assert labels[_REVISION_LABEL] != "before"
