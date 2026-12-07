"""Binding signals an agent can act on (usability review U4, U5, U7, U8, U10).

Each test here failed on f60d764:

- U4: a git binding forgot the name it was asked for, so `show` said "the
  bound bytes are the live bytes" after the branch had moved on, and
  `decide --expect-sha256` refused the commit id a reviewer actually has.
- U5: drift was reported only in `show` prose: no `binding_status` in
  `show --json`, and no marker on the board or `list --unmeasured-delivery`.
- U7: an unbound ruling was told to "re-verify the digest", and an unbound
  raise got no advice.
- U8: `decide --yes`, which means "skip the prompt" everywhere else, also
  meant "rule on bytes that drifted".
- U10: with git missing, `show` said "cannot bind" and `decide` said to
  restore an artifact that was fine.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from janus import cli, core
from janus import export as stable_export
from janus.core import JanusError

GIT_ENV = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t.invalid",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _run(db: Path, capsys, *argv: str) -> tuple[int, str, str]:
    rc = cli.main(["--db", str(db), "--seat", "tester", *argv])
    out = capsys.readouterr()
    return rc, out.out, out.err


def _raise(db: Path, capsys, *extra: str, question: str = "Merge feature/x?") -> str:
    rc, out, err = _run(db, capsys, "raise", question, "--kind", "authority",
                        "--decay", "the branch diverges",
                        "--consumer", "tester: merges on approve", "--quiet", *extra)
    assert rc == 0, err
    return out.strip()


def _gate(db: Path, gid: str) -> dict:
    with closing(core.connect(db)) as conn:
        return core.get_gate(conn, gid)


@pytest.fixture()
def repo(tmp_path):
    """A repository whose branch feature/x is one reviewed commit past main."""
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*argv: str) -> str:
        r = subprocess.run(["git", "-C", str(repo), *argv], capture_output=True,
                           text=True, env=GIT_ENV, check=True)
        return r.stdout.strip()

    git("init", "-q", "-b", "main")
    git("commit", "-q", "--allow-empty", "-m", "init")
    git("checkout", "-q", "-b", "feature/x")
    git("commit", "-q", "--allow-empty", "-m", "reviewed")
    return repo, git


@pytest.fixture()
def no_git(tmp_path, monkeypatch):
    """Make `git` unrunnable for Janus, as on a host without it."""
    def apply():
        empty = tmp_path / "no-tools"
        empty.mkdir(exist_ok=True)
        monkeypatch.setenv("PATH", str(empty))
    return apply


# ------------------------------------------------------------------ U4 ------
def test_a_git_binding_keeps_the_requested_ref_beside_an_unchanged_locator(
    tmp_path, capsys, repo
):
    path, git = repo
    reviewed = git("rev-parse", "HEAD")
    db = tmp_path / "janus.db"
    gid = _raise(db, capsys, "--bind-kind", "git", "--bind", f"{path}@feature/x")

    gate = _gate(db, gid)
    # The stored locator keeps its exact `<repo>@<full commit id>` shape.
    assert gate["binding_locator"] == f"{path.resolve()}@{reviewed}"
    assert gate["binding_sha256"] == _sha(reviewed.encode())
    with closing(core.connect(db)) as conn:
        assert core.requested_git_ref(conn, gate) == "feature/x"
        events = conn.execute("SELECT verb, detail FROM audit_events WHERE gate_id = ?"
                              " ORDER BY id", (gid,)).fetchall()
    assert [e["verb"] for e in events] == ["raise", "binding_ref"]
    assert json.loads(events[1]["detail"]) == {
        "schema": "janus.binding-ref.v1", "requested": "feature/x", "commit": reviewed}
    # Export v1 carries the binding exactly as before; the name travels only as
    # an ordinary audit event, which v1 already carries as data.
    record = json.loads(stable_export.export_gates(db, gid))["document"]["records"][0]["record"]
    assert record["binding"] == {"kind": "git", "locator": gate["binding_locator"],
                                 "raised_sha256": gate["binding_sha256"]}


def test_a_full_commit_id_records_no_requested_ref(tmp_path, capsys, repo):
    path, git = repo
    db = tmp_path / "janus.db"
    gid = _raise(db, capsys, "--bind-kind", "git", "--bind", f"{path}@{git('rev-parse', 'HEAD')}")
    with closing(core.connect(db)) as conn:
        assert core.requested_git_ref(conn, _gate(db, gid)) is None
        assert conn.execute("SELECT COUNT(*) FROM audit_events WHERE verb = 'binding_ref'"
                            ).fetchone()[0] == 0


def test_show_says_where_a_moved_branch_points_and_never_that_the_bytes_are_live(
    tmp_path, capsys, repo
):
    path, git = repo
    reviewed = git("rev-parse", "HEAD")
    db = tmp_path / "janus.db"
    gid = _raise(db, capsys, "--bind-kind", "git", "--bind", f"{path}@feature/x")
    _rc, before, _ = _run(db, capsys, "show", gid)
    assert "requested as feature/x, which still points at the bound commit" in before

    git("commit", "-q", "--allow-empty", "-m", "unreviewed later commit")
    moved = git("rev-parse", "HEAD")
    rc, out, _ = _run(db, capsys, "show", gid)

    assert rc == 0
    assert "the bound bytes are the live bytes" not in out
    assert f"bound commit {reviewed[:12]} is unchanged" in out
    assert "must act on exactly that commit, not on a branch name" in out
    assert f"feature/x now at {moved[:12]}; bound {reviewed[:12]}" in out

    rc, out, _ = _run(db, capsys, "show", gid, "--json")
    shown = json.loads(out)
    assert shown["binding_status"] == "match"
    assert shown["binding_git"] == {
        "commit": reviewed, "requested_ref": "feature/x",
        "requested_ref_now": moved, "requested_ref_state": "moved"}


def test_show_says_when_the_requested_ref_no_longer_resolves(tmp_path, capsys, repo):
    path, git = repo
    reviewed = git("rev-parse", "HEAD")
    db = tmp_path / "janus.db"
    gid = _raise(db, capsys, "--bind-kind", "git", "--bind", f"{path}@feature/x")
    git("checkout", "-q", "main")
    git("branch", "-q", "-D", "feature/x")

    _rc, out, _ = _run(db, capsys, "show", gid)
    assert f"feature/x no longer resolves here; bound {reviewed[:12]}" in out
    assert json.loads(_run(db, capsys, "show", gid, "--json")[1])[
        "binding_git"]["requested_ref_state"] == "gone"


def test_a_stored_ref_is_resolved_only_after_end_of_options(tmp_path, capsys, repo,
                                                            monkeypatch):
    """A ref read back from the ledger is text someone else wrote."""
    path, git = repo
    db = tmp_path / "janus.db"
    gid = _raise(db, capsys, "--bind-kind", "git", "--bind", f"{path}@{git('rev-parse', 'HEAD')}")
    gate = _gate(db, gid)
    forged = "--git-dir"
    with closing(core.connect(db)) as conn:
        # Appended in the raiser's name, so it is the gate's requested ref.
        core.audit(conn, gate["raised_by"], "binding_ref", gid, json.dumps({
            "schema": "janus.binding-ref.v1", "requested": forged,
            "commit": gate["binding_locator"].rsplit("@", 1)[1]}))
        conn.commit()
        assert core.requested_git_ref(conn, gate) == forged

    calls = []
    real = subprocess.run

    def recording(argv, **kwargs):
        calls.append(list(argv))
        return real(argv, **kwargs)

    monkeypatch.setattr(core.subprocess, "run", recording)
    rc, out, _ = _run(db, capsys, "show", gid)
    # Read as an option, `rev-parse --git-dir^{commit}` echoes text and exits 0.
    assert rc == 0 and "--git-dir no longer resolves here" in out
    ref_calls = [argv for argv in calls if f"{forged}^{{commit}}" in argv]
    assert ref_calls, calls
    for argv in ref_calls:
        assert argv.index("--end-of-options") < argv.index(f"{forged}^{{commit}}")


def test_a_requested_ref_not_written_by_the_raiser_is_ignored(tmp_path, capsys, repo):
    path, git = repo
    db = tmp_path / "janus.db"
    gid = _raise(db, capsys, "--bind-kind", "git", "--bind", f"{path}@{git('rev-parse', 'HEAD')}")
    gate = _gate(db, gid)
    with closing(core.connect(db)) as conn:
        core.audit(conn, "someone-else", "binding_ref", gid, json.dumps({
            "schema": "janus.binding-ref.v1", "requested": "main",
            "commit": gate["binding_locator"].rsplit("@", 1)[1]}))
        conn.commit()
        assert core.requested_git_ref(conn, gate) is None


def test_expect_sha256_takes_the_reviewed_commit_id_on_a_git_gate(tmp_path, capsys, repo):
    path, git = repo
    reviewed = git("rev-parse", "HEAD")
    db = tmp_path / "janus.db"
    gid = _raise(db, capsys, "--bind-kind", "git", "--bind", f"{path}@feature/x")
    git("commit", "-q", "--allow-empty", "-m", "unreviewed later commit")
    moved = git("rev-parse", "HEAD")

    rc, _, err = _run(db, capsys, "decide", gid, "--approve", "--reason", "ok",
                      "--expect-sha256", moved)
    assert rc == 2 and "not the bytes you reviewed" in err
    assert f"bound commit {reviewed[:12]}" in err
    assert _gate(db, gid)["state"] == "open"

    rc, _, err = _run(db, capsys, "decide", gid, "--approve", "--reason", "ok",
                      "--expect-sha256", reviewed.upper())
    assert rc == 0, err
    assert _gate(db, gid)["ruling"]["bound_sha256"] == _sha(reviewed.encode())


def test_expect_sha256_still_takes_a_git_binding_digest(tmp_path, capsys, repo):
    path, git = repo
    db = tmp_path / "janus.db"
    gid = _raise(db, capsys, "--bind-kind", "git", "--bind", f"{path}@feature/x")
    digest = _sha(git("rev-parse", "HEAD").encode())
    rc, _, err = _run(db, capsys, "decide", gid, "--approve", "--reason", "ok",
                      "--expect-sha256", digest)
    assert rc == 0, err


def test_a_commit_id_on_a_file_gate_is_refused_with_the_digest_to_use(tmp_path, capsys):
    db = tmp_path / "janus.db"
    artifact = tmp_path / "a.txt"
    artifact.write_bytes(b"v1")
    gid = _raise(db, capsys, "--bind-kind", "file", "--bind", str(artifact))
    rc, _, err = _run(db, capsys, "decide", gid, "--approve", "--reason", "ok",
                      "--expect-sha256", "a" * 40)
    assert rc == 2 and "git commit id" in err and "sha256sum" in err
    assert _gate(db, gid)["state"] == "open"


# ------------------------------------------------------------------ U10 -----
def test_show_with_git_missing_says_git_could_not_run(tmp_path, capsys, repo, no_git):
    path, _ = repo
    db = tmp_path / "janus.db"
    gid = _raise(db, capsys, "--bind-kind", "git", "--bind", f"{path}@feature/x")
    no_git()
    rc, out, _ = _run(db, capsys, "show", gid)
    assert rc == 0
    assert "CANNOT VERIFY — could not run git" in out
    assert "cannot bind" not in out
    assert "no longer resolves" not in out, "git missing is not a deleted branch"
    shown = json.loads(_run(db, capsys, "show", gid, "--json")[1])
    assert shown["binding_status"] == "cannot_verify"
    assert shown["binding_git"]["requested_ref_state"] == "unknown"


def test_decide_with_git_missing_says_git_could_not_run(tmp_path, capsys, repo, no_git):
    path, _ = repo
    db = tmp_path / "janus.db"
    gid = _raise(db, capsys, "--bind-kind", "git", "--bind", f"{path}@feature/x")
    no_git()
    rc, _, err = _run(db, capsys, "decide", gid, "--approve", "--reason", "ok")
    assert rc == 2
    assert "could not run git" in err and "Make git runnable" in err
    assert "Restore the artifact" not in err and "cannot bind" not in err
    assert _gate(db, gid)["state"] == "open"


def test_core_close_with_git_missing_does_not_blame_the_artifact(tmp_path, capsys, repo,
                                                                 no_git):
    path, _ = repo
    db = tmp_path / "janus.db"
    gid = _raise(db, capsys, "--bind-kind", "git", "--bind", f"{path}@feature/x")
    no_git()
    with closing(core.connect(db)) as conn:
        with pytest.raises(JanusError) as refused:
            core.close_gate(conn, gid, state="approved", reason="r", actor="tester")
        assert core.get_gate(conn, gid)["state"] == "open"
    assert "could not run git" in str(refused.value)
    assert "Restore the artifact" not in str(refused.value)


def test_a_missing_file_reads_cannot_verify_not_cannot_bind(tmp_path, capsys):
    db = tmp_path / "janus.db"
    artifact = tmp_path / "a.txt"
    artifact.write_bytes(b"v1")
    gid = _raise(db, capsys, "--bind-kind", "file", "--bind", str(artifact))
    artifact.unlink()
    _rc, out, _ = _run(db, capsys, "show", gid)
    assert "CANNOT VERIFY" in out and "cannot bind" not in out


# ------------------------------------------------------------------ U5 ------
def test_show_json_reports_the_binding_status_show_prints(tmp_path, capsys):
    db = tmp_path / "janus.db"
    artifact = tmp_path / "m.sql"
    artifact.write_bytes(b"ALTER TABLE t ADD c int;\n")
    unbound = _raise(db, capsys, question="Rename the channel?")
    bound = _raise(db, capsys, "--bind-kind", "file", "--bind", str(artifact))

    def status(gid):
        rc, out, _ = _run(db, capsys, "show", gid, "--json")
        assert rc == 0
        return json.loads(out)

    shown = status(unbound)
    assert (shown["binding_status"], shown["binding_live_sha256"]) == ("unbound", None)
    shown = status(bound)
    assert shown["binding_status"] == "match"
    assert shown["binding_live_sha256"] == _sha(b"ALTER TABLE t ADD c int;\n")
    assert shown["binding_basis"] == "raise" and shown["binding_git"] is None

    assert _run(db, capsys, "decide", bound, "--approve", "--reason", "v1")[0] == 0
    artifact.write_bytes(b"DROP TABLE t;\n")
    shown = status(bound)
    assert shown["binding_status"] == "drift" and shown["binding_basis"] == "ruling"
    assert shown["binding_live_sha256"] == _sha(b"DROP TABLE t;\n")
    assert "BINDING CHANGED SINCE THE RULING" in _run(db, capsys, "show", bound)[1]

    artifact.unlink()
    shown = status(bound)
    assert (shown["binding_status"], shown["binding_live_sha256"]) == ("cannot_verify", None)
    # Every other key is the record `show --json` always printed.
    assert set(shown) - set(_gate(db, bound)) == {
        "binding_status", "binding_live_sha256", "binding_basis", "binding_git"}


def test_unmeasured_delivery_marks_bindings_that_no_longer_hold(tmp_path, capsys):
    db = tmp_path / "janus.db"
    drifted, gone, intact = (tmp_path / "drifted.sql", tmp_path / "gone\x1b[2Kx.sql",
                             tmp_path / "intact.sql")
    for path in (drifted, gone, intact):
        path.write_bytes(b"v1")
    ids = {}
    for name, path in (("drifted", drifted), ("gone", gone), ("intact", intact)):
        if path is gone:
            # raise now refuses a bound path carrying controls (re-review R6);
            # this is one an earlier Janus stored, which readers still escape.
            with closing(core.connect(db)) as conn:
                ids[name] = core.raise_gate(
                    conn, question=f"Apply {name}?", kind="authority",
                    decay="the branch diverges", consumer="tester: merges on approve",
                    actor="tester", binding=core.Binding(
                        "file", str(path), hashlib.sha256(b"v1").hexdigest()))
        else:
            ids[name] = _raise(db, capsys, "--bind-kind", "file", "--bind", str(path),
                               question=f"Apply {name}?")
        assert _run(db, capsys, "decide", ids[name], "--approve", "--reason", "v1")[0] == 0
    drifted.write_bytes(b"v2")
    gone.unlink()

    rc, out, err = _run(db, capsys, "list", "--unmeasured-delivery")
    assert rc == 0 and not err
    blocks = {name: out.split(gid, 1)[1].split("\ng", 1)[0] for name, gid in ids.items()}
    assert "binding: CHANGED since the ruling" in blocks["drifted"]
    assert "binding: CANNOT VERIFY" in blocks["gone"]
    assert "\\x1b[2K" in blocks["gone"] and "\x1b" not in out
    assert "binding:" not in blocks["intact"]


def test_the_board_names_every_gate_whose_binding_does_not_hold(tmp_path, capsys,
                                                                monkeypatch):
    monkeypatch.setenv("COLUMNS", "100")
    monkeypatch.setenv("LINES", "40")
    db = tmp_path / "janus.db"
    waiting, promised, intact = (tmp_path / "w.txt", tmp_path / "p.txt", tmp_path / "i.txt")
    for path in (waiting, promised, intact):
        path.write_bytes(b"v1")
    open_gate = _raise(db, capsys, "--bind-kind", "file", "--bind", str(waiting))
    fine = _raise(db, capsys, "--bind-kind", "file", "--bind", str(intact))
    text = _raise(db, capsys, "--bind-kind", "text", "--bind", "the exact words")
    promise = _raise(db, capsys, "--bind-kind", "file", "--bind", str(promised),
                     "--delivery-check", "false")
    assert _run(db, capsys, "decide", promise, "--approve", "--reason", "v1")[0] == 0
    waiting.write_bytes(b"v2")
    promised.unlink()

    rc, out, _ = _run(db, capsys, "board")
    assert rc == 0
    [line] = [line for line in out.splitlines() if "BINDING NOT HOLDING" in line]
    assert f"{open_gate} changed" in line and f"{promise} unverifiable" in line
    assert fine not in line and text not in line


def test_the_binding_line_counts_against_the_one_screen_budget(tmp_path, capsys,
                                                               monkeypatch):
    monkeypatch.setenv("COLUMNS", "80")
    monkeypatch.setenv("LINES", "12")
    db = tmp_path / "janus.db"
    artifact = tmp_path / "a.txt"
    artifact.write_bytes(b"v1")
    for i in range(8):
        _raise(db, capsys, "--bind-kind", "file", "--bind", str(artifact),
               question=f"Pending decision {i}?")
    artifact.write_bytes(b"v2")
    out = _run(db, capsys, "board")[1]
    assert "BINDING NOT HOLDING — 8" in out and "below the fold" in out
    assert len(out.splitlines()) <= 12


def test_show_help_promises_only_what_show_reports(capsys):
    with pytest.raises(SystemExit):
        cli.main(["show", "--help"])
    help_text = " ".join(capsys.readouterr().out.split())
    assert "binding_status" in help_text and "cannot_verify" in help_text


# ------------------------------------------------------------------ U7 ------
def test_an_unbound_ruling_says_it_binds_no_bytes(tmp_path, capsys):
    db = tmp_path / "janus.db"
    gid = _raise(db, capsys, question="Rename the channel?")
    assert _run(db, capsys, "decide", gid, "--approve", "--reason", "fine")[0] == 0
    out = _run(db, capsys, "show", gid)[1]
    assert "Re-verify the digest" not in out
    assert "It binds no bytes" in out and "not authority" in out


def test_a_bound_ruling_still_says_to_reverify_the_digest(tmp_path, capsys):
    db = tmp_path / "janus.db"
    artifact = tmp_path / "a.txt"
    artifact.write_bytes(b"v1")
    gid = _raise(db, capsys, "--bind-kind", "file", "--bind", str(artifact))
    assert _run(db, capsys, "decide", gid, "--approve", "--reason", "fine")[0] == 0
    assert "Re-verify the digest against the live artifact" in _run(db, capsys, "show", gid)[1]


@pytest.mark.parametrize("mode", ["--quiet", "--json", None])
def test_an_unbound_raise_is_advised_where_the_other_advice_goes(tmp_path, capsys, mode):
    db = tmp_path / "janus.db"
    argv = ["raise", "Rename the channel?", "--kind", "authority", "--decay", "x",
            "--consumer", "ops", *([mode] if mode else [])]
    rc, out, err = _run(db, capsys, *argv)
    assert rc == 0
    advice = "no binding — a ruling on this gate will bind no bytes"
    if mode is None:
        assert advice in out
    else:
        assert advice in err and advice not in out
    if mode == "--json":
        assert json.loads(out)["binding_status"] == "unbound"


def test_a_bound_raise_gets_no_binding_advice(tmp_path, capsys):
    db = tmp_path / "janus.db"
    rc, out, err = _run(db, capsys, "raise", "Ship it?", "--kind", "authority",
                        "--decay", "x", "--consumer", "ops",
                        "--bind-kind", "text", "--bind", "the exact words")
    assert rc == 0 and "no binding" not in out + err


# ------------------------------------------------------------------ U8 ------
@pytest.fixture()
def drifted(tmp_path, capsys):
    db = tmp_path / "janus.db"
    artifact = tmp_path / "release.txt"
    artifact.write_bytes(b"v1")
    gid = _raise(db, capsys, "--bind-kind", "file", "--bind", str(artifact))
    artifact.write_bytes(b"v2")
    return db, gid


def test_yes_alone_no_longer_rules_on_drifted_bytes(drifted, capsys):
    db, gid = drifted
    rc, _, err = _run(db, capsys, "decide", gid, "--approve", "--reason", "ok", "--yes")
    assert rc == 2
    assert _gate(db, gid)["state"] == "open"
    assert "drifted" in err
    assert err.index("--expect-sha256 <the digest you reviewed>") < err.index("--accept-drift")
    assert "--yes does not confirm drift" in err


def test_accept_drift_rules_on_the_bytes_read_now(drifted, capsys):
    db, gid = drifted
    rc, _, err = _run(db, capsys, "decide", gid, "--approve", "--reason", "re-read",
                      "--accept-drift")
    assert rc == 0, err
    assert _gate(db, gid)["ruling"]["bound_sha256"] == _sha(b"v2")


def test_a_matching_expect_sha256_still_confirms_drift(drifted, capsys):
    db, gid = drifted
    rc, _, err = _run(db, capsys, "decide", gid, "--approve", "--reason", "re-read",
                      "--expect-sha256", _sha(b"v2"))
    assert rc == 0, err


def test_yes_without_drift_stays_harmless(tmp_path, capsys):
    db = tmp_path / "janus.db"
    artifact = tmp_path / "a.txt"
    artifact.write_bytes(b"v1")
    gid = _raise(db, capsys, "--bind-kind", "file", "--bind", str(artifact))
    rc, _, err = _run(db, capsys, "decide", gid, "--approve", "--reason", "ok", "--yes")
    assert rc == 0, err


@pytest.mark.parametrize("verb", ["withdraw", "expire", "supersede"])
def test_non_ruling_closes_accept_a_hidden_yes(tmp_path, capsys, verb):
    db = tmp_path / "janus.db"
    gid = _raise(db, capsys, question="Rename the channel?")
    rc, _, err = _run(db, capsys, verb, gid, "--reason", "moved on", "--yes")
    assert rc == 0, err
    with pytest.raises(SystemExit):
        cli.main([verb, "--help"])
    assert "--yes" not in capsys.readouterr().out


def test_board_json_reports_the_binding_status_the_text_board_marks(tmp_path):
    # Integration of U5 and U9: one re-check per gate feeds both board views.
    db = tmp_path / "ledger.db"
    artifact = tmp_path / "plan.txt"
    artifact.write_text("v1\n")
    env = {**os.environ, "HOME": str(tmp_path / "home")}
    run = lambda *args: subprocess.run(  # noqa: E731
        [sys.executable, "-m", "janus.cli", "--db", str(db), *args],
        capture_output=True, text=True, env=env, check=False)
    bound = run("raise", "Ship the plan?", "--kind", "authority", "--decay", "slips",
                "--consumer", "agent: ships", "--bind-kind", "file", "--bind", str(artifact),
                "--quiet").stdout.strip()
    unbound = run("raise", "Pick a colour?", "--kind", "taste", "--decay", "waits",
                  "--consumer", "agent: paints", "--quiet").stdout.strip()
    artifact.write_text("v2\n")

    board = json.loads(run("board", "--json").stdout)
    status = {g["id"]: g.get("binding_status") for g in board["gates"]}
    assert status == {bound: "drift", unbound: "unbound"}
    text = run("board").stdout
    assert "BINDING NOT HOLDING — 1" in text and bound in text
