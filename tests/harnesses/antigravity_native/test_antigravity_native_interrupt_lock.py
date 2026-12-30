"""A key that waited for the interrupt lock is judged by a screen read after the wait.

A Stop holds that lock while it cancels agy's turn, for up to half a minute. Whatever opened
meanwhile would take the waiting key as its answer.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest
from filelock import FileLock, Timeout

from omnigent.harnesses.antigravity_native import bridge
from tests.harnesses.antigravity_native import test_antigravity_native_keys as keys
from tests.harnesses.antigravity_native import test_antigravity_native_resize_gap as resize


class _Agy(resize._ResizedAgy):
    """agy beside someone who holds the interrupt lock when one of its keys is due."""

    def __init__(self) -> None:
        super().__init__()
        self.knows_steer = True
        self.typed = 0
        self.held_at: set[int] = set()  # which of Omnigent's keys find the lock held
        self.while_held: Callable[[], object] = lambda: None

    def run(self, argv: list[str], **kwargs: object) -> SimpleNamespace:
        self.typed += argv[3] in {"paste-buffer", "send-keys"}
        return super().run(argv, **kwargs)

    def press(self, key: str) -> None:
        if key == bridge._AGY_STEER_KEY and not self.knows_steer:
            self.keys.append(key)
        else:
            super().press(key)

    def lock(self, _bridge_dir: Path, **_kwargs: object) -> _Lock:
        return _Lock(self)


class _Lock:
    def __init__(self, agy: _Agy) -> None:
        self.agy = agy

    def acquire(self, timeout: float | None = None) -> None:
        agy = self.agy
        if agy.typed + 1 not in agy.held_at:
            return
        if timeout == 0:
            raise Timeout("interrupt.lock")
        agy.held_at.discard(agy.typed + 1)
        agy.clock.now += 10.0
        agy.while_held()

    def release(self) -> None:
        pass


@pytest.fixture
def agy(monkeypatch: pytest.MonkeyPatch) -> _Agy:
    fake = _Agy()
    fake.clock = resize._Clock()
    monkeypatch.setattr("subprocess.run", fake.run)
    monkeypatch.setattr(bridge, "time", fake.clock)
    monkeypatch.setattr(bridge, "_REDRAWN_AFTER", {})
    monkeypatch.setattr(bridge, "agy_interrupt_lock", fake.lock)
    return fake


@pytest.fixture
def bridge_dir(tmp_path: Path) -> Path:
    bridge.write_tmux_target(tmp_path, socket_path=Path("/tmp/tmux.sock"), tmux_target="main")
    return tmp_path


_EVERY_KEY = pytest.mark.parametrize(
    ("key", "state"),
    [
        pytest.param(1, {}, id="paste"),
        pytest.param(1, {"running": True}, id="paste-during-a-turn"),
        pytest.param(2, {}, id="enter"),
        pytest.param(2, {"running": True}, id="steer"),
        pytest.param(3, {"running": True, "knows_steer": False}, id="enter-after-steer"),
        pytest.param(3, {"ignored_enters": 1}, id="enter-again"),
        pytest.param(4, {"ignored_enters": 2}, id="enter-a-third-time"),
    ],
)
_OPENS = {
    "menu": {"menu": True},
    "question": {"asks": resize._QUESTION},
    "trust": {"asks": resize._TRUST},
    "sub-agent": {"view": keys._SUB_AGENT_VIEW},
}


@_EVERY_KEY
@pytest.mark.parametrize("opens", _OPENS)
def test_no_key_reaches_what_opened_while_the_lock_was_held(
    agy: _Agy, bridge_dir: Path, key: int, state: dict[str, object], opens: str
) -> None:
    keys._set(agy, held_at={key}, **state)
    before: list[object] = []

    def _open() -> None:
        before.extend([list(agy.keys), agy.draft])
        keys._set(agy, **_OPENS[opens])

    agy.while_held = _open

    with pytest.raises(RuntimeError):
        keys._message(bridge_dir)

    assert [agy.keys, agy.draft] == before
    assert not agy.menu_answered and not agy.approved


@_EVERY_KEY
def test_a_message_that_waited_for_the_lock_arrives_once(
    agy: _Agy, bridge_dir: Path, key: int, state: dict[str, object]
) -> None:
    keys._set(agy, held_at={key}, **state)

    keys._message(bridge_dir)

    assert agy.held_at == set(), "no key found the lock held"
    assert agy.submitted == ["fix the tests"]
    assert agy.draft == ""


@_EVERY_KEY
def test_a_stop_while_the_lock_was_held_sends_no_key(
    agy: _Agy, bridge_dir: Path, key: int, state: dict[str, object]
) -> None:
    keys._set(agy, held_at={key}, **state)
    stop = threading.Event()
    before: list[object] = []

    def _stop() -> None:
        before.extend([list(agy.keys), agy.draft])
        stop.set()

    agy.while_held = _stop

    with pytest.raises(RuntimeError):
        bridge.inject_user_message_via_tui(
            bridge_dir, content="fix the tests", timeout_s=5.0, stop=stop
        )

    assert [agy.keys, agy.draft] == before


@pytest.mark.parametrize("running", [False, True], ids=["turn-started", "turn-ended"])
def test_the_submit_key_fits_the_turn_after_the_wait(
    agy: _Agy, bridge_dir: Path, running: bool
) -> None:
    """Enter would only queue the message behind a new turn, and Alt+M does nothing when idle."""
    keys._set(agy, running=running, held_at={2})
    agy.while_held = lambda: setattr(agy, "running", not running)

    keys._message(bridge_dir)

    assert agy.keys == ["Enter" if running else bridge._AGY_STEER_KEY]
    assert agy.submitted == ["fix the tests"]


def test_a_draft_typed_while_the_lock_was_held_is_not_pasted_into(
    agy: _Agy, bridge_dir: Path
) -> None:
    agy.held_at = {1}
    agy.while_held = lambda: setattr(agy, "draft", "half a thought")

    with pytest.raises(bridge.AgyExistingDraftError):
        keys._message(bridge_dir)

    assert agy.sent() == ([], [], "half a thought", 0)


@_EVERY_KEY
def test_a_lock_held_again_after_the_wait_is_waited_for_again(
    agy: _Agy, bridge_dir: Path, key: int, state: dict[str, object]
) -> None:
    keys._set(agy, held_at={key}, **state)
    held = [lambda: agy.held_at.add(key), lambda: setattr(agy, "menu", True)]
    agy.while_held = lambda: held.pop(0)()

    with pytest.raises(RuntimeError):
        keys._message(bridge_dir)

    assert held == []
    assert not agy.menu_answered


@pytest.mark.parametrize(
    ("state", "reads"),
    [
        ({}, 7),
        ({"running": True}, 7),
        ({"running": True, "knows_steer": False}, 17),
        ({"ignored_enters": 2}, 59),
    ],
    ids=["enter", "steer", "enter-after-steer", "enter-again"],
)
def test_a_free_lock_costs_no_extra_read(
    agy: _Agy, bridge_dir: Path, state: dict[str, object], reads: int
) -> None:
    """*reads* were counted before the screen was judged again after a wait."""
    keys._set(agy, hooked=True, options={"@omnigent_resized": "7 900"}, **state)

    keys._message(bridge_dir)

    assert agy.reads == reads


def test_a_real_lock_held_by_another_thread(
    agy: _Agy, bridge_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    held, release = threading.Event(), threading.Event()

    def _hold() -> None:
        with FileLock(str(bridge_dir / "interrupt.lock"), mode=0o600):
            held.set()
            assert release.wait(10)

    holder = threading.Thread(target=_hold)

    class _Tells(FileLock):
        """The real lock, which opens a menu once Omnigent waits for it."""

        def acquire(self, timeout: float | None = None, **kwargs: object) -> object:  # type: ignore[override]
            if held.is_set() and timeout != 0:
                agy.menu = True
                release.set()
            return super().acquire(timeout, **kwargs)  # type: ignore[arg-type]

    def _lock(bridge_dir: Path, *, timeout: float) -> FileLock:
        if agy.draft and not held.is_set():
            holder.start()
            assert held.wait(10)
        return _Tells(str(bridge_dir / "interrupt.lock"), mode=0o600, timeout=timeout)

    monkeypatch.setattr(bridge, "agy_interrupt_lock", _lock)

    with pytest.raises(RuntimeError):
        keys._message(bridge_dir)

    holder.join(10)
    assert agy.keys == []
    assert agy.menu
    assert agy.draft == "fix the tests"
