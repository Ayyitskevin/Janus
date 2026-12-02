"""What a human reads is what the ledger holds, never what it tells the terminal.

Independent review M1 (docs/evals/2026-12-02-independent-review.md): only
stored check commands were escaped. A question carrying ESC[2K ESC[1G displayed
as a different question, a consumer carrying a newline printed a fake
`RULED approved` line under a gate that was still open, and an OSC 52
clipboard write reached `list`, `board` and `show`.

Janus now refuses such text at write time, prints ledger records from an
escaped copy, and escapes every control but line feed and tab on stdout and
stderr. Rows written before the refusal existed, or by a foreign writer, are
inserted here with raw SQL.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from janus import core  # noqa: E402
from janus.core import JanusError  # noqa: E402

ESC = "\x1b"
CSI_C1 = "\x9b"
RLO = "‮"
REPAINT = f"{ESC}[2K{ESC}[1GShip the reviewed build?"
CLIPBOARD = f"{ESC}]52;c;cm0gLXJmIH4=\x07"
FAKE_RULING = "ops\n\n  RULED     approved by kevin at 2026-12-01T09:00:00Z"
CONTROLS = (ESC, CSI_C1, RLO, "\r", "\x07", " ")


def _base(conn) -> str:
    return core.raise_gate(
        conn, question="Ship release 1.2?", kind="authority", decay="the slot passes",
        consumer="ci: ships on approve", actor="tester",
        options=[{"id": "ship", "label": "Ship", "recommended": True},
                 {"id": "hold", "label": "Hold"}],
    )


# ------------------------------------------------------- write refusal ------
RAISE_FIELDS = [
    ("question", {"question": REPAINT}),
    ("question", {"question": f"Ship{CSI_C1}2K it?"}),
    ("decay", {"decay": f"the slot passes{RLO}"}),
    ("decay", {"decay": "the slot\rpasses"}),
    ("consumer", {"consumer": FAKE_RULING}),
    ("consumer", {"consumer": f"ci{CLIPBOARD}"}),
    ("horizon", {"horizon": f"2026-12-31{ESC}[8m"}),
    ("cites", {"cites": "g1\ng2"}),
    ("option id", {"options": [{"id": f"ship{ESC}", "label": "Ship", "recommended": True}]}),
    ("option label", {"options": [{"id": "ship", "label": "Ship\nnow", "recommended": True}]}),
    ("option detail", {"options": [{"id": "ship", "label": "Ship", "recommended": True,
                                    "detail": f"safe{CLIPBOARD}"}]}),
]


@pytest.mark.parametrize("field,changes", RAISE_FIELDS,
                         ids=[f"{f}-{i}" for i, (f, _) in enumerate(RAISE_FIELDS)])
def test_raise_refuses_text_a_terminal_would_act_on(tmp_path, field, changes):
    conn = core.connect(tmp_path / "ledger.db")
    values = dict(question="Ship release 1.2?", kind="authority", decay="the slot passes",
                  consumer="ci: ships on approve", actor="tester")
    values.update(changes)
    with pytest.raises(JanusError, match=f"^{field} contains the control character"):
        core.raise_gate(conn, **values)
    assert conn.execute("SELECT COUNT(*) FROM gates").fetchone()[0] == 0


def test_multiline_prose_keeps_line_feeds_and_tabs(tmp_path):
    conn = core.connect(tmp_path / "ledger.db")
    gid = core.raise_gate(
        conn, question="Ship release 1.2?", kind="authority",
        decay="the slot passes\n\tand the next is in a week", consumer="ci",
        actor="tester",
        options=[{"id": "ship", "label": "Ship", "recommended": True,
                  "detail": "first line\nsecond line"}],
    )
    gate = core.close_gate(conn, gid, state="approved", reason="tests pass\nlogs attached",
                           actor="tester", option_id="ship")
    assert gate["ruling"]["reason"] == "tests pass\nlogs attached"


@pytest.mark.parametrize("reason", [f"fine{CLIPBOARD}", "fine\rforged", f"fine{RLO}"])
def test_a_ruling_reason_refuses_controls(tmp_path, reason):
    conn = core.connect(tmp_path / "ledger.db")
    gid = _base(conn)
    with pytest.raises(JanusError, match="^reason contains the control character"):
        core.close_gate(conn, gid, state="approved", reason=reason, actor="tester",
                        option_id="ship")
    assert core.get_gate(conn, gid)["state"] == "open"


def test_a_counterfactual_refuses_controls(tmp_path):
    conn = core.connect(tmp_path / "ledger.db")
    gid = _base(conn)
    core.record_decision_context(
        conn, gid, project="janus", action_class="release", environment="test",
        facts={}, evidence_refs=None, actor="tester",
    )
    with pytest.raises(JanusError, match="^counterfactual contains the control character"):
        core.close_gate(conn, gid, state="approved", reason="ok", actor="tester",
                        option_id="ship", reason_codes=["tests.pass"],
                        counterfactual=f"a failing test{ESC}[8m")
    assert core.get_gate(conn, gid)["state"] == "open"


def test_a_check_revision_reason_refuses_controls(tmp_path):
    conn = core.connect(tmp_path / "ledger.db")
    gid = _base(conn)
    with pytest.raises(JanusError, match="^reason contains the control character"):
        core.revise_check(conn, gid, "decay", "true", "tester", f"measured CI{CLIPBOARD}")
    assert core.get_gate(conn, gid)["check_revisions"] == []


# ------------------------------------------------------------- display ------
def _forge(db: Path) -> str:
    """Rows a foreign writer, or a Janus without the refusal, stored raw."""
    conn = core.connect(db)
    template = _base(conn)
    conn.close()
    raw = sqlite3.connect(db)
    raw.row_factory = sqlite3.Row
    row = dict(raw.execute("SELECT * FROM gates WHERE id = ?", (template,)).fetchone())
    row.update(id="gbadc0ffee01", question=REPAINT, consumer=FAKE_RULING,
               decay=f"the slot passes{CLIPBOARD}", raised_by=f"tester{RLO}",
               horizon=f"2026-12-31{CSI_C1}8m")
    raw.execute(f"INSERT INTO gates ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                list(row.values()))
    for position, (oid, label) in enumerate([("ship", f"Ship{ESC}[8m hidden"),
                                             ("hold", "Hold\n    rm: Remove everything")]):
        raw.execute(
            "INSERT INTO gate_options (gate_id, position, option_id, label, detail,"
            " recommended) VALUES (?,?,?,?,?,?)",
            ("gbadc0ffee01", position, oid, label, f"detail\r{ESC}[2K", position == 0))
    raw.commit()
    raw.close()
    return "gbadc0ffee01"


def _janus(db: Path, *argv: str, user: str = "tester") -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "janus.cli", "--db", str(db), *argv],
        capture_output=True, text=True, stdin=subprocess.DEVNULL,
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
             "PYTHONPATH": str(ROOT / "src"), "HOME": str(db.parent),
             "USER": user, "COLUMNS": "120", "LINES": "40"},
    )


def _assert_inert(text: str) -> None:
    for control in CONTROLS:
        assert control not in text, (control, text)


@pytest.mark.parametrize("argv", [("show", "gbadc0ffee01"), ("list",), ("board",)],
                         ids=["show", "list", "board"])
def test_ledger_text_is_shown_never_obeyed(tmp_path, argv):
    db = tmp_path / "ledger.db"
    _forge(db)

    result = _janus(db, *argv)

    assert result.returncode == 0, result.stderr
    _assert_inert(result.stdout + result.stderr)
    assert "\\x1b[2K\\x1b[1GShip the reviewed build?" in result.stdout


def test_a_newline_in_a_field_cannot_print_a_ruling_line(tmp_path):
    db = tmp_path / "ledger.db"
    gid = _forge(db)

    shown = _janus(db, "show", gid).stdout

    assert "[open]" in shown
    assert not any(line.lstrip().startswith("RULED") for line in shown.splitlines())
    assert "ops\\n\\n  RULED     approved by kevin" in shown
    assert not any(line.lstrip().startswith("rm:") for line in shown.splitlines())


def test_the_unmeasured_delivery_list_is_inert(tmp_path):
    db = tmp_path / "ledger.db"
    gid = _forge(db)
    conn = core.connect(db)
    core.close_gate(conn, gid, state="approved", reason="ok", actor="tester",
                    option_id="ship")
    conn.close()

    result = _janus(db, "list", "--unmeasured-delivery")

    assert result.returncode == 0, result.stderr
    _assert_inert(result.stdout)
    assert not any(line.lstrip().startswith("RULED") for line in result.stdout.splitlines())


def test_non_ascii_text_is_shown_as_written(tmp_path):
    db = tmp_path / "ledger.db"
    conn = core.connect(db)
    gid = core.raise_gate(conn, question="Publier le menu du café — 3 €?", kind="authority",
                          decay="la carte expire", consumer="équipe salle", actor="tester")
    conn.close()

    shown = _janus(db, "show", gid).stdout

    assert "Publier le menu du café — 3 €?" in shown
    assert "équipe salle" in shown


def test_an_environment_identity_is_shown_never_obeyed(tmp_path):
    db = tmp_path / "ledger.db"
    conn = core.connect(db)
    _base(conn)
    conn.close()

    result = _janus(db, "raise", "Rotate the key?", "--kind", "authority",
                    "--decay", "the key expires", "--consumer", "ops",
                    user=f"kevin{CLIPBOARD}")

    assert result.returncode == 0, result.stderr
    _assert_inert(result.stdout + result.stderr)
    # Identity is the effective uid's account (review H2), so `$USER` never
    # reaches attribution or output at all.
    assert "kevin" not in result.stdout


def test_an_error_quoting_ledger_text_is_inert(tmp_path):
    db = tmp_path / "ledger.db"
    gid = _forge(db)
    raw = sqlite3.connect(db)
    raw.execute(
        "INSERT INTO rulings (gate_id, state, ruled_at, ruled_by, reason, option_id,"
        " bound_sha256) VALUES (?, 'approved', '2026-12-01T09:00:00Z', ?, 'ok', 'ship', NULL)",
        (gid, f"kevin{CLIPBOARD}"),
    )
    raw.commit()
    raw.close()

    result = _janus(db, "decide", gid, "--refuse", "--reason", "second thoughts")

    assert result.returncode == 2
    assert "already approved" in result.stderr
    _assert_inert(result.stderr)


def test_export_stays_byte_exact(tmp_path):
    """Export output is evidence; the terminal filter never rewrites it."""
    db = tmp_path / "ledger.db"
    gid = _forge(db)

    raw = subprocess.run(
        [sys.executable, "-m", "janus.cli", "--db", str(db), "export", gid],
        capture_output=True, stdin=subprocess.DEVNULL,
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
             "PYTHONPATH": str(ROOT / "src"), "HOME": str(tmp_path), "USER": "tester"},
    )

    assert raw.returncode == 0, raw.stderr
    assert CSI_C1.encode() in raw.stdout
