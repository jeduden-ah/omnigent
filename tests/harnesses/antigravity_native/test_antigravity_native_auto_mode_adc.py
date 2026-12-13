"""agy auto mode under Google ADC sign-in: it must stick, and a pre-sign-in refusal is no refusal.

agy 1.5.25 signed in through Application Default Credentials (operator log,
08:48:46-47) does this with ``--mode auto``:

* 46.703 ``SetCycleMode called: auto``, then ``auto mode is unavailable, falling
  back to default``: the mode is applied BEFORE sign-in completes.
* 46.908 ``ChainedAuth: authenticated via adc``: sign-in completes. ("Auth
  succeeded, refreshing features" at 46.691 comes before the refusal, so it is
  no sign-in marker.)
* 47.651 ``SetCycleMode called: auto`` with no refusal: auto IS available now.
* 47.652 ``SetCycleMode called: `` (default): something resets it, and the
  session ends in default mode, where every tool asks.

The Gemini API key path logs ``ChainedAuth: authenticated via gemini_api_key``
BEFORE its refusal (real agy 1.5.25 logs), so a refusal after sign-in is still
agy's real word and must still be noticed.
"""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import omnigent.harnesses.antigravity_native.bridge as _mod


def _glog(stamp: str, source: str, message: str) -> str:
    """One agy log line in its glog format (``I1208 08:48:46.703201  364 file.go:N] msg``)."""
    return f"I1208 08:48:{stamp}     364 {source}] {message}\n"


_AUTH_SUCCEEDED = _glog(
    "46.691012", "server.go:5586", "Auth succeeded, refreshing features and managers"
)
_SETTINGS = _glog(
    "46.696104",
    "cli_setting_manager.go:99",
    "CLI settings initialized: permissions=<nil>, toolPermission=request-review",
)
_APPLY_AUTO_EARLY = _glog("46.703201", "manager.go:1848", "SetCycleMode called: auto")
_REFUSED_EARLY = _glog(
    "46.703266", "manager.go:1854", "auto mode is unavailable, falling back to default"
)
_ADC_SIGNED_IN = _glog(
    "46.908417", "auth.go:157", "ChainedAuth: authenticated via adc (effective: adc)"
)
_APPLY_AUTO = _glog("47.651023", "manager.go:1848", "SetCycleMode called: auto")
# agy formats ``SetCycleMode called: %s`` with the empty default mode: a trailing blank.
_RESET_TO_DEFAULT = _glog("47.652118", "manager.go:1848", "SetCycleMode called: ")
_REFUSED_LATE = _glog(
    "47.651090", "manager.go:1854", "auto mode is unavailable, falling back to default"
)

# Phase 1's sequence, split where agy's sign-in lands.
_ADC_BEFORE_SIGN_IN = [_AUTH_SUCCEEDED, _SETTINGS, _APPLY_AUTO_EARLY, _REFUSED_EARLY]
_ADC_LOG = [*_ADC_BEFORE_SIGN_IN, _ADC_SIGNED_IN, _APPLY_AUTO, _RESET_TO_DEFAULT]
# ADC sign-in, then agy still refuses: auto really is unavailable on this account.
_ADC_REFUSED_AFTER_SIGN_IN = [*_ADC_BEFORE_SIGN_IN, _ADC_SIGNED_IN, _APPLY_AUTO, _REFUSED_LATE]
# ADC sign-in and agy keeps auto: nothing to fix.
_ADC_KEPT_AUTO = [*_ADC_BEFORE_SIGN_IN, _ADC_SIGNED_IN, _APPLY_AUTO]
# The Gemini API key path as agy 1.5.25 logs it: sign-in first, then the refusal.
_KEY_LOG = [
    _AUTH_SUCCEEDED,
    _SETTINGS,
    _glog(
        "46.712345",
        "auth.go:157",
        "ChainedAuth: authenticated via gemini_api_key (effective: gemini_api_key)",
    ),
    _APPLY_AUTO_EARLY,
    _REFUSED_EARLY,
]
# The existing key-path fixture: a refusal and no ChainedAuth line at all.
_NO_SIGN_IN_LINE_LOG = [
    "I1206 18:35:33.686501 1 manager.go:1848] SetCycleMode called: auto\n",
    "I1206 18:35:33.686555 1 manager.go:1854] auto mode is unavailable, falling back to default\n",
]

_NOTICE = (
    "agy auto mode is unavailable for this account; running in default mode, "
    "so tools ask for approval"
)
_APPROVAL_PANE = (
    Path(__file__).parents[2] / "fixtures" / "antigravity" / "approval_menu_1.5.25_183x50.txt"
).read_text(encoding="utf-8")
_RUNNING_PANE = "● thinking…\n> \nesc to cancel"
# The check's deadline runs on the real clock, while its expected path needs
# real settles (_AGY_MODE_SETTLE_S each) and timed steps. A test whose outcome
# arrives before the deadline gets a generous one, so host load cannot starve
# it; only a test whose outcome IS the deadline gets the short one.
_UNTIL_DONE_S = 20.0
_DEADLINE_S = 2.0


class _FakeAgy:
    """agy's TUI behind tmux: a permission mode, its ``--log-file`` and a timeline.

    *timeline* maps a capture count to a step that runs before that capture is
    answered: a log line landing, agy switching mode, a menu opening. Shift+Tab
    (``BTab``) cycles default, accept-edits, auto, plan as agy 1.5.25 does once
    auto is available, and logs ``SetCycleMode called:`` for each step. Every key
    is recorded with whether a menu or a running turn covered the composer then.
    """

    _CYCLE = ("default", "accept-edits", "auto", "plan")

    def __init__(
        self,
        log_file: Path,
        lines: list[str],
        *,
        timeline: dict[int, Any] | None = None,
        overlay: str | None = None,
        narrow: bool = False,
        timed: list[tuple[float, Any]] | None = None,
    ) -> None:
        self.log_file = log_file
        log_file.write_text("".join(lines), encoding="utf-8")
        self.mode = "default"
        self.overlay = overlay
        self.timeline = dict(timeline or {})
        self.captures = 0
        self.keys: list[tuple[str, bool]] = []
        # A pane too narrow for the footer's mode segment: agy switches modes,
        # but the footer never shows which.
        self.narrow = narrow
        # Which thread sent each key, and how long a Shift+Tab holds its thread
        # (real time): a concurrent cycle without a lock gets in meanwhile.
        self.senders: list[str] = []
        self.key_yield_s = 0.0
        self.first_btab = threading.Event()
        self.captured = threading.Event()
        # The modes Shift+Tab steps through; an account may lack one.
        self.cycle: tuple[str, ...] = self._CYCLE
        # Steps on the real clock (seconds after launch): the check's settle
        # window runs on it, so "after the check first tried" needs it too.
        self.started = time.monotonic()
        self.timed = sorted(timed or [], key=lambda item: item[0])

    def log(self, *lines: str) -> None:
        with self.log_file.open("a", encoding="utf-8") as handle:
            handle.write("".join(lines))

    def set_mode(self, mode: str) -> None:
        self.mode = mode
        self.log(
            _glog("47.700000", "manager.go:1848", f"SetCycleMode called: {_cycle_name(mode)}")
        )

    def pane(self) -> str:
        if self.overlay is not None:
            return self.overlay
        if self.mode == "default" or self.narrow:
            return "> \n? for shortcuts"
        return f"> \n? for shortcuts                       {self.mode} · Gemini 4 Neon · high"

    def run(self, cmd: list[str], **kwargs: object) -> SimpleNamespace:
        del kwargs
        if "capture-pane" in cmd:
            self.captures += 1
            self.captured.set()
            step = self.timeline.pop(self.captures, None)
            if step is not None:
                step(self)
            elapsed = time.monotonic() - self.started
            while self.timed and self.timed[0][0] <= elapsed:
                self.timed.pop(0)[1](self)
            return SimpleNamespace(returncode=0, stdout=self.pane(), stderr="")
        if "send-keys" in cmd:
            key = cmd[-1]
            self.keys.append((key, self.overlay is not None))
            self.senders.append(threading.current_thread().name)
            if key == "BTab":
                self.first_btab.set()
                if self.key_yield_s:
                    threading.Event().wait(self.key_yield_s)
            if key == "BTab" and self.overlay is None:
                index = self.cycle.index(self.mode)
                self.set_mode(self.cycle[(index + 1) % len(self.cycle)])
        return SimpleNamespace(returncode=0, stdout="", stderr="")


def _cycle_name(mode: str) -> str:
    return "" if mode == "default" else mode


class _RecordingServer:
    """The runner's server client: records the session events it is sent."""

    def __init__(self) -> None:
        self.posts: list[dict[str, Any]] = []

    async def post(self, url: str, *, json: dict[str, Any], timeout: float) -> SimpleNamespace:
        del url, timeout
        self.posts.append(json)
        return SimpleNamespace(raise_for_status=lambda: None)


@pytest.fixture
def _fast(monkeypatch: pytest.MonkeyPatch) -> None:
    """No real sleeping; the deadline still runs on the real clock."""
    monkeypatch.setattr(_mod, "_TMUX_POLL_INTERVAL_S", 0.001)
    monkeypatch.setattr(_mod.time, "sleep", lambda _s: None)


def _launch(
    monkeypatch: pytest.MonkeyPatch,
    agy: _FakeAgy,
    *,
    timeout_s: float,
    args: tuple[str, ...] = ("--mode", "auto"),
) -> tuple[str | None, list[str]]:
    """Run the session's post-launch auto-mode check against *agy*.

    :param timeout_s: The check's deadline: :data:`_UNTIL_DONE_S` when the
        expected outcome arrives before it, :data:`_DEADLINE_S` when the outcome
        is the deadline itself.
    """
    from omnigent.runner.native import orchestration

    monkeypatch.setattr("subprocess.run", agy.run)
    server = _RecordingServer()
    effective = asyncio.run(
        orchestration._notice_if_agy_auto_mode_unavailable(
            session_id="sess-1",
            server_client=server,  # type: ignore[arg-type]
            terminal_launch_args=args,
            tmux_socket="/tmp/tmux.sock",
            tmux_target="main",
            log_file=agy.log_file,
            timeout_s=timeout_s,
        )
    )
    notices = [
        str(body["data"]["item_data"]["message"])
        for body in server.posts
        if body.get("type") == "external_conversation_item"
    ]
    return effective, notices


def _agy(tmp_path: Path, lines: list[str], **kwargs: Any) -> _FakeAgy:
    log_dir = tmp_path / "bridge"
    log_dir.mkdir(exist_ok=True)
    return _FakeAgy(log_dir / "agy-0123abcd.log", lines, **kwargs)


# --- (b) only a refusal after sign-in is agy's word ---------------------------


@pytest.mark.parametrize(
    ("lines", "refused"),
    [
        (_ADC_LOG, False),
        (_ADC_REFUSED_AFTER_SIGN_IN, True),
        (_KEY_LOG, True),
        (_NO_SIGN_IN_LINE_LOG, True),
    ],
    ids=[
        "adc-refused-before-sign-in",
        "adc-refused-after-sign-in",
        "gemini-key",
        "no-sign-in-line",
    ],
)
def test_only_a_refusal_after_sign_in_counts(
    tmp_path: Path, lines: list[str], refused: bool
) -> None:
    """A refusal logged before ``ChainedAuth: authenticated via`` is no refusal."""
    log_file = tmp_path / "agy.log"
    log_file.write_text("".join(lines), encoding="utf-8")
    assert _mod._agy_log_refused_auto(log_file) is refused


@pytest.mark.parametrize(
    "lines",
    [_ADC_REFUSED_AFTER_SIGN_IN, _KEY_LOG, _NO_SIGN_IN_LINE_LOG],
    ids=["adc-refused-after-sign-in", "gemini-key", "no-sign-in-line"],
)
def test_a_real_refusal_is_still_noticed_and_never_cycled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _fast: None, lines: list[str]
) -> None:
    """Auto refused after sign-in: the notice fires, the session reports default, no keys."""
    agy = _agy(tmp_path, lines)
    # Without a sign-in line, the refusal is reported only at the deadline.
    timeout_s = _DEADLINE_S if lines is _NO_SIGN_IN_LINE_LOG else _UNTIL_DONE_S
    effective, notices = _launch(monkeypatch, agy, timeout_s=timeout_s)
    assert notices == [_NOTICE]
    assert effective == "default"
    assert agy.keys == []


# --- (a) auto sticks after ADC sign-in ---------------------------------------


def test_adc_session_ends_in_auto_after_sign_in_resets_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _fast: None
) -> None:
    """Phase 1's whole log: agy sits in default after the reset; the check puts it in auto."""
    agy = _agy(tmp_path, _ADC_LOG)
    effective, notices = _launch(monkeypatch, agy, timeout_s=_UNTIL_DONE_S)
    assert notices == []
    assert agy.mode == "auto"
    assert effective == "auto"
    assert {key for key, _covered in agy.keys} == {"BTab"}


def _sign_in_lands(agy: _FakeAgy) -> None:
    agy.log(_ADC_SIGNED_IN)


def _agy_applies_auto(agy: _FakeAgy) -> None:
    agy.mode = "auto"
    agy.log(_APPLY_AUTO)


def _agy_resets_to_default(agy: _FakeAgy) -> None:
    agy.mode = "default"
    agy.log(_RESET_TO_DEFAULT)


def test_adc_sign_in_landing_mid_check_still_ends_in_auto(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _fast: None
) -> None:
    """The check starts between the early refusal and sign-in, as it does in production.

    The footer flashes ``auto ·`` for the millisecond between 47.651 and the reset
    at 47.652; reading that flash as "auto honoured" would leave the session in
    default.
    """
    agy = _agy(
        tmp_path,
        _ADC_BEFORE_SIGN_IN,
        timeline={3: _sign_in_lands, 6: _agy_applies_auto, 9: _agy_resets_to_default},
    )
    effective, notices = _launch(monkeypatch, agy, timeout_s=_UNTIL_DONE_S)
    assert notices == []
    assert agy.mode == "auto"
    assert effective == "auto"


def _overlay_clears(agy: _FakeAgy) -> None:
    agy.overlay = None


@pytest.mark.parametrize("overlay", [_APPROVAL_PANE, _RUNNING_PANE], ids=["approval", "turn"])
def test_auto_is_reapplied_only_once_the_composer_is_idle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _fast: None, overlay: str
) -> None:
    """An approval menu or a running turn covers the composer: no key until it is gone."""
    agy = _agy(tmp_path, _ADC_LOG, overlay=overlay, timeline={40: _overlay_clears})
    effective, notices = _launch(monkeypatch, agy, timeout_s=_UNTIL_DONE_S)
    assert [key for key, covered in agy.keys if covered] == []
    assert notices == []
    assert agy.mode == "auto"
    assert effective == "auto"


@pytest.mark.parametrize("overlay", [_APPROVAL_PANE, _RUNNING_PANE], ids=["approval", "turn"])
def test_no_key_ever_reaches_a_covered_composer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _fast: None, overlay: str
) -> None:
    """The composer stays covered for the whole check: nothing is typed at all."""
    agy = _agy(tmp_path, _ADC_LOG, overlay=overlay)
    _launch(monkeypatch, agy, timeout_s=_DEADLINE_S)  # covered until the deadline
    assert agy.keys == []


def test_auto_kept_after_sign_in_needs_no_keys(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _fast: None
) -> None:
    """agy kept auto after sign-in: the check reads it and types nothing."""
    agy = _agy(tmp_path, _ADC_KEPT_AUTO)
    agy.mode = "auto"
    effective, notices = _launch(monkeypatch, agy, timeout_s=_UNTIL_DONE_S)
    assert (effective, notices, agy.keys) == ("auto", [], [])


@pytest.mark.parametrize("args", [("--mode", "plan"), ()], ids=["plan", "no-mode"])
def test_a_session_not_launched_in_auto_is_never_moved_into_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _fast: None, args: tuple[str, ...]
) -> None:
    """The re-apply serves a requested auto only; it never escalates another mode."""
    agy = _agy(tmp_path, _ADC_LOG)
    _launch(monkeypatch, agy, timeout_s=_UNTIL_DONE_S, args=args)
    assert agy.keys == []
    assert agy.mode == "default"


def _user_picks_plan(agy: _FakeAgy) -> None:
    agy.set_mode("plan")


def test_a_mode_the_user_picks_after_sign_in_is_kept(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _fast: None
) -> None:
    """Only agy's reset to default is undone; a mode the user picked by hand stays."""
    agy = _agy(tmp_path, _ADC_LOG, timeline={2: _user_picks_plan})
    effective, notices = _launch(monkeypatch, agy, timeout_s=_UNTIL_DONE_S)
    assert (effective, notices, agy.keys) == ("plan", [], [])
    assert agy.mode == "plan"


def _menu_opens_on_first_btab(agy: _FakeAgy) -> Any:
    """Wrap *agy.run* so the first Shift+Tab lands just as an approval menu opens."""
    run = agy.run
    state = {"opened": False}

    def _run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        result = run(cmd, **kwargs)
        if "send-keys" in cmd and cmd[-1] == "BTab" and not state["opened"]:
            state["opened"] = True
            agy.overlay = _APPROVAL_PANE
            agy.timeline[agy.captures + 30] = _overlay_clears
        return result

    return _run


def test_a_menu_opening_mid_cycle_is_waited_out_not_reported_as_a_refusal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _fast: None
) -> None:
    """A menu that opens during the re-apply pauses it; it is no refusal of auto."""
    agy = _agy(tmp_path, _ADC_LOG)
    agy.run = _menu_opens_on_first_btab(agy)  # type: ignore[method-assign]
    effective, notices = _launch(monkeypatch, agy, timeout_s=_UNTIL_DONE_S)
    assert [key for key, covered in agy.keys if covered] == []
    assert notices == []
    assert (effective, agy.mode) == ("auto", "auto")


# --- review of 9d6b0c3: a turn mid-cycle, a narrow pane, a user's late pick ----


def _turn_starts_on_first_btab(agy: _FakeAgy) -> Any:
    """Wrap *agy.run*: the first web turn is delivered right after the first Shift+Tab.

    The check fires 1-2s after launch, exactly when the first web turn lands in
    the composer, and nothing serialises the two. The turn ends 0.3s later.
    """
    run = agy.run
    state = {"started": False}

    def _run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        result = run(cmd, **kwargs)
        if "send-keys" in cmd and cmd[-1] == "BTab" and not state["started"]:
            state["started"] = True
            agy.overlay = _RUNNING_PANE
            ends = time.monotonic() - agy.started + 0.3
            agy.timed.append((ends, _overlay_clears))
        return result

    return _run


def test_a_turn_starting_mid_cycle_gets_no_keys_and_is_no_refusal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _fast: None
) -> None:
    """A running turn between Shift+Tab presses stops the cycle; it is waited out, not noticed."""
    agy = _agy(tmp_path, _ADC_LOG)
    agy.run = _turn_starts_on_first_btab(agy)  # type: ignore[method-assign]
    effective, notices = _launch(monkeypatch, agy, timeout_s=_UNTIL_DONE_S)
    assert [key for key, covered in agy.keys if covered] == []
    assert notices == []
    assert (effective, agy.mode) == ("auto", "auto")


def test_a_narrow_pane_is_no_refusal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _fast: None
) -> None:
    """The footer never shows a mode segment: a cycle that read nothing reports nothing.

    The blind cycle still moves agy: six presses on the four-mode cycle land on
    auto, and agy's own log then settles on it, so the check reads auto from the
    log, well before its deadline.
    """
    agy = _agy(tmp_path, _ADC_LOG, narrow=True)
    effective, notices = _launch(monkeypatch, agy, timeout_s=_UNTIL_DONE_S)
    assert notices == []
    assert (effective, agy.mode) == ("auto", "auto")


def _user_answers_menu_and_picks_plan(agy: _FakeAgy) -> None:
    agy.overlay = None
    agy.set_mode("plan")


def test_a_mode_picked_after_a_menu_blocked_the_reapply_is_kept(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _fast: None
) -> None:
    """A menu covers the composer when the log settles, so no key goes out; the user
    then answers it and picks plan. Nothing was typed, so plan is the user's choice."""
    after_first_try = _mod._AGY_MODE_SETTLE_S + 0.3
    agy = _agy(
        tmp_path,
        _ADC_LOG,
        overlay=_APPROVAL_PANE,
        timed=[(after_first_try, _user_answers_menu_and_picks_plan)],
    )
    effective, notices = _launch(monkeypatch, agy, timeout_s=_UNTIL_DONE_S)
    assert agy.keys == []
    assert (effective, notices, agy.mode) == ("plan", [], "plan")


def test_a_pane_that_stays_narrow_bounds_the_blind_cycles(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _fast: None
) -> None:
    """Cycles that never read a mode count against the re-apply bound.

    Here the footer never shows a mode and the cycle never lands on auto, so
    every blind cycle ends somewhere else. Uncounted, the check would keep
    pressing Shift+Tab until its deadline.

    The bridge runs on a fake clock, so the long deadline passes at once and
    room for many more cycles is guaranteed: the count is the bound's, never
    how many cycles real time let in.
    """
    _bridge_on_a_fake_clock(monkeypatch)
    agy = _agy(tmp_path, _ADC_LOG, narrow=True)
    agy.cycle = ("default", "accept-edits", "plan")
    effective, notices = _launch(monkeypatch, agy, timeout_s=_UNTIL_DONE_S)
    assert len(agy.keys) == _BLIND_CYCLES_ALLOWED * _mod._AGY_PERMISSION_CYCLE_MAX_PRESSES
    assert notices == []
    assert effective is None  # nothing conclusive: the deadline, not a refusal


# The blind re-applies the launch check may spend (the bridge's
# _AGY_AUTO_REAPPLY_MAX), pinned here so raising it is a visible change.
_BLIND_CYCLES_ALLOWED = 2


def _bridge_on_a_fake_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the bridge's clock on sleeps alone: every sleep advances it at least 0.05s.

    Settles and deadlines then cost no real time, so neither host load nor a
    long deadline changes what a test sees.
    """
    clock = {"now": 0.0}

    def _sleep(seconds: float) -> None:
        clock["now"] += max(seconds, 0.05)

    fake = SimpleNamespace(monotonic=lambda: clock["now"], sleep=_sleep, time=time.time)
    monkeypatch.setattr(_mod, "time", fake)


# --- second review round: a turn before the first press, a user's concurrent ---
# --- mode switch, a frame with no idle footer ---------------------------------


def _turn_lands_after_the_idle_check(
    monkeypatch: pytest.MonkeyPatch, agy: _FakeAgy, *, then: Any
) -> None:
    """The first web turn lands between the check's idle read and its first press.

    Fault injection at that seam: the idle check passes, and before the first
    Shift+Tab the composer is running a turn. The turn ends 0.3s later, and
    *then* runs.
    """
    real = _mod._require_agy_prompt_for_keys
    state = {"done": False}

    def _require(socket_path: str, tmux_target: str, *, timeout_s: float) -> None:
        real(socket_path, tmux_target, timeout_s=timeout_s)
        if not state["done"]:
            state["done"] = True
            agy.overlay = _RUNNING_PANE
            agy.timed.append((time.monotonic() - agy.started + 0.3, then))

    monkeypatch.setattr(_mod, "_require_agy_prompt_for_keys", _require)


def test_a_turn_before_the_first_press_leaves_a_later_user_pick_alone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _fast: None
) -> None:
    """Zero keys went out, so plan, picked once the turn ends, is the user's choice."""
    agy = _agy(tmp_path, _ADC_LOG)
    _turn_lands_after_the_idle_check(monkeypatch, agy, then=_user_answers_menu_and_picks_plan)
    effective, notices = _launch(monkeypatch, agy, timeout_s=_UNTIL_DONE_S)
    assert agy.keys == []
    assert (effective, notices, agy.mode) == ("plan", [], "plan")


def _user_switches_to_plan_during_the_checks_cycle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> tuple[_FakeAgy, int, int, str]:
    """Run the launch check in its thread; once it presses Shift+Tab, the user picks plan.

    Both run off the event loop in production (``asyncio.to_thread``): the launch
    check from orchestration, the user's control from native_controls.

    :returns: The fake, the index of the user's first key and of the key after
        their last, and the mode the user's control returned.
    """
    from omnigent.harnesses.antigravity_native.bridge import write_tmux_target

    agy = _agy(tmp_path, _ADC_LOG)
    agy.key_yield_s = 0.05
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/tmux.sock"), tmux_target="main")
    result: dict[str, Any] = {}

    def _check() -> None:
        result["check"] = _launch(monkeypatch, agy, timeout_s=_UNTIL_DONE_S)

    check = threading.Thread(target=_check, name="launch-check")
    check.start()
    assert agy.first_btab.wait(5.0), "the launch check never pressed Shift+Tab"
    user_from = len(agy.keys)
    returned = _mod.inject_permission_mode(bridge_dir, mode="plan", timeout_s=3.0)
    user_to = len(agy.keys)
    check.join(_UNTIL_DONE_S + 5.0)
    assert not check.is_alive()
    user_keys = [i for i in range(user_from, user_to) if agy.senders[i] == "MainThread"]
    first = user_keys[0] if user_keys else user_to
    return agy, first, user_to, returned


def test_the_launch_check_and_a_user_mode_switch_never_interleave(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _fast: None
) -> None:
    """While the user's Shift+Tab cycle runs, no key of the launch check's gets in."""
    agy, first, last, returned = _user_switches_to_plan_during_the_checks_cycle(
        monkeypatch, tmp_path
    )
    assert returned == "plan"
    assert agy.senders[first:last] == ["MainThread"] * (last - first)


def test_the_launch_check_stands_down_after_a_user_mode_switch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _fast: None
) -> None:
    """The user's pick wins: the check never presses again after it, and agy stays in plan."""
    agy, first, _last, returned = _user_switches_to_plan_during_the_checks_cycle(
        monkeypatch, tmp_path
    )
    assert returned == "plan"
    # The check presses from asyncio's to_thread worker; the user's control here
    # runs on the main thread.
    assert [sender for sender in agy.senders[first:] if sender != "MainThread"] == []
    assert agy.mode == "plan"


_NO_FOOTER_PANE = "● working\n> "


def _footer_disappears_on_first_btab(agy: _FakeAgy) -> Any:
    """Wrap *agy.run*: after the first Shift+Tab, a frame with no footer row at all."""
    run = agy.run
    state = {"done": False}

    def _run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        result = run(cmd, **kwargs)
        if "send-keys" in cmd and cmd[-1] == "BTab" and not state["done"]:
            state["done"] = True
            agy.overlay = _NO_FOOTER_PANE
            agy.timed.append((time.monotonic() - agy.started + 0.3, _overlay_clears))
        return result

    return _run


def test_no_press_without_the_idle_footer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _fast: None
) -> None:
    """Between presses, a frame with no idle footer stops the cycle like a running turn."""
    agy = _agy(tmp_path, _ADC_LOG)
    agy.run = _footer_disappears_on_first_btab(agy)  # type: ignore[method-assign]
    effective, notices = _launch(monkeypatch, agy, timeout_s=_UNTIL_DONE_S)
    assert [key for key, covered in agy.keys if covered] == []
    assert notices == []
    assert (effective, agy.mode) == ("auto", "auto")


def test_the_pane_key_lock_and_switch_stamp_die_with_their_users(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _fast: None
) -> None:
    """Nothing per-pane outlives the launch check and the user's switch that shared it."""
    import gc

    _user_switches_to_plan_during_the_checks_cycle(monkeypatch, tmp_path)
    gc.collect()
    assert ("/tmp/tmux.sock", "main") not in _mod._AGY_PANE_KEYS


def test_a_wedged_key_holder_costs_a_user_switch_a_refusal_not_a_hang(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _fast: None
) -> None:
    """The user's switch waits for the pane's keys at most its own timeout, then refuses."""
    from omnigent.harnesses.antigravity_native.bridge import write_tmux_target

    agy = _agy(tmp_path, _ADC_LOG)
    monkeypatch.setattr("subprocess.run", agy.run)
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/tmux.sock"), tmux_target="main")
    holder = _mod._agy_pane_keys("/tmp/tmux.sock", "main")
    assert holder.lock.acquire(timeout=1.0)
    try:
        began = time.monotonic()
        with pytest.raises(RuntimeError, match=_mod.AGY_INPUT_NOT_READY):
            _mod.inject_permission_mode(bridge_dir, mode="plan", timeout_s=0.2)
        assert time.monotonic() - began < 2.0
    finally:
        holder.lock.release()
    assert agy.keys == []


# --- third review round: a refused user switch, and a switch before the worker --


def _hold_the_pane_lock(monkeypatch: pytest.MonkeyPatch, agy: _FakeAgy) -> Any:
    """Another switch holds the pane's keys: the user's switch times out on the lock."""
    del monkeypatch
    holder = _mod._agy_pane_keys("/tmp/tmux.sock", "main")
    assert holder.lock.acquire(timeout=1.0)

    def _release() -> None:
        holder.lock.release()

    return _release


def _run_a_turn(monkeypatch: pytest.MonkeyPatch, agy: _FakeAgy) -> Any:
    """The first web turn runs: the user's idle check refuses with a running turn."""
    del monkeypatch
    agy.overlay = _RUNNING_PANE
    return lambda: _overlay_clears(agy)


def _open_a_menu(monkeypatch: pytest.MonkeyPatch, agy: _FakeAgy) -> Any:
    """An approval menu is open: the user's idle check refuses at once."""
    del monkeypatch
    agy.overlay = _APPROVAL_PANE
    return lambda: _overlay_clears(agy)


def _turn_lands_before_the_users_first_press(
    monkeypatch: pytest.MonkeyPatch, agy: _FakeAgy
) -> Any:
    """The user's idle check passes, then a turn lands: their cycle stops at press 0."""
    real = _mod._require_agy_prompt_for_keys

    def _require(socket_path: str, tmux_target: str, *, timeout_s: float) -> None:
        real(socket_path, tmux_target, timeout_s=timeout_s)
        if threading.current_thread() is threading.main_thread():
            agy.overlay = _RUNNING_PANE

    monkeypatch.setattr(_mod, "_require_agy_prompt_for_keys", _require)
    return lambda: _overlay_clears(agy)


@pytest.mark.parametrize(
    "refuse",
    [_hold_the_pane_lock, _run_a_turn, _open_a_menu, _turn_lands_before_the_users_first_press],
    ids=["lock-timeout", "turn-running", "menu-open", "stopped-at-press-0"],
)
def test_a_user_switch_that_typed_nothing_does_not_stand_the_check_down(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _fast: None, refuse: Any
) -> None:
    """The user asks for auto, is refused with nothing typed, and the check still lands auto.

    Standing down for a refused switch leaves agy in the default mode the ADC
    reset left it in, under an "auto" label: the original bug, back.
    """
    from omnigent.harnesses.antigravity_native.bridge import write_tmux_target

    agy = _agy(tmp_path, _ADC_LOG)
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/tmux.sock"), tmux_target="main")
    result: dict[str, Any] = {}
    check = threading.Thread(
        target=lambda: result.update(check=_launch(monkeypatch, agy, timeout_s=_UNTIL_DONE_S))
    )
    check.start()
    assert agy.captured.wait(5.0), "the launch check never read the pane"
    undo = refuse(monkeypatch, agy)
    try:
        with pytest.raises(RuntimeError):
            _mod.inject_permission_mode(bridge_dir, mode="auto", timeout_s=0.1)
    finally:
        undo()
    assert agy.keys == [], "the refused switch must have typed nothing"
    check.join(_UNTIL_DONE_S + 5.0)
    assert not check.is_alive()
    effective, notices = result["check"]
    assert notices == []
    assert (effective, agy.mode) == ("auto", "auto")


def test_a_switch_between_launch_and_the_checks_worker_is_kept(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _fast: None
) -> None:
    """The check is scheduled at launch; the user's switch to default lands before its
    worker thread starts. The switch is after launch, so it wins.
    """
    from omnigent.harnesses.antigravity_native.bridge import write_tmux_target
    from omnigent.runner.native import orchestration

    agy = _agy(
        tmp_path, [*_ADC_LOG, _glog("47.900000", "manager.go:1848", "SetCycleMode called: plan")]
    )
    agy.mode = "plan"
    monkeypatch.setattr("subprocess.run", agy.run)
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/tmux.sock"), tmux_target="main")
    server = _RecordingServer()
    # What orchestration hands asyncio.create_task at launch.
    check = orchestration._notice_if_agy_auto_mode_unavailable(
        session_id="sess-1",
        server_client=server,  # type: ignore[arg-type]
        terminal_launch_args=("--mode", "auto"),
        tmux_socket="/tmp/tmux.sock",
        tmux_target="main",
        log_file=agy.log_file,
        timeout_s=_UNTIL_DONE_S,
    )
    assert _mod.inject_permission_mode(bridge_dir, mode="default", timeout_s=1.0) == "default"
    user_keys = len(agy.keys)
    effective = asyncio.run(check)
    assert agy.keys[user_keys:] == []
    assert agy.mode == "default"
    assert effective != "auto"


# --- fourth review round: a switch straddling the claim, a user's pick of auto --


def _scheduled_check(agy: _FakeAgy, server: _RecordingServer) -> Any:
    """The check as orchestration hands it to ``create_task``: the claim is taken now."""
    from omnigent.runner.native import orchestration

    return orchestration._notice_if_agy_auto_mode_unavailable(
        session_id="sess-1",
        server_client=server,  # type: ignore[arg-type]
        terminal_launch_args=("--mode", "auto"),
        tmux_socket="/tmp/tmux.sock",
        tmux_target="main",
        log_file=agy.log_file,
        timeout_s=_UNTIL_DONE_S,
    )


def _tmux_bridge(tmp_path: Path) -> Path:
    from omnigent.harnesses.antigravity_native.bridge import write_tmux_target

    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/tmux.sock"), tmux_target="main")
    return bridge_dir


def test_a_switch_asked_before_the_claim_and_finished_after_it_is_kept(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _fast: None
) -> None:
    """The user's switch was asked before the launch claimed the pane but moved agy after.

    It finished after the claim, so it is the user's latest word: the check
    must not cycle default back to auto.
    """
    agy = _agy(
        tmp_path, [*_ADC_LOG, _glog("47.900000", "manager.go:1848", "SetCycleMode called: plan")]
    )
    agy.mode = "plan"
    monkeypatch.setattr("subprocess.run", agy.run)
    bridge_dir = _tmux_bridge(tmp_path)
    server = _RecordingServer()
    real = _mod._require_agy_prompt_for_keys
    scheduled: dict[str, Any] = {}

    def _require(socket_path: str, tmux_target: str, *, timeout_s: float) -> None:
        # The launch claims the pane while the user's switch is already under way.
        if "check" not in scheduled:
            scheduled["check"] = _scheduled_check(agy, server)
        real(socket_path, tmux_target, timeout_s=timeout_s)

    monkeypatch.setattr(_mod, "_require_agy_prompt_for_keys", _require)
    assert _mod.inject_permission_mode(bridge_dir, mode="default", timeout_s=1.0) == "default"
    user_keys = len(agy.keys)
    effective = asyncio.run(scheduled["check"])
    assert agy.keys[user_keys:] == []
    assert agy.mode == "default"
    assert effective != "auto"


def test_a_user_pick_of_auto_does_not_stand_the_check_down(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _fast: None
) -> None:
    """agy shows auto just before the ADC reset; the user picks auto (no key needed).

    Their pick asks for exactly what the check restores, so it must not stand
    the check down: after the reset, agy must end in auto again.
    """
    agy = _agy(tmp_path, _ADC_KEPT_AUTO)
    agy.mode = "auto"
    monkeypatch.setattr("subprocess.run", agy.run)
    bridge_dir = _tmux_bridge(tmp_path)
    server = _RecordingServer()
    check = _scheduled_check(agy, server)
    assert _mod.inject_permission_mode(bridge_dir, mode="auto", timeout_s=1.0) == "auto"
    assert agy.keys == []
    _agy_resets_to_default(agy)
    effective = asyncio.run(check)
    assert _notice_messages(server) == []
    assert (effective, agy.mode) == ("auto", "auto")


def test_a_later_pick_of_auto_re_arms_the_check(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _fast: None
) -> None:
    """The user picks plan, then auto, both before the ADC reset.

    Their latest word is auto, which is what the check restores: the earlier
    plan pick must not stand it down, or the reset leaves agy in default.
    """
    agy = _agy(tmp_path, _ADC_KEPT_AUTO)
    agy.mode = "auto"
    monkeypatch.setattr("subprocess.run", agy.run)
    bridge_dir = _tmux_bridge(tmp_path)
    server = _RecordingServer()
    check = _scheduled_check(agy, server)
    assert _mod.inject_permission_mode(bridge_dir, mode="plan", timeout_s=1.0) == "plan"
    assert _mod.inject_permission_mode(bridge_dir, mode="auto", timeout_s=1.0) == "auto"
    _agy_resets_to_default(agy)
    effective = asyncio.run(check)
    assert _notice_messages(server) == []
    assert (effective, agy.mode) == ("auto", "auto")


def test_a_refused_pick_of_auto_still_stands_the_check_down(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _fast: None
) -> None:
    """The user picks plan, then auto before sign-in, which agy refuses.

    The refused cycle still moved agy, and the server pins the mode it ended
    on. That is the user's latest word, so the check must type nothing after
    the reset: re-applying auto would leave agy in a mode the label does not
    name.
    """
    agy = _agy(tmp_path, _ADC_KEPT_AUTO)
    agy.cycle = ("default", "accept-edits", "plan")  # auto refused before sign-in
    monkeypatch.setattr("subprocess.run", agy.run)
    bridge_dir = _tmux_bridge(tmp_path)
    server = _RecordingServer()
    check = _scheduled_check(agy, server)
    assert _mod.inject_permission_mode(bridge_dir, mode="plan", timeout_s=1.0) == "plan"
    with pytest.raises(_mod.AgyPermissionModeRefused) as refused:
        _mod.inject_permission_mode(bridge_dir, mode="auto", timeout_s=1.0)
    assert refused.value.settled_mode != "auto"
    agy.cycle = _FakeAgy._CYCLE  # sign-in makes auto available
    _agy_resets_to_default(agy)
    user_keys = len(agy.keys)
    effective = asyncio.run(check)
    assert agy.keys[user_keys:] == []
    assert agy.mode != "auto"
    assert effective != "auto"


def _notice_messages(server: _RecordingServer) -> list[str]:
    return [
        str(body["data"]["item_data"]["message"])
        for body in server.posts
        if body.get("type") == "external_conversation_item"
    ]
