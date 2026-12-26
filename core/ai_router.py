"""
core/ai_router.py — Unified Multi-Backend AI Router & Local Server Discovery.

Supports:
  - Google Gemini (Live Voice + REST multimodal/tools)
  - Ollama (http://localhost:11434 — /api/tags, /api/chat streaming + images + tools)
  - LM Studio (http://localhost:1234 — OpenAI-compatible SSE + images + tools)
  - Groq Cloud (https://api.groq.com/openai/v1)
  - OpenRouter (https://openrouter.ai/api/v1)
  - Any custom OpenAI-compatible endpoint

Also provides:
  - `scan_local_llm_servers()` for zero-friction onboarding discovery
  - `test_provider_connection()` with live diagnostics and model discovery
  - `to_openai_tools()` schema normalizer for Gemini -> OpenAI/Ollama tool schemas
"""
from __future__ import annotations

import base64
import concurrent.futures
import json
import logging
import re
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Generator, Optional

import requests

from memory.config_manager import DEFAULT_GEMINI_MODEL, PROVIDER_DEFAULTS, get_ai_config

log = logging.getLogger("bt7274.ai_router")

_SENT_END = re.compile(r"(?<=[.!?])\s+|(?<=\n)\s*\n")
_AIOHTTP_REQUIRED_ATTRS = (
    "ClientConnectorError",
    "ClientOSError",
    "ServerDisconnectedError",
    "ClientSession",
)


def sanitize_broken_aiohttp() -> None:
    """Hide partial/namespace ``aiohttp`` installs so ``google.genai`` falls back to ``httpx``."""
    mod = sys.modules.get("aiohttp")
    if mod is None:
        if "aiohttp" in sys.modules:
            return
        try:
            import aiohttp as _aio
            mod = _aio
        except ImportError:
            return
        except Exception:
            sys.modules["aiohttp"] = None  # type: ignore[assignment]
            return
    if not all(hasattr(mod, attr) for attr in _AIOHTTP_REQUIRED_ATTRS):
        sys.modules["aiohttp"] = None  # type: ignore[assignment]


def import_google_genai():
    """Import ``(google.genai, google.genai.types)`` safely even with incomplete ``aiohttp``."""
    sanitize_broken_aiohttp()
    from google import genai
    from google.genai import types
    return genai, types


@dataclass
class ConnectionTestResult:
    ok: bool
    provider: str
    latency_ms: int
    message: str
    models: list[str] = field(default_factory=list)
    diagnostic: str = ""


@dataclass
class StreamEvent:
    type: str  # "delta" | "sentence" | "done" | "error"
    text: str = ""
    content: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    error: str = ""


def _normalize_openai_v1(base_url: str) -> str:
    url = (base_url or "").strip().rstrip("/")
    if not url:
        return "http://localhost:1234/v1"
    if url.endswith("/chat/completions"):
        url = url[: -len("/chat/completions")]
    if url.endswith("/models"):
        url = url[: -len("/models")]
    if not url.endswith("/v1") and not re.search(r"/v\d+$", url):
        url = f"{url}/v1"
    return url


def _convert_schema_types(node: Any) -> Any:
    """Recursively lowercase Gemini schema types ('OBJECT' -> 'object') for OpenAI/Ollama."""
    if isinstance(node, dict):
        out: dict[str, Any] = {}
        for k, v in node.items():
            if k == "type" and isinstance(v, str):
                out[k] = v.lower()
            else:
                out[k] = _convert_schema_types(v)
        return out
    if isinstance(node, list):
        return [_convert_schema_types(item) for item in node]
    return node


def to_openai_tools(declarations: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Convert BT-7274 Gemini-style TOOL declarations to OpenAI/Ollama tool list."""
    tools: list[dict[str, Any]] = []
    for d in declarations or ():
        if not isinstance(d, dict):
            continue
        name = str(d.get("name") or "").strip()
        if not name:
            continue
        params = _convert_schema_types(d.get("parameters") or {"type": "object", "properties": {}})
        if not isinstance(params, dict):
            params = {"type": "object", "properties": {}}
        params.setdefault("type", "object")
        params.setdefault("properties", {})
        tools.append(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": str(d.get("description") or "")[:1024],
                    "parameters": params,
                },
            }
        )
    return tools


# ── Local LLM Auto-Discovery ─────────────────────────────────────────────────

def _probe_ollama(url: str = "http://localhost:11434", timeout: float = 1.2) -> dict[str, Any]:
    clean_url = url.rstrip("/")
    t0 = time.monotonic()
    try:
        resp = requests.get(f"{clean_url}/api/tags", timeout=timeout)
        latency = int((time.monotonic() - t0) * 1000)
        if resp.status_code == 200:
            models = [m.get("name", "") for m in resp.json().get("models", []) if m.get("name")]
            return {
                "provider": "ollama",
                "name": "Ollama (Local)",
                "url": clean_url,
                "online": True,
                "latency_ms": latency,
                "models": models,
                "error": "",
            }
        return {
            "provider": "ollama",
            "name": "Ollama (Local)",
            "url": clean_url,
            "online": False,
            "latency_ms": latency,
            "models": [],
            "error": f"HTTP {resp.status_code}",
        }
    except Exception as exc:
        return {
            "provider": "ollama",
            "name": "Ollama (Local)",
            "url": clean_url,
            "online": False,
            "latency_ms": 0,
            "models": [],
            "error": str(exc),
        }


def _probe_lmstudio(url: str = "http://localhost:1234", timeout: float = 1.2) -> dict[str, Any]:
    clean_url = url.rstrip("/")
    v1 = _normalize_openai_v1(clean_url)
    t0 = time.monotonic()
    try:
        resp = requests.get(f"{v1}/models", timeout=timeout)
        latency = int((time.monotonic() - t0) * 1000)
        if resp.status_code == 200:
            data = resp.json().get("data", [])
            models = [m.get("id", "") for m in data if m.get("id")]
            return {
                "provider": "lmstudio",
                "name": "LM Studio (Local)",
                "url": clean_url,
                "online": True,
                "latency_ms": latency,
                "models": models,
                "error": "",
            }
        return {
            "provider": "lmstudio",
            "name": "LM Studio (Local)",
            "url": clean_url,
            "online": False,
            "latency_ms": latency,
            "models": [],
            "error": f"HTTP {resp.status_code}",
        }
    except Exception as exc:
        return {
            "provider": "lmstudio",
            "name": "LM Studio (Local)",
            "url": clean_url,
            "online": False,
            "latency_ms": 0,
            "models": [],
            "error": str(exc),
        }


_LOCAL_SCAN_CACHE: list[dict[str, Any]] | None = None
_LOCAL_SCAN_TIME: float = 0.0
_LOCAL_SCAN_LOCK = threading.Lock()
_LOCAL_SCAN_TTL: float = 45.0


def scan_local_llm_servers(timeout: float = 0.8, force_refresh: bool = False) -> list[dict[str, Any]]:
    """Scan default Ollama (11434) and LM Studio (1234) ports concurrently with TTL caching."""
    global _LOCAL_SCAN_CACHE, _LOCAL_SCAN_TIME
    eff_timeout = max(0.3, min(float(timeout), 1.0))
    now = time.monotonic()
    with _LOCAL_SCAN_LOCK:
        if (
            not force_refresh
            and _LOCAL_SCAN_CACHE is not None
            and (now - _LOCAL_SCAN_TIME) < _LOCAL_SCAN_TTL
        ):
            return [dict(item) for item in _LOCAL_SCAN_CACHE]

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f_ol = pool.submit(_probe_ollama, "http://localhost:11434", eff_timeout)
        f_lm = pool.submit(_probe_lmstudio, "http://localhost:1234", eff_timeout)
        results = [f_ol.result(), f_lm.result()]

    with _LOCAL_SCAN_LOCK:
        _LOCAL_SCAN_CACHE = [dict(item) for item in results]
        _LOCAL_SCAN_TIME = time.monotonic()
    return results


# ── Live Connection Diagnostics ──────────────────────────────────────────────

def _extract_error_message(body: str) -> str:
    """Extract clean human-readable message from JSON API error bodies."""
    raw = (body or "").strip()
    if not raw:
        return ""
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            err = parsed.get("error")
            if isinstance(err, dict):
                msg = str(err.get("message") or "").strip()
                if msg:
                    return msg[:220]
            elif isinstance(err, str) and err.strip():
                return err.strip()[:220]
            msg = str(parsed.get("message") or "").strip()
            if msg:
                return msg[:220]
    except Exception:
        pass
    return raw[:180]


def _format_http_diag(status: int, body: str, provider: str) -> str:
    low = (body or "").lower()
    detail = _extract_error_message(body)
    if status == 402:
        suffix = f" ({detail})" if detail else ""
        return (
            f"{provider} 402: Insufficient credits or key limit reached{suffix}. "
            "Switch to a :free model, top up credits, or use Gemini (gemini-helium)."
        )
    if status in (401, 403):
        return f"Authentication failed (HTTP {status}). Verify your {provider} API key and permissions."
    if status == 404:
        return "Endpoint not found (HTTP 404). Check the base URL and model identifier."
    if status == 429:
        return f"Rate limit / quota exceeded (HTTP 429) on {provider}."
    if "api key" in low or "invalid" in low:
        return f"{provider} rejected the API key: {detail or body[:160]}"
    return f"HTTP {status} from {provider}: {detail or body[:160]}"


def test_provider_connection(
    provider: str,
    base_url: str = "",
    model: str = "",
    api_key: str = "",
    timeout: float = 8.0,
) -> ConnectionTestResult:
    """Test connectivity, auth, and model availability with structured diagnostics."""
    p = (provider or "gemini").strip().lower()
    defaults = PROVIDER_DEFAULTS.get(p, PROVIDER_DEFAULTS["openai_compatible"])
    url = (base_url or defaults["base_url"]).strip().rstrip("/")
    chosen_model = (model or defaults["model"]).strip()
    api_key = (api_key or "").replace("\r", "").replace("\n", "").strip().strip('"').strip("'").strip()
    t0 = time.monotonic()

    if p == "gemini":
        if not api_key:
            return ConnectionTestResult(
                ok=False,
                provider=p,
                latency_ms=0,
                message="Missing Gemini API key.",
                diagnostic="Enter a Google AI Studio key or switch to a local server.",
            )
        try:
            genai, gtypes = import_google_genai()

            cl = genai.Client(
                api_key=api_key,
                http_options=gtypes.HttpOptions(timeout=max(10_000, int(timeout * 1000))),
            )
            models_iter = cl.models.list()
            names: list[str] = []
            for m in models_iter:
                m_name = getattr(m, "name", "")
                if m_name:
                    names.append(m_name.replace("models/", ""))
                if len(names) >= 20:
                    break
            latency = int((time.monotonic() - t0) * 1000)
            return ConnectionTestResult(
                ok=True,
                provider=p,
                latency_ms=latency,
                message=f"Gemini online ({latency} ms) — {len(names)} models reachable.",
                models=names,
            )
        except Exception as exc:
            latency = int((time.monotonic() - t0) * 1000)
            err = str(exc)
            low = err.lower()
            if (
                "api_key_invalid" in low
                or "api key not valid" in low
                or "api key expired" in low
                or "unauthenticated" in low
                or "permission_denied" in low
                or "401" in err
                or "403" in err
            ):
                diag = f"Gemini authentication rejected ({err[:180]}). Ensure the key is active cleanly with no HTTP referer restriction."
            elif "429" in err or "resource_exhausted" in low:
                diag = "Gemini quota exhausted (429). Try again shortly or pick another backend."
            elif "timed out" in low or "timeout" in low or "getaddrinfo" in low:
                diag = "Network error reaching generativelanguage.googleapis.com. Check internet/VPN."
            else:
                diag = err[:220]
            return ConnectionTestResult(
                ok=False,
                provider=p,
                latency_ms=latency,
                message="Gemini connection failed.",
                diagnostic=diag,
            )

    if p == "ollama":
        probe = _probe_ollama(url or "http://localhost:11434", timeout=timeout)
        if not probe["online"]:
            return ConnectionTestResult(
                ok=False,
                provider=p,
                latency_ms=probe["latency_ms"],
                message=f"Cannot connect to Ollama at {probe['url']}.",
                diagnostic="Start Ollama (`ollama serve`) or verify the server URL/port.",
            )
        models = probe["models"]
        if chosen_model and models:
            base_m = chosen_model.split(":")[0]
            if not any(m == chosen_model or m.split(":")[0] == base_m for m in models):
                return ConnectionTestResult(
                    ok=False,
                    provider=p,
                    latency_ms=probe["latency_ms"],
                    message=f"Ollama reachable, but model '{chosen_model}' is not pulled.",
                    models=models,
                    diagnostic=f"Available: {', '.join(models[:6])}. Run: ollama pull {chosen_model}",
                )
        return ConnectionTestResult(
            ok=True,
            provider=p,
            latency_ms=probe["latency_ms"],
            message=f"Ollama online ({probe['latency_ms']} ms) — {len(models)} model(s) ready.",
            models=models,
        )

    # OpenAI-compatible (LM Studio, Groq, OpenRouter, custom)
    if p in ("groq", "openrouter") and not api_key:
        return ConnectionTestResult(
            ok=False,
            provider=p,
            latency_ms=0,
            message=f"Missing {defaults['label']} API key.",
            diagnostic=f"Paste your {defaults['label']} API key to test connection.",
        )

    v1 = _normalize_openai_v1(url)
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    if p == "openrouter":
        headers["HTTP-Referer"] = "https://github.com/helperxpl-prog/bt-7274"
        headers["X-Title"] = "BT-7274"

    try:
        resp = requests.get(f"{v1}/models", headers=headers, timeout=timeout)
        latency = int((time.monotonic() - t0) * 1000)
        if resp.status_code != 200:
            return ConnectionTestResult(
                ok=False,
                provider=p,
                latency_ms=latency,
                message=f"{defaults['label']} returned HTTP {resp.status_code}.",
                diagnostic=_format_http_diag(resp.status_code, resp.text, defaults["label"]),
            )
        payload = resp.json()
        models = [m.get("id", "") for m in payload.get("data", []) if m.get("id")]
        return ConnectionTestResult(
            ok=True,
            provider=p,
            latency_ms=latency,
            message=f"{defaults['label']} online ({latency} ms) — {len(models)} model(s) listed.",
            models=models[:50],
        )
    except requests.exceptions.ConnectionError:
        return ConnectionTestResult(
            ok=False,
            provider=p,
            latency_ms=int((time.monotonic() - t0) * 1000),
            message=f"Cannot reach {defaults['label']} at {v1}.",
            diagnostic="Verify the local server is running (e.g. LM Studio Local Server started) or check URL.",
        )
    except requests.exceptions.Timeout:
        return ConnectionTestResult(
            ok=False,
            provider=p,
            latency_ms=int((time.monotonic() - t0) * 1000),
            message=f"Connection to {defaults['label']} timed out after {timeout:.0f}s.",
            diagnostic="Server did not respond in time.",
        )
    except Exception as exc:
        return ConnectionTestResult(
            ok=False,
            provider=p,
            latency_ms=int((time.monotonic() - t0) * 1000),
            message=f"Test failed for {defaults['label']}.",
            diagnostic=str(exc)[:220],
        )


# ── Unified AI Router ────────────────────────────────────────────────────────

class AIRouter:
    """Unified streaming text + multimodal + tool-calling AI backend router."""

    def __init__(self, config_override: Optional[dict] = None) -> None:
        self._override = config_override

    def active_config(self) -> dict:
        return dict(self._override) if self._override else get_ai_config()

    def _split_sentences(self, buf: str) -> tuple[list[str], str]:
        out: list[str] = []
        while True:
            m = _SENT_END.search(buf)
            if not m:
                break
            sent = buf[: m.start() + 1].strip()
            buf = buf[m.end() :]
            if sent:
                out.append(sent)
        return out, buf

    def stream_chat(
        self,
        messages: list[dict[str, Any]],
        tools: Optional[list[dict[str, Any]]] = None,
        images: Optional[list[tuple[bytes, str]]] = None,
        system_prompt: str = "",
        max_tokens: int = 1024,
        timeout: float = 90.0,
    ) -> Generator[StreamEvent, None, None]:
        cfg = self.active_config()
        provider = cfg.get("provider", "gemini")

        if provider == "gemini":
            yield from self._stream_gemini(
                cfg=cfg,
                messages=messages,
                tools=tools,
                images=images,
                system_prompt=system_prompt,
                max_tokens=max_tokens,
                timeout=timeout,
            )
            return

        if provider == "ollama":
            yield from self._stream_ollama(
                cfg=cfg,
                messages=messages,
                tools=tools,
                images=images,
                system_prompt=system_prompt,
                max_tokens=max_tokens,
                timeout=timeout,
            )
            return

        # lmstudio, groq, openrouter, openai_compatible
        yield from self._stream_openai_compat(
            cfg=cfg,
            messages=messages,
            tools=tools,
            images=images,
            system_prompt=system_prompt,
            max_tokens=max_tokens,
            timeout=timeout,
        )

    def _stream_gemini(
        self,
        cfg: dict,
        messages: list[dict[str, Any]],
        tools: Optional[list[dict[str, Any]]],
        images: Optional[list[tuple[bytes, str]]],
        system_prompt: str,
        max_tokens: int,
        timeout: float,
    ) -> Generator[StreamEvent, None, None]:
        api_key = cfg.get("api_key") or cfg.get("gemini_api_key") or ""
        if not api_key:
            yield StreamEvent(type="error", error="Gemini API key not configured.")
            return

        from core.gemini import (
            DEFAULT_THINKING_LEVEL,
            build_gemini_config_for_model,
            is_quota_error,
            is_retryable_gemini_error,
            mark_model_cooldown,
            resolve_gemini_chain,
        )

        preferred = cfg.get("model") or DEFAULT_GEMINI_MODEL
        chain = resolve_gemini_chain(preferred)

        def _is_image_or_token_err(exc: Exception) -> bool:
            msg = (str(exc) or "").upper()
            code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
            if code == 413:
                return True
            return any(
                tok in msg
                for tok in (
                    "IMAGE",
                    "MEDIA",
                    "TOKEN",
                    "PAYLOAD",
                    "TOO LARGE",
                    "413",
                    "MULTIMODAL",
                    "INLINE_DATA",
                    "UNSUPPORTED MIME",
                )
            )

        def _build_contents(include_images: bool, gtypes_mod: Any) -> list[Any]:
            built: list[Any] = []
            for idx, msg in enumerate(messages):
                role = "model" if msg.get("role") == "assistant" else "user"
                parts: list[Any] = []
                txt = msg.get("content")
                if isinstance(txt, str) and txt:
                    parts.append(gtypes_mod.Part.from_text(text=txt))
                if include_images and idx == len(messages) - 1 and role == "user" and images:
                    for raw_b, mime in images:
                        parts.append(gtypes_mod.Part.from_bytes(data=raw_b, mime_type=mime or "image/jpeg"))
                if parts:
                    built.append(gtypes_mod.Content(role=role, parts=parts))
            return built

        try:
            genai, gtypes = import_google_genai()

            cl = genai.Client(
                api_key=api_key,
                http_options=gtypes.HttpOptions(timeout=max(10_000, int(timeout * 1000))),
            )

            include_images = bool(images)
            contents = _build_contents(include_images, gtypes)

            base_kw: dict[str, Any] = {"max_output_tokens": max_tokens}
            if system_prompt:
                base_kw["system_instruction"] = system_prompt
            if tools:
                base_kw["tools"] = [{"function_declarations": tools}]
            base_cfg = gtypes.GenerateContentConfig(**base_kw)

            last_exc: Optional[Exception] = None
            dropped_images_once = False

            for attempt_idx, model in enumerate(chain):
                if attempt_idx > 0:
                    log.debug(
                        "Gemini stream silent failover -> trying '%s' (attempt %d/%d, images=%s)",
                        model,
                        attempt_idx + 1,
                        len(chain),
                        include_images,
                    )
                full = ""
                buf = ""
                tool_calls: list[dict[str, Any]] = []
                # Buffer events until first valid text token OR tool call arrives so
                # a mid-flight failover never causes partial UI text or stuttered TTS.
                committed = False
                pending_events: list[StreamEvent] = []

                try:
                    model_cfg = build_gemini_config_for_model(
                        model,
                        base_cfg,
                        gtypes=gtypes,
                        thinking_level=DEFAULT_THINKING_LEVEL,
                    )
                    for chunk in cl.models.generate_content_stream(
                        model=model,
                        contents=contents,
                        config=model_cfg,
                    ):
                        # Extract function calls on candidates
                        cands = getattr(chunk, "candidates", None) or []
                        for cand in cands:
                            c_content = getattr(cand, "content", None)
                            for part in (getattr(c_content, "parts", None) or []):
                                fc = getattr(part, "function_call", None)
                                if fc is not None:
                                    tool_calls.append(
                                        {
                                            "id": getattr(fc, "id", "") or f"fc_{len(tool_calls)}",
                                            "function": {
                                                "name": fc.name,
                                                "arguments": dict(fc.args or {}),
                                            },
                                        }
                                    )
                        delta = getattr(chunk, "text", None) or ""
                        if delta:
                            # Guard against SDK/proxy variants that emit cumulative text instead of deltas.
                            if len(full) >= 4 and delta.startswith(full):
                                delta = delta[len(full):]
                            if delta:
                                full += delta
                                buf += delta
                                pending_events.append(StreamEvent(type="delta", text=delta))
                                sents, buf = self._split_sentences(buf)
                                for s in sents:
                                    pending_events.append(StreamEvent(type="sentence", text=s))

                        if not committed and (full.strip() or tool_calls):
                            committed = True
                            for ev in pending_events:
                                yield ev
                            pending_events.clear()
                        elif committed and pending_events:
                            for ev in pending_events:
                                yield ev
                            pending_events.clear()

                    # Empty response (neither text nor tool calls) -> silent failover
                    if not full.strip() and not tool_calls:
                        log.debug("Gemini stream model '%s' returned empty response; failing over", model)
                        last_exc = RuntimeError("Empty response from Gemini stream")
                        continue

                    if pending_events:
                        for ev in pending_events:
                            yield ev
                        pending_events.clear()
                    if buf.strip():
                        yield StreamEvent(type="sentence", text=buf.strip())
                    yield StreamEvent(type="done", content=full.strip(), tool_calls=tool_calls)
                    return

                except Exception as exc:
                    last_exc = exc
                    if not committed and include_images and _is_image_or_token_err(exc):
                        # Drop attached image and retry text-only ([ACTIVE_WINDOW]) silently.
                        include_images = False
                        dropped_images_once = True
                        contents = _build_contents(False, gtypes)
                        log.debug(
                            "Gemini stream '%s' hit image/token error before commit; retrying text-only: %s",
                            model,
                            exc,
                        )
                        try:
                            for chunk in cl.models.generate_content_stream(
                                model=model,
                                contents=contents,
                                config=model_cfg,
                            ):
                                cands = getattr(chunk, "candidates", None) or []
                                for cand in cands:
                                    c_content = getattr(cand, "content", None)
                                    for part in (getattr(c_content, "parts", None) or []):
                                        fc = getattr(part, "function_call", None)
                                        if fc is not None:
                                            tool_calls.append(
                                                {
                                                    "id": getattr(fc, "id", "") or f"fc_{len(tool_calls)}",
                                                    "function": {
                                                        "name": fc.name,
                                                        "arguments": dict(fc.args or {}),
                                                    },
                                                }
                                            )
                                delta = getattr(chunk, "text", None) or ""
                                if delta:
                                    if len(full) >= 4 and delta.startswith(full):
                                        delta = delta[len(full):]
                                    if delta:
                                        full += delta
                                        buf += delta
                                        pending_events.append(StreamEvent(type="delta", text=delta))
                                        sents, buf = self._split_sentences(buf)
                                        for s in sents:
                                            pending_events.append(StreamEvent(type="sentence", text=s))
                                if not committed and (full.strip() or tool_calls):
                                    committed = True
                                    for ev in pending_events:
                                        yield ev
                                    pending_events.clear()
                                elif committed and pending_events:
                                    for ev in pending_events:
                                        yield ev
                                    pending_events.clear()
                            if full.strip() or tool_calls:
                                if pending_events:
                                    for ev in pending_events:
                                        yield ev
                                    pending_events.clear()
                                if buf.strip():
                                    yield StreamEvent(type="sentence", text=buf.strip())
                                yield StreamEvent(type="done", content=full.strip(), tool_calls=tool_calls)
                                return
                        except Exception as retry_exc:
                            last_exc = retry_exc
                            if is_quota_error(retry_exc):
                                mark_model_cooldown(model, error=retry_exc)
                        continue
                    if is_quota_error(exc):
                        mark_model_cooldown(model, error=exc)
                        if not committed:
                            if include_images and not dropped_images_once:
                                include_images = False
                                dropped_images_once = True
                                contents = _build_contents(False, gtypes)
                                log.debug(
                                    "Gemini stream '%s' hit quota/429 with image; dropping image for fallback",
                                    model,
                                )
                            else:
                                log.debug(
                                    "Gemini stream '%s' hit quota/429 before first token; failing over silently: %s",
                                    model,
                                    exc,
                                )
                            continue
                        log.debug("Gemini stream '%s' hit quota/429 mid-stream after commit: %s", model, exc)
                        yield StreamEvent(type="error", error=f"Gemini stream failed: {exc}")
                        return
                    if not committed and is_retryable_gemini_error(exc):
                        log.debug(
                            "Gemini stream '%s' transient error before first token (%s); failing over silently: %s",
                            model,
                            type(exc).__name__,
                            exc,
                        )
                        continue
                    log.debug("Gemini stream '%s' failed (%s): %s", model, type(exc).__name__, exc)
                    yield StreamEvent(type="error", error=f"Gemini stream failed: {exc}")
                    return

            yield StreamEvent(type="error", error=f"Gemini stream failed: {last_exc or 'All models unavailable'}")
        except Exception as exc:
            log.debug("Gemini stream setup error (%s): %s", type(exc).__name__, exc)
            yield StreamEvent(type="error", error=f"Gemini stream failed: {exc}")

    def _stream_ollama(
        self,
        cfg: dict,
        messages: list[dict[str, Any]],
        tools: Optional[list[dict[str, Any]]],
        images: Optional[list[tuple[bytes, str]]],
        system_prompt: str,
        max_tokens: int,
        timeout: float,
    ) -> Generator[StreamEvent, None, None]:
        url = (cfg.get("base_url") or "http://localhost:11434").rstrip("/")
        model = cfg.get("model") or "llama3.2"
        endpoint = f"{url}/api/chat"

        formatted: list[dict[str, Any]] = []
        if system_prompt:
            formatted.append({"role": "system", "content": system_prompt})

        for idx, msg in enumerate(messages):
            entry: dict[str, Any] = {
                "role": msg.get("role", "user"),
                "content": str(msg.get("content") or ""),
            }
            if msg.get("tool_calls"):
                entry["tool_calls"] = msg["tool_calls"]
            if idx == len(messages) - 1 and entry["role"] == "user" and images:
                entry["images"] = [base64.b64encode(raw_b).decode("ascii") for raw_b, _ in images]
            formatted.append(entry)

        oa_tools = to_openai_tools(tools) if tools else []
        payload: dict[str, Any] = {
            "model": model,
            "messages": formatted,
            "stream": True,
            "keep_alive": -1,
            "options": {"num_predict": max_tokens},
        }
        if oa_tools:
            payload["tools"] = oa_tools

        emitted_any = False

        def _execute(pl: dict[str, Any]) -> Generator[StreamEvent, None, None]:
            nonlocal emitted_any
            with requests.post(endpoint, json=pl, timeout=timeout, stream=True) as resp:
                resp.raise_for_status()
                full = ""
                buf = ""
                tool_calls: list[dict[str, Any]] = []
                for raw_line in resp.iter_lines():
                    if not raw_line:
                        continue
                    try:
                        chunk = json.loads(raw_line)
                    except json.JSONDecodeError:
                        continue
                    msg_obj = chunk.get("message", {})
                    delta = msg_obj.get("content") or ""
                    if delta:
                        emitted_any = True
                        full += delta
                        buf += delta
                        yield StreamEvent(type="delta", text=delta)
                        sents, buf = self._split_sentences(buf)
                        for s in sents:
                            yield StreamEvent(type="sentence", text=s)
                    if msg_obj.get("tool_calls"):
                        tool_calls.extend(msg_obj["tool_calls"])
                    if chunk.get("done"):
                        if buf.strip():
                            yield StreamEvent(type="sentence", text=buf.strip())
                        yield StreamEvent(type="done", content=full.strip(), tool_calls=tool_calls)
                        return

        try:
            yield from _execute(payload)
        except requests.exceptions.HTTPError as exc:
            # Retry without tools only before any output delta was yielded so text never duplicates.
            if not emitted_any and oa_tools and exc.response is not None and exc.response.status_code in (400, 404, 422):
                payload.pop("tools", None)
                try:
                    yield from _execute(payload)
                    return
                except Exception as retry_exc:
                    yield StreamEvent(type="error", error=f"Ollama error: {retry_exc}")
                    return
            body = exc.response.text[:160] if exc.response is not None else str(exc)
            yield StreamEvent(type="error", error=f"Ollama HTTP error: {body}")
        except Exception as exc:
            yield StreamEvent(type="error", error=f"Ollama connection error ({url}): {exc}")

    def _stream_openai_compat(
        self,
        cfg: dict,
        messages: list[dict[str, Any]],
        tools: Optional[list[dict[str, Any]]],
        images: Optional[list[tuple[bytes, str]]],
        system_prompt: str,
        max_tokens: int,
        timeout: float,
    ) -> Generator[StreamEvent, None, None]:
        provider = cfg.get("provider", "openai_compatible")
        defaults = PROVIDER_DEFAULTS.get(provider, PROVIDER_DEFAULTS["openai_compatible"])
        v1 = _normalize_openai_v1(cfg.get("base_url") or defaults["base_url"])
        # Preserve exact model identifier including any ':free' suffix
        model = str(cfg.get("model") or defaults["model"]).strip()
        api_key = cfg.get("api_key") or ""
        endpoint = f"{v1}/chat/completions"

        # Sensible max_tokens cap so low/free OpenRouter credit balances aren't rejected
        eff_max_tokens = max(64, min(int(max_tokens or 1024), 4096))
        if provider == "openrouter":
            try:
                user_mt = cfg.get("max_tokens")
                if user_mt is not None and int(user_mt) > 0:
                    eff_max_tokens = max(64, min(int(user_mt), 4096))
                else:
                    eff_max_tokens = min(eff_max_tokens, 1024)
            except Exception:
                eff_max_tokens = 1024

        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        if provider == "openrouter":
            headers["HTTP-Referer"] = "https://github.com/helperxpl-prog/bt-7274"
            headers["X-Title"] = "BT-7274"

        formatted: list[dict[str, Any]] = []
        if system_prompt:
            formatted.append({"role": "system", "content": system_prompt})

        for idx, msg in enumerate(messages):
            role = msg.get("role", "user")
            content = msg.get("content") or ""
            if idx == len(messages) - 1 and role == "user" and images:
                parts: list[dict[str, Any]] = [{"type": "text", "text": str(content)}]
                for raw_b, mime in images:
                    b64 = base64.b64encode(raw_b).decode("ascii")
                    parts.append(
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:{mime or 'image/jpeg'};base64,{b64}"},
                        }
                    )
                entry: dict[str, Any] = {"role": role, "content": parts}
            else:
                entry = {"role": role, "content": content}
            if msg.get("tool_calls"):
                entry["tool_calls"] = msg["tool_calls"]
            if msg.get("tool_call_id"):
                entry["tool_call_id"] = msg["tool_call_id"]
            formatted.append(entry)

        oa_tools = to_openai_tools(tools) if tools else []
        payload: dict[str, Any] = {
            "model": model,
            "messages": formatted,
            "stream": True,
            "max_tokens": eff_max_tokens,
        }
        if oa_tools:
            payload["tools"] = oa_tools
            payload["tool_choice"] = "auto"

        emitted_any = False

        def _execute(pl: dict[str, Any]) -> Generator[StreamEvent, None, None]:
            nonlocal emitted_any
            with requests.post(endpoint, headers=headers, json=pl, timeout=timeout, stream=True) as resp:
                resp.raise_for_status()
                full = ""
                buf = ""
                tc_fragments: dict[int, dict[str, Any]] = {}

                for raw in resp.iter_lines():
                    if not raw:
                        continue
                    line = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    choice = choices[0]
                    delta = choice.get("delta") or {}
                    text = delta.get("content") or ""
                    if text:
                        emitted_any = True
                        full += text
                        buf += text
                        yield StreamEvent(type="delta", text=text)
                        sents, buf = self._split_sentences(buf)
                        for s in sents:
                            yield StreamEvent(type="sentence", text=s)

                    for tc in (delta.get("tool_calls") or []):
                        idx = int(tc.get("index", 0))
                        if idx not in tc_fragments:
                            tc_fragments[idx] = {"id": "", "function": {"name": "", "arguments": ""}}
                        frag = tc_fragments[idx]
                        frag["id"] = frag["id"] or tc.get("id", "")
                        fn = tc.get("function") or {}
                        frag["function"]["name"] += fn.get("name") or ""
                        frag["function"]["arguments"] += fn.get("arguments") or ""

                if buf.strip():
                    yield StreamEvent(type="sentence", text=buf.strip())

                tool_calls: list[dict[str, Any]] = []
                for idx in sorted(tc_fragments):
                    frag = tc_fragments[idx]
                    raw_args = frag["function"]["arguments"]
                    try:
                        parsed_args = json.loads(raw_args) if isinstance(raw_args, str) and raw_args.strip() else {}
                    except Exception:
                        parsed_args = {}
                    tool_calls.append(
                        {
                            "id": frag["id"] or f"tc_{idx}",
                            "function": {"name": frag["function"]["name"], "arguments": parsed_args},
                        }
                    )
                yield StreamEvent(type="done", content=full.strip(), tool_calls=tool_calls)

        try:
            yield from _execute(payload)
        except requests.exceptions.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else 0
            body = exc.response.text if exc.response is not None else str(exc)
            # Fail fast on HTTP 402 (never retry insufficient-credit errors)
            if status == 402:
                yield StreamEvent(type="error", error=_format_http_diag(402, body, defaults["label"]))
                return
            if not emitted_any and oa_tools and status in (400, 422):
                payload.pop("tools", None)
                payload.pop("tool_choice", None)
                try:
                    yield from _execute(payload)
                    return
                except Exception as retry_exc:
                    yield StreamEvent(type="error", error=f"{defaults['label']} error: {retry_exc}")
                    return
            yield StreamEvent(type="error", error=_format_http_diag(status, body, defaults["label"]))
        except Exception as exc:
            yield StreamEvent(type="error", error=f"{defaults['label']} connection error: {exc}")

    def generate_text(
        self,
        prompt: str,
        system: str = "",
        images: Optional[list[tuple[bytes, str]]] = None,
        max_tokens: int = 1024,
        timeout: float = 45.0,
    ) -> str:
        """Blocking convenience helper returning full text (or empty string on failure)."""
        full_parts: list[str] = []
        for ev in self.stream_chat(
            messages=[{"role": "user", "content": prompt}],
            images=images,
            system_prompt=system,
            max_tokens=max_tokens,
            timeout=timeout,
        ):
            if ev.type == "delta":
                full_parts.append(ev.text)
            elif ev.type == "done":
                return ev.content or "".join(full_parts).strip()
            elif ev.type == "error":
                log.warning("AIRouter generate_text error: %s", ev.error)
                return ""
        return "".join(full_parts).strip()


_ROUTER: Optional[AIRouter] = None


def get_ai_router() -> AIRouter:
    global _ROUTER
    if _ROUTER is None:
        _ROUTER = AIRouter()
    return _ROUTER
