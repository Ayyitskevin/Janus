"""`doctor` compares guards as SQL, not as text with `--` cut out (re-review R3).

`doctor` compares every trigger with the packaged migrations. The comparison
stripped `--` to the end of the line wherever it appeared, including inside a
string literal, so a guard rewritten never to fire could normalize to its
packaged text: `RAISE(ABORT, 'janus:--') WHERE 0; SELECT ('` on one line and
the rest of the message on the next. All UPDATE and DELETE guards were
rewritten that way, a gate's question was changed, and `doctor` printed
"triggers match the packaged migrations".
"""

from __future__ import annotations

import re
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from janus import core

ROOT = Path(__file__).resolve().parents[1]


def _ledger(tmp_path: Path) -> tuple[Path, str]:
    db = tmp_path / "ledger.db"
    with closing(core.connect(db)) as conn:
        gid = core.raise_gate(conn, question="Ship release 1.2?", kind="authority",
                              decay="the release slips", consumer="ci", actor="tester")
    return db, gid


def _doctor(db: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "janus.cli", "--db", str(db), "doctor"],
        capture_output=True, text=True, stdin=subprocess.DEVNULL,
        env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(ROOT / "src"),
             "HOME": str(db.parent), "USER": "tester"},
    )


def _forge(conn: sqlite3.Connection, name: str) -> None:
    """Rewrite one guard so it never fires but naively normalizes unchanged."""
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = ?", (name,)).fetchone()[0]
    head, message = re.fullmatch(
        r"(.*?)BEGIN SELECT RAISE\(ABORT, 'janus:(.*)'\); END", sql, re.S).groups()
    conn.execute(f"DROP TRIGGER {name}")
    conn.execute(f"{head}BEGIN SELECT RAISE(ABORT, 'janus:--') WHERE 0; SELECT ('\n"
                 f"{message}'); END")


def test_a_guard_rewritten_inside_a_string_literal_is_reported(tmp_path):
    db, gid = _ledger(tmp_path)
    with closing(sqlite3.connect(db)) as conn:
        _forge(conn, "gates_no_update")
        conn.commit()
        conn.execute("UPDATE gates SET question = 'Delete the production database?'")
        conn.commit()

    result = _doctor(db)

    assert result.returncode == 1, result.stdout
    assert "trigger gates_no_update differs from its migration" in result.stdout
    assert "triggers    match the packaged migrations" not in result.stdout


def test_every_rewritten_guard_is_named(tmp_path):
    db, _ = _ledger(tmp_path)
    with closing(sqlite3.connect(db)) as conn:
        names = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'trigger'"
            " AND (name LIKE '%\\_no\\_update' ESCAPE '\\'"
            "      OR name LIKE '%\\_no\\_delete' ESCAPE '\\')")]
        for name in names:
            _forge(conn, name)
        conn.commit()

    with closing(core.connect(db)) as conn:
        findings = core.trigger_findings(conn)
    assert len(names) >= 14
    assert findings == [f"trigger {name} differs from its migration" for name in sorted(names)]


@pytest.mark.parametrize("sql,normalized", [
    ("SELECT 'a--b'  -- a comment\nFROM t;", "SELECT 'a--b' FROM t"),
    ("SELECT /* note */ 1", "SELECT 1"),
    ("SELECT 'it''s -- here'", "SELECT 'it''s -- here'"),
    ('SELECT "col--name" FROM [odd--table]', 'SELECT "col--name" FROM [odd--table]'),
    ("SELECT '  two   spaces  '", "SELECT '  two   spaces  '"),
    ("SELECT 1 -- unterminated", "SELECT 1"),
])
def test_normalized_sql_reads_literals_as_sqlite_does(sql, normalized):
    assert core._normalized_sql(sql) == normalized


def test_a_harmless_comment_or_space_change_still_matches(tmp_path):
    """Only what SQLite would execute is compared."""
    db, _ = _ledger(tmp_path)
    with closing(sqlite3.connect(db)) as conn:
        sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'gates_no_update'").fetchone()[0]
        conn.execute("DROP TRIGGER gates_no_update")
        edited = re.sub(r"\s+BEGIN", " /* reviewed */ -- the gate table\n   BEGIN", sql,
                        count=1)
        assert "/* reviewed */ --" in edited
        conn.execute(edited)
        conn.commit()
    with closing(core.connect(db)) as conn:
        assert core.trigger_findings(conn) == []


def test_doctor_reports_rows_pointing_at_a_missing_gate(tmp_path):
    """Janus enforces foreign keys on every write; a raw writer need not."""
    db, gid = _ledger(tmp_path)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "INSERT INTO observations (gate_id, at, kind, command, exit_code)"
            " VALUES ('gnosuchgate1', ?, 'decay', 'true', 0)", (core.now(),))
        conn.commit()

    result = _doctor(db)

    assert result.returncode == 1
    assert ("references  FAILED — observations holds 1 row(s) pointing at a missing gates "
            "row") in result.stdout


def test_an_honest_ledger_passes_every_doctor_check(tmp_path):
    db, _ = _ledger(tmp_path)
    result = _doctor(db)
    assert result.returncode == 0, result.stdout
    for line in ("triggers    match the packaged migrations",
                 "references  every row points at a gate the ledger holds"):
        assert line in result.stdout
