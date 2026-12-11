"""Event-driven UI pump, daemon-exit handling and the stale-PID check.

* ``WakeQueue`` + ``createfilehandler`` replaced ``root.after`` polling (10
  wakeups/s idle, 60/s during any left-drag).
* When the RECORD thread ends, the app quits instead of lingering with the
  single-instance lock held.
* ``_pid_is_linuxzones`` trusts only the process name.
"""

import os
import select
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from linuxzones import __main__ as lzmain
from linuxzones.uiqueue import WakeQueue


def _readable(fd, timeout=0.0):
    return bool(select.select([fd], [], [], timeout)[0])


# ─── WakeQueue ───────────────────────────────────────────────────────────────

def test_put_makes_fd_readable_and_clear_drains():
    q = WakeQueue()
    assert not _readable(q.fileno())
    q.put(("show",))
    assert _readable(q.fileno())
    q.clear_wakeups()
    assert not _readable(q.fileno())
    assert q.get_nowait() == ("show",)
    q.close()


def test_put_never_blocks_when_pipe_is_full():
    q = WakeQueue()
    for i in range(200_000):          # far beyond a 64 KiB pipe buffer
        q.put(i)
    q.clear_wakeups()
    assert q.get_nowait() == 0
    q.close()


def test_put_from_another_thread_wakes_select():
    import threading
    q = WakeQueue()
    threading.Timer(0.05, q.put, (("hide",),)).start()
    assert _readable(q.fileno(), timeout=2.0)
    q.close()


# ─── _pump ───────────────────────────────────────────────────────────────────

class FakeApp:
    """Just what LinuxZonesApp._pump touches."""

    def __init__(self):
        self.ui_queue = WakeQueue()
        self._pumping = False
        self.dispatched = []

    def _dispatch(self, msg):
        self.dispatched.append(msg)
        if msg[0] == "open_editor":
            # The editor's nested wait_window lets Tk re-enter the pump.
            self.ui_queue.put(("highlight", 1, None))
            lzmain.LinuxZonesApp._pump(self)
            assert self.dispatched[-1] == msg, "nested pump must not dispatch"
        return "quit" if msg[0] == "quit" else None


def test_pump_drains_everything_and_clears_wakeups():
    app = FakeApp()
    for m in [("highlight", 0, None), ("show",), ("hide",)]:
        app.ui_queue.put(m)
    lzmain.LinuxZonesApp._pump(app)
    assert app.dispatched == [("highlight", 0, None), ("show",), ("hide",)]
    assert not _readable(app.ui_queue.fileno())
    assert app._pumping is False


def test_nested_pump_defers_messages_to_outer_loop():
    app = FakeApp()
    app.ui_queue.put(("open_editor",))
    lzmain.LinuxZonesApp._pump(app)
    # The message queued during the "editor" ran after it, in the outer loop.
    assert app.dispatched == [("open_editor",), ("highlight", 1, None)]


def test_pump_stops_at_quit():
    app = FakeApp()
    app.ui_queue.put(("quit",))
    app.ui_queue.put(("show",))
    lzmain.LinuxZonesApp._pump(app)
    assert app.dispatched == [("quit",)]


def test_geometry_message_updates_app_and_overlay():
    calls = []
    app = SimpleNamespace(
        overlay=SimpleNamespace(update_screen_geometry=lambda *a, **k: calls.append((a, k))))
    mons = [SimpleNamespace(name="A")]
    lzmain.LinuxZonesApp._dispatch(app, ("geometry", 2000, 1000, (0, 30, 2000, 970), mons))
    assert (app.screen_w, app.screen_h) == (2000, 1000)
    assert (app.work_x, app.work_y, app.work_w, app.work_h) == (0, 30, 2000, 970)
    assert app.monitors is mons
    assert calls == [((2000, 1000, 0, 30, 2000, 970), {"monitors": mons})]


# ─── daemon thread exit → quit ───────────────────────────────────────────────

@pytest.mark.parametrize("outcome", ["return", "raise"])
def test_daemon_thread_end_posts_quit(outcome, capsys):
    q = WakeQueue()

    def run():
        if outcome == "raise":
            raise ConnectionResetError("X server went away")
    lzmain._daemon_thread_main(run, q)
    assert q.get_nowait() == ("quit",)
    out = capsys.readouterr()
    assert "input monitoring stopped" in out.out
    if outcome == "raise":
        assert "X server went away" in out.err


# ─── stale PID check ─────────────────────────────────────────────────────────

def _spawn(code, *argv):
    p = subprocess.Popen([sys.executable, "-c", code, *argv])
    time.sleep(0.3)
    return p


def test_unrelated_process_mentioning_linuxzones_is_rejected():
    """e.g. `vim linuxzones.pid` after a crash recycled the PID."""
    p = _spawn("import time; time.sleep(10)", "linuxzones.pid")
    try:
        assert lzmain._pid_is_linuxzones(p.pid) is False
    finally:
        p.kill()


def test_process_named_linuxzones_is_accepted():
    p = _spawn("from linuxzones.__main__ import _set_proc_name as s; "
               "s('linuxzones'); import time; time.sleep(10)")
    try:
        assert lzmain._pid_is_linuxzones(p.pid) is True
    finally:
        p.kill()


def test_missing_or_invalid_pid_is_rejected():
    assert lzmain._pid_is_linuxzones(0) is False
    assert lzmain._pid_is_linuxzones(-5) is False
    assert lzmain._pid_is_linuxzones(2 ** 22 + 12345) is False
