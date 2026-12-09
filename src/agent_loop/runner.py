"""Core 4-step Review -> Fix -> Deterministic Verify Gate -> Re-review state machine."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .adapters import AdapterRequest, AgentAdapter, invoke_with_fallback
from .config import ResolvedConfig, load_rubric_text
from .defaults import REVIEW_JSON_SCHEMA
from .report import (
    Finding,
    ReviewReport,
    format_findings_for_fixer,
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
    status: str  # APPROVE | BLOCKED | REVIEWED | FIXED | VERIFY_FAILED | DRY_RUN
    run_dir: Path
    rounds_completed: int
    last_report: ReviewReport | None = None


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
            f"Target Scope: Review `{target_paths}` thoroughly against the rubric."
        )
    # Default: diff mode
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


def run_review_once(
    resolved: ResolvedConfig,
    run_dir: Path,
    round_num: int,
    mode: str,
    task_id: str | None = None,
    paths: list[str] | None = None,
    dry_run: bool = False,
    adapter_registry: dict[str, AgentAdapter] | None = None,
) -> ReviewReport:
    reviewer_cfg = dict(resolved.data["roles"]["reviewer"])
    rubric_ref = str(reviewer_cfg.get("rubric", "code-review"))
    rubric_text = load_rubric_text(rubric_ref, resolved.profile.repo_root)
    target_text = _build_target_instructions(resolved, mode=mode, task_id=task_id, paths=paths)

    prev_note = ""
    if round_num > 1:
        prev_md = run_dir / f"round-{round_num - 1:02d}-review.md"
        if prev_md.exists():
            prev_note = (
                f"\nThis is re-review Round {round_num}. Also read `{prev_md}` to verify whether prior "
                f"Blocker/Major items were properly fixed without introducing regressions.\n"
            )

    schema_note = (
        "\nReturn ONLY a valid JSON object matching the provided schema: "
        '{"verdict": "APPROVE"|"CHANGES_REQUESTED", "summary": "...", '
        '"findings": [{"id": 1, "severity": "Blocker"|"Major"|"Minor"|"Nit", '
        '"title": "...", "file": "...", "line": "...", "reason": "...", "fix": "..."}]}.\n'
    )

    prompt = (
        f"You are the independent Reviewer (Round {round_num}) for project `{resolved.profile.name}`.\n\n"
        f"{target_text}\n"
        f"{prev_note}\n"
        f"--- RUBRIC ({rubric_ref}) ---\n{rubric_text}\n"
        f"--- OUTPUT FORMAT ---\n{schema_note}"
    )

    raw_file = run_dir / f"round-{round_num:02d}-review.raw.txt"
    req = AdapterRequest(
        prompt=prompt,
        cwd=resolved.profile.repo_root,
        role_cfg=reviewer_cfg,
        read_only=True,
        output_file=raw_file,
        json_schema=REVIEW_JSON_SCHEMA,
        dry_run=dry_run,
        label=f"Reviewer-R{round_num}",
    )
    res = invoke_with_fallback(req, adapter_registry=adapter_registry)

    if dry_run:
        return ReviewReport(verdict="APPROVE", summary="[DRY RUN]", findings=[], raw_text=res.text)

    report = parse_review_output(res.text)
    json_path = run_dir / f"round-{round_num:02d}-review.json"
    md_path = run_dir / f"round-{round_num:02d}-review.md"
    json_path.write_text(json.dumps(report.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    md_text = render_review_markdown(
        report=report,
        round_num=round_num,
        run_id=run_dir.name,
        rubric=rubric_ref,
        adapter=res.adapter,
        model=str(reviewer_cfg.get("model", "")),
    )
    md_path.write_text(md_text, encoding="utf-8")
    (run_dir / "latest-review.md").write_text(md_text, encoding="utf-8")
    (run_dir / "latest-review.json").write_text(json_path.read_text(encoding="utf-8"), encoding="utf-8")
    return report


def run_fix_with_verify(
    resolved: ResolvedConfig,
    run_dir: Path,
    round_num: int,
    findings: list[Finding],
    mode: str,
    task_id: str | None = None,
    session_id: str = "",
    dry_run: bool = False,
    adapter_registry: dict[str, AgentAdapter] | None = None,
    verify_runner: VerifyRunner = run_verify_commands,
) -> tuple[bool, str]:
    """Run Fixer on selected findings, then run deterministic verify_commands with retries."""
    fixer_cfg = dict(resolved.data["roles"]["fixer"])
    verify_cmds: list[str] = list(resolved.data.get("verify_commands") or [])
    max_retries = int(resolved.data["loop"].get("max_verify_retries", 2))
    ctx_files = resolved.data["project"].get("context_files") or []
    ctx_line = f"Follow project guidelines in: {', '.join(ctx_files)}.\n" if ctx_files else ""
    task_line = f"Update `docs/tasks/{task_id}/04-dev-handoff.md` if present.\n" if mode == "task" and task_id else ""

    findings_text = format_findings_for_fixer(findings)
    review_md = run_dir / f"round-{round_num:02d}-review.md"

    base_prompt = (
        f"You are the Fixer addressing Round {round_num} review findings for project `{resolved.profile.name}`.\n"
        f"{ctx_line}{task_line}"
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
        fix_out = run_dir / f"round-{round_num:02d}-fix-attempt-{attempt}.md"
        req = AdapterRequest(
            prompt=prompt,
            cwd=resolved.profile.repo_root,
            role_cfg=fixer_cfg,
            read_only=False,
            session_id=cur_session,
            output_file=fix_out,
            dry_run=dry_run,
            label=f"Fixer-R{round_num}-A{attempt}",
        )
        res = invoke_with_fallback(req, adapter_registry=adapter_registry)
        cur_session = res.session_id or cur_session
        if dry_run:
            return True, cur_session

        verify = verify_runner(verify_cmds, resolved.profile.repo_root)
        (run_dir / f"round-{round_num:02d}-verify-attempt-{attempt}.log").write_text(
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
            f"\n[VERIFY GATE] Returning failure directly to Fixer (retry {attempt}/{max_retries}, saving Reviewer tokens)...",
            flush=True,
        )
        prompt = (
            f"Verification failed after your previous fix ({verify.summary}).\n"
            f"Fix the failing check(s) below without regressing the original review fixes:\n\n"
            f"```\n{verify.log[-3000:]}\n```"
        )


def execute_review_only(
    resolved: ResolvedConfig,
    mode: str | None = None,
    task_id: str | None = None,
    paths: list[str] | None = None,
    dry_run: bool = False,
    adapter_registry: dict[str, AgentAdapter] | None = None,
) -> LoopOutcome:
    active_mode = mode or str(resolved.data.get("mode", "diff"))
    run_dir = _create_run_dir(resolved)
    report = run_review_once(
        resolved=resolved,
        run_dir=run_dir,
        round_num=1,
        mode=active_mode,
        task_id=task_id,
        paths=paths,
        dry_run=dry_run,
        adapter_registry=adapter_registry,
    )
    meta = {
        "run_id": run_dir.name,
        "mode": active_mode,
        "task_id": task_id or "",
        "paths": paths or [],
        "rounds_completed": 1,
        "fixer_session_id": "",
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
    session_id = str(meta.get("fixer_session_id", ""))

    ok, new_sid = run_fix_with_verify(
        resolved=resolved,
        run_dir=run_dir,
        round_num=cur_round,
        findings=chosen,
        mode=mode,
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
    next_report = run_review_once(
        resolved=resolved,
        run_dir=run_dir,
        round_num=next_round,
        mode=mode,
        task_id=task_id,
        paths=paths,
        dry_run=dry_run,
        adapter_registry=adapter_registry,
    )
    meta["rounds_completed"] = next_round
    meta["status"] = next_report.verdict
    _save_meta(run_dir, meta)
    return LoopOutcome(
        status=next_report.verdict if next_report.verdict == "APPROVE" else "BLOCKED",
        run_dir=run_dir,
        rounds_completed=next_round,
        last_report=next_report,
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
    """Full automated loop: Review -> Fix -> Verify Gate -> Re-review until APPROVE or circuit breaker."""
    active_mode = mode or str(resolved.data.get("mode", "diff"))
    max_rounds = int(resolved.data["loop"].get("max_review_rounds", 2))
    run_dir = _create_run_dir(resolved)
    fixer_session = ""
    last_report: ReviewReport | None = None

    meta: dict[str, Any] = {
        "run_id": run_dir.name,
        "mode": active_mode,
        "task_id": task_id or "",
        "paths": paths or [],
        "max_review_rounds": max_rounds,
        "rounds_completed": 0,
        "fixer_session_id": "",
        "status": "RUNNING",
    }
    _save_meta(run_dir, meta)

    for round_num in range(1, max_rounds + 1):
        print(f"\n=== [agent-loop] Round {round_num}/{max_rounds}: Review ===", flush=True)
        report = run_review_once(
            resolved=resolved,
            run_dir=run_dir,
            round_num=round_num,
            mode=active_mode,
            task_id=task_id,
            paths=paths,
            dry_run=dry_run,
            adapter_registry=adapter_registry,
        )
        last_report = report
        meta["rounds_completed"] = round_num

        if dry_run:
            meta["status"] = "DRY_RUN"
            _save_meta(run_dir, meta)
            return LoopOutcome(status="DRY_RUN", run_dir=run_dir, rounds_completed=round_num, last_report=report)

        print(
            f"[agent-loop] Round {round_num} Verdict: {report.verdict} "
            f"(Blocker={report.blocker_count}, Major={report.major_count}, Total={len(report.findings)})",
            flush=True,
        )
        if report.verdict == "APPROVE":
            meta["status"] = "APPROVE"
            _save_meta(run_dir, meta)
            return LoopOutcome(status="APPROVE", run_dir=run_dir, rounds_completed=round_num, last_report=report)

        if round_num >= max_rounds:
            print(
                f"\n[CIRCUIT BREAKER] Reached max_review_rounds={max_rounds} without APPROVE. "
                f"Escalating to user. Report: {run_dir / 'latest-review.md'}",
                flush=True,
            )
            meta["status"] = "BLOCKED"
            _save_meta(run_dir, meta)
            return LoopOutcome(status="BLOCKED", run_dir=run_dir, rounds_completed=round_num, last_report=report)

        blocking = select_findings(report, include_non_blocking=False)
        print(f"\n=== [agent-loop] Round {round_num}: Fix ({len(blocking)} blocking finding(s)) ===", flush=True)
        ok, fixer_session = run_fix_with_verify(
            resolved=resolved,
            run_dir=run_dir,
            round_num=round_num,
            findings=blocking,
            mode=active_mode,
            task_id=task_id,
            session_id=fixer_session,
            dry_run=dry_run,
            adapter_registry=adapter_registry,
            verify_runner=verify_runner,
        )
        meta["fixer_session_id"] = fixer_session
        if not ok:
            meta["status"] = "VERIFY_FAILED"
            _save_meta(run_dir, meta)
            return LoopOutcome(status="VERIFY_FAILED", run_dir=run_dir, rounds_completed=round_num, last_report=report)

    meta["status"] = "BLOCKED"
    _save_meta(run_dir, meta)
    return LoopOutcome(status="BLOCKED", run_dir=run_dir, rounds_completed=max_rounds, last_report=last_report)
