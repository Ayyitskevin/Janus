"""`doctor` sees a damaged schema and a row no reader can use (re-review L3).

A renamed `rulings` column passed `doctor`, then `show` crashed with a KeyError;
a malformed digest or timestamp passed `doctor` but broke `export`, `board` and
`stats`. `doctor` now compares every table with the packaged migrations, runs
SQLite's quick_check, and runs the exporter's validation over every record; and
a command that meets such a row says so in a sentence.
"""

from __future__ import annotations

import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

from janus import core

ROOT = Path(__file__).resolve().parents[1]


def _janus(db: Path, *argv: str | bytes) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "janus.cli", "--db", str(db), *argv],
        capture_output=True, text=True, stdin=subprocess.DEVNULL,
        env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(ROOT / "src"),
             "HOME": str(db.parent), "USER": "tester", "LC_ALL": "C.UTF-8"},
    )


def _ledger(tmp_path: Path) -> tuple[Path, str]:
    db = tmp_path / "ledger.db"
    with closing(core.connect(db)) as conn:
        gid = core.raise_gate(conn, question="Ship release 1.2?", kind="authority",
                              decay="the release slips", consumer="ci", actor="tester")
        core.close_gate(conn, gid, state="approved", reason="tests pass", actor="tester")
    return db, gid


def _raw(db: Path, *statements: str) -> None:
    with closing(sqlite3.connect(db)) as conn:
        for statement in statements:
            conn.execute(statement)
        conn.commit()


def test_an_honest_ledger_passes_the_schema_and_row_checks(tmp_path):
    db, _ = _ledger(tmp_path)
    result = _janus(db, "doctor")
    assert result.returncode == 0, result.stdout
    assert "schema      every table matches the packaged migrations" in result.stdout
    assert "rows        every record passes the exporter's validation" in result.stdout


def test_a_renamed_column_is_reported_and_show_says_so(tmp_path):
    db, gid = _ledger(tmp_path)
    _raw(db, "ALTER TABLE observations RENAME COLUMN note TO remark")

    doctor = _janus(db, "doctor")
    assert doctor.returncode == 1
    assert "schema      FAILED — table observations differs from the packaged migrations" \
        in doctor.stdout
    assert "rows        not checked" in doctor.stdout

    shown = _janus(db, "show", gid)
    assert "Traceback" not in shown.stderr, shown.stderr


def test_a_table_no_migration_created_is_reported(tmp_path):
    db, _ = _ledger(tmp_path)
    _raw(db, "CREATE TABLE notes (x TEXT)")
    with closing(core.connect(db)) as conn:
        assert core.schema_findings(conn) == [
            "table notes is not created by any applied migration"]


def test_a_malformed_timestamp_is_reported_and_board_answers_in_a_sentence(tmp_path):
    db, _ = _ledger(tmp_path)
    _raw(db, "INSERT INTO gates (id, question, kind, raised_at, raised_by, decay, consumer)"
             " VALUES ('g0123456789a', 'Q?', 'authority', 'yesterday', 'kevin', 'x', 'ci')")

    doctor = _janus(db, "doctor")
    assert doctor.returncode == 1
    assert "rows        FAILED — the exporter refuses this ledger" in doctor.stdout
    assert "g0123456789a.raised_at" in doctor.stdout

    for argv in (("board",), ("stats",)):
        result = _janus(db, *argv)
        assert "Traceback" not in result.stderr, (argv, result.stderr)
    board = _janus(db, "board")
    assert board.returncode == 2
    assert "a ledger row is malformed" in board.stderr and "janus doctor" in board.stderr


def test_text_that_is_not_utf8_is_a_sentence(tmp_path):
    db, _ = _ledger(tmp_path)
    result = subprocess.run(
        [sys.executable, "-m", "janus.cli", "--db", str(db), "raise", b"Ship \xff?",
         "--kind", "authority", "--decay", "x", "--consumer", "ci"],
        capture_output=True, stdin=subprocess.DEVNULL,
        env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(ROOT / "src"),
             "HOME": str(db.parent), "USER": "tester", "LC_ALL": "C.UTF-8"},
    )
    stderr = result.stderr.decode("utf-8", "replace")
    assert result.returncode == 2
    assert "Traceback" not in stderr, stderr
    assert "not valid UTF-8" in stderr
