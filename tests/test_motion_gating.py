"""Motion is recorded only while the overlay is up; geometry refreshes on use.

Before: the RECORD range always included MotionNotify, so every mouse move on
the desktop woke the daemon (≈0.2% CPU, constantly).  Now:

* the range is ButtonPress..ButtonRelease (plus keys when a keyboard feature
  is on); ``_set_motion`` switches MotionNotify in via RecordRegisterClients
  on the live context when the overlay opens and out when it closes;
* BUTTON1_DOWN → DRAGGING is judged on the trigger press (B3/modifier) from
  that event's own pointer position (``_promote_drag``);
* ``_refresh_geometry`` re-reads screen / work area / monitors when the
  overlay opens and on a keyboard move, sending ("geometry", …) on change.
"""

from types import SimpleNamespace

import pytest
import Xlib.X as X
import Xlib.ext.record as record

import linuxzones.daemon as daemon_mod
from linuxzones.daemon import _State, DRAG_THRESHOLD
from linuxzones.zones import MonitorInfo
from conftest import make_event, drain


class FakeCtrl:
    """ctrl_dpy stand-in recording RECORD range changes."""

    def __init__(self):
        self.registered = []
        self.flushes = 0

    def record_register_clients(self, ctx, header, clients, ranges):
        self.registered.append((ctx, header, clients, ranges))

    def flush(self):
        self.flushes += 1


def _last_event(spec):
    return spec["device_events"][1]


# ─── _record_spec / _set_motion ──────────────────────────────────────────────

def test_spec_excludes_motion_by_default(make_daemon):
    d = make_daemon()
    assert _last_event(d._record_spec()) == X.ButtonRelease


def test_spec_includes_motion_when_on(make_daemon):
    d = make_daemon()
    d._motion_on = True
    assert _last_event(d._record_spec()) == X.MotionNotify


def test_set_motion_registers_new_range_on_live_context(make_daemon):
    d = make_daemon()
    d.ctrl_dpy = FakeCtrl()
    d._ctx = 0xC0
    d._set_motion(True)
    [(ctx, _h, clients, [spec])] = d.ctrl_dpy.registered
    assert ctx == 0xC0 and clients == [record.AllClients]
    assert _last_event(spec) == X.MotionNotify
    assert d.ctrl_dpy.flushes == 1

    d._set_motion(False)
    assert _last_event(d.ctrl_dpy.registered[-1][3][0]) == X.ButtonRelease


def test_set_motion_is_noop_when_unchanged(make_daemon):
    d = make_daemon()
    d.ctrl_dpy = FakeCtrl()
    d._ctx = 0xC0
    d._set_motion(False)
    assert d.ctrl_dpy.registered == []


def test_set_motion_without_context_only_sets_flag(make_daemon):
    d = make_daemon()
    d.ctrl_dpy = FakeCtrl()
    d._set_motion(True)
    assert d._motion_on is True
    assert d.ctrl_dpy.registered == []


def test_keyboard_range_kept_when_motion_toggles(make_daemon):
    d = make_daemon(mod_snap=True)
    d._motion_on = True
    assert d._record_spec()["device_events"] == (X.KeyPress, X.MotionNotify)


# ─── full flow without any motion before the overlay ─────────────────────────

def _live(d):
    d.ctrl_dpy = FakeCtrl()
    d._ctx = 0xC0
    d._press_on_frame = True
    return d


def test_drag_snap_flow_with_motion_only_during_overlay(make_daemon):
    d = _live(make_daemon())
    d._managed_window_at = lambda: SimpleNamespace(id=1)

    # B1 press on a title bar, then — with NO motion events — B3 far away.
    d._handle(make_event(X.ButtonPress, detail=1, root_x=100, root_y=100))
    d._press_on_frame = True
    assert d._motion_on is False
    d._handle(make_event(X.ButtonPress, detail=3, root_x=300, root_y=100))
    assert d._state == _State.OVERLAY_ACTIVE
    assert d._motion_on is True                       # subscribed now

    d._handle(make_event(X.MotionNotify, root_x=900, root_y=100))
    assert d._last_zone == 1

    d._handle(make_event(X.ButtonRelease, detail=3, root_x=900, root_y=100))
    assert d._snap_calls == [1]
    assert d._motion_on is False                      # dropped again
    ranges = [_last_event(r[3][0]) for r in d.ctrl_dpy.registered]
    assert ranges == [X.MotionNotify, X.ButtonRelease]


def test_modifier_flow_toggles_motion(make_daemon):
    d = _live(make_daemon(mod_snap=True))
    d._handle(make_event(X.ButtonPress, detail=1, root_x=100, root_y=100))
    d._press_on_frame = True
    d._handle(make_event(X.KeyPress, detail=50, root_x=400, root_y=100, time=5))
    assert d._state == _State.OVERLAY_ACTIVE and d._motion_on is True
    d._b1_held = True
    d._handle(make_event(X.KeyRelease, detail=50, root_x=400, root_y=100, time=9))
    assert d._motion_on is False
    assert d._snap_calls == [0]


def test_trigger_near_start_but_window_moved_still_counts_as_drag(make_daemon):
    """A drag that wandered and came back near its start point: the pointer
    distance is small, but the window moved — still a window drag."""
    d = _live(make_daemon(state=_State.BUTTON1_DOWN))
    d._btn1_x, d._btn1_y = 100, 100
    d._drag_win = SimpleNamespace(id=1)
    d._drag_geom = (0, 0, 500, 500)
    d._abs_geometry = lambda win: (40, 0, 500, 500)    # moved 40 px
    d._handle(make_event(X.ButtonPress, detail=3, root_x=102, root_y=101))
    assert d._state == _State.OVERLAY_ACTIVE


def test_trigger_with_unknown_geometry_near_start_is_not_a_drag(make_daemon):
    d = _live(make_daemon(state=_State.BUTTON1_DOWN))
    d._btn1_x, d._btn1_y = 100, 100
    d._handle(make_event(X.ButtonPress, detail=3, root_x=102, root_y=101))
    assert d._state == _State.BUTTON1_DOWN
    assert d._motion_on is False


def test_highlight_is_sent_before_show(make_daemon):
    d = _live(make_daemon(state=_State.DRAGGING))
    d._handle(make_event(X.ButtonPress, detail=3, root_x=800, root_y=100))
    msgs = drain(d.ui_queue)
    assert msgs.index(("highlight", 1, None)) < msgs.index(("show",))


def test_b1_release_during_overlay_keeps_motion(make_daemon):
    """B1 let go while the overlay is up: the B3 release still snaps, so the
    overlay (and motion) must stay until then."""
    d = _live(make_daemon(state=_State.DRAGGING))
    d._handle(make_event(X.ButtonPress, detail=3, root_x=100, root_y=100))
    d._handle(make_event(X.ButtonRelease, detail=1, root_x=100, root_y=100))
    assert d._state == _State.OVERLAY_ACTIVE and d._motion_on is True


# ─── _refresh_geometry ───────────────────────────────────────────────────────

@pytest.fixture
def geo_daemon(make_daemon, monkeypatch):
    d = make_daemon()
    del d._refresh_geometry                 # use the real method
    state = {"size": (1000, 1000), "work": (0, 0, 1000, 960),
             "mons": [MonitorInfo("A", 0, 0, 1000, 1000)]}
    d.root = SimpleNamespace(get_geometry=lambda: SimpleNamespace(
        width=state["size"][0], height=state["size"][1]))
    d._get_work_area = lambda: state["work"]
    calls = []

    def fake_get_monitors(dpy, size, cache):
        calls.append((dpy, size, cache))
        return list(state["mons"])
    monkeypatch.setattr(daemon_mod, "get_monitors", fake_get_monitors)
    return d, state, calls


def test_refresh_sends_geometry_once_then_only_on_change(geo_daemon):
    d, state, calls = geo_daemon
    d._refresh_geometry()
    [msg] = drain(d.ui_queue)
    assert msg == ("geometry", 1000, 1000, (0, 0, 1000, 960),
                   [MonitorInfo("A", 0, 0, 1000, 1000)])
    d._refresh_geometry()
    assert drain(d.ui_queue) == []                     # unchanged → silent
    # Reuses ctrl_dpy and the atom-name cache (no new connection).
    assert calls[0][0] is d.ctrl_dpy and calls[0][2] is d._atom_names


def test_refresh_picks_up_monitor_hotplug(geo_daemon):
    d, state, _ = geo_daemon
    d._refresh_geometry()
    drain(d.ui_queue)
    state["size"] = (2000, 1000)
    state["mons"] = [MonitorInfo("A", 0, 0, 1000, 1000),
                     MonitorInfo("B", 1000, 0, 1000, 1000)]
    d._refresh_geometry()
    [msg] = drain(d.ui_queue)
    assert msg[1:3] == (2000, 1000) and len(msg[4]) == 2
    assert d._multi is True and d.screen_w == 2000
    # Unplug again → back to single-monitor mode.
    state["mons"] = [MonitorInfo("A", 0, 0, 1000, 1000)]
    d._refresh_geometry()
    assert d._multi is False


def test_refresh_survives_x_errors(geo_daemon, monkeypatch):
    d, state, _ = geo_daemon
    def boom(*_a):
        raise RuntimeError("BadImplementation")
    d.root = SimpleNamespace(get_geometry=boom)
    monkeypatch.setattr(daemon_mod, "get_monitors", boom)
    d._monitors = [MonitorInfo("A", 0, 0, 1000, 1000)]
    d._refresh_geometry()                               # must not raise
    assert d._monitors == [MonitorInfo("A", 0, 0, 1000, 1000)]


def test_overlay_open_refreshes_geometry_before_resolving_zone(make_daemon):
    d = _live(make_daemon(state=_State.DRAGGING))
    order = []
    d._refresh_geometry = lambda: order.append("refresh")
    real_zone_at = d._zone_at
    d._zone_at = lambda x, y: (order.append("zone"), real_zone_at(x, y))[1]
    d._handle(make_event(X.ButtonPress, detail=3, root_x=100, root_y=100))
    assert order == ["refresh", "zone"]


# ─── get_monitors with a shared connection ───────────────────────────────────

def test_get_monitors_reuses_display_and_caches_names(monkeypatch):
    from Xlib.ext import randr
    from linuxzones import zones
    lookups = []
    mons = [SimpleNamespace(name=7, x=0, y=0, width_in_pixels=800, height_in_pixels=600)]
    monkeypatch.setattr(randr, "get_monitors",
                        lambda root, active: SimpleNamespace(monitors=mons))
    dpy = SimpleNamespace(
        screen=lambda: SimpleNamespace(root=None, width_in_pixels=1, height_in_pixels=1),
        get_atom_name=lambda a: lookups.append(a) or "DP-1",
        close=lambda: pytest.fail("must not close a borrowed display"))
    cache = {}
    assert zones.get_monitors(dpy, None, cache) == [MonitorInfo("DP-1", 0, 0, 800, 600)]
    assert zones.get_monitors(dpy, None, cache)[0].name == "DP-1"
    assert lookups == [7]                       # second call hit the cache


def test_get_monitors_fallback_uses_given_screen_size(monkeypatch):
    from Xlib.ext import randr
    from linuxzones import zones
    def boom(*_a):
        raise RuntimeError("no RandR")
    monkeypatch.setattr(randr, "get_monitors", boom)
    dpy = SimpleNamespace(
        screen=lambda: SimpleNamespace(root=None, width_in_pixels=1, height_in_pixels=1),
        close=lambda: None)
    assert zones.get_monitors(dpy, (2560, 1440)) == [MonitorInfo("screen", 0, 0, 2560, 1440)]


# ─── in-app drop without a source PID (item: never grab an unrelated window) ──

def test_drop_without_source_pid_never_takes_a_new_window(make_daemon, monkeypatch):
    d = make_daemon()
    src = SimpleNamespace(id=0x100)
    d._drag_win, d._drag_geom = src, (10, 10, 800, 600)
    d._abs_geometry = lambda win: (10, 10, 800, 600)    # source never moves
    d._client_ids = lambda: [0x100, 0x200]               # 0x200 is new
    d._wm_pid = lambda win: None
    d.ctrl_dpy = SimpleNamespace(
        create_resource_object=lambda kind, wid: SimpleNamespace(id=wid))
    t = {"now": 0.0}
    monkeypatch.setattr(daemon_mod.time, "monotonic", lambda: t["now"])
    monkeypatch.setattr(daemon_mod.time, "sleep",
                        lambda s: t.__setitem__("now", t["now"] + s))
    assert d._await_drop_window({0x100}, None, src) is None


def test_drop_without_source_pid_still_snaps_wireframe_move(make_daemon):
    d = make_daemon()
    src = SimpleNamespace(id=0x100)
    d._drag_win, d._drag_geom = src, (10, 10, 800, 600)
    d._abs_geometry = lambda win: (400, 300, 800, 600)  # moved on release
    d._client_ids = lambda: [0x100, 0x200]
    assert d._await_drop_window({0x100}, None, src) is src
