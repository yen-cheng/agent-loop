"""End-to-end tests for the 4-step review-fix state machine, verify gate, fallback, and circuit breaker."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from agent_loop.adapters import AdapterRequest, AdapterResult, QuotaExceededError
from agent_loop.config import load_resolved_config
from agent_loop.runner import VerifyResult, execute_fix_from_run, execute_loop, execute_resume, execute_review_only


class FakeAdapter:
    def __init__(self, name: str, script: list[Any]) -> None:
        self.name = name
        self._script = list(script)
        self.calls: list[AdapterRequest] = []

    def is_available(self) -> tuple[bool, str]:
        return True, "fake"

    def run(self, req: AdapterRequest) -> AdapterResult:
        self.calls.append(req)
        item = self._script.pop(0)
        if isinstance(item, Exception):
            raise item
        text, sid = item if isinstance(item, tuple) else (item, "")
        if req.output_file:
            req.output_file.parent.mkdir(parents=True, exist_ok=True)
            req.output_file.write_text(text, encoding="utf-8")
        return AdapterResult(text=text, session_id=sid, adapter=self.name)


def _review_json(verdict: str, findings: list[dict[str, Any]]) -> str:
    return json.dumps({"verdict": verdict, "summary": f"Summary: {verdict}", "findings": findings})


class TestRunnerStateMachine(unittest.TestCase):
    def _make_repo(self, tmp: str) -> Path:
        repo = Path(tmp) / "demo-repo"
        repo.mkdir()
        (repo / ".agent-loop.yaml").write_text(
            "verify_commands:\n  - echo ok\nloop:\n  max_review_rounds: 2\n  max_verify_retries: 2\n",
            encoding="utf-8",
        )
        return repo

    def test_verify_gate_retries_fixer_without_wasting_reviewer_round(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._make_repo(tmp)
            reviewer = FakeAdapter(
                "codex-cli",
                [
                    _review_json(
                        "CHANGES_REQUESTED",
                        [{"id": 1, "severity": "Blocker", "title": "Bug A", "file": "a.py", "line": "5", "reason": "bad", "fix": "fix"}],
                    ),
                    _review_json("APPROVE", []),
                ],
            )
            fixer = FakeAdapter("claude-cli", [("Attempt 1 fix", "sid-123"), ("Attempt 2 fix", "sid-123")])
            verify_outcomes = [
                VerifyResult(ok=False, summary="pytest failed", log="AssertionError: expected 2"),
                VerifyResult(ok=True, summary="all passed", log="OK"),
            ]

            def fake_verify(_cmds: list[str], _cwd: Path) -> VerifyResult:
                return verify_outcomes.pop(0)

            with mock.patch.dict(os.environ, {"AGENT_LOOP_CONFIG": str(Path(tmp) / "missing.yaml")}):
                resolved = load_resolved_config(cwd=repo)

            outcome = execute_loop(
                resolved=resolved,
                adapter_registry={"codex-cli": reviewer, "claude-cli": fixer},
                verify_runner=fake_verify,
            )
            self.assertEqual(outcome.status, "APPROVE")
            self.assertEqual(outcome.rounds_completed, 2)
            self.assertEqual(len(reviewer.calls), 2)
            self.assertEqual(len(fixer.calls), 2)
            # Second fixer attempt resumed the same session and got verify error log
            self.assertEqual(fixer.calls[1].session_id, "sid-123")
            self.assertIn("AssertionError", fixer.calls[1].prompt)
            # Non-overwriting round history preserved
            self.assertTrue((outcome.run_dir / "round-01-review.md").exists())
            self.assertTrue((outcome.run_dir / "round-02-review.md").exists())

    def test_circuit_breaker_and_quota_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._make_repo(tmp)
            blocking = _review_json(
                "CHANGES_REQUESTED",
                [{"id": 1, "severity": "Major", "title": "Still broken", "file": "b.py", "line": "1", "reason": "x", "fix": "y"}],
            )
            reviewer = FakeAdapter("codex-cli", [blocking, blocking])
            fixer = FakeAdapter("claude-cli", [QuotaExceededError("429 limit", session_id="sid-q")])
            fallback = FakeAdapter("antigravity-conv", [("Fallback fixed", "conv-99")])

            with mock.patch.dict(os.environ, {"AGENT_LOOP_CONFIG": str(Path(tmp) / "missing.yaml")}):
                resolved = load_resolved_config(cwd=repo)

            outcome = execute_loop(
                resolved=resolved,
                adapter_registry={"codex-cli": reviewer, "claude-cli": fixer, "antigravity-conv": fallback},
                verify_runner=lambda _c, _d: VerifyResult(ok=True, summary="ok", log=""),
            )
            self.assertEqual(outcome.status, "BLOCKED")
            self.assertEqual(outcome.rounds_completed, 2)
            self.assertEqual(len(fallback.calls), 1)

    def test_two_phase_review_and_selective_fix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._make_repo(tmp)
            reviewer = FakeAdapter(
                "codex-cli",
                [
                    _review_json(
                        "CHANGES_REQUESTED",
                        [
                            {"id": 1, "severity": "Major", "title": "Issue 1", "file": "f1.py", "line": "1", "reason": "r1", "fix": "x1"},
                            {"id": 2, "severity": "Major", "title": "Issue 2", "file": "f2.py", "line": "2", "reason": "r2", "fix": "x2"},
                            {"id": 3, "severity": "Minor", "title": "Issue 3", "file": "f3.py", "line": "3", "reason": "r3", "fix": "x3"},
                        ],
                    ),
                    _review_json("APPROVE", []),
                ],
            )
            fixer = FakeAdapter("claude-cli", [("Fixed 1 and 3", "sid-sel")])
            reg = {"codex-cli": reviewer, "claude-cli": fixer}

            with mock.patch.dict(os.environ, {"AGENT_LOOP_CONFIG": str(Path(tmp) / "missing.yaml")}):
                resolved = load_resolved_config(cwd=repo)

            rev_outcome = execute_review_only(resolved=resolved, adapter_registry=reg)
            self.assertEqual(rev_outcome.status, "REVIEWED")

            fix_outcome = execute_fix_from_run(
                resolved=resolved,
                run_dir=rev_outcome.run_dir,
                only={1, 3},
                adapter_registry=reg,
                verify_runner=lambda _c, _d: VerifyResult(ok=True, summary="ok", log=""),
            )
            self.assertEqual(fix_outcome.status, "APPROVE")
            self.assertIn("Issue 1", fixer.calls[0].prompt)
            self.assertIn("Issue 3", fixer.calls[0].prompt)
            self.assertNotIn("Issue 2", fixer.calls[0].prompt)

    def test_cli_init_and_dry_run(self) -> None:
        from agent_loop import cli

        with tempfile.TemporaryDirectory() as tmp:
            repo = (Path(tmp) / "new-proj").resolve()
            repo.mkdir()
            (repo / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")
            (repo / "tests").mkdir()

            with self.assertRaises(SystemExit) as cm:
                cli.main(["init", "--cwd", str(repo), "--preset", "full-spec"])
            self.assertEqual(cm.exception.code, 0)
            self.assertTrue((repo / ".agent-loop.yaml").exists())
            self.assertTrue((repo / "docs" / "tasks" / "README.md").exists())

            with self.assertRaises(SystemExit) as cm2:
                cli.main(["run", "--cwd", str(repo), "--mode", "diff", "--dry-run"])
            self.assertEqual(cm2.exception.code, 0)

    def test_multi_role_pipeline_with_human_gate_resume_and_parallel_reviewers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = (Path(tmp) / "multi-stage-repo").resolve()
            repo.mkdir()
            (repo / "arch-role.md").write_text("Write concise tech specs only.\n", encoding="utf-8")
            (repo / ".agent-loop.yaml").write_text(
                """
verify_commands: [echo ok]
roles:
  architect:
    adapter: claude-cli
    model: opus
    prompt_file: arch-role.md
  code_reviewer:
    adapter: codex-cli
    model: gpt-6.2-sol
    read_only: true
    rubric: code-review
  security_reviewer:
    adapter: gemini-cli
    model: gemini-pro
    read_only: true
    rubric: security
  coder:
    adapter: claude-cli
    model: sonnet
    resume_session: true
pipeline:
  - run: architect
    prompt: "Draft spec"
  - gate: "Confirm spec before coding"
  - name: dual-review
    type: review_loop
    reviewers: [code_reviewer, security_reviewer]
    fixer: coder
    verify: true
    max_rounds: 2
""",
                encoding="utf-8",
            )

            claude_adapter = FakeAdapter(
                "claude-cli",
                [
                    ("Spec drafted.", "sid-arch"),
                    ("Fixed XSS issue.", "sid-coder"),
                ],
            )
            codex_adapter = FakeAdapter(
                "codex-cli",
                [
                    _review_json("APPROVE", [{"id": 1, "severity": "Nit", "title": "Clean code", "file": "a.ts", "line": "1", "reason": "ok", "fix": ""}]),
                    _review_json("APPROVE", []),
                ],
            )
            gemini_adapter = FakeAdapter(
                "gemini-cli",
                [
                    _review_json("CHANGES_REQUESTED", [{"id": 1, "severity": "Blocker", "title": "XSS bug", "file": "ui.ts", "line": "12", "reason": "unescaped", "fix": "escape"}]),
                    _review_json("APPROVE", []),
                ],
            )
            reg = {
                "claude-cli": claude_adapter,
                "codex-cli": codex_adapter,
                "gemini-cli": gemini_adapter,
            }

            with mock.patch.dict(os.environ, {"AGENT_LOOP_CONFIG": str(Path(tmp) / "missing.yaml")}):
                resolved = load_resolved_config(cwd=repo)

            # Phase 1: runs architect, then pauses cleanly at human gate
            paused = execute_loop(
                resolved=resolved,
                adapter_registry=reg,
                verify_runner=lambda _c, _d: VerifyResult(ok=True, summary="ok", log=""),
            )
            self.assertEqual(paused.status, "PAUSED")
            self.assertIn("Confirm spec", paused.paused_message)
            self.assertEqual(len(claude_adapter.calls), 1)
            self.assertIn("Write concise tech specs only.", claude_adapter.calls[0].prompt)
            self.assertEqual(len(codex_adapter.calls), 0)

            # Phase 2: resume runs parallel reviewers (codex APPROVE + gemini Blocker -> merged CHANGES_REQUESTED) -> coder fixes -> both APPROVE
            done = execute_resume(
                resolved=resolved,
                run_dir=paused.run_dir,
                adapter_registry=reg,
                verify_runner=lambda _c, _d: VerifyResult(ok=True, summary="ok", log=""),
            )
            self.assertEqual(done.status, "APPROVE")
            self.assertEqual(done.rounds_completed, 2)
            self.assertEqual(len(codex_adapter.calls), 2)
            self.assertEqual(len(gemini_adapter.calls), 2)
            self.assertEqual(len(claude_adapter.calls), 2)
            self.assertIn("XSS bug", claude_adapter.calls[1].prompt)
            self.assertNotIn("Clean code", claude_adapter.calls[1].prompt)


if __name__ == "__main__":
    unittest.main()
