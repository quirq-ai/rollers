"""Commit pins: roll the qq repos that other repos use by pinned commit (V1-ROL-01, "adapters").

A repo pins another qq repo by commit in workflow `ref:` lines, `git+https://...@<sha>` requirements
and the like. A pin opts in to rolling with a marker in a comment on its own line:

    ref: <40-hex commit>  # qq-roll: quirq-ai/xo-space@main

The line must hold exactly one 40-hex commit. The roller moves it to the head of that branch, and
only forward: the new commit must be a descendant of the pinned one, so a force-pushed or rewound
branch is never rolled back into a pin. Only repos of the owners the caller allows are followed.
A head is rolled only once it is ready (`ready`): old enough, and with every check run on it
passed; until then the pin waits. Files are read and edited as text, line by line; every byte
outside the commit stays as it was, line endings included.

What is never rolled:
- `infra/repo.toml` and any pin that follows quirq-ai/qq: `[qq]` and the manifest move by hand only
  (the manifest is edited through qqsync, never as text). A marker there is refused.
- `.github/workflows/`: writing a workflow file needs the App's `workflows` permission, which the
  roller's token does not have. Granting it lets the roller rewrite CI, so it is suraj's decision
  (TODO(suraj)); until then such a pin is held, and a person moves it.
- Markdown and test files (`*.md`, `tests/`, `test_*`): they show markers as examples.
"""
from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from qqroll.backends import BackendError

MARKER = re.compile(r"qq-roll:\s*(?P<owner>[A-Za-z0-9][A-Za-z0-9-]*)/(?P<repo>[A-Za-z0-9._-]+)"
                    r"@(?P<branch>[A-Za-z0-9][A-Za-z0-9._/-]*)")
SHA = re.compile(r"(?<![0-9a-fA-F])[0-9a-f]{40}(?![0-9a-fA-F])")
MAX_FILE = 1 << 20  # a pin lives in config, workflows or requirements; bigger files are not scanned
MIN_AGE_HOURS = 24  # a head younger than this is not rolled yet: a bad push has a day to be noticed
HELD_DIRS = (".github/workflows/",)
HAND_ONLY_FILES = ("infra/repo.toml",)
HAND_ONLY_UPSTREAMS = (("quirq-ai", "qq"),)


class PinError(Exception):
    """A marked line cannot be rolled. The message names the file and line."""


@dataclass(frozen=True)
class Pin:
    path: str
    line: int          # 1-based
    commit: str
    owner: str
    repo: str
    branch: str

    @property
    def upstream(self) -> tuple[str, str, str]:
        return self.owner, self.repo, self.branch

    @property
    def label(self) -> str:
        return f"{self.owner}/{self.repo}@{self.branch}"


@dataclass(frozen=True)
class Change:
    pin: Pin
    new: str

    def __str__(self) -> str:
        return f"{self.pin.path}:{self.pin.line}: {self.pin.label} {self.pin.commit[:12]} -> {self.new[:12]}"


@dataclass
class Plan:
    changes: list[Change] = field(default_factory=list)
    current: list[Pin] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)   # a pin a person must look at
    held: list[str] = field(default_factory=list)      # a pin this roller may not write (workflows)
    waiting: list[str] = field(default_factory=list)   # a head not ready yet (too new, checks not passed)
    files: dict[str, tuple[str, str]] = field(default_factory=dict)  # path -> (old text, new text)


def scan_lines(text: str, path: str) -> list[Pin | PinError]:
    """Every marked line of a file: a Pin, or the PinError that says why the line cannot be rolled.
    A bad line never hides the good pins around it."""
    out: list[Pin | PinError] = []
    for n, line in enumerate(text.splitlines(), 1):
        markers = list(MARKER.finditer(line))
        if not markers:
            continue
        where = f"{path}:{n}"
        if len(markers) > 1:
            out.append(PinError(f"{where}: more than one qq-roll marker on a line"))
            continue
        m = markers[0]
        if "#" not in line[:m.start()] and "//" not in line[:m.start()]:
            out.append(PinError(f"{where}: the qq-roll marker must be in a comment (after # or //)"))
            continue
        shas = SHA.findall(line[:m.start()])
        if len(shas) != 1:
            out.append(PinError(f"{where}: a qq-roll line needs exactly one 40-hex commit before the marker,"
                                f" found {len(shas)}"))
            continue
        out.append(Pin(path, n, shas[0], m["owner"], m["repo"], m["branch"].rstrip(".")))
    return out


def scan(text: str, path: str) -> list[Pin]:
    """Every marked pin in a file's text; raises the first bad line's PinError."""
    found = scan_lines(text, path)
    for item in found:
        if isinstance(item, PinError):
            raise item
    return found  # type: ignore[return-value]


def apply(text: str, changes: list[Change]) -> str:
    """The text with each change's commit replaced on its line, and nothing else touched."""
    lines = text.splitlines(keepends=True)
    for c in changes:
        i = c.pin.line - 1
        line = lines[i]
        cut = MARKER.search(line).start()
        head, n = SHA.subn(c.new, line[:cut], count=1)
        if n != 1 or c.pin.commit not in line[:cut]:
            raise PinError(f"{c.pin.path}:{c.pin.line}: the line changed while rolling")
        lines[i] = head + line[cut:]
    return "".join(lines)


def plan(files: dict[str, str], head, descends, *, owners: tuple[str, ...], ready=None) -> Plan:
    """Roll every marked pin in `files` (path -> text).

    `head(owner, repo, branch)` is the commit the branch points at; `descends(owner, repo, old, new)`
    says whether `new` is `old` or a descendant of it. Either may raise PinError, which skips the pin.
    `ready(owner, repo, commit)` is None when the commit may be rolled, else why it waits (None:
    every head is ready, for a caller that checks elsewhere). Each upstream branch is resolved once,
    so every pin of it moves to the same commit.
    """
    result = Plan()
    heads: dict[tuple[str, str, str], str] = {}
    readiness: dict[tuple[str, str, str], str | None] = {}
    for path in sorted(files):
        text = files[path]
        changes = []
        for pin in scan_lines(text, path):
            if isinstance(pin, PinError):
                result.skipped.append(str(pin))
                continue
            if path in HAND_ONLY_FILES or (pin.owner, pin.repo) in HAND_ONLY_UPSTREAMS:
                result.skipped.append(f"{pin.path}:{pin.line}: {pin.label} moves by hand only ([qq] and"
                                      " infra/repo.toml are never rolled); remove this marker")
                continue
            if path.startswith(HELD_DIRS):
                result.held.append(f"{pin.path}:{pin.line}: {pin.label}: a workflow file needs the workflows"
                                   " permission, which this roller does not have; move it by hand")
                continue
            if pin.owner not in owners:
                result.skipped.append(f"{pin.path}:{pin.line}: {pin.label} is outside the owners this roller"
                                      f" follows ({', '.join(owners)})")
                continue
            try:
                if pin.upstream not in heads:
                    heads[pin.upstream] = head(pin.owner, pin.repo, pin.branch)
                new = heads[pin.upstream]
                if new != pin.commit and not descends(pin.owner, pin.repo, pin.commit, new):
                    raise PinError(f"{pin.label} is at {new[:12]}, which does not descend from the pinned"
                                   f" {pin.commit[:12]}; a person must move this pin")
                if new != pin.commit and ready is not None:
                    key = (pin.owner, pin.repo, new)
                    if key not in readiness:
                        readiness[key] = ready(pin.owner, pin.repo, new)
                    if readiness[key]:
                        result.waiting.append(f"{pin.path}:{pin.line}: {pin.label} head {new[:12]} is not"
                                              f" ready ({readiness[key]}); stays at {pin.commit[:12]}")
                        continue
            except (PinError, BackendError) as e:  # one upstream that cannot be read skips only its pins
                result.skipped.append(f"{pin.path}:{pin.line}: {e}")
                continue
            if new == pin.commit:
                result.current.append(pin)
            else:
                changes.append(Change(pin, new))
        if changes:
            result.changes.extend(changes)
            result.files[path] = (text, apply(text, changes))
    return result


def file_modes(repo: Path, paths) -> dict[str, str]:
    """The git file mode of each path (100644 or 100755), so a roll keeps it."""
    out = subprocess.run(["git", "-C", str(repo), "ls-files", "-s", "-z", "--", *paths], check=True,
                         capture_output=True).stdout.decode()
    modes = {}
    for entry in filter(None, out.split("\0")):
        meta, rel = entry.split("\t", 1)
        modes[rel] = meta.split(" ", 1)[0]
    return modes


def is_example(rel: str) -> bool:
    """Markdown and test files show markers as examples; they are never scanned."""
    parts = rel.split("/")
    return rel.endswith(".md") or "tests" in parts[:-1] or parts[-1].startswith("test_")


def tracked_files(repo: Path) -> dict[str, str]:
    """The text of every git-tracked file in `repo` that holds a qq-roll marker, line endings kept."""
    out = subprocess.run(["git", "-C", str(repo), "ls-files", "-z"], check=True, capture_output=True).stdout
    files = {}
    for rel in out.decode().split("\0"):
        p = repo / rel
        if not rel or is_example(rel) or p.is_symlink() or not p.is_file() or p.stat().st_size > MAX_FILE:
            continue
        try:
            text = p.read_bytes().decode("utf-8")  # not read_text: it would turn CRLF into LF
        except UnicodeDecodeError:
            continue
        if "qq-roll:" in text:
            files[rel] = text
    return files


# --- the rotation: one roll PR per repo the `qq-pins` roller covers ---------------------------

BRANCH = "qq-roll/pins"
ROLLER = "qq-pins"


def title(changes: list[Change]) -> str:
    return "roll: qq pins " + ", ".join(sorted({c.pin.label + " " + c.new[:12] for c in changes}))


def body(changes: list[Change], rollers_commit: str, auto_merge: bool) -> str:
    landing = ("An agent may land it alone once the gate passes (D4); auto-merge is on." if auto_merge else
               "Auto-merge is off for now, so it waits at an open PR for someone to land it.")
    rows = "\n".join(f"| `{c.pin.path}:{c.pin.line}` | {c.pin.label} | `{c.pin.commit}` | `{c.new}` |"
                      for c in changes)
    return ("Moves commit pins marked `qq-roll:` to the head of the branch each marker names. Every new "
            "commit descends from the one it replaces, and no other byte changes.\n\n"
            "| Line | Follows | From | To |\n|---|---|---|---|\n"
            f"{rows}\n\n"
            f"Change class: `dependency-roll` (infra-config gate.toml). {landing}\n\n"
            f"Written by quirq-ai/rollers at {rollers_commit} (V1-ROL-01).\n")


def checkout(slug: str, commit: str, dest: Path) -> Path:
    """An anonymous shallow checkout of one commit of a public repo, with no credentials kept."""
    dest.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.endswith("_TOKEN")}  # git never sees a token
    env.update(GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1")
    for argv in (["init", "-q"], ["fetch", "-q", "--depth", "1", f"https://github.com/{slug}", commit],
                 ["checkout", "-q", "FETCH_HEAD"]):
        subprocess.run(["git", "-c", "credential.helper=", "-C", str(dest), *argv], check=True,
                       capture_output=True, env=env)
    return dest


def run(backend, rollers: list[dict], *, workdir: Path, rollers_commit: str, apply: bool,
        auto_merge: bool = False, owners: tuple[str, ...] = ("quirq-ai",), checkout=checkout,
        min_age_hours: int = MIN_AGE_HOURS):
    """Roll every repo the `qq-pins` roller lists. Returns (lines, warnings, prs, failed).
    One repo's failure, a rejected write included, never stops the others."""
    lines, warnings, prs, failed = [], [], [], False
    config = [r for r in rollers if r["tool"] == "quirq-rollers" and r["name"] == ROLLER]
    if not config:
        return [], [f"rollers.toml has no quirq-rollers roller named {ROLLER!r}; nothing to roll"], [], False
    for repo in sorted({repo for r in config for repo in r["repos"]}):
        try:
            base = backend.default_branch(repo)
            base_sha = backend.head(repo, base)
            tree = checkout(backend._slug(repo), base_sha, workdir / repo)
            r = plan(tracked_files(tree), backend.branch_head, backend.descends, owners=owners,
                     ready=lambda o, n, c: backend.commit_ready(o, n, c, min_age_hours))
        except (PinError, BackendError, subprocess.CalledProcessError, OSError) as e:
            failed = True
            warnings.append(f"{repo}: not rolled: {e}")
            continue
        warnings.extend(f"{repo}: {s}" for s in r.skipped + r.held + r.waiting)
        failed |= bool(r.skipped)  # a skipped pin needs a person; never report it as current
        counts = [f"{len(r.current)} pins current"] + [f"{len(x)} {name}" for x, name in
                                                        ((r.skipped, "skipped"), (r.held, "held"), (r.waiting, "waiting"))
                                                        if x]
        if not r.changes:
            lines.append(f"{repo}: " + ", ".join(counts))
            continue
        lines.extend(f"{repo}: {c}" for c in r.changes)
        if not apply:
            lines.append(f"{repo}: dry run; pass --apply to open the roll PR")
            continue
        files = {path: new for path, (_, new) in r.files.items()}
        try:
            url, warn = backend.open_roll(repo, base=base, base_sha=base_sha, branch=BRANCH, files=files,
                                          modes=file_modes(tree, files), title=title(r.changes),
                                          body=body(r.changes, rollers_commit, auto_merge), auto_merge=auto_merge)
        except (BackendError, subprocess.CalledProcessError, OSError) as e:
            failed = True
            warnings.append(f"{repo}: roll PR not opened: {e}")
            continue
        prs.append(url)
        warnings.extend(warn)
        lines.append(f"{repo}: roll PR {url}")
    return lines, warnings, prs, failed
