"""Local small-model AI Director client via OpenAI-compatible HTTP endpoints.

Works out-of-the-box with Ollama (`http://127.0.0.1:11434/v1`), llama.cpp
`llama-server`, LM Studio, vLLM, or any OpenAI-compatible server — zero heavy
PyTorch/CUDA Python dependencies, with lean schemas and 1-shot self-repair
tailored for 7B-14B models on RTX 5060 / 5070 GPUs.
"""

from __future__ import annotations

import base64
import contextlib
import http.client
import json
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar, get_args

from cutcut.config import DirectorConfig
from cutcut.director.llm_utils import (
    UserCancelledError,
    extract_json_payload,
    terminate_process_tree,
    to_openai_strict_schema,
)
from cutcut.director.models import TransitionType

T = TypeVar("T")

HttpRequesterFn = Callable[
    [str, str, dict[str, Any] | None, dict[str, str], float],
    tuple[int, str],
]

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

_SYSTEM_PROMPT = (
    "你是一位专业 CS2 高光集锦剪辑导演。你必须严格遵守用户提供的素材、风格参数与约束，"
    "只输出合法的纯 JSON 对象，绝不输出额外解释或 Markdown 围栏之外的文字。"
)
_MIME_BY_SUFFIX = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}


@dataclass
class LocalLLMStatus:
    """Live availability probe result for a local OpenAI-compatible LLM server."""

    online: bool
    model_found: bool
    base_url: str
    model: str
    available_models: list[str] = field(default_factory=list)
    detail: str = ""


def _parse_http_url(url: str) -> urllib.parse.SplitResult:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"无效的本地模型 URL `{url}`：仅支持 http:// 或 https:// 协议。")
    _ = parsed.port
    return parsed


def _is_loopback_host(hostname: str | None) -> bool:
    return (hostname or "").lower() in _LOOPBACK_HOSTS


def _open_http_connection(
    parsed: urllib.parse.SplitResult,
    timeout_sec: float,
) -> http.client.HTTPConnection:
    host = parsed.hostname
    assert host is not None
    if parsed.scheme.lower() == "https":
        return http.client.HTTPSConnection(host, parsed.port or 443, timeout=timeout_sec)
    return http.client.HTTPConnection(host, parsed.port or 80, timeout=timeout_sec)


def normalize_openai_base_url(raw_url: str) -> str:
    """Normalize a local OpenAI-compatible base URL (appending `/v1` when omitted)."""
    cleaned = raw_url.strip().rstrip("/")
    if not cleaned:
        return "http://127.0.0.1:11434/v1"
    _parse_http_url(cleaned)
    if cleaned.endswith("/chat/completions"):
        return cleaned[: -len("/chat/completions")]
    if cleaned.endswith("/models"):
        return cleaned[: -len("/models")]
    if not cleaned.endswith("/v1") and "/v1/" not in cleaned:
        return f"{cleaned}/v1"
    return cleaned


def _default_http_requester(
    method: str,
    url: str,
    payload: dict[str, Any] | None,
    headers: dict[str, str],
    timeout_sec: float,
) -> tuple[int, str]:
    parsed = _parse_http_url(url)
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    open_fn = (
        urllib.request.build_opener(urllib.request.ProxyHandler({})).open
        if _is_loopback_host(parsed.hostname)
        else urllib.request.urlopen
    )
    try:
        with open_fn(req, timeout=timeout_sec) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            return int(resp.status), body
    except urllib.error.HTTPError as exc:
        err_body = ""
        with contextlib.suppress(Exception):
            err_body = exc.read().decode("utf-8", errors="replace")
        return int(exc.code), err_body


def _build_headers(api_key: str) -> dict[str, str]:
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if api_key.strip():
        headers["Authorization"] = f"Bearer {api_key.strip()}"
    return headers


def _model_matches(target: str, candidate: str) -> bool:
    t = target.strip().lower()
    c = candidate.strip().lower()
    if not t or not c:
        return False
    if c == t or c == f"{t}:latest" or f"{c}:latest" == t:
        return True
    return c.split(":")[0] == t and ":" not in t


def _ollama_origin(base_url: str) -> str:
    """Strip `/v1` suffix from an OpenAI base URL to reach Ollama native `/api/...` routes."""
    cleaned = base_url.strip().rstrip("/")
    if cleaned.endswith("/v1"):
        return cleaned[:-3]
    return cleaned


def unload_local_llm(
    config: DirectorConfig,
    *,
    timeout_sec: float = 3.0,
    http_requester: HttpRequesterFn | None = None,
) -> bool:
    """Best-effort Ollama VRAM eviction (`POST /api/generate` with `keep_alive: 0`).

    Non-Ollama servers (LM Studio / llama-server / vLLM) ignore or 404 this route safely.
    """
    requester = http_requester or _default_http_requester
    base_url = normalize_openai_base_url(config.local_base_url)
    origin = _ollama_origin(base_url)
    model = config.local_model.strip() or "qwen3:8b"
    headers = _build_headers(config.local_api_key)
    try:
        code, _ = requester(
            "POST",
            f"{origin}/api/generate",
            {"model": model, "keep_alive": 0},
            headers,
            timeout_sec,
        )
        return code == 200
    except Exception:
        return False


def probe_local_llm(
    config: DirectorConfig,
    *,
    timeout_sec: float = 1.5,
    http_requester: HttpRequesterFn | None = None,
) -> LocalLLMStatus:
    """Probe the configured local OpenAI-compatible endpoint (`GET /models`)."""
    requester = http_requester or _default_http_requester
    base_url = normalize_openai_base_url(config.local_base_url)
    model = config.local_model.strip() or "qwen3:8b"
    headers = _build_headers(config.local_api_key)

    try:
        status_code, body = requester("GET", f"{base_url}/models", None, headers, timeout_sec)
    except Exception as exc:
        cmd_hint = (
            "（已配置 local_server_cmd，运行时将自动拉起）"
            if config.local_server_cmd
            else f"（可启动 Ollama 并运行 `ollama pull {model}`，或启动 llama-server / LM Studio）"
        )
        return LocalLLMStatus(
            online=False,
            model_found=False,
            base_url=base_url,
            model=model,
            detail=f"未连接到 {base_url}: {exc} {cmd_hint}",
        )

    if status_code != 200:
        return LocalLLMStatus(
            online=False,
            model_found=False,
            base_url=base_url,
            model=model,
            detail=f"{base_url}/models 返回 HTTP {status_code}: {body[:160]}",
        )

    models: list[str] = []
    with contextlib.suppress(json.JSONDecodeError, TypeError):
        parsed = json.loads(body)
        data = parsed.get("data", []) if isinstance(parsed, dict) else []
        for item in data:
            if isinstance(item, dict) and item.get("id"):
                models.append(str(item["id"]))

    found = any(_model_matches(model, m) for m in models)
    if found:
        return LocalLLMStatus(
            online=True,
            model_found=True,
            base_url=base_url,
            model=model,
            available_models=models,
            detail=f"已连接 {base_url} · 模型 {model} 就绪"
            + (" · 多模态=开" if config.local_vision else " · 纯文本快速模式"),
        )

    avail_preview = ", ".join(models[:5]) if models else "无"
    return LocalLLMStatus(
        online=True,
        model_found=False,
        base_url=base_url,
        model=model,
        available_models=models,
        detail=(
            f"服务在线 ({base_url}) 但未检测到模型 `{model}`（当前已安装: {avail_preview}）。"
            f"可运行 `ollama pull {model}` 或在 cutcut.toml 修改 [director].local_model。"
        ),
    )


def build_local_director_schema() -> dict[str, Any]:
    """Lean editorial JSON Schema tailored for 7B-14B local models.

    Omits file paths and redundant match metadata that `_reconcile_ai_plan()`
    always binds back from trusted local records, cutting output tokens ~45%.
    """
    return {
        "type": "object",
        "properties": {
            "bgm_start_offset_sec": {"type": "number", "minimum": 0.0},
            "reasoning_summary": {"type": "string"},
            "intro": {
                "type": "object",
                "properties": {
                    "enabled": {"type": "boolean"},
                    "duration_sec": {"type": "number", "minimum": 0.0, "maximum": 10.0},
                    "title": {"type": "string"},
                    "subtitle": {"type": "string"},
                },
                "required": ["enabled", "duration_sec", "title", "subtitle"],
            },
            "outro": {
                "type": "object",
                "properties": {
                    "enabled": {"type": "boolean"},
                    "duration_sec": {"type": "number", "minimum": 0.0, "maximum": 10.0},
                    "title": {"type": "string"},
                    "subtitle": {"type": "string"},
                },
                "required": ["enabled", "duration_sec", "title", "subtitle"],
            },
            "clips": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "clip_id": {"type": "string"},
                        "keep": {"type": "boolean"},
                        "order_index": {"type": "integer", "minimum": 0},
                        "trim_start_sec": {"type": "number", "minimum": 0.0},
                        "duration_sec": {"type": "number", "minimum": 0.5},
                        "speed": {"type": "number", "minimum": 0.5, "maximum": 2.0},
                        "target_beat_sec": {"type": ["number", "null"]},
                        "transition_after": {
                            "type": "string",
                            "enum": list(get_args(TransitionType)),
                        },
                        "transition_duration_sec": {
                            "type": "number",
                            "minimum": 0.0,
                            "maximum": 1.5,
                        },
                        "kill_offsets_sec": {
                            "type": "array",
                            "items": {"type": "number"},
                        },
                        "reason": {"type": "string"},
                    },
                    "required": [
                        "clip_id",
                        "keep",
                        "order_index",
                        "trim_start_sec",
                        "duration_sec",
                        "speed",
                        "target_beat_sec",
                        "transition_after",
                        "transition_duration_sec",
                        "kill_offsets_sec",
                        "reason",
                    ],
                },
            },
        },
        "required": ["bgm_start_offset_sec", "reasoning_summary", "intro", "outro", "clips"],
    }


def _build_user_content(
    prompt_text: str, image_files: list[Path] | None
) -> str | list[dict[str, Any]]:
    valid_images = [
        img
        for img in (image_files or [])
        if img.is_file() and img.suffix.lower() in _MIME_BY_SUFFIX
    ]
    if not valid_images:
        return prompt_text

    parts: list[dict[str, Any]] = [{"type": "text", "text": prompt_text}]
    for img in valid_images[:4]:
        mime = _MIME_BY_SUFFIX[img.suffix.lower()]
        b64 = base64.b64encode(img.read_bytes()).decode("ascii")
        parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
    return parts


def _extract_chat_message_text(response_body: str) -> str:
    parsed = json.loads(response_body)
    if not isinstance(parsed, dict):
        return response_body
    choices = parsed.get("choices")
    if isinstance(choices, list) and choices:
        msg = choices[0].get("message", {}) if isinstance(choices[0], dict) else {}
        content = msg.get("content", "")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            texts = [
                str(part.get("text", ""))
                for part in content
                if isinstance(part, dict) and part.get("text")
            ]
            return "\n".join(texts)
    return response_body


@contextlib.contextmanager
def _managed_local_server(
    config: DirectorConfig,
    *,
    http_requester: HttpRequesterFn | None,
    on_output_line: Callable[[str], None] | None = None,
) -> Any:
    """Optionally auto-start `config.local_server_cmd` when the local endpoint is offline."""
    if not config.local_server_cmd:
        yield
        return

    status = probe_local_llm(config, timeout_sec=1.0, http_requester=http_requester)
    if status.online:
        yield
        return

    if on_output_line is not None:
        on_output_line(f"正在自动启动本地模型服务: {' '.join(config.local_server_cmd)}")

    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if creationflags:
        kwargs["creationflags"] = creationflags

    proc = subprocess.Popen(config.local_server_cmd, **kwargs)
    try:
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(
                    f"自动启动本地模型服务失败 (exit {proc.returncode}): "
                    f"{' '.join(config.local_server_cmd)}"
                )
            if probe_local_llm(config, timeout_sec=1.0, http_requester=http_requester).online:
                break
            time.sleep(0.5)
        else:
            norm_url = normalize_openai_base_url(config.local_base_url)
            raise TimeoutError(f"等待本地模型服务就绪超时 (30s): {norm_url}")
        yield
    finally:
        terminate_process_tree(proc)


def _request_with_hooks(
    http_requester: HttpRequesterFn | None,
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    *,
    timeout_sec: int,
    soft_timeout: bool = False,
    on_soft_timeout: Callable[[float, str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[int, str]:
    """Execute HTTP POST supporting soft-timeout alerts & immediate socket cancellation."""
    parsed = _parse_http_url(url)
    if cancel_event is not None and cancel_event.is_set():
        raise UserCancelledError("任务已被用户手动终止。")

    active_requester = http_requester or _default_http_requester
    is_default_requester = http_requester is None or http_requester is _default_http_requester
    use_managed_http = is_default_requester and (
        _is_loopback_host(parsed.hostname)
        or not urllib.request.getproxies().get(parsed.scheme.lower())
    )
    if not soft_timeout and cancel_event is None and not use_managed_http:
        return active_requester("POST", url, payload, headers, float(timeout_sec))

    result_box: dict[str, Any] = {}
    done_ev = threading.Event()
    hard_http_timeout = float(max(timeout_sec * 3, 1800) if soft_timeout else timeout_sec)

    conn_lock = threading.Lock()
    active_conn: list[http.client.HTTPConnection | None] = [None]
    active_sock: list[Any] = [None]
    aborted = [False]

    def _abort_connection(worker_thread: threading.Thread) -> None:
        with conn_lock:
            aborted[0] = True
            conn = active_conn[0]
            sock = active_sock[0] or (getattr(conn, "sock", None) if conn is not None else None)
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
        worker_thread.join(timeout=1.0)
        if not worker_thread.is_alive() and conn is not None:
            with contextlib.suppress(Exception):
                conn.close()

    def _worker() -> None:
        conn: http.client.HTTPConnection | None = None
        try:
            if use_managed_http:
                data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                target_path = parsed.path or "/"
                if parsed.query:
                    target_path = f"{target_path}?{parsed.query}"
                conn = _open_http_connection(parsed, hard_http_timeout)
                with conn_lock:
                    if aborted[0]:
                        return
                    active_conn[0] = conn
                conn.connect()
                sock_to_kill = None
                with conn_lock:
                    active_sock[0] = conn.sock
                    if aborted[0]:
                        sock_to_kill = conn.sock
                if sock_to_kill is not None:
                    with contextlib.suppress(OSError):
                        sock_to_kill.shutdown(socket.SHUT_RDWR)
                    return
                conn.request("POST", target_path, body=data, headers=headers)
                resp = conn.getresponse()
                body = resp.read().decode("utf-8", errors="replace")
                result_box["res"] = (int(resp.status), body)
            else:
                result_box["res"] = active_requester(
                    "POST", url, payload, headers, hard_http_timeout
                )
        except Exception as exc:
            result_box["err"] = exc
        finally:
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.close()
            done_ev.set()

    worker = threading.Thread(target=_worker, daemon=True)
    worker.start()
    start_ts = time.monotonic()
    soft_fired = False

    while not done_ev.is_set():
        if cancel_event is not None and cancel_event.is_set():
            _abort_connection(worker)
            raise UserCancelledError("任务已被用户手动终止。")
        elapsed = time.monotonic() - start_ts
        if elapsed >= timeout_sec:
            if not soft_timeout:
                _abort_connection(worker)
                raise TimeoutError(f"本地模型推理超时（{timeout_sec}s）")
            if not soft_fired:
                soft_fired = True
                if on_soft_timeout is not None:
                    with contextlib.suppress(Exception):
                        on_soft_timeout(
                            elapsed,
                            f"本地模型 {payload.get('model')} 仍在推理中 ({int(elapsed)}s)...",
                        )
        done_ev.wait(0.05)

    if cancel_event is not None and cancel_event.is_set():
        raise UserCancelledError("任务已被用户手动终止。")
    if "err" in result_box:
        raise result_box["err"]
    return result_box["res"]


def _post_chat_completion(
    base_url: str,
    headers: dict[str, str],
    messages: list[dict[str, Any]],
    config: DirectorConfig,
    *,
    output_schema: dict[str, Any] | None,
    schema_name: str,
    http_requester: HttpRequesterFn | None,
    soft_timeout: bool,
    on_soft_timeout: Callable[[float, str], None] | None,
    cancel_event: threading.Event | None,
) -> str:
    url = f"{base_url}/chat/completions"
    base_payload: dict[str, Any] = {
        "model": config.local_model.strip() or "qwen3:8b",
        "messages": messages,
        "temperature": config.local_temperature,
        "stream": False,
    }

    format_candidates: list[dict[str, Any] | None] = []
    if output_schema is not None:
        format_candidates.append(
            {
                "type": "json_schema",
                "json_schema": {
                    "name": schema_name,
                    "strict": True,
                    "schema": to_openai_strict_schema(output_schema),
                },
            }
        )
    format_candidates.append({"type": "json_object"})
    format_candidates.append(None)

    last_code = 0
    last_body = ""
    for fmt in format_candidates:
        payload = dict(base_payload)
        if fmt is not None:
            payload["response_format"] = fmt
        try:
            code, body = _request_with_hooks(
                http_requester,
                url,
                payload,
                headers,
                timeout_sec=config.timeout_sec,
                soft_timeout=soft_timeout,
                on_soft_timeout=on_soft_timeout,
                cancel_event=cancel_event,
            )
        except UserCancelledError:
            raise
        except Exception as exc:
            raise RuntimeError(
                f"无法连接本地模型服务 {url} (model={base_payload['model']}): {exc}\n"
                "提示：请确认 Ollama / llama-server / LM Studio 已启动，"
                "或在 cutcut.toml 配置 [director].local_base_url / local_model。"
            ) from exc

        if code == 200:
            return _extract_chat_message_text(body)

        last_code, last_body = code, body
        # Retry with simpler response_format only if server rejected schema/format syntax
        if code in (400, 422) and fmt is not None:
            continue
        break

    raise RuntimeError(
        f"本地模型推理请求失败 (HTTP {last_code}, url={url}, model={base_payload['model']}): "
        f"{last_body[:600]}"
    )


def run_local_llm_prompt(
    prompt_text: str,
    config: DirectorConfig,
    *,
    work_dir: Path,
    image_files: list[Path] | None = None,
    output_schema: dict[str, Any] | None = None,
    schema_name: str = "director_plan",
    validate_fn: Callable[[dict[str, Any]], T] | None = None,
    max_repair_attempts: int = 1,
    http_requester: HttpRequesterFn | None = None,
    soft_timeout: bool = False,
    on_output_line: Callable[[str], None] | None = None,
    on_soft_timeout: Callable[[float, str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[dict[str, Any], T | None]:
    """Call local OpenAI-compatible LLM and optionally validate + 1-shot self-repair JSON."""
    base_url = normalize_openai_base_url(config.local_base_url)
    headers = _build_headers(config.local_api_key)
    model = config.local_model.strip() or "qwen3:8b"

    work_dir.mkdir(parents=True, exist_ok=True)
    (work_dir / "_local_prompt.txt").write_text(prompt_text, encoding="utf-8")

    attached_images = image_files if config.local_vision else None
    user_content = _build_user_content(prompt_text, attached_images)
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {"role": "user", "content": user_content},
    ]

    with _managed_local_server(
        config, http_requester=http_requester, on_output_line=on_output_line
    ):
        try:
            if on_output_line is not None:
                vis_note = "（附带联系表图像）" if attached_images else "（纯文本快速推理）"
                on_output_line(f"正在调用本地模型 {model} @ {base_url} {vis_note}...")

            last_err: Exception | None = None
            last_raw_text = ""

            for attempt in range(max_repair_attempts + 1):
                raw_text = _post_chat_completion(
                    base_url,
                    headers,
                    messages,
                    config,
                    output_schema=output_schema,
                    schema_name=schema_name,
                    http_requester=http_requester,
                    soft_timeout=soft_timeout,
                    on_soft_timeout=on_soft_timeout,
                    cancel_event=cancel_event,
                )
                last_raw_text = raw_text
                try:
                    parsed = extract_json_payload(raw_text)
                    validated = validate_fn(parsed) if validate_fn is not None else None
                    (work_dir / "_local_result.json").write_text(
                        json.dumps(parsed, indent=2, ensure_ascii=False),
                        encoding="utf-8",
                    )
                    return parsed, validated
                except Exception as exc:
                    last_err = exc
                    if attempt >= max_repair_attempts:
                        break
                    if on_output_line is not None:
                        on_output_line(f"本地模型首次输出未通过校验，正在自动自修复重试: {exc}")
                    messages.append({"role": "assistant", "content": raw_text[:4000]})
                    messages.append(
                        {
                            "role": "user",
                            "content": (
                                f"上一次输出未通过 JSON/Schema 校验，报错如下：\n{exc}\n\n"
                                "请修复上述问题，只返回严格合法的纯 JSON 对象，不要附加任何解释。"
                            ),
                        }
                    )

            log_path = work_dir / "_local_llm_error.log"
            log_path.write_text(
                f"ERROR: {last_err}\n\n--- RAW MODEL OUTPUT ---\n{last_raw_text}",
                encoding="utf-8",
            )
            raise RuntimeError(
                f"本地模型 `{model}` 输出解析/校验失败: {last_err}\n完整输出已保存: {log_path}"
            ) from last_err
        finally:
            if config.local_unload_after and not config.local_server_cmd:
                unloaded = unload_local_llm(config, http_requester=http_requester)
                if unloaded and on_output_line is not None:
                    on_output_line(f"已通知 Ollama 卸载模型 {model} 并释放显存。")
