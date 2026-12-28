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

    def commit_ready(self, owner, repo, sha, min_age_hours):
        return self.waiting

    waiting = None
    reject = ()  # repos whose roll PR write is refused

    def open_roll(self, repo, **kw):
        if repo in self.reject:
            raise BackendError(f"PATCH /repos/quirq-ai/{repo}/git/refs: HTTP 403 Resource not accessible")
        self.opened.append((repo, kw))
        return f"https://github.com/quirq-ai/{repo}/pull/1", []


ROLLERS = [{"name": "qq-pins", "tool": "quirq-rollers", "repos": ["recipes"], "cadence": "weekly"}]


def fake_checkout(tmp_path):
    def checkout(slug, commit, dest):
        assert slug.startswith("quirq-ai/") and commit.startswith("base")
        return git_repo(dest, {"config/p.yml": LINE})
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
    assert kw["files"] == {"config/p.yml": LINE.replace(A, B), "run.sh": f"# {B}  # qq-roll: quirq-ai/sync@main\n"}
    assert kw["modes"] == {"config/p.yml": "100644", "run.sh": "100755"}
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
    monkeypatch.setattr(github.Backend, "commit_ready", lambda self, o, r, c, hours: None)
    assert main(["pins", "--repo", str(repo)]) == 1
    assert "stale p.yml:1" in capsys.readouterr().out and (repo / "p.yml").read_text() == LINE
    assert main(["pins", "--repo", str(repo), "--write"]) == 0
    assert (repo / "p.yml").read_text() == LINE.replace(A, B)
    assert main(["pins", "--repo", str(repo)]) == 0


def test_pins_rotation_apply_needs_the_bot_token(monkeypatch, capsys):
    monkeypatch.delenv("QQ_ROLLER_TOKEN", raising=False)
    assert main(["pins-rotation", "--infra-config", ".", "--apply"]) == 1
    assert "needs QQ_ROLLER_TOKEN" in capsys.readouterr().err


# --- audit round 1 (rollers #20): isolation, hand-only paths, readiness, line errors, bytes ---------

def test_a_rejected_write_never_stops_the_other_repos(tmp_path):
    backend = FakeBackend()
    backend.reject = ("gate",)
    rollers = [{"name": "qq-pins", "tool": "quirq-rollers", "repos": ["gate", "recipes"], "cadence": "weekly"}]
    lines, warnings, prs, failed = pins.run(backend, rollers, workdir=tmp_path, rollers_commit="r", apply=True,
                                            checkout=fake_checkout(tmp_path))
    assert [repo for repo, _ in backend.opened] == ["recipes"]
    assert prs == ["https://github.com/quirq-ai/recipes/pull/1"] and failed
    assert any(w.startswith("gate: roll PR not opened: PATCH") for w in warnings)
    assert "recipes: roll PR https://github.com/quirq-ai/recipes/pull/1" in lines  # earlier output kept


def test_workflow_pins_are_held_not_rolled():
    files = {".github/workflows/p.yml": LINE, "config/p.yml": LINE}
    r = pins.plan(files, heads({("quirq-ai", "sync", "main"): B}), forward({(A, B)}), owners=("quirq-ai",))
    assert list(r.files) == ["config/p.yml"] and not r.skipped
    assert r.held and "workflows permission" in r.held[0] and r.held[0].startswith(".github/workflows/p.yml:1")


def test_rotation_reports_held_pins_without_failing(tmp_path):
    def checkout(slug, commit, dest):
        return git_repo(dest, {".github/workflows/p.yml": LINE})
    lines, warnings, _, failed = pins.run(FakeBackend(), ROLLERS, workdir=tmp_path, rollers_commit="r",
                                          apply=True, checkout=checkout)
    assert not failed and any("workflows permission" in w for w in warnings)


@pytest.mark.parametrize("files", [
    {"infra/repo.toml": f'commit = "{A}"  # qq-roll: quirq-ai/sync@main\n'},
    {"x.toml": f'qq = "{A}"  # qq-roll: quirq-ai/qq@main\n'},
])
def test_qq_and_the_manifest_move_by_hand_only(files):
    r = pins.plan(files, heads({("quirq-ai", "sync", "main"): B, ("quirq-ai", "qq", "main"): B}),
                  forward({(A, B)}), owners=("quirq-ai",))
    assert not r.changes and len(r.skipped) == 1 and "moves by hand only" in r.skipped[0]


def test_a_head_that_is_not_ready_waits():
    calls = []

    def ready(owner, repo, sha):
        calls.append((owner, repo, sha))
        return "committed 3h ago, under 24h"
    r = pins.plan({"a.yml": LINE * 2}, heads({("quirq-ai", "sync", "main"): B}), forward({(A, B)}),
                  owners=("quirq-ai",), ready=ready)
    assert not r.changes and not r.skipped and len(r.waiting) == 2 and "not ready" in r.waiting[0]
    assert calls == [("quirq-ai", "sync", B)]  # asked once per head


def test_a_current_pin_needs_no_readiness():
    r = pins.plan({"a.yml": LINE}, heads({("quirq-ai", "sync", "main"): A}), forward(set()),
                  owners=("quirq-ai",), ready=lambda *a: pytest.fail("not asked for a current pin"))
    assert len(r.current) == 1


def test_an_upstream_backend_error_skips_only_its_pins():
    def head(owner, repo, branch):
        if repo == "gone":
            raise BackendError("HTTP 404")
        return B
    files = {"a.yml": LINE + f"r: {A}  # qq-roll: quirq-ai/gone@main\n"}
    r = pins.plan(files, head, forward({(A, B)}), owners=("quirq-ai",))
    assert len(r.changes) == 1 and r.skipped == ["a.yml:2: HTTP 404"]


def test_a_bad_marked_line_does_not_hide_the_good_pins():
    files = {"a.yml": LINE + "x: 1  # qq-roll: quirq-ai/sync@main\n" + LINE}
    r = pins.plan(files, heads({("quirq-ai", "sync", "main"): B}), forward({(A, B)}), owners=("quirq-ai",))
    assert [c.pin.line for c in r.changes] == [1, 3] and len(r.skipped) == 1 and "a.yml:2" in r.skipped[0]


def test_tracked_files_keep_crlf_and_skip_symlinks_and_examples(tmp_path):
    repo = git_repo(tmp_path, {})
    (tmp_path / "w.yml").write_bytes(LINE.replace("\n", "\r\n").encode() * 2)
    (tmp_path / "link.yml").symlink_to(tmp_path / "w.yml")
    for rel in ("README.md", "docs/guide.md", "tests/fixture.yml", "test_x.py"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(LINE)
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    found = pins.tracked_files(repo)
    assert sorted(found) == ["run.sh", "untracked.yml", "w.yml"]
    assert found["w.yml"] == LINE.replace("\n", "\r\n") * 2
    r = pins.plan({"w.yml": found["w.yml"]}, heads({("quirq-ai", "sync", "main"): B}), forward({(A, B)}),
                  owners=("quirq-ai",))
    assert r.files["w.yml"][1] == LINE.replace(A, B).replace("\n", "\r\n") * 2


def test_a_skipped_pin_fails_the_rotation(tmp_path):
    def checkout(slug, commit, dest):
        return git_repo(dest, {"p.yml": f"r: {A}  # qq-roll: someone/else@main\n"})
    _, warnings, _, failed = pins.run(FakeBackend(), ROLLERS, workdir=tmp_path, rollers_commit="r",
                                      apply=False, checkout=checkout)
    assert failed and any("outside the owners" in w for w in warnings)


def test_checkout_never_hands_git_a_token(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setenv("GH_TOKEN", "secret")
    monkeypatch.setenv("QQ_ROLLER_TOKEN", "secret")
    monkeypatch.setattr(pins.subprocess, "run", lambda argv, **kw: seen.append((argv, kw["env"])))
    pins.checkout("quirq-ai/sync", A, tmp_path / "c")
    assert len(seen) == 3
    for argv, env in seen:
        assert argv[:3] == ["git", "-c", "credential.helper="]
        assert not [k for k in env if k.endswith("_TOKEN")] and env["GIT_TERMINAL_PROMPT"] == "0"


def backend_with(responses):
    from qqroll.backends import github
    b = github.Backend(token=None)
    b._call = lambda method, path, *a, **kw: (200, responses(path))
    return b


@pytest.mark.parametrize("status, want", [("ahead", True), ("identical", True), ("behind", False),
                                          ("diverged", False)])
def test_descends_only_forward(status, want):
    assert backend_with(lambda path: {"status": status}).descends("quirq-ai", "sync", A, B) is want


def commit_api(date, runs, total=None):
    def respond(path):
        if "/check-runs" in path:
            return {"total_count": len(runs) if total is None else total, "check_runs": runs}
        return {"commit": {"committer": {"date": date}}}
    return respond


OLD = "2020-01-01T00:00:00Z"


@pytest.mark.parametrize("date, runs, total, want", [
    (OLD, [{"name": "ci", "status": "completed", "conclusion": "success"},
           {"name": "lint", "status": "completed", "conclusion": "skipped"}], None, None),
    ("2999-01-01T00:00:00Z", [{"name": "ci", "status": "completed", "conclusion": "success"}], None, "under 24h"),
    (OLD, [], None, "no check runs"),
    (OLD, [{"name": "ci", "status": "completed", "conclusion": "failure"}], None, "checks not passed: ci"),
    (OLD, [{"name": "ci", "status": "in_progress", "conclusion": None}], None, "checks not passed: ci"),
    (OLD, [{"name": "ci", "status": "completed", "conclusion": "success"}], 150, "more than one page"),
])
def test_commit_ready_needs_age_and_passed_checks(date, runs, total, want):
    got = backend_with(commit_api(date, runs, total)).commit_ready("quirq-ai", "sync", B, 24)
    assert got is None if want is None else want in got


def test_repos_tells_no_roller_from_a_broken_config(tmp_path, monkeypatch, capsys):
    from qqroll import cli
    assert cli.main(["repos", "--roller", "qq-pins", "--infra-config", str(tmp_path / "missing")]) == 1
    monkeypatch.setattr("qqroll.config.load", lambda path: {})
    monkeypatch.setattr("qqroll.config.rollers", lambda cfg: [])
    assert cli.main(["repos", "--roller", "qq-pins", "--infra-config", "x"]) == cli.NO_ROLLER == 3
