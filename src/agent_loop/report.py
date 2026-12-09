"""Structured review report parsing, normalization, filtering, and Markdown rendering."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any

from .yaml_mini import read_frontmatter

BLOCKING_SEVERITIES = {"Blocker", "Major"}
VALID_SEVERITIES = {"Blocker", "Major", "Minor", "Nit"}


@dataclass
class Finding:
    id: int
    severity: str
    title: str
    file: str = ""
    line: str = ""
    reason: str = ""
    fix: str = ""

    @property
    def is_blocking(self) -> bool:
        return self.severity in BLOCKING_SEVERITIES


@dataclass
class ReviewReport:
    verdict: str  # APPROVE | CHANGES_REQUESTED
    summary: str
    findings: list[Finding] = field(default_factory=list)
    raw_text: str = ""

    @property
    def blocker_count(self) -> int:
        return sum(1 for f in self.findings if f.severity == "Blocker")

    @property
    def major_count(self) -> int:
        return sum(1 for f in self.findings if f.severity == "Major")

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "summary": self.summary,
            "blocker_count": self.blocker_count,
            "major_count": self.major_count,
            "findings": [asdict(f) for f in self.findings],
        }


def _normalize_severity(raw: str) -> str:
    clean = raw.strip().capitalize()
    if clean in VALID_SEVERITIES:
        return clean
    low = clean.lower()
    if "block" in low or "crit" in low or "p0" in low:
        return "Blocker"
    if "maj" in low or "high" in low or "p1" in low:
        return "Major"
    if "min" in low or "med" in low or "p2" in low:
        return "Minor"
    return "Nit"


def _extract_json_blob(text: str) -> dict[str, Any] | None:
    stripped = text.strip()
    if stripped.startswith("{"):
        try:
            obj = json.loads(stripped)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass

    fenced = re.search(r"```(?:json)?\s*\n(\{.*?\})\s*\n```", text, flags=re.DOTALL)
    if fenced:
        try:
            obj = json.loads(fenced.group(1))
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
    return None


def parse_review_output(raw_text: str) -> ReviewReport:
    """Parse reviewer output from structured JSON (preferred) or YAML frontmatter markdown."""
    blob = _extract_json_blob(raw_text)
    if blob is not None and ("verdict" in blob or "findings" in blob):
        findings: list[Finding] = []
        for idx, item in enumerate(blob.get("findings") or [], start=1):
            if not isinstance(item, dict):
                continue
            findings.append(
                Finding(
                    id=int(item.get("id", idx)),
                    severity=_normalize_severity(str(item.get("severity", "Minor"))),
                    title=str(item.get("title", "")).strip() or f"Finding #{idx}",
                    file=str(item.get("file", "")).strip(),
                    line=str(item.get("line", "")).strip(),
                    reason=str(item.get("reason", "")).strip(),
                    fix=str(item.get("fix", "")).strip(),
                )
            )
        has_blocking = any(f.is_blocking for f in findings)
        raw_verdict = str(blob.get("verdict", "")).upper().strip()
        if raw_verdict not in ("APPROVE", "CHANGES_REQUESTED"):
            verdict = "CHANGES_REQUESTED" if has_blocking else "APPROVE"
        else:
            # Enforce severity-verdict consistency: blocking items always require changes
            verdict = "CHANGES_REQUESTED" if has_blocking else raw_verdict
        return ReviewReport(
            verdict=verdict,
            summary=str(blob.get("summary", "")).strip(),
            findings=findings,
            raw_text=raw_text,
        )

    # Fallback: YAML frontmatter Markdown (backwards compatible with hand-authored rubrics)
    fm, body = read_frontmatter(raw_text)
    verdict = str(fm.get("verdict", "")).upper().strip()
    if verdict not in ("APPROVE", "CHANGES_REQUESTED"):
        verdict = "APPROVE" if re.search(r"\bverdict\s*:\s*APPROVE\b", raw_text, re.I) else "CHANGES_REQUESTED"

    findings = []
    pattern = re.compile(r"^[-*]\s*\[(Blocker|Major|Minor|Nit)\]\s*(.+)$", flags=re.IGNORECASE | re.MULTILINE)
    for idx, match in enumerate(pattern.finditer(body), start=1):
        findings.append(
            Finding(
                id=idx,
                severity=_normalize_severity(match.group(1)),
                title=match.group(2).strip(),
            )
        )
    if any(f.is_blocking for f in findings):
        verdict = "CHANGES_REQUESTED"
    summary_lines = [ln.strip() for ln in body.strip().splitlines() if ln.strip() and not ln.startswith("#")]
    summary = summary_lines[0] if summary_lines else ""
    return ReviewReport(verdict=verdict, summary=summary, findings=findings, raw_text=raw_text)


def parse_id_selection(spec: str | None) -> set[int] | None:
    if not spec or not spec.strip():
        return None
    out: set[int] = set()
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            lo_s, _, hi_s = part.partition("-")
            lo, hi = int(lo_s.strip()), int(hi_s.strip())
            out.update(range(min(lo, hi), max(lo, hi) + 1))
        else:
            out.add(int(part))
    return out


def select_findings(
    report: ReviewReport,
    only: set[int] | None = None,
    skip: set[int] | None = None,
    include_non_blocking: bool = False,
) -> list[Finding]:
    """Filter findings for the fixer (--only overrides blocking filter; otherwise Blocker/Major by default)."""
    if only is not None:
        chosen = [f for f in report.findings if f.id in only]
    elif include_non_blocking:
        chosen = list(report.findings)
    else:
        chosen = [f for f in report.findings if f.is_blocking]
    if skip:
        chosen = [f for f in chosen if f.id not in skip]
    return chosen


def render_review_markdown(
    report: ReviewReport,
    round_num: int,
    run_id: str,
    rubric: str,
    adapter: str,
    model: str,
) -> str:
    header = "\n".join(
        [
            "---",
            f"run_id: {run_id}",
            f"round: {round_num}",
            f"rubric: {rubric}",
            f"adapter: {adapter}",
            f"model: {model}",
            f"verdict: {report.verdict}",
            f"blocker_count: {report.blocker_count}",
            f"major_count: {report.major_count}",
            "---",
        ]
    )
    lines = [
        header,
        "",
        f"# Review Report — Round {round_num} (`{report.verdict}`)",
        "",
    ]
    if report.summary:
        lines.extend([report.summary, ""])

    if not report.findings:
        lines.append("No findings reported.")
    else:
        lines.append("## Findings")
        lines.append("")
        for f in report.findings:
            loc = f"`{f.file}`" + (f":{f.line}" if f.line else "") if f.file else ""
            loc_str = f" — {loc}" if loc else ""
            lines.append(f"### #{f.id} [{f.severity}] {f.title}{loc_str}")
            if f.reason:
                lines.append(f"- **Reason**: {f.reason}")
            if f.fix:
                lines.append(f"- **Suggested fix**: {f.fix}")
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def format_findings_for_fixer(findings: list[Finding]) -> str:
    if not findings:
        return "(No structured findings parsed; address all blocking items in the review report.)"
    chunks: list[str] = []
    for f in findings:
        loc = f"{f.file}:{f.line}" if f.line else f.file
        chunks.append(
            f"#{f.id} [{f.severity}] {f.title}\n"
            f"  Location: {loc or '(see report)'}\n"
            f"  Reason  : {f.reason}\n"
            f"  Fix     : {f.fix}"
        )
    return "\n\n".join(chunks)
