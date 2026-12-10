"""Tests for stdlib YAML parser, repo auto-detection, and 4-layer config merging."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_loop.config import build_init_yaml, load_resolved_config, resolve_pipeline
from agent_loop.detect import detect_repo
from agent_loop.yaml_mini import dump_yaml, parse_yaml, read_frontmatter, update_frontmatter_file


class TestYamlMini(unittest.TestCase):
    def test_nested_dict_lists_and_comments(self) -> None:
        raw = """
# Top comment
project:
  name: demo-app # inline comment
  base_branch: main
  context_files: [CLAUDE.md, "docs/HANDOFF.md"]
verify_commands:
  - npm run typecheck
  - npm test
loop:
  max_review_rounds: 3
  enabled: true
"""
        parsed = parse_yaml(raw)
        self.assertEqual(parsed["project"]["name"], "demo-app")
        self.assertEqual(parsed["project"]["context_files"], ["CLAUDE.md", "docs/HANDOFF.md"])
        self.assertEqual(parsed["verify_commands"], ["npm run typecheck", "npm test"])
        self.assertEqual(parsed["loop"]["max_review_rounds"], 3)
        self.assertIs(parsed["loop"]["enabled"], True)

    def test_dump_and_roundtrip(self) -> None:
        data = {
            "project": {"name": "x", "risk_profile": "keep: simple # no overengineering"},
            "verify_commands": ["npm test"],
            "loop": {"max_review_rounds": 2},
        }
        dumped = dump_yaml(data)
        self.assertEqual(parse_yaml(dumped), data)

    def test_frontmatter_read_and_update(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "status.md"
            p.write_text("---\nstage: PRD\ncode_review_round: 0\n---\n\nBody text.\n", encoding="utf-8")
            fm, body = read_frontmatter(p.read_text(encoding="utf-8"))
            self.assertEqual(fm["stage"], "PRD")
            self.assertIn("Body text.", body)

            update_frontmatter_file(p, {"stage": "DONE", "code_review_round": 2})
            fm2, body2 = read_frontmatter(p.read_text(encoding="utf-8"))
            self.assertEqual(fm2["stage"], "DONE")
            self.assertEqual(fm2["code_review_round"], 2)
            self.assertIn("Body text.", body2)


class TestDetectAndConfigLayers(unittest.TestCase):
    def test_auto_detect_node_and_four_layer_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "sample-web"
            repo.mkdir()
            (repo / "package.json").write_text(
                json.dumps({"scripts": {"typecheck": "tsc --noEmit", "test": "node --test"}}),
                encoding="utf-8",
            )
            (repo / "CLAUDE.md").write_text("# Instructions\n", encoding="utf-8")

            profile = detect_repo(repo)
            self.assertEqual(profile.stacks, ["node"])
            self.assertEqual(profile.verify_commands, ["npm run typecheck", "npm test"])
            self.assertEqual(profile.context_files, ["CLAUDE.md"])

            # Zero-config run stores runs under user-state dir (keeps repo clean)
            g_cfg = root / "global.yaml"
            g_cfg.write_text(
                "roles:\n  reviewer:\n    model: global-reviewer\n  fixer:\n    allowed_tools: []\nloop:\n  max_review_rounds: 3\n",
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"AGENT_LOOP_CONFIG": str(g_cfg)}):
                zero_cfg = load_resolved_config(cwd=repo)
                self.assertEqual(zero_cfg.data["roles"]["reviewer"]["model"], "global-reviewer")
                self.assertEqual(zero_cfg.sources["roles.reviewer.model"], "global")
                self.assertEqual(zero_cfg.sources["verify_commands"], "auto")
                self.assertIn("Bash(npm *)", zero_cfg.data["roles"]["fixer"]["allowed_tools"])
                self.assertNotIn(str(repo / ".agent-loop"), str(zero_cfg.runs_dir()))

                # Add project & local overrides + CLI override
                (repo / ".agent-loop.yaml").write_text(
                    "roles:\n  reviewer:\n    model: project-reviewer\n    rubric: security\n",
                    encoding="utf-8",
                )
                (repo / ".agent-loop.local.yaml").write_text(
                    "roles:\n  reviewer:\n    effort: high\n",
                    encoding="utf-8",
                )
                resolved = load_resolved_config(
                    cwd=repo,
                    cli_overrides={"loop": {"max_review_rounds": 4}},
                )
                self.assertEqual(resolved.data["roles"]["reviewer"]["model"], "project-reviewer")
                self.assertEqual(resolved.sources["roles.reviewer.model"], "project")
                self.assertEqual(resolved.data["roles"]["reviewer"]["effort"], "high")
                self.assertEqual(resolved.sources["roles.reviewer.effort"], "local")
                self.assertEqual(resolved.data["loop"]["max_review_rounds"], 4)
                self.assertEqual(resolved.sources["loop.max_review_rounds"], "cli")
                self.assertEqual(resolved.runs_dir(), repo / ".agent-loop" / "runs")

    def test_multi_review_preset_and_pipeline_shorthands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = (Path(tmp) / "multi-demo").resolve()
            repo.mkdir()
            profile = detect_repo(repo)
            yaml_str = build_init_yaml(profile, preset="multi-review")
            (repo / ".agent-loop.yaml").write_text(yaml_str, encoding="utf-8")

            with mock.patch.dict(os.environ, {"AGENT_LOOP_CONFIG": str(Path(tmp) / "missing.yaml")}):
                resolved = load_resolved_config(cwd=repo)
            stages = resolve_pipeline(resolved)
            self.assertEqual(len(stages), 1)
            self.assertEqual(stages[0]["type"], "review_loop")
            self.assertEqual(stages[0]["reviewers"], ["code_reviewer", "security_reviewer", "ux_reviewer"])

            # Verify concise shorthands: `- run:` and `- gate:`
            shorthand = """
roles:
  architect:
    adapter: claude-cli
    model: opus
  coder:
    adapter: claude-cli
    model: sonnet
pipeline:
  - run: architect
  - gate: "Approve design"
  - run: coder
    verify: true
"""
            (repo / ".agent-loop.yaml").write_text(shorthand, encoding="utf-8")
            with mock.patch.dict(os.environ, {"AGENT_LOOP_CONFIG": str(Path(tmp) / "missing.yaml")}):
                resolved2 = load_resolved_config(cwd=repo)
            stages2 = resolve_pipeline(resolved2)
            self.assertEqual([s["type"] for s in stages2], ["run", "gate", "run"])
            self.assertEqual(stages2[0]["role"], "architect")
            self.assertEqual(stages2[1]["message"], "Approve design")
            self.assertIs(stages2[2]["verify"], True)


if __name__ == "__main__":
    unittest.main()
