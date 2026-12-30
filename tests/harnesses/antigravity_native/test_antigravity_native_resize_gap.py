"""After a terminal resize agy shows its footer without its input box for a moment.

Measured on agy 1.6.1 and 1.6.5: every resize hides the box, or an open menu, for up to
0.19 s, idle or running, and the screen can be wrong until 0.41 s after the last one. While a
panel is dragged this repeats about every 0.25 s. tmux counts the resizes, see the fake.
"""

from __future__ import annotations

import contextlib
import functools
import re
import shutil
import subprocess
import threading
import time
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
        self.gap_is_a_resize = True  # else agy hides its box on its own
        self.stalled_reads = range(0)
        self.pressed_at: list[float] = []
        self.options: dict[str, str] = {}  # tmux's, "@omnigent_resized" is "<count> <second>"
        self.hooked = False

    def screen(self) -> str:
        if self.asks:
            return self.asks
        *rows, footer = super().screen().splitlines()
        if footer.endswith("tab Complete"):  # the picker keeps agy's status row under it
            rows, footer = [*rows, footer], "        Gemini 3.1 Pro · low"
        # Real panes are wide: the mode is at the right end, past where a narrower one cuts.
        return "\n".join([*rows, footer.replace(" " * 8, " " * _CUT_AT)])

    def press(self, key: str) -> None:
        self.pressed_at.append(self.clock.now)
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

    def _count_resizes(self) -> None:
        """What a ``window-resized`` hook keeps in tmux while the gaps come and go."""
        if self.gap_started is None or not self.gap_is_a_resize or not self.hooked:
            return
        every = max(_REDRAW_EVERY_S, self.gap_s)
        last = min(int((self.clock.now - self.gap_started) // every), self.gaps - 1)
        self.options["@omnigent_resized"] = f"{last + 1} {int(self.gap_started + last * every)}"

    def _format(self, text: str) -> str:
        text = text.replace("%s", str(int(self.clock.now)))
        return re.sub(r"#\{(@\w+)\}", lambda m: self.options.get(m[1], ""), text)

    def run(self, argv: list[str], **kwargs: object) -> SimpleNamespace:
        if argv[3] == "set-option":
            self.hooked = any("window-resized" in arg for arg in argv)
            self.options["@omnigent_resized"] = f"0 {int(self.clock.now)}"
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if argv[3] != "capture-pane":
            return super().run(argv, **kwargs)
        self.reads += 1
        assert self.reads < 5000, "the bridge reads agy's screen without end"
        timeout = kwargs["timeout"]
        assert isinstance(timeout, float)
        if self.reads in self.stalled_reads or self.read_s > timeout:
            self.clock.now += timeout
            raise subprocess.TimeoutExpired(argv, timeout)
        into = self._into_gap()
        if self.gap_started is not None and into is None:
            after, self.after_gap = self.after_gap, lambda: None
            after()
        self._count_resizes()
        screen = self.screen() if into is None else self.frame(self.screen(), into)
        if "display-message" in argv:
            screen += "\n" + self._format(argv[-1]) + "\n"
        self.clock.now += self.read_s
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


def _torn(screen: str, _into: float, *, wrapped: int = 12, sent: bool = True) -> str:
    """The old screen in a narrower pane, its rules wrapped and agy's spinner over the ``>``.

    Captured from agy 1.6.1 and 1.6.5 during a turn. The last sent message is then the only
    prompt row between two rules.
    """
    rows = []
    if sent:
        rows = [keys._RULE, "> an earlier message", "", "  Working on it", "⡿ Generating..."]
    for row in screen.splitlines():
        rows += [row, row[:wrapped]] if row == keys._RULE else [row.replace("> ", "⢿ ", 1)]
    return "\n".join(rows)


@pytest.fixture
def agy(monkeypatch: pytest.MonkeyPatch) -> _ResizedAgy:
    return _start(monkeypatch)


def _start(monkeypatch: pytest.MonkeyPatch) -> _ResizedAgy:
    fake = _ResizedAgy()
    fake.clock = _Clock()
    monkeypatch.setattr("subprocess.run", fake.run)
    monkeypatch.setattr(bridge, "time", fake.clock)
    monkeypatch.setattr(bridge, "_REDRAWN_AFTER", {})
    return fake


@pytest.fixture
def bridge_dir(tmp_path: Path) -> Path:
    bridge.write_tmux_target(tmp_path, socket_path=Path("/tmp/tmux.sock"), tmux_target="main")
    return tmp_path


def _to_default(bridge_dir: Path) -> None:
    assert bridge.inject_permission_mode(bridge_dir, mode="default", timeout_s=5.0) == "default"


_EVERY_SEND = pytest.mark.parametrize(
    ("send", "state"),
    [
        pytest.param(keys._message, {}, id="message"),
        pytest.param(keys._message, {"running": True}, id="message-during-a-turn"),
        pytest.param(keys._model, {}, id="model"),
        pytest.param(keys._effort, {}, id="effort"),
        pytest.param(keys._mode, {}, id="mode"),
        pytest.param(_to_default, {"mode": 1}, id="mode-to-default"),
    ],
)


@pytest.mark.parametrize(
    "frame",
    [_footer_only, _end_of_a_wrapped_footer, _blank, _cut_then_footer_only, _status_row_wrapped],
    ids=keys._name,
)
@_EVERY_SEND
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


@_EVERY_SEND
def test_a_drag_from_any_read_changes_nothing_that_is_sent(
    monkeypatch: pytest.MonkeyPatch,
    bridge_dir: Path,
    send: Callable[[Path], None],
    state: dict[str, object],
) -> None:
    """Two seconds of dragging that never show a whole box: first hidden, then half drawn."""
    undisturbed = _start(monkeypatch)
    keys._set(undisturbed, **state)
    send(bridge_dir)

    wrong = {}
    for read in range(1, undisturbed.reads + 1):
        agy = _start(monkeypatch)
        keys._set(agy, gap_from_read=read, gaps=8, gap_s=_REDRAW_EVERY_S, **state)

        def _frame(screen: str, into: float, agy: _ResizedAgy = agy) -> str:
            assert agy.gap_started is not None
            early = agy.clock.now - agy.gap_started < 1.0
            return _footer_only(screen, into) if early else _torn(screen, into)

        agy.frame = _frame
        try:
            send(bridge_dir)
        except (RuntimeError, AssertionError) as exc:
            wrong[read] = f"{type(exc).__name__}: {str(exc)[:90]}"
        else:
            if agy.sent() != undisturbed.sent():
                wrong[read] = f"sent {agy.sent()}"
    assert not wrong, f"of {undisturbed.reads} reads"


@pytest.mark.parametrize("running", [False, True], ids=["idle", "running"])
@pytest.mark.parametrize("gap_is_a_resize", [True, False], ids=["resize", "own-redraw"])
def test_a_menu_still_being_drawn_gets_no_key_from_a_message(
    monkeypatch: pytest.MonkeyPatch, bridge_dir: Path, gap_is_a_resize: bool, running: bool
) -> None:
    """After a hidden frame the old box shows for 0.15 s more, but a menu takes the keys."""
    answered = []
    for read in range(1, 40):
        agy = _start(monkeypatch)
        keys._set(agy, running=running, gap_from_read=read, gap_is_a_resize=gap_is_a_resize)
        old = agy.screen

        def _open(agy: _ResizedAgy = agy, old: Callable[[], str] = old) -> None:
            box, drawn_at = old(), agy.clock.now + 0.15
            agy.menu = True
            monkeypatch.setattr(agy, "screen", lambda: box if agy.clock.now < drawn_at else old())

        agy.after_gap = _open
        with contextlib.suppress(RuntimeError):
            keys._message(bridge_dir)
        if agy.menu_answered:
            answered.append(read)
    assert answered == []


@pytest.mark.parametrize("running", [False, True], ids=["idle", "running"])
def test_a_menu_that_opens_during_a_drag_gets_no_key_from_a_message(
    monkeypatch: pytest.MonkeyPatch, bridge_dir: Path, running: bool
) -> None:
    answered = []
    for read in range(1, 40, 3):
        for tenths in range(0, 28, 2):
            agy = _start(monkeypatch)
            keys._set(agy, running=running, gap_from_read=read, gaps=8)
            run = agy.run

            def _run(
                argv: list[str],
                agy: _ResizedAgy = agy,
                run: Callable[..., SimpleNamespace] = run,
                after: float = tenths / 10,
                **kwargs: object,
            ) -> SimpleNamespace:
                began = agy.gap_started
                if began is not None and agy.clock.now >= began + after and not agy.submitted:
                    agy.menu = agy.menu or not agy.menu_answered
                return run(argv, **kwargs)

            monkeypatch.setattr("subprocess.run", _run)
            with contextlib.suppress(RuntimeError):
                keys._message(bridge_dir)
            if agy.menu_answered:
                answered.append((read, tenths))
    assert answered == []


def test_a_switch_that_reached_default_is_never_reported_as_refused(
    monkeypatch: pytest.MonkeyPatch, bridge_dir: Path
) -> None:
    """The time may run out right after the press that reached it."""
    wrong = []
    for hundredths in range(0, 300, 5):
        agy = _start(monkeypatch)
        agy.mode = 1
        try:
            bridge.inject_permission_mode(
                bridge_dir,
                mode="default",
                timeout_s=5.0,
                deadline=agy.clock.now + hundredths / 100,
            )
        except RuntimeError:
            if agy.mode == 0:
                wrong.append(hundredths)
    assert wrong == []


def test_a_refused_switch_names_no_mode_it_could_not_read(
    monkeypatch: pytest.MonkeyPatch, bridge_dir: Path
) -> None:
    """The server stores that mode, and the last press may have changed it."""
    wrong = {}
    pressed = 0
    for read in range(1, 40):
        agy = _start(monkeypatch)
        keys._set(agy, mode=1, stalled_reads=range(read, 5000))
        try:
            bridge.inject_permission_mode(
                bridge_dir, mode="default", timeout_s=5.0, deadline=agy.clock.now + 15.0
            )
        except RuntimeError as exc:
            pressed += len(agy.pressed_at)
            named = getattr(exc, "settled_mode", None)
            if named not in (None, ["default", "accept-edits", "plan", "auto"][agy.mode]):
                wrong[read] = (named, agy.mode)
    assert pressed, "the screen was never lost after a press"
    assert wrong == {}


@pytest.mark.parametrize("stalled", range(1, 5))
@pytest.mark.parametrize("send", [keys._model, keys._effort, keys._mode], ids=keys._name)
def test_a_switch_is_not_applied_after_the_server_gave_up(
    monkeypatch: pytest.MonkeyPatch,
    bridge_dir: Path,
    send: Callable[[Path], None],
    stalled: int,
) -> None:
    """The server waits 20 s; a tmux that stalls uses up 10 s with a single read."""
    late = {}
    for read in range(1, 40):
        agy = _start(monkeypatch)
        agy.stalled_reads = range(read, read + stalled)
        started = agy.clock.now
        with contextlib.suppress(RuntimeError):
            if send is keys._mode:
                bridge.inject_permission_mode(
                    bridge_dir, mode="plan", timeout_s=5.0, deadline=started + 15.0
                )
            else:
                send(bridge_dir)
        if agy.pressed_at and agy.pressed_at[-1] - started >= 20.0:
            late[read] = agy.pressed_at[-1] - started
    assert late == {}


@pytest.mark.parametrize("tenths", range(8))
def test_a_resize_at_the_deadline_does_not_hide_a_switch_that_worked(
    monkeypatch: pytest.MonkeyPatch, bridge_dir: Path, tenths: int
) -> None:
    """The last screen may be read a moment after the time is up."""
    agy = _start(monkeypatch)
    agy.mode = 1
    agy.hooked, agy.options["@omnigent_resized"] = True, "7 900"
    press = agy.press

    def _press(key: str) -> None:
        press(key)
        if agy.mode == 0:
            agy.gap_from_read = agy.reads + 1

    monkeypatch.setattr(agy, "press", _press)
    deadline = agy.clock.now + 0.8 + tenths / 10

    assert (
        bridge.inject_permission_mode(bridge_dir, mode="default", timeout_s=5.0, deadline=deadline)
        == "default"
    )


@_EVERY_SEND
def test_a_drag_that_never_ends_is_refused_in_time(
    agy: _ResizedAgy, bridge_dir: Path, send: Callable[[Path], None], state: dict[str, object]
) -> None:
    keys._set(agy, gap_from_read=1, gaps=10**6, **state)
    started = agy.clock.now

    with pytest.raises(RuntimeError):
        send(bridge_dir)

    assert agy.sent() == ([], [], "", state.get("mode", 0))
    # The server waits 20 s for a switch; a message has no such limit.
    assert agy.clock.now - started < (25.0 if send is keys._message else 20.0)


def test_a_stop_ends_the_wait_for_a_dragged_panel(agy: _ResizedAgy, bridge_dir: Path) -> None:
    keys._set(agy, gap_from_read=1, gaps=10**6)
    started = agy.clock.now

    with pytest.raises(bridge.AgyDeliveryStoppedError):
        bridge.inject_user_message_via_tui(
            bridge_dir, content="hi", timeout_s=5.0, stop=agy.clock.stop_event(started + 0.5)
        )

    assert agy.sent() == ([], [], "", 0)
    assert agy.clock.now - started < 0.5 + 0.3


@pytest.mark.parametrize("send", [keys._model, keys._effort], ids=keys._name)
def test_a_command_is_not_left_in_the_box_by_a_slow_tmux(
    monkeypatch: pytest.MonkeyPatch, bridge_dir: Path, send: Callable[[Path], None]
) -> None:
    """It is typed only while there is time left to check it and press Enter."""
    left = []
    for tenths in range(1, 80):
        agy = _start(monkeypatch)
        agy.hooked, agy.options["@omnigent_resized"] = True, "7 900"
        agy.read_s = tenths / 10
        started = agy.clock.now
        with contextlib.suppress(RuntimeError):
            send(bridge_dir)
        if agy.draft or agy.clock.now - started >= 20.0:
            left.append((agy.read_s, agy.draft, agy.clock.now - started))
    assert left == []


# What each took before resizes were waited out, and a little more. An answer may also wait
# 0.5 s to see whether its digit was enough.
_STEADY_S = {
    keys._message: 0.3,
    keys._model: 0.4,
    keys._effort: 0.4,
    keys._mode: 0.6,
    _to_default: 0.85,
}


@_EVERY_SEND
def test_without_a_recent_resize_nothing_gets_slower(
    monkeypatch: pytest.MonkeyPatch,
    bridge_dir: Path,
    send: Callable[[Path], None],
    state: dict[str, object],
) -> None:
    """Only the first delivery to a terminal, which starts the count, may wait once."""
    took = []
    for known in (True, False):
        agy = _start(monkeypatch)
        keys._set(agy, **state)
        if known:
            agy.hooked, agy.options["@omnigent_resized"] = True, f"7 {int(agy.clock.now) - 60}"
        started = agy.clock.now
        send(bridge_dir)
        took.append((agy.clock.now - started, agy.reads))
    (steady_s, steady_reads), (first_s, first_reads) = took
    assert steady_s <= _STEADY_S[send], "slower than before resizes were waited out"
    assert first_s <= steady_s + 1.0
    assert first_reads >= steady_reads


def test_the_first_message_does_not_wait_for_a_terminal_that_started_a_while_ago(
    agy: _ResizedAgy, tmp_path: Path
) -> None:
    """The resizes are counted from the start of the terminal, while agy itself starts."""
    bridge.announce_agy_terminal(tmp_path, socket_path=Path("/tmp/tmux.sock"), tmux_target="main")
    agy.clock.sleep(2.5)
    began = agy.clock.now

    assert bridge._capture_pane("/tmp/tmux.sock", "main") is not None

    assert agy.reads == 1
    assert agy.clock.now - began < 0.1


def test_a_terminal_without_tmux_is_still_announced(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The first read starts the count then, as for a terminal of an older Omnigent."""

    def _fail(argv: list[str], **_kwargs: object) -> SimpleNamespace:
        raise subprocess.TimeoutExpired(argv, 1)

    monkeypatch.setattr("subprocess.run", _fail)

    bridge.announce_agy_terminal(tmp_path, socket_path=Path("/tmp/tmux.sock"), tmux_target="main")

    assert bridge.read_tmux_info(tmp_path) is not None


@pytest.mark.skipif(shutil.which("tmux") is None, reason="needs tmux")
def test_a_real_tmux_tells_a_recent_resize(tmp_path: Path) -> None:
    """The count sees a resize that goes back to the old size, and leaves the user's hook."""
    socket_path = str(tmp_path / "s")

    def _tmux(*args: str) -> str:
        done = subprocess.run(
            ["tmux", "-S", socket_path, "-f", "/dev/null", *args],
            check=True,
            capture_output=True,
            text=True,
        )
        return done.stdout.strip()

    def _seconds_to_read() -> float:
        started = time.monotonic()
        assert bridge._capture_pane(socket_path, "main") == "hello\n" + "\n" * 19
        return time.monotonic() - started

    _tmux("new-session", "-d", "-s", "main", "-x", "80", "-y", "20", "echo hello; sleep 60")
    try:
        _tmux("set-hook", "-g", "window-resized", "set-option -g @user yes")
        while "hello" not in _tmux("capture-pane", "-p", "-t", "main"):
            time.sleep(0.01)
        assert _seconds_to_read() >= 0.6, "the first read starts the count"
        time.sleep(2.0)  # custom-lint: disable=sleep-then-assert -- the resize must get old
        assert _seconds_to_read() < 0.5
        for width in ("70", "80"):
            _tmux("resize-window", "-t", "main", "-x", width, "-y", "20")
        assert _seconds_to_read() >= 0.6
        assert _tmux("show-options", "-gv", "@user") == "yes"
    finally:
        _tmux("kill-server")


@pytest.mark.parametrize("sent", [True, False], ids=["after-a-message", "nothing-above"])
@pytest.mark.parametrize("wrapped", [1, 4, 7, 12])
def test_a_draft_hidden_by_a_torn_screen_is_still_sent(
    monkeypatch: pytest.MonkeyPatch, bridge_dir: Path, wrapped: int, sent: bool
) -> None:
    """A draft that a half-drawn screen does not show has not left agy's box."""
    undisturbed = _start(monkeypatch)
    undisturbed.running = True
    keys._message(bridge_dir)

    for read in range(1, undisturbed.reads + 1):
        agy = _start(monkeypatch)
        keys._set(agy, running=True, gap_from_read=read)
        agy.frame = functools.partial(_torn, wrapped=wrapped, sent=sent)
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
    assert 0.5 <= agy.clock.now - started <= 6.0


@pytest.mark.parametrize("send", [keys._model, keys._effort, keys._mode], ids=keys._name)
def test_a_switch_on_a_screen_that_stays_stale_is_refused(
    agy: _ResizedAgy, bridge_dir: Path, send: Callable[[Path], None]
) -> None:
    keys._set(agy, gap_from_read=1, gap_s=1e9)
    started = agy.clock.now

    with pytest.raises(RuntimeError, match=bridge.AGY_INPUT_NOT_READY):
        send(bridge_dir)

    assert agy.sent() == ([], [], "", 0)
    assert 0.5 <= agy.clock.now - started <= 6.0


@pytest.mark.parametrize(
    ("asks", "within_s"),
    # The wait for a ready box, 5 s here, does not know a question.
    [(keys._MENU, 1.4), (_QUESTION, 6.4), (_TRUST, 1.4)],
    ids=["menu", "question", "trust"],
)
def test_a_menu_that_opens_while_the_box_is_hidden_is_refused_at_once(
    agy: _ResizedAgy, bridge_dir: Path, asks: str, within_s: float
) -> None:
    keys._set(agy, gap_from_read=1, gap_s=0.4)
    agy.after_gap = lambda: setattr(agy, "asks", asks)
    started = agy.clock.now

    with pytest.raises(bridge.AgyMessageNotSentError):
        keys._message(bridge_dir)

    assert agy.sent() == ([], [], "", 0)
    assert agy.asks == asks, "the refusal came before the menu opened, or a key answered it"
    assert agy.clock.now - started < within_s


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


def test_a_stop_ends_the_check_of_a_sent_message(
    agy: _ResizedAgy, bridge_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The panel is dragged after the submit, so whether agy took the turn cannot be read."""
    pressed = agy.press

    def _press(key: str) -> None:
        pressed(key)
        if key == "Enter":
            agy.gap_from_read = agy.reads + 2
            agy.gaps = 10_000

    agy.press = _press  # type: ignore[method-assign]
    check = bridge._account_verification_rejected
    checked_from: list[int] = []

    def _check(*args: str, **kwargs: threading.Event | None) -> bool:
        checked_from.append(agy.reads + 1)
        return check(*args, **kwargs)

    monkeypatch.setattr(bridge, "_account_verification_rejected", _check)
    started = agy.clock.now

    with pytest.raises(bridge.AgyDeliveryStoppedAfterSubmitError):
        bridge.inject_user_message_via_tui(
            bridge_dir, content="hi", timeout_s=5.0, stop=agy.clock.stop_event(started + 2.5)
        )

    assert agy.submitted == ["hi"]
    assert checked_from == [agy.gap_from_read], "the drag did not start with the check"
    assert agy.clock.now < started + 3.0
