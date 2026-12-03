"""A ruling binds the bytes that were checked, and only real commits bind.

Independent review H3 (docs/evals/2026-12-02-independent-review.md): `decide`
read a bound file once for the drift check and again to record the ruling's
digest, so a file swapped between the reads was approved with no warning and
the ruling vouched for bytes nobody checked. Review M5: `git rev-parse` echoes
an unknown option and exits 0, so `--bind repo@--git-dir` bound the digest of
that text, not of a commit.
"""

from __future__ import annotations

import hashlib
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from janus import cli, core  # noqa: E402
from janus.core import JanusError  # noqa: E402


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture()
def bound(tmp_path):
    """A ledger with one open gate bound to a file reading b"v1"."""
    db = tmp_path / "ledger.db"
    artifact = tmp_path / "release.txt"
    artifact.write_bytes(b"v1")
    conn = core.connect(db)
    b = core.resolve_binding("file", str(artifact))
    gid = core.raise_gate(
        conn, question="Ship release.txt?", kind="authority", decay="the slot passes",
        consumer="ci: ships on approve, holds on refuse", actor="tester",
        binding=b,
    )
    conn.close()
    return db, artifact, gid


def _decide(db: Path, gid: str, *extra: str) -> int:
    return cli.main(["--db", str(db), "--seat", "tester", "decide", gid,
                     "--approve", "--reason", "reviewed", *extra])


def _gate(db: Path, gid: str) -> dict:
    conn = core.connect(db)
    try:
        return core.get_gate(conn, gid)
    finally:
        conn.close()


def _swap_after_first_read(monkeypatch, artifact: Path, data: bytes) -> None:
    """Another writer replaces the artifact right after Janus first reads it."""
    real = core.digest_file
    reads = []

    def digest_then_swap(path):
        digest = real(path)
        if Path(path) == artifact and not reads:
            reads.append(digest)
            artifact.write_bytes(data)
        return digest

    monkeypatch.setattr(core, "digest_file", digest_then_swap)


# ------------------------------------------------------------------ H3 ------
def test_bytes_swapped_after_the_check_are_never_recorded_as_ruled(bound, monkeypatch, capsys):
    db, artifact, gid = bound
    _swap_after_first_read(monkeypatch, artifact, b"v2, which nobody checked")

    assert _decide(db, gid) == 2

    gate = _gate(db, gid)
    assert gate["state"] == "open" and gate["ruling"] is None
    err = capsys.readouterr().err
    assert "changed after it was checked" in err and "remains open" in err


def test_the_recorded_digest_is_the_one_the_drift_check_compared(bound, monkeypatch):
    db, artifact, gid = bound
    seen = []
    real = core.digest_file

    def recording(path):
        seen.append(real(path))
        return seen[-1]

    monkeypatch.setattr(core, "digest_file", recording)
    assert _decide(db, gid) == 0

    ruling = _gate(db, gid)["ruling"]
    assert ruling["bound_sha256"] == _sha(b"v1")
    assert set(seen) == {_sha(b"v1")}


def test_expect_sha256_records_exactly_the_reviewed_bytes(bound):
    db, _, gid = bound
    assert _decide(db, gid, "--expect-sha256", _sha(b"v1").upper()) == 0
    assert _gate(db, gid)["ruling"]["bound_sha256"] == _sha(b"v1")


def test_expect_sha256_refuses_bytes_that_were_not_reviewed(bound, capsys):
    db, artifact, gid = bound
    artifact.write_bytes(b"v2")

    assert _decide(db, gid, "--yes", "--expect-sha256", _sha(b"v1")) == 2

    assert _gate(db, gid)["state"] == "open"
    assert "not the bytes you reviewed" in capsys.readouterr().err


def test_a_matching_expect_sha256_confirms_drifted_bytes_without_yes(bound, capsys):
    """Naming the exact bytes reviewed is a stronger confirmation than --yes."""
    db, artifact, gid = bound
    artifact.write_bytes(b"v2")

    assert _decide(db, gid, "--expect-sha256", _sha(b"v2")) == 0

    assert _gate(db, gid)["ruling"]["bound_sha256"] == _sha(b"v2")
    assert "BINDING NO LONGER MATCHES" in capsys.readouterr().err


def test_drifted_bytes_still_need_confirmation(bound, capsys):
    db, artifact, gid = bound
    artifact.write_bytes(b"v2")

    assert _decide(db, gid) == 2
    assert _gate(db, gid)["state"] == "open"
    err = capsys.readouterr().err
    # The reviewed digest is the confirmation to prefer, so it is named first.
    assert err.index("--expect-sha256") < err.index("--accept-drift")

    assert _decide(db, gid, "--accept-drift") == 0
    assert _gate(db, gid)["ruling"]["bound_sha256"] == _sha(b"v2")


@pytest.mark.parametrize("value", ["abc123", _sha(b"v1")[:16], "z" * 64, ""])
def test_expect_sha256_takes_only_a_full_digest(bound, capsys, value):
    db, _, gid = bound
    assert _decide(db, gid, "--expect-sha256", value) == 2
    assert _gate(db, gid)["state"] == "open"
    assert "full 64-character" in capsys.readouterr().err


def test_expect_sha256_on_an_unbound_gate_is_refused(tmp_path, capsys):
    db = tmp_path / "ledger.db"
    conn = core.connect(db)
    gid = core.raise_gate(conn, question="Rename the channel?", kind="authority",
                          decay="nothing", consumer="ops: renames on approve",
                          actor="tester")
    conn.close()

    assert _decide(db, gid, "--expect-sha256", _sha(b"v1")) == 2
    assert _gate(db, gid)["state"] == "open"
    assert "has no binding" in capsys.readouterr().err


def test_core_refuses_a_checked_digest_the_artifact_no_longer_has(bound):
    db, artifact, gid = bound
    conn = core.connect(db)
    artifact.write_bytes(b"v2")
    with pytest.raises(JanusError, match="changed after it was checked"):
        core.close_gate(conn, gid, state="approved", reason="r", actor="tester",
                        checked_sha256=_sha(b"v1"))
    assert core.get_gate(conn, gid)["state"] == "open"


@pytest.mark.parametrize("state", ["withdrawn", "expired", "superseded"])
def test_only_a_ruling_takes_checked_bytes(bound, state):
    db, _, gid = bound
    conn = core.connect(db)
    with pytest.raises(JanusError, match="only an approved or refused ruling"):
        core.close_gate(conn, gid, state=state, reason="r", actor="tester",
                        checked_sha256=_sha(b"v1"))
    assert core.get_gate(conn, gid)["state"] == "open"


# ------------------------------------------------------------------ M5 ------
@pytest.fixture()
def repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path),
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    for argv in (["init", "-q", "-b", "main"], ["commit", "-q", "--allow-empty", "-m", "one"]):
        subprocess.run(["git", "-C", str(repo), *argv], check=True,
                       capture_output=True, env=env)
    return repo


@pytest.mark.parametrize("rev", ["--git-dir", "--all", "--show-toplevel", "-q"])
def test_an_option_like_revision_never_binds(repo, rev):
    with pytest.raises(JanusError, match="could not resolve"):
        core.resolve_binding("git", f"{repo}@{rev}")


def test_a_stored_option_like_locator_cannot_verify(repo):
    """A row bound before this fix must read CANNOT VERIFY, never "matches"."""
    forged = hashlib.sha256(b"--git-dir^{commit}").hexdigest()
    ok, sentence = core.verify_binding("git", f"{repo}@--git-dir", forged)
    assert ok is None and "CANNOT VERIFY" in sentence


def test_a_revision_binds_its_full_commit_id(repo):
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                          check=True, capture_output=True, text=True).stdout.strip()
    b = core.resolve_binding("git", f"{repo}@{head[:7]}")
    assert b.locator == f"{repo}@{head}"
    assert b.sha256 == hashlib.sha256(head.encode()).hexdigest()


def _rekind(db: Path, gid: str, kind: str) -> None:
    """A foreign writer stores a binding kind Janus cannot re-read."""
    raw = sqlite3.connect(db)
    raw.execute("DROP TRIGGER gates_no_update")
    raw.execute("UPDATE gates SET binding_kind = ? WHERE id = ?", (kind, gid))
    raw.commit()
    raw.close()


def test_a_binding_of_unknown_kind_is_never_ruled_on(bound, capsys):
    db, _, gid = bound
    _rekind(db, gid, "url")

    assert _decide(db, gid) == 2
    assert _gate(db, gid)["state"] == "open"
    assert "unknown binding kind 'url'" in capsys.readouterr().err


def test_core_records_no_ruling_on_a_binding_of_unknown_kind(bound):
    """Core used to record the raise-time digest as the bytes ruled on."""
    db, _, gid = bound
    _rekind(db, gid, "url")
    conn = core.connect(db)
    with pytest.raises(JanusError, match="cannot read the artifact"):
        core.close_gate(conn, gid, state="approved", reason="r", actor="tester")
    assert core.get_gate(conn, gid)["state"] == "open"


def test_a_missing_git_is_a_refusal_not_a_traceback(repo, tmp_path, monkeypatch):
    b = core.resolve_binding("git", f"{repo}@HEAD")
    empty = tmp_path / "no-tools"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))

    with pytest.raises(JanusError, match="could not run git"):
        core.resolve_binding("git", f"{repo}@HEAD")
    ok, sentence = core.verify_binding("git", b.locator, b.sha256)
    assert ok is None and "CANNOT VERIFY" in sentence


def test_a_hung_git_is_a_refusal_not_a_traceback(repo, monkeypatch):
    def hang(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"))

    monkeypatch.setattr(core.subprocess, "run", hang)
    with pytest.raises(JanusError, match="did not answer within 30s"):
        core.resolve_binding("git", f"{repo}@HEAD")
