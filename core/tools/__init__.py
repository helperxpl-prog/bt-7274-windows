"""
core/tools — Structured JSON tool schemas, safe router, Arduino CLI tool, and
bounded 3-attempt LLM self-correction loop for BT-7274.
"""
from core.tools.retry_loop import MAX_ATTEMPTS, RetryLoopResult, run_tool_retry_loop
from core.tools.router import ToolResult, ToolRouter, build_default_router
from core.tools.schemas import (
    TOOL_SCHEMAS,
    get_tool_schema,
    sanitize_sketch_name,
    to_gemini_function_declarations,
    to_openai_tools,
    validate_tool_args,
)

__all__ = [
    "MAX_ATTEMPTS",
    "TOOL_SCHEMAS",
    "RetryLoopResult",
    "ToolResult",
    "ToolRouter",
    "build_default_router",
    "get_tool_schema",
    "run_tool_retry_loop",
    "sanitize_sketch_name",
    "to_gemini_function_declarations",
    "to_openai_tools",
    "validate_tool_args",
]
