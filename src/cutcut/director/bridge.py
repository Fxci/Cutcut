"""Windows native / WSL2 (`Ubuntu-22.04`) bridge for invoking `agy` and `codex` CLIs."""

from __future__ import annotations

import contextlib
import json
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from cutcut.config import DirectorConfig


class UserCancelledError(RuntimeError):
    """Raised when a running director CLI process is manually terminated by the user."""


RunnerFn = Callable[..., subprocess.CompletedProcess[str]]

_DRIVE_RE = re.compile(r"^([A-Za-z]):[\\/](.*)$")
_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\}|\[.*?\])\s*```", re.DOTALL | re.IGNORECASE)
_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif"})
_AGY_STDIN_INSTRUCTION = (
    "Follow all instructions, constraints, and data provided via stdin strictly, "
    "and return ONLY the required JSON object."
)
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


@dataclass
class CLIRuntime:
    """Resolved execution runtime for an external AI CLI (`agy` or `codex`)."""

    cli_name: str
    mode: Literal["native", "wsl"]
    executable: str
    wsl_distro: str | None = None

    @property
    def label(self) -> str:
        if self.mode == "wsl":
            distro = self.wsl_distro or "default"
            return f"WSL2 ({distro}): {self.executable}"
        return f"Windows Native: {self.executable}"


def _coerce_text(data: str | bytes | None) -> str:
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return data


def _terminate_process_tree(proc: subprocess.Popen[str]) -> None:
    """Kill the spawned CLI and any Windows `.CMD` grandchild processes."""
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
                check=False,
                timeout=10,
            )
            return
        except Exception:
            pass
    with contextlib.suppress(OSError):
        proc.kill()


def _default_runner(
    cmd: list[str],
    *,
    input_text: str | None = None,
    timeout: int | None = None,
    cwd: str | None = None,
    soft_timeout: bool = False,
    on_output_line: Callable[[str], None] | None = None,
    on_soft_timeout: Callable[[float, str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE if input_text is not None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=cwd,
    )

    # Fast synchronous path when no streaming, soft-timeout, or cancel hook is active
    has_hooks = (
        soft_timeout
        or on_output_line is not None
        or on_soft_timeout is not None
        or cancel_event is not None
    )
    if not has_hooks:
        try:
            stdout, stderr = proc.communicate(input=input_text, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            _terminate_process_tree(proc)
            try:
                out_tail, err_tail = proc.communicate(timeout=5)
            except Exception:
                out_tail, err_tail = "", ""
            merged_out = _coerce_text(exc.stdout) + _coerce_text(out_tail)
            merged_err = _coerce_text(exc.stderr) + _coerce_text(err_tail)
            raise subprocess.TimeoutExpired(
                cmd,
                timeout if timeout is not None else exc.timeout,
                output=merged_out,
                stderr=merged_err,
            ) from exc
        return subprocess.CompletedProcess(cmd, proc.returncode, stdout=stdout, stderr=stderr)

    # Streaming + soft-timeout + cancellable path (deadlock-free on Windows pipes)
    stdout_chunks: list[str] = []
    stderr_chunks: list[str] = []
    buf_lock = threading.Lock()

    def _feed_stdin() -> None:
        if proc.stdin is None:
            return
        try:
            if input_text is not None:
                proc.stdin.write(input_text)
            proc.stdin.close()
        except OSError:
            pass

    def _drain(stream: Any, target: list[str], *, emit: bool) -> None:
        if stream is None:
            return
        try:
            for line in iter(stream.readline, ""):
                with buf_lock:
                    target.append(line)
                if emit and on_output_line is not None:
                    stripped = line.rstrip("\r\n")
                    if stripped:
                        with contextlib.suppress(Exception):
                            on_output_line(stripped)
        finally:
            with contextlib.suppress(OSError):
                stream.close()

    t_in = threading.Thread(target=_feed_stdin, daemon=True)
    t_out = threading.Thread(
        target=_drain, args=(proc.stdout, stdout_chunks), kwargs={"emit": False}, daemon=True
    )
    t_err = threading.Thread(
        target=_drain, args=(proc.stderr, stderr_chunks), kwargs={"emit": True}, daemon=True
    )
    t_in.start()
    t_out.start()
    t_err.start()

    start_ts = time.monotonic()
    soft_fired = False

    while proc.poll() is None:
        if cancel_event is not None and cancel_event.is_set():
            _terminate_process_tree(proc)
            t_out.join(timeout=2.0)
            t_err.join(timeout=2.0)
            raise UserCancelledError("任务已被用户手动终止。")

        elapsed = time.monotonic() - start_ts
        if timeout is not None and elapsed >= timeout:
            if not soft_timeout:
                _terminate_process_tree(proc)
                t_out.join(timeout=2.0)
                t_err.join(timeout=2.0)
                with buf_lock:
                    merged_out = "".join(stdout_chunks)
                    merged_err = "".join(stderr_chunks)
                raise subprocess.TimeoutExpired(
                    cmd,
                    timeout,
                    output=merged_out,
                    stderr=merged_err,
                )
            if not soft_fired:
                soft_fired = True
                with buf_lock:
                    err_text = "".join(stderr_chunks).strip()
                    out_text = "".join(stdout_chunks).strip()
                src_tail = err_text or out_text
                tail = src_tail[-1500:] if len(src_tail) > 1500 else src_tail
                if on_soft_timeout is not None:
                    with contextlib.suppress(Exception):
                        on_soft_timeout(elapsed, tail)

        if cancel_event is not None:
            cancel_event.wait(0.2)
        else:
            time.sleep(0.2)

    t_in.join(timeout=1.0)
    t_out.join(timeout=2.0)
    t_err.join(timeout=2.0)
    with buf_lock:
        stdout_str = "".join(stdout_chunks)
        stderr_str = "".join(stderr_chunks)
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout=stdout_str, stderr=stderr_str)


def win_to_wsl_path(path: str | Path) -> str:
    """Convert a Windows path (`D:\\Play\\Cutcut`) into its WSL2 `/mnt/d/...` equivalent."""
    raw = str(path).strip()
    if raw.startswith("/"):
        return raw
    resolved = str(Path(raw).resolve()) if not _DRIVE_RE.match(raw) else raw
    match = _DRIVE_RE.match(resolved)
    if not match:
        return resolved.replace("\\", "/")
    drive = match.group(1).lower()
    rest = match.group(2).replace("\\", "/")
    return f"/mnt/{drive}/{rest}"


def _probe_wsl_cli(
    cli_name: str,
    distro: str,
    *,
    which_fn: Callable[[str], str | None] = shutil.which,
    runner: RunnerFn = _default_runner,
) -> CLIRuntime | None:
    wsl_exe = which_fn("wsl") or which_fn("wsl.exe")
    if not wsl_exe:
        return None

    cmd = [wsl_exe]
    if distro.strip():
        cmd.extend(["-d", distro.strip()])
    cmd.extend(["-e", "bash", "-lc", f"command -v {shlex.quote(cli_name)}"])

    try:
        proc = runner(cmd, timeout=10)
    except Exception:
        return None

    if proc.returncode != 0:
        return None

    lines = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
    if not lines:
        return None
    return CLIRuntime(
        cli_name=cli_name,
        mode="wsl",
        executable=lines[-1],
        wsl_distro=distro.strip() or None,
    )


def resolve_cli_runtime(
    cli_name: str,
    config: DirectorConfig,
    *,
    which_fn: Callable[[str], str | None] = shutil.which,
    runner: RunnerFn = _default_runner,
) -> CLIRuntime | None:
    """Resolve `agy` or `codex` across Windows native PATH and configured WSL2 distro."""
    env = config.execution_env

    if env in ("auto", "native"):
        native_exe = which_fn(cli_name)
        if native_exe:
            return CLIRuntime(cli_name=cli_name, mode="native", executable=native_exe)
        if env == "native":
            return None

    if env in ("auto", "wsl"):
        return _probe_wsl_cli(
            cli_name,
            config.wsl_distro,
            which_fn=which_fn,
            runner=runner,
        )

    return None


def probe_director_runtimes(
    config: DirectorConfig,
    *,
    which_fn: Callable[[str], str | None] = shutil.which,
    runner: RunnerFn = _default_runner,
) -> dict[str, CLIRuntime | None]:
    """Probe availability of both `agy` and `codex` for `cutcut doctor`."""
    return {
        "agy": resolve_cli_runtime("agy", config, which_fn=which_fn, runner=runner),
        "codex": resolve_cli_runtime("codex", config, which_fn=which_fn, runner=runner),
    }


def _try_parse_json(text: str) -> Any | None:
    stripped = _THINK_RE.sub("", text).strip()
    if not stripped:
        return None
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        pass

    fence = _FENCE_RE.search(stripped)
    if fence:
        try:
            return json.loads(fence.group(1))
        except json.JSONDecodeError:
            pass

    start = stripped.find("{")
    end = stripped.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(stripped[start : end + 1])
        except json.JSONDecodeError:
            pass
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


def _write_cli_log(
    work_dir: Path,
    provider: str,
    stderr_text: str,
    stdout_text: str,
) -> tuple[Path, str]:
    stderr_full = stderr_text.strip()
    stdout_full = stdout_text.strip()
    log_path = work_dir / f"_{provider}_stderr.log"
    log_text = stderr_full
    if stdout_full:
        log_text = f"{stderr_full}\n\n--- STDOUT ---\n{stdout_full}".strip()
    log_path.write_text(log_text, encoding="utf-8")
    # Show the TAIL of stderr/stdout because CLIs echo headers & prompts first
    tail_source = stderr_full or stdout_full
    tail_preview = tail_source[-1500:] if len(tail_source) > 1500 else tail_source
    prefix = "...(前文已省略)\n" if len(tail_source) > 1500 else ""
    return log_path, f"{prefix}{tail_preview}" if tail_preview else ""


def build_bridge_command(
    runtime: CLIRuntime,
    provider: Literal["agy", "codex"],
    config: DirectorConfig,
    *,
    cwd: Path,
    prompt_file: Path,
    image_files: list[Path] | None = None,
    output_schema_file: Path | None = None,
    output_result_file: Path | None = None,
    which_fn: Callable[[str], str | None] = shutil.which,
) -> tuple[list[str], str | None]:
    """Build exact subprocess command (and optional stdin payload) for native or WSL2 CLI."""
    codex_effort = config.codex_reasoning_effort or (
        "medium" if config.mode == "fast" else ""
    )
    if runtime.mode == "native":
        if provider == "agy":
            # Pipe full prompt over stdin so large multi-match prompts never hit
            # Windows CreateProcess 32,767-char argv limit (WinError 206).
            cmd = [
                runtime.executable,
                "-p",
                _AGY_STDIN_INSTRUCTION,
                "--output-format",
                "json",
            ]
            if config.agy_model:
                cmd.extend(["--model", config.agy_model])
            if config.agy_effort:
                cmd.extend(["--effort", config.agy_effort])
            return cmd, prompt_file.read_text(encoding="utf-8")

        # codex exec reads prompt cleanly from stdin `-`
        cmd = [runtime.executable, "exec"]
        if config.codex_model:
            cmd.extend(["-m", config.codex_model])
        if codex_effort:
            cmd.extend(["-c", f"model_reasoning_effort={codex_effort}"])
        if config.mode == "fast":
            cmd.extend(["--sandbox", "read-only"])
        for img in image_files or ():
            cmd.extend(["-i", str(img.resolve())])
        if output_schema_file is not None:
            cmd.extend(["--output-schema", str(output_schema_file.resolve())])
        if output_result_file is not None:
            cmd.extend(["-o", str(output_result_file.resolve())])
        cmd.append("-")
        return cmd, prompt_file.read_text(encoding="utf-8")

    # WSL2 mode: run via bash login shell and map all Windows paths to /mnt/...
    wsl_exe = which_fn("wsl") or which_fn("wsl.exe") or "wsl.exe"
    wsl_cwd = shlex.quote(win_to_wsl_path(cwd))
    wsl_prompt = shlex.quote(win_to_wsl_path(prompt_file))

    if provider == "agy":
        parts = [
            shlex.quote(runtime.executable),
            "-p",
            shlex.quote(_AGY_STDIN_INSTRUCTION),
            "--output-format",
            "json",
        ]
        if config.agy_model:
            parts.extend(["--model", shlex.quote(config.agy_model)])
        if config.agy_effort:
            parts.extend(["--effort", shlex.quote(config.agy_effort)])
        inner_cmd = f"cd {wsl_cwd} && {' '.join(parts)} < {wsl_prompt}"
    else:
        parts = [shlex.quote(runtime.executable), "exec"]
        if config.codex_model:
            parts.extend(["-m", shlex.quote(config.codex_model)])
        if codex_effort:
            parts.extend(["-c", shlex.quote(f"model_reasoning_effort={codex_effort}")])
        if config.mode == "fast":
            parts.extend(["--sandbox", "read-only"])
        for img in image_files or ():
            parts.extend(["-i", shlex.quote(win_to_wsl_path(img))])
        if output_schema_file is not None:
            parts.extend(["--output-schema", shlex.quote(win_to_wsl_path(output_schema_file))])
        if output_result_file is not None:
            parts.extend(["-o", shlex.quote(win_to_wsl_path(output_result_file))])
        parts.append("-")
        inner_cmd = f"cd {wsl_cwd} && {' '.join(parts)} < {wsl_prompt}"

    wsl_cmd = [wsl_exe]
    if runtime.wsl_distro:
        wsl_cmd.extend(["-d", runtime.wsl_distro])
    wsl_cmd.extend(["-e", "bash", "-lc", inner_cmd])
    return wsl_cmd, None


def run_cli_director_prompt(
    provider: Literal["agy", "codex"],
    prompt_text: str,
    config: DirectorConfig,
    *,
    work_dir: Path,
    media_files: list[Path] | None = None,
    output_schema: dict[str, Any] | None = None,
    which_fn: Callable[[str], str | None] = shutil.which,
    runner: RunnerFn = _default_runner,
    soft_timeout: bool = False,
    on_output_line: Callable[[str], None] | None = None,
    on_soft_timeout: Callable[[float, str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Execute a structured JSON prompt via `agy` or `codex` (Windows native or WSL2)."""
    runtime = resolve_cli_runtime(provider, config, which_fn=which_fn, runner=runner)
    if runtime is None:
        raise RuntimeError(
            f"未检测到 `{provider}` CLI（execution_env={config.execution_env}, "
            f"wsl_distro={config.wsl_distro!r}）。"
            f"请在 Windows 或 WSL2 ({config.wsl_distro}) 中确认已安装 `{provider}`，"
            "或改用 `--provider manual` / `--provider rule`。"
        )

    work_dir.mkdir(parents=True, exist_ok=True)

    # Translate attached media paths; pass images natively via `-i` for Codex
    final_prompt = prompt_text
    codex_images: list[Path] = []
    if media_files:
        formatted_refs: list[str] = []
        for mf in media_files:
            if provider == "codex" and mf.suffix.lower() in _IMAGE_SUFFIXES:
                codex_images.append(mf)
                continue
            ref_path = win_to_wsl_path(mf) if runtime.mode == "wsl" else str(mf.resolve())
            if provider == "agy":
                formatted_refs.append(f"@{ref_path}")
            else:
                formatted_refs.append(ref_path)
        if codex_images:
            names = ", ".join(img.name for img in codex_images)
            final_prompt = f"{final_prompt}\n\nAttached images (via --image): {names}"
        if formatted_refs:
            final_prompt = f"{final_prompt}\n\nAttached media files:\n" + "\n".join(formatted_refs)

    prompt_file = work_dir / f"_{provider}_prompt.txt"
    prompt_file.write_text(final_prompt, encoding="utf-8")

    schema_file: Path | None = None
    if output_schema is not None:
        schema_payload = (
            to_openai_strict_schema(output_schema) if provider == "codex" else output_schema
        )
        schema_file = work_dir / f"_{provider}_schema.json"
        schema_file.write_text(json.dumps(schema_payload, indent=2), encoding="utf-8")

    result_file = work_dir / f"_{provider}_result.json" if provider == "codex" else None
    if result_file is not None and result_file.exists():
        result_file.unlink()

    cmd, stdin_payload = build_bridge_command(
        runtime,
        provider,
        config,
        cwd=work_dir,
        prompt_file=prompt_file,
        image_files=codex_images or None,
        output_schema_file=schema_file,
        output_result_file=result_file,
        which_fn=which_fn,
    )

    run_kwargs: dict[str, Any] = {
        "input_text": stdin_payload,
        "timeout": config.timeout_sec,
        "cwd": str(work_dir) if runtime.mode == "native" else None,
    }
    if (
        soft_timeout
        or on_output_line is not None
        or on_soft_timeout is not None
        or cancel_event is not None
    ):
        run_kwargs.update(
            {
                "soft_timeout": soft_timeout,
                "on_output_line": on_output_line,
                "on_soft_timeout": on_soft_timeout,
                "cancel_event": cancel_event,
            }
        )

    try:
        proc = runner(cmd, **run_kwargs)
    except UserCancelledError:
        raise
    except subprocess.TimeoutExpired as exc:
        log_path, tail = _write_cli_log(
            work_dir,
            provider,
            _coerce_text(exc.stderr),
            _coerce_text(exc.stdout),
        )
        detail = f"\n超时前输出尾部:\n{tail}" if tail else ""
        raise RuntimeError(
            f"`{provider}` CLI 执行超时（{config.timeout_sec}s, mode={config.mode}, "
            f"runtime={runtime.label}）。\n"
            f"完整日志: {log_path}\n"
            "提示: 可改用 `--mode fast` 加速，或通过 `--timeout <秒>` / "
            "`cutcut.toml [director].timeout_sec` 提高超时上限。"
            f"{detail}"
        ) from exc

    if proc.returncode != 0:
        log_path, tail = _write_cli_log(
            work_dir,
            provider,
            proc.stderr or "",
            proc.stdout or "",
        )
        raise RuntimeError(
            f"`{provider}` CLI failed (exit {proc.returncode}, runtime={runtime.label}):\n"
            f"完整日志: {log_path}\n"
            f"错误尾部:\n{tail}"
        )

    if result_file is not None and result_file.exists():
        raw_output = result_file.read_text(encoding="utf-8")
    else:
        raw_output = proc.stdout or ""

    return extract_json_payload(raw_output)
