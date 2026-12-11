"""Byte-level filter tests for ZoneDaemon._record_callback.

The pre-parse fast path drops uninteresting events by inspecting only their
first bytes.  Motion is needed only while the overlay is up (drag detection is
done on the trigger press, see _promote_drag — an earlier version that relied
on motion for it broke when motion was filtered at BUTTON1_DOWN).  Key events
are filtered by keycode (byte 1).  These tests pin down *exactly* which events
the filter forwards to `_handle` in each state, without a real X server.

`_record_callback` calls ``rq.EventField(None).parse_binary_value(...)`` to
decode each 32-byte event.  We monkeypatch that parser with a fake that simply
consumes 32 bytes and yields a sentinel, so we can assert purely on whether the
filter *chose* to parse-and-handle an event or skip it.
"""

from types import SimpleNamespace

import Xlib.X as X
import Xlib.ext.record as record
import Xlib.protocol.rq as rq

from linuxzones.daemon import _State


# Core X event type numbers (first byte of each RECORD event record).
KEY_PRESS    = X.KeyPress       # 2
KEY_RELEASE  = X.KeyRelease     # 3
BUTTON_PRESS = X.ButtonPress    # 4
MOTION       = X.MotionNotify   # 6


class _FakeParser:
    """Stands in for rq.EventField: consumes one 32-byte event record."""
    def __init__(self, *_a, **_k):
        pass

    def parse_binary_value(self, data, _display, _fmt, _parent):
        return SimpleNamespace(type=data[0] & 0x7f), data[32:]


def _reply(*event_type_bytes, keycode=0):
    """Build a RECORD reply whose data is a run of 32-byte event records.

    Byte 1 (``detail``) is set to ``keycode`` for every record.
    """
    blob = b"".join(bytes([t, keycode]) + bytes(30) for t in event_type_bytes)
    return SimpleNamespace(category=record.FromServer,
                           client_swapped=False, data=blob)


def _run_callback(monkeypatch, daemon, reply):
    """Invoke _record_callback with the parser stubbed; return handled events."""
    monkeypatch.setattr(rq, "EventField", _FakeParser)
    handled = []
    daemon._handle = lambda ev: handled.append(ev.type)
    daemon._record_callback(reply)
    return handled


# --------------------------------------------------- motion forwarding by state

def test_motion_dropped_in_button1_down(make_daemon, monkeypatch):
    """Drag detection no longer needs motion (it is judged on the trigger
    press), so motion before the overlay is pure noise."""
    d = make_daemon(state=_State.BUTTON1_DOWN)
    assert _run_callback(monkeypatch, d, _reply(MOTION)) == []


def test_motion_dropped_while_dragging_without_overlay(make_daemon, monkeypatch):
    d = make_daemon(state=_State.DRAGGING)
    assert _run_callback(monkeypatch, d, _reply(MOTION)) == []


def test_motion_forwarded_while_overlay_active(make_daemon, monkeypatch):
    d = make_daemon(state=_State.OVERLAY_ACTIVE)
    assert _run_callback(monkeypatch, d, _reply(MOTION)) == [MOTION]


def test_motion_filtered_when_idle(make_daemon, monkeypatch):
    d = make_daemon(state=_State.IDLE)
    assert _run_callback(monkeypatch, d, _reply(MOTION)) == []


def test_consecutive_motions_coalesced_to_last(make_daemon, monkeypatch):
    d = make_daemon(state=_State.OVERLAY_ACTIVE)
    assert _run_callback(monkeypatch, d,
                         _reply(MOTION, MOTION, MOTION)) == [MOTION]


def test_motion_before_a_button_event_is_not_coalesced(make_daemon, monkeypatch):
    """The motion right before a B3 release decides the highlighted (= snap)
    zone, so only *consecutive* motions may be collapsed."""
    d = make_daemon(state=_State.OVERLAY_ACTIVE)
    handled = _run_callback(monkeypatch, d,
                            _reply(MOTION, MOTION, X.ButtonRelease, MOTION))
    assert handled == [MOTION, X.ButtonRelease, MOTION]


# --------------------------------------------------- button events always pass

def test_button_press_always_forwarded(make_daemon, monkeypatch):
    d = make_daemon(state=_State.IDLE)
    assert _run_callback(monkeypatch, d, _reply(BUTTON_PRESS)) == [BUTTON_PRESS]


# --------------------------------------------------- keyboard gated by feature + keycode

MOD_KC, ARROW_KC, OTHER_KC = 50, 113, 38     # 50 = the fixture's modifier


def test_keyboard_filtered_when_modifier_disabled(make_daemon, monkeypatch):
    d = make_daemon(state=_State.DRAGGING, mod_snap=False)
    assert _run_callback(monkeypatch, d, _reply(KEY_PRESS, KEY_RELEASE,
                                                keycode=MOD_KC)) == []


def test_modifier_key_forwarded_when_modifier_enabled(make_daemon, monkeypatch):
    d = make_daemon(state=_State.DRAGGING, mod_snap=True)
    handled = _run_callback(monkeypatch, d, _reply(KEY_PRESS, KEY_RELEASE,
                                                   keycode=MOD_KC))
    assert handled == [KEY_PRESS, KEY_RELEASE]


def test_other_keys_dropped_before_parsing(make_daemon, monkeypatch):
    """Ordinary typing never reaches the (slow) parser."""
    d = make_daemon(state=_State.DRAGGING, mod_snap=True)
    d._kbd_move = True
    d._arrow_keycodes = {ARROW_KC: "left"}
    assert _run_callback(monkeypatch, d, _reply(KEY_PRESS, KEY_RELEASE,
                                                keycode=OTHER_KC)) == []


def test_arrow_keys_forwarded_only_with_kbd_move(make_daemon, monkeypatch):
    d = make_daemon(state=_State.IDLE, mod_snap=True)
    d._arrow_keycodes = {ARROW_KC: "left"}
    assert _run_callback(monkeypatch, d, _reply(KEY_PRESS, keycode=ARROW_KC)) == []
    d._kbd_move = True
    assert _run_callback(monkeypatch, d,
                         _reply(KEY_PRESS, keycode=ARROW_KC)) == [KEY_PRESS]


# --------------------------------------------------- mixed packet ordering

def test_mixed_packet_forwards_correct_subset_when_idle(make_daemon, monkeypatch):
    """A packet with motion + button at IDLE: drop the motion, keep the button."""
    d = make_daemon(state=_State.IDLE, mod_snap=False)
    handled = _run_callback(monkeypatch, d,
                            _reply(MOTION, BUTTON_PRESS, MOTION))
    assert handled == [BUTTON_PRESS]


def test_mixed_packet_forwards_all_relevant_in_overlay(make_daemon, monkeypatch):
    d = make_daemon(state=_State.OVERLAY_ACTIVE, mod_snap=False)
    handled = _run_callback(monkeypatch, d,
                            _reply(MOTION, BUTTON_PRESS, MOTION))
    assert handled == [MOTION, BUTTON_PRESS, MOTION]


# --------------------------------------------------- reply guards

def test_non_server_category_ignored(make_daemon, monkeypatch):
    d = make_daemon(state=_State.OVERLAY_ACTIVE)
    reply = SimpleNamespace(category=record.FromClient,
                            client_swapped=False, data=bytes([MOTION]) + bytes(31))
    assert _run_callback(monkeypatch, d, reply) == []


def test_short_trailing_bytes_ignored(make_daemon, monkeypatch):
    """A truncated (<32 byte) trailing record must not raise or be handled."""
    d = make_daemon(state=_State.OVERLAY_ACTIVE)
    reply = SimpleNamespace(category=record.FromServer,
                            client_swapped=False,
                            data=bytes([MOTION]) + bytes(10))   # only 11 bytes
    assert _run_callback(monkeypatch, d, reply) == []
