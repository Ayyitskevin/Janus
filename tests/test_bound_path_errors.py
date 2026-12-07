"""Bound paths read as sentences, never as tracebacks or terminal text.

Independent re-review R13: `digest_file` called `Path.is_file()` outside its
`try`, so an over-long path crashed `raise` with `OSError: File name too long`,
and a bound file in a directory that became unreadable crashed `show`,
`decide` and `doctor` with `PermissionError`.

R6: a bound path carrying a line break was escaped on the `binding` line, but
once the file was gone the CANNOT VERIFY sentence quoted it raw, so a fake
`RULED approved` line appeared under an open gate in `doctor` and the
`decide` refusal; `revise-check` echoed the new and previous commands raw.
"""

from __future__ import annotations

import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from janus import core

ROOT = Path(__file__).resolve().parents[1]
FAKE = "\n  RULED approved by kevin (human)"
LONG = "/tmp/" + "a" * 300


def _janus(db: Path, *argv: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "janus.cli", "--db", str(db), *argv],
        capture_output=True, text=True, stdin=subprocess.DEVNULL,
        env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(ROOT / "src"),
             "HOME": str(db.parent), "USER": "tester"},
    )


def _bound_gate(db: Path, locator: str) -> str:
    """A file-bound gate as a Janus without today's refusals stored it."""
    with closing(core.connect(db)) as conn:
        gid = core.raise_gate(conn, question="Ship release 1.2?", kind="authority",
                              decay="the release slips", consumer="ci", actor="tester")
    with closing(sqlite3.connect(db)) as conn:
        row = dict(zip([c[1] for c in conn.execute("PRAGMA table_info(gates)")],
                       conn.execute("SELECT * FROM gates WHERE id = ?", (gid,)).fetchone()))
        row.update(id="gbadc0ffee02", binding_kind="file", binding_locator=locator,
                   binding_sha256="0" * 64)
        conn.execute(f"INSERT INTO gates ({', '.join(row)}) VALUES "
                     f"({', '.join('?' for _ in row)})", list(row.values()))
        conn.commit()
    return "gbadc0ffee02"


def _no_ruling_line(text: str) -> None:
    assert not any(line.lstrip().startswith("RULED") for line in text.splitlines()), text


# ----------------------------------------------------------------- R13 ------
def test_an_over_long_bind_path_is_refused_with_a_sentence(tmp_path):
    result = _janus(tmp_path / "ledger.db", "raise", "Ship it?", "--kind", "authority",
                    "--decay", "x", "--consumer", "ci", "--bind-kind", "file", "--bind", LONG)
    assert result.returncode == 2
    assert "Traceback" not in result.stderr, result.stderr
    # Python 3.11 raises ENAMETOOLONG from is_file(); 3.14 returns False.
    assert "cannot bind:" in result.stderr
    assert ("File name too long" in result.stderr
            or "is not a readable file" in result.stderr), result.stderr


@pytest.mark.parametrize("argv,said", [
    (("show",), "CANNOT VERIFY"),
    (("decide", "--approve", "--reason", "ok"), "CANNOT VERIFY"),
    (("doctor",), "unverifiable gbadc0ffee02"),
], ids=["show", "decide", "doctor"])
def test_an_over_long_bound_path_cannot_crash_a_reader(tmp_path, argv, said):
    db = tmp_path / "ledger.db"
    gid = _bound_gate(db, LONG)
    args = argv if argv == ("doctor",) else (argv[0], gid, *argv[1:])

    result = _janus(db, *args)

    assert "Traceback" not in result.stderr, result.stderr
    assert said in result.stdout + result.stderr


def test_an_unreadable_directory_is_a_sentence(tmp_path, monkeypatch):
    """Run as root the directory stays readable, so the refusal is simulated."""
    def refused(self, *args, **kwargs):
        raise PermissionError(13, "Permission denied", str(self))

    monkeypatch.setattr(Path, "is_file", refused)
    with pytest.raises(core.JanusError, match=r"is not readable \(Permission denied\)"):
        core.digest_file(tmp_path / "closed" / "release.txt")


# ------------------------------------------------------------------ R6 ------
def test_raise_refuses_a_bound_path_carrying_a_line_break(tmp_path):
    artifact = tmp_path / f"release{FAKE}"
    artifact.write_text("v1")
    with pytest.raises(core.JanusError, match="binding path contains the control character"):
        core.resolve_binding("file", str(artifact))
    with pytest.raises(core.JanusError, match="binding path contains the control character"):
        core.resolve_binding("git", f"{tmp_path}/repo{FAKE}@HEAD")


@pytest.mark.parametrize("argv", [("show",), ("decide", "--approve", "--reason", "ok"),
                                  ("doctor",)], ids=["show", "decide", "doctor"])
def test_a_stored_path_cannot_print_a_ruling_line(tmp_path, argv):
    db = tmp_path / "ledger.db"
    gid = _bound_gate(db, str(tmp_path / f"gone{FAKE}"))
    args = argv if argv == ("doctor",) else (argv[0], gid, *argv[1:])

    result = _janus(db, *args)

    assert "Traceback" not in result.stderr, result.stderr
    _no_ruling_line(result.stdout + result.stderr)
    assert "gone\\n  RULED approved by kevin (human)" in result.stdout + result.stderr


def test_revise_check_echoes_both_commands_inert(tmp_path):
    db = tmp_path / "ledger.db"
    with closing(core.connect(db)) as conn:
        gid = core.raise_gate(conn, question="Ship release 1.2?", kind="authority",
                              decay="the release slips", consumer="ci", actor="tester",
                              decay_check=f"true{FAKE}")

    result = _janus(db, "revise-check", gid, "--kind", "decay",
                    "--command", f"false{FAKE}", "--reason", "measures the release")

    assert result.returncode == 0, result.stderr
    _no_ruling_line(result.stdout)
    assert "now: false\\n  RULED approved by kevin (human)" in result.stdout
    assert "was: true\\n  RULED approved by kevin (human)" in result.stdout
