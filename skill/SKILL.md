---
name: agent-loop
description: >-
  Run a configurable multi-agent Review <-> Fix workflow (`agent-loop`) in any Git repository.
  Use when the user asks to have one agent review changes and another agent fix them, run an
  automated review-fix loop, initialize `.agent-loop.yaml`, or do selective review -> fix (`--only` / `--skip`).
---

# `agent-loop` Multi-Agent Review ↔ Fix Skill

Use the globally installed `agent-loop` CLI to orchestrate independent Reviewer and Fixer agents with deterministic test verification and circuit-breaker limits.

## When to Use

- The user asks for a multi-agent review-and-fix pass on the current branch/diff or specific paths.
- The user wants a two-phase review first, then selectively approves which findings to fix.
- The user wants to onboard a new or existing repository to `agent-loop`.

## Standard Workflows

### 1. Inspect Effective Config (Zero-Config Friendly)
```sh
agent-loop config --show
agent-loop check
```

### 2. Full Automated Loop (`Review -> Fix -> Verify Gate -> Re-review`)
```sh
agent-loop run
```
Useful overrides:
- Target specific paths or rubric: `agent-loop run --mode scope --paths src/ui --rubric pdm-ux`
- Task directory mode (`docs/tasks/<ID>`): `agent-loop run --mode task --task TASK-001`
- Swap reviewer/fixer on the fly: `agent-loop run --reviewer claude-cli --fixer codex-cli`
- Dry run first: `agent-loop run --dry-run`

### 3. Human-in-the-Loop Two-Phase Workflow (Recommended for Product/UX Reviews)
1. Run Reviewer only:
   ```sh
   agent-loop review --rubric code-review
   ```
2. Summarize the numbered findings from `latest-review.md` to the user and ask which IDs to fix.
3. Run Fixer only on approved IDs (with automatic verification + re-review):
   ```sh
   agent-loop fix --only 1,2,4
   ```

### 4. Onboard a Repository
- Shared project config (`.agent-loop.yaml`): `agent-loop init`
- Private local config (does not touch repo files): `agent-loop init --local`
- Full PRD/Tech Spec workflow preset: `agent-loop init --preset full-spec`

## Reporting Back

- When `status=APPROVE`: summarize rounds completed, key fixes applied, and verification commands passed.
- When `status=BLOCKED` (circuit breaker triggered): read `latest-review.md` and present the unresolved Blocker/Major disagreements clearly for the user to decide.
- Never run `git push` unless explicitly requested.
