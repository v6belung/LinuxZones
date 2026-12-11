# LinuxZones — CLAUDE.md

## What this is
FancyZones-like window snapping for X11. While dragging a window, hold
right-click to show a zone overlay, then release over a zone to snap.
Requires XWayland or native X11; does not support pure Wayland.

## Related project
**LinuxAudioSwitcher (LAS)** lives at `~/LinuxAudioSwitcher`. It is a
separate app by the same author. Comes up when comparing autostart
behaviour or desktop integration patterns.

## Architecture
| File | Role |
|---|---|
| `__main__.py` | CLI entry point, app lifecycle, Tk root, queue pump |
| `uiqueue.py` | `WakeQueue`: daemon→UI queue that wakes Tk through a pipe |
| `zones.py` | Data model (`Zone`, `Layout`, `ZonesConfig`), config I/O, monitor detection |
| `editor.py` | Tkinter layout editor — canvas + three-column panel below |
| `overlay.py` | Full-screen transparent Toplevel, draws zone rectangles |
| `daemon.py` | X11 RECORD event loop, drag detection, window snapping |

## Key decisions

**Autostart — XDG `.desktop` only, no systemd service.**
`graphical-session.target` is not activated by most desktop environments,
so the systemd service would silently stay inactive. The `.desktop` file
in `~/.config/autostart/` is what LAS uses and is universally reliable.
`install.sh` disables any previously-installed service on re-run. The
`.deb` (`build-deb.sh`) follows the same rule: it ships only
`/etc/xdg/autostart/linuxzones.desktop`, no systemd unit. Don't
reintroduce a packaged systemd service for either install path.

**Zone coordinates are monitor-relative fractions (0.0–1.0).**
In single-monitor mode they are fractions of the work area. In
multi-monitor mode each monitor's layout zones are fractions of *that
monitor's* own dimensions, not the full virtual screen.

**Overlapping zones: smallest area wins.**
`Layout.zone_at()` and the editor's `_zone_at_canvas()` return the
smallest-area zone containing the cursor, not the first match in list
order. This keeps a small zone nested inside a larger one reachable for
hover/snap/select regardless of creation order. Equal-area ties fall back
to list order. Drawing order in `overlay.py` and `editor.py` mirrors this
(largest first, smallest last) so the smaller zone is never visually
covered.

**Zone labels use `label_anchor()`, not the rect center.**
`zones.label_anchor()` shifts a zone's label away from a smaller,
overlapping zone's border (e.g. a label at 50% height isn't hidden by the
top edge of a smaller zone drawn on top). Only handles the case where the
smaller zone fully spans the larger zone's width or height; falls back to
the plain center otherwise.

**Terminals: clear resize increments (and don't restore them), with a
resize-verify-retry loop.**
Terminals (gnome-terminal, xterm, …) advertise a character-cell resize
increment plus base size in `WM_NORMAL_HINTS`, so the WM rounds a
programmatic resize *down* to a whole cell and leaves a sliver of dead
space at the zone's bottom/right edge. OS maximize is exempt from
increments (per EWMH), which is why that fills fully. The fix took three
findings, each of which broke a simpler version:
- Clearing the `PResizeInc` flag (`_suppress_resize_increments()`) once is
  not enough — VTE/GTK re-asserts its own hints asynchronously and can win
  the race. So `_snap()` loops: clear → resize → read geometry back → if
  short (> `GEOM_TOL`) repeat, up to `SNAP_RETRIES`.
- A *maximized* terminal temporarily **drops** its increment hints, so a
  check right after `_unmaximize()` sees none and would skip the mechanism.
  The loop therefore runs unconditionally (not gated on increments being
  present at the start) and re-clears every pass.
- The cleared increments must **not** be restored. Re-applying them makes
  the WM immediately re-validate the window against the cell grid and shrink
  it back, reopening the gap (this was the bug that survived two earlier
  attempts). Leaving them cleared keeps the window filled; the terminal
  re-applies its own increments the next time the user resizes it manually.

The resize chain (wmctrl → EWMH → configure) lives in `_apply_geometry()`,
one attempt per call, returning the method name (the loop logs success).

Latency (measured live: ordinary window ~102 → ~12 ms, terminal ~163 →
~123 ms per `_apply_zone`):
- `_unmaximize()` reads `_NET_WM_STATE` first and skips the message and the
  `UNMAX_SETTLE` sleep unless the window is maximised (unreadable → old
  behaviour).
- `_await_fill()` polls the geometry every `SNAP_POLL` and exits as soon as
  the window fills — **only** for non-increment windows. *Increment windows*
  (`width_inc`/`height_inc` > 1) and just-un-maximised windows keep the full
  `SNAP_RETRY_GAP` sleep per pass (sticky for the whole loop). The early exit
  broke terminals in a live test: an already-cleared gnome-terminal read
  "filled" after ~10 ms, then VTE re-asserted its increments and shrank it by
  a cell. To keep terminals recognisable after the first snap,
  `_suppress_resize_increments()` clears only the `PResizeInc` flag and
  writes the original increment *values* back unchanged (the WM ignores them
  while the flag is off, per ICCCM); Tk sets the flag with inc=1, which
  rounds nothing and correctly gets the fast path. Don't "simplify" this to
  writing inc=1 — that makes cleared terminals indistinguishable from plain
  windows.
- `SNAP_DELAY` (after the fake B1 release, in `_snap()`) stays a fixed sleep:
  it waits for the WM to drop its drag grab, which a client can't observe.

The geometry engine (un-maximize + increment retry loop + `_apply_geometry`)
lives in `_apply_zone()`. `_snap()` is the drag-release path: it first fakes a
B1 release to cancel the WM's drag grab, then calls `_apply_zone()`. The
keyboard-move path calls `_apply_zone()` directly (no drag, no fake release).

**Super+Arrow zone move uses passive RECORD + clearing the WM keybinding, not
`XGrabKey`.** `Super+Arrow` is owned by the WM (on Cinnamon,
`org.cinnamon.desktop.keybindings.wm push-tile-*`). X11 passive grabs are
exclusive, so a second `XGrabKey` on it just fails with `BadAccess` — grabbing
a WM-owned key is a dead end. Instead, when `kbd_move` is enabled the daemon
*clears* the conflicting accelerators via `gsettings` (Muffin releases its grab
live) and observes the keys through the **same passive RECORD path used for
modifier snap** — no grab, no extra display connection (still two), no
lock-mask permutations, no `MappingNotify`. The cleared bindings are
snapshotted into `kbd_move_saved_bindings` (persisted in config, so a crash
can't lose the originals) and restored on disable and on every clean exit
(`restore_kbd_bindings`, also via `atexit`), handing `Super+Arrow` back to the
WM whenever LinuxZones isn't running. The schema is read with one
`gsettings list-recursively` call (not one `get` per key). On restore, keys
from the snapshot (user-editable config) must match `_GSETTINGS_KEY_RE` and,
when the schema can be listed, exist in it; values must be lists of strings.
`_free_super_arrows()` never re-records a
snapshot it already has, so re-freeing on the next startup can't overwrite the
originals with the (already-cleared) empty lists. Caveat: with the key
ungrabbed the focused app also receives `Super+Arrow`, but Super-modified keys
are conventionally WM-reserved and ignored by apps.

Navigation is spatial (`Layout.zone_in_direction`, FancyZones "relative
position": nearest zone in the arrow direction, perpendicular-overlap
preferred). `Layout.zone_for_point` finds the current zone (smallest-area wins,
nearest-centre fallback). At a monitor edge `_cross_monitor_target` /
`_entry_zone` hop to the adjacent monitor. Auto-repeat is rejected with the
same shared-timestamp trick as modifier snap, so one move per physical press.

**In-app drags (browser tab tear-off) snap the window the drop creates.**
Tearing a tab off Firefox is an app-level drag-and-drop, not a WM move: no
window moves, and the torn-off window does not exist until the drop. Snapping
`_active_window()` there moved the *main* browser window instead. So B1 press
records `_drag_geom` (root-relative geometry of `_drag_win`), and `_snap()`
calls `_is_in_app_drag()` — position unchanged within `MOVE_TOL` → in-app. Then
it snapshots `_NET_CLIENT_LIST`, fakes the B1 release as usual (which now
*completes the app's drop*), and `_await_drop_window()` polls for a new client
with the same `_NET_WM_PID` as the source (never grabs an unrelated window;
if the source has no `_NET_WM_PID`, no new window is taken at all),
up to `DROP_WAIT`. If instead the source window has moved by then, the WM was
doing a wireframe (non-opaque) move that commits on release, so the source is
snapped as normal. Neither → nothing is snapped (e.g. a file/text drag). The
wait runs on the RECORD thread on purpose: python-xlib isn't thread-safe
without `Xlib.threaded`, so `ctrl_dpy` must not be used from a worker thread.

**The overlay only opens for window drags (`_is_window_drag()`).**
RECORD sees every B1 press, so "B1 held + moved past `DRAG_THRESHOLD`" alone
also matches drags *inside* an app — e.g. WoW mouselook (hold left) then run
(press right) popped the overlay. B3 press and the modifier key now open the
overlay only if one of these holds: the B1 press landed outside the client
rect (`_press_on_frame`, i.e. on the WM title bar/border); the window has
moved since the press (`not _is_in_app_drag()` — CSD header bars, Alt+drag);
or an XDND drag is in progress (`_dnd_active()`: `XdndSelection` has an owner
— tab tear-off; GTK releases it when the drag ends). A plain client-area
check alone would break CSD windows and tab tear-off. Unknown geometry stays
permissive (treated as a frame press).

**Monitor detection uses `Xlib.ext.randr.get_monitors()`.**
The struct fields are `width_in_pixels` / `height_in_pixels` — not
`width` / `height` (which don't exist and will raise `AttributeError`).
Falls back to a single pseudo-monitor covering the full screen if RandR
is unavailable. `zones.get_monitors(dpy, screen_size, name_cache)` can reuse
an open connection: the daemon's `_refresh_geometry()` re-reads screen size,
work area and monitors on `ctrl_dpy` whenever the overlay opens and on a
keyboard move (a few round trips, no new connection), so hotplug and
resolution changes need no restart. It sends `("geometry", sw, sh,
(wx, wy, ww, wh), monitors)` to the UI only when something changed; the UI
no longer queries X itself before showing the overlay.

**A monitor with no assigned layout uses the active layout everywhere** —
daemon (`_layout_for_monitor`), editor and overlay (`_zones_for_monitor`).
The overlay used to draw nothing there while the daemon still snapped.

**Motion is recorded only while the overlay is up.** The RECORD range is
ButtonPress..ButtonRelease (plus KeyPress/KeyRelease when a keyboard feature
is on); `_set_motion()` adds MotionNotify when the overlay opens and drops it
when it closes, via `RecordRegisterClients` on the *live* context from
`ctrl_dpy` on the RECORD thread. Register *replaces* a client's ranges in
place (verified on X.org) — no disable/re-enable, so no window in which a
fast B3 release could be lost. Consequences:
- BUTTON1_DOWN → DRAGGING is decided on the trigger press (B3 / modifier)
  by `_promote_drag()`: the trigger event's pointer distance from the B1
  press, or the drag window having moved. Don't go back to promoting on
  motion — there is none before the overlay.
- `_record_callback` drops motion outside OVERLAY_ACTIVE, parses only the
  last of a run of consecutive motions (never one followed by a button/key
  event: the motion before a B3 release decides the snap zone), and drops
  key events by keycode (byte 1) unless they are the snap modifier or, with
  `kbd_move`, an arrow.
- Measured with the event-driven pump below: idle wakeups ~30/s → 0.

**The UI pump is event-driven.** `WakeQueue.put()` enqueues then writes a
byte to a pipe registered with `tk.createfilehandler`; no `after` polling.
It wraps `queue.SimpleQueue` because `put` is called from the SIGUSR1 handler
and `Queue`'s lock is not reentrant. `_pump` clears wakeup bytes first, then
drains; a nested call (Tk re-entering it during the editor's `wait_window`)
only clears the bytes and leaves messages for the outer loop.

**When the RECORD thread ends, the app quits** (`_daemon_thread_main` posts
`("quit",)`), instead of lingering with the single-instance lock held.

**Single-instance PID check trusts only `/proc/<pid>/comm`** (set to
"linuxzones" via prctl before the lock is taken), never a cmdline substring.

**Daemon uses two X display connections.**
`ctrl_dpy` for window queries and manipulation; `record_dpy` exclusively
for the blocking RECORD event loop. Never cross them.

**Window snapping priority:** wmctrl → `_NET_MOVERESIZE_WINDOW` (EWMH)
→ direct `XConfigureWindow`. wmctrl is most reliable on Cinnamon/Muffin.

**Highlight queue message is a 3-tuple:** `("highlight", zone_idx, monitor_name)`
where `monitor_name` is `None` in single-monitor mode. On overlay open the
daemon sends `highlight` **before** `show`, so the overlay maps already
showing the right zone. The overlay builds its canvas items once per
layout/geometry change and a highlight only restyles the old and new zone
(`_restyle`) and the margin strip (tag `strip`); it works while hidden.

## Testing
Tests run without an X server. `tests/conftest.py` builds `ZoneDaemon`
via `object.__new__` and sets only the attributes the state-machine code
touches. When adding daemon attributes, also add them to the `_factory`
in `conftest.py` or tests will break with `AttributeError`. The fixture
stubs `_refresh_geometry` (it needs X); `tests/test_motion_gating.py`
exercises the real one. Overlay, editor and one signal test need a Tk
display and are skipped without one (CI); run them locally, or headless
with `xvfb-run -a python3 -m pytest`.

## Versioning

The single source of truth for the version is `linuxzones/__init__.py` (`__version__`).
`pyproject.toml` must always match it exactly. When bumping the version, update **both**
files in the same commit. Never let them drift.

To cut a release: bump both files, commit, then push a `v<version>` tag — the GitHub
Actions release workflow triggers on that tag.

## Config
`~/.config/linuxzones/config.json` — written atomically (temp file +
fsync + `os.replace`). Includes `monitor_layouts` dict mapping RandR
output name (e.g. `"HDMI-1"`) to layout name; absent entries fall back
to `active_layout`. `kbd_move` (bool) enables Super+Arrow zone navigation;
`kbd_move_saved_bindings` is the auto-managed snapshot of the WM shortcut(s)
cleared to free `Super+Arrow`, kept so they survive a crash and can be
restored.

`load_config()` parses each section, layout and zone independently: a
malformed entry drops only itself, never the whole file (a full fallback to
defaults would be persisted by the next editor save, destroying the user's
layouts and the saved shortcut snapshot). Zones ignore unknown keys.

**Shutdown signals.** SIGTERM/SIGHUP (`pkill`, the `.deb` prerm, logout) run
`_make_term_handler`: restore the Super+Arrow bindings, then reset to
`SIG_DFL` and re-raise, so the process still dies of the signal exactly as
before (`atexit` alone never runs on SIGTERM). `_install_signal_wakeup` hooks
`signal.set_wakeup_fd` to a Tk file handler so Python handlers run promptly
even while the editor's nested `wait_window()` blocks the queue pump.

**`.deb` launcher does `cd /` before `python3 -m`.** `-m` puts the CWD first
on `sys.path`, so a `json.py` in the user's current directory would be
imported (`tests/test_deb_launcher.py`). `python3 -P` would also work but
needs 3.11; the package supports 3.10.
