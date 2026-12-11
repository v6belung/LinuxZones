"""ZoneOverlay: incremental redraw, monitor fallback, geometry updates.

* Canvas items are built once per layout/geometry change; a highlight change
  restyles only the old and new zone (it used to delete-all-and-redraw, twice
  on every overlay open).
* A monitor with no explicitly assigned layout shows the active layout — the
  daemon already snapped to it there while the overlay drew nothing.

Uses a real (never mapped) Tk canvas; skipped when Tk can't initialise.
"""

import pytest

tk = pytest.importorskip("tkinter")
from tkinter import TclError

from linuxzones.overlay import ZoneOverlay, ACTIVE_COLOR, BORDER
from linuxzones.zones import Layout, MonitorInfo, Zone

HALVES = [Zone(0.0, 0.0, 0.5, 1.0, "L"), Zone(0.5, 0.0, 0.5, 1.0, "R")]
THIRDS = [Zone(0, 0, 1 / 3, 1, "a"), Zone(1 / 3, 0, 1 / 3, 1, "b"),
          Zone(2 / 3, 0, 1 / 3, 1, "c")]


@pytest.fixture(scope="module")
def tk_root():
    try:
        root = tk.Tk()
    except TclError as e:                      # pragma: no cover
        pytest.skip(f"Tk unavailable: {e}")
    root.withdraw()
    yield root
    root.destroy()


@pytest.fixture
def make_overlay(tk_root):
    made = []

    def _make(zones=HALVES, **kw):
        kw.setdefault("work_w", 1000)
        kw.setdefault("work_h", 1000)
        ov = ZoneOverlay(tk_root, zones, kw.pop("screen_w", 1000),
                         kw.pop("screen_h", 1000), **kw)
        made.append(ov)
        return ov
    yield _make
    for ov in made:
        ov.root.destroy()


def _fill(ov, key):
    return ov.canvas.itemcget(ov._items[key][0], "fill")


def _rects(ov):
    return [i for i in ov.canvas.find_all() if ov.canvas.type(i) == "rectangle"]


class DeleteSpy:
    def __init__(self, ov):
        self.calls = []
        real = ov.canvas.delete
        ov.canvas.delete = lambda *a: (self.calls.append(a), real(*a))[1]


def _visible(ov):
    """Pretend the overlay is shown without mapping a window on screen."""
    ov._visible = True
    return ov


# ─── incremental highlight ───────────────────────────────────────────────────

def test_build_creates_one_rect_and_label_per_zone(make_overlay):
    ov = make_overlay(THIRDS)
    assert len(ov._items) == 3
    assert len(_rects(ov)) == 3
    assert len(ov.canvas.find_all()) == 6


def test_highlight_restyles_without_redrawing(make_overlay):
    ov = _visible(make_overlay())
    items_before = set(ov.canvas.find_all())
    spy = DeleteSpy(ov)
    ov.highlight(0)
    ov.highlight(1)
    assert ("all",) not in spy.calls
    assert set(ov.canvas.find_all()) == items_before        # same items
    assert _fill(ov, (None, 1)) == ACTIVE_COLOR
    assert _fill(ov, (None, 0)) != ACTIVE_COLOR
    # Active zone gets the thicker, further-inset border.
    x0, y0, *_ = ov.canvas.coords(ov._items[(None, 1)][0])
    assert x0 == 500 + BORDER + 2 and y0 == BORDER + 2


def test_highlight_while_hidden_is_shown_correctly(make_overlay):
    """The daemon now sends the highlight BEFORE "show"."""
    ov = make_overlay()
    ov.highlight(1)
    assert _fill(ov, (None, 1)) == ACTIVE_COLOR


def test_highlight_on_dirty_overlay_applies_at_rebuild(make_overlay):
    ov = make_overlay()
    ov.update_zones(THIRDS)              # hidden → rebuild deferred
    assert ov._dirty
    ov.highlight(2)
    ov._rebuild()                         # what show() does first
    assert _fill(ov, (None, 2)) == ACTIVE_COLOR


def test_margin_strip_added_and_removed(make_overlay):
    ov = _visible(make_overlay())
    ov.highlight((0, 1))
    assert len(ov.canvas.find_withtag("strip")) == 1
    assert all(_fill(ov, k) != ACTIVE_COLOR for k in ov._items)
    ov.highlight(0)
    assert ov.canvas.find_withtag("strip") == ()
    assert _fill(ov, (None, 0)) == ACTIVE_COLOR


def test_clear_highlight(make_overlay):
    ov = _visible(make_overlay())
    ov.highlight(1)
    ov.highlight(None)
    assert all(_fill(ov, k) != ACTIVE_COLOR for k in ov._items)


def test_small_zone_drawn_above_large_one(make_overlay):
    big, small = Zone(0, 0, 1, 1, "big"), Zone(0.25, 0.25, 0.5, 0.5, "small")
    ov = make_overlay([small, big])
    order = ov.canvas.find_all()
    assert order.index(ov._items[(None, 1)][0]) < order.index(ov._items[(None, 0)][0])


# ─── multi-monitor ───────────────────────────────────────────────────────────

MONS = [MonitorInfo("A", 0, 0, 1000, 1000), MonitorInfo("B", 1000, 0, 1000, 1000)]


def test_unassigned_monitor_shows_active_layout(make_overlay):
    ov = make_overlay(HALVES, screen_w=2000, monitors=MONS,
                      monitor_layouts={"A": "thirds"},
                      layouts={"thirds": Layout("thirds", THIRDS)})
    keys = set(ov._items)
    assert {("A", 0), ("A", 1), ("A", 2)} <= keys          # assigned layout
    assert {("B", 0), ("B", 1)} <= keys                    # fallback: active
    # B's zones are drawn at B's origin.
    assert ov._items[("B", 1)][2][0] == 1000 + 500


def test_multi_highlight_targets_the_right_monitor(make_overlay):
    ov = _visible(make_overlay(HALVES, screen_w=2000, monitors=MONS))
    ov.highlight(1, monitor_name="B")
    assert _fill(ov, ("B", 1)) == ACTIVE_COLOR
    assert _fill(ov, ("A", 1)) != ACTIVE_COLOR


def test_multi_margin_strip_on_unassigned_monitor(make_overlay):
    ov = _visible(make_overlay(HALVES, screen_w=2000, monitors=MONS))
    ov.highlight((0, 1), monitor_name="B")
    [strip] = ov.canvas.find_withtag("strip")
    x0, *_ = ov.canvas.coords(strip)
    assert 1000 + 500 - 10 == x0


# ─── geometry updates ────────────────────────────────────────────────────────

def test_unchanged_geometry_does_not_rebuild(make_overlay):
    ov = _visible(make_overlay())
    spy = DeleteSpy(ov)
    ov.update_screen_geometry(1000, 1000, 0, 0, 1000, 1000, monitors=[])
    assert spy.calls == []


def test_hotplug_switches_to_multi_monitor(make_overlay):
    ov = _visible(make_overlay())
    ov.update_screen_geometry(2000, 1000, 0, 0, 2000, 1000, monitors=MONS)
    assert ov._multi is True
    assert ("B", 0) in ov._items and (None, 0) not in ov._items
    ov.update_screen_geometry(1000, 1000, 0, 0, 1000, 1000, monitors=MONS[:1])
    assert ov._multi is False
    assert (None, 0) in ov._items


def test_work_area_change_rescales_zones(make_overlay):
    ov = _visible(make_overlay())
    ov.update_screen_geometry(1000, 1000, 0, 0, 800, 600)
    assert ov._items[(None, 1)][2] == (400, 0, 400, 600)
