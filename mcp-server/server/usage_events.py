from __future__ import annotations

import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

import httpx


SUPABASE_URL = os.getenv("SUPABASE_URL") or os.getenv("PROMPTBANKEN_SUPABASE_URL")
SUPABASE_KEY = (
    os.getenv("SUPABASE_PUBLISHABLE_KEY")
    or os.getenv("SUPABASE_ANON_KEY")
    or os.getenv("PROMPTBANKEN_SUPABASE_ANON_KEY")
)

_ALLOWED_CONTEXT_KEYS = frozenset({"generell", "kommun", "skola", "företag", "förening", "privat"})
_ALLOWED_TOOL_METADATA = frozenset(
    {"list_prompts", "search_prompts", "get_prompt", "list_packages", "get_package", "list_package_prompts"}
)
# Verktygen från 1.4.0 räknas per verktygsnamn i stället för per händelsetyp.
_ALLOWED_TOOL_NAMES = frozenset({"search_content", "get_article", "get_agent_skill"})
_ALLOWED_PACKAGE_TYPES = frozenset({"collection", "workflow"})
_SAFE_SLUG = re.compile(r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$")

# Header our own contract checks, parity runs and live checks send so they do
# not show up as real usage. Deliberately not a secret: opting out of
# anonymous statistics is harmless, and a secret in a request header would be
# written to the reverse proxy's access log.
ANALYTICS_OPT_OUT_HEADER = "x-promptbanken-analytics"

_usage_tracking_suppressed: ContextVar[bool] = ContextVar(
    "promptbanken_usage_tracking_suppressed", default=False
)


def analytics_opt_out_requested(header_value: str | None) -> bool:
    return isinstance(header_value, str) and header_value.strip().lower() == "off"


@contextmanager
def suppress_usage_tracking() -> Iterator[None]:
    token = _usage_tracking_suppressed.set(True)
    try:
        yield
    finally:
        _usage_tracking_suppressed.reset(token)


def _safe_slug(value: str | None) -> str | None:
    if isinstance(value, str) and len(value) <= 120 and _SAFE_SLUG.fullmatch(value):
        return value
    return None


def _safe_context_keys(context_keys: list[str] | None) -> list[str] | None:
    if not isinstance(context_keys, list):
        return None
    return [
        key for key in context_keys if isinstance(key, str) and key in _ALLOWED_CONTEXT_KEYS
    ][:10]


def _safe_metadata(metadata: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(metadata, dict):
        return {}

    safe: dict[str, Any] = {}
    tool = metadata.get("tool")
    if isinstance(tool, str) and tool in _ALLOWED_TOOL_METADATA:
        safe["tool"] = tool

    tool_name = metadata.get("tool_name")
    if isinstance(tool_name, str) and tool_name in _ALLOWED_TOOL_NAMES:
        safe |= {"service": "open", "tool_name": tool_name}

    package_type = metadata.get("package_type")
    if isinstance(package_type, str) and package_type in _ALLOWED_PACKAGE_TYPES:
        safe["package_type"] = package_type
    return safe


def track_usage_event(
    *,
    event_type: str,
    outcome: str = "success",
    prompt_slug: str | None = None,
    package_slug: str | None = None,
    context_keys: list[str] | None = None,
    result_count: int | None = None,
    metadata: dict[str, Any] | None = None,
) -> None:
    """Send best-effort anonymous analytics for the open MCP endpoint.

    Never send keys, user input, rendered prompt text, user-agent, or IP.
    Analytics failure must not fail an MCP tool call.
    """
    if not SUPABASE_URL or not SUPABASE_KEY:
        return
    if _usage_tracking_suppressed.get():
        return

    payload = {
        "p_source": "open_mcp",
        "p_event_type": event_type,
        "p_outcome": outcome,
        "p_prompt_slug": _safe_slug(prompt_slug),
        "p_package_slug": _safe_slug(package_slug),
        "p_context_keys": _safe_context_keys(context_keys),
        "p_area": None,
        "p_risk_level": None,
        "p_result_count": result_count if type(result_count) is int and result_count >= 0 else None,
        "p_catalog_version": None,
        "p_metadata": _safe_metadata(metadata),
    }

    try:
        with httpx.Client(timeout=2.0) as client:
            client.post(
                f"{SUPABASE_URL.rstrip('/')}/rest/v1/rpc/track_library_usage_event",
                headers={
                    "apikey": SUPABASE_KEY,
                    "Authorization": f"Bearer {SUPABASE_KEY}",
                    "Content-Type": "application/json",
                },
                json=payload,
            )
    except Exception:
        return
