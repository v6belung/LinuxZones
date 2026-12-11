import tkinter as tk
from typing import Dict, List, Optional, Tuple, Union

from .zones import Zone, MonitorInfo, Layout, label_anchor

ZONE_COLORS = ["#4a90d9", "#7b68ee", "#48c774", "#ff9f43", "#ff6b35", "#e84393"]
ACTIVE_COLOR = "#ffffff"
BORDER = 4
LABEL_FONT = ("sans-serif", 13, "bold")


class ZoneOverlay:
    """Full-screen transparent Toplevel that draws zone rectangles.

    Must be created with a tk.Tk master — it is a Toplevel, not a root window.
    The parent application owns the mainloop and calls show/hide/highlight
    directly; there is no internal queue or pump here.

    Multi-monitor: when monitors + per-monitor layout info are provided the
    overlay spans the full virtual screen and draws each monitor's zones at
    their correct absolute canvas positions.  In single-monitor mode the
    behaviour is identical to the original implementation.
    """

    def __init__(
        self,
        master: tk.Tk,
        zones: List[Zone],
        screen_w: int,
        screen_h: int,
        opacity: float = 0.5,
        work_x: int = 0,
        work_y: int = 0,
        work_w: int = 0,
        work_h: int = 0,
        monitors: Optional[List[MonitorInfo]] = None,
        monitor_layouts: Optional[Dict[str, str]] = None,
        layouts: Optional[Dict[str, "Layout"]] = None,
    ):
        self._opacity  = max(0.1, min(0.9, opacity))
        self.screen_w  = screen_w
        self.screen_h  = screen_h
        self.work_x    = work_x
        self.work_y    = work_y
        self.work_w    = work_w if work_w > 0 else screen_w
        self.work_h    = work_h if work_h > 0 else screen_h

        # Multi-monitor state
        self._monitors:        List[MonitorInfo]  = list(monitors or [])
        self._monitor_layouts: Dict[str, str]     = monitor_layouts or {}
        self._layouts:         Dict[str, "Layout"] = layouts or {}
        self._multi           = bool(self._monitors and len(self._monitors) > 1)

        # Single-monitor fallback zones (used when _multi is False)
        self.zones = zones

        # Active highlight: (monitor_name, zone_key) in multi mode,
        # or just zone_key (int / tuple / None) in single mode.
        self.active_zone: Optional[Union[int, Tuple[int, int]]] = None
        self._active_monitor: Optional[str] = None
        self._visible = False

        self.root = tk.Toplevel(master)
        self.root.withdraw()
        self._build()

    def _build(self):
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.canvas = tk.Canvas(
            self.root,
            bg="black",
            highlightthickness=0,
            cursor="none",
        )
        self.canvas.pack(fill="both", expand=True)
        # key → (rect_id, text_id, (x, y, w, h) canvas rect, zone index).
        # key is (monitor_name, zone_idx); monitor_name is None single-monitor.
        self._items: Dict[Tuple[Optional[str], int], tuple] = {}
        self._dirty = True
        self._apply_window_geometry()
        self._rebuild()

    def _apply_window_geometry(self):
        if self._multi:
            # Span the full virtual screen so all monitors are covered.
            self.root.geometry(f"{self.screen_w}x{self.screen_h}+0+0")
        else:
            self.root.geometry(
                f"{self.work_w}x{self.work_h}+{self.work_x}+{self.work_y}"
            )

    # ------------------------------------------------------------------ drawing
    #
    # Canvas items are created once per layout / geometry change (_rebuild)
    # and a highlight change only restyles the previously and newly active
    # zone (_restyle) plus the margin strip — not delete-all-and-redraw on
    # every zone the pointer crosses.

    def _zones_for_monitor(self, mon: MonitorInfo) -> List[Zone]:
        """Zones drawn on ``mon``: its assigned layout, else the active one.

        Mirrors ZoneDaemon._layout_for_monitor and the editor.  (This used to
        draw nothing for a monitor with no explicit assignment while the
        daemon still snapped to the active layout's zones there.)
        """
        name = self._monitor_layouts.get(mon.name)
        if name and name in self._layouts:
            return self._layouts[name].zones
        return self.zones

    def _groups(self):
        """Yield (monitor_name, zones, ox, oy, ow, oh) — one per drawn area.

        Origins are canvas coordinates: the single-monitor overlay window sits
        at the work-area origin, the multi-monitor one at the virtual root.
        """
        if self._multi:
            for mon in self._monitors:
                yield mon.name, self._zones_for_monitor(mon), mon.x, mon.y, mon.w, mon.h
        else:
            yield None, self.zones, 0, 0, self.work_w, self.work_h

    def _active_key(self):
        if isinstance(self.active_zone, int):
            return (self._active_monitor if self._multi else None, self.active_zone)
        return None

    def _rebuild(self):
        self.canvas.delete("all")
        self._items = {}
        active = self._active_key()
        for mon_name, zones, ox, oy, ow, oh in self._groups():
            # Largest zones first so smaller, overlapping zones are drawn on top.
            for i, zone in sorted(enumerate(zones), key=lambda iz: -iz[1].area()):
                rect = (ox + int(zone.x * ow), oy + int(zone.y * oh),
                        int(zone.w * ow), int(zone.h * oh))
                lfx, lfy = label_anchor(zone, zones)
                rect_id = self.canvas.create_rectangle(0, 0, 0, 0, outline="white")
                text_id = self.canvas.create_text(
                    ox + int(lfx * ow), oy + int(lfy * oh),
                    text=zone.name or str(i + 1), font=LABEL_FONT,
                )
                key = (mon_name, i)
                self._items[key] = (rect_id, text_id, rect, i)
                self._restyle(key, key == active)
        self._draw_strip()
        self._dirty = False

    def _restyle(self, key, is_active: bool):
        item = self._items.get(key)
        if item is None:
            return
        rect_id, text_id, (x, y, w, h), i = item
        border = BORDER + 2 if is_active else BORDER
        self.canvas.coords(rect_id, x + border, y + border,
                           x + w - border, y + h - border)
        self.canvas.itemconfigure(
            rect_id, width=border,
            fill=ACTIVE_COLOR if is_active else ZONE_COLORS[i % len(ZONE_COLORS)])
        self.canvas.itemconfigure(text_id, fill="black" if is_active else "white")

    def _draw_strip(self):
        """(Re)draw the margin strip for a highlighted zone pair, if any."""
        self.canvas.delete("strip")
        if not isinstance(self.active_zone, tuple):
            return
        i, j = self.active_zone
        if self._multi:
            mon = next((m for m in self._monitors
                        if m.name == self._active_monitor), None)
            if mon is None:
                return
            zones, box = self._zones_for_monitor(mon), (mon.x, mon.y, mon.w, mon.h)
        else:
            zones, box = self.zones, (0, 0, self.work_w, self.work_h)
        if i < len(zones) and j < len(zones):
            self._draw_margin_strip(zones[i], zones[j], *box)

    def _draw_margin_strip(self, a: Zone, b: Zone,
                           ox: int, oy: int, ow: int, oh: int) -> None:
        """Draw the 20-px merge strip centred on the boundary between a and b."""
        tol = 0.002
        M   = 10
        for za, zb in ((a, b), (b, a)):
            if abs((za.x + za.w) - zb.x) < tol:
                vy0 = max(za.y, zb.y)
                vy1 = min(za.y + za.h, zb.y + zb.h)
                if vy0 < vy1:
                    bx  = ox + int(((za.x + za.w + zb.x) / 2) * ow)
                    py0 = oy + int(vy0 * oh) + BORDER
                    py1 = oy + int(vy1 * oh) - BORDER
                    self.canvas.create_rectangle(
                        bx - M, py0, bx + M, py1, tags="strip",
                        fill=ACTIVE_COLOR, outline="white", width=BORDER,
                    )
                    return
            if abs((za.y + za.h) - zb.y) < tol:
                hx0 = max(za.x, zb.x)
                hx1 = min(za.x + za.w, zb.x + zb.w)
                if hx0 < hx1:
                    by  = oy + int(((za.y + za.h + zb.y) / 2) * oh)
                    px0 = ox + int(hx0 * ow) + BORDER
                    px1 = ox + int(hx1 * ow) - BORDER
                    self.canvas.create_rectangle(
                        px0, by - M, px1, by + M, tags="strip",
                        fill=ACTIVE_COLOR, outline="white", width=BORDER,
                    )
                    return

    def _invalidate(self):
        """Mark items stale; rebuild now if visible, else lazily on show()."""
        self._dirty = True
        if self._visible:
            self._rebuild()

    # ------------------------------------------------------------------ public API

    def update_screen_geometry(
        self,
        screen_w: int,
        screen_h: int,
        work_x: int = 0,
        work_y: int = 0,
        work_w: int = 0,
        work_h: int = 0,
        monitors: Optional[List[MonitorInfo]] = None,
    ):
        """Adopt new screen / work-area / monitor geometry (no-op if unchanged).

        The daemon sends this only when something changed (resolution change,
        panel resize, monitor hotplug).
        """
        work_w = work_w if work_w > 0 else screen_w
        work_h = work_h if work_h > 0 else screen_h
        new = (screen_w, screen_h, work_x, work_y, work_w, work_h)
        old = (self.screen_w, self.screen_h, self.work_x, self.work_y,
               self.work_w, self.work_h)
        mon_changed = monitors is not None and list(monitors) != self._monitors
        if new == old and not mon_changed:
            return
        (self.screen_w, self.screen_h, self.work_x, self.work_y,
         self.work_w, self.work_h) = new
        if mon_changed:
            self._monitors = list(monitors)
            self._multi = len(self._monitors) > 1
            self.active_zone = None
            self._active_monitor = None
        self._apply_window_geometry()
        self._invalidate()

    def show(self):
        if not self._visible:
            if self._dirty:
                self._rebuild()      # items are ready before the window maps
            self._visible = True
            self.root.deiconify()
            self.root.update_idletasks()
            self.root.attributes("-alpha", self._opacity)
            self.root.lift()

    def hide(self):
        if self._visible:
            self._visible = False
            self.root.withdraw()

    def highlight(
        self,
        zone_idx: Optional[Union[int, Tuple[int, int]]],
        monitor_name: Optional[str] = None,
    ):
        """Restyle only what changed.  Works while hidden, so the daemon can
        send the highlight before "show" and the overlay maps already correct."""
        if zone_idx == self.active_zone and monitor_name == self._active_monitor:
            return
        old_key = self._active_key()
        old_strip = isinstance(self.active_zone, tuple)
        self.active_zone      = zone_idx
        self._active_monitor  = monitor_name
        if self._dirty:
            return                    # _rebuild will apply the new state
        new_key = self._active_key()
        if old_key != new_key:
            self._restyle(old_key, False)
            self._restyle(new_key, True)
        if old_strip or isinstance(zone_idx, tuple):
            self._draw_strip()

    def update_zones(self, zones: List[Zone]):
        """Single-monitor path: replace zones directly."""
        self.zones = zones
        self.active_zone     = None
        self._active_monitor = None
        self._invalidate()

    def update_monitor_config(
        self,
        monitors: List[MonitorInfo],
        monitor_layouts: Dict[str, str],
        layouts: Dict[str, "Layout"],
    ):
        """Multi-monitor path: update monitor/layout mapping and redraw."""
        self._monitors        = list(monitors or [])
        self._monitor_layouts = monitor_layouts
        self._layouts         = layouts
        self._multi           = len(self._monitors) > 1
        self.active_zone      = None
        self._active_monitor  = None
        self._apply_window_geometry()
        self._invalidate()

    def set_opacity(self, opacity: float):
        self._opacity = max(0.1, min(0.9, opacity))
        if self._visible:
            self.root.attributes("-alpha", self._opacity)
