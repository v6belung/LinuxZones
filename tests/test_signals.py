"""SIGTERM/SIGHUP cleanup: Super+Arrow WM shortcuts must be handed back.

Python's default SIGTERM disposition skips ``atexit``, so before this fix
``pkill linuxzones`` (and the .deb prerm, and logout) left Cinnamon's
Super+Arrow shortcuts cleared.  ``_make_term_handler`` runs the cleanup and
then dies of the same signal, so termination semantics are unchanged.
"""

import os
import signal
import subprocess
import sys
import textwrap
import threading
import time

import pytest

from linuxzones import __main__ as lzmain


def _run_child(body: str, tmp_path):
    """Run a child Python that installs the handler and signals itself."""
    marker = tmp_path / "cleaned"
    code = textwrap.dedent(f"""
        import os, signal, time
        from linuxzones.__main__ import _make_term_handler
        def cleanup():
            open({str(marker)!r}, "w").write("ok")
        {body}
    """)
    env = dict(os.environ, PYTHONPATH=os.getcwd())
    r = subprocess.run([sys.executable, "-c", code], env=env, timeout=10,
                       capture_output=True, text=True)
    return r, marker


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP])
def test_signal_runs_cleanup_then_dies_of_same_signal(tmp_path, sig):
    r, marker = _run_child(f"""
        signal.signal({int(sig)}, _make_term_handler(cleanup))
        os.kill(os.getpid(), {int(sig)})
        time.sleep(5)
        print("survived")
    """, tmp_path)
    assert marker.read_text() == "ok"
    # Died of the signal itself (negative returncode), not a normal exit.
    assert r.returncode == -sig
    assert "survived" not in r.stdout


def test_failing_cleanup_still_terminates(tmp_path):
    r, _ = _run_child("""
        def boom():
            raise RuntimeError("gsettings exploded")
        signal.signal(signal.SIGTERM, _make_term_handler(boom))
        os.kill(os.getpid(), signal.SIGTERM)
        time.sleep(5)
        print("survived")
    """, tmp_path)
    assert r.returncode == -signal.SIGTERM
    assert "survived" not in r.stdout
    assert "gsettings exploded" in r.stdout


def test_wakeup_registers_tk_file_handler(monkeypatch):
    """The read end of the wakeup pipe is registered with Tk as READABLE."""
    registered = []

    class FakeTk:
        def createfilehandler(self, fd, mask, cb):
            registered.append((fd, mask, cb))

    class FakeRoot:
        tk = FakeTk()

    wake = []
    monkeypatch.setattr(signal, "set_wakeup_fd",
                        lambda fd, **kw: wake.append(fd) or -1)
    lzmain._install_signal_wakeup(FakeRoot())

    [(fd, mask, cb)] = registered
    assert mask == lzmain.tk.READABLE
    # Writing to the wakeup end makes the registered fd readable; the
    # callback drains it without raising (non-blocking read).
    os.write(wake[0], b"\x0f" * 10)
    cb(fd, mask)
    cb(fd, mask)   # already empty → BlockingIOError swallowed
    os.close(fd)
    os.close(wake[0])


@pytest.mark.skipif(not os.environ.get("DISPLAY"), reason="needs an X display")
def test_signal_handled_promptly_inside_blocking_wait_window():
    """Mirrors the editor case: the pump is blocked in wait_window()."""
    tk = lzmain.tk
    root = tk.Tk()
    root.withdraw()
    top = tk.Toplevel(root)
    top.withdraw()
    old_handler = signal.getsignal(signal.SIGUSR2)
    old_wakeup = None
    fired = []
    try:
        lzmain._install_signal_wakeup(root)
        signal.signal(signal.SIGUSR2,
                      lambda *_: (fired.append(time.monotonic()), top.destroy()))
        # Fail-safe so a broken wakeup can't hang the suite.
        root.after(3000, top.destroy)
        sent = time.monotonic()
        threading.Timer(0.1, os.kill, (os.getpid(), signal.SIGUSR2)).start()
        root.wait_window(top)
        assert fired, "signal handler never ran inside wait_window"
        assert fired[0] - sent < 1.0
    finally:
        signal.signal(signal.SIGUSR2, old_handler)
        old_wakeup = signal.set_wakeup_fd(-1)
        if old_wakeup != -1:
            os.close(old_wakeup)
        root.destroy()
