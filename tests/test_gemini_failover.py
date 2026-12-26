"""
tests/test_gemini_failover.py — Mocked verification of BT-7274's silent
`gemini-helium` primary + free-tier BYOK fallback chain and cooldown map.
"""
from __future__ import annotations

import io
import logging
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core import gemini
from core.ai_router import AIRouter
from memory.config_manager import (
    DEFAULT_GEMINI_MODEL,
    GEMINI_MODEL_PRESETS,
    migrate_default_gemini_model,
)


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class _FakeError(Exception):
    def __init__(self, message: str, *, code: int | None = None, headers: dict | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.response = SimpleNamespace(headers=headers or {}) if headers is not None else None


class _FakeThinkingConfig:
    def __init__(self, thinking_level=None) -> None:
        self.thinking_level = thinking_level


class _FakeConfig:
    def __init__(self, *, system_instruction=None, tools=None, max_output_tokens=None, thinking_config=None) -> None:
        self.system_instruction = system_instruction
        self.tools = tools
        self.max_output_tokens = max_output_tokens
        self.thinking_config = thinking_config

    def model_copy(self, *, update=None):
        kw = {
            "system_instruction": self.system_instruction,
            "tools": self.tools,
            "max_output_tokens": self.max_output_tokens,
            "thinking_config": self.thinking_config,
        }
        if update:
            kw.update(update)
        return _FakeConfig(**kw)


class _FakeTypes:
    ThinkingConfig = _FakeThinkingConfig
    GenerateContentConfig = _FakeConfig

    class ThinkingLevel:
        LOW = "LOW"
        MEDIUM = "MEDIUM"
        HIGH = "HIGH"

    @staticmethod
    def HttpOptions(timeout=10000):
        return SimpleNamespace(timeout=timeout)

    @staticmethod
    def Part_from_text(text=""):
        return SimpleNamespace(text=text)

    class Part:
        @staticmethod
        def from_text(text=""):
            return SimpleNamespace(text=text)

        @staticmethod
        def from_bytes(data=b"", mime_type="image/jpeg"):
            return SimpleNamespace(inline_data=SimpleNamespace(data=data, mime_type=mime_type))

    class Content:
        def __init__(self, role="user", parts=None):
            self.role = role
            self.parts = parts or []


class TestGeminiFailoverChain(unittest.TestCase):
    def setUp(self) -> None:
        gemini.clear_model_cooldowns()

    def tearDown(self) -> None:
        gemini.clear_model_cooldowns()

    def test_priority_chain_and_excluded_models(self) -> None:
        self.assertEqual(DEFAULT_GEMINI_MODEL, "gemini-helium")
        self.assertEqual(
            gemini.GEMINI_MODEL_CHAIN,
            ("gemini-helium", "gemini-3.5-flash-lite", "gemini-3.8-flash"),
        )
        self.assertEqual(GEMINI_MODEL_PRESETS, gemini.GEMINI_MODEL_CHAIN)

        for banned in (
            "gemini-4-neon",
            "gemini-4-carbon",
            "gemini-3.1-pro-preview",
            "gemini-4-argon",
            "gemini-2.5-flash",
            "gemini-2.5-pro",
        ):
            self.assertNotIn(banned, gemini.GEMINI_MODEL_CHAIN)
            self.assertIn(banned, gemini.EXCLUDED_GEMINI_MODELS)
            # Even if requested explicitly, excluded models are bypassed
            chain = gemini.resolve_gemini_chain(banned)
            self.assertNotIn(banned, chain)
            self.assertEqual(chain[0], "gemini-helium")

    def test_thinking_config_only_on_supported_model_and_preserves_context(self) -> None:
        tools = [
            {"function_declarations": [
                {"name": "vesktop_messenger"},
                {"name": "window_control"},
                {"name": "browser_tab_control"},
                {"name": "media_control"},
                {"name": "bt_tactical_suite"},
            ]}
        ]
        base = _FakeConfig(system_instruction="Be BT-7274.", tools=tools, max_output_tokens=512)

        calls: list[tuple[str, _FakeConfig]] = []

        def fake_generate(*, model, contents, config=None):
            calls.append((model, config))
            if model == "gemini-helium":
                raise _FakeError("429 RESOURCE_EXHAUSTED", code=429)
            if model == "gemini-3.5-flash-lite":
                return SimpleNamespace(text="Roger, Pilot.", candidates=[])
            raise AssertionError(f"Unexpected call to {model}")

        fake_client = SimpleNamespace(models=SimpleNamespace(generate_content=fake_generate))
        buf = io.StringIO()
        with redirect_stdout(buf):
            resp = gemini.generate_with_failover(
                [{"role": "user", "parts": ["status report"]}],
                config=base,
                client_obj=fake_client,
                gtypes=_FakeTypes,
            )

        self.assertEqual(resp.text, "Roger, Pilot.")
        self.assertEqual(buf.getvalue(), "", "Failover must never print to stdout!")
        self.assertEqual([m for m, _ in calls], ["gemini-helium", "gemini-3.5-flash-lite"])

        # Primary got thinking_level="LOW"; fallback got NO thinking_config
        self.assertIsNotNone(calls[0][1].thinking_config)
        self.assertEqual(calls[0][1].thinking_config.thinking_level, "LOW")
        self.assertIsNone(calls[1][1].thinking_config)

        # Exact system_instruction and tools preserved
        for _, cfg in calls:
            self.assertEqual(cfg.system_instruction, "Be BT-7274.")
            self.assertEqual(cfg.tools, tools)
            self.assertEqual(cfg.max_output_tokens, 512)

    def test_empty_response_and_503_fall_through_to_second_fallback(self) -> None:
        calls: list[str] = []

        def fake_generate(*, model, contents, config=None):
            calls.append(model)
            if model == "gemini-helium":
                return SimpleNamespace(text="   ", candidates=[])  # empty
            if model == "gemini-3.5-flash-lite":
                raise _FakeError("503 UNAVAILABLE", code=503)
            return SimpleNamespace(text="Fallback 2 online.", candidates=[])

        fake_client = SimpleNamespace(models=SimpleNamespace(generate_content=fake_generate))
        resp = gemini.generate_with_failover("ping", client_obj=fake_client, gtypes=_FakeTypes)
        self.assertEqual(resp.text, "Fallback 2 online.")
        self.assertEqual(calls, ["gemini-helium", "gemini-3.5-flash-lite", "gemini-3.8-flash"])

    def test_cooldown_skips_429_model_and_reprobes_after_expiry(self) -> None:
        clock = _FakeClock(1000.0)
        calls: list[str] = []

        def fake_generate(*, model, contents, config=None):
            calls.append(model)
            if model == "gemini-helium" and clock() < 1060.0:
                raise _FakeError("429 RESOURCE_EXHAUSTED", code=429)
            return SimpleNamespace(text=f"ok:{model}", candidates=[])

        fake_client = SimpleNamespace(models=SimpleNamespace(generate_content=fake_generate))
        with self.assertLogs("bt7274.gemini", level=logging.DEBUG) as cm:
            r1 = gemini.generate_with_failover("first", client_obj=fake_client, gtypes=_FakeTypes, clock_fn=clock)
            self.assertEqual(r1.text, "ok:gemini-3.5-flash-lite")
            self.assertEqual(calls, ["gemini-helium", "gemini-3.5-flash-lite"])

            # Next call within 60s skips gemini-helium immediately!
            clock.advance(20.0)
            r2 = gemini.generate_with_failover("second", client_obj=fake_client, gtypes=_FakeTypes, clock_fn=clock)
            self.assertEqual(r2.text, "ok:gemini-3.5-flash-lite")
            self.assertEqual(calls, ["gemini-helium", "gemini-3.5-flash-lite", "gemini-3.5-flash-lite"])

            # After 60s cooldown expires, gemini-helium is probed again automatically
            clock.advance(45.0)
            r3 = gemini.generate_with_failover("third", client_obj=fake_client, gtypes=_FakeTypes, clock_fn=clock)
            self.assertEqual(r3.text, "ok:gemini-helium")
            self.assertEqual(calls[-1], "gemini-helium")

        self.assertTrue(any("cooldown" in m.lower() for m in cm.output))

    def test_retry_after_header_and_body_parsing(self) -> None:
        err_hdr = _FakeError("429", code=429, headers={"Retry-After": "42"})
        self.assertEqual(gemini.extract_retry_after_seconds(err_hdr), 42.0)

        err_body = _FakeError('RESOURCE_EXHAUSTED: {"retryDelay": "27s"}', code=429)
        self.assertEqual(gemini.extract_retry_after_seconds(err_body), 27.0)

    def test_stream_gemini_buffers_until_first_valid_token_no_duplicate_tts(self) -> None:
        attempts: list[tuple[str, _FakeConfig]] = []

        class _FakeModels:
            def generate_content_stream(self, *, model, contents, config=None):
                attempts.append((model, config))
                if model == "gemini-helium":
                    # Emit whitespace only, then fail with 429 before any real token
                    yield SimpleNamespace(text="   ", candidates=[])
                    raise _FakeError("429 RESOURCE_EXHAUSTED", code=429)
                yield SimpleNamespace(text="Copy that, ", candidates=[])
                yield SimpleNamespace(text="Pilot. Systems nominal.", candidates=[])

        fake_genai = SimpleNamespace(
            Client=lambda **_kw: SimpleNamespace(models=_FakeModels())
        )
        router = AIRouter(config_override={"provider": "gemini", "model": "gemini-helium", "api_key": "test-key"})
        with mock.patch("core.ai_router.import_google_genai", return_value=(fake_genai, _FakeTypes)):
            events = list(
                router._stream_gemini(
                    {"api_key": "test-key", "model": "gemini-helium"},
                    [{"role": "user", "content": "status"}],
                    [{"name": "media_control", "description": "Media", "parameters": {"type": "object", "properties": {}}}],
                    None,
                    "You are BT-7274.",
                    256,
                    15.0,
                )
            )

        self.assertEqual([m for m, _ in attempts], ["gemini-helium", "gemini-3.5-flash-lite"])
        self.assertIsNotNone(attempts[0][1].thinking_config)
        self.assertIsNone(attempts[1][1].thinking_config)
        types = [e.type for e in events]
        self.assertNotIn("error", types)
        done = [e for e in events if e.type == "done"][-1]
        self.assertEqual(done.content, "Copy that, Pilot. Systems nominal.")
        deltas = "".join(e.text for e in events if e.type == "delta")
        self.assertEqual(deltas, "Copy that, Pilot. Systems nominal.")

    def test_stream_gemini_accepts_tool_call_without_text(self) -> None:
        fc = SimpleNamespace(id="call_1", name="vesktop_messenger", args={"action": "status"})
        chunk = SimpleNamespace(
            text="",
            candidates=[SimpleNamespace(content=SimpleNamespace(parts=[SimpleNamespace(function_call=fc)]))],
        )

        class _FakeModels:
            def generate_content_stream(self, *, model, contents, config=None):
                yield chunk

        fake_genai = SimpleNamespace(Client=lambda **_kw: SimpleNamespace(models=_FakeModels()))
        router = AIRouter(config_override={"provider": "gemini", "model": "gemini-helium", "api_key": "test-key"})
        with mock.patch("core.ai_router.import_google_genai", return_value=(fake_genai, _FakeTypes)):
            events = list(
                router._stream_gemini(
                    {"api_key": "test-key", "model": "gemini-helium"},
                    [{"role": "user", "content": "check vesktop"}],
                    [{"name": "vesktop_messenger", "description": "Vesktop", "parameters": {"type": "object", "properties": {}}}],
                    None,
                    "You are BT-7274.",
                    256,
                    15.0,
                )
            )
        done = [e for e in events if e.type == "done"][-1]
        self.assertEqual(len(done.tool_calls), 1)
        self.assertEqual(done.tool_calls[0]["function"]["name"], "vesktop_messenger")

    def test_legacy_default_migration(self) -> None:
        for old in ("gemini-3-flash-preview", "gemini-2.5-flash", "gemini-4-argon"):
            migrated, changed = migrate_default_gemini_model({"ai_provider": "gemini", "ai_model": old})
            self.assertTrue(changed)
            self.assertEqual(migrated["ai_model"], "gemini-helium")


if __name__ == "__main__":
    unittest.main()
