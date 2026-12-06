"""agy model and effort switches answer a clear 503, never a bare 500.

Production (agy 1.5.25): a ``NameError`` inside the bridge escaped the handler,
which caught only ``RuntimeError``/``ValueError``, and the runner tunnel turned it
into an opaque 500 ("the runner returned status 500").
"""

from __future__ import annotations

import inspect
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

import omnigent.harnesses.antigravity_native.bridge as agy_bridge
from omnigent.runner.native_controls import NativeControls, build_native_controls


def _controls() -> NativeControls:
    """Build the handlers with inert collaborators; only server_client is consulted."""
    kwargs: dict[str, Any] = {
        name: MagicMock(name=name) for name in inspect.signature(build_native_controls).parameters
    }
    server = MagicMock(name="server_client")
    # The bridge-id lookup falls back to the session id on anything but a 200.
    server.get = AsyncMock(return_value=SimpleNamespace(status_code=404))
    kwargs["server_client"] = server
    return build_native_controls(**kwargs)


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
