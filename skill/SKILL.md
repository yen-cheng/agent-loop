---
name: agent-loop
description: >-
  Run a configurable multi-agent Review <-> Fix or multi-role pipeline workflow (`agent-loop`)
  in any Git repository. Use when the user asks to have one or more agents review changes and
  another fix them, configure multi-reviewer pipelines, initialize `.agent-loop.yaml`, resume
  past a human gate, or do selective review -> fix (`--only` / `--skip`).
---

# `agent-loop` Multi-Agent Workflow Skill (v0.2)

Use the globally installed `agent-loop` CLI to orchestrate 2-role Review ↔ Fix loops or arbitrary N-role pipelines (sequential `run`, parallel multi-reviewer `review_loop`, `verify`, and human `gate`) with deterministic test verification and circuit-breaker limits.

## When to Use

- The user asks for a multi-agent review-and-fix pass on the current branch/diff or specific paths.
- The user wants multiple reviewers (e.g., code + security + UX) running in parallel and merged into one numbered findings list.
- The user wants a two-phase review first, then selectively approves which findings to fix (`--only` / `--skip`).
- The user wants to onboard a new or existing repository to `agent-loop`.

## Standard Workflows

### 1. Inspect Effective Config, Roles & Pipeline
```sh
agent-loop config --show
agent-loop check
```

### 2. Full Automated Run (2-Role Default or Custom N-Role `pipeline:`)
```sh
agent-loop run
```
If the pipeline pauses at a `gate` stage (`status=PAUSED`), present the gate message/output to the user and resume once approved:
```sh
agent-loop resume
```
Useful overrides:
- Target specific paths or rubric: `agent-loop run --mode scope --paths src/ui --rubric pdm-ux`
- Task directory mode (`docs/tasks/<ID>`): `agent-loop run --mode task --task TASK-001`
- Swap reviewer/fixer on the fly: `agent-loop run --reviewer claude-cli --fixer codex-cli`
- Dry run first: `agent-loop run --dry-run`

### 3. Human-in-the-Loop Two-Phase Workflow
1. Run Reviewer(s) only (runs all reviewers in parallel if configured in `pipeline:`):
   ```sh
   agent-loop review
   ```
2. Summarize the numbered findings from `latest-review.md` to the user and ask which IDs to fix.
3. Run Fixer only on approved IDs (with automatic verification + re-review):
   ```sh
   agent-loop fix --only 1,2,4
   ```

### 4. Onboard a Repository
- Standard 2-role config (`.agent-loop.yaml`): `agent-loop init`
- Multi-perspective 3-reviewer preset: `agent-loop init --preset multi-review`
- Private local config (does not touch repo files): `agent-loop init --local`
- Full PRD/Tech Spec workflow preset: `agent-loop init --preset full-spec`

## Reporting Back

- When `status=APPROVE`: summarize stages/rounds completed, key fixes applied, and verification commands passed.
- When `status=PAUSED`: show the gate message and wait for user approval before running `agent-loop resume`.
- When `status=BLOCKED` (circuit breaker triggered): read `latest-review.md` and present the unresolved Blocker/Major disagreements clearly for the user to decide.
- Never run `git push` unless explicitly requested.
