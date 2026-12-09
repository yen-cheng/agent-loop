"""4-layer configuration loader with source provenance tracking."""

from __future__ import annotations

import copy
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .defaults import BASE_FIXER_TOOLS, BUILTIN_CONFIG, BUILTIN_RUBRICS
from .detect import RepoProfile, detect_repo
from .yaml_mini import dump_yaml, parse_yaml

GLOBAL_CONFIG_DIR = Path.home() / ".config" / "agent-loop"
GLOBAL_CONFIG_PATH = GLOBAL_CONFIG_DIR / "config.yaml"
GLOBAL_PROJECTS_DIR = GLOBAL_CONFIG_DIR / "projects"
USER_STATE_DIR = Path.home() / ".local" / "state" / "agent-loop"


@dataclass
class ResolvedConfig:
    data: dict[str, Any]
    sources: dict[str, str]
    profile: RepoProfile
    loaded_files: list[tuple[str, Path]]

    def runs_dir(self) -> Path:
        storage = str(self.data.get("storage", "auto"))
        has_project_cfg = any(layer == "project" for layer, _ in self.loaded_files)
        if storage == "repo" or (storage == "auto" and has_project_cfg):
            return self.profile.repo_root / ".agent-loop" / "runs"
        return USER_STATE_DIR / self.profile.slug / "runs"


def _record_sources(obj: dict[str, Any], label: str, sources: dict[str, str], prefix: str = "") -> None:
    for k, v in obj.items():
        path = f"{prefix}.{k}" if prefix else k
        if isinstance(v, dict) and v:
            _record_sources(v, label, sources, path)
        else:
            sources[path] = label


def _deep_merge(
    base: dict[str, Any],
    override: dict[str, Any],
    label: str,
    sources: dict[str, str],
    prefix: str = "",
) -> dict[str, Any]:
    for k, v in override.items():
        path = f"{prefix}.{k}" if prefix else k
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _deep_merge(base[k], v, label, sources, path)
        else:
            base[k] = copy.deepcopy(v)
            if isinstance(v, dict) and v:
                _record_sources(v, label, sources, path)
            else:
                sources[path] = label
    return base


def _load_yaml_file(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    return parse_yaml(path.read_text(encoding="utf-8"))


def global_config_path() -> Path:
    env_path = os.environ.get("AGENT_LOOP_CONFIG", "").strip()
    return Path(env_path).expanduser() if env_path else GLOBAL_CONFIG_PATH


def load_resolved_config(
    cwd: Path | None = None,
    cli_overrides: dict[str, Any] | None = None,
) -> ResolvedConfig:
    """Resolve config across builtin -> auto-detect -> global -> project -> local -> CLI."""
    profile = detect_repo(cwd or Path.cwd())
    cfg = copy.deepcopy(BUILTIN_CONFIG)
    sources: dict[str, str] = {}
    _record_sources(cfg, "builtin", sources)

    # Auto-detected baseline (can be overridden by any higher layer)
    auto_layer: dict[str, Any] = {
        "project": {
            "name": profile.name,
            "base_branch": profile.base_branch,
            "context_files": list(profile.context_files),
        },
        "verify_commands": list(profile.verify_commands),
        "roles": {
            "fixer": {
                "allowed_tools": list(dict.fromkeys(BASE_FIXER_TOOLS + profile.extra_tools)),
            }
        },
    }
    _deep_merge(cfg, auto_layer, "auto", sources)

    loaded_files: list[tuple[str, Path]] = []

    # Layer 2: Global config
    g_path = global_config_path()
    if g_path.exists():
        _deep_merge(cfg, _load_yaml_file(g_path), "global", sources)
        loaded_files.append(("global", g_path))

    # Layer 3a: Project shared config
    proj_path = profile.repo_root / ".agent-loop.yaml"
    if proj_path.exists():
        _deep_merge(cfg, _load_yaml_file(proj_path), "project", sources)
        loaded_files.append(("project", proj_path))

    # Layer 3b: Project private/local overrides (never committed)
    local_candidates = [
        GLOBAL_PROJECTS_DIR / f"{profile.name}.yaml",
        profile.repo_root / ".agent-loop.local.yaml",
    ]
    for lp in local_candidates:
        if lp.exists():
            _deep_merge(cfg, _load_yaml_file(lp), "local", sources)
            loaded_files.append(("local", lp))

    # Layer 4: CLI flags
    if cli_overrides:
        _deep_merge(cfg, cli_overrides, "cli", sources)

    # Resolve base_branch == "auto" and empty allowed_tools fallback
    if cfg["project"].get("base_branch") in ("", "auto"):
        cfg["project"]["base_branch"] = profile.base_branch
    if not cfg["roles"]["fixer"].get("allowed_tools"):
        cfg["roles"]["fixer"]["allowed_tools"] = list(dict.fromkeys(BASE_FIXER_TOOLS + profile.extra_tools))
        sources["roles.fixer.allowed_tools"] = "auto"

    return ResolvedConfig(
        data=cfg,
        sources=sources,
        profile=profile,
        loaded_files=loaded_files,
    )


def load_rubric_text(rubric_ref: str, repo_root: Path) -> str:
    """Resolve a rubric name (built-in) or file path (repo-relative, global, or absolute)."""
    if rubric_ref in BUILTIN_RUBRICS:
        return BUILTIN_RUBRICS[rubric_ref]

    candidates = [
        Path(rubric_ref).expanduser(),
        repo_root / rubric_ref,
        GLOBAL_CONFIG_DIR / "rubrics" / f"{rubric_ref}.md",
        GLOBAL_CONFIG_DIR / "rubrics" / rubric_ref,
    ]
    for c in candidates:
        if c.exists() and c.is_file():
            return c.read_text(encoding="utf-8")

    known = ", ".join(sorted(BUILTIN_RUBRICS))
    raise FileNotFoundError(
        f"Rubric '{rubric_ref}' not found. Use a built-in rubric ({known}) or a valid .md file path."
    )


def format_config_report(resolved: ResolvedConfig) -> str:
    lines: list[str] = [
        f"Repo       : {resolved.profile.repo_root}",
        f"Stacks     : {', '.join(resolved.profile.stacks) or 'generic'}",
        f"Runs Dir   : {resolved.runs_dir()}",
        "Config Files:",
    ]
    if resolved.loaded_files:
        for layer, path in resolved.loaded_files:
            lines.append(f"  - [{layer}] {path}")
    else:
        lines.append("  - (none — running in zero-config auto-detected mode)")

    lines.append("\nEffective Configuration (with source layer):")
    for key in sorted(resolved.sources):
        src = resolved.sources[key]
        val: Any = resolved.data
        for part in key.split("."):
            val = val[part] if isinstance(val, dict) and part in val else None
        lines.append(f"  {key:<38} = {val!r}   [{src}]")
    return "\n".join(lines)


def build_init_yaml(profile: RepoProfile, preset: str = "standard") -> str:
    """Generate a concise, readable project .agent-loop.yaml."""
    mode = "task" if preset == "full-spec" else "diff"
    max_rounds = 1 if preset == "light" else 2
    tools = list(dict.fromkeys(BASE_FIXER_TOOLS + profile.extra_tools))

    doc: dict[str, Any] = {
        "project": {
            "name": profile.name,
            "base_branch": profile.base_branch,
            "context_files": profile.context_files,
            "risk_profile": "Pragmatic calibration: only flag real bugs, regressions, or security risks as Blocker/Major.",
        },
        "mode": mode,
        "verify_commands": profile.verify_commands,
        "roles": {
            "reviewer": {
                "rubric": "code-review",
            },
            "fixer": {
                "allowed_tools": tools,
            },
        },
        "loop": {
            "max_review_rounds": max_rounds,
            "max_verify_retries": 2,
        },
    }
    header = (
        "# agent-loop project configuration (overrides ~/.config/agent-loop/config.yaml)\n"
        "# Only project-specific settings are needed here; run `agent-loop config --show` to inspect merged values.\n\n"
    )
    return header + dump_yaml(doc) + "\n"
