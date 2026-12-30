"""After a terminal resize agy shows its footer without its input box for a moment.

Measured on agy 1.6.1 and 1.6.5: every resize hides the box, or an open menu, for up to
0.19 s, idle or running. While a panel is dragged this repeats about every 0.25 s.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest

from omnigent.harnesses.antigravity_native import bridge
from tests.harnesses.antigravity_native import test_antigravity_native_keys as keys

_GAP_S = 0.19
_REDRAW_EVERY_S = 0.25
_CUT_AT = 45
_QUESTION = (
    f"{keys._RULE}\nQuestion 1/1: Which colour do you like?\n\n> 1. Red\n  2. Green\n\n"
    "  ↑/↓ Navigate · enter Select · esc Skip\nesc to cancel      Gemini 3.1 Pro · low"
)
_TRUST = "Do you trust the contents of this project?\n> Yes, I trust this folder\n  No, exit\n"


class _Clock(keys._Clock):
    """Time that passes while the bridge sleeps, waits for a stop, or reads the screen."""

    def stop_event(self, at: float) -> threading.Event:
        """An event that is set once the clock reaches *at*."""
        clock = self

        class _Stop(threading.Event):
            def is_set(self) -> bool:
                return clock.now >= at

            def wait(self, timeout: float | None = None) -> bool:
                clock.sleep(max(0.0, at - clock.now) if timeout is None else timeout)
                return self.is_set()

        return _Stop()


class _ResizedAgy(keys._FakeAgy):
    """agy whose screen loses everything but its footer while it redraws."""

    clock: _Clock

    def __init__(self) -> None:
        super().__init__()
        self.asks = ""  # a question that has the box's place
        self.reads = 0
        self.read_s = 0.005
        self.gap_from_read = 0  # the read that finds the first gap frame, 0 for none
        self.gap_s = _GAP_S
        self.gaps = 1
        self.frame: Callable[[str, float], str] = _footer_only
        self.gap_started: float | None = None
        self.after_gap: Callable[[], None] = lambda: None

    def screen(self) -> str:
        if self.asks:
            return self.asks
        *rows, footer = super().screen().splitlines()
        if footer.endswith("tab Complete"):  # the picker keeps agy's status row under it
            rows, footer = [*rows, footer], "        Gemini 3.1 Pro · low"
        # Real panes are wide: the mode is at the right end, past where a narrower one cuts.
        return "\n".join([*rows, footer.replace(" " * 8, " " * _CUT_AT)])

    def press(self, key: str) -> None:
        if self.asks and key in {"Enter", "Escape"}:
            self.asks = ""
            self.keys.append(key)
        else:
            super().press(key)

    def _into_gap(self) -> float | None:
        """Seconds since the gap on screen began, or ``None`` outside one."""
        if not self.gap_from_read or self.reads < self.gap_from_read:
            return None
        if self.gap_started is None:
            self.gap_started = self.clock.now
        gap, into = divmod(self.clock.now - self.gap_started, max(_REDRAW_EVERY_S, self.gap_s))
        return into if gap < self.gaps and into < self.gap_s else None

    def run(self, argv: list[str], **kwargs: object) -> SimpleNamespace:
        if argv[3] != "capture-pane":
            return super().run(argv, **kwargs)
        self.reads += 1
        assert self.reads < 5000, "the bridge reads agy's screen without end"
        into = self._into_gap()
        if self.gap_started is not None and into is None:
            after, self.after_gap = self.after_gap, lambda: None
            after()
        self.clock.now += self.read_s
        screen = self.screen() if into is None else self.frame(self.screen(), into)
        return SimpleNamespace(returncode=0, stdout=screen, stderr="")

    def sent(self) -> tuple[list[str], list[str], str, int]:
        """Everything that reached agy."""
        return self.submitted, self.keys, self.draft, self.mode


def _footer_only(screen: str, _into: float) -> str:
    return "\n" * 20 + screen.splitlines()[-1]


def _end_of_a_wrapped_footer(screen: str, _into: float) -> str:
    """The old footer in a narrower pane; only what wrapped onto the next row is left."""
    return "\n" * 20 + screen.splitlines()[-1][-5:]


def _blank(_screen: str, _into: float) -> str:
    return "\n" * 20


def _cut_then_footer_only(screen: str, into: float) -> str:
    """The old screen cut at a narrower pane's edge, box and all but the mode, then the gap."""
    if into < 0.03:
        return "\n".join(row[:_CUT_AT] for row in screen.splitlines())
    return _footer_only(screen, into)


def _status_row_wrapped(screen: str, _into: float) -> str:
    """The whole old screen in a narrower pane, its status row wrapped onto a second one."""
    *rows, footer = screen.splitlines()
    return "\n".join([*rows, footer[:-5], footer[-5:]])


def _torn(screen: str, _into: float) -> str:
    """The old screen in a narrower pane, its rules wrapped and agy's spinner over the ``>``.

    Captured from agy 1.6.1 and 1.6.5 during a turn. The last sent message is then the only
    prompt row between two rules.
    """
    rows = []
    for row in screen.splitlines():
        rows += [row, row[:12]] if row == keys._RULE else [row.replace("> ", "⢿ ", 1)]
    sent = f"{keys._RULE}\n> an earlier message\n\n  Working on it\n⡿ Generating..."
    return "\n".join([sent, *rows])


@pytest.fixture
def agy(monkeypatch: pytest.MonkeyPatch) -> _ResizedAgy:
    return _start(monkeypatch)


def _start(monkeypatch: pytest.MonkeyPatch) -> _ResizedAgy:
    fake = _ResizedAgy()
    fake.clock = _Clock()
    monkeypatch.setattr("subprocess.run", fake.run)
    monkeypatch.setattr(bridge, "time", fake.clock)
    return fake


@pytest.fixture
def bridge_dir(tmp_path: Path) -> Path:
    bridge.write_tmux_target(tmp_path, socket_path=Path("/tmp/tmux.sock"), tmux_target="main")
    return tmp_path


def _reject(bridge_dir: Path) -> None:
    bridge.send_interaction_keys_via_tui(bridge_dir, "agy-permission:reject")


def _to_default(bridge_dir: Path) -> None:
    assert bridge.inject_permission_mode(bridge_dir, mode="default", timeout_s=5.0) == "default"


@pytest.mark.parametrize(
    "frame",
    [_footer_only, _end_of_a_wrapped_footer, _blank, _cut_then_footer_only, _status_row_wrapped],
    ids=keys._name,
)
@pytest.mark.parametrize(
    ("send", "state"),
    [
        pytest.param(keys._message, {}, id="message"),
        pytest.param(keys._message, {"running": True}, id="message-during-a-turn"),
        pytest.param(keys._model, {}, id="model"),
        pytest.param(keys._effort, {}, id="effort"),
        pytest.param(keys._mode, {}, id="mode"),
        pytest.param(_to_default, {"mode": 1}, id="mode-to-default"),
        pytest.param(keys._approve, {"menu": True}, id="approval"),
        pytest.param(_reject, {"menu": True}, id="reject"),
        pytest.param(keys._answer, {"asks": _QUESTION}, id="answer"),
        pytest.param(keys._skip, {"asks": _QUESTION}, id="skip"),
    ],
)
def test_a_gap_at_any_read_changes_nothing_that_is_sent(
    monkeypatch: pytest.MonkeyPatch,
    bridge_dir: Path,
    send: Callable[[Path], None],
    state: dict[str, object],
    frame: Callable[[str, float], str],
) -> None:
    """Whenever the resize comes, agy gets the same keys, once, as without one."""
    undisturbed = _start(monkeypatch)
    keys._set(undisturbed, **state)
    send(bridge_dir)
    assert undisturbed.submitted or undisturbed.keys

    wrong = {}
    for read in range(1, undisturbed.reads + 1):
        agy = _start(monkeypatch)
        keys._set(agy, gap_from_read=read, frame=frame, **state)
        try:
            send(bridge_dir)
        except (RuntimeError, AssertionError) as exc:
            wrong[read] = f"{type(exc).__name__}: {str(exc)[:90]}"
        else:
            if agy.sent() != undisturbed.sent():
                wrong[read] = f"sent {agy.sent()}"
    assert not wrong, f"of {undisturbed.reads} reads"


def test_a_draft_hidden_by_a_torn_screen_is_still_sent(
    monkeypatch: pytest.MonkeyPatch, bridge_dir: Path
) -> None:
    """A draft that a half-drawn screen does not show has not left agy's box."""
    undisturbed = _start(monkeypatch)
    undisturbed.running = True
    keys._message(bridge_dir)

    for read in range(1, undisturbed.reads + 1):
        agy = _start(monkeypatch)
        keys._set(agy, running=True, gap_from_read=read, frame=_torn)
        keys._message(bridge_dir)
        assert agy.sent() == undisturbed.sent(), f"torn at read {read}"


@pytest.mark.parametrize("read_s", [0.005, 0.02, 0.05])
@pytest.mark.parametrize(
    ("running", "first"), [(False, 1), (False, 2), (True, 2)], ids=["idle", "later", "running"]
)
def test_a_message_gets_in_between_the_gaps_of_a_dragged_panel(
    agy: _ResizedAgy, bridge_dir: Path, running: bool, first: int, read_s: float
) -> None:
    """Two seconds of dragging: the box shows for 60 ms at a time, before and after the paste."""
    keys._set(agy, running=running, gap_from_read=first, gaps=8, read_s=read_s)

    keys._message(bridge_dir)

    assert agy.submitted == ["fix the tests"]


@pytest.mark.parametrize(
    ("running", "error"),
    [(False, bridge._NO_INPUT_BOX_STALE_SCREEN), (True, bridge._NO_INPUT_BOX_BEFORE_TYPING)],
    ids=["idle", "running"],
)
def test_a_screen_that_stays_stale_is_refused_after_a_bounded_wait(
    agy: _ResizedAgy, bridge_dir: Path, running: bool, error: str
) -> None:
    keys._set(agy, running=running, gap_from_read=2, gap_s=1e9)
    started = agy.clock.now

    with pytest.raises(bridge.AgyMessageNotSentError) as raised:
        keys._message(bridge_dir)

    assert str(raised.value).startswith(error)
    assert agy.sent() == ([], [], "", 0)
    assert 1.0 <= agy.clock.now - started <= 6.0


@pytest.mark.parametrize("send", [keys._model, keys._effort, keys._mode], ids=keys._name)
def test_a_switch_on_a_screen_that_stays_stale_is_refused(
    agy: _ResizedAgy, bridge_dir: Path, send: Callable[[Path], None]
) -> None:
    keys._set(agy, gap_from_read=1, gap_s=1e9)
    started = agy.clock.now

    with pytest.raises(RuntimeError, match=bridge.AGY_INPUT_NOT_READY):
        send(bridge_dir)

    assert agy.sent() == ([], [], "", 0)
    assert 1.0 <= agy.clock.now - started <= 6.0


@pytest.mark.parametrize("send", [keys._approve, _reject, keys._answer], ids=keys._name)
def test_an_answer_whose_menu_never_comes_back_is_refused(
    agy: _ResizedAgy, bridge_dir: Path, send: Callable[[Path], None]
) -> None:
    """A reject too: agy may still be waiting for it behind a screen that shows nothing."""
    keys._set(agy, running=True, gap_from_read=1, gap_s=1e9)
    started = agy.clock.now

    with pytest.raises(RuntimeError, match=r"no approval menu|does not show the answered"):
        send(bridge_dir)

    assert agy.keys == []
    assert 1.0 <= agy.clock.now - started <= 6.0


@pytest.mark.parametrize(
    "asks", [keys._MENU, _QUESTION, _TRUST], ids=["menu", "question", "trust"]
)
def test_a_menu_that_opens_while_the_box_is_hidden_is_refused_at_once(
    agy: _ResizedAgy, bridge_dir: Path, asks: str
) -> None:
    keys._set(agy, gap_from_read=1, gap_s=0.4)
    agy.after_gap = lambda: setattr(agy, "asks", asks)
    started = agy.clock.now

    with pytest.raises(bridge.AgyMessageNotSentError):
        keys._message(bridge_dir)

    assert agy.sent() == ([], [], "", 0)
    assert agy.asks == asks, "the refusal came before the menu opened, or a key answered it"
    assert agy.clock.now - started < 0.4 + 0.3


def test_a_stop_ends_the_wait_for_the_box(agy: _ResizedAgy, bridge_dir: Path) -> None:
    keys._set(agy, gap_from_read=1, gap_s=1e9)
    started = agy.clock.now

    with pytest.raises(bridge.AgyDeliveryStoppedError):
        bridge.inject_user_message_via_tui(
            bridge_dir, content="hi", timeout_s=5.0, stop=agy.clock.stop_event(started + 0.5)
        )

    assert agy.sent() == ([], [], "", 0)
    assert agy.clock.now - started < 0.5 + 0.3


def test_a_draft_that_shows_when_the_box_returns_still_blocks(
    agy: _ResizedAgy, bridge_dir: Path
) -> None:
    keys._set(agy, gap_from_read=1)
    agy.after_gap = lambda: setattr(agy, "draft", "half a thought")

    with pytest.raises(bridge.AgyExistingDraftError):
        keys._message(bridge_dir)

    assert agy.sent() == ([], [], "half a thought", 0)
