"""Super+Arrow WM-shortcut handling via gsettings.

* Freeing reads the whole schema in ONE ``list-recursively`` call (it used to
  spawn ``gsettings get`` once per key — 93 processes on Cinnamon).
* Restoring writes back only well-formed entries for keys that exist in the
  schema: the snapshot comes from the user-editable config.
"""

import pytest

import linuxzones.daemon as daemon_mod
from linuxzones.daemon import _free_super_arrows, _restore_super_arrows

SCHEMA = "org.cinnamon.desktop.keybindings.wm"


class FakeGsettings:
    def __init__(self, values):
        self.values = dict(values)       # key → raw value string
        self.calls = []

    def __call__(self, *args):
        self.calls.append(args)
        if args[0] == "list-recursively":
            assert args[1] == SCHEMA
            lines = [f"{SCHEMA} {k} {v}" for k, v in self.values.items()]
            lines.append("some.other.schema stray-key ['x']")   # must be ignored
            return "\n".join(lines)
        if args[0] == "set":
            self.values[args[2]] = args[3]
            return ""
        raise AssertionError(f"unexpected gsettings call {args}")

    def sets(self):
        return [c for c in self.calls if c[0] == "set"]


@pytest.fixture
def gs(monkeypatch):
    fake = FakeGsettings({
        "push-tile-left":  "['<Super>Left']",
        "push-tile-right": "['<Super>Right', '<Alt>F9']",
        "begin-move":      "['<Alt>F7']",
        "maximize":        "@as []",
    })
    monkeypatch.setattr(daemon_mod, "_gsettings", fake)
    return fake


def test_free_uses_a_single_listing_call(gs):
    saved = _free_super_arrows({})
    listings = [c for c in gs.calls if c[0] != "set"]
    assert listings == [("list-recursively", SCHEMA)]
    assert saved == {"push-tile-left": ["<Super>Left"],
                     "push-tile-right": ["<Super>Right", "<Alt>F9"]}
    assert gs.values["push-tile-left"] == "[]"
    assert gs.values["push-tile-right"] == "['<Alt>F9']"
    assert gs.values["begin-move"] == "['<Alt>F7']"       # untouched
    assert "stray-key" not in saved


def test_free_keeps_existing_snapshot_verbatim(gs):
    original = {"push-tile-left": ["<Super>Left", "<Super>KP_4"]}
    saved = _free_super_arrows(original)
    assert saved["push-tile-left"] == ["<Super>Left", "<Super>KP_4"]


def test_free_with_gsettings_unavailable_returns_snapshot(monkeypatch):
    monkeypatch.setattr(daemon_mod, "_gsettings", lambda *a: None)
    assert _free_super_arrows({"k": ["v"]}) == {"k": ["v"]}


def test_restore_round_trip(gs):
    saved = _free_super_arrows({})
    _restore_super_arrows(saved)
    assert gs.values["push-tile-left"] == "['<Super>Left']"
    assert gs.values["push-tile-right"] == "['<Super>Right', '<Alt>F9']"


@pytest.mark.parametrize("key", [
    "not-in-schema",            # unknown key
    "--help",                   # option-like
    "push-tile-left extra",     # whitespace
    "Push-Tile-Left",           # wrong shape
])
def test_restore_rejects_bad_keys(gs, key):
    _restore_super_arrows({key: ["<Super>Left"]})
    assert gs.sets() == []


@pytest.mark.parametrize("value", ["<Super>Left", ["<Super>Left", 7], None])
def test_restore_rejects_malformed_values(gs, value):
    _restore_super_arrows({"push-tile-left": value})
    assert gs.sets() == []


def test_restore_without_listing_still_restores_well_formed_keys(monkeypatch):
    """If the schema can't be listed, restoring the user's shortcuts still
    matters more; the key-shape check alone keeps arguments safe."""
    calls = []

    def fake(*args):
        calls.append(args)
        return None if args[0] == "list-recursively" else ""
    monkeypatch.setattr(daemon_mod, "_gsettings", fake)
    _restore_super_arrows({"push-tile-left": ["<Super>Left"], "--evil": ["x"]})
    assert [c for c in calls if c[0] == "set"] == [
        ("set", SCHEMA, "push-tile-left", "['<Super>Left']")]
