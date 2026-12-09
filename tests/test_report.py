"""Tests for review report parsing, severity enforcement, filtering, and rendering."""

from __future__ import annotations

import json
import unittest

from agent_loop.report import (
    parse_id_selection,
    parse_review_output,
    render_review_markdown,
    select_findings,
)


class TestReport(unittest.TestCase):
    def test_json_parsing_enforces_blocking_verdict(self) -> None:
        payload = {
            "verdict": "APPROVE",  # Deliberately inconsistent with Major finding
            "summary": "Found one real issue.",
            "findings": [
                {
                    "id": 1,
                    "severity": "Major",
                    "title": "Null dereference on empty payload",
                    "file": "src/api.ts",
                    "line": "42",
                    "reason": "Crashes when body is undefined.",
                    "fix": "Guard body before reading fields.",
                },
                {
                    "id": 2,
                    "severity": "Nit",
                    "title": "Rename helper variable",
                    "file": "src/api.ts",
                    "line": "10",
                    "reason": "Clarity",
                    "fix": "Use descriptive name",
                },
            ],
        }
        report = parse_review_output(json.dumps(payload))
        self.assertEqual(report.verdict, "CHANGES_REQUESTED")
        self.assertEqual(report.major_count, 1)
        self.assertEqual(report.blocker_count, 0)

        # Default selection returns only Blocker/Major
        blocking = select_findings(report)
        self.assertEqual([f.id for f in blocking], [1])

        # --only can explicitly pick Nit too; --skip excludes IDs
        picked = select_findings(report, only=parse_id_selection("1-2"), skip=parse_id_selection("1"))
        self.assertEqual([f.id for f in picked], [2])

    def test_frontmatter_fallback_and_markdown_render(self) -> None:
        raw = """---
verdict: CHANGES_REQUESTED
---
Summary line here.

- [Blocker] Missing auth check on admin route
- [Minor] Unused import
"""
        report = parse_review_output(raw)
        self.assertEqual(report.verdict, "CHANGES_REQUESTED")
        self.assertEqual(report.blocker_count, 1)
        md = render_review_markdown(report, round_num=1, run_id="r1", rubric="security", adapter="codex-cli", model="m")
        self.assertIn("verdict: CHANGES_REQUESTED", md)
        self.assertIn("### #1 [Blocker] Missing auth check on admin route", md)


if __name__ == "__main__":
    unittest.main()
