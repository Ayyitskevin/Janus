"""A git binding names the bytes a human can review, in the repository it names.

Independent re-review R4: with a `refs/replace` entry, `git show <bound commit>`
displays another object's tree while the bound commit, in any clone without
that ref, holds its own; `show` still said the bound commit was unchanged.
Janus now reads with replace objects off and refuses to bind or verify while
the repository has replace refs.

Also found while reproducing it: a GIT_DIR left in the caller's environment
overrode `git -C <repo>`, so a gate naming one repository bound a commit from
another. Janus runs git without the caller's GIT_* variables.
"""

from __future__ import annotations

import os
import subprocess
from contextlib import closing
from pathlib import Path

import pytest

from janus import cli, core

GIT_ENV = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t.invalid",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


def _repo(root: Path, *contents: str) -> tuple[Path, list[str]]:
    """A repository with one commit per content of f.txt; returns their ids."""
    root.mkdir()

    def git(*argv: str) -> str:
        return subprocess.run(["git", "-C", str(root), *argv], capture_output=True,
                              text=True, env=GIT_ENV, check=True).stdout.strip()

    git("init", "-q", "-b", "main")
    commits = []
    for text in contents:
        (root / "f.txt").write_text(text)
        git("add", "f.txt")
        git("commit", "-q", "-m", text[:20])
        commits.append(git("rev-parse", "HEAD"))
    return root, commits


def _git(repo: Path, *argv: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *argv], capture_output=True, text=True,
                          env=GIT_ENV, check=True).stdout.strip()


def _run(db: Path, capsys, *argv: str) -> tuple[int, str, str]:
    rc = cli.main(["--db", str(db), *argv])
    out = capsys.readouterr()
    return rc, out.out, out.err


def _raise(db: Path, capsys, locator: str) -> tuple[int, str, str]:
    return _run(db, capsys, "raise", "Merge the reviewed commit?", "--kind", "authority",
                "--decay", "the branch diverges", "--consumer", "ci: merges on approve",
                "--quiet", "--bind-kind", "git", "--bind", locator)


@pytest.fixture()
def reviewed(tmp_path):
    """A reviewed commit, and a later unreviewed one a replace ref can show instead."""
    return _repo(tmp_path / "repo", "reviewed: keep the legacy table",
                 "UNREVIEWED: drop the legacy table")


def test_a_replace_ref_makes_show_say_it_cannot_verify(tmp_path, capsys, monkeypatch,
                                                       reviewed):
    monkeypatch.delenv("JANUS_SEAT", raising=False)
    repo, (good, bad) = reviewed
    db = tmp_path / "janus.db"
    rc, out, err = _raise(db, capsys, f"{repo}@{good}")
    assert rc == 0, err
    gid = out.strip()

    _git(repo, "replace", good, bad)
    assert "UNREVIEWED" in _git(repo, "show", f"{good}:f.txt")

    rc, out, _ = _run(db, capsys, "show", gid)
    assert rc == 0
    assert "CANNOT VERIFY" in out and "has replace refs (git replace)" in out
    assert "is unchanged" not in out

    rc, _, err = _run(db, capsys, "decide", gid, "--approve", "--reason", "looks right")
    assert rc == 2 and "has replace refs" in err
    with closing(core.connect(db)) as conn:
        assert core.get_gate(conn, gid)["state"] == "open"


def test_raise_refuses_a_repository_with_replace_refs(tmp_path, capsys, reviewed):
    repo, (good, bad) = reviewed
    _git(repo, "replace", good, bad)

    rc, _, err = _raise(tmp_path / "janus.db", capsys, f"{repo}@{good}")

    assert rc == 2
    assert "cannot bind:" in err and "git replace -d" in err


def test_removing_the_replace_ref_restores_the_binding(tmp_path, capsys, reviewed):
    repo, (good, bad) = reviewed
    db = tmp_path / "janus.db"
    gid = _raise(db, capsys, f"{repo}@{good}")[1].strip()
    _git(repo, "replace", good, bad)
    _git(repo, "replace", "-d", good)

    rc, out, _ = _run(db, capsys, "show", gid)
    assert rc == 0 and "is unchanged" in out


def test_a_git_dir_in_the_environment_cannot_redirect_a_binding(tmp_path, capsys,
                                                                monkeypatch, reviewed):
    repo, (_good, head) = reviewed
    other, (elsewhere,) = _repo(tmp_path / "other", "another project")
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))

    rc, out, err = _raise(tmp_path / "janus.db", capsys, f"{repo}@HEAD")

    assert rc == 0, err
    with closing(core.connect(tmp_path / "janus.db")) as conn:
        gate = core.get_gate(conn, out.strip())
    assert gate["binding_locator"] == f"{repo}@{head}"
    assert elsewhere not in gate["binding_locator"]


def test_git_runs_without_the_callers_git_variables(monkeypatch):
    for name in ("GIT_DIR", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
                 "GIT_REPLACE_REF_BASE", "GIT_WORK_TREE"):
        monkeypatch.setenv(name, "/elsewhere")
    env = core._git_environment()
    assert not [key for key in env if key.startswith("GIT_") and
                key != "GIT_NO_REPLACE_OBJECTS"]
    assert env["GIT_NO_REPLACE_OBJECTS"] == "1"
    assert env["PATH"] == os.environ["PATH"]
