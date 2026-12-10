"""Minimal zero-dependency YAML and frontmatter parser/dumper for agent-loop."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any


def _strip_comment(value: str) -> str:
    in_single = False
    in_double = False
    for idx, ch in enumerate(value):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or value[idx - 1].isspace():
                return value[:idx].strip()
    return value.strip()


def _split_inline_list(inner: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    for ch in inner:
        if ch == "'" and not in_double:
            in_single = not in_single
            buf.append(ch)
        elif ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
        elif ch == "," and not in_single and not in_double:
            item = "".join(buf).strip()
            if item:
                parts.append(item)
            buf = []
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def parse_scalar(raw: str) -> Any:
    val = _strip_comment(raw)
    if not val:
        return ""
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        return [parse_scalar(x) for x in _split_inline_list(inner)]
    if val == "{}":
        return {}
    if (val.startswith('"') and val.endswith('"')) or (
        val.startswith("'") and val.endswith("'")
    ):
        if len(val) >= 2:
            return val[1:-1].replace('\\"', '"').replace("\\n", "\n")
    low = val.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low in ("null", "~"):
        return None
    if re.fullmatch(r"-?\d+", val):
        return int(val)
    if re.fullmatch(r"-?\d+\.\d+", val):
        return float(val)
    return val


def parse_yaml(text: str) -> dict[str, Any]:
    """Parse nested YAML mappings and lists (block and inline) using stdlib only."""
    lines = text.splitlines()
    root: dict[str, Any] = {}
    # Stack holds (indent, container, pending_key_if_parent_dict)
    stack: list[tuple[int, Any]] = [(-1, root)]

    idx = 0
    total = len(lines)
    while idx < total:
        raw_line = lines[idx]
        idx += 1
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))

        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]

        # Block list item: "- value" or "- key: value"
        if stripped.startswith("- ") or stripped == "-":
            item_raw = stripped[2:].strip() if stripped.startswith("- ") else ""
            if not isinstance(parent, list):
                continue
            if not item_raw:
                child_dict: dict[str, Any] = {}
                parent.append(child_dict)
                stack.append((indent, child_dict))
                continue
            if ":" in item_raw and not item_raw.startswith(('"', "'")):
                k, _, rest = item_raw.partition(":")
                k = k.strip()
                rest = _strip_comment(rest.strip())
                child_dict = {k: parse_scalar(rest) if rest else {}}
                parent.append(child_dict)
                stack.append((indent, child_dict))
                continue
            parent.append(parse_scalar(item_raw))
            continue

        if ":" not in stripped or not isinstance(parent, dict):
            continue

        key, _, rest_raw = stripped.partition(":")
        key = key.strip()
        rest = _strip_comment(rest_raw.strip())

        # Multiline block scalar (| or >)
        if rest in ("|", ">", "|-", ">-"):
            block_lines: list[str] = []
            block_indent: int | None = None
            while idx < total:
                nxt = lines[idx]
                if not nxt.strip():
                    block_lines.append("")
                    idx += 1
                    continue
                nxt_indent = len(nxt) - len(nxt.lstrip(" "))
                if nxt_indent <= indent:
                    break
                if block_indent is None:
                    block_indent = nxt_indent
                block_lines.append(nxt[block_indent:])
                idx += 1
            joined = "\n".join(block_lines).rstrip("\n")
            if rest.startswith(">"):
                joined = re.sub(r"(?<!\n)\n(?!\n)", " ", joined)
            parent[key] = joined
            continue

        if not rest:
            # Look ahead to decide whether the nested container is a list or a dict
            container: Any = {}
            look = idx
            while look < total:
                la = lines[look].strip()
                if not la or la.startswith("#"):
                    look += 1
                    continue
                la_indent = len(lines[look]) - len(lines[look].lstrip(" "))
                if la_indent > indent and (la.startswith("- ") or la == "-"):
                    container = []
                break
            parent[key] = container
            stack.append((indent, container))
        else:
            parent[key] = parse_scalar(rest)

    return root


def _fmt_scalar(val: Any) -> str:
    if val is None:
        return "null"
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    s = str(val)
    if s == "" or any(ch in s for ch in (":", "#", "[", "]", "{", "}", ",", "\n", '"')) or s.strip() != s:
        escaped = s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
        return f'"{escaped}"'
    return s


def _dump_kv(key: str, val: Any, indent: int, first_prefix: str = "") -> list[str]:
    pad = " " * indent
    lead = first_prefix if first_prefix else pad
    if isinstance(val, dict):
        if not val:
            return [f"{lead}{key}: {{}}"]
        return [f"{lead}{key}:", dump_yaml(val, indent + 2)]
    if isinstance(val, list):
        if not val:
            return [f"{lead}{key}: []"]
        # Use compact inline list for short lists of simple scalars
        if all(not isinstance(x, (dict, list)) for x in val) and len(val) <= 4 and all(len(str(x)) <= 24 for x in val):
            inner = ", ".join(_fmt_scalar(x) for x in val)
            return [f"{lead}{key}: [{inner}]"]
        lines = [f"{lead}{key}:"]
        for item in val:
            if isinstance(item, dict) and item:
                items = list(item.items())
                fk, fv = items[0]
                lines.extend(_dump_kv(fk, fv, indent + 4, first_prefix=f"{pad}  - "))
                for sk, sv in items[1:]:
                    lines.extend(_dump_kv(sk, sv, indent + 4))
            else:
                lines.append(f"{pad}  - {_fmt_scalar(item)}")
        return lines
    return [f"{lead}{key}: {_fmt_scalar(val)}"]


def dump_yaml(data: dict[str, Any], indent: int = 0) -> str:
    """Serialize a dict/list structure into clean, readable YAML."""
    out: list[str] = []
    for key, val in data.items():
        out.extend(_dump_kv(key, val, indent))
    return "\n".join(out)


def read_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", text, flags=re.DOTALL)
    if not m:
        return {}, text
    return parse_yaml(m.group(1)), m.group(2)


def update_frontmatter_file(path: Path, updates: dict[str, Any]) -> None:
    """In-place update of YAML frontmatter fields while preserving comments & body."""
    text = path.read_text(encoding="utf-8")
    m = re.match(r"^(---\s*\n)(.*?)(\n---\s*\n?)(.*)$", text, flags=re.DOTALL)
    if not m:
        raise ValueError(f"Missing YAML frontmatter in {path}")
    fm_lines = m.group(2).splitlines()

    for key, val in updates.items():
        target_key = key.split(".")[-1]
        replaced = False
        for i, line in enumerate(fm_lines):
            match = re.match(rf"^(\s*{re.escape(target_key)}:\s*)([^#\n]*)(#.*)?$", line)
            if match:
                prefix, _, comment = match.groups()
                suffix = f" {comment}" if comment else ""
                fm_lines[i] = f"{prefix}{_fmt_scalar(val)}{suffix}"
                replaced = True
                break
        if not replaced and "." not in key:
            fm_lines.append(f"{key}: {_fmt_scalar(val)}")

    path.write_text(m.group(1) + "\n".join(fm_lines) + m.group(3) + m.group(4), encoding="utf-8")
