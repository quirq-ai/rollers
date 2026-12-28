# rollers

`rollers` moves pinned dependencies and toolchains forward for quirq infra (`qq`), through the same
gate as any other change, with no human in the loop. An agent may land a clean roll alone (plan D4).

## Chromium counterpart

Skia AutoRoll, and `roll-dep` in depot_tools. AutoRoll and similar rollers write about a fifth of
Chromium's commits; here they do the same job for every repo quirq infra builds.

## What it rolls

| Roller | Moves | How |
|---|---|---|
| Toolchain pins (V0-ROL-01) | `[toolchains.*]` pins in each repo's `infra/repo.toml` | Reads the digests `quirq-ai/toolchains` promoted and edits the manifest only through `sync` (`qqsync`) |
| Lockfiles (V0-ROL-02) | Python requirements, `pnpm-lock.yaml` | Dependabot, configured from `rollers.toml` in `quirq-ai/infra-config` |
| Commit pins (V1-ROL-01) | qq repos pinned by commit outside workflows: `git+https://…@<sha>` requirements, config files | Lines marked `# qq-roll: OWNER/REPO@BRANCH` move to that branch's head once it is a day old and its checks passed, forward only; workflow pins are held |

Which repos get which roller, and how often, is config: `config/rollers.toml` in
`quirq-ai/infra-config`, read with `qqcfg.load`.

## Lockfile updates: `qqroll dependabot` (V0-ROL-02)

Every repo that a `tool = "dependabot"` roller covers gets two generated files, kept under
`generated/github/<repo>/` and copied into that repo as is:

- `.github/dependabot.yml`: one update per roller, with its ecosystem, directory, cadence and open limit.
- `.github/workflows/qq-roll-land.yml`: lands a clean Dependabot PR with no human. The check is
  [`src/qqroll/land_check.py`](src/qqroll/land_check.py), embedded in the workflow byte for byte. A
  roll is clean only when all of these hold:
  - Dependabot opened the PR and triggered this run, and the PR has exactly one commit, made by GitHub
    for Dependabot (committer `web-flow`, verified). Author emails can be forged; these can't.
  - Every changed file is *modified* (no adds, deletes or renames), at most 20, and is a dependency
    file at the roller's directory: `requirements*.txt` for pip, `package.json` and `pnpm-lock.yaml`
    for npm.
  - Every changed line is a version: existing dependency entries in `package.json` rewritten in place
    (no entries added or removed), plain pins in requirements files (no index options, URLs or
    markers), and registry-only lockfile entries.
  - `pnpm-lock.yaml` moves only that dependency. In `importers` and `settings` only its specifier and
    version change (and its version inside other entries' peer suffixes). In `packages` and `snapshots`
    existing entries stay byte for byte, except that an existing snapshot's edge to the bumped
    dependency moves from the previous to the new version; every added package's integrity is the one
    registry.npmjs.org publishes for it, with no tarball or other source, and its other fields (engines,
    os, cpu, libc, bins, peers, bundled dependencies) say what the registry manifest says; every added
    or changed snapshot's edges are dependencies its registry manifest declares, of the same kind, at
    versions its ranges allow, and it is marked optional only when reached through an optional edge;
    every added entry is reachable from the bumped dependency; and nothing removed is still in use.
    Anything it cannot verify (a registry error, an alias, a range form it does not read, more than 400
    added entries) is not clean. Not checked: which in-range version a new transitive dependency
    resolves to (pnpm picks the newest; a lockfile may pin any version its dependent accepts).
  - It bumps one dependency by a patch or minor version. Below 1.0 a minor bump counts as major, below
    0.1 a patch bump does too, and an unknown previous version counts as 0.x.
  - The base branch has a gate a workflow cannot fake: a required workflow (ruleset) pinned by sha, or
    a required check bound to an app other than GitHub Actions. Any workflow's `GITHUB_TOKEN` can
    create a check run owned by GitHub Actions, so a check bound to it does not count.
  - The PR branch has `update` and `non_fast_forward` rules, so nobody can swap its commit after the
    check while auto-merge is on.

  The workflow then turns on auto-merge, so GitHub merges the PR only once the required checks pass.
  Anything else, including any failed step, turns auto-merge off and leaves the PR to a human.

```sh
qqroll dependabot --infra-config ../infra-config --write   # regenerate generated/
qqroll dependabot --infra-config ../infra-config           # check: exit 1 if stale (presubmit runs this)
```

The infra-config commit the files come from is pinned in `infra-config.commit` and recorded in each
file's header. Admin steps the land workflow needs in each repo: Dependabot version updates turned on
(xo-space is a fork, so the config file alone doesn't enable them), "Allow auto-merge", a ruleset
that requires the gate on `main` as a required workflow or as a check bound to a non-Actions app
(V0-ORG-03), and a ruleset that restricts creating, updating and force-pushing `dependabot/**`
branches so only Dependabot writes them. Auto-merge stays on after this run, and GitHub turns it off
only for pushes by people without write access, so without that branch rule someone with write access
could swap the PR's commit after the check. The land check confirms that rule applies to the PR branch, but it
cannot read rulesets' bypass lists, so keeping Dependabot the only exempt actor is on the admin. xo-space has no Python lockfile yet, so its pip
rolls only move `requirements*.txt` floors, and may open no PR at all (`TODO(expert)` in
`rollers.toml`); the done-when is shown on innernet first.

Auto-land stays off until all of these hold (ROL-R6 audit): the land check with the tree check is
delivered to both repos (C-1; done: xo-space#219 and innernet#38 carry the current generated files); the post-v0 settings run has applied the admin steps above, with only
Dependabot exempt from the `dependabot/**` rule (C-2); and the runners reach `registry.npmjs.org`
(C-3; GitHub-hosted runners do). Notes for that settings run, not built here: give Dependabot a
`cooldown` (3 to 7 days) or pnpm a `minimumReleaseAge`, since a compromised release is a valid registry
release the tree check accepts (C-4); and keep the repos on pnpm 10 or later, which runs no dependency
install scripts unless allowlisted, or install with scripts off in the gate (C-5). Not checked by the
tree check: which in-range version a new transitive dependency resolves to, and added snapshots'
`transitivePeerDependencies` and peer-suffix labels (they only name snapshots that are verified).

## Toolchain pins: `qqroll roll` and `qqroll rotation` (V0-ROL-01)

`quirq-ai/toolchains` records each promoted toolchain by digest in `promoted.toml` (V0-TCH-03). The
roller reads it from a checkout of toolchains `main`, only through toolchains' own parser
(`qqtc promoted-changed`, run as its own isolated process). With `--apply` the rotation takes only
`--promoted-json`, made where no bot token exists (in CI, a separate job), and re-validates it. It
then moves every repo's `[toolchains.*]` pins in `infra/repo.toml`
to those digests in sync's `oci://` form: `source` names the image manifest by digest and `digest` is
its one toolchain layer. The manifest is edited only through `qqsync`, so a roll changes just the pin
and its `version` label and leaves every other byte alone.

- Only per-platform toolchain pins a manifest already has, from the image the promotion names
  (registry and repository), are moved; a roller never adds a toolchain. A pin for every platform is
  left alone, because each promoted image is for one platform. The toolchain's `version` label moves
  only when every platform ends up at that version. A promotion older than the label is not rolled,
  and a pin without a numeric version label is not rolled either, since a downgrade can't be ruled out.
- A roll stays inside the org-wide pin in infra-config `kinds.toml` (python `3.14`, node `24`). A new
  minor or major means moving that pin first, which is a policy change for suraj.
- Any pin left alone is reported and makes the command exit 1: a skipped pin needs a person and is
  never reported as current.
- Before `qqroll rotation` or `qqroll roll` writes a roll, it checks each new pin again, failing closed, with the same
  checks as toolchains' promotion gate: the manifest fetched with `oras` hashes to the pinned digest
  and is exactly one toolchain layer, the pinned one; and `gh attestation verify` finds build
  provenance from toolchains' `.github/workflows/build.yml` on `main`, at the pin's `built_from`. A
  repo with a pin that fails either check is not rolled.
- `qqroll roll` edits one local manifest; it is the core that v1's `qq roll` reuses, so both make the
  same diffs. `--unverified` skips the registry checks, for offline tests only.
- `qqroll rotation` reads `rollers.toml` (the `quirq-rollers` roller named `toolchains`), fetches each
  listed repo's manifest from its default branch, and opens or refreshes one PR on the branch
  `qq-roll/toolchains`. Repos with no manifest yet are skipped. GitHub calls sit behind
  `qqroll.backends` (`github` now, `launchpad` later); repo slugs come from infra-config `repos.toml`.

```sh
qqroll roll --toolchains ../toolchains --manifest infra/repo.toml --infra-config ../infra-config
qqroll rotation --infra-config ../infra-config --toolchains ../toolchains   # dry run: checks and diffs, opens nothing
QQ_ROLLER_TOKEN=... qqroll rotation --infra-config ../infra-config --toolchains ../toolchains --apply
```

`.github/workflows/roll-toolchains.yml` runs the rotation weekly (the `rollers.toml` cadence), on
`repository_dispatch` (`toolchain-promoted`) and by hand. Roll PRs need the quirq rollers App (a GitHub
App, named quirqer on GitHub; nothing depends on the name), because PRs opened with a workflow's `GITHUB_TOKEN` trigger no workflows; without its secrets the
workflow is a dry run. A branch that already holds the same roll is not pushed again. The registry
checks read ghcr anonymously, so until the toolchain packages are public every roll fails closed. Auto-merge (`--auto-merge`) stays off until `toolchains` enforces review of
promotions on its `main`, so for now a roll stops at an open PR.

The roll job runs only pinned actions and packages (the runner image aside): actions by commit sha, Python packages from
`requirements/roll.lock` by hash (`--require-hashes --no-deps`) plus qqsync and qqroll by commit, all
installed before the bot token is minted, and the checkout keeps no credentials. The token is scoped
to exactly the repos the toolchains roller covers (`qqroll repos`). With `QQ_ROLLER_TOKEN` set,
`qqroll` refuses `--toolchains` and takes only `--promoted-json`, so qqtc never runs beside the token, and oras and gh run without it.

## Commit pins: `qqroll pins` and `qqroll pins-rotation` (V1-ROL-01)

qq repos use each other by pinned commit (recipes pins sync, infra-config and the products it tests;
qq pins sync and recipes; and so on). A pin opts in to rolling with a marker in a comment on its own
line:

```
qqsync @ git+https://github.com/quirq-ai/sync@<40-hex commit>  # qq-roll: quirq-ai/sync@main
```

- The line must hold exactly one 40-hex commit before the marker, and the marker must sit in a
  comment. Anything else on a marked line is an error that names the file and line.
- A pin moves to the head of the branch the marker names, and only forward: GitHub's compare must
  say the head is ahead of (or the same as) the pinned commit, so a rewound or force-pushed branch
  is never rolled back into a pin. Each upstream branch is read once, so every pin of it moves to
  the same commit. Only the org's own repos are followed.
- A head is rolled only once it is ready: committed at least 24 hours ago (`--min-age-hours`),
  with check runs on it that all completed and passed. Until then the pin waits and says why; a
  waiting pin is not a failure. A bad or hijacked push has a day to be noticed before it is
  proposed anywhere.
- Never rolled: `infra/repo.toml` and any pin that follows quirq-ai/qq (`[qq]` and the manifest
  move by hand only; a marker there is skipped as an error), and Markdown and test files (`*.md`,
  `tests/`, `test_*`), which show markers as examples and are not scanned.
- Held: pins in `.github/workflows/`. Writing a workflow file needs the App's `workflows: write`
  permission, which the token does not have. TODO(suraj): to roll them, the quirq rollers App
  needs the "Workflows: write" repository permission, `roll-pins.yml` must mint the token with
  `permission-workflows: write`, and the token-scope check must allow it. That lets the roller
  rewrite CI in every listed repo, so it is your decision. Until then a held pin is reported and a
  person moves it.
- Files are edited as text: every byte but the commit stays, line endings included, and the file
  mode is kept.
- A bad marked line is reported and skipped without hiding the good pins in the same file. A
  skipped pin makes the command exit 1, as with the toolchain roller.
- One repo's failure, a refused write included, never stops the rotation for the others.

```sh
qqroll pins --repo .            # report stale pins (exit 1 if any)
qqroll pins --repo . --write    # roll them in place
qqroll pins-rotation --infra-config ../infra-config            # dry run over rollers.toml's qq-pins repos
QQ_ROLLER_TOKEN=... qqroll pins-rotation --infra-config ../infra-config --apply
```

`pins-rotation` reads the `quirq-rollers` roller named `qq-pins` in `rollers.toml`, fetches each
listed repo's default branch anonymously (a shallow git fetch; none of its code runs, and git never
sees a token), and opens or refreshes one PR on `qq-roll/pins` with every rolled file.
`.github/workflows/roll-pins.yml` runs it weekly (Monday 06:41 UTC, after the toolchain roller) and
by hand, with the same quirq rollers App and token-scope check as `roll-toolchains.yml`. Without
the App's secrets it is a dry run, and without a `qq-pins` roller in the pinned infra-config it
does nothing (`qqroll repos` exits 3); an infra-config it cannot read fails the run.

## Develop

```sh
python -m pip install -e ".[test]"
python -m pytest -q
# tests that read toolchains' parser or sync's fixture need checkouts (presubmit pins both):
QQ_TOOLCHAINS=../toolchains QQ_SYNC=../sync python -m pytest -q
```

## v0 status

| Item | What | PR | State |
|---|---|---|---|
| V0-ROL-02 | Lockfile updates (Dependabot config from `rollers.toml`) | #2; delivery xo-space#213 and #219, innernet#38 | merged here, in xo-space and in innernet, with the lockfile tree check (ROL-R6); auto-land stays off: the land check needs a gate no workflow can fake (a required workflow pinned by sha, or a check bound to a non-Actions app), and required workflows need org rulesets, which quirq-ai's GitHub Free plan does not offer, so only a non-Actions check app could provide it there; it also needs the `dependabot/**` branch rule (C-2), which gate's settings leave off for both repos (`dependabot_branches = false`) |
| V1-ROL-01 | Weekly rolls for every pin | this PR | commit-pin roller built (`qqroll pins`, `roll-pins.yml`); next: a `qq-pins` roller in infra-config `rollers.toml` and markers on each repo's pins. Rolls open PRs only once the quirq rollers App exists, and land unattended only once auto-merge is turned on (both suraj's); the 4 unattended weeks start then |
| V0-ROL-01 | Toolchain pin roller | #3 | merged; xo-space and innernet now have manifests with pins; done-when waits on toolchains enforcing promotion review (gate #25's `promotion-gate`, merged in gate but not applied yet; auto-merge held off until then) |

Plan and every v0 item: `quirq-ai/infra-config`, `docs/plan.md` and `docs/v0.md`.
