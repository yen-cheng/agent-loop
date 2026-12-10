"""Command-line interface for agent-loop."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .adapters import ADAPTERS, AdapterRequest, get_adapter
from .config import (
    GLOBAL_PROJECTS_DIR,
    build_init_yaml,
    format_config_report,
    global_config_path,
    load_resolved_config,
    resolve_pipeline,
)
from .defaults import BUILTIN_CONFIG, BUILTIN_RUBRICS
from .detect import detect_repo
from .report import parse_id_selection
from .runner import (
    execute_fix_from_run,
    execute_loop,
    execute_resume,
    execute_review_only,
    find_latest_run_dir,
)
from .yaml_mini import dump_yaml

DEFAULT_SKILL_TARGET = Path.home() / ".gemini" / "config" / "skills" / "agent-loop" / "SKILL.md"

TASK_TEMPLATE_README = """\
# Tasks Directory (agent-loop `task` mode)

Each feature task lives in `docs/tasks/<TASK-ID>/`:
- `status.md`: task status & metadata
- `01-prd.md`: goals & acceptance criteria
- `02-tech-spec.md`: concise architecture & module contracts
- `04-dev-handoff.md`: summary of changes & test verification

Run review-fix loop for a task:
```sh
agent-loop run --mode task --task TASK-001
```
"""


def _build_cli_overrides(args: argparse.Namespace) -> dict[str, Any]:
    ov: dict[str, Any] = {}
    if getattr(args, "mode", None):
        ov["mode"] = args.mode
    if getattr(args, "base", None):
        ov.setdefault("project", {})["base_branch"] = args.base
    if getattr(args, "rubric", None):
        ov.setdefault("roles", {}).setdefault("reviewer", {})["rubric"] = args.rubric
    if getattr(args, "reviewer", None):
        ov.setdefault("roles", {}).setdefault("reviewer", {})["adapter"] = args.reviewer
    if getattr(args, "fixer", None):
        ov.setdefault("roles", {}).setdefault("fixer", {})["adapter"] = args.fixer
    if getattr(args, "reviewer_model", None):
        ov.setdefault("roles", {}).setdefault("reviewer", {})["model"] = args.reviewer_model
    if getattr(args, "fixer_model", None):
        ov.setdefault("roles", {}).setdefault("fixer", {})["model"] = args.fixer_model
    if getattr(args, "effort", None):
        ov.setdefault("roles", {}).setdefault("reviewer", {})["effort"] = args.effort
    if getattr(args, "max_rounds", None) is not None:
        ov.setdefault("loop", {})["max_review_rounds"] = args.max_rounds
    if getattr(args, "fast", False):
        ov.setdefault("roles", {}).setdefault("reviewer", {})["effort"] = "low"
    return ov


def _apply_model_shortcuts(resolved_data: dict[str, Any], args: argparse.Namespace) -> None:
    rev = resolved_data["roles"]["reviewer"]
    fix = resolved_data["roles"]["fixer"]
    if getattr(args, "fast", False) and not getattr(args, "reviewer_model", None):
        if rev.get("lightweight_model"):
            rev["model"] = rev["lightweight_model"]
    if getattr(args, "escalate", False):
        if not getattr(args, "fixer_model", None) and fix.get("escalate_model"):
            fix["model"] = fix["escalate_model"]
        if not getattr(args, "reviewer_model", None) and rev.get("escalate_model"):
            rev["model"] = rev["escalate_model"]
            rev["effort"] = "high"


def _add_common_run_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("--cwd", type=Path, default=None, help="Target repository directory (default: current dir)")
    p.add_argument("--mode", choices=["diff", "scope", "task"], default=None, help="Review target mode")
    p.add_argument("--base", default=None, help="Git base branch for diff mode (default: auto-detected)")
    p.add_argument("--task", dest="task_id", default=None, help="Task ID for task mode (docs/tasks/<ID>)")
    p.add_argument("--paths", nargs="+", default=None, help="Specific file/directory paths to focus on")
    p.add_argument("--rubric", default=None, help=f"Built-in ({', '.join(sorted(BUILTIN_RUBRICS))}) or .md path")
    p.add_argument("--reviewer", choices=sorted(ADAPTERS), default=None, help="Override reviewer adapter")
    p.add_argument("--fixer", choices=sorted(ADAPTERS), default=None, help="Override fixer adapter")
    p.add_argument("--reviewer-model", default=None, help="Override reviewer model")
    p.add_argument("--fixer-model", default=None, help="Override fixer model")
    p.add_argument("--effort", choices=["low", "medium", "high"], default=None, help="Reviewer reasoning effort")
    p.add_argument("--fast", action="store_true", help="Use lightweight reviewer model and low effort")
    p.add_argument("--escalate", action="store_true", help="Use escalate models for harder changes")
    p.add_argument("--dry-run", action="store_true", help="Print commands without executing agents")


def cmd_run(args: argparse.Namespace) -> int:
    resolved = load_resolved_config(cwd=args.cwd, cli_overrides=_build_cli_overrides(args))
    _apply_model_shortcuts(resolved.data, args)
    outcome = execute_loop(
        resolved=resolved,
        mode=args.mode,
        task_id=args.task_id,
        paths=args.paths,
        dry_run=args.dry_run,
    )
    print(f"\n[DONE] status={outcome.status} rounds={outcome.rounds_completed} dir={outcome.run_dir}")
    if outcome.status in ("APPROVE", "PAUSED", "DRY_RUN"):
        return 0
    return 2 if outcome.status == "BLOCKED" else 1


def cmd_resume(args: argparse.Namespace) -> int:
    resolved = load_resolved_config(cwd=args.cwd, cli_overrides=_build_cli_overrides(args))
    _apply_model_shortcuts(resolved.data, args)
    if args.run_id:
        run_dir = resolved.runs_dir() / args.run_id
    else:
        found = find_latest_run_dir(resolved)
        if not found:
            sys.exit(f"ERROR: No previous runs found in {resolved.runs_dir()}.")
        run_dir = found

    outcome = execute_resume(resolved=resolved, run_dir=run_dir, dry_run=args.dry_run)
    print(f"\n[DONE] status={outcome.status} rounds={outcome.rounds_completed} dir={outcome.run_dir}")
    if outcome.status in ("APPROVE", "PAUSED", "DRY_RUN"):
        return 0
    return 2 if outcome.status == "BLOCKED" else 1


def cmd_review(args: argparse.Namespace) -> int:
    resolved = load_resolved_config(cwd=args.cwd, cli_overrides=_build_cli_overrides(args))
    _apply_model_shortcuts(resolved.data, args)
    outcome = execute_review_only(
        resolved=resolved,
        mode=args.mode,
        task_id=args.task_id,
        paths=args.paths,
        dry_run=args.dry_run,
    )
    report = outcome.last_report
    print(f"\n[REVIEWED] run_id={outcome.run_dir.name} report={outcome.run_dir / 'latest-review.md'}")
    if report and report.findings:
        print("\nFindings:")
        for f in report.findings:
            loc = f" ({f.file}:{f.line})" if f.file and f.line else (f" ({f.file})" if f.file else "")
            print(f"  #{f.id} [{f.severity}] {f.title}{loc}")
        print(f"\nNext: run `agent-loop fix --only 1,2` (or `agent-loop fix` for all Blocker/Major items).")
    elif report:
        print(f"Verdict: {report.verdict} — {report.summary}")
    return 0


def cmd_fix(args: argparse.Namespace) -> int:
    resolved = load_resolved_config(cwd=args.cwd, cli_overrides=_build_cli_overrides(args))
    _apply_model_shortcuts(resolved.data, args)
    if args.run_id:
        run_dir = resolved.runs_dir() / args.run_id
    else:
        found = find_latest_run_dir(resolved)
        if not found:
            sys.exit(f"ERROR: No previous review runs found in {resolved.runs_dir()}. Run `agent-loop review` first.")
        run_dir = found

    only = parse_id_selection(args.only)
    skip = parse_id_selection(args.skip)
    outcome = execute_fix_from_run(
        resolved=resolved,
        run_dir=run_dir,
        only=only,
        skip=skip,
        include_non_blocking=args.all_findings,
        rereview=not args.no_rereview,
        dry_run=args.dry_run,
    )
    print(f"\n[DONE] status={outcome.status} rounds={outcome.rounds_completed} dir={outcome.run_dir}")
    return 0 if outcome.status in ("APPROVE", "FIXED", "DRY_RUN") else 1


def _ensure_gitignore_entries(repo_root: Path) -> None:
    gi = repo_root / ".gitignore"
    entries = [".agent-loop/runs/", ".agent-loop.local.yaml"]
    existing = gi.read_text(encoding="utf-8") if gi.exists() else ""
    missing = [e for e in entries if e not in existing.splitlines()]
    if not missing:
        return
    prefix = "" if (not existing or existing.endswith("\n")) else "\n"
    block = prefix + "\n# agent-loop local runtime artifacts\n" + "\n".join(missing) + "\n"
    gi.write_text(existing + block, encoding="utf-8")


def cmd_init(args: argparse.Namespace) -> int:
    profile = detect_repo(args.cwd or Path.cwd())
    yaml_text = build_init_yaml(profile, preset=args.preset)

    if args.local:
        GLOBAL_PROJECTS_DIR.mkdir(parents=True, exist_ok=True)
        target = GLOBAL_PROJECTS_DIR / f"{profile.name}.yaml"
    else:
        target = profile.repo_root / ".agent-loop.yaml"

    if target.exists() and not args.force:
        sys.exit(f"Config already exists: {target} (pass --force to overwrite)")

    target.write_text(yaml_text, encoding="utf-8")
    print(f"[OK] Created {target}")
    print(f"     Detected stacks : {', '.join(profile.stacks) or 'generic'}")
    print(f"     Base branch     : {profile.base_branch}")
    print(f"     Verify commands : {profile.verify_commands or '(none detected)'}")

    if not args.local and profile.is_git:
        _ensure_gitignore_entries(profile.repo_root)
        print(f"[OK] Updated {profile.repo_root / '.gitignore'}")

    if args.preset == "full-spec" and not args.local:
        tasks_readme = profile.repo_root / "docs" / "tasks" / "README.md"
        if not tasks_readme.exists():
            tasks_readme.parent.mkdir(parents=True, exist_ok=True)
            tasks_readme.write_text(TASK_TEMPLATE_README, encoding="utf-8")
            print(f"[OK] Created {tasks_readme}")
    return 0


def cmd_config(args: argparse.Namespace) -> int:
    if args.init_global:
        g_path = global_config_path()
        if g_path.exists() and not args.force:
            sys.exit(f"Global config already exists: {g_path} (pass --force to overwrite)")
        g_path.parent.mkdir(parents=True, exist_ok=True)
        fixer_starter = {k: v for k, v in BUILTIN_CONFIG["roles"]["fixer"].items() if k != "allowed_tools"}
        starter = {
            "roles": {
                "reviewer": BUILTIN_CONFIG["roles"]["reviewer"],
                "fixer": fixer_starter,
            },
            "loop": BUILTIN_CONFIG["loop"],
        }
        header = (
            "# Global default configuration for agent-loop\n"
            "# Applies to all repositories; individual projects can override via .agent-loop.yaml\n\n"
        )
        g_path.write_text(header + dump_yaml(starter) + "\n", encoding="utf-8")
        print(f"[OK] Created global config: {g_path}")
        return 0

    resolved = load_resolved_config(cwd=args.cwd)
    print(format_config_report(resolved))
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    resolved = load_resolved_config(cwd=args.cwd)
    stages = resolve_pipeline(resolved)
    roles = resolved.data.get("roles") or {}
    print(f"agent-loop v{__version__}")
    print(f"Repo      : {resolved.profile.repo_root} (stacks: {', '.join(resolved.profile.stacks) or 'generic'})")
    pipe_str = " -> ".join(f"{s['name']}({s['type']})" for s in stages)
    print(f"Pipeline  : {pipe_str}")
    print("Roles     :")
    for rname, rcfg in sorted(roles.items()):
        if isinstance(rcfg, dict):
            print(f"  - {rname:<18} {rcfg.get('adapter', 'claude-cli')} ({rcfg.get('model', 'default')})")
    print(f"Verify    : {resolved.data.get('verify_commands') or '(none)'}")
    print("\nAdapters:")
    for name, adapter in ADAPTERS.items():
        ok, detail = adapter.is_available()
        status = "OK" if ok else "MISSING"
        print(f"  - {name:<18} [{status:<7}] {detail}")

    if not args.live:
        print("\nTip: pass `--live` to run a 1-word smoke test against the configured reviewer & fixer.")
        return 0

    failed = False
    for role_name in ("reviewer", "fixer"):
        rcfg = dict(resolved.data["roles"][role_name])
        adapter_name = str(rcfg["adapter"])
        print(f"\n--- Live Smoke Test: {role_name} ({adapter_name}) ---")
        try:
            res = get_adapter(adapter_name).run(
                AdapterRequest(
                    prompt="Reply with exactly one word: OK",
                    cwd=resolved.profile.repo_root,
                    role_cfg={**rcfg, "use_schema": False},
                    read_only=True,
                    label=f"Check-{role_name}",
                )
            )
            print(f"Output: {res.text.strip()[:120]}")
        except Exception as exc:
            print(f"FAILED: {exc}")
            failed = True
    return 1 if failed else 0


def cmd_install_skill(args: argparse.Namespace) -> int:
    src = Path(__file__).resolve().parent.parent.parent / "skill" / "SKILL.md"
    if not src.exists():
        sys.exit(f"ERROR: Bundled skill file not found at {src}")
    dest: Path = args.dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    print(f"[OK] Installed Antigravity global skill -> {dest}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-loop",
        description="Configurable multi-agent Review <-> Fix workflow orchestrator.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="Run full automated Review -> Fix -> Verify -> Re-review loop")
    _add_common_run_flags(p_run)
    p_run.add_argument("--max-rounds", type=int, default=None, help="Override max review rounds")
    p_run.set_defaults(func=cmd_run)

    p_rev = sub.add_parser("review", help="Run Reviewer only and print numbered findings")
    _add_common_run_flags(p_rev)
    p_rev.set_defaults(func=cmd_review)

    p_fix = sub.add_parser("fix", help="Run Fixer on findings from a prior review run")
    _add_common_run_flags(p_fix)
    p_fix.add_argument("--run", dest="run_id", default=None, help="Specific run ID (default: latest)")
    p_fix.add_argument("--only", default=None, help="Fix only specific finding IDs, e.g. 1,2,4-5")
    p_fix.add_argument("--skip", default=None, help="Skip specific finding IDs, e.g. 3")
    p_fix.add_argument("--all", dest="all_findings", action="store_true", help="Include Minor/Nit findings too")
    p_fix.add_argument("--no-rereview", action="store_true", help="Skip re-review after verification passes")
    p_fix.set_defaults(func=cmd_fix)

    p_res = sub.add_parser("resume", help="Resume a multi-stage pipeline paused at a human gate")
    _add_common_run_flags(p_res)
    p_res.add_argument("--run", dest="run_id", default=None, help="Specific run ID (default: latest)")
    p_res.set_defaults(func=cmd_resume)

    p_init = sub.add_parser("init", help="Create a lightweight project config (.agent-loop.yaml)")
    p_init.add_argument("--cwd", type=Path, default=None, help="Target repository directory")
    p_init.add_argument("--preset", choices=["light", "standard", "multi-review", "full-spec"], default="standard")
    p_init.add_argument("--local", action="store_true", help="Save privately under ~/.config/agent-loop/projects/")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing config")
    p_init.set_defaults(func=cmd_init)

    p_cfg = sub.add_parser("config", help="Inspect merged 4-layer config or initialize global config")
    p_cfg.add_argument("--cwd", type=Path, default=None, help="Target repository directory")
    p_cfg.add_argument("--show", action="store_true", help="Show effective merged configuration with source layers")
    p_cfg.add_argument("--init-global", action="store_true", help="Create ~/.config/agent-loop/config.yaml")
    p_cfg.add_argument("--force", action="store_true", help="Overwrite existing global config")
    p_cfg.set_defaults(func=cmd_config)

    p_chk = sub.add_parser("check", help="Check CLI adapters, detected stack, and optional live smoke test")
    p_chk.add_argument("--cwd", type=Path, default=None, help="Target repository directory")
    p_chk.add_argument("--live", action="store_true", help="Send a 1-word smoke test to reviewer and fixer")
    p_chk.set_defaults(func=cmd_check)

    p_sk = sub.add_parser("install-skill", help="Install global Antigravity SKILL.md into ~/.gemini/config/skills/")
    p_sk.add_argument("--dest", type=Path, default=DEFAULT_SKILL_TARGET, help="Target SKILL.md path")
    p_sk.set_defaults(func=cmd_install_skill)

    return parser


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    code = args.func(args)
    raise SystemExit(code)


if __name__ == "__main__":
    main()
