"""Shared LLM utility helpers for JSON extraction, strict schema, cancellation, and reaping."""

from __future__ import annotations

import contextlib
import json
import re
import subprocess
import sys
from typing import Any


class UserCancelledError(RuntimeError):
    """Raised when a running director CLI or local LLM request is cancelled by the user."""


_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\}|\[.*?\])\s*```", re.DOTALL | re.IGNORECASE)
_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_STRICT_UNSUPPORTED_KEYS = frozenset(
    {
        "default",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        "minLength",
        "maxLength",
        "pattern",
        "format",
        "minItems",
        "maxItems",
        "uniqueItems",
    }
)


def to_openai_strict_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Convert a Pydantic JSON Schema into OpenAI Strict Structured Outputs schema.

    OpenAI `--output-schema` strict mode requires:
    - Every object schema sets `"additionalProperties": false`
    - Every key in `"properties"` appears in `"required"`
    - No sibling keywords alongside `"$ref"`
    - Unsupported validation keywords (`default`, `minimum`, `maximum`, etc.) removed
    """

    def _transform(node: Any) -> Any:
        if isinstance(node, list):
            return [_transform(item) for item in node]
        if not isinstance(node, dict):
            return node

        # OpenAI strict mode forbids sibling keywords next to `$ref`
        if "$ref" in node:
            return {"$ref": node["$ref"]}

        # Preserve numeric bounds in description before stripping unsupported keywords
        bound_parts: list[str] = []
        for k in ("minimum", "exclusiveMinimum", "maximum", "exclusiveMaximum"):
            if k in node:
                bound_parts.append(f"{k}={node[k]}")

        out: dict[str, Any] = {}
        for key, val in node.items():
            if key in _STRICT_UNSUPPORTED_KEYS:
                continue
            if key in ("$defs", "definitions") and isinstance(val, dict):
                out[key] = {dk: _transform(dv) for dk, dv in val.items()}
            elif key == "properties" and isinstance(val, dict):
                out[key] = {pk: _transform(pv) for pk, pv in val.items()}
            elif key in ("items", "additionalProperties") and isinstance(val, dict):
                out[key] = _transform(val)
            elif key in ("anyOf", "oneOf", "allOf") and isinstance(val, list):
                out[key] = [_transform(item) for item in val]
            else:
                out[key] = val

        if bound_parts:
            bounds_note = f"({', '.join(bound_parts)})"
            existing_desc = str(out.get("description", "")).strip()
            out["description"] = f"{existing_desc} {bounds_note}".strip()

        if out.get("type") == "object" or "properties" in out:
            out["type"] = "object"
            props = out.get("properties")
            if isinstance(props, dict):
                out["required"] = list(props.keys())
            out["additionalProperties"] = False

        return out

    return _transform(schema)


def terminate_process_tree(proc: subprocess.Popen[Any]) -> None:
    """Kill a spawned process and any Windows `.CMD` grandchild processes, then reap it."""
    if proc.poll() is not None:
        return
    killed = False
    pid = getattr(proc, "pid", None)
    if (
        sys.platform == "win32"
        and isinstance(pid, int)
        and not isinstance(pid, bool)
        and pid > 0
    ):
        try:
            res = subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                check=False,
                timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            killed = res.returncode == 0
        except Exception:
            killed = False
    if not killed:
        with contextlib.suppress(OSError):
            proc.kill()
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        proc.wait(timeout=2.0)


def _try_parse_json(text: str) -> Any | None:
    stripped = _THINK_RE.sub("", text).strip()
    if not stripped:
        return None
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        pass

    for fence in _FENCE_RE.finditer(stripped):
        try:
            return json.loads(fence.group(1))
        except json.JSONDecodeError:
            continue

    decoder = json.JSONDecoder()
    pos = 0
    while True:
        start = stripped.find("{", pos)
        if start == -1:
            break
        try:
            obj, _ = decoder.raw_decode(stripped, start)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
        pos = start + 1
    return None


def extract_json_payload(raw_text: str) -> dict[str, Any]:
    """Extract a JSON object from direct JSON, fenced markdown, or `agy --output-format json`."""
    parsed = _try_parse_json(raw_text)
    if isinstance(parsed, dict):
        # Unwrap common headless CLI JSON envelopes (e.g. agy --output-format json)
        for wrapper_key in ("response", "result", "output_text", "text", "content"):
            inner = parsed.get(wrapper_key)
            if isinstance(inner, dict):
                return inner
            if isinstance(inner, str):
                inner_parsed = _try_parse_json(inner)
                if isinstance(inner_parsed, dict):
                    return inner_parsed
        return parsed

    raise ValueError(
        "AI Director CLI did not return a valid JSON object. "
        f"Raw output preview: {raw_text[:300]!r}"
    )
