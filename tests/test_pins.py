import subprocess
from pathlib import Path

import pytest

from qqroll import pins
from qqroll.backends import BackendError
from qqroll.cli import main

A, B, C = "a" * 40, "b" * 40, "c" * 40
LINE = f"          ref: {A}  # qq-roll: quirq-ai/sync@main\n"


def heads(table):
    return lambda owner, repo, branch: table[(owner, repo, branch)]


def forward(pairs):
    """descends(): only the (old, new) pairs listed move forward."""
    return lambda owner, repo, old, new: (old, new) in pairs


def test_scan_reads_marked_lines_only():
    text = f"x: {B}\n{LINE}dep = \"git+https://github.com/quirq-ai/recipes@{C}\"  # qq-roll: quirq-ai/recipes@main\n"
    got = pins.scan(text, "f.yml")
    assert [(p.line, p.commit, p.label) for p in got] == [(2, A, "quirq-ai/sync@main"), (3, C, "quirq-ai/recipes@main")]


@pytest.mark.parametrize("line,needle", [
    (f"ref: {A} qq-roll: quirq-ai/sync@main", "must be in a comment"),
    ("ref: main  # qq-roll: quirq-ai/sync@main", "exactly one 40-hex commit"),
    (f"ref: {A} {B}  # qq-roll: quirq-ai/sync@main", "exactly one 40-hex commit"),
    (f"ref: {A}  # qq-roll: quirq-ai/sync@main qq-roll: quirq-ai/x@main", "more than one"),
])
def test_scan_refuses_ambiguous_lines(line, needle):
    with pytest.raises(pins.PinError, match=needle):
        pins.scan(line + "\n", "f.yml")


def test_apply_changes_only_the_commit():
    text = f"a: 1\r\n{LINE.rstrip()}\r\n# tail {A}\r\n"
    p = pins.scan(text, "f")[0]
    out = pins.apply(text, [pins.Change(p, B)])
    assert out == text.replace(f"ref: {A}", f"ref: {B}")
    assert out.endswith(f"# tail {A}\r\n")  # an unmarked line keeps its commit


def test_plan_rolls_forward_once_per_upstream():
    files = {"a.yml": LINE * 2, "b.toml": f"x = \"{A}\"  # qq-roll: quirq-ai/sync@main\n"}
    calls = []

    def head(owner, repo, branch):
        calls.append((owner, repo, branch))
        return B
    r = pins.plan(files, head, forward({(A, B)}), owners=("quirq-ai",))
    assert calls == [("quirq-ai", "sync", "main")]
    assert [str(c) for c in r.changes] == [
        "a.yml:1: quirq-ai/sync@main aaaaaaaaaaaa -> bbbbbbbbbbbb",
        "a.yml:2: quirq-ai/sync@main aaaaaaaaaaaa -> bbbbbbbbbbbb",
        "b.toml:1: quirq-ai/sync@main aaaaaaaaaaaa -> bbbbbbbbbbbb"]
    assert r.files["a.yml"][1] == LINE.replace(A, B) * 2 and not r.skipped


def test_plan_never_rolls_backwards_or_outside_the_owners():
    files = {"a.yml": LINE + f"r: {A}  # qq-roll: someone/else@main\n"}
    r = pins.plan(files, heads({("quirq-ai", "sync", "main"): C}), forward(set()), owners=("quirq-ai",))
    assert not r.changes and not r.files
    assert any("does not descend" in s for s in r.skipped)
    assert any("outside the owners" in s for s in r.skipped)


def test_plan_reports_current_pins_and_backend_errors():
    def head(owner, repo, branch):
        if repo == "gone":
            raise pins.PinError("no such branch")
        return A
    files = {"a.yml": LINE + f"r: {A}  # qq-roll: quirq-ai/gone@main\n"}
    r = pins.plan(files, head, forward(set()), owners=("quirq-ai",))
    assert [p.line for p in r.current] == [1] and r.skipped == ["a.yml:2: no such branch"]


def git_repo(tmp_path: Path, files: dict) -> Path:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for rel, text in files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text)
    (tmp_path / "run.sh").write_text(f"# {A}  # qq-roll: quirq-ai/sync@main\n")
    (tmp_path / "run.sh").chmod(0o755)
    (tmp_path / "untracked.yml").write_text(LINE)
    subprocess.run(["git", "-C", str(tmp_path), "add", *files, "run.sh"], check=True)
    return tmp_path


def test_tracked_files_and_modes(tmp_path):
    repo = git_repo(tmp_path, {".github/workflows/p.yml": LINE, "README.md": "nothing to roll\n"})
    found = pins.tracked_files(repo)
    assert sorted(found) == [".github/workflows/p.yml", "run.sh"]  # untracked and unmarked files skipped
    assert pins.file_modes(repo, found) == {".github/workflows/p.yml": "100644", "run.sh": "100755"}


class FakeBackend:
    org = "quirq-ai"

    def __init__(self, head=B, error=None):
        self._head, self.error, self.opened = head, error, []

    def _slug(self, repo):
        return f"quirq-ai/{repo}"

    def default_branch(self, repo):
        if self.error:
            raise BackendError(self.error)
        return "main"

    def head(self, repo, branch):
        return "base" + "0" * 36

    def branch_head(self, owner, repo, branch):
        return self._head

    def descends(self, owner, repo, old, new):
        return True

    def open_roll(self, repo, **kw):
        self.opened.append((repo, kw))
        return f"https://github.com/quirq-ai/{repo}/pull/1", []


ROLLERS = [{"name": "qq-pins", "tool": "quirq-rollers", "repos": ["recipes"], "cadence": "weekly"}]


def fake_checkout(tmp_path):
    def checkout(slug, commit, dest):
        assert slug == "quirq-ai/recipes" and commit.startswith("base")
        return git_repo(dest, {".github/workflows/p.yml": LINE})
    return checkout


def test_rotation_dry_run_opens_nothing(tmp_path):
    backend = FakeBackend()
    lines, warnings, prs, failed = pins.run(backend, ROLLERS, workdir=tmp_path, rollers_commit="r", apply=False,
                                            checkout=fake_checkout(tmp_path))
    assert not backend.opened and not prs and not failed and not warnings
    assert lines[-1] == "recipes: dry run; pass --apply to open the roll PR"


def test_rotation_opens_one_pr_with_every_file_and_its_mode(tmp_path):
    backend = FakeBackend()
    lines, _, prs, failed = pins.run(backend, ROLLERS, workdir=tmp_path, rollers_commit="r", apply=True,
                                     checkout=fake_checkout(tmp_path))
    (repo, kw), = backend.opened
    assert repo == "recipes" and kw["branch"] == pins.BRANCH and kw["base_sha"].startswith("base")
    assert kw["files"] == {".github/workflows/p.yml": LINE.replace(A, B), "run.sh": f"# {B}  # qq-roll: quirq-ai/sync@main\n"}
    assert kw["modes"] == {".github/workflows/p.yml": "100644", "run.sh": "100755"}
    assert "quirq-ai/sync@main" in kw["title"] and f"`{A}` | `{B}`" in kw["body"]
    assert prs == ["https://github.com/quirq-ai/recipes/pull/1"] and not failed


def test_rotation_without_its_roller_or_with_a_failing_repo(tmp_path):
    assert pins.run(FakeBackend(), [], workdir=tmp_path, rollers_commit="r", apply=True)[1] == [
        "rollers.toml has no quirq-rollers roller named 'qq-pins'; nothing to roll"]
    _, warnings, _, failed = pins.run(FakeBackend(error="HTTP 404"), ROLLERS, workdir=tmp_path,
                                      rollers_commit="r", apply=True)
    assert failed and warnings == ["recipes: not rolled: HTTP 404"]


def test_cli_pins_checks_then_writes(tmp_path, monkeypatch, capsys):
    repo = git_repo(tmp_path, {"p.yml": LINE})
    from qqroll.backends import github
    monkeypatch.setattr(github.Backend, "branch_head", lambda self, o, r, b: B)
    monkeypatch.setattr(github.Backend, "descends", lambda self, o, r, old, new: True)
    assert main(["pins", "--repo", str(repo)]) == 1
    assert "stale p.yml:1" in capsys.readouterr().out and (repo / "p.yml").read_text() == LINE
    assert main(["pins", "--repo", str(repo), "--write"]) == 0
    assert (repo / "p.yml").read_text() == LINE.replace(A, B)
    assert main(["pins", "--repo", str(repo)]) == 0


def test_pins_rotation_apply_needs_the_bot_token(monkeypatch, capsys):
    monkeypatch.delenv("QQ_ROLLER_TOKEN", raising=False)
    assert main(["pins-rotation", "--infra-config", ".", "--apply"]) == 1
    assert "needs QQ_ROLLER_TOKEN" in capsys.readouterr().err
