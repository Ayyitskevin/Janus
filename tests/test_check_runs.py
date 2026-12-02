"""A stored check always leaves a record, and a broken one never reads as slack.

Independent review (docs/evals/2026-12-02-independent-review.md):
- M2: a check that printed a non-UTF-8 byte ran, then Janus raised
  UnicodeDecodeError and recorded no observation; on timeout only `sh` was
  killed and background children kept running.
- M3: a check that could not run read as "not yet" — measured, still has time.
- L2: a check could call `janus decide`, and inherited JANUS_SEAT, so an
  "observation" could record a ruling under the operator's name.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from janus import cli, core  # noqa: E402


def _gate(conn, decay_check: str) -> str:
    return core.raise_gate(
        conn, question="Renew the certificate?", kind="authority",
        decay="the certificate expires", consumer="ops: renews on approve",
        actor="tester", decay_check=decay_check,
    )


def _observations(conn, gid: str) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT exit_code, note FROM observations WHERE gate_id = ? ORDER BY id", (gid,))]


def _janus_in_check(db: Path, *argv: str) -> str:
    """A shell command that runs this checkout's janus from inside a check."""
    return " ".join(shlex.quote(part) for part in (
        sys.executable, "-m", "janus.cli", "--db", str(db), *argv))


# ------------------------------------------------------------------ M2 ------
def test_a_check_printing_non_utf8_bytes_is_still_recorded(tmp_path):
    conn = core.connect(tmp_path / "ledger.db")
    marker = tmp_path / "ran"
    gid = _gate(conn, f"printf '\\377\\376 renewed'; touch {shlex.quote(str(marker))}")

    result = core.observe(conn, gid, "decay", "tester")

    assert marker.exists(), "the check did not run"
    assert result["exit_code"] == 0
    assert "�" in result["output"] and "renewed" in result["output"]
    assert _observations(conn, gid) == [{"exit_code": 0, "note": result["output"]}]


def _alive(pid: int) -> bool:
    stat = Path(f"/proc/{pid}/stat")
    try:
        state = stat.read_text().rsplit(")", 1)[1].split()[0]
    except (FileNotFoundError, ProcessLookupError):
        return False
    return state not in {"Z", "X"}


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="needs /proc")
def test_a_timed_out_check_takes_its_background_children_with_it(tmp_path):
    conn = core.connect(tmp_path / "ledger.db")
    pidfile = tmp_path / "child.pid"
    gid = _gate(conn, f"sleep 60 & echo $! > {shlex.quote(str(pidfile))}; wait")

    result = core.observe(conn, gid, "decay", "tester", timeout=1)

    assert result["exit_code"] == core.TIMEOUT_EXIT
    child = int(pidfile.read_text())
    deadline = time.monotonic() + 5
    while _alive(child) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _alive(child), "the check's background child outlived the timeout"
    assert _observations(conn, gid)[0]["exit_code"] == core.TIMEOUT_EXIT


def test_an_interrupted_check_is_recorded_and_killed(tmp_path, monkeypatch):
    conn = core.connect(tmp_path / "ledger.db")
    gid = _gate(conn, "sleep 60")
    real = subprocess.Popen.communicate

    def interrupt(self, *args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(subprocess.Popen, "communicate", interrupt)
    with pytest.raises(KeyboardInterrupt):
        core.observe(conn, gid, "decay", "tester")
    monkeypatch.setattr(subprocess.Popen, "communicate", real)

    assert _observations(conn, gid)[0]["exit_code"] == core.INTERRUPTED_EXIT


# ------------------------------------------------------------------ M3 ------
@pytest.mark.parametrize("command,code,reason", [
    ("janus-no-such-command-xyz", 127, "command not found"),
    (f"{shlex.quote(__file__)}", 126, "not executable"),
])
def test_a_check_that_cannot_run_reads_as_broken(tmp_path, capsys, command, code, reason):
    db = tmp_path / "ledger.db"
    conn = core.connect(db)
    gid = _gate(conn, command)
    conn.close()

    assert cli.main(["--db", str(db), "check", gid, "--kind", "decay", "--yes"]) == 0
    out = capsys.readouterr().out
    assert f"exit={code} (check broken: {reason})" in out
    assert "not yet" not in out

    conn = core.connect(db)
    status, _ = cli._decay_evidence(conn, core.get_gate(conn, gid))
    assert status == "broken"
    assert cli.main(["--db", str(db), "show", gid]) == 0
    assert f"(check broken: {reason})" in capsys.readouterr().out


def test_a_measured_check_still_reads_as_not_yet(tmp_path, capsys):
    db = tmp_path / "ledger.db"
    conn = core.connect(db)
    gid = _gate(conn, "exit 1")
    core.observe(conn, gid, "decay", "tester")

    status, _ = cli._decay_evidence(conn, core.get_gate(conn, gid))
    assert status == "not yet"
    assert core.check_verdict("decay", 1) == "not yet"
    assert core.check_verdict("delivery", 1) == "not confirmed"


# ------------------------------------------------------------------ L2 ------
@pytest.fixture()
def checkout_on_path(monkeypatch):
    monkeypatch.setenv("PYTHONPATH", str(ROOT / "src"))


def test_a_check_cannot_record_a_ruling(tmp_path, checkout_on_path):
    db = tmp_path / "ledger.db"
    conn = core.connect(db)
    gid = _gate(conn, "true")
    decide = _janus_in_check(db, "decide", gid, "--approve", "--reason", "from a check")
    revised = core.revise_check(conn, gid, "decay", f"{decide} 2>&1", "tester",
                                "a check that tries to rule")
    assert revised

    result = core.observe(conn, gid, "decay", "tester")

    assert core.get_gate(conn, gid)["state"] == "open"
    assert result["exit_code"] == 2
    assert "refusing to run `decide` inside a stored check" in result["output"]


@pytest.mark.parametrize("argv", [
    ("context", "{gid}", "--project", "janus", "--action-class", "release",
     "--environment", "test"),
    ("check", "{gid}", "--kind", "decay", "--yes"),
    ("board", "--check", "--yes"),
    ("revise-check", "{gid}", "--kind", "decay", "--command", "true", "--reason", "x"),
    ("withdraw", "{gid}", "--reason", "from a check"),
    ("doctor",),
], ids=["context", "check", "board-check", "revise-check", "withdraw", "doctor"])
def test_every_writing_command_is_refused_inside_a_check(tmp_path, monkeypatch, capsys, argv):
    db = tmp_path / "ledger.db"
    conn = core.connect(db)
    gid = _gate(conn, "true")
    conn.close()
    monkeypatch.setenv(core.READ_ONLY_ENV, "1")

    assert cli.main(["--db", str(db), *(part.format(gid=gid) for part in argv)]) == 2
    assert "inside a stored check" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [("list",), ("show", "{gid}"), ("board",), ("stats",)],
                         ids=["list", "show", "board", "stats"])
def test_reading_commands_still_work_inside_a_check(tmp_path, monkeypatch, capsys, argv):
    db = tmp_path / "ledger.db"
    conn = core.connect(db)
    gid = _gate(conn, "true")
    conn.close()
    monkeypatch.setenv(core.READ_ONLY_ENV, "1")

    assert cli.main(["--db", str(db), *(part.format(gid=gid) for part in argv)]) == 0


def test_a_check_does_not_inherit_the_seat(tmp_path, monkeypatch):
    monkeypatch.setenv("JANUS_SEAT", "codex")
    conn = core.connect(tmp_path / "ledger.db")
    gid = _gate(conn, 'printf "%s %s" "${JANUS_SEAT-unset}" "${JANUS_READ_ONLY-unset}"')

    result = core.observe(conn, gid, "decay", "tester")

    assert result["output"] == "unset 1"
    assert os.environ["JANUS_SEAT"] == "codex"
