"""The `qqroll` command line."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from qqroll import __version__


def _commit(args) -> str:
    if args.commit:
        return args.commit
    pin = Path("infra-config.commit")
    if pin.is_file():
        return pin.read_text().strip()
    raise SystemExit("qqroll: pass --commit (the infra-config commit the config came from)")


def _warning(text: str, *, actions: bool) -> str:
    """A warning line; in GitHub Actions an annotation, escaped so data cannot end it or start another."""
    if not actions:
        return f"warning: {text}"
    return "::warning::" + text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _promoted(args):
    """Promotions from --promoted-json (qqtc's output, made elsewhere) or by running qqtc in --toolchains."""
    import os

    from qqroll import promoted

    if args.toolchains and os.environ.get("QQ_ROLLER_TOKEN"):
        raise promoted.PromotedError("with QQ_ROLLER_TOKEN set, pass --promoted-json: qqtc must not run in a "
                                     "process that holds the bot token")
    if args.promoted_json:
        with open(args.promoted_json, encoding="utf-8") as f:
            return promoted.parse_json(f.read(), args.promoted_json)
    return promoted.load(args.toolchains)


def cmd_dependabot(args) -> int:
    from qqroll import dependabot
    from qqroll.config import ConfigError, load, rollers

    try:
        cfg = load(args.infra_config)
        files = dependabot.generate(rollers(cfg, args.infra_config), _commit(args),
                                    backend=cfg.get("org", {}).get("org", {}).get("default_backend", "github"),
                                    slugs=dependabot.github_slugs(cfg))
    except (ConfigError, dependabot.GenerateError) as e:
        print(f"qqroll: {e}", file=sys.stderr)
        return 1
    out = Path(args.out)
    if args.write:
        dependabot.write(out, files)
        print(f"wrote {len(files)} files under {out}")
        return 0
    problems = dependabot.check(out, files)
    for p in problems:
        print(p, file=sys.stderr)
    if problems:
        return 1
    print(f"PASS: {len(files)} generated files match rollers.toml")
    return 0


def cmd_roll(args) -> int:
    """Roll one local manifest in place: the same edit the rotation makes, for people and `qq roll`."""
    from qqroll import promoted, roll
    from qqroll.config import ConfigError, load, toolchain_pins

    try:
        kinds_pins = toolchain_pins(load(args.infra_config)) if args.infra_config else None
        new = _promoted(args)
        with open(args.manifest, encoding="utf-8", newline="") as f:
            text = f.read()
        r = roll.plan(text, new, source=args.manifest, kinds_pins=kinds_pins)
    except (OSError, ConfigError, promoted.PromotedError, roll.ManifestError) as e:
        print(f"qqroll: {e}", file=sys.stderr)
        return 1
    for s in r.skipped:
        print(f"skipped {s}", file=sys.stderr)
    for n in r.notes:
        print(f"note: {n}", file=sys.stderr)
    if r.changed and args.unverified:
        print("warning: --unverified: the new pins' manifests and build provenance were NOT checked",
              file=sys.stderr)
    elif r.changed:
        from qqroll.backends.github import Backend
        bad = sorted({f"{c.new.label}: {why}" for c in r.changes if (why := Backend().verify_promotion(c.new))})
        if bad:
            for b in bad:
                print(f"qqroll: not rolled, a promotion did not verify: {b}", file=sys.stderr)
            return 1
    for c in r.changes:
        print(f"rolled {c}")
    if not r.changed:
        print(f"not rolled ({len(r.skipped)} skipped)" if r.skipped else "toolchain pins are current")
    elif not args.dry_run:
        with open(args.manifest, "w", encoding="utf-8", newline="") as f:
            f.write(r.new_text)
    return 1 if r.skipped else 0  # a skipped pin needs a person; never report it as current


def cmd_rotation(args) -> int:
    """The rotation: roll every repo rollers.toml lists and open roll PRs (V0-ROL-01)."""
    import os

    from qqroll import backends, dependabot, promoted, rotation
    from qqroll.backends import BackendError
    from qqroll.config import ConfigError, load, rollers, toolchain_pins

    token = os.environ.get("QQ_ROLLER_TOKEN") or None
    read_token = token or os.environ.get("QQ_READ_TOKEN") or None  # dry runs read with any token
    if args.apply and not token:
        print("qqroll: --apply needs QQ_ROLLER_TOKEN, the quirq rollers App's token. PRs opened with a "
              "workflow's GITHUB_TOKEN trigger no workflows, so they would never be gated.", file=sys.stderr)
        return 1
    if token and args.toolchains:
        print("qqroll: with QQ_ROLLER_TOKEN set, pass --promoted-json: qqtc must not run in a process that "
              "holds the bot token (a child process can read its parent's environment)", file=sys.stderr)
        return 1
    try:
        cfg = load(args.infra_config)
        new = _promoted(args)
        name = args.backend or cfg.get("org", {}).get("org", {}).get("default_backend", "github")
        backend = backends.load(name, token=token if args.apply else read_token, slugs=dependabot.github_slugs(cfg))
        report = rotation.run(backend, rollers(cfg), new, kinds_pins=toolchain_pins(cfg),
                              promoted_from=args.promoted_from, rollers_commit=args.rollers_commit,
                              apply=args.apply, auto_merge=args.auto_merge,
                              manifests={r["name"]: r["manifest"] for r in cfg.get("repos", {}).get("repo", [])
                                         if "manifest" in r})
    except (OSError, ValueError, ConfigError, promoted.PromotedError, BackendError) as e:
        print(f"qqroll: {e}", file=sys.stderr)
        return 1
    for line in report.lines:
        print(line)
    for w in report.warnings:
        print(_warning(w, actions=os.environ.get("GITHUB_ACTIONS") == "true"), file=sys.stderr)
    return 1 if report.failed else 0


def cmd_pins(args) -> int:
    """Roll the qq-roll-marked commit pins of one local checkout (V1-ROL-01): the rotation's edit."""
    import os

    from qqroll import pins
    from qqroll.backends import BackendError
    from qqroll.backends.github import Backend

    repo = Path(args.repo)
    backend = Backend(token=os.environ.get("QQ_READ_TOKEN") or None)
    try:
        r = pins.plan(pins.tracked_files(repo), backend.branch_head, backend.descends,
                      owners=tuple(args.owner or ["quirq-ai"]),
                      ready=lambda o, n, c: backend.commit_ready(o, n, c, args.min_age_hours))
    except (OSError, BackendError, pins.PinError) as e:
        print(f"qqroll: {e}", file=sys.stderr)
        return 1
    for s in r.skipped:
        print(f"skipped {s}", file=sys.stderr)
    for s in r.held:
        print(f"held {s}", file=sys.stderr)
    for s in r.waiting:
        print(f"waiting {s}", file=sys.stderr)
    for c in r.changes:
        print(f"{'rolled' if args.write else 'stale'} {c}")
    if args.write:
        for path, (_, new) in r.files.items():
            with open(repo / path, "w", encoding="utf-8", newline="") as f:
                f.write(new)
    print(f"{len(r.current)} pins current, {len(r.changes)} {'rolled' if args.write else 'stale'},"
          f" {len(r.skipped)} skipped, {len(r.held)} held, {len(r.waiting)} waiting")
    return 1 if r.skipped or (r.changes and not args.write) else 0


def cmd_pins_rotation(args) -> int:
    """Roll the qq-roll pins of every repo the qq-pins roller lists and open roll PRs (V1-ROL-01)."""
    import os
    import tempfile

    from qqroll import backends, dependabot, pins
    from qqroll.backends import BackendError
    from qqroll.config import ConfigError, load, rollers

    token = os.environ.get("QQ_ROLLER_TOKEN") or None
    if args.apply and not token:
        print("qqroll: --apply needs QQ_ROLLER_TOKEN, the quirq rollers App's token. PRs opened with a "
              "workflow's GITHUB_TOKEN trigger no workflows, so they would never be gated.", file=sys.stderr)
        return 1
    try:
        cfg = load(args.infra_config)
        name = args.backend or cfg.get("org", {}).get("org", {}).get("default_backend", "github")
        backend = backends.load(name, token=token or os.environ.get("QQ_READ_TOKEN") or None,
                                slugs=dependabot.github_slugs(cfg))
        with tempfile.TemporaryDirectory(prefix="qqroll-pins-") as work:
            lines, warnings, _, failed = pins.run(backend, rollers(cfg), workdir=Path(work),
                                                  rollers_commit=args.rollers_commit, apply=args.apply,
                                                  auto_merge=args.auto_merge, owners=(backend.org,))
    except (OSError, ValueError, ConfigError, BackendError) as e:
        print(f"qqroll: {e}", file=sys.stderr)
        return 1
    for line in lines:
        print(line)
    for w in warnings:
        print(_warning(w, actions=os.environ.get("GITHUB_ACTIONS") == "true"), file=sys.stderr)
    return 1 if failed else 0


NO_ROLLER = 3  # `qqroll repos`: the roller is not configured, which is not an error


def cmd_repos(args) -> int:
    """The repos a roller covers, comma-separated: the bot token is scoped to exactly these.
    Exit 3 when rollers.toml has no such roller (nothing to roll), 1 when the config cannot be read."""
    from qqroll import rotation
    from qqroll.config import ConfigError, load, rollers

    try:
        cfg = load(args.infra_config)
    except ConfigError as e:
        print(f"qqroll: {e}", file=sys.stderr)
        return 1
    name = args.roller or rotation.ROLLER
    repos = sorted({repo for r in rollers(cfg) if r["tool"] == "quirq-rollers" and r["name"] == name
                    for repo in r["repos"]})
    if not repos:
        print(f"qqroll: rollers.toml has no quirq-rollers roller named {name!r}", file=sys.stderr)
        return NO_ROLLER
    print(",".join(repos))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="qqroll", description="Rollers for quirq infra (qq).")
    parser.add_argument("--version", action="version", version=f"qqroll {__version__}")
    sub = parser.add_subparsers(dest="command")

    p = sub.add_parser("dependabot", help="generate or check Dependabot config from rollers.toml (V0-ROL-02)")
    p.add_argument("--infra-config", required=True, help="path to a quirq-ai/infra-config checkout")
    p.add_argument("--commit", help="infra-config commit, recorded in the generated files "
                                    "(default: ./infra-config.commit)")
    p.add_argument("--out", default="generated", help="output directory (default: generated)")
    p.add_argument("--write", action="store_true", help="write the files; default is to check them")
    p.set_defaults(func=cmd_dependabot)

    p = sub.add_parser("roll", help="roll one manifest's toolchain pins to promoted digests (V0-ROL-01)")
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--toolchains", help="a quirq-ai/toolchains checkout of main; its qqtc reads promoted.toml")
    src.add_argument("--promoted-json", help="the output of `qqtc promoted-changed` (no base), made elsewhere")
    p.add_argument("--manifest", default="infra/repo.toml", help="manifest to edit in place")
    p.add_argument("--infra-config", help="infra-config checkout; keeps rolls inside its kinds.toml pins")
    p.add_argument("--dry-run", action="store_true", help="report the roll without writing")
    p.add_argument("--unverified", action="store_true",
                   help="skip the registry checks (manifest shape, build provenance); for offline tests only")
    p.set_defaults(func=cmd_roll)

    p = sub.add_parser("rotation", help="roll every repo rollers.toml lists and open roll PRs (V0-ROL-01)")
    p.add_argument("--infra-config", required=True, help="path to a quirq-ai/infra-config checkout")
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--toolchains", help="a quirq-ai/toolchains checkout of main; its qqtc reads promoted.toml")
    src.add_argument("--promoted-json", help="the output of `qqtc promoted-changed` (no base), made elsewhere")
    p.add_argument("--promoted-from", default="an unrecorded commit",
                   help="where the toolchains checkout came from, for the PR body (e.g. quirq-ai/toolchains@<sha>)")
    p.add_argument("--rollers-commit", default="an unrecorded commit", help="this repo's commit, for the PR body")
    p.add_argument("--backend", help="where repos live (default: infra-config org default_backend; "
                                     "github now, launchpad later)")
    p.add_argument("--apply", action="store_true", help="open roll PRs; default is a dry run")
    p.add_argument("--auto-merge", action="store_true",
                   help="turn on auto-merge so a roll lands once the gate passes (default: stop at the PR)")
    p.set_defaults(func=cmd_rotation)

    p = sub.add_parser("repos", help="the repos a quirq-rollers roller covers, comma-separated")
    p.add_argument("--infra-config", required=True, help="path to a quirq-ai/infra-config checkout")
    p.add_argument("--roller", help="the roller's name in rollers.toml (default: toolchains)")
    p.set_defaults(func=cmd_repos)

    p = sub.add_parser("pins", help="check or roll a checkout's qq-roll commit pins (V1-ROL-01)")
    p.add_argument("--repo", default=".", help="a git checkout (default: .)")
    p.add_argument("--owner", action="append", help="owners whose repos may be followed (default: quirq-ai)")
    p.add_argument("--write", action="store_true", help="edit the files; default: report stale pins, exit 1")
    p.add_argument("--min-age-hours", type=int, default=24,
                   help="roll a head only once it is this old and its checks passed (default: 24)")
    p.set_defaults(func=cmd_pins)

    p = sub.add_parser("pins-rotation", help="roll every repo the qq-pins roller lists and open roll PRs")
    p.add_argument("--infra-config", required=True, help="path to a quirq-ai/infra-config checkout")
    p.add_argument("--rollers-commit", default="an unrecorded commit", help="this repo's commit, for the PR body")
    p.add_argument("--backend", help="where repos live (default: infra-config org default_backend)")
    p.add_argument("--apply", action="store_true", help="open roll PRs; default is a dry run")
    p.add_argument("--auto-merge", action="store_true",
                   help="turn on auto-merge so a roll lands once the gate passes (default: stop at the PR)")
    p.set_defaults(func=cmd_pins_rotation)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 2
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
