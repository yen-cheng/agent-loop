"""Automatic repository and toolchain detection for zero-config adoption."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class RepoProfile:
    repo_root: Path
    name: str
    slug: str
    is_git: bool
    base_branch: str
    stacks: list[str] = field(default_factory=list)
    verify_commands: list[str] = field(default_factory=list)
    extra_tools: list[str] = field(default_factory=list)
    context_files: list[str] = field(default_factory=list)


def _git(cwd: Path, *args: str) -> str:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd,
            text=True,
            capture_output=True,
            timeout=5,
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def find_repo_root(start: Path) -> tuple[Path, bool]:
    top = _git(start, "rev-parse", "--show-toplevel")
    if top:
        return Path(top).resolve(), True
    return start.resolve(), False


def detect_base_branch(repo_root: Path, is_git: bool) -> str:
    if not is_git:
        return "main"
    # 1. origin/HEAD symbolic ref
    ref = _git(repo_root, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if ref and "/" in ref:
        candidate = ref.split("/", 1)[1]
        if _git(repo_root, "rev-parse", "--verify", candidate):
            return candidate
    # 2. Local main or master
    for candidate in ("main", "master"):
        if _git(repo_root, "rev-parse", "--verify", candidate):
            return candidate
    return "HEAD"


def _repo_slug(repo_root: Path) -> str:
    clean = re.sub(r"[^a-zA-Z0-9._-]+", "-", repo_root.name).strip("-") or "repo"
    short_hash = hashlib.sha1(str(repo_root).encode("utf-8")).hexdigest()[:8]
    return f"{clean}-{short_hash}"


def detect_repo(start: Path) -> RepoProfile:
    repo_root, is_git = find_repo_root(start)
    base_branch = detect_base_branch(repo_root, is_git)

    stacks: list[str] = []
    verify_commands: list[str] = []
    extra_tools: list[str] = []

    # Node / TypeScript
    pkg_json = repo_root / "package.json"
    if pkg_json.exists():
        stacks.append("node")
        extra_tools.extend(["Bash(npm *)", "Bash(npx *)", "Bash(node *)"])
        try:
            scripts = json.loads(pkg_json.read_text(encoding="utf-8")).get("scripts", {})
            if isinstance(scripts, dict):
                if "typecheck" in scripts:
                    verify_commands.append("npm run typecheck")
                if "test" in scripts and "no test specified" not in str(scripts["test"]):
                    verify_commands.append("npm test")
        except (OSError, json.JSONDecodeError):
            pass

    # Rust
    if (repo_root / "Cargo.toml").exists():
        stacks.append("rust")
        extra_tools.extend(["Bash(cargo *)", "Bash(rustc *)"])
        verify_commands.append("cargo test")

    # Python
    if (repo_root / "pyproject.toml").exists() or (repo_root / "pytest.ini").exists():
        stacks.append("python")
        extra_tools.extend(["Bash(python3 *)", "Bash(pytest *)", "Bash(uv *)"])
        if (repo_root / "tests").exists():
            # Prefer pytest if configured or installed, fallback to unittest
            pyproj = (
                (repo_root / "pyproject.toml").read_text(encoding="utf-8")
                if (repo_root / "pyproject.toml").exists()
                else ""
            )
            if "pytest" in pyproj or (repo_root / "pytest.ini").exists():
                verify_commands.append("pytest")
            else:
                verify_commands.append("python3 -m unittest discover -s tests")

    # Go
    if (repo_root / "go.mod").exists():
        stacks.append("go")
        extra_tools.append("Bash(go *)")
        verify_commands.append("go test ./...")

    # Common context / instruction files
    context_candidates = [
        "AGENTS.md",
        "CLAUDE.md",
        "GEMINI.md",
        "docs/HANDOFF.md",
    ]
    context_files = [rel for rel in context_candidates if (repo_root / rel).exists()]

    return RepoProfile(
        repo_root=repo_root,
        name=repo_root.name,
        slug=_repo_slug(repo_root),
        is_git=is_git,
        base_branch=base_branch,
        stacks=stacks,
        verify_commands=verify_commands,
        extra_tools=extra_tools,
        context_files=context_files,
    )
