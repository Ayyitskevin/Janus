"""What an agent polls is data, and what it is told on failure points the right way.

Usability review 2026-12-03 (U9-U11):
- U9: `board` and `check` had no JSON; every failure, a busy ledger included,
  exited 2; `raise --json --quiet` silently printed only the id; a git check
  that died (exit 128) read as "not yet". Option `recommended` deliberately
  stays 1/0, because an existing reader consumes `list --json`.
- U10: a duplicate `--option` id was refused as "gate options are append-only.
  Run `janus show` on the gate" with no gate in existence; the option format
  was undocumented; a horizon already past was accepted silently.
- U11: `--db` and `--seat` were refused after the subcommand; `JANUS_DB`,
  `JANUS_SEAT` and the 280-character question limit were in no help text; the
  quickstart's `revise-check --command "..."` stored a check that could never
  answer.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]

from janus import cli, core  # noqa: E402
from janus.core import JanusError  # noqa: E402

GATE = dict(question="Renew the certificate?", kind="authority",
            decay="the certificate expires", consumer="ops: renews on approve",
            actor="tester")


def _env(home: Path, **extra: str) -> dict[str, str]:
    return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "PYTHONPATH": str(ROOT / "src"), "HOME": str(home), "USER": "tester",
            "COLUMNS": "110", "LINES": "60", **extra}


def _janus(db: Path, *argv: str, global_db: bool = True, **env: str):
    prefix = ("--db", str(db)) if global_db else ()
    return subprocess.run(
        [sys.executable, "-m", "janus.cli", *prefix, *argv],
        capture_output=True, text=True, stdin=subprocess.DEVNULL,
        env=_env(db.parent, **env),
    )


def _gate(conn, question: str, **fields) -> str:
    return core.raise_gate(conn, **{**GATE, "question": question, **fields})


def _gate_count(db: Path) -> int:
    conn = core.connect(db)
    try:
        return conn.execute("SELECT COUNT(*) FROM gates").fetchone()[0]
    finally:
        conn.close()


# ------------------------------------------------------------ board --json --
@pytest.fixture()
def board_ledger(tmp_path):
    """One gate of every kind the board accounts for, plus one it does not."""
    db = tmp_path / "board.db"
    conn = core.connect(db)
    ids = {}
    ids["unmeasured"] = _gate(conn, "Unmeasured open gate?")
    ids["not_yet"] = _gate(conn, "Measured, still has time?", decay_check="exit 1")
    ids["landed"] = _gate(conn, "Decay already landed?", decay_check="true")
    ids["overdue"] = _gate(conn, "Past its horizon?", horizon="2000-01-01")
    core.observe(conn, ids["not_yet"], "decay", "tester")
    core.observe(conn, ids["landed"], "decay", "tester")
    ids["promised"] = _gate(conn, "Promise not yet kept?", delivery_check="false")
    ids["no_check"] = _gate(conn, "Approved, delivery unmeasured?")
    ids["delivered"] = _gate(conn, "Promise kept?", delivery_check="true")
    for key in ("promised", "no_check", "delivered"):
        core.close_gate(conn, ids[key], state="approved", reason="yes", actor="kevin")
    core.observe(conn, ids["promised"], "delivery", "tester")
    core.observe(conn, ids["delivered"], "delivery", "tester")
    conn.close()
    return db, ids


def test_board_json_lists_the_text_boards_gates_in_its_order(board_ledger):
    db, ids = board_ledger
    text = _janus(db, "board", "--all")
    data = _janus(db, "board", "--json")
    assert text.returncode == 0 and data.returncode == 0, data.stderr
    board = json.loads(data.stdout)

    listed = [gate["id"] for gate in board["gates"]]
    shown = sorted((gid for gid in ids.values() if gid in text.stdout), key=text.stdout.index)
    # The text board counts unmeasured approvals instead of listing them.
    assert listed[:len(shown)] == shown
    assert listed[len(shown):] == [ids["no_check"]]
    assert ids["delivered"] not in listed, "a kept promise has left both views"
    assert listed[0] == ids["landed"]
    assert board["counts"] == {"waiting": 4, "promised": 1, "unmeasured_delivery": 1}
    assert "Unmeasured approvals: 1" in text.stdout
    assert board["checks"] is None

    by_id = {gate["id"]: gate for gate in board["gates"]}
    for gate in board["gates"]:
        assert {"id", "question", "kind", "state", "overdue", "horizon",
                "decay_evidence", "delivery_state", "delivery_evidence"} <= set(gate)
        assert isinstance(gate["overdue"], bool)
    assert by_id[ids["landed"]]["decay_evidence"]["status"] == "landed"
    assert by_id[ids["landed"]]["decay_evidence"]["exit_code"] == 0
    assert by_id[ids["not_yet"]]["decay_evidence"]["status"] == "not yet"
    assert isinstance(by_id[ids["not_yet"]]["decay_evidence"]["observation_age_seconds"], int)
    assert by_id[ids["unmeasured"]]["decay_evidence"] == {
        "status": "unmeasured", "exit_code": None, "verdict": None,
        "observed_at": None, "observation_age_seconds": None}
    assert by_id[ids["overdue"]]["overdue"] is True
    assert by_id[ids["overdue"]]["horizon"] == "2000-01-01"
    assert by_id[ids["unmeasured"]]["delivery_state"] is None
    promised = by_id[ids["promised"]]
    assert (promised["state"], promised["delivery_state"]) == ("approved", "promised")
    assert promised["delivery_evidence"]["status"] == "not landed"
    assert promised["delivery_evidence"]["check"] == "false"
    assert by_id[ids["no_check"]]["delivery_state"] == "unmeasured"


def test_board_check_json_reports_the_checks_it_just_ran(board_ledger):
    db, ids = board_ledger
    result = _janus(db, "board", "--check", "--yes", "--json")
    assert result.returncode == 0, result.stderr
    board = json.loads(result.stdout)  # the preview went to stderr
    assert "about to run" in result.stderr and "about to run" not in result.stdout

    ran = {(check["gate_id"], check["kind"]): check for check in board["checks"]}
    assert set(ran) == {(ids["not_yet"], "decay"), (ids["landed"], "decay"),
                        (ids["promised"], "delivery"), (ids["delivered"], "delivery")}
    assert all(check["recorded"] is True for check in ran.values())
    assert ran[ids["not_yet"], "decay"]["exit_code"] == 1
    assert ran[ids["not_yet"], "decay"]["status"] == "not yet"
    assert ran[ids["promised"], "delivery"]["verdict"] == "not confirmed"
    assert ran[ids["delivered"], "delivery"]["status"] == "delivered"
    assert ids["delivered"] not in [gate["id"] for gate in board["gates"]]


def test_board_check_json_does_not_imply_yes(tmp_path):
    db = tmp_path / "board.db"
    marker = tmp_path / "MUST_NOT_RUN"
    conn = core.connect(db)
    _gate(conn, "Unattended?", decay_check=f"touch {marker}")
    conn.close()

    result = _janus(db, "board", "--check", "--json")

    assert result.returncode == 2
    assert result.stdout == ""
    assert "refusing to run stored commands unattended" in result.stderr
    assert not marker.exists()


# ------------------------------------------------------------ check --json --
@pytest.mark.parametrize("command,code,status,verdict", [
    ("exit 1", 1, "not yet", "not yet"),
    ("true", 0, "landed", "occurred"),
    ("janus-no-such-command-xyz", 127, "broken", "check broken: command not found"),
])
def test_check_json_reports_the_outcome_and_exits_zero(tmp_path, command, code, status, verdict):
    db = tmp_path / "check.db"
    conn = core.connect(db)
    gid = _gate(conn, "Check me?", decay_check=command)
    conn.close()

    result = _janus(db, "check", gid, "--yes", "--json")

    assert result.returncode == 0, result.stderr
    outcome = json.loads(result.stdout)
    assert outcome["gate_id"] == gid and outcome["kind"] == "decay"
    assert outcome["command"] == command
    assert (outcome["exit_code"], outcome["status"], outcome["verdict"]) == (code, status, verdict)
    assert outcome["recorded"] is True and outcome["error"] is None
    assert command in result.stderr, "the preview goes to stderr"
    conn = core.connect(db)
    assert core.latest_decay_observation(conn, gid)["exit_code"] == code


def test_check_json_does_not_imply_yes(tmp_path):
    db = tmp_path / "check.db"
    marker = tmp_path / "MUST_NOT_RUN"
    conn = core.connect(db)
    gid = _gate(conn, "Unattended?", decay_check=f"touch {marker}")
    conn.close()

    result = _janus(db, "check", gid, "--json")

    assert result.returncode == 2
    assert result.stdout == ""
    assert f"touch {marker}" in result.stderr
    assert not marker.exists()


def test_check_json_decline_prints_an_unrecorded_outcome(tmp_path, capsys, monkeypatch):
    conn = core.connect(tmp_path / "check.db")
    marker = tmp_path / "DECLINED_MUST_NOT_RUN"
    gid = _gate(conn, "Declined?", decay_check=f"touch {marker}")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda *_prompt: "no")
    args = SimpleNamespace(gate_id=gid, kind="decay", seat="tester", yes=False, json=True)

    assert cli.cmd_check(args, conn) == 0

    captured = capsys.readouterr()
    outcome = json.loads(captured.out)
    assert outcome["recorded"] is False and outcome["exit_code"] is None
    assert "declined" in outcome["error"]
    assert "run it? [y/N]" in captured.err and "nothing run" in captured.err
    assert not marker.exists()
    assert core.latest_decay_observation(conn, gid) is None


# --------------------------------------------------------- lock-busy exit ---
def _while_locked(db: Path, *argv: str) -> subprocess.CompletedProcess:
    holder = sqlite3.connect(db, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        return subprocess.run(
            [sys.executable, "-c",
             "import sqlite3, sys; from janus import cli;"
             "real = sqlite3.connect;"
             "sqlite3.connect = lambda *a, **k: real(*a, **{**k, 'timeout': 0.1});"
             "sys.exit(cli.main(sys.argv[1:]))",
             "--db", str(db), *argv],
            capture_output=True, text=True, stdin=subprocess.DEVNULL,
            env=_env(db.parent),
        )
    finally:
        holder.execute("ROLLBACK")
        holder.close()


RAISE = ("raise", "Renew?", "--kind", "authority", "--decay", "it expires", "--consumer", "ops")


def test_a_busy_raise_exits_75_and_names_the_safe_retry(tmp_path):
    db = tmp_path / "ledger.db"
    core.connect(db).close()

    result = _while_locked(db, *RAISE)

    assert result.returncode == cli.EX_TEMPFAIL == 75, result.stderr
    assert "Traceback" not in result.stderr
    assert "database is locked" in result.stderr
    assert "--request-id" in result.stderr
    assert "janus show" not in result.stderr, "there is no gate to show yet"
    assert _gate_count(db) == 0


def test_a_busy_raise_with_a_request_id_says_to_reuse_it(tmp_path):
    db = tmp_path / "ledger.db"
    core.connect(db).close()

    result = _while_locked(db, *RAISE, "--request-id", "renew-1")

    assert result.returncode == 75, result.stderr
    assert "same --request-id renew-1" in result.stderr
    assert "janus show" not in result.stderr
    retry = _janus(db, *RAISE, "--request-id", "renew-1", "--quiet")
    assert retry.returncode == 0 and _gate_count(db) == 1


def test_a_busy_ruling_exits_75_and_names_its_gate(tmp_path):
    db = tmp_path / "ledger.db"
    conn = core.connect(db)
    gid = _gate(conn, "Busy ruling?")
    conn.close()

    result = _while_locked(db, "decide", gid, "--approve", "--reason", "yes")

    assert result.returncode == 75, result.stderr
    assert f"janus show {gid}" in result.stderr


def test_a_refusal_still_exits_2(tmp_path):
    result = _janus(tmp_path / "ledger.db", "show", "g000000000ff")
    assert result.returncode == 2
    assert "no such gate" in result.stderr


# ------------------------------------------------------------ raise shapes --
def test_raise_json_and_quiet_together_are_refused(tmp_path):
    db = tmp_path / "ledger.db"
    result = _janus(db, *RAISE, "--json", "--quiet")

    assert result.returncode == 2
    assert result.stdout == ""
    assert "--json" in result.stderr and "--quiet" in result.stderr
    assert "Nothing was raised" in result.stderr
    assert _gate_count(db) == 0


def test_option_recommended_keeps_its_integer_shape(tmp_path):
    # Beacon's legacy reader consumes `list --json` (ROADMAP), so the 1/0 flag
    # it was built against stays as it is; JSON views gain keys, never retype them.
    db = tmp_path / "ledger.db"
    raised = _janus(db, *RAISE, "--option", "renew*:Renew now", "--option", "wait:Wait",
                    "--json")
    assert raised.returncode == 0, raised.stderr
    shown = _janus(db, "show", json.loads(raised.stdout)["id"], "--json")
    listed = _janus(db, "list", "--json")

    for options in (json.loads(raised.stdout)["options"], json.loads(shown.stdout)["options"],
                    json.loads(listed.stdout)[0]["options"]):
        assert [option["recommended"] for option in options] == [1, 0]
        assert not any(isinstance(option["recommended"], bool) for option in options)


# ------------------------------------------------------- a broken git check --
@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_git_exits_128_when_it_cannot_answer(tmp_path):
    conn = core.connect(tmp_path / "ledger.db")
    gid = _gate(conn, "Git died?", decay_check=f"git -C {tmp_path / 'moved'} status")
    assert core.observe(conn, gid, "decay", "tester")["exit_code"] == 128
    status, _ = cli._decay_evidence(conn, core.get_gate(conn, gid))
    assert status == "broken"


def test_a_git_fatal_exit_reads_as_broken_not_as_slack(tmp_path):
    db = tmp_path / "board.db"
    conn = core.connect(db)
    slack = _gate(conn, "Older, measured to have time?", decay_check="exit 1")
    died = _gate(conn, "Newer, git died?", decay_check="exit 128")
    for gid in (slack, died):
        core.observe(conn, gid, "decay", "tester")
    conn.close()

    assert core.check_verdict("decay", 128).startswith("check broken:")
    assert core.check_verdict("delivery", 128).startswith("check broken:")
    board = json.loads(_janus(db, "board", "--json").stdout)
    assert [gate["id"] for gate in board["gates"]] == [died, slack], \
        "a check that never answered must not sort as measured slack"
    assert board["gates"][0]["decay_evidence"]["status"] == "broken"
    text = _janus(db, "board").stdout
    assert text.index(died) < text.index(slack)


def test_a_git_fatal_delivery_exit_is_broken_not_not_landed(tmp_path):
    db = tmp_path / "board.db"
    conn = core.connect(db)
    gid = _gate(conn, "Promise checked by git?", delivery_check="exit 128")
    core.close_gate(conn, gid, state="approved", reason="yes", actor="kevin")
    core.observe(conn, gid, "delivery", "tester")
    status, _ = cli._delivery_evidence(conn, core.get_gate(conn, gid))
    assert status == "broken"


# ------------------------------------------------------------------- U10 ----
def test_a_duplicate_option_id_is_refused_before_anything_is_written(tmp_path):
    db = tmp_path / "ledger.db"
    result = _janus(db, *RAISE, "--option", "a*:Renew", "--option", "a:Wait")

    assert result.returncode == 2
    assert "option id 'a' is given twice" in result.stderr
    assert "append-only" not in result.stderr and "janus show" not in result.stderr
    assert _gate_count(db) == 0

    conn = core.connect(db)
    with pytest.raises(JanusError, match="option id 'a' is given twice"):
        core.raise_gate(conn, **GATE, options=[
            {"id": "a", "label": "Renew", "recommended": True},
            {"id": "a", "label": "Wait", "recommended": False}])


def test_the_option_format_is_documented_and_the_label_ends_at_the_second_colon(tmp_path):
    db = tmp_path / "ledger.db"
    raised = _janus(db, *RAISE, "--option", "a*:Label: with colon",
                    "--option", "b:Wide margin:keeps the 3:2 crop", "--json")
    assert raised.returncode == 0, raised.stderr
    options = json.loads(raised.stdout)["options"]
    assert [(o["option_id"], o["label"], o["detail"]) for o in options] == [
        ("a", "Label", "with colon"),
        ("b", "Wide margin", "keeps the 3:2 crop"),
    ]

    usage = " ".join(_janus(db, "raise", "--help").stdout.split())
    assert "id[*]:label[:detail]" in usage
    assert "The label ends at the second colon" in usage
    assert "Each id once" in usage


@pytest.mark.parametrize("flag", ["--quiet", "--json"])
def test_a_past_horizon_is_recorded_with_a_warning(tmp_path, flag):
    db = tmp_path / "ledger.db"
    result = _janus(db, *RAISE, "--horizon", "2000-01-01", flag)

    assert result.returncode == 0, result.stderr
    assert "warning: horizon 2000-01-01 is already past" in result.stderr
    if flag == "--quiet":
        assert re.fullmatch(r"g[0-9a-f]{11}\n", result.stdout)
    else:
        assert json.loads(result.stdout)["horizon"] == "2000-01-01"


def test_a_future_horizon_draws_no_warning(tmp_path):
    result = _janus(tmp_path / "ledger.db", *RAISE, "--horizon", "2999-12-31", "--quiet")
    assert result.returncode == 0
    assert "horizon" not in result.stderr


# ------------------------------------------------------------------- U11 ----
def test_global_flags_are_accepted_after_the_subcommand(tmp_path):
    db = tmp_path / "ledger.db"
    raised = _janus(db, *RAISE, "--db", str(db), "--seat", "codex", "--quiet",
                    global_db=False)
    assert raised.returncode == 0, raised.stderr
    gid = raised.stdout.strip()

    shown = _janus(db, "show", gid, "--json", "--db", str(db), global_db=False)
    assert json.loads(shown.stdout)["raised_by"].endswith("+codex")
    # The same value in both places is one value.
    again = _janus(db, "--seat", "codex", "show", gid, "--seat", "codex")
    assert again.returncode == 0, again.stderr
    board = _janus(db, "board", "--json", "--db", str(db), global_db=False)
    assert json.loads(board.stdout)["gates"][0]["id"] == gid


def test_a_seat_after_the_subcommand_overrides_janus_seat(tmp_path):
    db = tmp_path / "ledger.db"
    raised = _janus(db, *RAISE, "--seat", "claude-code", "--json", JANUS_SEAT="codex")
    assert raised.returncode == 0, raised.stderr
    assert json.loads(raised.stdout)["raised_by"].endswith("+claude-code")


@pytest.mark.parametrize("before,after", [
    (("--seat", "codex"), ("--seat", "claude-code")),
    (("--db", "{other}"), ("--db", "{db}")),
])
def test_two_different_values_for_a_global_flag_are_refused(tmp_path, before, after):
    db = tmp_path / "ledger.db"
    values = {"db": str(db), "other": str(tmp_path / "other.db")}
    before = tuple(part.format(**values) for part in before)
    after = tuple(part.format(**values) for part in after)
    result = subprocess.run(
        [sys.executable, "-m", "janus.cli", *before, *RAISE, *after],
        capture_output=True, text=True, stdin=subprocess.DEVNULL, env=_env(tmp_path),
    )
    assert result.returncode == 2
    assert f"{before[0]} was given twice with different values" in result.stderr
    assert not (tmp_path / "other.db").exists()
    assert not db.exists() or _gate_count(db) == 0


def test_help_names_the_environment_and_the_question_limit(tmp_path):
    db = tmp_path / "ledger.db"
    top = " ".join(_janus(db, "--help").stdout.split())
    assert "$JANUS_DB" in top and "$JANUS_SEAT" in top
    raise_help = " ".join(_janus(db, "raise", "--help").stdout.split())
    assert "at most 280 characters" in raise_help
    assert "$JANUS_DB" in raise_help, "the flags are documented where they are accepted"


def test_the_quickstart_revise_check_example_stores_a_check_that_can_answer(tmp_path):
    """Pasted verbatim, the example must not store a check that is broken forever."""
    readme = (ROOT / "README.md").read_text()
    quickstart = readme.split("## Quickstart", 1)[1].split("```", 2)[1]
    match = re.search(r'janus revise-check .*?--command "([^"]*)"', quickstart, re.DOTALL)
    assert match, "the quickstart no longer shows revise-check"
    command = match.group(1)
    assert command.strip(" .") and "<" not in command, command
    result = subprocess.run(["sh", "-c", command], cwd=tmp_path, capture_output=True)
    assert result.returncode not in core.BROKEN_EXITS, result
