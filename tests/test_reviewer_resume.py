"""Tests for reviewer resume_session support across rounds and CodexCliAdapter."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_loop.adapters import AdapterRequest, AdapterResult, CodexCliAdapter, _extract_codex_thread_id
from agent_loop.config import load_resolved_config
from agent_loop.runner import VerifyResult, execute_loop


class _FakeReviewerAdapter:
    name = "codex-cli"

    def __init__(self) -> None:
        self.seen_session_ids: list[str] = []

    def is_available(self) -> tuple[bool, str]:
        return True, "fake"

    def run(self, req: AdapterRequest) -> AdapterResult:
        self.seen_session_ids.append(req.session_id)
        if len(self.seen_session_ids) == 1:
            payload = {
                "verdict": "CHANGES_REQUESTED",
                "summary": "Found 1 major issue.",
                "findings": [
                    {
                        "id": 1,
                        "severity": "Major",
                        "title": "Sample bug",
                        "file": "app.py",
                        "line": "10",
                        "reason": "Needs fix",
                        "fix": "Fix line 10",
                    }
                ],
            }
            return AdapterResult(text=json.dumps(payload), session_id="rev-thread-001", adapter=self.name)
        payload = {"verdict": "APPROVE", "summary": "All good.", "findings": []}
        return AdapterResult(text=json.dumps(payload), session_id=req.session_id or "rev-thread-002", adapter=self.name)


class _FakeFixerAdapter:
    name = "claude-cli"

    def is_available(self) -> tuple[bool, str]:
        return True, "fake"

    def run(self, req: AdapterRequest) -> AdapterResult:
        return AdapterResult(text="Fixed.", session_id="fix-sid-001", adapter=self.name)


class ReviewerResumeTests(unittest.TestCase):
    def test_extract_codex_thread_id(self) -> None:
        stdout = (
            '{"type":"thread.started","thread_id":"019a1234-5678-7abc-9def-0123456789ab"}\n'
            '{"type":"turn.started"}\n'
        )
        self.assertEqual(_extract_codex_thread_id(stdout), "019a1234-5678-7abc-9def-0123456789ab")
        self.assertEqual(_extract_codex_thread_id("plain text output\n"), "")

    def test_codex_adapter_command_shapes_for_resume(self) -> None:
        adapter = CodexCliAdapter()
        captured: list[list[str]] = []

        def fake_subproc(cmd: list[str], cwd: Path, dry_run: bool = False):
            captured.append(list(cmd))
            class _Proc:
                returncode = 0
                stdout = '{"type":"thread.started","thread_id":"tid-xyz"}\n'
                stderr = ""
            return _Proc()

        with tempfile.TemporaryDirectory() as td, patch("agent_loop.adapters.find_binary", return_value="/usr/bin/codex"), patch(
            "agent_loop.adapters._run_subprocess", side_effect=fake_subproc
        ):
            cwd = Path(td)
            # 1) Default (resume_session=False): keeps --ephemeral, no --json
            adapter.run(AdapterRequest(prompt="p1", cwd=cwd, role_cfg={"ephemeral": True, "resume_session": False}, read_only=True))
            self.assertIn("--ephemeral", captured[0])
            self.assertNotIn("--json", captured[0])

            # 2) Round 1 with resume_session=True: uses --json, omits --ephemeral, returns thread_id
            r1 = adapter.run(AdapterRequest(prompt="p1", cwd=cwd, role_cfg={"ephemeral": True, "resume_session": True}, read_only=True))
            self.assertEqual(r1.session_id, "tid-xyz")
            self.assertIn("--json", captured[1])
            self.assertNotIn("--ephemeral", captured[1])
            self.assertNotIn("resume", captured[1])

            # 3) Round 2 with resume_session=True + session_id: invokes `codex exec resume ... tid-xyz p2`
            r2 = adapter.run(
                AdapterRequest(prompt="p2", cwd=cwd, role_cfg={"resume_session": True}, read_only=True, session_id="tid-xyz")
            )
            self.assertEqual(r2.session_id, "tid-xyz")
            self.assertEqual(captured[2][1:3], ["exec", "resume"])
            self.assertEqual(captured[2][-2:], ["tid-xyz", "p2"])

    def test_execute_loop_resumes_reviewer_session_when_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            resolved = load_resolved_config(
                cwd=repo,
                cli_overrides={
                    "roles": {
                        "reviewer": {"adapter": "codex-cli", "resume_session": True},
                        "fixer": {"adapter": "claude-cli"},
                    },
                    "loop": {"max_review_rounds": 2},
                },
            )
            rev = _FakeReviewerAdapter()
            fix = _FakeFixerAdapter()
            outcome = execute_loop(
                resolved=resolved,
                adapter_registry={"codex-cli": rev, "claude-cli": fix},
                verify_runner=lambda cmds, cwd: VerifyResult(ok=True, summary="ok", log=""),
            )
            self.assertEqual(outcome.status, "APPROVE")
            self.assertEqual(rev.seen_session_ids, ["", "rev-thread-001"])

    def test_execute_loop_keeps_fresh_reviewer_session_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            resolved = load_resolved_config(
                cwd=repo,
                cli_overrides={
                    "roles": {
                        "reviewer": {"adapter": "codex-cli", "resume_session": False},
                        "fixer": {"adapter": "claude-cli"},
                    },
                    "loop": {"max_review_rounds": 2},
                },
            )
            rev = _FakeReviewerAdapter()
            fix = _FakeFixerAdapter()
            outcome = execute_loop(
                resolved=resolved,
                adapter_registry={"codex-cli": rev, "claude-cli": fix},
                verify_runner=lambda cmds, cwd: VerifyResult(ok=True, summary="ok", log=""),
            )
            self.assertEqual(outcome.status, "APPROVE")
            self.assertEqual(rev.seen_session_ids, ["", ""])


if __name__ == "__main__":
    unittest.main()
