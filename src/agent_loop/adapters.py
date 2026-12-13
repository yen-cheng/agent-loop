"""Pluggable Agent Adapters (claude-cli, codex-cli, gemini-cli, antigravity-conv)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol


class QuotaExceededError(RuntimeError):
    """Raised when a CLI adapter hits a rate/quota limit (e.g. HTTP 429)."""

    def __init__(self, message: str, session_id: str = "") -> None:
        super().__init__(message)
        self.session_id = session_id


@dataclass
class AdapterRequest:
    prompt: str
    cwd: Path
    role_cfg: dict[str, Any]
    read_only: bool
    session_id: str = ""
    output_file: Path | None = None
    json_schema: dict[str, Any] | None = None
    dry_run: bool = False
    label: str = "Agent"


@dataclass
class AdapterResult:
    text: str
    session_id: str = ""
    adapter: str = ""
    dry_run: bool = False


class AgentAdapter(Protocol):
    name: str

    def is_available(self) -> tuple[bool, str]: ...

    def run(self, req: AdapterRequest) -> AdapterResult: ...


def find_binary(name: str) -> str | None:
    env_override = os.environ.get(f"{name.upper()}_BIN", "").strip()
    if env_override and Path(env_override).exists():
        return env_override

    if name == "codex":
        bundled = Path(
            "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
        )
        if bundled.exists():
            return str(bundled)

    found = shutil.which(name)
    if found:
        return found

    for candidate in (
        Path.home() / ".local" / "bin" / name,
        Path("/opt/homebrew/bin") / name,
        Path("/usr/local/bin") / name,
    ):
        if candidate.exists():
            return str(candidate)
    return None


def _run_subprocess(cmd: list[str], cwd: Path, dry_run: bool = False) -> subprocess.CompletedProcess[str]:
    pretty = " ".join(f'"{c}"' if (" " in c or "\n" in c) else c for c in cmd)
    print(f"\n$ {pretty}\n", flush=True)
    if dry_run:
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    env = os.environ.copy()
    extra_paths = [str(Path.home() / ".cargo" / "bin"), str(Path.home() / ".local" / "bin")]
    cur_parts = env.get("PATH", "").split(os.pathsep)
    for ep in extra_paths:
        if Path(ep).exists() and ep not in cur_parts:
            cur_parts.insert(0, ep)
    env["PATH"] = os.pathsep.join(cur_parts)

    return subprocess.run(cmd, cwd=cwd, env=env, text=True, capture_output=True)


class ClaudeCliAdapter:
    name = "claude-cli"

    def is_available(self) -> tuple[bool, str]:
        binary = find_binary("claude")
        if not binary:
            return False, "not found in PATH or ~/.local/bin"
        proc = subprocess.run([binary, "--version"], text=True, capture_output=True)
        return True, f"{binary} ({proc.stdout.strip()})"

    def run(self, req: AdapterRequest) -> AdapterResult:
        binary = find_binary("claude")
        if not binary:
            raise RuntimeError("`claude` CLI not found in PATH or ~/.local/bin")

        model = str(req.role_cfg.get("model", "sonnet"))
        perm = "plan" if req.read_only else str(req.role_cfg.get("permission_mode", "acceptEdits"))
        cmd = [
            binary,
            "-p",
            "--model",
            model,
            "--output-format",
            "json",
            "--permission-mode",
            perm,
        ]
        allowed_tools = req.role_cfg.get("allowed_tools") or []
        if not req.read_only and allowed_tools:
            cmd.extend(["--allowedTools", ",".join(str(t) for t in allowed_tools)])
        if req.json_schema and req.role_cfg.get("use_schema", True):
            cmd.extend(["--json-schema", json.dumps(req.json_schema)])
        if req.session_id and req.role_cfg.get("resume_session", True):
            cmd.extend(["--resume", req.session_id])
        cmd.extend(["--", req.prompt])

        proc = _run_subprocess(cmd, cwd=req.cwd, dry_run=req.dry_run)
        if req.dry_run:
            return AdapterResult(text="[DRY RUN: claude-cli]", session_id=req.session_id, adapter=self.name, dry_run=True)

        payload: dict[str, Any] = {}
        if proc.stdout:
            try:
                payload = json.loads(proc.stdout)
            except json.JSONDecodeError:
                payload = {}

        if proc.returncode != 0:
            api_err = str(payload.get("api_error", ""))
            api_status = payload.get("api_error_status")
            res_msg = str(payload.get("result", ""))
            new_sid = str(payload.get("session_id", req.session_id))
            combined = (proc.stdout + proc.stderr).lower()
            if (
                api_status == 429
                or api_err == "usage_limit_reached"
                or "session limit" in res_msg.lower()
                or "usage_limit" in combined
            ):
                raise QuotaExceededError(res_msg or "Claude CLI quota exceeded", new_sid)
            raise RuntimeError(
                f"Claude CLI exited with code {proc.returncode}: {(proc.stderr or proc.stdout).strip()[:800]}"
            )

        new_sid = str(payload.get("session_id", req.session_id))
        if "structured_output" in payload and payload["structured_output"] is not None:
            text = json.dumps(payload["structured_output"], ensure_ascii=False, indent=2)
        else:
            text = str(payload.get("result", proc.stdout))

        if req.output_file:
            req.output_file.parent.mkdir(parents=True, exist_ok=True)
            req.output_file.write_text(text, encoding="utf-8")
        return AdapterResult(text=text, session_id=new_sid, adapter=self.name)


def _extract_codex_thread_id(stdout: str) -> str:
    """Extract thread/session UUID from `codex exec --json` JSONL stdout."""
    for line in stdout.splitlines():
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(ev, dict):
            tid = ev.get("thread_id") or ev.get("session_id")
            if isinstance(tid, str) and tid.strip():
                return tid.strip()
    return ""


class CodexCliAdapter:
    name = "codex-cli"

    def is_available(self) -> tuple[bool, str]:
        binary = find_binary("codex")
        if not binary:
            return False, "not found in PATH or ChatGPT.app bundle"
        proc = subprocess.run([binary, "--version"], text=True, capture_output=True)
        return True, f"{binary} ({proc.stdout.strip()})"

    def run(self, req: AdapterRequest) -> AdapterResult:
        binary = find_binary("codex")
        if not binary:
            raise RuntimeError("`codex` CLI not found in PATH")

        model = str(req.role_cfg.get("model", "gpt-6.2-sol"))
        effort = str(req.role_cfg.get("effort", "medium"))
        sandbox = "read-only" if req.read_only else "workspace-write"
        out_path = req.output_file
        resume_enabled = bool(req.role_cfg.get("resume_session", False))
        resuming = resume_enabled and bool(req.session_id)

        schema_tmp: Path | None = None
        try:
            if resuming:
                cmd = [
                    binary,
                    "exec",
                    "resume",
                    "-m",
                    model,
                    "-c",
                    f'model_reasoning_effort="{effort}"',
                    "--json",
                ]
            else:
                cmd = [
                    binary,
                    "exec",
                    "-m",
                    model,
                    "-c",
                    f'model_reasoning_effort="{effort}"',
                    "-s",
                    sandbox,
                    "-C",
                    str(req.cwd),
                ]
                if resume_enabled:
                    cmd.append("--json")
                elif req.role_cfg.get("ephemeral", req.read_only):
                    cmd.append("--ephemeral")
            if req.json_schema and req.role_cfg.get("use_schema", True):
                fd, tmp_name = tempfile.mkstemp(prefix="agent-loop-schema-", suffix=".json")
                os.close(fd)
                schema_tmp = Path(tmp_name)
                schema_tmp.write_text(json.dumps(req.json_schema, indent=2), encoding="utf-8")
                cmd.extend(["--output-schema", str(schema_tmp)])
            if out_path:
                out_path.parent.mkdir(parents=True, exist_ok=True)
                cmd.extend(["-o", str(out_path)])
            if resuming:
                cmd.extend([req.session_id, req.prompt])
            else:
                cmd.append(req.prompt)

            proc = _run_subprocess(cmd, cwd=req.cwd, dry_run=req.dry_run)
            if req.dry_run:
                return AdapterResult(text="[DRY RUN: codex-cli]", session_id=req.session_id, adapter=self.name, dry_run=True)

            if proc.returncode != 0:
                combined = (proc.stdout + proc.stderr).lower()
                if "429" in combined or "rate limit" in combined or "usage_limit" in combined:
                    raise QuotaExceededError((proc.stderr or proc.stdout).strip()[:400])
                raise RuntimeError(
                    f"Codex CLI exited with code {proc.returncode}: {(proc.stderr or proc.stdout).strip()[:800]}"
                )

            new_sid = _extract_codex_thread_id(proc.stdout) if resume_enabled else ""
            text = out_path.read_text(encoding="utf-8") if out_path and out_path.exists() else proc.stdout
            return AdapterResult(text=text, session_id=new_sid or req.session_id, adapter=self.name)
        finally:
            if schema_tmp and schema_tmp.exists():
                schema_tmp.unlink()


class GeminiCliAdapter:
    name = "gemini-cli"

    def is_available(self) -> tuple[bool, str]:
        binary = find_binary("gemini")
        if not binary:
            return False, "not found in PATH"
        proc = subprocess.run([binary, "--version"], text=True, capture_output=True)
        return True, f"{binary} ({proc.stdout.strip()})"

    def run(self, req: AdapterRequest) -> AdapterResult:
        binary = find_binary("gemini")
        if not binary:
            raise RuntimeError("`gemini` CLI not found in PATH")

        model = str(req.role_cfg.get("model", "")).strip()
        cmd = [binary, "-p", req.prompt]
        if model:
            cmd.extend(["-m", model])
        if not req.read_only:
            cmd.append("--yolo")

        proc = _run_subprocess(cmd, cwd=req.cwd, dry_run=req.dry_run)
        if req.dry_run:
            return AdapterResult(text="[DRY RUN: gemini-cli]", adapter=self.name, dry_run=True)
        if proc.returncode != 0:
            combined = (proc.stdout + proc.stderr).lower()
            if "429" in combined or "quota" in combined or "resource_exhausted" in combined:
                raise QuotaExceededError((proc.stderr or proc.stdout).strip()[:400])
            raise RuntimeError(
                f"Gemini CLI exited with code {proc.returncode}: {(proc.stderr or proc.stdout).strip()[:800]}"
            )
        text = proc.stdout
        if req.output_file:
            req.output_file.parent.mkdir(parents=True, exist_ok=True)
            req.output_file.write_text(text, encoding="utf-8")
        return AdapterResult(text=text, adapter=self.name)


class AntigravityConvAdapter:
    name = "antigravity-conv"

    def is_available(self) -> tuple[bool, str]:
        ready = bool(
            os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
            and os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
        )
        return ready, "READY" if ready else "UNAVAILABLE (run from Antigravity shell)"

    def _rpc(self, method: str, body: dict[str, Any]) -> dict[str, Any]:
        addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
        csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
        if not addr or not csrf:
            raise RuntimeError(
                "ANTIGRAVITY_LS_ADDRESS / ANTIGRAVITY_CSRF_TOKEN are not set in this shell."
            )
        url = f"http://{addr}/product.v1.ConversationService/{method}"
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Connect-Protocol-Version": "1",
                "x-antigravity-csrf-token": csrf,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except (urllib.error.HTTPError, urllib.error.URLError) as exc:
            raise RuntimeError(f"ConversationService/{method} failed: {exc}") from exc

    def run(self, req: AdapterRequest) -> AdapterResult:
        model = str(req.role_cfg.get("model", "claude-sonnet-5-5-medium"))
        poll_interval = int(req.role_cfg.get("poll_interval_seconds", 15))
        timeout_seconds = int(req.role_cfg.get("timeout_seconds", 1800))
        project_id = os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip()

        prompt = req.prompt
        if req.output_file:
            prompt += f"\n\nPlease write your complete final output to `{req.output_file}`."

        body: dict[str, Any] = {
            "title": f"agent-loop {req.label}: {req.cwd.name}",
            "model": model,
            "tags": ["agent-loop", req.label.lower()],
            "prompt": [{"text": prompt}],
        }
        if project_id:
            body["projectId"] = project_id

        print(f"\n[antigravity-conv] Creating conversation (model={model})...\n", flush=True)
        if req.dry_run:
            return AdapterResult(text="[DRY RUN: antigravity-conv]", adapter=self.name, dry_run=True)

        created = self._rpc("CreateConversation", body)
        conv = created.get("conversation", created)
        conv_id = str(conv.get("id", ""))
        if not conv_id:
            raise RuntimeError(f"CreateConversation returned no id: {created}")

        deadline = time.monotonic() + timeout_seconds
        startup_grace = time.monotonic() + 60
        seen_running = False
        idle_ticks = 0
        time.sleep(min(5, poll_interval))
        while time.monotonic() < deadline:
            state_resp = self._rpc("GetConversation", {"conversationId": conv_id})
            conv_obj = state_resp.get("conversation", state_resp)
            run_state = conv_obj.get("state", {}).get("runState", "")
            summary = str(conv_obj.get("state", {}).get("summary", ""))
            if run_state == "RUN_STATE_RUNNING":
                seen_running = True
                idle_ticks = 0
            elif run_state == "RUN_STATE_IDLE":
                idle_ticks += 1
                if seen_running:
                    text = (
                        req.output_file.read_text(encoding="utf-8")
                        if req.output_file and req.output_file.exists()
                        else summary
                    )
                    return AdapterResult(text=text, session_id=conv_id, adapter=self.name)
                if time.monotonic() >= startup_grace and idle_ticks >= 3:
                    raise RuntimeError(f"Antigravity conversation {conv_id} never started running.")
            elif run_state == "RUN_STATE_CANCELLING":
                raise RuntimeError(f"Antigravity conversation {conv_id} was cancelled.")
            time.sleep(poll_interval)
        raise RuntimeError(f"Antigravity conversation {conv_id} timed out after {timeout_seconds}s.")


ADAPTERS: dict[str, AgentAdapter] = {
    "claude-cli": ClaudeCliAdapter(),
    "codex-cli": CodexCliAdapter(),
    "gemini-cli": GeminiCliAdapter(),
    "antigravity-conv": AntigravityConvAdapter(),
}


def get_adapter(name: str) -> AgentAdapter:
    if name not in ADAPTERS:
        known = ", ".join(sorted(ADAPTERS))
        raise ValueError(f"Unknown adapter '{name}'. Supported: {known}")
    return ADAPTERS[name]


def invoke_with_fallback(
    req: AdapterRequest,
    adapter_registry: dict[str, AgentAdapter] | None = None,
) -> AdapterResult:
    """Run the configured role adapter; on QuotaExceededError, run configured fallback if enabled."""
    reg = adapter_registry or ADAPTERS
    primary_name = str(req.role_cfg.get("adapter", "claude-cli"))
    if primary_name not in reg:
        raise ValueError(f"Unknown adapter '{primary_name}'")
    try:
        return reg[primary_name].run(req)
    except QuotaExceededError as exc:
        fb = req.role_cfg.get("fallback") or {}
        if not isinstance(fb, dict) or not fb.get("enabled", False):
            raise
        fb_name = str(fb.get("adapter", "antigravity-conv"))
        if fb_name not in reg:
            raise
        print(f"\n[FALLBACK] {primary_name} hit quota ({exc}) -> switching to {fb_name}...\n", flush=True)
        fb_req = AdapterRequest(
            prompt=req.prompt,
            cwd=req.cwd,
            role_cfg={**req.role_cfg, **fb, "adapter": fb_name},
            read_only=req.read_only,
            session_id="",
            output_file=req.output_file,
            json_schema=req.json_schema,
            dry_run=req.dry_run,
            label=f"Fallback-{req.label}",
        )
        res = reg[fb_name].run(fb_req)
        return AdapterResult(
            text=res.text,
            session_id=exc.session_id or res.session_id,
            adapter=res.adapter,
            dry_run=res.dry_run,
        )
