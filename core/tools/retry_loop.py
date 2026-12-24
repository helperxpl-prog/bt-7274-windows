"""
core/tools/retry_loop.py — Strict 3-Attempt LLM Tool Self-Correction Loop.

Default backend is BT-7274's `AIRouter` (Gemini 3 Flash / `gemini-3-flash-preview`),
with a pluggable `model_call(messages, tools)` hook for OpenAI-compatible/Ollama
fallbacks and deterministic mocked unit tests.
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from core.ai_router import AIRouter
from core.tools.router import ToolResult, ToolRouter, build_default_router
from core.tools.schemas import to_gemini_function_declarations

log = logging.getLogger("bt7274.tools.retry_loop")

MAX_ATTEMPTS = 3
_BACKOFF_SECONDS = (0.5, 1.0, 2.0)

ModelCallFn = Callable[[list[dict[str, Any]], list[dict[str, Any]]], dict[str, Any]]


@dataclass
class RetryLoopResult:
    ok: bool
    attempts: int
    assistant_text: str = ""
    final_result: Optional[ToolResult] = None
    history: list[dict[str, Any]] = field(default_factory=list)
    summary: str = ""


def _is_rate_limit_error(exc: Exception) -> bool:
    low = str(exc).lower()
    return "429" in low or "rate limit" in low or "resource_exhausted" in low or "quota" in low


def _default_model_call(messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> dict[str, Any]:
    """Call BT-7274's active AIRouter (Gemini 3 Flash by default) and return normalized response."""
    router = AIRouter()
    content_parts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    error_msg = ""

    for event in router.stream_chat(messages=messages, tools=tools, max_tokens=1536, timeout=60.0):
        if event.type == "delta" and event.text:
            content_parts.append(event.text)
        elif event.type == "done":
            if event.content and not content_parts:
                content_parts.append(event.content)
            if event.tool_calls:
                tool_calls.extend(event.tool_calls)
        elif event.type == "error":
            error_msg = event.error

    if error_msg and not tool_calls and not content_parts:
        raise RuntimeError(error_msg)

    return {
        "content": "".join(content_parts).strip(),
        "tool_calls": tool_calls,
    }


def _extract_tool_call(response: dict[str, Any]) -> tuple[Optional[str], dict[str, Any]]:
    tool_calls = response.get("tool_calls") or []
    if not tool_calls:
        return None, {}
    first = tool_calls[0]
    if isinstance(first, dict):
        if "function" in first and isinstance(first["function"], dict):
            fn = first["function"]
            name = str(fn.get("name") or "").strip()
            raw_args = fn.get("arguments", {})
        else:
            name = str(first.get("name") or "").strip()
            raw_args = first.get("arguments", first.get("args", {}))
        if isinstance(raw_args, str):
            try:
                raw_args = json.loads(raw_args)
            except json.JSONDecodeError:
                raw_args = {"_raw": raw_args}
        if not isinstance(raw_args, dict):
            raw_args = {}
        return name or None, raw_args
    return None, {}


def _format_error_feedback(attempt: int, max_attempts: int, args: dict[str, Any], result: ToolResult) -> str:
    errors_list = result.data.get("errors") if isinstance(result.data, dict) else None
    lines = [
        f"Tool '{result.tool_name}' FAILED on attempt {attempt}/{max_attempts}.",
        f"error_code: {result.error_code or 'UNKNOWN'}",
        f"failing_args: {json.dumps(args, ensure_ascii=False)[:800]}",
    ]
    if errors_list:
        lines.append("parsed_errors:")
        for e in errors_list[:10]:
            lines.append(
                f"  - line {e.get('line')}, col {e.get('column')} [{e.get('level')}]: {e.get('message')}"
            )
    if result.stderr:
        lines.append(f"stderr:\n{result.stderr[:2000]}")
    lines.append("Fix the issue and emit a corrected tool call.")
    return "\n".join(lines)


def _format_failure_summary(attempts: int, max_attempts: int, result: Optional[ToolResult]) -> str:
    if result is None:
        return f"Stopped after {attempts}/{max_attempts} attempt(s) with no tool result."
    snippet = (result.stderr or result.stdout or "Unknown error").strip()[:400]
    hint = ""
    if result.error_code == "ARDUINO_CLI_MISSING":
        hint = " Install `arduino-cli` and retry."
    elif result.error_code == "COMPILE_ERROR":
        hint = " Review the syntax/header error above and apply a manual fix."
    return (
        f"Tool '{result.tool_name}' failed after {attempts}/{max_attempts} attempt(s) "
        f"(error_code={result.error_code or 'UNKNOWN'}): {snippet}{hint}"
    )


def run_tool_retry_loop(
    user_prompt: str,
    *,
    tool_router: Optional[ToolRouter] = None,
    model_call: Optional[ModelCallFn] = None,
    tool_names: Optional[list[str]] = None,
    max_attempts: int = MAX_ATTEMPTS,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> RetryLoopResult:
    """Execute a bounded tool-calling self-correction loop (max 3 attempts by default)."""
    eff_max = max(1, min(int(max_attempts), MAX_ATTEMPTS))
    router = tool_router or build_default_router()
    call_fn = model_call or _default_model_call
    tools = to_gemini_function_declarations(tool_names)

    messages: list[dict[str, Any]] = [{"role": "user", "content": user_prompt}]
    last_result: Optional[ToolResult] = None
    last_text = ""

    for attempt in range(1, eff_max + 1):
        # Transient 429 / rate-limit retry with short backoff
        response: Optional[dict[str, Any]] = None
        last_exc: Optional[Exception] = None
        for rl_try in range(len(_BACKOFF_SECONDS)):
            try:
                response = call_fn(list(messages), tools)
                break
            except Exception as exc:
                last_exc = exc
                if _is_rate_limit_error(exc) and rl_try < len(_BACKOFF_SECONDS) - 1:
                    delay = _BACKOFF_SECONDS[rl_try]
                    log.warning("Rate limited on tool loop attempt %d; backing off %.1fs", attempt, delay)
                    sleep_fn(delay)
                    continue
                return RetryLoopResult(
                    ok=False,
                    attempts=attempt,
                    assistant_text="",
                    final_result=None,
                    history=messages,
                    summary=f"Model call failed on attempt {attempt}/{eff_max}: {exc}",
                )

        if response is None:
            return RetryLoopResult(
                ok=False,
                attempts=attempt,
                assistant_text="",
                final_result=None,
                history=messages,
                summary=f"Model call failed on attempt {attempt}/{eff_max}: {last_exc}",
            )

        last_text = str(response.get("content") or "").strip()
        tool_name, tool_args = _extract_tool_call(response)

        if not tool_name:
            return RetryLoopResult(
                ok=True,
                attempts=attempt,
                assistant_text=last_text,
                final_result=None,
                history=messages,
                summary=last_text or "Completed without tool call.",
            )

        result = router.dispatch(tool_name, tool_args)
        last_result = result

        if result.ok:
            return RetryLoopResult(
                ok=True,
                attempts=attempt,
                assistant_text=last_text,
                final_result=result,
                history=messages,
                summary=result.stdout.strip() or f"Tool '{tool_name}' succeeded on attempt {attempt}/{eff_max}.",
            )

        # Non-retryable error (e.g., missing binary, path traversal, upload denied)
        if not result.retryable:
            return RetryLoopResult(
                ok=False,
                attempts=attempt,
                assistant_text=last_text,
                final_result=result,
                history=messages,
                summary=_format_failure_summary(attempt, eff_max, result),
            )

        # Append structured error feedback for next self-correction attempt
        feedback = _format_error_feedback(attempt, eff_max, tool_args, result)
        messages.append(
            {
                "role": "assistant",
                "content": last_text or f"Called tool {tool_name}.",
                "tool_calls": [{"name": tool_name, "arguments": tool_args}],
            }
        )
        messages.append(
            {
                "role": "user",
                "content": feedback,
            }
        )

    return RetryLoopResult(
        ok=False,
        attempts=eff_max,
        assistant_text=last_text,
        final_result=last_result,
        history=messages,
        summary=_format_failure_summary(eff_max, eff_max, last_result),
    )


__all__ = ["MAX_ATTEMPTS", "ModelCallFn", "RetryLoopResult", "run_tool_retry_loop"]
