"""Snap latency: skip needless un-maximize; exit the read-back early only when safe.

``_apply_zone`` used to sleep 40 ms un-maximising every window and a fixed
SNAP_RETRY_GAP before reading the geometry back, so every snap paid ~100 ms
of pure waiting.  Now:

* the un-maximize message + settle sleep happen only when _NET_WM_STATE says
  the window is maximised (or the state is unreadable — old behaviour);
* ordinary windows are polled every SNAP_POLL and the loop exits as soon as
  they fill;
* windows whose resize increments were cleared, or which were just
  un-maximised, keep the full SNAP_RETRY_GAP settle per pass — that is the
  verified fix for the VTE hint-re-assertion race (see CLAUDE.md).

A fake clock replaces time.sleep/time.monotonic so these run instantly.
"""

from types import SimpleNamespace

import pytest

import linuxzones.daemon as daemon_mod
from linuxzones.daemon import (P_RESIZE_INC, SNAP_POLL, SNAP_RETRIES,
                               SNAP_RETRY_GAP, UNMAX_SETTLE)
from linuxzones.zones import Zone

A_FRAME, A_GTK, A_STATE, A_MAX_H, A_MAX_V, A_MOVERESIZE = 101, 102, 103, 104, 105, 106

ZONE = Zone(0.0, 0.0, 0.5, 1.0)   # 500×1000 in the 1000×1000 box below
CW, CH = 500, 1000


class FakeClock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def sleep(self, s):
        self.sleeps.append(round(s, 6))
        self.now += s

    def monotonic(self):
        return self.now


class FakeWin:
    """Window whose geometry 'fills' a given number of polls after a resize."""

    def __init__(self, *, maximized=False, state_readable=True,
                 inc_passes=0, fill_after=1, never_fill=False,
                 cleared_inc=(0, 0)):
        self.id = 0x42
        self.maximized = maximized
        self.state_readable = state_readable
        self.inc_passes = inc_passes      # passes on which increments are present
        self.fill_after = fill_after      # geometry reads after resize until full
        self.never_fill = never_fill
        self.reads_since_resize = 0
        self.hints_reads = 0
        self.cleared_inc = cleared_inc    # inc fields once the flag is off

    # -- properties -----------------------------------------------------
    def get_full_property(self, atom, _type):
        if atom == A_STATE:
            if not self.state_readable:
                raise RuntimeError("BadWindow")
            vals = [A_MAX_H, A_MAX_V] if self.maximized else []
            return SimpleNamespace(value=vals)
        return None                       # no frame / GTK extents

    def get_wm_normal_hints(self):
        self.hints_reads += 1
        present = self.hints_reads <= self.inc_passes
        return SimpleNamespace(
            flags=P_RESIZE_INC if present else 0,
            width_inc=9 if present else self.cleared_inc[0],
            height_inc=19 if present else self.cleared_inc[1],
            min_width=0, min_height=0, max_width=0, max_height=0,
            min_aspect=None, max_aspect=None,
            base_width=0, base_height=0, win_gravity=0)

    def set_wm_normal_hints(self, **kw):
        self.__dict__.setdefault("hint_writes", []).append(kw)

    def get_geometry(self):
        self.reads_since_resize += 1
        full = (not self.never_fill and
                self.reads_since_resize >= self.fill_after)
        return SimpleNamespace(width=CW if full else CW - 30,
                               height=CH if full else CH - 19)


@pytest.fixture
def clock(monkeypatch):
    c = FakeClock()
    monkeypatch.setattr(daemon_mod.time, "sleep", c.sleep)
    monkeypatch.setattr(daemon_mod.time, "monotonic", c.monotonic)
    return c


@pytest.fixture
def snapper(make_daemon, monkeypatch):
    """Daemon wired for _apply_zone with a recording resize stub."""
    # Real Xlib ClientMessage packing needs a real window resource.
    monkeypatch.setattr(daemon_mod.xevent, "ClientMessage",
                        lambda **kw: SimpleNamespace(**kw))

    def _build(win):
        d = make_daemon()
        d._a_frame_extents, d._a_gtk_frame_extents = A_FRAME, A_GTK
        d._a_net_wm_state, d._a_max_h, d._a_max_v = A_STATE, A_MAX_H, A_MAX_V
        d._a_moveresize = A_MOVERESIZE
        d.ctrl_dpy = SimpleNamespace(sync=lambda: None)
        d.sent = []
        d.root = SimpleNamespace(send_event=lambda ev, event_mask: d.sent.append(ev))
        d.resizes = 0

        def fake_apply_geometry(w, *_a):
            d.resizes += 1
            w.reads_since_resize = 0
            return "wmctrl"
        d._apply_geometry = fake_apply_geometry
        return d
    return _build


def run(snapper, win):
    d = snapper(win)
    d._apply_zone(win, ZONE, 0, 0, 1000, 1000)
    return d


# ─── un-maximize ──────────────────────────────────────────────────────────────

def test_unmaximized_window_skips_unmaximize_and_its_sleep(snapper, clock):
    d = run(snapper, FakeWin(maximized=False))
    assert d.sent == []
    assert UNMAX_SETTLE not in clock.sleeps


def test_maximized_window_is_unmaximized(snapper, clock):
    d = run(snapper, FakeWin(maximized=True))
    [ev] = d.sent
    assert ev.client_type == A_STATE
    action, a1, a2 = ev.data[1][:3]
    assert (action, a1, a2) == (0, A_MAX_H, A_MAX_V)   # 0 = _NET_WM_STATE_REMOVE
    assert clock.sleeps[0] == UNMAX_SETTLE


def test_unreadable_state_falls_back_to_unmaximizing(snapper, clock):
    d = run(snapper, FakeWin(state_readable=False))
    assert len(d.sent) == 1
    assert clock.sleeps[0] == UNMAX_SETTLE


def test_absent_state_property_means_not_maximized(snapper, clock):
    win = FakeWin()
    win.get_full_property = lambda atom, _t: None
    d = run(snapper, win)
    assert d.sent == []


# ─── read-back: fast path for ordinary windows ────────────────────────────────

def test_ordinary_window_exits_after_one_poll(snapper, clock):
    d = run(snapper, FakeWin(fill_after=1))
    assert d.resizes == 1
    assert sum(clock.sleeps) == pytest.approx(SNAP_POLL)
    assert sum(clock.sleeps) < SNAP_RETRY_GAP


def test_ordinary_window_slow_to_fill_exits_when_it_fills(snapper, clock):
    d = run(snapper, FakeWin(fill_after=3))
    assert d.resizes == 1
    assert sum(clock.sleeps) == pytest.approx(3 * SNAP_POLL)


def test_window_that_never_fills_retries_with_bounded_waits(snapper, clock):
    d = run(snapper, FakeWin(never_fill=True))
    assert d.resizes == SNAP_RETRIES
    # Each pass waits at most ~SNAP_RETRY_GAP (+ one poll of overshoot).
    assert sum(clock.sleeps) <= SNAP_RETRIES * (SNAP_RETRY_GAP + SNAP_POLL) + 1e-9


# ─── read-back: full settle where the VTE race lives ─────────────────────────

def test_terminal_with_increments_waits_full_gap_even_if_filled(snapper, clock):
    d = run(snapper, FakeWin(inc_passes=1, fill_after=1))
    assert d.resizes == 1
    assert clock.sleeps == [SNAP_RETRY_GAP]


def test_terminal_cleared_by_earlier_snap_still_waits_full_gap(snapper, clock):
    # Regression found live: once an earlier snap has cleared the flag, a VTE
    # terminal looked "filled" ~10 ms after the resize, then re-asserted its
    # increments and shrank back by a cell.  Its preserved increment values
    # (flag off, inc > 1) must keep it on the full-settle path.
    d = run(snapper, FakeWin(inc_passes=0, cleared_inc=(9, 19), fill_after=1))
    assert d.resizes == 1
    assert clock.sleeps == [SNAP_RETRY_GAP]


def test_one_px_increment_window_uses_fast_path(snapper, clock):
    # Tk sets PResizeInc with inc=(1,1): no rounding, nothing to race.
    win = FakeWin(fill_after=1)
    win.get_wm_normal_hints = lambda: SimpleNamespace(
        flags=P_RESIZE_INC, width_inc=1, height_inc=1,
        min_width=0, min_height=0, max_width=0, max_height=0,
        min_aspect=None, max_aspect=None, base_width=0, base_height=0,
        win_gravity=0)
    run(snapper, win)
    assert sum(clock.sleeps) == pytest.approx(SNAP_POLL)
    # The flag is still cleared (unchanged behaviour) …
    [w] = win.hint_writes
    assert not (w["flags"] & P_RESIZE_INC)


def test_clearing_keeps_original_increment_values(snapper, clock):
    # Only the flag is dropped; the values stay as the "uses increments"
    # marker (the WM ignores them while the flag is off, per ICCCM).
    win = FakeWin(inc_passes=1, fill_after=1)
    run(snapper, win)
    [w] = win.hint_writes
    assert not (w["flags"] & P_RESIZE_INC)
    assert (w["width_inc"], w["height_inc"]) == (9, 19)


def test_unreadable_hints_take_the_full_settle_path(snapper, clock):
    win = FakeWin(fill_after=1)
    def boom():
        raise RuntimeError("BadWindow")
    win.get_wm_normal_hints = boom
    run(snapper, win)
    assert clock.sleeps == [SNAP_RETRY_GAP]


def test_window_without_normal_hints_uses_fast_path(snapper, clock):
    win = FakeWin(fill_after=1)
    win.get_wm_normal_hints = lambda: None
    run(snapper, win)
    assert sum(clock.sleeps) == pytest.approx(SNAP_POLL)


def test_full_settle_is_sticky_after_increments_cleared_once(snapper, clock):
    # Increments present only on pass 1; pass 2 must still settle fully, since
    # the toolkit may re-assert them at any time after we first cleared them.
    win = FakeWin(inc_passes=1, never_fill=True)
    d = run(snapper, win)
    assert d.resizes == SNAP_RETRIES
    assert clock.sleeps == [SNAP_RETRY_GAP] * SNAP_RETRIES


def test_just_unmaximized_window_waits_full_gap(snapper, clock):
    # A maximised terminal temporarily drops its increments, so "no
    # increments seen" must not enable the fast path right after un-maximise.
    d = run(snapper, FakeWin(maximized=True, fill_after=1))
    assert clock.sleeps == [UNMAX_SETTLE, SNAP_RETRY_GAP]
    assert d.resizes == 1


def test_geometry_read_failure_stops_the_loop(snapper, clock):
    win = FakeWin()
    def boom():
        raise RuntimeError("BadDrawable")
    win.get_geometry = boom
    d = run(snapper, win)
    assert d.resizes == 1
