"""Core multi-role pipeline & Review -> Fix -> Deterministic Verify Gate -> Re-review engine."""

from __future__ import annotations

import json
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .adapters import AdapterRequest, AgentAdapter, invoke_with_fallback
from .config import (
    ResolvedConfig,
    get_role_config,
    load_role_prompt_text,
    load_rubric_text,
    resolve_pipeline,
)
from .defaults import REVIEW_JSON_SCHEMA
from .report import (
    Finding,
    ReviewReport,
    format_findings_for_fixer,
    merge_review_reports,
    parse_review_output,
    render_review_markdown,
    select_findings,
)


@dataclass
class VerifyResult:
    ok: bool
    summary: str
    log: str


@dataclass
class LoopOutcome:
    status: str  # APPROVE | BLOCKED | PAUSED | REVIEWED | FIXED | VERIFY_FAILED | DRY_RUN
    run_dir: Path
    rounds_completed: int
    last_report: ReviewReport | None = None
    paused_message: str = ""


VerifyRunner = Callable[[list[str], Path], VerifyResult]


def run_verify_commands(commands: list[str], cwd: Path) -> VerifyResult:
    """Run deterministic verification commands (typecheck, tests, lint) directly from the orchestrator."""
    if not commands:
        return VerifyResult(ok=True, summary="No verify_commands configured (skipped).", log="")

    logs: list[str] = []
    for cmd in commands:
        print(f"\n[VERIFY] $ {cmd}", flush=True)
        proc = subprocess.run(cmd, cwd=cwd, shell=True, text=True, capture_output=True)
        logs.append(f"$ {cmd}\nexit={proc.returncode}\n--- stdout ---\n{proc.stdout}\n--- stderr ---\n{proc.stderr}\n")
        if proc.returncode != 0:
            tail = (proc.stderr or proc.stdout).strip()[-2500:]
            print(f"[VERIFY] FAILED (exit {proc.returncode}): {cmd}", flush=True)
            return VerifyResult(
                ok=False,
                summary=f"Command failed (exit {proc.returncode}): {cmd}",
                log="\n".join(logs) + f"\n[TAIL]\n{tail}\n",
            )
        print(f"[VERIFY] PASS: {cmd}", flush=True)
    return VerifyResult(ok=True, summary=f"All {len(commands)} verify command(s) passed.", log="\n".join(logs))


def _safe_slug(name: str) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]+", "-", name).strip("-") or "stage"


def _create_run_dir(resolved: ResolvedConfig, run_id: str | None = None) -> Path:
    runs_root = resolved.runs_dir()
    runs_root.mkdir(parents=True, exist_ok=True)
    rid = run_id or datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    run_dir = runs_root / rid
    run_dir.mkdir(parents=True, exist_ok=True)
    return run_dir


def find_latest_run_dir(resolved: ResolvedConfig) -> Path | None:
    runs_root = resolved.runs_dir()
    if not runs_root.exists():
        return None
    dirs = sorted([p for p in runs_root.iterdir() if p.is_dir()], reverse=True)
    return dirs[0] if dirs else None


def _build_target_instructions(
    resolved: ResolvedConfig,
    mode: str,
    task_id: str | None = None,
    paths: list[str] | None = None,
) -> str:
    base_branch = resolved.data["project"].get("base_branch", "main")
    ctx_files = resolved.data["project"].get("context_files") or []
    ctx_line = (
        f"Read project context files if present: {', '.join(ctx_files)}.\n" if ctx_files else ""
    )
    risk = str(resolved.data["project"].get("risk_profile", "")).strip()
    risk_line = f"Project Risk Calibration: {risk}\n" if risk else ""

    if mode == "task":
        if not task_id:
            raise ValueError("`--task <TASK-ID>` is required when mode is 'task'.")
        return (
            f"{ctx_line}{risk_line}"
            f"Target: Task `{task_id}` under `docs/tasks/{task_id}/`.\n"
            f"Read `docs/tasks/{task_id}/01-prd.md`, `02-tech-spec.md`, `04-dev-handoff.md` (if present), "
            f"and inspect `git diff {base_branch}...HEAD` plus uncommitted working-tree changes."
        )
    if mode == "scope":
        target_paths = ", ".join(paths) if paths else "the repository"
        return (
            f"{ctx_line}{risk_line}"
            f"Target Scope: Focus on `{target_paths}`."
        )
    path_clause = f" focused on paths: {', '.join(paths)}" if paths else ""
    return (
        f"{ctx_line}{risk_line}"
        f"Target Diff: Inspect `git diff {base_branch}...HEAD`, staged changes (`git diff --cached`), "
        f"and unstaged changes (`git diff`){path_clause}. If working tree and branch diff are empty, "
        f"inspect the latest commit (`git show HEAD`)."
    )


def _save_meta(run_dir: Path, meta: dict[str, Any]) -> None:
    (run_dir / "run-meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _load_meta(run_dir: Path) -> dict[str, Any]:
    path = run_dir / "run-meta.json"
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def run_role_once(
    resolved: ResolvedConfig,
    run_dir: Path,
    role_name: str,
    stage_label: str,
    mode: str,
    task_id: str | None = None,
    paths: list[str] | None = None,
    stage_prompt: str = "",
    session_id: str = "",
    dry_run: bool = False,
    adapter_registry: dict[str, AgentAdapter] | None = None,
) -> tuple[str, str]:
    """Execute a single named role stage (e.g. architect, coder, doc_writer)."""
    role_cfg = get_role_config(resolved, role_name, default_read_only=False)
    role_instructions = load_role_prompt_text(role_cfg, resolved.profile.repo_root)
    target_text = _build_target_instructions(resolved, mode=mode, task_id=task_id, paths=paths)

    parts = [
        f"You are acting as role `{role_name}` (stage `{stage_label}`) for project `{resolved.profile.name}`.",
        target_text,
    ]
    if role_instructions:
        parts.append(f"--- ROLE INSTRUCTIONS ({role_name}) ---\n{role_instructions}")
    if stage_prompt.strip():
        parts.append(f"--- STAGE GOAL ---\n{stage_prompt.strip()}")
    parts.append("Do NOT run `git push` unless explicitly requested. Summarize your output concisely when finished.")

    out_file = run_dir / f"{_safe_slug(stage_label)}-{_safe_slug(role_name)}.md"
    req = AdapterRequest(
        prompt="\n\n".join(parts),
        cwd=resolved.profile.repo_root,
        role_cfg=role_cfg,
        read_only=bool(role_cfg.get("read_only", False)),
        session_id=session_id,
        output_file=out_file,
        dry_run=dry_run,
        label=f"{stage_label}:{role_name}",
    )
    res = invoke_with_fallback(req, adapter_registry=adapter_registry)
    return res.text, res.session_id or session_id


def run_review_once(
    resolved: ResolvedConfig,
    run_dir: Path,
    round_num: int,
    mode: str,
    role_name: str = "reviewer",
    file_prefix: str = "",
    task_id: str | None = None,
    paths: list[str] | None = None,
    role_sessions: dict[str, str] | None = None,
    dry_run: bool = False,
    adapter_registry: dict[str, AgentAdapter] | None = None,
) -> tuple[ReviewReport, str, str, str]:
    """Run a single named reviewer role and return (report, rubric_ref, adapter_name, model)."""
    reviewer_cfg = get_role_config(resolved, role_name, default_read_only=True)
    rubric_ref = str(reviewer_cfg.get("rubric", "code-review"))
    rubric_text = load_rubric_text(rubric_ref, resolved.profile.repo_root)
    role_instructions = load_role_prompt_text(reviewer_cfg, resolved.profile.repo_root)
    target_text = _build_target_instructions(resolved, mode=mode, task_id=task_id, paths=paths)

    prev_note = ""
    if round_num > 1:
        prev_md = run_dir / f"{file_prefix}round-{round_num - 1:02d}-review.md"
        if prev_md.exists():
            prev_note = (
                f"\nThis is re-review Round {round_num}. Also read `{prev_md}` to verify whether prior "
                f"Blocker/Major items were properly fixed without introducing regressions.\n"
            )

    role_block = f"\n--- ROLE INSTRUCTIONS ({role_name}) ---\n{role_instructions}\n" if role_instructions else ""
    schema_note = (
        "\nReturn ONLY a valid JSON object matching the provided schema: "
        '{"verdict": "APPROVE"|"CHANGES_REQUESTED", "summary": "...", '
        '"findings": [{"id": 1, "severity": "Blocker"|"Major"|"Minor"|"Nit", '
        '"title": "...", "file": "...", "line": "...", "reason": "...", "fix": "..."}]}.\n'
    )

    prompt = (
        f"You are the independent Reviewer `{role_name}` (Round {round_num}) for project `{resolved.profile.name}`.\n\n"
        f"{target_text}\n"
        f"{prev_note}"
        f"{role_block}\n"
        f"--- RUBRIC ({rubric_ref}) ---\n{rubric_text}\n"
        f"--- OUTPUT FORMAT ---\n{schema_note}"
    )

    suffix = f"-{_safe_slug(role_name)}" if role_name != "reviewer" else ""
    raw_file = run_dir / f"{file_prefix}round-{round_num:02d}-review{suffix}.raw.txt"
    resume_enabled = bool(reviewer_cfg.get("resume_session", False))
    prior_sid = (role_sessions or {}).get(role_name, "") if resume_enabled else ""
    req = AdapterRequest(
        prompt=prompt,
        cwd=resolved.profile.repo_root,
        role_cfg=reviewer_cfg,
        read_only=True,
        session_id=prior_sid,
        output_file=raw_file,
        json_schema=REVIEW_JSON_SCHEMA,
        dry_run=dry_run,
        label=f"{role_name}-R{round_num}",
    )
    res = invoke_with_fallback(req, adapter_registry=adapter_registry)
    if resume_enabled and role_sessions is not None and (res.session_id or prior_sid):
        role_sessions[role_name] = res.session_id or prior_sid
    model = str(reviewer_cfg.get("model", ""))

    if dry_run:
        return ReviewReport(verdict="APPROVE", summary="[DRY RUN]", findings=[], raw_text=res.text), rubric_ref, res.adapter, model

    report = parse_review_output(res.text)
    if role_name != "reviewer":
        per_json = run_dir / f"{file_prefix}round-{round_num:02d}-review-{_safe_slug(role_name)}.json"
        per_md = run_dir / f"{file_prefix}round-{round_num:02d}-review-{_safe_slug(role_name)}.md"
        per_json.write_text(json.dumps(report.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        per_md.write_text(
            render_review_markdown(report, round_num, run_dir.name, rubric_ref, res.adapter, model, [role_name]),
            encoding="utf-8",
        )
    return report, rubric_ref, res.adapter, model


def run_review_panel(
    resolved: ResolvedConfig,
    run_dir: Path,
    round_num: int,
    mode: str,
    reviewer_roles: list[str],
    file_prefix: str = "",
    parallel: bool = True,
    task_id: str | None = None,
    paths: list[str] | None = None,
    role_sessions: dict[str, str] | None = None,
    dry_run: bool = False,
    adapter_registry: dict[str, AgentAdapter] | None = None,
) -> ReviewReport:
    """Run 1 or N reviewer roles (optionally in parallel), merge findings, and write unified reports."""
    roles = reviewer_roles or ["reviewer"]

    def _run_one(rname: str) -> tuple[str, ReviewReport, str, str, str]:
        rep, rub, adp, mod = run_review_once(
            resolved=resolved,
            run_dir=run_dir,
            round_num=round_num,
            mode=mode,
            role_name=rname,
            file_prefix=file_prefix,
            task_id=task_id,
            paths=paths,
            role_sessions=role_sessions,
            dry_run=dry_run,
            adapter_registry=adapter_registry,
        )
        return rname, rep, rub, adp, mod

    if parallel and len(roles) > 1 and not dry_run:
        with ThreadPoolExecutor(max_workers=len(roles)) as pool:
            results = list(pool.map(_run_one, roles))
    else:
        results = [_run_one(r) for r in roles]

    if dry_run:
        return ReviewReport(verdict="APPROVE", summary="[DRY RUN]", findings=[])

    merged = merge_review_reports([(rname, rep) for rname, rep, _, _, _ in results])
    rubrics = ", ".join(dict.fromkeys(rub for _, _, rub, _, _ in results))
    adapters = ", ".join(dict.fromkeys(adp for _, _, _, adp, _ in results))
    models = ", ".join(dict.fromkeys(mod for _, _, _, _, mod in results))

    json_path = run_dir / f"{file_prefix}round-{round_num:02d}-review.json"
    md_path = run_dir / f"{file_prefix}round-{round_num:02d}-review.md"
    json_path.write_text(json.dumps(merged.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    md_text = render_review_markdown(
        report=merged,
        round_num=round_num,
        run_id=run_dir.name,
        rubric=rubrics,
        adapter=adapters,
        model=models,
        reviewers=roles,
    )
    md_path.write_text(md_text, encoding="utf-8")
    (run_dir / "latest-review.md").write_text(md_text, encoding="utf-8")
    (run_dir / "latest-review.json").write_text(json_path.read_text(encoding="utf-8"), encoding="utf-8")
    return merged


def run_fix_with_verify(
    resolved: ResolvedConfig,
    run_dir: Path,
    round_num: int,
    findings: list[Finding],
    mode: str,
    fixer_role: str = "fixer",
    file_prefix: str = "",
    run_verify: bool = True,
    task_id: str | None = None,
    session_id: str = "",
    dry_run: bool = False,
    adapter_registry: dict[str, AgentAdapter] | None = None,
    verify_runner: VerifyRunner = run_verify_commands,
) -> tuple[bool, str]:
    """Run Fixer on selected findings, then run deterministic verify_commands with retries."""
    fixer_cfg = get_role_config(resolved, fixer_role, default_read_only=False)
    role_instructions = load_role_prompt_text(fixer_cfg, resolved.profile.repo_root)
    verify_cmds: list[str] = list(resolved.data.get("verify_commands") or []) if run_verify else []
    max_retries = int(resolved.data["loop"].get("max_verify_retries", 2))
    ctx_files = resolved.data["project"].get("context_files") or []
    ctx_line = f"Follow project guidelines in: {', '.join(ctx_files)}.\n" if ctx_files else ""
    task_line = f"Update `docs/tasks/{task_id}/04-dev-handoff.md` if present.\n" if mode == "task" and task_id else ""
    role_block = f"\n--- ROLE INSTRUCTIONS ({fixer_role}) ---\n{role_instructions}\n" if role_instructions else ""

    findings_text = format_findings_for_fixer(findings)
    review_md = run_dir / f"{file_prefix}round-{round_num:02d}-review.md"

    base_prompt = (
        f"You are `{fixer_role}` addressing Round {round_num} review findings for project `{resolved.profile.name}`.\n"
        f"{ctx_line}{task_line}{role_block}"
        f"Full review report: `{review_md}`.\n\n"
        f"Address ONLY the following approved findings thoroughly, keeping changes minimal and clean:\n\n"
        f"{findings_text}\n\n"
        f"Do NOT commit changes unless explicitly asked. Summarize each fix concisely when done."
    )

    cur_session = session_id
    attempt = 0
    prompt = base_prompt
    while True:
        attempt += 1
        fix_out = run_dir / f"{file_prefix}round-{round_num:02d}-fix-attempt-{attempt}.md"
        req = AdapterRequest(
            prompt=prompt,
            cwd=resolved.profile.repo_root,
            role_cfg=fixer_cfg,
            read_only=False,
            session_id=cur_session,
            output_file=fix_out,
            dry_run=dry_run,
            label=f"{fixer_role}-R{round_num}-A{attempt}",
        )
        res = invoke_with_fallback(req, adapter_registry=adapter_registry)
        cur_session = res.session_id or cur_session
        if dry_run:
            return True, cur_session

        if not run_verify:
            return True, cur_session

        verify = verify_runner(verify_cmds, resolved.profile.repo_root)
        (run_dir / f"{file_prefix}round-{round_num:02d}-verify-attempt-{attempt}.log").write_text(
            verify.log or verify.summary, encoding="utf-8"
        )
        if verify.ok:
            return True, cur_session

        if attempt > max_retries:
            print(
                f"\n[VERIFY GATE] Exhausted {max_retries} retry attempt(s). Stopping before re-review.",
                flush=True,
            )
            return False, cur_session

        print(
            f"\n[VERIFY GATE] Returning failure directly to {fixer_role} (retry {attempt}/{max_retries}, saving Reviewer tokens)...",
            flush=True,
        )
        prompt = (
            f"Verification failed after your previous fix ({verify.summary}).\n"
            f"Fix the failing check(s) below without regressing the original review fixes:\n\n"
            f"```\n{verify.log[-3000:]}\n```"
        )


def _default_review_stage(resolved: ResolvedConfig) -> dict[str, Any]:
    stages = resolve_pipeline(resolved)
    for st in stages:
        if st["type"] == "review_loop":
            return st
    return {
        "name": "review-fix",
        "type": "review_loop",
        "reviewers": ["reviewer"],
        "fixer": "fixer",
        "verify": True,
        "max_rounds": int(resolved.data["loop"].get("max_review_rounds", 2)),
        "parallel": True,
    }


def execute_review_only(
    resolved: ResolvedConfig,
    mode: str | None = None,
    task_id: str | None = None,
    paths: list[str] | None = None,
    dry_run: bool = False,
    adapter_registry: dict[str, AgentAdapter] | None = None,
) -> LoopOutcome:
    active_mode = mode or str(resolved.data.get("mode", "diff"))
    stage = _default_review_stage(resolved)
    reviewers = list(stage["reviewers"])
    run_dir = _create_run_dir(resolved)
    role_sessions: dict[str, str] = {}
    report = run_review_panel(
        resolved=resolved,
        run_dir=run_dir,
        round_num=1,
        mode=active_mode,
        reviewer_roles=reviewers,
        parallel=bool(stage.get("parallel", True)),
        task_id=task_id,
        paths=paths,
        role_sessions=role_sessions,
        dry_run=dry_run,
        adapter_registry=adapter_registry,
    )
    meta = {
        "run_id": run_dir.name,
        "mode": active_mode,
        "task_id": task_id or "",
        "paths": paths or [],
        "reviewers": reviewers,
        "fixer_role": str(stage.get("fixer", "fixer")),
        "rounds_completed": 1,
        "fixer_session_id": "",
        "role_sessions": role_sessions,
        "status": "DRY_RUN" if dry_run else report.verdict,
    }
    _save_meta(run_dir, meta)
    return LoopOutcome(
        status="DRY_RUN" if dry_run else "REVIEWED",
        run_dir=run_dir,
        rounds_completed=1,
        last_report=report,
    )


def execute_fix_from_run(
    resolved: ResolvedConfig,
    run_dir: Path,
    only: set[int] | None = None,
    skip: set[int] | None = None,
    include_non_blocking: bool = False,
    rereview: bool = True,
    dry_run: bool = False,
    adapter_registry: dict[str, AgentAdapter] | None = None,
    verify_runner: VerifyRunner = run_verify_commands,
) -> LoopOutcome:
    """Two-phase human gate: fix only selected findings from a prior review run, then optionally re-review."""
    meta = _load_meta(run_dir)
    latest_json = run_dir / "latest-review.json"
    if not latest_json.exists():
        raise FileNotFoundError(f"No latest-review.json found in {run_dir}. Run `agent-loop review` first.")

    report = parse_review_output(latest_json.read_text(encoding="utf-8"))
    chosen = select_findings(report, only=only, skip=skip, include_non_blocking=include_non_blocking)
    if not chosen:
        print("[agent-loop] No findings matched your selection. Nothing to fix.")
        return LoopOutcome(status="APPROVE", run_dir=run_dir, rounds_completed=int(meta.get("rounds_completed", 1)), last_report=report)

    cur_round = int(meta.get("rounds_completed", 1))
    mode = str(meta.get("mode", resolved.data.get("mode", "diff")))
    task_id = str(meta.get("task_id", "")) or None
    paths = meta.get("paths") or None
    reviewers = list(meta.get("reviewers") or _default_review_stage(resolved)["reviewers"])
    fixer_role = str(meta.get("fixer_role") or _default_review_stage(resolved).get("fixer", "fixer"))
    session_id = str(meta.get("fixer_session_id", ""))

    ok, new_sid = run_fix_with_verify(
        resolved=resolved,
        run_dir=run_dir,
        round_num=cur_round,
        findings=chosen,
        mode=mode,
        fixer_role=fixer_role,
        task_id=task_id,
        session_id=session_id,
        dry_run=dry_run,
        adapter_registry=adapter_registry,
        verify_runner=verify_runner,
    )
    meta["fixer_session_id"] = new_sid
    if dry_run:
        meta["status"] = "DRY_RUN"
        _save_meta(run_dir, meta)
        return LoopOutcome(status="DRY_RUN", run_dir=run_dir, rounds_completed=cur_round, last_report=report)

    if not ok:
        meta["status"] = "VERIFY_FAILED"
        _save_meta(run_dir, meta)
        return LoopOutcome(status="VERIFY_FAILED", run_dir=run_dir, rounds_completed=cur_round, last_report=report)

    if not rereview:
        meta["status"] = "FIXED"
        _save_meta(run_dir, meta)
        return LoopOutcome(status="FIXED", run_dir=run_dir, rounds_completed=cur_round, last_report=report)

    next_round = cur_round + 1
    role_sessions: dict[str, str] = dict(meta.get("role_sessions") or {})
    next_report = run_review_panel(
        resolved=resolved,
        run_dir=run_dir,
        round_num=next_round,
        mode=mode,
        reviewer_roles=reviewers,
        task_id=task_id,
        paths=paths,
        role_sessions=role_sessions,
        dry_run=dry_run,
        adapter_registry=adapter_registry,
    )
    meta["role_sessions"] = role_sessions
    meta["rounds_completed"] = next_round
    meta["status"] = next_report.verdict
    _save_meta(run_dir, meta)
    return LoopOutcome(
        status=next_report.verdict if next_report.verdict == "APPROVE" else "BLOCKED",
        run_dir=run_dir,
        rounds_completed=next_round,
        last_report=next_report,
    )


def _execute_pipeline_from(
    resolved: ResolvedConfig,
    run_dir: Path,
    meta: dict[str, Any],
    start_stage_index: int,
    dry_run: bool = False,
    adapter_registry: dict[str, AgentAdapter] | None = None,
    verify_runner: VerifyRunner = run_verify_commands,
) -> LoopOutcome:
    stages = resolve_pipeline(resolved)
    multi_stage = len(stages) > 1
    active_mode = str(meta.get("mode", resolved.data.get("mode", "diff")))
    task_id = str(meta.get("task_id", "")) or None
    paths = meta.get("paths") or None
    role_sessions: dict[str, str] = dict(meta.get("role_sessions") or {})
    total_rounds = int(meta.get("rounds_completed", 0))
    last_report: ReviewReport | None = None

    for idx in range(start_stage_index, len(stages)):
        stage = stages[idx]
        stype = stage["type"]
        sname = stage["name"]
        file_prefix = f"stage-{idx + 1:02d}-{_safe_slug(sname)}-" if multi_stage else ""

        if stype == "run":
            role_name = str(stage["role"])
            print(f"\n=== [agent-loop] Stage {idx + 1}/{len(stages)} ({sname}): Run `{role_name}` ===", flush=True)
            _, new_sid = run_role_once(
                resolved=resolved,
                run_dir=run_dir,
                role_name=role_name,
                stage_label=f"stage-{idx + 1:02d}-{sname}",
                mode=active_mode,
                task_id=task_id,
                paths=paths,
                stage_prompt=str(stage.get("prompt", "")),
                session_id=role_sessions.get(role_name, ""),
                dry_run=dry_run,
                adapter_registry=adapter_registry,
            )
            role_sessions[role_name] = new_sid
            meta["role_sessions"] = role_sessions
            if not dry_run and stage.get("verify", False):
                verify = verify_runner(list(resolved.data.get("verify_commands") or []), resolved.profile.repo_root)
                (run_dir / f"{file_prefix}verify.log").write_text(verify.log or verify.summary, encoding="utf-8")
                if not verify.ok:
                    meta["status"] = "VERIFY_FAILED"
                    meta["next_stage_index"] = idx
                    _save_meta(run_dir, meta)
                    return LoopOutcome(status="VERIFY_FAILED", run_dir=run_dir, rounds_completed=total_rounds, last_report=last_report)
            meta["next_stage_index"] = idx + 1
            _save_meta(run_dir, meta)
            continue

        if stype == "verify":
            cmds = list(stage.get("commands") or resolved.data.get("verify_commands") or [])
            print(f"\n=== [agent-loop] Stage {idx + 1}/{len(stages)} ({sname}): Verify ===", flush=True)
            if not dry_run:
                verify = verify_runner(cmds, resolved.profile.repo_root)
                (run_dir / f"{file_prefix}verify.log").write_text(verify.log or verify.summary, encoding="utf-8")
                if not verify.ok:
                    meta["status"] = "VERIFY_FAILED"
                    meta["next_stage_index"] = idx
                    _save_meta(run_dir, meta)
                    return LoopOutcome(status="VERIFY_FAILED", run_dir=run_dir, rounds_completed=total_rounds, last_report=last_report)
            meta["next_stage_index"] = idx + 1
            _save_meta(run_dir, meta)
            continue

        if stype == "gate":
            msg = str(stage.get("message", "Human confirmation required before continuing."))
            print(f"\n=== [PAUSED AT HUMAN GATE] Stage {idx + 1}/{len(stages)} ({sname}) ===", flush=True)
            print(f"Message: {msg}", flush=True)
            print(f"Resume : agent-loop resume --run {run_dir.name}", flush=True)
            meta["status"] = "PAUSED"
            meta["next_stage_index"] = idx + 1
            meta["paused_message"] = msg
            _save_meta(run_dir, meta)
            return LoopOutcome(
                status="DRY_RUN" if dry_run else "PAUSED",
                run_dir=run_dir,
                rounds_completed=total_rounds,
                last_report=last_report,
                paused_message=msg,
            )

        if stype == "review_loop":
            reviewers = list(stage["reviewers"])
            fixer_role = str(stage["fixer"])
            max_rounds = int(stage.get("max_rounds", resolved.data["loop"].get("max_review_rounds", 2)))
            do_verify = bool(stage.get("verify", True))
            parallel = bool(stage.get("parallel", True))

            for round_num in range(1, max_rounds + 1):
                rev_label = ", ".join(reviewers)
                print(
                    f"\n=== [agent-loop] Round {round_num}/{max_rounds}: Review ({rev_label}) ===",
                    flush=True,
                )
                report = run_review_panel(
                    resolved=resolved,
                    run_dir=run_dir,
                    round_num=round_num,
                    mode=active_mode,
                    reviewer_roles=reviewers,
                    file_prefix=file_prefix,
                    parallel=parallel,
                    task_id=task_id,
                    paths=paths,
                    role_sessions=role_sessions,
                    dry_run=dry_run,
                    adapter_registry=adapter_registry,
                )
                meta["role_sessions"] = role_sessions
                last_report = report
                total_rounds += 1
                meta["rounds_completed"] = total_rounds

                if dry_run:
                    meta["status"] = "DRY_RUN"
                    _save_meta(run_dir, meta)
                    return LoopOutcome(status="DRY_RUN", run_dir=run_dir, rounds_completed=total_rounds, last_report=report)

                print(
                    f"[agent-loop] Round {round_num} Verdict: {report.verdict} "
                    f"(Blocker={report.blocker_count}, Major={report.major_count}, Total={len(report.findings)})",
                    flush=True,
                )
                if report.verdict == "APPROVE":
                    break

                if round_num >= max_rounds:
                    print(
                        f"\n[CIRCUIT BREAKER] Stage `{sname}` reached max_rounds={max_rounds} without APPROVE. "
                        f"Escalating to user. Report: {run_dir / 'latest-review.md'}",
                        flush=True,
                    )
                    meta["status"] = "BLOCKED"
                    meta["next_stage_index"] = idx
                    _save_meta(run_dir, meta)
                    return LoopOutcome(status="BLOCKED", run_dir=run_dir, rounds_completed=total_rounds, last_report=report)

                blocking = select_findings(report, include_non_blocking=False)
                print(
                    f"\n=== [agent-loop] Round {round_num}: Fix via `{fixer_role}` ({len(blocking)} blocking finding(s)) ===",
                    flush=True,
                )
                ok, new_sid = run_fix_with_verify(
                    resolved=resolved,
                    run_dir=run_dir,
                    round_num=round_num,
                    findings=blocking,
                    mode=active_mode,
                    fixer_role=fixer_role,
                    file_prefix=file_prefix,
                    run_verify=do_verify,
                    task_id=task_id,
                    session_id=role_sessions.get(fixer_role, ""),
                    dry_run=dry_run,
                    adapter_registry=adapter_registry,
                    verify_runner=verify_runner,
                )
                role_sessions[fixer_role] = new_sid
                meta["role_sessions"] = role_sessions
                meta["fixer_session_id"] = new_sid
                if not ok:
                    meta["status"] = "VERIFY_FAILED"
                    meta["next_stage_index"] = idx
                    _save_meta(run_dir, meta)
                    return LoopOutcome(status="VERIFY_FAILED", run_dir=run_dir, rounds_completed=total_rounds, last_report=report)

            meta["next_stage_index"] = idx + 1
            _save_meta(run_dir, meta)

    meta["status"] = "DRY_RUN" if dry_run else "APPROVE"
    _save_meta(run_dir, meta)
    return LoopOutcome(
        status="DRY_RUN" if dry_run else "APPROVE",
        run_dir=run_dir,
        rounds_completed=total_rounds,
        last_report=last_report,
    )


def execute_loop(
    resolved: ResolvedConfig,
    mode: str | None = None,
    task_id: str | None = None,
    paths: list[str] | None = None,
    dry_run: bool = False,
    adapter_registry: dict[str, AgentAdapter] | None = None,
    verify_runner: VerifyRunner = run_verify_commands,
) -> LoopOutcome:
    """Run the full configured pipeline (defaults to 2-role Review <-> Fix loop when pipeline is omitted)."""
    active_mode = mode or str(resolved.data.get("mode", "diff"))
    run_dir = _create_run_dir(resolved)
    meta: dict[str, Any] = {
        "run_id": run_dir.name,
        "mode": active_mode,
        "task_id": task_id or "",
        "paths": paths or [],
        "rounds_completed": 0,
        "next_stage_index": 0,
        "fixer_session_id": "",
        "role_sessions": {},
        "status": "RUNNING",
    }
    _save_meta(run_dir, meta)
    return _execute_pipeline_from(
        resolved=resolved,
        run_dir=run_dir,
        meta=meta,
        start_stage_index=0,
        dry_run=dry_run,
        adapter_registry=adapter_registry,
        verify_runner=verify_runner,
    )


def execute_resume(
    resolved: ResolvedConfig,
    run_dir: Path,
    dry_run: bool = False,
    adapter_registry: dict[str, AgentAdapter] | None = None,
    verify_runner: VerifyRunner = run_verify_commands,
) -> LoopOutcome:
    """Resume a multi-stage pipeline paused at a human gate (or stopped stage)."""
    meta = _load_meta(run_dir)
    if not meta:
        raise FileNotFoundError(f"No run-meta.json found in {run_dir}.")
    start_idx = int(meta.get("next_stage_index", 0))
    meta["status"] = "RUNNING"
    _save_meta(run_dir, meta)
    return _execute_pipeline_from(
        resolved=resolved,
        run_dir=run_dir,
        meta=meta,
        start_stage_index=start_idx,
        dry_run=dry_run,
        adapter_registry=adapter_registry,
        verify_runner=verify_runner,
    )
