"""The .deb's /usr/bin/linuxzones launcher must not import from the CWD.

``python3 -m`` puts the current working directory first on sys.path, so a
``json.py`` / ``argparse.py`` planted in e.g. /tmp or a download folder would
run as the user whenever ``linuxzones`` was started from there.  The launcher
is extracted from build-deb.sh and run for real against a planted module.
"""

import os
import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def _launcher_script() -> str:
    src = (REPO / "build-deb.sh").read_text()
    m = re.search(r'cat > "\$PKG/usr/bin/linuxzones" << \'EOF\'\n(.*?)\nEOF\n',
                  src, re.S)
    assert m, "launcher heredoc not found in build-deb.sh"
    # Point the packaged install path at this checkout.
    return m.group(1).replace("/usr/lib/linuxzones", str(REPO))


def test_launcher_ignores_modules_planted_in_cwd(tmp_path):
    launcher = tmp_path / "linuxzones-launcher"
    launcher.write_text(_launcher_script())
    launcher.chmod(0o755)

    evil_dir = tmp_path / "downloads"
    evil_dir.mkdir()
    pwned = tmp_path / "PWNED"
    # argparse is imported by linuxzones.__main__ before anything else runs.
    (evil_dir / "argparse.py").write_text(
        f"open({str(pwned)!r}, 'w').write('x')\n"
        "raise SystemExit('planted module ran')\n")

    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    r = subprocess.run([str(launcher), "--version"], cwd=evil_dir, env=env,
                       capture_output=True, text=True, timeout=20)
    assert not pwned.exists(), "planted module in CWD was imported"
    assert r.returncode == 0, r.stderr
    assert r.stdout.startswith("linuxzones ")
