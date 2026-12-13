"""Built-in default configuration, rubrics, and structured output JSON schema."""

from __future__ import annotations

from typing import Any

BUILTIN_CONFIG: dict[str, Any] = {
    "project": {
        "name": "",
        "base_branch": "auto",
        "context_files": [],
        "risk_profile": "",
    },
    "mode": "diff",  # diff | scope | task
    "storage": "auto",  # auto | repo | user-state
    "verify_commands": [],
    "roles": {
        "reviewer": {
            "adapter": "codex-cli",
            "model": "gpt-6.2-sol",
            "effort": "medium",
            "escalate_model": "gpt-6.2-astra",
            "lightweight_model": "gpt-6-sol",
            "rubric": "code-review",
            "ephemeral": True,
            "resume_session": False,
            "use_schema": True,
        },
        "fixer": {
            "adapter": "claude-cli",
            "model": "sonnet",
            "escalate_model": "opus",
            "resume_session": True,
            "permission_mode": "acceptEdits",
            "allowed_tools": [],
            "fallback": {
                "enabled": True,
                "adapter": "antigravity-conv",
                "model": "claude-sonnet-5-5-medium",
                "poll_interval_seconds": 15,
                "timeout_seconds": 1800,
            },
        },
    },
    "loop": {
        "max_review_rounds": 2,
        "max_verify_retries": 2,
        "on_limit_exceeded": "escalate_to_user",
    },
    "pipeline": [],
}

REVIEW_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["verdict", "summary", "findings"],
    "properties": {
        "verdict": {
            "type": "string",
            "enum": ["APPROVE", "CHANGES_REQUESTED"],
        },
        "summary": {
            "type": "string",
            "description": "Concise 2-4 sentence overall assessment.",
        },
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["id", "severity", "title", "file", "line", "reason", "fix"],
                "properties": {
                    "id": {"type": "integer", "minimum": 1},
                    "severity": {
                        "type": "string",
                        "enum": ["Blocker", "Major", "Minor", "Nit"],
                    },
                    "title": {"type": "string"},
                    "file": {"type": "string"},
                    "line": {"type": "string"},
                    "reason": {"type": "string"},
                    "fix": {"type": "string"},
                },
            },
        },
    },
}

BUILTIN_RUBRICS: dict[str, str] = {
    "code-review": """\
# Code Review Rubric

Review the changes critically and pragmatically, ordered by severity:
1. **Correctness & Edge Cases**: Logic bugs, null/empty handling, off-by-one errors, race conditions, broken state transitions, error handling.
2. **Security & Data Safety**: Injection risks, secret/key leaks, unsafe file/shell handling, data corruption or loss.
3. **Tests & Verification**: Are critical behaviors actually tested? Are assertions meaningful rather than tautological?
4. **Maintainability & Scope**: Dead code, accidental regressions, obvious duplication, or unintended edits outside scope.

## Severity Calibration (No Nitpicking Blockers)
- **Blocker**: Breaks functionality, corrupts data, introduces a real security vulnerability, or fails acceptance criteria/tests. MUST block approval.
- **Major**: Clear design bug, missing critical error handling, or missing test for risky logic. SHOULD block approval.
- **Minor**: Clean-up or small edge-case polish that does not block merging.
- **Nit**: Purely stylistic suggestion. NEVER trigger `CHANGES_REQUESTED` for Minor/Nit items alone.

## Verdict Rule
- Any `Blocker` or `Major` finding -> `verdict: "CHANGES_REQUESTED"`
- Zero `Blocker` and zero `Major` findings -> `verdict: "APPROVE"`
- Do NOT edit repository files during review. Every finding must include a concrete file path, line/section, reason, and actionable fix.
""",
    "security": """\
# Security Review Rubric

Focus strictly on real, exploitable security and privacy defects:
1. **Injection & Execution**: Command injection, SQL injection, XSS, SSRF, unsafe deserialization, path traversal.
2. **Auth & Access Control**: Broken authentication, missing authorization checks, privilege escalation, CSRF.
3. **Secrets & Privacy**: Hardcoded credentials/tokens, sensitive data logged or leaked in errors/telemetry.
4. **Input & Resource Boundaries**: Unbounded memory/file/loop consumption, unsafe temp files or permissions.

## Verdict Rule
- Any exploitable or high-risk issue -> `Blocker` / `Major` (`CHANGES_REQUESTED`).
- Theoretical hardening suggestions without realistic exploit paths -> `Minor` / `Nit` (`APPROVE`).
- Do NOT modify repository files during review.
""",
    "pdm-ux": """\
# Senior PDM & UX Review Rubric

Evaluate the product as a senior Product Manager & UX Reviewer:
1. **Core User Flow & Value Loop**: Are there dead ends, broken controls, misleading states, or confusing navigation?
2. **Information Architecture & Cognitive Load**: Is the hierarchy clear? Are primary vs. secondary actions appropriately surfaced?
3. **Responsive & Edge-State UX**: Empty states, loading states, error recovery, narrow viewports / mobile usability.
4. **Engineering Hygiene Affecting Velocity**: High duplication, missing telemetry/diagnostics, or deployment footguns.

## Verdict Rule
- Broken user flows, misleading dead-ends, or severe UX regressions -> `Blocker` / `Major` (`CHANGES_REQUESTED`).
- Nice-to-have polish or future roadmap ideas -> `Minor` / `Nit` (`APPROVE`).
- Do NOT edit repository files during review.
""",
    "spec-review": """\
# Technical Specification Review Rubric

Review the design specification before implementation begins:
1. **Requirement Coverage**: Does the spec cover all user goals, acceptance criteria, and failure modes?
2. **Data Model & Interfaces**: Are boundaries clean, reversible, and extensible without unnecessary coupling?
3. **Simplicity vs. Over-engineering**: Flag speculative abstractions or premature complexity.
4. **Migration & Rollback Safety**: Are schema/config migrations safe and testable?

## Verdict Rule
- Missing core requirements, flawed interfaces, or unsafe migrations -> `Blocker` / `Major` (`CHANGES_REQUESTED`).
- Minor wording or optional enhancements -> `Minor` / `Nit` (`APPROVE`).
- Do NOT modify repository files during review.
""",
}

BASE_FIXER_TOOLS: list[str] = [
    "Read",
    "Write",
    "Edit",
    "MultiEdit",
    "Glob",
    "Grep",
    "Bash(git status*)",
    "Bash(git diff*)",
    "Bash(ls *)",
    "Bash(mkdir *)",
]
