#!/usr/bin/env python3
"""LinuxZones — FancyZones-like window snapping for Linux (X11).

Usage:
  linuxzones                       # start in background (default)
  linuxzones run                   # same as above
  linuxzones run --layout thirds
  linuxzones editor                # open zone layout editor standalone
  linuxzones list                  # list available layouts
  linuxzones --version
"""

import argparse
import os
import queue
import signal
import sys
import threading
import tkinter as tk

from . import __version__


# ------------------------------------------------------------------ helpers

def _check_x11():
    """Verify an X display is reachable (native X11 or XWayland)."""
    if os.environ.get("DISPLAY"):
        return   # X11 or XWayland — good to go
    if os.environ.get("WAYLAND_DISPLAY"):
        print(
            "[linuxzones] ERROR: No X display found (DISPLAY is not set).\n"
            "  You appear to be running Wayland with XWayland disabled.\n"
            "  LinuxZones requires XWayland, which is enabled by default on\n"
            "  GNOME and KDE — check your compositor settings to re-enable it."
        )
    else:
        print("[linuxzones] ERROR: DISPLAY is not set. Run inside a graphical session.")
    sys.exit(1)


def _get_screen_size():
    import Xlib.display
    dpy = Xlib.display.Display()
    screen = dpy.screen()
    w, h = screen.width_in_pixels, screen.height_in_pixels
    dpy.close()
    return w, h


def _get_monitors():
    from .zones import get_monitors
    return get_monitors()


def _get_work_area():
    """Return (x, y, w, h) of the usable work area from _NET_WORKAREA.

    Falls back to the full screen dimensions if the WM doesn't publish the
    property (headless / minimal WM environments).
    """
    import Xlib.display
    import Xlib.X as X
    dpy = Xlib.display.Display()
    screen = dpy.screen()
    sw, sh = screen.width_in_pixels, screen.height_in_pixels
    try:
        a = dpy.intern_atom("_NET_WORKAREA")
        prop = screen.root.get_full_property(a, X.AnyPropertyType)
        if prop and len(prop.value) >= 4:
            x, y, w, h = (int(v) for v in prop.value[:4])
            if w > 0 and h > 0:
                dpy.close()
                return x, y, w, h
    except Exception:
        pass
    dpy.close()
    return 0, 0, sw, sh


def _set_proc_name(name: str) -> None:
    """Set the process name shown in system monitors (via prctl PR_SET_NAME)."""
    try:
        import ctypes
        import ctypes.util
        _libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6")
        _libc.prctl(15, name.encode()[:15], 0, 0, 0)   # PR_SET_NAME = 15
    except Exception:
        pass


def _make_term_handler(on_term):
    """Signal handler that runs ``on_term`` and then dies of the same signal.

    Python's default SIGTERM/SIGHUP disposition kills the process without
    running ``atexit``, so the Super+Arrow WM shortcuts cleared for kbd_move
    were never handed back on ``pkill linuxzones``, the .deb ``prerm``, or
    logout.  This handler restores them first, then restores the default
    disposition and re-raises, so termination itself (exit status, no Tk
    teardown) is exactly what it was before.
    """
    def _handler(signum, _frame):
        try:
            on_term()
        except Exception as e:
            print(f"[linuxzones] cleanup on signal {signum} failed: {e}",
                  flush=True)
        finally:
            # Dying by signal discards unflushed stdio buffers.
            for stream in (sys.stdout, sys.stderr):
                try:
                    stream.flush()
                except Exception:
                    pass
            signal.signal(signum, signal.SIG_DFL)
            os.kill(os.getpid(), signum)
    return _handler


def _install_signal_wakeup(tk_root) -> None:
    """Make Tk's event loop wake up whenever a signal arrives.

    Python signal handlers only run when the main thread executes bytecode.
    Inside Tk's C event loop — e.g. while the editor's ``wait_window`` blocks
    the queue pump — that may not happen until the user next interacts.
    ``set_wakeup_fd`` writes a byte to a pipe on every signal; registering the
    read end as a Tk file handler turns that into a Python callback, which
    lets the pending handler run immediately.  No idle wakeups are added.
    """
    r, w = os.pipe()
    os.set_blocking(r, False)
    os.set_blocking(w, False)
    signal.set_wakeup_fd(w, warn_on_full_buffer=False)

    def _drain(fd, _mask):
        try:
            while os.read(fd, 512):
                pass
        except BlockingIOError:
            pass

    tk_root.tk.createfilehandler(r, tk.READABLE, _drain)


def _daemon_thread_main(run, ui_queue) -> None:
    """Body of the RECORD thread: run the daemon, and quit the app when it ends.

    ``ZoneDaemon.run`` only returns (or raises) when input monitoring is over:
    the RECORD connection closed, or RECORD is unavailable.  Without this the
    thread died silently while the process lived on holding the
    single-instance lock, so launching LinuxZones again just signalled a
    useless instance to open its editor.  Quitting also restores the
    Super+Arrow WM shortcuts (``_quit``), which needs no X connection.
    """
    try:
        run()
    except Exception:
        import traceback
        traceback.print_exc()
    finally:
        print("[linuxzones] input monitoring stopped; exiting", flush=True)
        ui_queue.put(("quit",))


# ------------------------------------------------------------------ app

class LinuxZonesApp:
    """Main application: hidden Tk root + overlay Toplevel + daemon thread."""

    def __init__(self, layout_override: str | None = None):
        _check_x11()

        from .zones import load_config, save_config
        self._save_config = save_config

        cfg = load_config()
        self.layouts         = cfg.layouts
        self.active          = cfg.active
        self.opacity         = cfg.opacity
        self.mod_snap        = cfg.mod_snap
        self.mod_key         = cfg.mod_key
        self.monitor_layouts = cfg.monitor_layouts
        self.kbd_move        = cfg.kbd_move
        self.kbd_move_saved  = cfg.kbd_move_saved_bindings

        if layout_override:
            if layout_override not in self.layouts:
                print(f"[linuxzones] Unknown layout '{layout_override}'.")
                print(f"  Available: {', '.join(self.layouts)}")
                sys.exit(1)
            self.active = layout_override

        self.monitors = _get_monitors()
        self.screen_w, self.screen_h = _get_screen_size()
        self.work_x, self.work_y, self.work_w, self.work_h = _get_work_area()
        from .uiqueue import WakeQueue
        self.ui_queue = WakeQueue()
        self._pumping = False

        # Hidden root Tk — owns the event loop; never shown to the user.
        # className="linuxzones" sets WM_CLASS so the compositor / system monitor
        # can match this window back to the linuxzones.desktop entry for icons.
        self.root = tk.Tk(className="linuxzones")
        self.root.withdraw()
        self.root.title("LinuxZones")

        # Overlay as a Toplevel child of root
        from .overlay import ZoneOverlay
        layout = self.layouts[self.active]
        self.overlay = ZoneOverlay(
            self.root, layout.zones,
            self.screen_w, self.screen_h,
            self.opacity,
            work_x=self.work_x,
            work_y=self.work_y,
            work_w=self.work_w,
            work_h=self.work_h,
            monitors=self.monitors,
            monitor_layouts=self.monitor_layouts,
            layouts=self.layouts,
        )

        # X11 event daemon (background thread)
        from .daemon import ZoneDaemon
        self.daemon = ZoneDaemon(
            layout, self.ui_queue,
            mod_snap=self.mod_snap, mod_key=self.mod_key,
            monitors=self.monitors,
            monitor_layouts=self.monitor_layouts,
            layouts=self.layouts,
            kbd_move=self.kbd_move,
            kbd_move_saved=self.kbd_move_saved,
        )
        threading.Thread(
            target=_daemon_thread_main, args=(self.daemon.run, self.ui_queue),
            daemon=True, name="linuxzones-record",
        ).start()

        # If Super+Arrow move is enabled, clear the conflicting WM shortcut now
        # (the RECORD range already includes keyboard events for it).  Persist
        # any newly-recorded snapshot so the originals survive a crash, and make
        # sure the shortcut is handed back to the WM whenever we exit.
        if self.kbd_move:
            self.daemon.update_kbd_move(True)
            saved = self.daemon.kbd_move_saved
            if saved != self.kbd_move_saved:
                self.kbd_move_saved = saved
                self._save_config(cfg.__class__(
                    layouts=self.layouts, active=self.active, opacity=self.opacity,
                    mod_snap=self.mod_snap, mod_key=self.mod_key,
                    monitor_layouts=self.monitor_layouts,
                    kbd_move=self.kbd_move, kbd_move_saved_bindings=saved,
                ))
        import atexit
        atexit.register(self.daemon.restore_kbd_bindings)

        # SIGUSR1 → open editor.
        # A second invocation of 'linuxzones' sends this signal so double-clicking
        # the desktop icon while already running opens the editor instead of no-op.
        signal.signal(signal.SIGUSR1, lambda *_: self.ui_queue.put(("open_editor",)))

        # SIGTERM/SIGHUP (pkill, .deb prerm, logout) → hand Super+Arrow back to
        # the WM before dying; atexit alone never runs on these signals.
        term = _make_term_handler(self.daemon.restore_kbd_bindings)
        signal.signal(signal.SIGTERM, term)
        signal.signal(signal.SIGHUP, term)
        _install_signal_wakeup(self.root)

        mod_line = f"  {self.mod_key.capitalize()} key snap: enabled" if self.mod_snap else ""
        print(f"LinuxZones v{__version__}")
        print(f"  Layout : {self.active}  ({len(layout.zones)} zones)")
        print(f"  Opacity: {int(self.opacity * 100)}%")
        if mod_line:
            print(mod_line)
        if self.kbd_move:
            print( "  Super+Arrow move: enabled")
        print( "  Drag a window → hold right-click → release to snap to a zone.")
        if self.mod_snap:
            print(f"  Or hold {self.mod_key.capitalize()} while dragging as an alternative snap trigger.")
        if self.kbd_move:
            print( "  Or press Super+←/→/↑/↓ to move the active window between zones.")
        print( "  Double-click the desktop icon again to open the layout editor.")
        print( "  Stop:  pkill linuxzones")
        print()

    # ------------------------------------------------------------------ pump

    def _pump(self, *_args):
        """Drain the daemon→UI queue.  Runs when the queue's pipe is readable.

        Event-driven (``WakeQueue`` + ``createfilehandler``): no polling, no
        idle wakeups, no polling delay before the overlay reacts.

        Re-entrancy: opening the editor runs a nested ``wait_window`` inside
        this method, during which Tk can call it again.  The nested call only
        clears the wakeup bytes (or the fd would stay readable and spin) and
        leaves the messages queued; the outer loop processes them once the
        editor closes — the same ordering as the old ``after``-based pump.
        """
        self.ui_queue.clear_wakeups()
        if self._pumping:
            return
        self._pumping = True
        try:
            while True:
                try:
                    msg = self.ui_queue.get_nowait()
                except queue.Empty:
                    return
                if self._dispatch(msg) == "quit":
                    return
        finally:
            self._pumping = False

    def _dispatch(self, msg):
        kind = msg[0]
        if kind == "geometry":
            # Sent by the daemon (before "show"/on a keyboard move) only when
            # screen size, work area or monitors changed — the overlay no
            # longer opens its own X connections to re-check on every show.
            _, sw, sh, work, monitors = msg
            self.screen_w, self.screen_h = sw, sh
            self.work_x, self.work_y, self.work_w, self.work_h = work
            self.monitors = monitors
            self.overlay.update_screen_geometry(sw, sh, *work, monitors=monitors)
        elif kind == "show":
            self.overlay.show()
        elif kind == "hide":
            self.overlay.hide()
        elif kind == "highlight":
            mon_name = msg[2] if len(msg) > 2 else None
            self.overlay.highlight(msg[1], monitor_name=mon_name)
        elif kind == "update_layout":
            self.overlay.update_zones(msg[1].zones)
        elif kind == "open_editor":
            self._open_editor()
        elif kind == "quit":
            self._quit()
            return "quit"
        return None

    # ------------------------------------------------------------------ editor

    def _open_editor(self):
        from .zones import save_config
        from .editor import ZoneEditor

        # Hide overlay while the editor is open so it doesn't cover the canvas
        self.overlay.hide()

        editor = ZoneEditor(
            self.layouts, self.active,
            self.screen_w, self.screen_h,
            opacity=self.opacity,
            modifier_snap=self.mod_snap,
            modifier_key=self.mod_key,
            master=self.root,
            monitors=self.monitors,
            monitor_layouts=self.monitor_layouts,
            kbd_move=self.kbd_move,
            kbd_move_saved_bindings=self.kbd_move_saved,
        )
        result = editor.run()

        if result:
            self.layouts         = result.layouts
            self.active          = result.active
            self.opacity         = result.opacity
            self.mod_snap        = result.mod_snap
            self.mod_key         = result.mod_key
            self.monitor_layouts = result.monitor_layouts
            self.kbd_move        = result.kbd_move

            new_layout = result.layouts[result.active]
            self.overlay.update_zones(new_layout.zones)
            self.overlay.set_opacity(result.opacity)
            self.overlay.update_monitor_config(
                self.monitors, self.monitor_layouts, self.layouts)
            self.daemon.update_layout(new_layout)
            self.daemon.update_monitor_config(
                self.monitors, self.monitor_layouts, self.layouts)
            self.daemon.update_mod_snap(result.mod_snap, result.mod_key)
            # Apply the Super+Arrow toggle: this frees or restores the WM
            # shortcut, so read the updated snapshot back before persisting.
            self.daemon.update_kbd_move(result.kbd_move)
            self.kbd_move_saved = self.daemon.kbd_move_saved
            result.kbd_move_saved_bindings = dict(self.kbd_move_saved)
            save_config(result)

            print(
                f"[linuxzones] Saved: layout='{result.active}', "
                f"opacity={result.opacity:.0%}, "
                f"modifier-snap={'on (' + result.mod_key + ')' if result.mod_snap else 'off'}"
            )

    # ------------------------------------------------------------------ quit

    def _quit(self):
        # Hand Super+Arrow back to the window manager while we're not running.
        self.daemon.restore_kbd_bindings()
        self.root.destroy()

    # ------------------------------------------------------------------ run

    def run(self):
        self.root.tk.createfilehandler(self.ui_queue.fileno(), tk.READABLE,
                                       self._pump)
        self._pump()   # anything queued before the handler existed
        try:
            self.root.mainloop()
        except KeyboardInterrupt:
            self._quit()


# ------------------------------------------------------------------ standalone commands

def _pid_is_linuxzones(pid: int) -> bool:
    """True if /proc/<pid> looks like a running linuxzones instance.

    Guards the SIGUSR1 delivery in cmd_run(): after a crash the OS may have
    recycled the PID stored in linuxzones.pid for an unrelated process, and
    SIGUSR1's default action would terminate it.  Only the comm name is
    trusted: every instance sets it to "linuxzones" via prctl before taking
    the lock.  (A cmdline substring match also accepted unrelated processes
    such as ``vim linuxzones.pid``, which SIGUSR1 would have killed.)
    """
    if pid <= 0:
        return False
    try:
        with open(f"/proc/{pid}/comm") as f:
            return f.read().strip() == "linuxzones"
    except OSError:
        return False


def cmd_run(layout_name: str | None):
    import fcntl
    import datetime

    _set_proc_name("linuxzones")

    # ---- persistent log/lock directory ---------------------------------------
    _log_dir = os.path.join(os.path.expanduser("~"), ".local", "share", "linuxzones")
    os.makedirs(_log_dir, exist_ok=True)

    # ---- single-instance lock ------------------------------------------------
    # We use TWO files so that opening the lock file (which truncates it) never
    # destroys the PID that the running instance wrote.
    #   linuxzones.lock — held open for the process lifetime; content unused
    #   linuxzones.pid  — stores the running PID for SIGUSR1 delivery
    _lock_path = os.path.join(_log_dir, "linuxzones.lock")
    _pid_path  = os.path.join(_log_dir, "linuxzones.pid")
    _lock_fh = open(_lock_path, "w")          # kept open for process lifetime
    try:
        fcntl.flock(_lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # We own the lock — write our PID for a future second invocation
        with open(_pid_path, "w") as _pf:
            _pf.write(str(os.getpid()))
    except OSError:
        # Another instance is running — send SIGUSR1 to open its editor.
        # Verify the PID actually belongs to a linuxzones process first: after
        # a crash the OS may have recycled it for an unrelated process, and
        # SIGUSR1's default disposition would terminate that innocent victim.
        try:
            with open(_pid_path) as _f:
                _pid = int(_f.read().strip())
            if _pid_is_linuxzones(_pid):
                os.kill(_pid, signal.SIGUSR1)
        except Exception:
            pass
        sys.exit(0)

    # ---- log redirect --------------------------------------------------------
    # When launched from a .desktop file there is no terminal; redirect output
    # so errors are captured and not silently dropped.
    if not sys.stdout.isatty():
        _log_path = os.path.join(_log_dir, "linuxzones.log")
        # Trim the log if it has grown past the hard cap, keeping the tail so
        # recent sessions are always readable.  Runs before we open for append
        # so the write cursor starts at the true end of the (possibly trimmed) file.
        _MAX_LOG  = 512 * 1024   # 512 KB hard cap
        _KEEP_LOG = 256 * 1024   # keep last 256 KB after trimming
        try:
            if os.path.getsize(_log_path) > _MAX_LOG:
                with open(_log_path, "rb") as _lf:
                    _lf.seek(-_KEEP_LOG, 2)
                    _tail = _lf.read()
                with open(_log_path, "wb") as _lf:
                    _lf.write(_tail)
        except OSError:
            pass
        _log_fh = open(_log_path, "a", buffering=1)   # line-buffered
        sys.stdout = _log_fh
        sys.stderr = _log_fh
        print(f"\n{'─' * 60}")
        print(f"LinuxZones started  {datetime.datetime.now():%Y-%m-%d %H:%M:%S}")
        print(f"{'─' * 60}")

    app = LinuxZonesApp(layout_override=layout_name)
    app.run()


def cmd_editor():
    _check_x11()

    from .zones import load_config, save_config
    from .editor import ZoneEditor

    cfg = load_config()
    screen_w, screen_h = _get_screen_size()
    monitors = _get_monitors()

    editor = ZoneEditor(
        cfg.layouts, cfg.active, screen_w, screen_h,
        opacity=cfg.opacity, modifier_snap=cfg.mod_snap, modifier_key=cfg.mod_key,
        monitors=monitors, monitor_layouts=cfg.monitor_layouts,
        kbd_move=cfg.kbd_move, kbd_move_saved_bindings=cfg.kbd_move_saved_bindings,
    )
    result = editor.run()
    if result:
        save_config(result)
        print(
            f"[linuxzones] Saved: layout='{result.active}', "
            f"opacity={result.opacity:.0%}, "
            f"modifier-snap={'on (' + result.mod_key + ')' if result.mod_snap else 'off'}"
        )
    else:
        print("[linuxzones] Editor closed without saving.")


def cmd_list():
    from .zones import load_config
    cfg = load_config()
    mod_state = f"on ({cfg.mod_key})" if cfg.mod_snap else "off"
    print(
        f"LinuxZones v{__version__} — layouts (* = active)  "
        f"opacity: {cfg.opacity:.0%}  modifier-snap: {mod_state}"
    )
    for name, layout in cfg.layouts.items():
        marker     = " *" if name == cfg.active else "  "
        zones_desc = f"{len(layout.zones)} zone{'s' if len(layout.zones) != 1 else ''}"
        print(f"{marker} {name:<24} {zones_desc}")


# ------------------------------------------------------------------ CLI

def main():
    parser = argparse.ArgumentParser(
        description=f"LinuxZones v{__version__} — FancyZones-like window snapping for Linux (X11)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__.strip(),
    )
    parser.add_argument("--version", "-V", action="version",
                        version=f"linuxzones {__version__}")

    sub = parser.add_subparsers(dest="cmd")

    run_p = sub.add_parser("run", help="Start in background (default)")
    run_p.add_argument("--layout", "-l", metavar="NAME", help="Layout to use")

    sub.add_parser("editor", help="Open zone layout editor")
    sub.add_parser("list",   help="List available layouts")

    args = parser.parse_args()

    if args.cmd in (None, "run"):
        cmd_run(getattr(args, "layout", None))
    elif args.cmd == "editor":
        cmd_editor()
    elif args.cmd == "list":
        cmd_list()


if __name__ == "__main__":
    main()
