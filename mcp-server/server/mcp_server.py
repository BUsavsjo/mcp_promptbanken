from __future__ import annotations

import hmac
import json
import os
import re
import time
from pathlib import Path
from typing import Any
import logging

import anyio
import httpx
import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.server.sse import SseServerTransport
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from starlette.routing import Mount, Route

from .hosted_guard import HostedMetadataGuard
from . import catalog as _catalog
from . import open_content as _open_content
from .widgets import list_widget_resources, read_widget_resource, tool_ui_meta
from . import admin_auth
from . import admin_catalog
from contextlib import nullcontext

from .usage_events import (
    ANALYTICS_OPT_OUT_HEADER,
    analytics_opt_out_requested,
    suppress_usage_tracking,
    track_usage_event,
)
from .pro_templates import list_pro_templates as _fetch_pro_templates
from .pro_templates import list_private_prompts as _fetch_private_prompts
from .pro_templates import list_shared_prompts as _fetch_shared_prompts
from .pro_templates import list_shared_workspaces as _fetch_shared_workspaces
from .pro_templates import save_prompt as _save_prompt
from .pro_templates import log_write_attempt as _log_write_attempt
from .vault import list_items as _vault_list_items
from .vault import search_items as _vault_search_items
from .vault import get_item as _vault_get_item
from .vault import save_item as _vault_save_item
from .vault import update_item as _vault_update_item
from .vault import archive_item as _vault_archive_item
from .vault import log_write_attempt as _vault_log_write_attempt
from .vault import list_active_packages as _vault_list_active_packages
from .vault import activate_package as _vault_activate_package
from .vault import deactivate_package as _vault_deactivate_package
from .vault import copy_template as _vault_copy_template
from .package_recommendations import recommend as _recommend_packages
from .package_recommendations import role_focus_areas as _role_focus_areas
from .search_ranking import rank as _rank_templates
from .risk_checker import RiskChecker
from .skill_repository import InvalidSkillIdError, SkillRepository
from .skill_router import SkillRouter
from .supabase_repository import SupabaseRepository


repo_root = Path(__file__).resolve().parents[1]
repository = SkillRepository(repo_root=repo_root)
router = SkillRouter(repository=repository)
risk_checker = RiskChecker()

def _supabase_repo_for_key(mcp_key: str) -> SupabaseRepository | None:
    if not mcp_key:
        return None
    return SupabaseRepository(mcp_key)


def _mcp_key_is_valid(mcp_key: str) -> bool:
    if not mcp_key:
        return False
    repo = _supabase_repo_for_key(mcp_key)
    return repo is not None and repo.key_is_valid()


def _resolve_all_skills(mcp_key: str = ""):
    """Returnerar (alla skills, workspace_status).

    workspace_status är None om ingen mcp_key skickades (rent publikt anrop),
    "ok" om nyckeln matchade ett aktivt workspace, annars "invalid_key" —
    vilket också täcker återkallade nycklar (RPC:n skiljer inte ut orsaken,
    se SupabaseRepository.key_is_valid).
    """
    static = repository.list_skills()
    repo = _supabase_repo_for_key(mcp_key)
    if repo is None:
        return static, None
    workspace_skills = repo.list_skills()
    workspace_status = "ok" if repo.key_is_valid() else "invalid_key"
    return static + workspace_skills, workspace_status


def _all_skills(mcp_key: str = ""):
    skills, _ = _resolve_all_skills(mcp_key)
    return skills


_WORKSPACE_STATUS_MESSAGES = {
    "invalid_key": "API-nyckeln är ogiltig eller återkallad. Endast publika mallar visas.",
}


def _add_workspace_status(payload: dict[str, Any], workspace_status: str | None) -> dict[str, Any]:
    if workspace_status is not None:
        payload["workspace_status"] = workspace_status
        message = _WORKSPACE_STATUS_MESSAGES.get(workspace_status)
        if message:
            payload["workspace_message"] = message
    return payload


def _get_skill_and_prompt(skill_id: str, include_prompt: bool, mcp_key: str = ""):
    """Hämtar skill + prompt från statisk repo eller Supabase-repo."""
    try:
        skill = repository.get_skill(skill_id)
        prompt = repository.get_prompt(skill_id) if include_prompt else None
        return skill, prompt
    except KeyError:
        pass
    repo = _supabase_repo_for_key(mcp_key)
    if repo is not None:
        ws_skills = repo.list_skills()
        match = next((s for s in ws_skills if s.id == skill_id), None)
        if match:
            prompt = repo.get_prompt(skill_id) if include_prompt else None
            return match, prompt
    raise KeyError("Skill not found")


def _log_level() -> str:
    return os.getenv("MCP_LOG_LEVEL", "INFO").upper()


logging.basicConfig(
    level=getattr(logging, _log_level(), logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("promptbanken_mcp")


def _server_mode() -> str:
    mode = os.getenv("PROMPTBANKEN_MCP_MODE", "hosted").strip().lower()
    if mode not in {"hosted", "local"}:
        return "hosted"
    return mode


SERVER_MODE = _server_mode()
SERVICE_VERSION = os.getenv("PROMPTBANKEN_MCP_VERSION", "1.4.0")
HOSTED_GUARD_MODE = os.getenv("PROMPTBANKEN_MCP_HOSTED_GUARD", "warn").strip().lower()
logger.info("server_config mode=%s skill_count=%s", SERVER_MODE, len(repository.list_skills()))

mcp = FastMCP(
    "promptbanken-skill-router",
    host=os.getenv("MCP_HOST", "0.0.0.0"),
    port=int(os.getenv("MCP_PORT", "8000")),
    log_level=_log_level(),
)


def _mcp_key_from_request(request: Request) -> str:
    mcp_key = request.headers.get("x-mcp-key", "")
    if mcp_key:
        return mcp_key
    # Klienter som ChatGPT kan bara skicka en generisk Bearer-token, inte en egen
    # X-MCP-Key-header. Vi accepterar därför workspace-nyckeln även via Authorization.
    # OBS: om PROMPTBANKEN_MCP_API_KEY är satt agerar BearerAuthMiddleware som en
    # global spärr på just Authorization — då är per-användarnyckel via Authorization
    # ömsesidigt uteslutande med den globala nyckeln (se BearerAuthMiddleware och
    # startvarningen i run_sse_async). Den globala nyckeln tolkas aldrig som en
    # workspace-nyckel, så den skickas inte vidare som hash till Supabase.
    authorization = request.headers.get("authorization", "")
    if authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
        global_key = _api_key()
        if global_key and hmac.compare_digest(token, global_key):
            return ""
        return token
    return ""


if SERVER_MODE != "hosted":
    @mcp.tool()
    def list_skills() -> list[dict[str, Any]]:
        """List all Promptbanken skills with metadata, excluding full prompt text."""
        logger.info("tool_call name=list_skills")
        return [skill.to_dict() for skill in _all_skills()]


if SERVER_MODE != "hosted":
    @mcp.tool()
    def check_input_risk(text: str) -> dict[str, object]:
        """Check text for common personal-data patterns (personnummer, e-post,
        telefonnummer, arendenummer) before saving it as a template. Never blocks,
        only warns -- the calling model/user decides whether to edit or proceed."""
        logger.info("tool_call name=check_input_risk")
        return risk_checker.check(text).to_dict()


def _pro_templates_payload(mcp_key: str = "") -> dict[str, Any]:
    templates = _fetch_pro_templates(mcp_key)
    return {
        "unlocked": bool(templates) and all(t.get("is_unlocked") for t in templates),
        "templates": templates,
    }


_TEMPLATE_SUMMARY_FIELDS = (
    "id", "title", "syfte", "area", "area_label", "output_format", "tags", "risk_level", "packages",
)

# What a listing needs to let a client choose. The full package, including
# intro_text and the fill-in fields, comes from get_package.
_PACKAGE_SUMMARY_FIELDS = ("id", "slug", "title", "summary", "package_type")

# A package prompt as a step in the sequence. The prompt itself is fetched
# just in time with get_template(id) -- the same id this listing returns.
_PACKAGE_STEP_FIELDS = (
    "id", "slug", "title", "syfte", "area", "prompt_slug",
    "sort_order", "step_title", "step_intro", "is_required",
)

# list_templates returns the whole catalogue, so it needs a ceiling.
_LIST_TEMPLATES_DEFAULT_LIMIT = 25
_LIST_TEMPLATES_MAX_LIMIT = 200

def _nullable(*types: str) -> dict[str, Any]:
    return {"type": [*types, "null"]}


def _nullable_array(item_type: str = "string") -> dict[str, Any]:
    return {"type": ["array", "null"], "items": {"type": item_type}}


# Response schemas. Deliberately without "required": the catalog error payload
# ({status, message, ...}) travels through the same envelope, and a schema that
# rejected it would turn an outage into a client-side validation error. They
# describe the shape so a model can read the fields; they are not a gate.
_TEMPLATE_SUMMARY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": "A template as returned in list form -- no prompt_text.",
    "properties": {
        "id": {"type": "string", "description": "Pass this to get_template."},
        "title": {"type": "string"},
        "syfte": _nullable("string") | {"description": "What the template is for."},
        "area": _nullable("string") | {"description": "Primary package slug; see packages for all memberships."},
        "area_label": _nullable("string"),
        "output_format": _nullable("string"),
        "tags": _nullable_array(),
        "risk_level": _nullable("string") | {"description": "low, medium or high."},
        "packages": {
            "type": "array",
            "description": "Every package this template belongs to, workflows first.",
            "items": {"type": "object", "properties": {"slug": {"type": "string"}, "title": _nullable("string"), "package_type": _nullable("string")}, "additionalProperties": True},
        },
    },
    "additionalProperties": True,
}

_TEMPLATE_FULL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": "One template in full, including the text to use.",
    "properties": {
        **_TEMPLATE_SUMMARY_SCHEMA["properties"],
        "slug": _nullable("string"),
        "icon_key": _nullable("string"),
        "image_key": _nullable("string"),
        "color_theme": _nullable("string"),
        "prompt_text": _nullable("string") | {"description": "The prompt itself, for the client to fill in and use."},
        "example_input": _nullable("string"),
        "audience_label": _nullable("string"),
        "tone_hint": _nullable("string"),
        "context_key": _nullable("string") | {"description": "Which stored variant this is."},
        "parameter_schema": _nullable("object", "array") | {"description": "Fields the user fills in, when the template has any."},
        "default_bindings": _nullable("object") | {"description": "Suggested values for those fields."},
        "binding_overrides": _nullable("array"),
        "security_examples": _nullable_array(),
    },
    "additionalProperties": True,
}

_PACKAGE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": "A package -- a themed set of prompts covering one task.",
    "properties": {
        "id": {"type": "string"},
        "slug": {"type": "string", "description": "Pass this to get_package and list_package_prompts."},
        "package_type": _nullable("string"),
        "title": {"type": "string"},
        "summary": _nullable("string"),
        "intro_text": _nullable("string") | {"description": "The package's own introduction."},
        "icon_key": _nullable("string"),
        "image_key": _nullable("string"),
        "color_theme": _nullable("string"),
        "audience_label": _nullable("string"),
        "context_key": _nullable("string"),
        "parameter_schema": _nullable("object", "array"),
        "default_bindings": _nullable("object"),
        "binding_overrides": _nullable("array"),
    },
    "additionalProperties": True,
}

_PACKAGE_SUMMARY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": "A package as returned in list form -- enough to choose one.",
    "properties": {
        key: _PACKAGE_SCHEMA["properties"][key] for key in _PACKAGE_SUMMARY_FIELDS
    },
    "additionalProperties": True,
}

_PACKAGE_STEP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": (
        "One step in a package. Fetch the step's prompt text just in time with "
        "get_template(id)."
    ),
    "properties": {
        "id": {"type": "string", "description": "Pass this to get_template."},
        "slug": _nullable("string"),
        "title": {"type": "string"},
        "syfte": _nullable("string"),
        "area": _nullable("string"),
        "prompt_slug": _nullable("string"),
        "sort_order": _nullable("integer") | {"description": "The order the steps are used in."},
        "step_title": _nullable("string"),
        "step_intro": _nullable("string"),
        "is_required": _nullable("boolean"),
    },
    "additionalProperties": True,
}

_PACKAGE_PROMPT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": "One prompt inside a package: a full template plus its place in the sequence.",
    "properties": {
        **{k: v for k, v in _TEMPLATE_FULL_SCHEMA["properties"].items() if k != "packages"},
        "prompt_slug": _nullable("string"),
        "sort_order": _nullable("integer") | {"description": "The order the prompts are meant to be used in."},
        "step_title": _nullable("string"),
        "step_intro": _nullable("string"),
        "is_required": _nullable("boolean"),
    },
    "additionalProperties": True,
}

_VARIANT_DIAGNOSTIC_PROPERTIES: dict[str, Any] = {
    "status": {"type": "string"},
    "requested_context_keys": _nullable_array(),
    "matched_context_keys": _nullable_array() | {"description": "Which requested keys actually had a stored variant."},
    "variant_source": _nullable("string")
    | {"description": "profile_variant, fallback_generell or mixed."},
}

_CONTENT_STATUS_PROPERTIES: dict[str, Any] = {
    "status": {"type": "string", "description": "ok or error."},
    "code": {"type": "string", "description": "On error: content_unavailable, article_not_found or skill_not_found."},
    "message": {"type": "string"},
    "content_version": {"type": "string", "description": "Changes when the published content changes."},
}

_PUBLIC_OPEN_TOOL_NAMES = {
    "health_check",
    "get_client_routing_instructions",
    "list_templates",
    "search_templates",
    "get_template",
    "list_packages",
    "get_package",
    "list_package_prompts",
    "recommend_packages",
    "search_content",
    "get_article",
    "get_agent_skill",
}

# Every tool on the open surface declares an outputSchema, and therefore must
# also return structuredContent. Keep the two in step -- see
# _mcp_content_result.
_TOOLS_WITH_OUTPUT_SCHEMA = frozenset(_PUBLIC_OPEN_TOOL_NAMES)

_CATALOG_AREA_CACHE_TTL_SECONDS = 60
_catalog_area_cache: dict[tuple[str, ...], tuple[float, dict[str, dict[str, str | None]]]] = {}
# Byggs i samma varv som områdesindexet: varje mall kan ingå i flera paket,
# medan områdesindexet bara behåller ett område per mall.
_catalog_template_packages_cache: dict[tuple[str, ...], dict[str, list[dict[str, Any]]]] = {}
_static_skill_metadata_cache: dict[str, dict[str, Any]] | None = None

_CATALOG_PROMPT_COUNT_CACHE_TTL_SECONDS = 300
_catalog_prompt_count_cache: tuple[float, int] | None = None

_CATALOG_AUDIENCE_CACHE_TTL_SECONDS = 300
_catalog_audience_cache: tuple[float, dict[str, str]] | None = None

def _open_catalog_prompt_count() -> int | None:
    """Antal publicerade mallar i den öppna katalogen (list_templates), cachat 5 min.

    Detta är storleken en anonym /mcp-anropare faktiskt kan nå — inte
    legacy-skills-antalet, som ligger i legacyAuthenticated och är onåbart
    för publika anrop. Returnerar None (fältet utelämnas) om katalogen inte
    kan nås och ingen cachad siffra finns, hellre än att krascha health_check.
    """
    global _catalog_prompt_count_cache
    now = time.monotonic()
    if _catalog_prompt_count_cache and now - _catalog_prompt_count_cache[0] < _CATALOG_PROMPT_COUNT_CACHE_TTL_SECONDS:
        return _catalog_prompt_count_cache[1]

    try:
        count = len(_catalog.list_published_prompts())
    except Exception:  # noqa: BLE001 - health_check får aldrig krascha på detta
        logger.warning("open_catalog_prompt_count_failed", exc_info=True)
        return _catalog_prompt_count_cache[1] if _catalog_prompt_count_cache else None

    _catalog_prompt_count_cache = (now, count)
    return count


def _catalog_package_audiences() -> dict[str, str]:
    """Paketens målgrupp ("Vem det är för") per slug, cachat 5 min.

    Rollrekommendationerna läser roller ur målgruppen ovanpå den statiska
    kartan, så ett paket som publiceras med admin-MCP når rätt yrken utan
    kodändring. Kan katalogen inte nås gäller bara kartan -- rekommendationer
    får aldrig gå sönder på detta.
    """
    global _catalog_audience_cache
    now = time.monotonic()
    if _catalog_audience_cache and now - _catalog_audience_cache[0] < _CATALOG_AUDIENCE_CACHE_TTL_SECONDS:
        return _catalog_audience_cache[1]

    try:
        packages = _catalog.list_published_packages()
    except _catalog.CatalogNotConfigured:
        return {}
    except Exception:  # noqa: BLE001 - rekommendationer får aldrig krascha på detta
        logger.warning("catalog_package_audiences_failed", exc_info=True)
        return _catalog_audience_cache[1] if _catalog_audience_cache else {}

    audiences = {
        package["slug"]: str(package["audience_label"])
        for package in packages
        if isinstance(package.get("slug"), str) and package.get("audience_label")
    }
    _catalog_audience_cache = (now, audiences)
    return audiences


def _normalize_context_keys(context_keys: list[str] | None) -> list[str]:
    if not context_keys:
        return ["generell"]
    normalized = [key.strip() for key in context_keys if isinstance(key, str) and key.strip()]
    return normalized or ["generell"]


def _variant_diagnostics(
    context_keys: list[str] | None,
    variants: list[dict[str, Any]],
) -> dict[str, Any]:
    requested = _normalize_context_keys(context_keys)
    selected = list(
        dict.fromkeys(
            str(variant["context_key"])
            for variant in variants
            if variant.get("context_key")
        )
    )
    matched = [key for key in selected if key != "generell" and key in requested]
    has_fallback = any(key == "generell" for key in selected) or not selected
    if matched and has_fallback:
        source = "mixed"
    elif matched:
        source = "profile_variant"
    else:
        source = "fallback_generell"
    return {
        "requested_context_keys": requested,
        "matched_context_keys": matched,
        "variant_source": source,
    }


def _static_skill_metadata() -> dict[str, dict[str, Any]]:
    global _static_skill_metadata_cache
    if _static_skill_metadata_cache is not None:
        return _static_skill_metadata_cache

    metadata: dict[str, dict[str, Any]] = {}
    for skill in repository.list_skills():
        skill_dict = skill.to_dict()
        keys = {skill.id, skill.name, skill.display_name}
        file_stem = Path(skill.file).stem if skill.file else ""
        if file_stem:
            keys.add(file_stem)
        for key in keys:
            if key:
                metadata[SkillRouter._normalize(key)] = skill_dict
    _static_skill_metadata_cache = metadata
    return metadata


def _catalog_static_metadata(prompt: dict[str, Any]) -> dict[str, Any]:
    metadata = _static_skill_metadata()
    candidates = [
        prompt.get("slug"),
        prompt.get("prompt_slug"),
        prompt.get("title"),
    ]
    for candidate in candidates:
        if isinstance(candidate, str) and candidate:
            match = metadata.get(SkillRouter._normalize(candidate))
            if match:
                return match
    return {}


def _catalog_prompt_identifier(prompt: dict[str, Any]) -> str | None:
    value = (
        prompt.get("id")
        or prompt.get("prompt_id")
        or prompt.get("published_prompt_id")
        or prompt.get("slug")
        or prompt.get("prompt_slug")
    )
    return str(value) if value else None


def _catalog_prompt_slug(prompt: dict[str, Any]) -> str | None:
    value = prompt.get("slug") or prompt.get("prompt_slug")
    return str(value) if value else None


def _catalog_area_index(context_keys: list[str] | None = None) -> dict[str, dict[str, str | None]]:
    normalized_contexts = tuple(_normalize_context_keys(context_keys))
    now = time.monotonic()
    cached = _catalog_area_cache.get(normalized_contexts)
    if cached and now - cached[0] < _CATALOG_AREA_CACHE_TTL_SECONDS:
        return cached[1]

    index: dict[str, dict[str, str | None]] = {}
    memberships: dict[str, list[dict[str, Any]]] = {}
    packages = _catalog.list_published_packages(context_keys=list(normalized_contexts))
    for package in packages:
        area = package.get("slug")
        if not isinstance(area, str) or not area:
            continue
        area_label = package.get("title") or package.get("audience_label") or area
        package_context = package.get("context_key")
        membership = {
            "slug": area,
            "package_type": package.get("package_type"),
            "title": package.get("title"),
            "summary": package.get("summary"),
        }
        for prompt in _catalog.list_published_package_prompts(area, context_keys=list(normalized_contexts)):
            meta = {
                "area": area,
                "area_label": str(area_label) if area_label else area,
                "context_key": prompt.get("context_key") or package_context,
            }
            prompt_id = _catalog_prompt_identifier(prompt)
            prompt_slug = _catalog_prompt_slug(prompt)
            for key in {prompt_id, prompt_slug} - {None}:
                index[key] = meta
                memberships.setdefault(key, []).append(membership)

    _catalog_area_cache[normalized_contexts] = (now, index)
    _catalog_template_packages_cache[normalized_contexts] = memberships
    return index


def _catalog_template_packages(context_keys: list[str] | None = None) -> dict[str, list[dict[str, Any]]]:
    """Paketen varje mall ingår i, per mall-id -- för att search_templates ska
    kunna se när flera träffar är steg i samma workflow. Kan katalogen inte nås
    rankas sökningen utan paketkontext i stället för att fallera."""
    normalized_contexts = tuple(_normalize_context_keys(context_keys))
    try:
        _catalog_area_index(list(normalized_contexts))
    except _catalog.CatalogNotConfigured:
        return {}
    except Exception:  # noqa: BLE001 - sökningen får aldrig krascha på detta
        logger.warning("catalog_template_packages_failed", exc_info=True)
        return {}
    return _catalog_template_packages_cache.get(normalized_contexts, {})


def _template_packages(template: dict[str, Any], context_keys: list[str] | None) -> list[dict[str, Any]]:
    """Alla paket en mall ingår i. Ett enda "primärt område" blev fel för mallar
    som delas mellan workflows (ChatGPT-test 2026-09-27)."""
    memberships = _catalog_template_packages(context_keys)
    key = str(template.get("id") or "") or str(template.get("slug") or "")
    found = memberships.get(key) or memberships.get(str(template.get("slug") or ""), [])
    unique = {m["slug"]: m for m in found if isinstance(m.get("slug"), str)}
    return sorted(
        ({"slug": m["slug"], "title": m.get("title"), "package_type": m.get("package_type")} for m in unique.values()),
        key=lambda m: (m.get("package_type") != "workflow", str(m.get("title") or "")),
    )


def _catalog_prompt_area_meta(
    prompt: dict[str, Any], area_index: dict[str, dict[str, str | None]] | None = None
) -> dict[str, str | None]:
    if area_index:
        prompt_id = _catalog_prompt_identifier(prompt)
        prompt_slug = _catalog_prompt_slug(prompt)
        if prompt_id and prompt_id in area_index:
            return area_index[prompt_id]
        if prompt_slug and prompt_slug in area_index:
            return area_index[prompt_slug]
    area = prompt.get("area")
    # Mallen ligger inte i något paket: ta paketets titel om området är ett
    # paket, annars ett läsbart ord i stället för en slug.
    package_label = next((meta["area_label"] for meta in (area_index or {}).values() if meta["area"] == area), None)
    return {
        "area": area,
        # Målgruppen är inte områdets namn -- den gav "ledarskap" etiketten
        # "Chefer, verksamhetsutvecklare, ..." i recommend_packages.
        "area_label": prompt.get("area_label") or package_label or (area.replace("-", " ").capitalize() if area else area),
        "context_key": prompt.get("context_key"),
    }


def _catalog_prompt_to_template_summary(
    prompt: dict[str, Any], area_index: dict[str, dict[str, str | None]] | None = None
) -> dict[str, Any]:
    area_meta = _catalog_prompt_area_meta(prompt, area_index)
    static_meta = _catalog_static_metadata(prompt)
    return {
        "id": _catalog_prompt_identifier(prompt),
        "title": prompt.get("title"),
        "syfte": prompt.get("summary"),
        "area": area_meta.get("area"),
        "area_label": area_meta.get("area_label"),
        "output_format": prompt.get("output_format") or prompt.get("output_type") or static_meta.get("output_type"),
        "tags": prompt.get("tags") or static_meta.get("intents") or [],
        "risk_level": prompt.get("risk_level") or static_meta.get("risk_level"),
    }


def _catalog_prompt_to_template(
    prompt: dict[str, Any],
    area_index: dict[str, dict[str, str | None]] | None = None,
) -> dict[str, Any]:
    area_meta = _catalog_prompt_area_meta(prompt, area_index)
    return {
        **_catalog_prompt_to_template_summary(prompt, area_index),
        "slug": _catalog_prompt_slug(prompt),
        "icon_key": prompt.get("icon_key"),
        "image_key": prompt.get("image_key"),
        "color_theme": prompt.get("color_theme"),
        "prompt_text": prompt.get("prompt_text"),
        "example_input": prompt.get("example_input"),
        "audience_label": prompt.get("audience_label"),
        "tone_hint": prompt.get("tone_hint"),
        "context_key": prompt.get("context_key") or area_meta.get("context_key"),
        "parameter_schema": prompt.get("parameter_schema"),
        "default_bindings": prompt.get("default_bindings"),
        "binding_overrides": prompt.get("binding_overrides"),
        "security_examples": prompt.get("security_examples") or [],
    }


def _catalog_package_to_payload(package: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": package.get("id"),
        "slug": package.get("slug"),
        "package_type": package.get("package_type"),
        "icon_key": package.get("icon_key"),
        "image_key": package.get("image_key"),
        "color_theme": package.get("color_theme"),
        "title": package.get("title"),
        "summary": package.get("summary"),
        "intro_text": package.get("intro_text"),
        "audience_label": package.get("audience_label"),
        "context_key": package.get("context_key"),
        "parameter_schema": package.get("parameter_schema"),
        "default_bindings": package.get("default_bindings"),
        "binding_overrides": package.get("binding_overrides"),
    }


def _list_templates_payload(
    context_keys: list[str] | None = None, *, track_usage: bool = False
) -> dict[str, Any]:
    normalized_contexts = _normalize_context_keys(context_keys)
    try:
        prompts = _catalog.list_published_prompts(context_keys=normalized_contexts)
        area_index = _catalog_area_index(normalized_contexts)
    except _catalog.CatalogNotConfigured as exc:
        if track_usage:
            track_usage_event(
                event_type="prompt_list",
                outcome="error",
                context_keys=normalized_contexts,
                metadata={"tool": "list_prompts"},
            )
        return {"status": "error", "message": str(exc), "templates": []}

    payload = {
        "unlocked": True,
        **_variant_diagnostics(normalized_contexts, prompts),
        "templates": [
            _catalog_prompt_to_template(prompt, area_index=area_index)
            for prompt in prompts
        ],
    }
    if track_usage:
        track_usage_event(
            event_type="prompt_list",
            outcome="empty" if not prompts else "success",
            context_keys=normalized_contexts,
            result_count=len(prompts),
            metadata={"tool": "list_prompts"},
        )
    return payload


def _search_templates_payload(
    query: str = "",
    role: str = "",
    area: str = "",
    risk_level: str = "",
    limit: int = 10,
    context_keys: list[str] | None = None,
) -> dict[str, Any]:
    catalog_payload = _list_templates_payload(context_keys)
    if catalog_payload.get("status") == "error":
        return catalog_payload
    templates = catalog_payload["templates"]

    role_areas: set[str] = set()
    recognized = False
    recommendation: dict[str, Any] | None = None
    if role:
        audiences = _catalog_package_audiences()
        recommendation = _recommend_packages(role, templates, audiences)
        recognized, focus_areas = _role_focus_areas(role, templates, audiences)
        role_areas = set(focus_areas)

    # Rollen rankar, den filtrerar aldrig -- det är vad 1.2.2-beskrivningen
    # lovar. En fråga som bara består av funktionsord ger inga träffar hellre
    # än hela katalogen.
    matches = _rank_templates(
        templates,
        query,
        area=area,
        risk_level=risk_level,
        role_areas=role_areas,
        role_recognized=recognized,
        template_packages=_catalog_template_packages(context_keys) if query.strip() else None,
    )
    clamped_limit = max(1, min(limit, len(templates) or 1))
    limited = matches[:clamped_limit]
    for t in limited:
        t["packages"] = _template_packages(t, context_keys)

    payload: dict[str, Any] = {
        "total_matches": len(matches),
        "returned": len(limited),
        "templates": [{k: t.get(k) for k in _TEMPLATE_SUMMARY_FIELDS} for t in limited],
    }
    if area and area not in {template.get("area") for template in templates}:
        payload["hint"] = (
            f"Okänt område '{area}'. Giltiga områden är paketens slug från list_packages."
        )
    elif not matches:
        payload["hint"] = (
            "Inga mallar matchar. Prova ett annat allmänt ord för uppgiften, eller search_content för artiklar och skills."
        )
    if role and recommendation is not None:
        payload["role_recognized"] = recommendation["role_recognized"]
        payload["matched_role"] = recommendation["matched_role"]
        payload["role_match_source"] = recommendation["role_match_source"]
        payload["recommended_areas"] = recommendation["recommended_areas"]
    return payload


def _search_templates_with_usage(
    query: str = "",
    role: str = "",
    area: str = "",
    risk_level: str = "",
    limit: int = 10,
    context_keys: list[str] | None = None,
) -> dict[str, Any]:
    normalized_contexts = _normalize_context_keys(context_keys)
    payload = _search_templates_payload(query, role, area, risk_level, limit, context_keys)
    if payload.get("status") == "error":
        track_usage_event(
            event_type="search",
            outcome="error",
            context_keys=normalized_contexts,
            metadata={"tool": "search_prompts"},
        )
        return payload

    result_count = payload.get("total_matches")
    track_usage_event(
        event_type="search",
        outcome="empty" if result_count == 0 else "success",
        context_keys=normalized_contexts,
        result_count=result_count if isinstance(result_count, int) else None,
        metadata={"tool": "search_prompts"},
    )
    return payload


def _get_template_payload(
    template_id: str,
    context_keys: list[str] | None = None,
    *,
    track_usage: bool = False,
) -> dict[str, Any]:
    normalized_contexts = _normalize_context_keys(context_keys)
    try:
        prompts = _catalog.list_published_prompts(context_keys=normalized_contexts)
    except _catalog.CatalogNotConfigured as exc:
        if track_usage:
            track_usage_event(
                event_type="prompt_get",
                outcome="error",
                context_keys=normalized_contexts,
                metadata={"tool": "get_prompt"},
            )
        return {"status": "error", "message": str(exc)}
    selected = next((prompt for prompt in prompts if str(prompt.get("id")) == template_id), None)
    if selected is None:
        if track_usage:
            track_usage_event(
                event_type="prompt_get",
                outcome="not_found",
                prompt_slug=template_id,
                context_keys=normalized_contexts,
                metadata={"tool": "get_prompt"},
            )
        return {"status": "error", "code": "template_not_found", "message": f"Ingen mall hittades med id {template_id!r}."}

    try:
        variants = _catalog.get_published_prompt(selected["slug"], context_keys=normalized_contexts)
    except _catalog.CatalogNotConfigured as exc:
        if track_usage:
            track_usage_event(
                event_type="prompt_get",
                outcome="error",
                prompt_slug=selected.get("slug"),
                context_keys=normalized_contexts,
                metadata={"tool": "get_prompt"},
            )
        return {"status": "error", "message": str(exc)}
    if not variants:
        if track_usage:
            track_usage_event(
                event_type="prompt_get",
                outcome="not_found",
                prompt_slug=selected.get("slug"),
                context_keys=normalized_contexts,
                metadata={"tool": "get_prompt"},
            )
        return {"status": "error", "code": "template_not_found", "message": f"Ingen mall hittades med id {template_id!r}."}

    for variant in variants:
        if str(variant.get("id")) == template_id:
            area_index = _catalog_area_index(context_keys)
            payload = {
                "status": "success",
                **_variant_diagnostics(context_keys, [variant]),
                "template": _catalog_prompt_to_template(variant, area_index),
            }
            payload["template"]["packages"] = _template_packages(payload["template"], context_keys)
            if track_usage:
                track_usage_event(
                    event_type="prompt_get",
                    prompt_slug=selected.get("slug"),
                    context_keys=normalized_contexts,
                    result_count=len(variants),
                    metadata={"tool": "get_prompt"},
                )
            return payload
    for variant in variants:
        if variant.get("slug") == selected["slug"]:
            area_index = _catalog_area_index(context_keys)
            payload = {
                "status": "success",
                **_variant_diagnostics(context_keys, [variant]),
                "template": _catalog_prompt_to_template(variant, area_index),
            }
            payload["template"]["packages"] = _template_packages(payload["template"], context_keys)
            if track_usage:
                track_usage_event(
                    event_type="prompt_get",
                    prompt_slug=selected.get("slug"),
                    context_keys=normalized_contexts,
                    result_count=len(variants),
                    metadata={"tool": "get_prompt"},
                )
            return payload
    if track_usage:
        track_usage_event(
            event_type="prompt_get",
            outcome="not_found",
            prompt_slug=selected.get("slug"),
            context_keys=normalized_contexts,
            metadata={"tool": "get_prompt"},
        )
    return {"status": "error", "code": "template_not_found", "message": f"Ingen mall hittades med id {template_id!r}."}


def _list_packages_payload(
    context_keys: list[str] | None = None,
    package_type: str | None = None,
    *,
    track_usage: bool = False,
) -> dict[str, Any]:
    normalized_contexts = _normalize_context_keys(context_keys)
    try:
        packages = _catalog.list_published_packages(
            context_keys=normalized_contexts,
            package_type=package_type,
        )
    except _catalog.CatalogNotConfigured as exc:
        if track_usage:
            track_usage_event(
                event_type="package_list",
                outcome="error",
                context_keys=normalized_contexts,
                metadata={"tool": "list_packages", "package_type": package_type},
            )
        return {"status": "error", "message": str(exc), "packages": []}

    if track_usage:
        track_usage_event(
            event_type="package_list",
            outcome="empty" if not packages else "success",
            context_keys=normalized_contexts,
            result_count=len(packages),
            metadata={"tool": "list_packages", "package_type": package_type},
        )
    return {
        "packages": [
            {key: package.get(key) for key in _PACKAGE_SUMMARY_FIELDS}
            for package in (_catalog_package_to_payload(p) for p in packages)
        ]
    }


def _get_package_payload(
    package_slug: str,
    context_keys: list[str] | None = None,
    *,
    track_usage: bool = False,
) -> dict[str, Any]:
    normalized_contexts = _normalize_context_keys(context_keys)
    try:
        variants = _catalog.get_published_package(package_slug, context_keys=normalized_contexts)
    except _catalog.CatalogNotConfigured as exc:
        if track_usage:
            track_usage_event(
                event_type="package_get",
                outcome="error",
                package_slug=package_slug,
                context_keys=normalized_contexts,
                metadata={"tool": "get_package"},
            )
        return {"status": "error", "message": str(exc)}
    if not variants:
        if track_usage:
            track_usage_event(
                event_type="package_get",
                outcome="not_found",
                package_slug=package_slug,
                context_keys=normalized_contexts,
                metadata={"tool": "get_package"},
            )
        return {
            "status": "error",
            "code": "package_not_found",
            "message": f"Inget paket hittades med slug {package_slug!r}.",
        }
    if track_usage:
        track_usage_event(
            event_type="package_get",
            package_slug=package_slug,
            context_keys=normalized_contexts,
            result_count=len(variants),
            metadata={"tool": "get_package"},
        )
    return {
        "status": "success",
        **_variant_diagnostics(context_keys, [variants[0]]),
        "package": _catalog_package_to_payload(variants[0]),
        "variants": [_catalog_package_to_payload(variant) for variant in variants],
    }


_PACKAGE_CARD_FIELDS = ("slug", "title", "package_type", "summary", "icon_key", "color_theme")


def _catalog_package_card(package_slug: str, context_keys: list[str]) -> dict[str, Any] | None:
    for package in _catalog.list_published_packages(context_keys=context_keys):
        if package.get("slug") == package_slug:
            return {field: package.get(field) for field in _PACKAGE_CARD_FIELDS}
    return None


def _list_package_prompts_payload(
    package_slug: str,
    context_keys: list[str] | None = None,
    *,
    include_prompt_text: bool = False,
    track_usage: bool = False,
    current_step: int | None = None,
) -> dict[str, Any]:
    normalized_contexts = _normalize_context_keys(context_keys)
    selected_context = normalized_contexts[0] if normalized_contexts and normalized_contexts[0] != "generell" else None
    try:
        prompts = _catalog.list_published_package_prompts(
            package_slug, context_keys=normalized_contexts
        )
        package = _catalog_package_card(package_slug, normalized_contexts)
    except _catalog.CatalogNotConfigured as exc:
        if track_usage:
            track_usage_event(
                event_type="package_prompts_list",
                outcome="error",
                package_slug=package_slug,
                context_keys=normalized_contexts,
                metadata={"tool": "list_package_prompts"},
            )
        return {"status": "error", "message": str(exc), "prompts": []}
    if package is None:
        # Ett okänt slug såg förut ut som ett existerande men tomt paket.
        if track_usage:
            track_usage_event(
                event_type="package_prompts_list",
                outcome="not_found",
                package_slug=package_slug,
                context_keys=normalized_contexts,
                metadata={"tool": "list_package_prompts"},
            )
        return {
            "status": "error",
            "code": "package_not_found",
            "message": f"Inget paket hittades med slug {package_slug!r}.",
            "prompts": [],
        }
    if current_step is not None and not 1 <= current_step <= len(prompts):
        return {
            "status": "error",
            "code": "invalid_current_step",
            "message": f"current_step måste vara mellan 1 och {len(prompts)}.",
            "prompts": [],
        }
    area_index = {
        key: {"area": package_slug, "area_label": package_slug, "context_key": prompt.get("context_key") or selected_context}
        for prompt in prompts
        for key in filter(None, (_catalog_prompt_identifier(prompt), _catalog_prompt_slug(prompt)))
    }
    full_prompts = [
        _catalog_prompt_to_template(prompt, area_index) | {
            "sort_order": prompt.get("sort_order"),
            "step_title": prompt.get("step_title"),
            "step_intro": prompt.get("step_intro"),
            "is_required": prompt.get("is_required"),
            "prompt_slug": prompt.get("prompt_slug"),
        }
        for prompt in prompts
    ]
    payload = {
        **_variant_diagnostics(normalized_contexts, prompts),
        "package": package,
        "current_step": current_step,
        # Steps only by default: the package's own prompt texts are fetched
        # just in time with get_template(id), which accepts the id returned
        # here. Returning every full prompt made this response ~47 KB for a
        # four-step package.
        "prompts": full_prompts if include_prompt_text else [
            {key: prompt.get(key) for key in _PACKAGE_STEP_FIELDS}
            for prompt in full_prompts
        ],
    }
    if track_usage:
        track_usage_event(
            event_type="package_prompts_list",
            outcome="empty" if not prompts else "success",
            package_slug=package_slug,
            context_keys=normalized_contexts,
            result_count=len(prompts),
            metadata={"tool": "list_package_prompts"},
        )
    return payload


def _list_templates_with_usage(
    context_keys: list[str] | None = None,
    *,
    include_prompt_text: bool = False,
    limit: int = _LIST_TEMPLATES_DEFAULT_LIMIT,
    offset: int = 0,
) -> dict[str, Any]:
    normalized_contexts = _normalize_context_keys(context_keys)
    payload = _list_templates_payload(context_keys)
    if payload.get("status") == "error":
        track_usage_event(
            event_type="prompt_list",
            outcome="error",
            context_keys=normalized_contexts,
            metadata={"tool": "list_prompts"},
        )
        return payload

    templates = payload.get("templates", [])
    if not include_prompt_text:
        # The full catalog with prompt_text is ~2 KB per template; at 102
        # published templates that is a 198 KB single response, roughly a
        # third of a typical context window spent on one call. Summaries here
        # mirror what search_templates returns, and get_template fetches the
        # text for the one template the client actually chose.
        templates = [
            {key: template.get(key) for key in _TEMPLATE_SUMMARY_FIELDS}
            for template in templates
        ]

    # Browsing the catalogue is paginated; search_templates is the normal way
    # in. Without a ceiling one call returns all 102 templates whether or not
    # the client can use them.
    total = len(templates)
    start = max(0, offset)
    window = templates[start : start + max(1, limit)]
    for template in window:
        template["packages"] = _template_packages(template, context_keys)
    payload = payload | {
        "total": total,
        "returned": len(window),
        "offset": start,
        "has_more": start + len(window) < total,
        "templates": window,
    }
    track_usage_event(
        event_type="prompt_list",
        outcome="empty" if not window else "success",
        context_keys=normalized_contexts,
        result_count=len(window),
        metadata={"tool": "list_prompts"},
    )
    return payload


def _get_template_with_usage(
    template_id: str, context_keys: list[str] | None = None
) -> dict[str, Any]:
    return _get_template_payload(template_id, context_keys, track_usage=True)


def _list_packages_with_usage(
    context_keys: list[str] | None = None, package_type: str | None = None
) -> dict[str, Any]:
    return _list_packages_payload(context_keys, package_type, track_usage=True)


def _get_package_with_usage(
    package_slug: str, context_keys: list[str] | None = None
) -> dict[str, Any]:
    return _get_package_payload(package_slug, context_keys, track_usage=True)


def _list_package_prompts_with_usage(
    package_slug: str,
    context_keys: list[str] | None = None,
    *,
    include_prompt_text: bool = False,
    current_step: int | None = None,
) -> dict[str, Any]:
    return _list_package_prompts_payload(
        package_slug,
        context_keys,
        include_prompt_text=include_prompt_text,
        track_usage=True,
        current_step=current_step,
    )


_WRITE_OUTCOME_PATTERNS = [
    ("Ogiltig eller aterkallad", "invalid_key"),
    ("inte aktiv eller saknar MCP-atkomst", "invalid_key"),
    ("kraver en Pro-nyckel", "not_pro"),
    ("For manga skrivforsok", "rate_limited"),
    ("Ogiltig indata", "invalid_input"),
    ("risk_check_passed maste vara true", "risk_check_not_passed"),
]


def _classify_write_error(detail: str) -> str:
    for needle, outcome in _WRITE_OUTCOME_PATTERNS:
        if needle in detail:
            return outcome
    return "limit_reached"


_VAULT_WRITE_OUTCOME_PATTERNS = [
    ("Ogiltig nyckel", "invalid_key"),
    ("Uppgradera till Pro", "not_pro"),
    ("För många försök", "rate_limited"),
    ("Ogiltig typ", "invalid_input"),
    ("Titel", "invalid_input"),
    ("Innehåll", "invalid_input"),
    ("Månadskvoten", "quota_reached"),
    ("hittades inte", "not_found"),
    ("ändrats sedan du hämtade", "conflict"),
    ("confirm måste vara true", "invalid_input"),
]


def _classify_vault_write_error(detail: str) -> str:
    for needle, outcome in _VAULT_WRITE_OUTCOME_PATTERNS:
        if needle in detail:
            return outcome
    return "limit_reached"


def _clean_http_error_message(exc: httpx.HTTPStatusError) -> str:
    detail = exc.response.text
    try:
        payload = exc.response.json()
    except Exception:
        return detail
    if isinstance(payload, dict):
        message = payload.get("message")
        if isinstance(message, str):
            return message
    return detail


def _sanitized_http_error_log_fields(exc: httpx.HTTPStatusError) -> tuple[int, str]:
    error_code = "unknown"
    try:
        payload = exc.response.json()
    except Exception:
        payload = None
    if isinstance(payload, dict):
        candidate = payload.get("code")
        if isinstance(candidate, str) and re.fullmatch(r"[A-Za-z0-9_:-]{1,64}", candidate):
            error_code = candidate
    return exc.response.status_code, error_code


def _save_my_item_payload(
    mcp_key: str,
    idempotency_key: str,
    type_: str,
    title: str,
    content: str,
    category: str | None,
) -> dict[str, Any]:
    if not mcp_key:
        return {"status": "error", "message": "MCP-nyckel krävs (X-MCP-Key eller Authorization)."}
    try:
        item = _vault_save_item(mcp_key, idempotency_key, type_, title, content, category)
        return {"status": "success", "item": item}
    except httpx.HTTPStatusError as exc:
        detail = exc.response.text
        http_status, error_code = _sanitized_http_error_log_fields(exc)
        logger.info(
            "tool_call name=save_my_item status=error http_status=%s error_code=%s",
            http_status,
            error_code,
        )
        outcome = _classify_vault_write_error(detail)
        _vault_log_write_attempt(mcp_key, "save_my_item", outcome)
        return {"status": "error", "message": _clean_http_error_message(exc)}
    except RuntimeError as exc:
        return {"status": "error", "message": str(exc)}
    except Exception as exc:
        logger.error("save_my_item_failed error=%s", exc)
        return {"status": "error", "message": "Kunde inte spara insättningen."}


def _update_my_item_payload(
    mcp_key: str,
    item_id: str,
    expected_updated_at: str,
    title: str | None,
    content: str | None,
    category: str | None,
) -> dict[str, Any]:
    if not mcp_key:
        return {"status": "error", "message": "MCP-nyckel krävs (X-MCP-Key eller Authorization)."}
    try:
        item = _vault_update_item(mcp_key, item_id, expected_updated_at, title, content, category)
        return {"status": "success", "item": item}
    except httpx.HTTPStatusError as exc:
        detail = exc.response.text
        http_status, error_code = _sanitized_http_error_log_fields(exc)
        logger.info(
            "tool_call name=update_my_item status=error http_status=%s error_code=%s",
            http_status,
            error_code,
        )
        outcome = _classify_vault_write_error(detail)
        _vault_log_write_attempt(mcp_key, "update_my_item", outcome)
        return {"status": "error", "message": _clean_http_error_message(exc)}
    except RuntimeError as exc:
        return {"status": "error", "message": str(exc)}
    except Exception as exc:
        logger.error("update_my_item_failed error=%s", exc)
        return {"status": "error", "message": "Kunde inte uppdatera insättningen."}


def _archive_my_item_payload(
    mcp_key: str, item_id: str, confirm: bool, restore: bool
) -> dict[str, Any]:
    if not mcp_key:
        return {"status": "error", "message": "MCP-nyckel krävs (X-MCP-Key eller Authorization)."}
    try:
        item = _vault_archive_item(mcp_key, item_id, confirm, restore)
        return {"status": "success", "item": item}
    except httpx.HTTPStatusError as exc:
        detail = exc.response.text
        http_status, error_code = _sanitized_http_error_log_fields(exc)
        logger.info(
            "tool_call name=archive_my_item status=error http_status=%s error_code=%s",
            http_status,
            error_code,
        )
        outcome = _classify_vault_write_error(detail)
        tool = "archive_my_item_restore" if restore else "archive_my_item"
        _vault_log_write_attempt(mcp_key, tool, outcome)
        return {"status": "error", "message": _clean_http_error_message(exc)}
    except RuntimeError as exc:
        return {"status": "error", "message": str(exc)}
    except Exception as exc:
        logger.error("archive_my_item_failed error=%s", exc)
        return {"status": "error", "message": "Kunde inte arkivera/återställa insättningen."}


def _list_active_packages_payload(mcp_key: str) -> dict[str, Any]:
    if not mcp_key:
        return {"areas": []}
    return {"areas": _vault_list_active_packages(mcp_key)}


def _activate_package_payload(mcp_key: str, area: str) -> dict[str, Any]:
    if not mcp_key:
        return {"status": "error", "message": "MCP-nyckel krävs (X-MCP-Key eller Authorization)."}
    try:
        _vault_activate_package(mcp_key, area)
        return {"status": "success", "area": area}
    except httpx.HTTPStatusError as exc:
        http_status, error_code = _sanitized_http_error_log_fields(exc)
        logger.info(
            "tool_call name=activate_package status=error http_status=%s error_code=%s",
            http_status,
            error_code,
        )
        return {"status": "error", "message": _clean_http_error_message(exc)}
    except RuntimeError as exc:
        return {"status": "error", "message": str(exc)}
    except Exception as exc:
        logger.error("activate_package_failed error=%s", exc)
        return {"status": "error", "message": "Kunde inte aktivera paketet."}


def _deactivate_package_payload(mcp_key: str, area: str) -> dict[str, Any]:
    if not mcp_key:
        return {"status": "error", "message": "MCP-nyckel krävs (X-MCP-Key eller Authorization)."}
    try:
        _vault_deactivate_package(mcp_key, area)
        return {"status": "success", "area": area}
    except httpx.HTTPStatusError as exc:
        http_status, error_code = _sanitized_http_error_log_fields(exc)
        logger.info(
            "tool_call name=deactivate_package status=error http_status=%s error_code=%s",
            http_status,
            error_code,
        )
        return {"status": "error", "message": _clean_http_error_message(exc)}
    except RuntimeError as exc:
        return {"status": "error", "message": str(exc)}
    except Exception as exc:
        logger.error("deactivate_package_failed error=%s", exc)
        return {"status": "error", "message": "Kunde inte avaktivera paketet."}


def _copy_template_to_valvet_payload(mcp_key: str, template_id: str, confirm: bool) -> dict[str, Any]:
    if not mcp_key:
        return {"status": "error", "message": "MCP-nyckel krävs (X-MCP-Key eller Authorization)."}
    try:
        item = _vault_copy_template(mcp_key, template_id, confirm)
        return {"status": "success", "item": item}
    except httpx.HTTPStatusError as exc:
        detail = exc.response.text
        http_status, error_code = _sanitized_http_error_log_fields(exc)
        logger.info(
            "tool_call name=copy_template_to_valvet status=error http_status=%s error_code=%s",
            http_status,
            error_code,
        )
        outcome = _classify_vault_write_error(detail)
        _vault_log_write_attempt(mcp_key, "copy_template_to_valvet", outcome)
        return {"status": "error", "message": _clean_http_error_message(exc)}
    except RuntimeError as exc:
        return {"status": "error", "message": str(exc)}
    except Exception as exc:
        logger.error("copy_template_to_valvet_failed error=%s", exc)
        return {"status": "error", "message": "Kunde inte kopiera mallen."}


_RECOMMEND_CARD_FIELDS = ("title", "summary", "package_type", "audience_label", "icon_key", "color_theme")
_UNKNOWN_ROLE_SUGGESTION = "Använd list_packages för att se alla paket, eller ange en annan roll."


def _catalog_package_cards() -> dict[str, dict[str, Any]]:
    """Paketens kortfält per slug. Fälten är ett tillägg till rekommendationen:
    kan katalogen inte nås blir de null, rekommendationen går aldrig sönder."""
    try:
        packages = _catalog.list_published_packages()
    except _catalog.CatalogNotConfigured:
        return {}
    except Exception:  # noqa: BLE001 - kortfälten får aldrig fälla rekommendationen
        logger.warning("catalog_package_cards_failed", exc_info=True)
        return {}
    return {package["slug"]: package for package in packages if isinstance(package.get("slug"), str)}


def _recommend_packages_payload(role: str) -> dict[str, Any]:
    context_keys = _normalize_context_keys(None)
    prompts = _catalog.list_published_prompts(context_keys=context_keys)
    area_index = _catalog_area_index(context_keys)
    templates = [_catalog_prompt_to_template_summary(p, area_index=area_index) for p in prompts]
    result = _recommend_packages(role, templates, _catalog_package_audiences())
    if not result["role_recognized"]:
        # Hela katalogen för en okänd roll var stort och sa inget om rollen.
        return result | {"packages": [], "recommended_areas": [], "suggestion": _UNKNOWN_ROLE_SUGGESTION}
    cards = _catalog_package_cards()
    memberships = _catalog_template_packages(context_keys)
    member_counts: dict[str, int] = {}
    for prompt in prompts:
        key = _catalog_prompt_identifier(prompt) or _catalog_prompt_slug(prompt) or ""
        for membership in memberships.get(key, []):
            slug = membership.get("slug")
            if isinstance(slug, str):
                member_counts[slug] = member_counts.get(slug, 0) + 1
    for package in result["packages"]:
        card = cards.get(package["area"], {})
        for field in _RECOMMEND_CARD_FIELDS:
            package[field] = card.get(field)
        if card.get("title"):
            package["area_label"] = card["title"]
        if package["area"] in member_counts:
            package["template_count"] = member_counts[package["area"]]
    return result


def _save_workspace_prompt_payload(
    mcp_key: str,
    title: str,
    content: str,
    category: str,
    source: str,
    risk_check_passed: bool,
    idempotency_key: str | None,
) -> dict[str, Any]:
    if not mcp_key:
        return {"status": "error", "message": "MCP-nyckel kravs (X-MCP-Key eller Authorization)."}
    try:
        row = _save_prompt(mcp_key, title, content, category, source, risk_check_passed, idempotency_key)
        return {"status": "success", "prompt": row}
    except httpx.HTTPStatusError as exc:
        detail = exc.response.text
        http_status, error_code = _sanitized_http_error_log_fields(exc)
        logger.info(
            "tool_call name=save_workspace_prompt status=error http_status=%s error_code=%s",
            http_status,
            error_code,
        )
        _log_write_attempt(mcp_key, _classify_write_error(detail), risk_check_passed)
        return {"status": "error", "message": _clean_http_error_message(exc)}
    except RuntimeError as exc:
        return {"status": "error", "message": str(exc)}
    except Exception as exc:
        logger.error("save_workspace_prompt_failed error=%s", exc)
        return {"status": "error", "message": "Kunde inte spara prompten."}


@mcp.tool()
def list_templates(
    context_keys: list[str] | None = None,
    include_prompt_text: bool = False,
    limit: int = _LIST_TEMPLATES_DEFAULT_LIMIT,
    offset: int = 0,
) -> dict[str, Any]:
    """Browse Promptbanken's catalogue of ready-made prompt templates for
    Swedish public-sector work -- writing, communication, decision support,
    leadership and more. The catalogue is open to everyone; no account or key
    is needed. Use search_templates when the task is known -- this tool is for
    browsing, and is paginated: total and has_more tell you whether to fetch
    the next page with offset. Call get_template(id) for the full text of a
    chosen template. Set include_prompt_text=true only when every prompt really
    is needed at once. context_keys like ["kommun", "skola"] picks the variant
    written for the user's setting."""
    logger.info("tool_call name=list_templates")
    return _list_templates_with_usage(
        context_keys, include_prompt_text=include_prompt_text, limit=limit, offset=offset
    )


@mcp.tool()
def search_templates(
    query: str = "",
    role: str = "",
    area: str = "",
    risk_level: str = "",
    limit: int = 10,
    context_keys: list[str] | None = None,
) -> dict[str, Any]:
    """Find the prompt templates that fit a task, without pulling in the whole
    catalogue. The free-text query is matched against title, purpose, tags and
    output format; area and risk_level narrow the result. role ranks results
    toward a job function -- it does not hide templates from other areas.
    context_keys picks the variant written for the user's setting. Returns
    short summaries, so call get_template(id) on a chosen result for the full
    prompt."""
    logger.info("tool_call name=search_templates")
    return _search_templates_with_usage(query, role, area, risk_level, limit, context_keys)


@mcp.tool()
def get_template(
    template_id: str,
    context_keys: list[str] | None = None,
) -> dict[str, Any]:
    """Fetch one template in full, ready to use, by the id returned from
    search_templates or list_templates. context_keys only chooses which stored
    variant comes back. The template arrives as its own text plus the fields
    the user is meant to fill in; the client fills those in locally -- the
    server never returns a finished, filled-in prompt. The client shows a
    compact 'in use' line; do not restate the template -- continue with its
    first question."""
    logger.info("tool_call name=get_template")
    return _get_template_with_usage(template_id, context_keys)


@mcp.tool()
def list_packages(
    context_keys: list[str] | None = None, package_type: str | None = None
) -> dict[str, Any]:
    """List Promptbanken's packages -- themed sets of prompts that carry a
    whole task from start to finish, such as change communication or preparing
    a decision. Returns just enough to choose one: slug, title, summary and
    type. Call get_package(slug) for the package's own introduction, and
    list_package_prompts(slug) for its steps. context_keys picks the variant
    written for the user's setting; package_type narrows the list when
    supplied."""
    logger.info("tool_call name=list_packages")
    return _list_packages_with_usage(context_keys, package_type)


@mcp.tool()
def get_package(
    package_slug: str,
    context_keys: list[str] | None = None,
) -> dict[str, Any]:
    """Fetch one package by its slug -- a short name such as 'kommunikation',
    not a template id -- in the variant that best matches context_keys.
    Returns the package's introduction plus the fields the client fills in
    locally; the server never returns finished text. Use list_package_prompts
    for the prompts inside the package."""
    logger.info("tool_call name=get_package")
    return _get_package_with_usage(package_slug, context_keys)


@mcp.tool()
def list_package_prompts(
    package_slug: str,
    context_keys: list[str] | None = None,
    include_prompt_text: bool = False,
) -> dict[str, Any]:
    """List the steps inside one package, in the order they are meant to be
    used. Takes the package slug -- a short name such as 'kommunikation', not
    a template id -- and context_keys to pick the variant written for the
    user's setting. Returns each step's id, title and purpose; fetch a step's
    prompt text with get_template(id) when that step is actually reached. Set
    include_prompt_text=true only to pull every step's text at once."""
    logger.info("tool_call name=list_package_prompts")
    return _list_package_prompts_with_usage(
        package_slug, context_keys, include_prompt_text=include_prompt_text
    )


def _list_skills_simple_payload(mcp_key: str = "") -> dict[str, Any]:
    all_skills, workspace_status = _resolve_all_skills(mcp_key)
    categories: dict[str, list[dict[str, Any]]] = {}
    for skill in all_skills:
        categories.setdefault(skill.category, []).append(
            {
                "id": skill.id,
                "display_name": skill.display_name,
                "description": skill.description,
                "risk_level": skill.risk_level,
                "risk_message": skill.risk_message,
                "example_phrases": skill.example_phrases,
            }
        )
    payload: dict[str, Any] = {
        "title": "Vad vill du göra?",
        "categories": [
            {
                "name": category,
                "skills": sorted(skills, key=lambda item: item["display_name"]),
            }
            for category, skills in sorted(categories.items())
        ],
        "fallback_prompt": {
            "title": "Jag vet inte vilken mall jag ska använda",
            "options": [
                {"skill_id": "klarsprak", "label": "Göra texten enklare"},
                {"skill_id": "mejl", "label": "Skriva ett svar"},
                {"skill_id": "informationsutskick", "label": "Skapa ett informationsutskick"},
            ],
        },
    }
    return _add_workspace_status(payload, workspace_status)


if SERVER_MODE != "hosted":
    @mcp.tool()
    def list_skills_simple() -> dict[str, Any]:
        """List Promptbanken skills grouped for a user-facing catalog view."""
        logger.info("tool_call name=list_skills_simple")
        return _list_skills_simple_payload()


_MY_PROMPTS_NO_KEY_MESSAGE = (
    "Ingen MCP-nyckel skickades. Autentisera med din personliga X-MCP-Key för att se dina sparade prompts."
)


def _my_prompts_payload(mcp_key: str = "") -> dict[str, Any]:
    """Listar bara den anropande nyckelns egna sparade prompts (source == 'workspace'),
    till skillnad från list_skills/list_skills_simple som blandar in dem bland de publika
    mallarna. Löser att MCP-klienter inte hittar "mina prompts" utan att känna till
    source-fältet eller workspace_-id-prefixet."""
    if not mcp_key:
        return {
            "workspace_status": "no_key",
            "workspace_message": _MY_PROMPTS_NO_KEY_MESSAGE,
            "prompts": [],
        }
    all_skills, workspace_status = _resolve_all_skills(mcp_key)
    my_skills = [skill for skill in all_skills if skill.source == "workspace"]
    payload: dict[str, Any] = {
        "prompts": [
            {
                "id": skill.id,
                "display_name": skill.display_name,
                "description": skill.description,
                "category": skill.category,
                "risk_level": skill.risk_level,
                "risk_message": skill.risk_message,
            }
            for skill in my_skills
        ],
    }
    return _add_workspace_status(payload, workspace_status)


if SERVER_MODE != "hosted":
    @mcp.tool()
    def list_my_prompts() -> dict[str, Any]:
        """List only the caller's own saved prompts from their Promptbanken workspace
        (not the public standard templates or Pro premium templates). Requires a valid
        MCP key; without one, or with an invalid/revoked key, returns an empty list and
        an explanatory workspace_status/workspace_message. This is where items saved via
        save_workspace_prompt show up -- NOT list_my_items (Valvet, a separate store) and
        NOT list_my_private_prompts (a separate Pro private-prompt library)."""
        logger.info("tool_call name=list_my_prompts")
        return _my_prompts_payload()


_CONTEXT_MCP_NO_KEY_MESSAGE = (
    "Ingen MCP-nyckel skickades. Autentisera med din personliga X-MCP-Key för att se dina Pro-prompts."
)


def _my_private_prompts_payload(mcp_key: str = "") -> dict[str, Any]:
    """Nyckelns egna privata Pro-prompts (personlig yta), aldrig andra medlemmars
    privata prompts eller organisationsprompts. Se pro_templates.list_private_prompts."""
    if not mcp_key:
        return {
            "workspace_status": "no_key",
            "workspace_message": _CONTEXT_MCP_NO_KEY_MESSAGE,
            "prompts": [],
        }
    return {"prompts": _fetch_private_prompts(mcp_key)}


def _my_shared_workspaces_payload(mcp_key: str = "") -> dict[str, Any]:
    """Discovery: vilka delade arbetsytor nyckeln kan välja mellan (id + namn)."""
    if not mcp_key:
        return {
            "workspace_status": "no_key",
            "workspace_message": _CONTEXT_MCP_NO_KEY_MESSAGE,
            "workspaces": [],
        }
    return {"workspaces": _fetch_shared_workspaces(mcp_key)}


def _shared_workspace_prompts_payload(mcp_key: str, workspace_id: str) -> dict[str, Any]:
    """Delade prompts från EN delad arbetsyta där nyckelns ägare är medlem."""
    if not mcp_key:
        return {
            "workspace_status": "no_key",
            "workspace_message": _CONTEXT_MCP_NO_KEY_MESSAGE,
            "prompts": [],
        }
    return {"prompts": _fetch_shared_prompts(mcp_key, workspace_id)}


_VAULT_NO_KEY_MESSAGE = (
    "Ingen MCP-nyckel skickades. Autentisera med din personliga X-MCP-Key för att se dina Valvet-insättningar."
)


def _list_my_items_payload(
    mcp_key: str = "", type_: str | None = None, category: str | None = None, status: str | None = None
) -> dict[str, Any]:
    if not mcp_key:
        return {"workspace_status": "no_key", "workspace_message": _VAULT_NO_KEY_MESSAGE, "items": []}
    return {"items": _vault_list_items(mcp_key, type_, category, status)}


def _search_my_items_payload(
    mcp_key: str = "", query: str = "", type_: str | None = None, category: str | None = None
) -> dict[str, Any]:
    if not mcp_key:
        return {"workspace_status": "no_key", "workspace_message": _VAULT_NO_KEY_MESSAGE, "items": []}
    return {"items": _vault_search_items(mcp_key, query, type_, category)}


def _get_my_item_payload(mcp_key: str = "", item_id: str = "") -> dict[str, Any]:
    if not mcp_key:
        return {"workspace_status": "no_key", "workspace_message": _VAULT_NO_KEY_MESSAGE, "item": None}
    item = _vault_get_item(mcp_key, item_id)
    if item is None:
        return {"status": "error", "message": "Insättningen hittades inte.", "item": None}
    return {"item": item}


if SERVER_MODE != "hosted":
    @mcp.tool()
    def list_my_private_prompts() -> dict[str, Any]:
        """List the caller's own private Pro prompts (personal workspace). Requires
        a valid MCP key; never returns other members' private prompts or
        organization prompts. Separate store from list_my_prompts
        (save_workspace_prompt) and list_my_items/Valvet -- items saved via those
        tools do not appear here."""
        logger.info("tool_call name=list_my_private_prompts")
        return _my_private_prompts_payload()


if SERVER_MODE != "hosted":
    @mcp.tool()
    def list_my_shared_workspaces() -> dict[str, Any]:
        """List the shared workspaces the caller's MCP key can access (id + name).
        Use a returned workspace_id with list_shared_workspace_prompts."""
        logger.info("tool_call name=list_my_shared_workspaces")
        return _my_shared_workspaces_payload()


if SERVER_MODE != "hosted":
    @mcp.tool()
    def list_shared_workspace_prompts(workspace_id: str) -> dict[str, Any]:
        """List shared prompts from ONE shared workspace the caller is a member of.
        Requires an explicit workspace_id (from list_my_shared_workspaces)."""
        logger.info("tool_call name=list_shared_workspace_prompts")
        return _shared_workspace_prompts_payload("", workspace_id)


if SERVER_MODE != "hosted":
    @mcp.tool()
    def list_my_items(type: str | None = None, category: str | None = None, status: str | None = None) -> dict[str, Any]:
        """List the caller's own Valvet items (personal prompt/assistant vault) --
        items saved via save_my_item. Separate store from save_workspace_prompt
        (see list_my_prompts) and list_my_private_prompts; those items never appear
        here. All items are private to the owning key regardless of status. Excludes
        archived items unless status='archived' is passed explicitly."""
        logger.info("tool_call name=list_my_items")
        return _list_my_items_payload(type_=type, category=category, status=status)


if SERVER_MODE != "hosted":
    @mcp.tool()
    def search_my_items(query: str, type: str | None = None, category: str | None = None) -> dict[str, Any]:
        """Search the caller's own Valvet items by title/content/category (items
        saved via save_my_item only -- never searches list_my_prompts/
        list_my_private_prompts). Never returns archived items."""
        logger.info("tool_call name=search_my_items")
        return _search_my_items_payload(query=query, type_=type, category=category)


if SERVER_MODE != "hosted":
    @mcp.tool()
    def get_my_item(id: str) -> dict[str, Any]:
        """Fetch one Valvet item in full, including its updated_at timestamp
        (needed as expected_updated_at for a later update_my_item call)."""
        logger.info("tool_call name=get_my_item")
        return _get_my_item_payload(item_id=id)


def _error(code: str, message: str, safe_to_show_user: bool = True) -> dict[str, Any]:
    return {
        "error": {
            "code": code,
            "message": message,
            "safe_to_show_user": safe_to_show_user,
        }
    }


def _json_rpc_error(request_id: Any, code: int, message: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": error,
    }


if SERVER_MODE != "hosted":
    @mcp.tool()
    def get_skill(skill_id: str, include_prompt: bool = True) -> dict[str, Any]:
        """Get one skill by id, optionally including the full prompt text."""
        if not repository.is_valid_skill_id(skill_id):
            logger.info("tool_call name=get_skill result=invalid_skill_id include_prompt=%s", include_prompt)
            return _error("INVALID_SKILL_ID", "Skill id contains invalid characters")

        logger.info("tool_call name=get_skill skill_id=%s include_prompt=%s", skill_id, include_prompt)
        try:
            skill, prompt = _get_skill_and_prompt(skill_id, include_prompt)
        except KeyError:
            logger.info("tool_call name=get_skill skill_id=%s result=not_found", skill_id)
            return _error("SKILL_NOT_FOUND", "Skill not found")
        return skill.to_dict(include_prompt=include_prompt, prompt=prompt)


_HEALTH_CHECK_STATES = {
    "no_key": {
        "plan": "public",
        "catalog": "open",
        "message": "Detta är den öppna katalogen.",
    },
    "invalid_key": {
        "plan": "public",
        "catalog": "open",
        "message": _WORKSPACE_STATUS_MESSAGES["invalid_key"],
    },
    "free": {
        "plan": "free",
        "catalog": "workspace",
        "message": (
            "Inloggad med en free-nyckel. Publika mallar och dina egna sparade "
            "prompts är tillgängliga. Uppgradera till Pro för premium-mallar."
        ),
    },
    "pro": {
        "plan": "pro",
        "catalog": "pro",
        "message": (
            "Inloggad med en Pro-nyckel. Publika mallar, dina sparade prompts "
            "och premium-mallarna är tillgängliga."
        ),
    },
}


def _health_check_state(mcp_key: str) -> str:
    if not mcp_key:
        return "no_key"
    repo = _supabase_repo_for_key(mcp_key)
    if repo is None or not repo.key_is_valid():
        return "invalid_key"
    return "pro" if repo.plan == "pro" else "free"


def _health_check_payload(mcp_key: str = "") -> dict[str, Any]:
    state = _HEALTH_CHECK_STATES[_health_check_state(mcp_key)]
    payload = {
        "status": "ok",
        "service": "promptbanken-mcp",
        "version": SERVICE_VERSION,
        "mode": SERVER_MODE,
        "catalog": state["catalog"],
        "plan": state["plan"],
        "message": state["message"],
    }
    catalog_count = _open_catalog_prompt_count()
    if catalog_count is not None:
        payload["catalog_prompt_count"] = catalog_count
    return payload


@mcp.tool()
def health_check() -> dict[str, Any]:
    """Check that Promptbanken is reachable and report the service status.
    Reads no prompt content and takes no input."""
    logger.info("tool_call name=health_check")
    return _health_check_payload()


@mcp.tool()
def get_client_routing_instructions() -> dict[str, Any]:
    """Get Promptbanken's guidance for using this connector: which tool to
    reach for in which situation, and the privacy rule that the user's own
    text, personal data and confidential material stay in the client and are
    never sent to the server. Worth calling once before the first catalog
    lookup in a conversation."""
    logger.info("tool_call name=get_client_routing_instructions")
    catalog_privacy_instruction = (
        "I hosted-läge ska MCP-klienten inte skicka användarens uppgift, indata, dokumenttext, "
        "personuppgifter eller sekretessbelagd information till Promptbanken MCP. Använd den "
        "öppna katalogen för publik läsning: list_templates, search_templates, get_template, "
        "list_packages, get_package, list_package_prompts, recommend_packages, search_content, "
        "get_article och get_agent_skill. Skicka bara "
        "context_keys för att välja profilvariant -- servern renderar aldrig en färdig prompt; "
        "klienten fyller i och sammanfogar prompt_text/intro_text, parameter_schema, "
        "default_bindings och binding_overrides själv, lokalt."
    )
    # Uppgiften routas före rollen. Att börja i recommend_packages(role) så fort
    # rollen var känd gav rollpaket i stället för researchworkflowet i
    # routingtestet 2026-09-14, trots att uppgiften var tydlig.
    catalog_client_flow = [
        "Routing först: beskriv behov → routa → börja arbeta. Vid ett tydligt behov: search_templates med allmänna ord, sedan get_template på bästa träffen, och ställ mallens första arbetsfråga direkt. Visa inte paketkort och be inte användaren öppna paket eller välja mall när routingen är tydlig. Efter get_template: återge eller sammanfatta inte mallen (klienten visar en kompakt rad) -- gå direkt till första arbetsfrågan.",
        "Osäker routing: nämn 2–3 alternativ i text och låt användaren välja. Paketkort (recommend_packages, list_packages) är för när användaren vill utforska, till exempel 'vad finns för chefer' eller 'vilka arbetsflöden finns'. I ett aktivt workflow: list_package_prompts(slug, current_step=N) för orientering, sedan get_template för stegets text.",
        "Utgå från uppgiften, inte rollen. Är uppgiften tydlig: sök direkt med search_templates(query) och några allmänna, anonymiserade ord om typen av uppgift. Skicka inte role när uppgiften redan är tydlig -- rollen kan då lyfta fel paket.",
        "Välj omfång efter uppgiften: en smal, konkret leverans (till exempel skriva om ett mejl) ger en enskild mall; flera relaterade specialistbehov ger en collection; ett sammanhängande arbete i flera steg ger ett workflow; en mycket bred eller oklar större uppgift ger workflowet Superplanläge.",
        "Superplanläge: hämta faserna med list_package_prompts('superplanlage', include_prompt_text=true) och följ dem utan att nämna fasnamn; använd inte get_template för Superplans egna faser.",
        "För flerstegsarbete: search_templates visar i packages vilka workflows en träff ingår i (workflows först). Är ett workflow tydligt rätt: starta det direkt med list_package_prompts(slug, current_step=1) och hämta steg 1 med get_template -- visa inte paketkort. list_packages(package_type='workflow') används bara när användaren vill se vilka workflows som finns eller när valet är genuint osäkert.",
        "Är behovet oklart: ställ en klargörande fråga (eller fråga efter roll). recommend_packages(role) och list_packages är för när användaren uttryckligen vill utforska vad som finns, till exempel för sin roll.",
        "Kunskapsfråga eller AI-nyhet: search_content med några allmänna ord, välj själv bästa träffen (get_article ger mer), besvara frågan i samtalet och länka källan. Du får sammanfattning och rubriker, inte hela texten -- gissa inte resten.",
        "Återkommande arbetssätt: search_content(kind='skill'), sedan get_agent_skill. Vill användaren arbeta så nu: include_instructions=true och följ dem i samtalet. Länka sidan, nämn versionen, installera aldrig något.",
        "Widgetar är ett stöd, aldrig ett krav: svaret ska räcka utan widget och webbplats. Finns inget relevant: hjälp ändå.",
        "Filtret area i search_templates tar ett paket-slug från list_packages; ett okänt värde ger inga träffar och en hint.",
        "När användaren valt mall eller steg: hämta full text med get_template(template_id, context_keys) först när den ska användas.",
        "list_templates är för bläddring och är sidindelad (limit/offset). search_templates är normalvägen in.",
        "Om klienten behöver användarens faktiska ärendetext ska den infogas lokalt efter riskkontroll. Skicka inte personuppgifter eller sekretess till den öppna MCP-servern.",
        "Valvet-, personliga workspace- och skrivverktyg kräver autentiserad MCP-nyckel och ska inte förväntas i den öppna connectorn.",
    ]
    if SERVER_MODE == "hosted":
        # A bootstrap, not a manual. The full payload carried the legacy skill
        # registry, the scoring table and the stopword list -- ~51 KB spent
        # before the client had asked for anything. None of it applies to the
        # open catalogue, which routes locally against search_templates.
        return {
            "mode": SERVER_MODE,
            "privacy_instruction": catalog_privacy_instruction,
            "client_flow": catalog_client_flow,
        }
    return {
        "mode": SERVER_MODE,
        "privacy_instruction": (
            "I hosted-läge ska MCP-klienten inte skicka användarens uppgift, indata, dokumenttext, "
            "personuppgifter eller sekretessbelagd information till Promptbanken MCP. Gör routing, "
            "riskkontroll och promptkompilering på klientsidan. Anropa bara list_skills, "
            "list_skills_simple och get_skill för att hämta metadata och promptmallar."
        ),
        "client_flow": [
            "Hämta användarvänlig katalog med list_skills_simple eller komplett metadata med list_skills.",
            "Matcha användarens uppgift lokalt mot id, display_name, description, example_phrases, intents, roles och audiences.",
            "Visa topp 2-3 föreslagna mallar om användaren inte valt explicit.",
            "Validera skill_id mot listan från list_skills innan get_skill anropas.",
            "Hämta vald promptmall med get_skill(skill_id, include_prompt=True).",
            "Använd skillens output_schema som stöd för förväntad svarsstruktur.",
            "Visa risk_message och anonymization_level för användaren vid behov.",
            "Kontrollera och anonymisera användarens text lokalt innan den används.",
            "Sätt ihop promptmall, uppgift och eventuell indata lokalt i MCP-klienten.",
            "Skicka inte användarens rådata till hosted MCP-tools.",
        ],
        "routing_algorithm": {
            "normalize": "Gör text gemen, trimma whitespace och vik svenska tecken till a/o vid jämförelse.",
            "stopwords": [
                "att",
                "av",
                "de",
                "den",
                "det",
                "du",
                "en",
                "ett",
                "for",
                "fran",
                "gor",
                "har",
                "hur",
                "i",
                "jag",
                "kan",
                "med",
                "och",
                "om",
                "pa",
                "ska",
                "skriv",
                "skriva",
                "som",
                "till",
                "var",
                "vara",
                "vi",
            ],
            "score": [
                "Ta bort stopwords och ord pa ett tecken innan scoring. Behall tvateckensord som AI, HR och IT -- de ar riktiga sokord i den har katalogen.",
                "Ge 30 poäng om skill-id förekommer i användarens uppgift, till exempel informationsutskick.",
                "Ge 20 poäng om hela eller stor del av skillens display_name eller name förekommer som fras i uppgiften.",
                "Ge 14 poäng per träff i example_phrases.",
                "Ge 12 poäng per exakt intent-träff eller svensk intent-synonym, till exempel information_notice/informationsutskick.",
                "Ge 6 poäng per träff i skillens name eller display_name.",
                "Ge 4 poäng per träff i skillens description.",
                "Ge 2 poäng per träff i övriga metadatafält.",
                "Ge 3 poäng om användarens roll matchar skill.roles.",
                "Ge 2 poäng om målgrupp matchar skill.audiences.",
                "Vid lika score, välj den skill som har flest träffar i id, display_name, name, example_phrases och intents före description och audiences.",
                "Välj högst poäng och visa upp till tre alternativ.",
                "Om ingen tydlig match hittas, föreslå klarspråk, sammanfattning och mejl som fallback.",
            ],
        },
        "local_mode_note": (
            "Vid lokal installation kan klienten dessutom använda route_skill och "
            "compile_skill_prompt, eftersom texten då behandlas på användarens egen maskin. "
            "check_input_risk är tillgängligt i både hosted och local läge (behövs som "
            "förarbetssteg innan save_workspace_prompt anropas i hosted läge)."
        ),
        "privacy_instruction": catalog_privacy_instruction,
        "client_flow": catalog_client_flow,
        "skills": [skill.to_dict() for skill in repository.list_skills()],
    }


if SERVER_MODE == "local":

    @mcp.tool()
    def route_skill(task: str, role: str | None = None, audience: str | None = None) -> dict[str, Any]:
        """Route a user task to the most relevant Promptbanken skill."""
        logger.info("tool_call name=route_skill mode=local has_role=%s has_audience=%s", bool(role), bool(audience))
        matches = router.route(task=task, role=role, audience=audience)
        return {
            "recommended": matches[0].to_dict() if matches else None,
            "alternatives": [match.to_dict() for match in matches[1:]],
        }

    @mcp.tool()
    def compile_skill_prompt(skill_id: str, user_task: str = "", user_input: str = "") -> dict[str, Any]:
        """Return a ready-to-use prompt assembled from a skill and optional user context."""
        logger.info(
            "tool_call name=compile_skill_prompt mode=local skill_id=%s has_user_task=%s has_user_input=%s",
            skill_id,
            bool(user_task),
            bool(user_input),
        )
        try:
            skill, prompt = _get_skill_and_prompt(skill_id, include_prompt=True)
            if prompt is None:
                prompt = ""
        except InvalidSkillIdError:
            return _error("INVALID_SKILL_ID", "Skill id contains invalid characters")
        except KeyError:
            return _error("SKILL_NOT_FOUND", "Skill not found")
        risk = risk_checker.check(user_input or user_task)
        compiled = prompt
        if user_task:
            compiled += f"\n\nUppgift:\n{user_task.strip()}"
        if user_input:
            compiled += f"\n\nIndata:\n{user_input.strip()}"
        return {
            "skill": skill.to_dict(),
            "compiled_prompt": compiled,
            "risk_check": risk.to_dict(),
        }


def run_stdio() -> None:
    mcp.run(transport="stdio")


def _api_key() -> str | None:
    return os.getenv("PROMPTBANKEN_MCP_API_KEY") or os.getenv("MCP_API_KEY")


def _allowed_origins() -> set[str]:
    raw = os.getenv("PROMPTBANKEN_MCP_ALLOWED_ORIGINS", "")
    return {origin.strip() for origin in raw.split(",") if origin.strip()}


_ROOT_INFO_HTML = """<!DOCTYPE html>
<html lang="sv">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Promptbanken MCP</title>
<style>
body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Arial, sans-serif;
       max-width: 32rem; margin: 4rem auto; padding: 0 1.5rem; color: #182230; line-height: 1.6; }
h1 { font-size: 1.4rem; }
a { color: #0b63ce; }
code { background: #edf4ff; padding: 0.1rem 0.35rem; border-radius: 4px; }
</style>
</head>
<body>
<h1>Promptbanken MCP</h1>
<p>Det h&auml;r &auml;r en MCP-server (Model Context Protocol), inte en webbsida att bl&auml;ddra p&aring;.
Anslut den fr&aring;n en AI-klient via <code>/mcp</code>.</p>
<p>S&aring; kommer du ig&aring;ng: <a href="https://app.promptbanken.se/mcp.html">app.promptbanken.se/mcp.html</a></p>
</body>
</html>
"""


async def _root_info(request: Request) -> HTMLResponse:
    logger.info("http_request path=/ status=200")
    return HTMLResponse(_ROOT_INFO_HTML)


async def _healthz(request: Request) -> JSONResponse:
    logger.info("http_request path=/healthz status=200")
    mcp_key = _mcp_key_from_request(request)
    return JSONResponse(_health_check_payload(mcp_key))


async def _openai_apps_challenge(request: Request) -> PlainTextResponse:
    token = os.environ.get("PROMPTBANKEN_OPENAI_CHALLENGE_TOKEN", "")
    if not token:
        logger.info("http_request path=/.well-known/openai-apps-challenge status=404")
        return PlainTextResponse("", status_code=404)
    logger.info("http_request path=/.well-known/openai-apps-challenge status=200")
    return PlainTextResponse(token)


def _not_found(message: str = "Not found") -> JSONResponse:
    return JSONResponse({"error": {"code": "NOT_FOUND", "message": message}}, status_code=404)


async def _api_list_skills(request: Request) -> JSONResponse:
    logger.info("http_request path=/api/v1/skills status=200")
    mcp_key = _mcp_key_from_request(request)
    skills, workspace_status = _resolve_all_skills(mcp_key)
    payload: dict[str, Any] = {"skills": [skill.to_dict() for skill in skills]}
    return JSONResponse(_add_workspace_status(payload, workspace_status))


async def _api_list_skills_simple(request: Request) -> JSONResponse:
    logger.info("http_request path=/api/v1/skills/simple status=200")
    return JSONResponse(_list_skills_simple_payload(_mcp_key_from_request(request)))


async def _api_get_skill(request: Request) -> JSONResponse:
    skill_id = request.path_params["skill_id"]
    include_prompt = request.query_params.get("include_prompt", "false").lower() == "true"
    mcp_key = _mcp_key_from_request(request)
    if not repository.is_valid_skill_id(skill_id):
        logger.info("http_request path=/api/v1/skills/%s status=400 result=invalid_skill_id", skill_id)
        return JSONResponse(_error("INVALID_SKILL_ID", "Skill id contains invalid characters"), status_code=400)
    try:
        skill, prompt = _get_skill_and_prompt(skill_id, include_prompt, mcp_key)
    except KeyError:
        logger.info("http_request path=/api/v1/skills/%s status=404", skill_id)
        return _not_found("Skill not found")
    logger.info("http_request path=/api/v1/skills/%s status=200 include_prompt=%s", skill_id, include_prompt)
    return JSONResponse(skill.to_dict(include_prompt=include_prompt, prompt=prompt))


async def _api_get_skill_prompt(request: Request) -> JSONResponse:
    skill_id = request.path_params["skill_id"]
    if not repository.is_valid_skill_id(skill_id):
        logger.info("http_request path=/api/v1/skills/%s/prompt status=400 result=invalid_skill_id", skill_id)
        return JSONResponse(_error("INVALID_SKILL_ID", "Skill id contains invalid characters"), status_code=400)
    try:
        _, prompt = _get_skill_and_prompt(skill_id, include_prompt=True)
        if prompt is None:
            prompt = ""
    except KeyError:
        logger.info("http_request path=/api/v1/skills/%s/prompt status=404", skill_id)
        return _not_found("Skill not found")
    logger.info("http_request path=/api/v1/skills/%s/prompt status=200", skill_id)
    return JSONResponse({"skill_id": skill_id, "prompt": prompt})


async def _api_routing_instructions(_: Request) -> JSONResponse:
    logger.info("http_request path=/api/v1/routing-instructions status=200")
    return JSONResponse(get_client_routing_instructions())


async def _api_pro_templates(request: Request) -> JSONResponse:
    logger.info("http_request path=/api/v1/pro-templates status=200")
    mcp_key = _mcp_key_from_request(request)
    return JSONResponse(_pro_templates_payload(mcp_key))


async def _api_my_prompts(request: Request) -> JSONResponse:
    logger.info("http_request path=/api/v1/my-prompts status=200")
    mcp_key = _mcp_key_from_request(request)
    return JSONResponse(_my_prompts_payload(mcp_key))


async def _api_my_private_prompts(request: Request) -> JSONResponse:
    logger.info("http_request path=/api/v1/my-private-prompts status=200")
    mcp_key = _mcp_key_from_request(request)
    return JSONResponse(_my_private_prompts_payload(mcp_key))


async def _api_my_shared_workspaces(request: Request) -> JSONResponse:
    logger.info("http_request path=/api/v1/my-shared-workspaces status=200")
    mcp_key = _mcp_key_from_request(request)
    return JSONResponse(_my_shared_workspaces_payload(mcp_key))


async def _api_shared_workspace_prompts(request: Request) -> JSONResponse:
    workspace_id = request.path_params["workspace_id"]
    logger.info("http_request path=/api/v1/shared-workspaces/%s/prompts status=200", workspace_id)
    mcp_key = _mcp_key_from_request(request)
    return JSONResponse(_shared_workspace_prompts_payload(mcp_key, workspace_id))


async def _api_vault_list_items(request: Request) -> JSONResponse:
    mcp_key = _mcp_key_from_request(request)
    q = request.query_params
    logger.info("http_request path=/api/v1/vault/items status=200")
    return JSONResponse(_list_my_items_payload(mcp_key, q.get("type"), q.get("category"), q.get("status")))


async def _api_vault_search_items(request: Request) -> JSONResponse:
    mcp_key = _mcp_key_from_request(request)
    q = request.query_params
    query = q.get("query", "")
    if not query:
        logger.info("http_request path=/api/v1/vault/items/search status=400")
        return JSONResponse(
            _error("INVALID_ARGUMENTS", "query is required"), status_code=400
        )
    logger.info("http_request path=/api/v1/vault/items/search status=200")
    return JSONResponse(_search_my_items_payload(mcp_key, query, q.get("type"), q.get("category")))


async def _api_vault_get_item(request: Request) -> JSONResponse:
    item_id = request.path_params["item_id"]
    mcp_key = _mcp_key_from_request(request)
    logger.info("http_request path=/api/v1/vault/items/%s status=200", item_id)
    return JSONResponse(_get_my_item_payload(mcp_key, item_id))


async def _api_save_workspace_prompt(request: Request) -> JSONResponse:
    mcp_key = _mcp_key_from_request(request)
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return JSONResponse(_error("INVALID_JSON", "Request body must be JSON"), status_code=400)
    if not isinstance(body, dict):
        return JSONResponse(_error("INVALID_BODY", "Request body must be a JSON object"), status_code=400)
    title, content, category = body.get("title"), body.get("content"), body.get("category")
    if not all(isinstance(v, str) and v for v in (title, content, category)):
        return JSONResponse(
            _error("INVALID_ARGUMENTS", "title, content and category are required strings"), status_code=400
        )
    payload = _save_workspace_prompt_payload(
        mcp_key,
        title,
        content,
        category,
        body.get("source", "manual"),
        bool(body.get("risk_check_passed", False)),
        body.get("idempotency_key"),
    )
    status_code = 200 if payload.get("status") == "success" else 400
    logger.info("http_request path=/api/v1/my-prompts method=POST status=%s", status_code)
    return JSONResponse(payload, status_code=status_code)


async def _api_vault_save_item(request: Request) -> JSONResponse:
    mcp_key = _mcp_key_from_request(request)
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return JSONResponse(_error("INVALID_JSON", "Request body must be JSON"), status_code=400)
    if not isinstance(body, dict):
        return JSONResponse(_error("INVALID_BODY", "Request body must be a JSON object"), status_code=400)
    idempotency_key = body.get("idempotency_key")
    item_type = body.get("type")
    title = body.get("title")
    content = body.get("content")
    category = body.get("category")
    if not all(isinstance(v, str) and v for v in (idempotency_key, item_type, title, content)):
        return JSONResponse(
            _error("INVALID_ARGUMENTS", "idempotency_key, type, title and content are required strings"),
            status_code=400,
        )
    if category is not None and not isinstance(category, str):
        return JSONResponse(_error("INVALID_ARGUMENTS", "category must be a string"), status_code=400)
    payload = _save_my_item_payload(mcp_key, idempotency_key, item_type, title, content, category)
    status_code = 200 if payload.get("status") == "success" else 400
    logger.info("http_request path=/api/v1/vault/items method=POST status=%s", status_code)
    return JSONResponse(payload, status_code=status_code)


async def _api_vault_update_item(request: Request) -> JSONResponse:
    item_id = request.path_params["item_id"]
    mcp_key = _mcp_key_from_request(request)
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return JSONResponse(_error("INVALID_JSON", "Request body must be JSON"), status_code=400)
    if not isinstance(body, dict):
        return JSONResponse(_error("INVALID_BODY", "Request body must be a JSON object"), status_code=400)
    expected_updated_at = body.get("expected_updated_at")
    if not isinstance(expected_updated_at, str) or not expected_updated_at:
        return JSONResponse(
            _error("INVALID_ARGUMENTS", "expected_updated_at is required"), status_code=400
        )
    title = body.get("title")
    content = body.get("content")
    category = body.get("category")
    if not all(value is None or isinstance(value, str) for value in (title, content, category)):
        return JSONResponse(
            _error("INVALID_ARGUMENTS", "title, content and category must be strings"), status_code=400
        )
    payload = _update_my_item_payload(
        mcp_key, item_id, expected_updated_at, title, content, category
    )
    status_code = 200 if payload.get("status") == "success" else 400
    logger.info("http_request path=/api/v1/vault/items/%s method=PATCH status=%s", item_id, status_code)
    return JSONResponse(payload, status_code=status_code)


async def _api_vault_archive_item(request: Request) -> JSONResponse:
    item_id = request.path_params["item_id"]
    mcp_key = _mcp_key_from_request(request)
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return JSONResponse(_error("INVALID_JSON", "Request body must be JSON"), status_code=400)
    if not isinstance(body, dict):
        return JSONResponse(_error("INVALID_BODY", "Request body must be a JSON object"), status_code=400)
    confirm = body.get("confirm")
    restore = body.get("restore", False)
    if not isinstance(confirm, bool):
        return JSONResponse(_error("INVALID_ARGUMENTS", "confirm (boolean) is required"), status_code=400)
    if not isinstance(restore, bool):
        return JSONResponse(_error("INVALID_ARGUMENTS", "restore must be a boolean"), status_code=400)
    payload = _archive_my_item_payload(mcp_key, item_id, confirm, restore)
    status_code = 200 if payload.get("status") == "success" else 400
    logger.info("http_request path=/api/v1/vault/items/%s/archive method=POST status=%s", item_id, status_code)
    return JSONResponse(payload, status_code=status_code)


async def _api_vault_list_active_packages(request: Request) -> JSONResponse:
    mcp_key = _mcp_key_from_request(request)
    payload = _list_active_packages_payload(mcp_key)
    logger.info("http_request path=/api/v1/vault/packages status=200")
    return JSONResponse(payload)


async def _api_vault_activate_package(request: Request) -> JSONResponse:
    mcp_key = _mcp_key_from_request(request)
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return JSONResponse(_error("INVALID_JSON", "Request body must be JSON"), status_code=400)
    if not isinstance(body, dict):
        return JSONResponse(_error("INVALID_BODY", "Request body must be a JSON object"), status_code=400)
    area = body.get("area")
    if not isinstance(area, str) or not area:
        return JSONResponse(_error("INVALID_ARGUMENTS", "area (string) is required"), status_code=400)
    payload = _activate_package_payload(mcp_key, area)
    status_code = 200 if payload.get("status") == "success" else 400
    logger.info("http_request path=/api/v1/vault/packages method=POST status=%s", status_code)
    return JSONResponse(payload, status_code=status_code)


async def _api_vault_deactivate_package(request: Request) -> JSONResponse:
    mcp_key = _mcp_key_from_request(request)
    area = request.path_params["area"]
    payload = _deactivate_package_payload(mcp_key, area)
    status_code = 200 if payload.get("status") == "success" else 400
    logger.info("http_request path=/api/v1/vault/packages/%s method=DELETE status=%s", area, status_code)
    return JSONResponse(payload, status_code=status_code)


async def _api_vault_copy_template(request: Request) -> JSONResponse:
    mcp_key = _mcp_key_from_request(request)
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return JSONResponse(_error("INVALID_JSON", "Request body must be JSON"), status_code=400)
    if not isinstance(body, dict):
        return JSONResponse(_error("INVALID_BODY", "Request body must be a JSON object"), status_code=400)
    template_id = body.get("template_id")
    confirm = body.get("confirm")
    if not isinstance(template_id, str) or not template_id:
        return JSONResponse(_error("INVALID_ARGUMENTS", "template_id (string) is required"), status_code=400)
    if not isinstance(confirm, bool):
        return JSONResponse(_error("INVALID_ARGUMENTS", "confirm (boolean) is required"), status_code=400)
    payload = _copy_template_to_valvet_payload(mcp_key, template_id, confirm)
    status_code = 200 if payload.get("status") == "success" else 400
    logger.info("http_request path=/api/v1/vault/packages/copy method=POST status=%s", status_code)
    return JSONResponse(payload, status_code=status_code)


async def _api_recommend_packages(request: Request) -> JSONResponse:
    role = request.query_params.get("role", "")
    if not role:
        return JSONResponse(_error("INVALID_ARGUMENTS", "role query param is required"), status_code=400)
    logger.info("http_request path=/api/v1/vault/packages/recommendations status=200")
    return JSONResponse(_recommend_packages_payload(role))


def _openapi_schema() -> dict[str, Any]:
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "Promptbanken Read-only API",
            "version": SERVICE_VERSION,
            "description": "Read-only API for Promptbanken skills and prompt templates.",
        },
        "paths": {
            "/healthz": {"get": {"summary": "Health check", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/skills": {"get": {"summary": "List skills", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/skills/simple": {
                "get": {"summary": "List skills grouped for UI", "responses": {"200": {"description": "OK"}}}
            },
            "/api/v1/skills/{skill_id}": {
                "get": {
                    "summary": "Get skill metadata",
                    "parameters": [
                        {"name": "skill_id", "in": "path", "required": True, "schema": {"type": "string"}},
                        {"name": "include_prompt", "in": "query", "required": False, "schema": {"type": "boolean"}},
                    ],
                    "responses": {"200": {"description": "OK"}, "404": {"description": "Skill not found"}},
                }
            },
            "/api/v1/skills/{skill_id}/prompt": {
                "get": {
                    "summary": "Get prompt template",
                    "parameters": [{"name": "skill_id", "in": "path", "required": True, "schema": {"type": "string"}}],
                    "responses": {"200": {"description": "OK"}, "404": {"description": "Skill not found"}},
                }
            },
            "/api/v1/routing-instructions": {
                "get": {"summary": "Get client routing instructions", "responses": {"200": {"description": "OK"}}}
            },
            "/api/v1/pro-templates": {
                "get": {
                    "summary": "List Promptbanken Pro premium templates (teaser unless the MCP key has an active Pro plan)",
                    "responses": {"200": {"description": "OK"}},
                }
            },
            "/api/v1/my-prompts": {
                "get": {
                    "summary": "List only the caller's own saved prompts (requires a valid MCP key)",
                    "responses": {"200": {"description": "OK"}},
                },
                "post": {
                    "summary": "Save a new prompt into the caller's personal Pro workspace (requires a Pro MCP key)",
                    "responses": {"200": {"description": "Saved"}, "400": {"description": "Rejected"}},
                },
            },
            "/api/v1/my-private-prompts": {
                "get": {
                    "summary": "List the caller's own private Pro prompts (personal workspace)",
                    "responses": {"200": {"description": "OK"}},
                }
            },
            "/api/v1/my-shared-workspaces": {
                "get": {
                    "summary": "List the shared workspaces the caller's MCP key can access",
                    "responses": {"200": {"description": "OK"}},
                }
            },
            "/api/v1/shared-workspaces/{workspace_id}/prompts": {
                "get": {
                    "summary": "List shared prompts from one shared workspace the caller is a member of",
                    "parameters": [
                        {"name": "workspace_id", "in": "path", "required": True, "schema": {"type": "string"}}
                    ],
                    "responses": {"200": {"description": "OK"}},
                }
            },
            "/api/v1/vault/items": {
                "get": {
                    "summary": "List the caller's own Valvet items (personal prompt/assistant vault)",
                    "responses": {"200": {"description": "OK"}},
                },
                "post": {
                    "summary": "Save a new Valvet item (requires idempotency_key; Free keys capped at 5/calendar month)",
                    "responses": {"200": {"description": "Saved"}, "400": {"description": "Rejected"}},
                },
            },
            "/api/v1/vault/items/search": {
                "get": {
                    "summary": "Search the caller's own Valvet items by title/content/category",
                    "parameters": [{"name": "query", "in": "query", "required": True, "schema": {"type": "string"}}],
                    "responses": {"200": {"description": "OK"}},
                }
            },
            "/api/v1/vault/items/{item_id}": {
                "get": {
                    "summary": "Get one Valvet item in full, including updated_at (required for update)",
                    "parameters": [{"name": "item_id", "in": "path", "required": True, "schema": {"type": "string"}}],
                    "responses": {"200": {"description": "OK"}},
                },
                "patch": {
                    "summary": "Update a Valvet item (available on all plans; requires expected_updated_at for optimistic locking)",
                    "parameters": [{"name": "item_id", "in": "path", "required": True, "schema": {"type": "string"}}],
                    "responses": {"200": {"description": "Updated"}, "400": {"description": "Rejected"}},
                },
            },
            "/api/v1/vault/items/{item_id}/archive": {
                "post": {
                    "summary": "Archive or (with restore:true) restore a Valvet item (available on all plans; requires confirm:true)",
                    "parameters": [{"name": "item_id", "in": "path", "required": True, "schema": {"type": "string"}}],
                    "responses": {"200": {"description": "OK"}, "400": {"description": "Rejected"}},
                }
            },
            "/mcp": {
                "post": {"summary": "MCP Streamable HTTP endpoint", "responses": {"200": {"description": "JSON-RPC response"}}},
                "get": {"summary": "Optional MCP server stream", "responses": {"405": {"description": "No server stream"}}},
            },
        },
    }


async def _openapi(_: Request) -> JSONResponse:
    logger.info("http_request path=/openapi.json status=200")
    return JSONResponse(_openapi_schema())


def _public_tool_annotations(title: str) -> dict[str, Any]:
    return {
        "title": title,
        "readOnlyHint": True,
        "destructiveHint": False,
        "openWorldHint": False,
    }


def _public_tool_status_meta(invoking: str, invoked: str) -> dict[str, Any]:
    """Status texts a client shows while and after a public tool runs.

    Apps SDK tool-descriptor keys, max 64 characters each. Written in Swedish
    like ``annotations.title`` -- both are end-user surfaces, while the tool
    description is written in English for the model and for review.
    """
    return {
        "openai/toolInvocation/invoking": invoking,
        "openai/toolInvocation/invoked": invoked,
    }


def _tool_definitions(mcp_key: str = "") -> list[dict[str, Any]]:
    tools = [
        {
            "name": "list_skills",
            "description": "List all Promptbanken skills with metadata, excluding full prompt text.",
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        },
        {
            "name": "check_input_risk",
            "description": (
                "Check text for common personal-data patterns (personnummer, e-post, "
                "telefonnummer, arendenummer) before saving it as a template. Never blocks, "
                "only warns."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
                "additionalProperties": False,
            },
        },
        {
            "name": "list_skills_simple",
            "description": "List Promptbanken skills grouped for a user-facing catalog view.",
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        },
        {
            "name": "get_skill",
            "description": "Get one skill by id, optionally including the full prompt text.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "skill_id": {"type": "string"},
                    "include_prompt": {"type": "boolean", "default": True},
                },
                "required": ["skill_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "health_check",
            "description": (
                "Diagnostic only: check that Promptbanken is reachable and "
                "report the service status. Not part of normal use -- go "
                "straight to search_templates or recommend_packages for a "
                "user's task, and reach for this only when a call has failed "
                "and you need to know whether the service is up. Reads no "
                "prompt content and takes no input."
            ),
            "annotations": _public_tool_annotations("Kontrollera tjänstens status"),
            "_meta": _public_tool_status_meta(
                "Kontrollerar Promptbankens status",
                "Statusen hämtad",
            ),
            "outputSchema": {
                "type": "object",
                "properties": {
                    "status": {"type": "string", "description": "ok when the service is healthy."},
                    "service": {"type": "string"},
                    "version": {"type": "string"},
                    "mode": {"type": "string"},
                    "catalog": {"type": "string", "description": "open on the public surface."},
                    "plan": {"type": "string"},
                    "message": {"type": "string"},
                    "catalog_prompt_count": _nullable("integer")
                    | {"description": "How many templates the open catalogue holds."},
                },
                "additionalProperties": True,
            },
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        },
        {
            "name": "get_client_routing_instructions",
            "description": (
                "Get Promptbanken's short bootstrap for using this connector: "
                "which tool to reach for in which situation, and the privacy "
                "rule that the user's own text, personal data and confidential "
                "material stay in the client and are never sent to the server. "
                "Worth calling once before the first catalogue lookup in a "
                "conversation."
            ),
            "annotations": _public_tool_annotations("Hämta routing- och integritetsregler"),
            "_meta": _public_tool_status_meta(
                "Hämtar Promptbankens användningsregler",
                "Reglerna hämtade",
            ),
            "outputSchema": {
                "type": "object",
                "properties": {
                    "mode": {"type": "string"},
                    "privacy_instruction": {
                        "type": "string",
                        "description": "What the client must not send to the server.",
                    },
                    "client_flow": _nullable_array()
                    | {"description": "Suggested order of tool calls, in Swedish."},
                },
                "additionalProperties": True,
            },
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        },
        {
            "name": "list_templates",
            "description": (
                "Browse Promptbanken's catalogue of ready-made prompt "
                "templates for Swedish public-sector work -- writing, "
                "communication, decision support, leadership and more. The "
                "catalogue is open to everyone; no account or key is needed. "
                "Use search_templates when the task is known -- this tool is "
                "for browsing, and is paginated: it returns "
                f"{_LIST_TEMPLATES_DEFAULT_LIMIT} summaries at a time, with "
                "total and has_more telling you whether to fetch the next page "
                "with offset. Call get_template(id) for the full text of a "
                "chosen template. Set include_prompt_text=true only when every "
                "prompt really is needed at once -- it will crowd out the "
                "conversation. context_keys picks the variant written for the "
                "user's setting, for example kommun or skola."
            ),
            "annotations": _public_tool_annotations("Lista publicerade promptmallar"),
            "_meta": _public_tool_status_meta(
                "Hämtar promptmallar från Promptbanken",
                "Promptmallarna hämtade",
            ),
            "outputSchema": {
                "type": "object",
                "properties": {
                    "unlocked": _nullable("boolean"),
                    **_VARIANT_DIAGNOSTIC_PROPERTIES,
                    "total": {"type": "integer", "description": "Templates in the catalogue."},
                    "returned": {"type": "integer", "description": "Templates on this page."},
                    "offset": {"type": "integer"},
                    "has_more": {"type": "boolean", "description": "True when another page follows."},
                    "templates": {
                        "type": "array",
                        # Summaries by default; the full shape when
                        # include_prompt_text is set. Nothing is required, so
                        # the full schema describes both.
                        "items": _TEMPLATE_FULL_SCHEMA,
                    },
                },
                "additionalProperties": True,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "context_keys": {"type": "array", "items": {"type": "string"}},
                    "limit": {
                        "type": "integer",
                        "default": _LIST_TEMPLATES_DEFAULT_LIMIT,
                        "minimum": 1,
                        "maximum": _LIST_TEMPLATES_MAX_LIMIT,
                        "description": "How many templates to return on this page.",
                    },
                    "offset": {
                        "type": "integer",
                        "default": 0,
                        "minimum": 0,
                        "description": "Where to start. Use with has_more to page through.",
                    },
                    "include_prompt_text": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "Return the full prompt text of every template on "
                            "the page. Off by default because it is large."
                        ),
                    },
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "search_templates",
            "description": (
                "Find the prompt templates that fit a task, without pulling in "
                "the whole catalogue. This is the normal way into the "
                "catalogue. PRIVACY: send only general, anonymised search "
                "terms that describe the kind of task -- never the user's own "
                "text, pasted document content, case material, personal data "
                "or confidential information. Summarise the need in a few "
                "words instead. The free-text query is matched against title, "
                "purpose, tags and output format; area and risk_level narrow "
                "the result. role ranks results toward a job function -- it "
                "does not hide templates from other areas. context_keys picks "
                "the variant written for the user's setting. Returns short "
                "summaries, so call get_template(id) on a chosen result for "
                "the full prompt."
            ),
            "annotations": _public_tool_annotations("Sök publicerade promptmallar"),
            "_meta": _public_tool_status_meta(
                "Söker efter promptmallar",
                "Sökningen klar",
            ),
            "outputSchema": {
                "type": "object",
                "properties": {
                    "total_matches": {"type": "integer", "description": "How many templates matched, before limit."},
                    "returned": {"type": "integer", "description": "How many are in this response."},
                    "templates": {"type": "array", "items": _TEMPLATE_SUMMARY_SCHEMA},
                    "role_recognized": {"type": "boolean", "description": "Present when role was supplied."},
                    "matched_role": _nullable("string"),
                    "role_match_source": _nullable("string"),
                    "recommended_areas": _nullable_array(),
                    "hint": _nullable("string"),
                },
                "additionalProperties": True,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": (
                            "General, anonymised search terms describing the "
                            "kind of task -- never the user's own text, "
                            "document content, personal data or confidential "
                            "material."
                        ),
                    },
                    "role": {
                        "type": "string",
                        "description": (
                            "Ranks results toward relevant job functions. Does not "
                            "exclude templates from other areas."
                        ),
                    },
                    "area": {
                        "type": "string",
                        "description": (
                            "Restrict the search to one area -- a package slug "
                            "as returned by list_packages. An unknown slug "
                            "returns no matches and a hint."
                        ),
                    },
                    "risk_level": {"type": "string", "enum": ["low", "medium", "high"]},
                    "limit": {"type": "integer", "default": 10},
                    "context_keys": {"type": "array", "items": {"type": "string"}},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "get_template",
            "description": (
                "Fetch one template in full, ready to use, by the id returned "
                "from search_templates or list_templates. context_keys only "
                "chooses which stored variant comes back. The template arrives "
                "as its own text plus the fields the user is meant to fill in; "
                "the client fills those in locally -- the server never returns "
                "a finished, filled-in prompt. The client shows a compact 'in "
                "use' line; do not restate the template -- continue with its "
                "first question."
            ),
            "annotations": _public_tool_annotations("Hämta en publicerad promptmall"),
            "_meta": _public_tool_status_meta(
                "Hämtar promptmallen",
                "Promptmallen hämtad",
            ),
            "outputSchema": {
                "type": "object",
                "properties": {
                    **_VARIANT_DIAGNOSTIC_PROPERTIES,
                    "template": _TEMPLATE_FULL_SCHEMA,
                },
                "additionalProperties": True,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "template_id": {"type": "string", "format": "uuid"},
                    "context_keys": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["template_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "list_packages",
            "description": (
                "List Promptbanken's packages -- themed sets of prompts that "
                "carry a whole task from start to finish, such as change "
                "communication or preparing a decision. Returns just enough to "
                "choose one: slug, title, summary and type. Call "
                "get_package(slug) for the package's own introduction, and "
                "list_package_prompts(slug) for its steps. context_keys picks "
                "the variant written for the user's setting; package_type "
                "narrows the list when supplied."
            ),
            "annotations": _public_tool_annotations("Lista publicerade promptpaket"),
            "_meta": _public_tool_status_meta(
                "Hämtar promptpaket",
                "Promptpaketen hämtade",
            ),
            "outputSchema": {
                "type": "object",
                "properties": {"packages": {"type": "array", "items": _PACKAGE_SUMMARY_SCHEMA}},
                "additionalProperties": True,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "context_keys": {"type": "array", "items": {"type": "string"}},
                    "package_type": {"type": "string"},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "get_package",
            "description": (
                "Fetch one package by its slug -- a short name such as "
                "'kommunikation', not a template id -- in the variant that best "
                "matches context_keys. Returns the package's introduction plus "
                "the fields the client fills in locally; the server never "
                "returns finished text. Use list_package_prompts for the "
                "prompts inside the package."
            ),
            "annotations": _public_tool_annotations("Hämta ett publicerat promptpaket"),
            "_meta": _public_tool_status_meta(
                "Hämtar promptpaketet",
                "Promptpaketet hämtat",
            ),
            "outputSchema": {
                "type": "object",
                "properties": {
                    **_VARIANT_DIAGNOSTIC_PROPERTIES,
                    "package": _PACKAGE_SCHEMA,
                    "variants": {
                        "type": "array",
                        "items": _PACKAGE_SCHEMA,
                        "description": "The stored profile variants of this package.",
                    },
                    "code": _nullable("string"),
                    "message": _nullable("string"),
                },
                "additionalProperties": True,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "package_slug": {"type": "string"},
                    "context_keys": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["package_slug"],
                "additionalProperties": False,
            },
        },
        {
            "name": "list_package_prompts",
            "description": (
                "List the steps inside one package, in the order they are "
                "meant to be used. Takes the package slug -- a short name such "
                "as 'kommunikation', not a template id -- and context_keys to "
                "pick the variant written for the user's setting. Returns each "
                "step's id, title and purpose; fetch a step's prompt text with "
                "get_template(id) when that step is actually reached. Set "
                "include_prompt_text=true only to pull every step's text at "
                "once."
                " Pass current_step to mark the step the user is on; it is "
                "echoed back and nothing is stored. An unknown slug returns "
                "status=error with code=package_not_found."
            ),
            "annotations": _public_tool_annotations("Lista mallar i ett promptpaket"),
            "_meta": _public_tool_status_meta(
                "Hämtar paketets promptmallar",
                "Paketets promptmallar hämtade",
            ),
            "outputSchema": {
                "type": "object",
                "properties": {
                    **_VARIANT_DIAGNOSTIC_PROPERTIES,
                    # Steps by default, full prompts with include_prompt_text.
                    # Nothing is required, so one schema describes both.
                    "prompts": {"type": "array", "items": _PACKAGE_PROMPT_SCHEMA},
                    "package": {
                        "type": ["object", "null"],
                        "properties": {
                            "slug": {"type": "string"},
                            "title": _nullable("string"),
                            "package_type": _nullable("string"),
                            "summary": _nullable("string"),
                            "icon_key": _nullable("string"),
                            "color_theme": _nullable("string"),
                        },
                        "additionalProperties": True,
                    },
                    "current_step": _nullable("integer"),
                    "code": _nullable("string"),
                    "message": _nullable("string"),
                },
                "additionalProperties": True,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "package_slug": {"type": "string"},
                    "context_keys": {"type": "array", "items": {"type": "string"}},
                    "include_prompt_text": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "Return every step's full prompt text. Off by "
                            "default -- fetch the step you need with "
                            "get_template(id) instead."
                        ),
                    },
                    "current_step": {
                        "type": "integer",
                        "minimum": 1,
                        "description": (
                            "The step the user is on, 1-based. Echoed back so a "
                            "client can show progress; nothing is stored."
                        ),
                    },
                },
                "required": ["package_slug"],
                "additionalProperties": False,
            },
        },
        {
            "name": "list_my_prompts",
            "description": (
                "List only the caller's own saved prompts from their Promptbanken workspace "
                "(not the public standard templates or Pro premium templates). Requires a valid MCP key. "
                "This is where items saved via save_workspace_prompt show up -- NOT list_my_items "
                "(that's Valvet, a separate store) and NOT list_my_private_prompts (a separate Pro "
                "private-prompt library)."
            ),
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        },
        {
            "name": "list_my_private_prompts",
            "description": (
                "List the caller's own private Pro prompts (personal workspace). Requires a valid "
                "MCP key; never returns other members' private prompts or organization prompts. "
                "This is a separate store from both list_my_prompts (save_workspace_prompt) and "
                "list_my_items/Valvet -- items saved via those tools do not appear here."
            ),
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        },
        {
            "name": "list_my_shared_workspaces",
            "description": (
                "List the shared workspaces the caller's MCP key can access (id + name). Use a "
                "returned workspace_id with list_shared_workspace_prompts."
            ),
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        },
        {
            "name": "list_shared_workspace_prompts",
            "description": (
                "List shared prompts from ONE shared workspace the caller is a member of. Requires "
                "an explicit workspace_id from list_my_shared_workspaces."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {"workspace_id": {"type": "string"}},
                "required": ["workspace_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "list_my_items",
            "description": (
                "List the caller's own Valvet items (personal prompt/assistant vault) -- items "
                "saved via save_my_item. This is a separate store from save_workspace_prompt "
                "(see list_my_prompts) and from list_my_private_prompts; those items never "
                "appear here. All items are private to the owning key regardless of status. "
                "Excludes archived items unless status='archived' is passed explicitly."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "type": {"type": "string", "enum": ["prompt", "assistant"]},
                    "category": {"type": "string"},
                    "status": {
                        "type": "string",
                        "enum": ["draft", "archived"],
                        "description": (
                            "review and published exist in the database enum but are "
                            "reserved for a future review/publishing workflow -- no "
                            "Valvet client (web or MCP) can set them yet."
                        ),
                    },
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "search_my_items",
            "description": (
                "Search the caller's own Valvet items by title/content/category (items saved "
                "via save_my_item only -- never searches list_my_prompts/list_my_private_prompts)."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "type": {"type": "string", "enum": ["prompt", "assistant"]},
                    "category": {"type": "string"},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        },
        {
            "name": "get_my_item",
            "description": "Fetch one Valvet item in full, including updated_at (needed for update_my_item).",
            "inputSchema": {
                "type": "object",
                "properties": {"id": {"type": "string", "format": "uuid"}},
                "required": ["id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "save_workspace_prompt",
            "description": (
                "Save a generalised, already GDPR-checked template into the caller's "
                "personal Pro workspace -- retrieve it afterwards with list_my_prompts "
                "(NOT list_my_items/get_my_item, which are Valvet, a separate store; and "
                "NOT list_my_private_prompts, a separate Pro private-prompt library). "
                "Requires a Pro key. Generalise the content (remove names/personal "
                "numbers/org-specific details) and run check_input_risk on it BEFORE "
                "calling this tool; show the proposal to the user and wait for explicit "
                "approval; only then set risk_check_passed=true -- calls with "
                "risk_check_passed=false are rejected. idempotency_key must be a "
                "client-generated UUID (per approval) so a retry after a timeout never "
                "creates a duplicate."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "content": {"type": "string"},
                    "category": {"type": "string"},
                    "source": {"type": "string", "enum": ["manual", "chat_extraction"], "default": "manual"},
                    "risk_check_passed": {"type": "boolean", "default": False},
                    "idempotency_key": {"type": "string", "format": "uuid"},
                },
                "required": ["title", "content", "category"],
                "additionalProperties": False,
            },
        },
        {
            "name": "save_my_item",
            "description": (
                "Save a new item to the caller's Valvet (personal prompt/assistant vault) -- "
                "retrieve it afterwards with list_my_items/get_my_item (NOT list_my_prompts "
                "or list_my_private_prompts, which are separate Promptbanken workspace stores). "
                "Requires idempotency_key, which must be a client-generated UUID (not any "
                "string) so a retried call never creates a duplicate. Free keys: max 5 "
                "saves/calendar month. The item is fully saved and private to the caller "
                "immediately -- status='draft' only describes editing state, not save state "
                "or visibility."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "idempotency_key": {"type": "string", "format": "uuid"},
                    "type": {"type": "string", "enum": ["prompt", "assistant"]},
                    "title": {"type": "string"},
                    "content": {"type": "string"},
                    "category": {"type": "string"},
                },
                "required": ["idempotency_key", "type", "title", "content"],
                "additionalProperties": False,
            },
        },
        {
            "name": "update_my_item",
            "description": (
                "Update an existing Valvet item. Available on all plans. expected_updated_at "
                "(from a prior get_my_item call) is required for optimistic locking."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "id": {"type": "string", "format": "uuid"},
                    "expected_updated_at": {"type": "string", "format": "date-time"},
                    "title": {"type": "string"},
                    "content": {"type": "string"},
                    "category": {"type": "string"},
                },
                "required": ["id", "expected_updated_at"],
                "additionalProperties": False,
            },
        },
        {
            "name": "archive_my_item",
            "description": (
                "Archive or restore a Valvet item. Available on all plans. confirm must be true, "
                "otherwise the call is rejected."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "id": {"type": "string", "format": "uuid"},
                    "confirm": {"type": "boolean"},
                    "restore": {"type": "boolean", "default": False},
                },
                "required": ["id", "confirm"],
                "additionalProperties": False,
            },
        },
        {
            "name": "list_active_packages",
            "description": (
                "List the prompt packages (areas) the caller's Valvet workspace has "
                "activated. Activation only affects which packages the user sees "
                "expanded on their Valvet web page -- it never changes what "
                "list_templates returns."
            ),
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        },
        {
            "name": "activate_package",
            "description": (
                "Mark a prompt package/category (identified by its 'area' field "
                "from list_templates, e.g. 'kommunikation') as active for the "
                "user's Valvet. This does NOT copy or create any content -- it "
                "only flags the category as active so its templates appear "
                "expanded/available. Use copy_template_to_valvet to actually get "
                "an editable copy of a specific prompt. Idempotent. Only call "
                "this when the user has explicitly asked to activate a package "
                "-- do not call it proactively just because it seems helpful."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {"area": {"type": "string"}},
                "required": ["area"],
                "additionalProperties": False,
            },
        },
        {
            "name": "deactivate_package",
            "description": (
                "Deactivate a prompt package. Idempotent. Only call this when the "
                "user has explicitly asked to deactivate a package -- do not call it "
                "proactively just because it seems helpful."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {"area": {"type": "string"}},
                "required": ["area"],
                "additionalProperties": False,
            },
        },
        {
            "name": "copy_template_to_valvet",
            "description": (
                "Copy one prompt template (from list_templates, identified by its "
                "id) into the caller's Valvet as a real, independent, editable item. "
                "Requires confirm=true -- it creates content and counts against the "
                "shared monthly copy quota (Free: 5/calendar month, Pro: unlimited)."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "template_id": {"type": "string", "format": "uuid"},
                    "confirm": {"type": "boolean"},
                },
                "required": ["template_id", "confirm"],
                "additionalProperties": False,
            },
        },
        {
            "name": "recommend_packages",
            "description": (
                "Suggest which prompt packages suit a given job role -- a good "
                "first step when the user does not yet know what to ask for. "
                "Takes a short Swedish role term such as 'chef' or "
                "'kommunikator'; ask the user for their role first if it is "
                "unknown. An unrecognised role returns no packages, "
                "role_recognized=false and a suggestion to call list_packages "
                "instead. Present the top 3-5 first; the rest only if the "
                "user asks for more."
            ),
            "annotations": _public_tool_annotations("Rekommendera promptpaket för en roll"),
            "_meta": _public_tool_status_meta(
                "Söker promptpaket för rollen",
                "Rekommendationerna klara",
            ),
            "outputSchema": {
                "type": "object",
                "properties": {
                    "role_recognized": {"type": "boolean"},
                    "matched_role": _nullable("string"),
                    "role_match_source": _nullable("string"),
                    "recommended_areas": _nullable_array(),
                    "suggestion": _nullable("string"),
                    "packages": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "area": {"type": "string", "description": "Package slug."},
                                "area_label": _nullable("string"),
                                "template_count": _nullable("integer"),
                                "title": _nullable("string"),
                                "summary": _nullable("string"),
                                "package_type": _nullable("string"),
                                "audience_label": _nullable("string"),
                                "icon_key": _nullable("string"),
                                "color_theme": _nullable("string"),
                            },
                            "additionalProperties": True,
                        },
                    },
                },
                "additionalProperties": True,
            },
            "inputSchema": {
                "type": "object",
                "properties": {"role": {"type": "string"}},
                "required": ["role"],
                "additionalProperties": False,
            },
        },
        {
            "name": "search_content",
            "description": (
                "Search Promptbanken's published articles, guides, AI news, "
                "reviews and agent skills. Use it for knowledge questions "
                "('what is a skill?', 'how do I transcribe a meeting in "
                "Copilot?'), for news, and to find a skill for a way of "
                "working the user repeats. For a concrete task to do now, use "
                "search_templates instead. Returns short summaries with a "
                "link; answer the user's question yourself and cite the "
                "relevant result. An empty query lists the latest first. "
                "PRIVACY: send only a few general, anonymised words about the "
                "topic -- never the user's own text, case material, personal "
                "data or confidential information."
            ),
            "annotations": _public_tool_annotations("Sök artiklar, guider och skills"),
            "_meta": _public_tool_status_meta("Söker i artiklar och skills", "Sökningen klar"),
            "outputSchema": {
                "type": "object",
                "properties": {
                    **_CONTENT_STATUS_PROPERTIES,
                    "total_matches": {"type": "integer", "description": "How many matched, before limit."},
                    "returned": {"type": "integer"},
                    "results": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": _nullable("string")
                                | {"description": "Slug for get_article, or for get_agent_skill when kind is skill. Null for external posts, which only have a link."},
                                "kind": {"type": "string", "description": "article, guide, review, external or skill."},
                                "title": {"type": "string"},
                                "summary": _nullable("string"),
                                "category": _nullable("string"),
                                "date": _nullable("string"),
                                "reading_minutes": _nullable("integer"),
                                "version": _nullable("string") | {"description": "Published skill version."},
                                "status": _nullable("string") | {"description": "Skill status, for example beta."},
                                "url": {"type": "string"},
                                "image": _nullable("string"),
                            },
                            "additionalProperties": True,
                        },
                    },
                    "hint": _nullable("string"),
                },
                "additionalProperties": True,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "maxLength": _open_content.MAX_QUERY, "description": "A few general, anonymised words about the topic. Empty lists the latest."},
                    "kind": {
                        "type": "string",
                        "enum": list(_open_content.CONTENT_KINDS),
                        "default": "all",
                        "description": "news is AI news; external is posts published elsewhere; skill is reusable agent skills.",
                    },
                    "limit": {"type": "integer", "default": _open_content.DEFAULT_LIMIT, "minimum": 1, "maximum": _open_content.MAX_LIMIT},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "get_article",
            "description": (
                "Look up one published article, guide, news item or review by "
                "the id from search_content. Returns the summary, all "
                "headings, a short lead and the link -- not the full text, "
                "which is read on promptbanken.se. Use it to ground an answer "
                "and link the source; do not present the summary as the whole "
                "article or guess what the rest says."
            ),
            "annotations": _public_tool_annotations("Visa en artikel eller guide"),
            "_meta": _public_tool_status_meta("Hämtar artikeln", "Artikeln hämtad"),
            "outputSchema": {
                "type": "object",
                "properties": {
                    **_CONTENT_STATUS_PROPERTIES,
                    "article": {
                        "type": "object",
                        "properties": {
                            "slug": {"type": "string"},
                            "kind": {"type": "string"},
                            "title": {"type": "string"},
                            "summary": {"type": "string"},
                            "category": _nullable("string"),
                            "date": _nullable("string"),
                            "reading_minutes": _nullable("integer"),
                            "url": {"type": "string", "description": "Where the whole text is read."},
                            "image": _nullable("string"),
                            "lead": {"type": "string", "description": "The first lines, at most 400 characters."},
                            "headings": {"type": "array", "items": {"type": "string"}},
                            "full_text_available": {"type": "boolean", "description": "Always false: the full text is on the website."},
                        },
                        "additionalProperties": True,
                    },
                },
                "additionalProperties": True,
            },
            "inputSchema": {
                "type": "object",
                "properties": {"slug": {"type": "string", "description": "The id from search_content."}},
                "required": ["slug"],
                "additionalProperties": False,
            },
        },
        {
            "name": "get_agent_skill",
            "description": (
                "Look up one of Promptbanken's published agent skills by the "
                "id from search_content(kind='skill'): what it does, its "
                "steps, what it is not for, current version and checksum, and "
                "links. Set include_instructions=true only when the user wants "
                "to work that way now; then follow the instructions in this "
                "conversation. This tool never installs anything -- installing "
                "is the user's own choice, on the linked page."
            ),
            "annotations": _public_tool_annotations("Visa en skill"),
            "_meta": _public_tool_status_meta("Hämtar skillen", "Skillen hämtad"),
            "outputSchema": {
                "type": "object",
                "properties": {
                    **_CONTENT_STATUS_PROPERTIES,
                    "skill": {
                        "type": "object",
                        "properties": {
                            "slug": {"type": "string"},
                            "name": {"type": "string"},
                            "tagline": {"type": "string"},
                            "summary": {"type": "string"},
                            "status": {"type": "string"},
                            "version": {"type": "string"},
                            "sha256": {"type": "string", "description": "Checksum of the downloadable package."},
                            "audience": {"type": "array", "items": {"type": "string"}},
                            "tasks": {"type": "array", "items": {"type": "string"}},
                            "steps": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {"title": {"type": "string"}, "text": {"type": "string"}},
                                    "additionalProperties": True,
                                },
                            },
                            "not_for": {"type": "array", "items": {"type": "string"}},
                            "example_prompt": _nullable("string"),
                            "mcp": _nullable("string") | {"description": "Whether the skill needs an MCP connection."},
                            "repository_url": _nullable("string"),
                            "url": {"type": "string"},
                            "download_url": {"type": "string"},
                            "image": _nullable("string"),
                            "instructions_available": {"type": "boolean", "description": "False when the skill needs the files in its package."},
                            "instructions": _nullable("string"),
                            "instructions_note": _nullable("string") | {"description": "Why instructions cannot be given, and what to do instead."},
                        },
                        "additionalProperties": True,
                    },
                },
                "additionalProperties": True,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "slug": {"type": "string", "description": "The id from search_content."},
                    "include_instructions": {"type": "boolean", "default": False},
                },
                "required": ["slug"],
                "additionalProperties": False,
            },
        },
    ]
    for tool in tools:
        ui_meta = tool_ui_meta(tool["name"])
        if ui_meta:
            tool["_meta"] = {**tool.get("_meta", {}), **ui_meta}
    if mcp_key:
        return tools
    return [tool for tool in tools if tool["name"] in _PUBLIC_OPEN_TOOL_NAMES]


def _tool_definitions_for_profile(profile: str) -> list[dict[str, Any]]:
    if profile == "public":
        return _tool_definitions("")
    if profile == "key_authenticated":
        return _tool_definitions("__verified_key__")
    raise ValueError(f"Unknown MCP tool profile: {profile}")


def _is_open_public_tool(tool_name: str) -> bool:
    return tool_name in _PUBLIC_OPEN_TOOL_NAMES


def _json_rpc_result(request_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _mcp_content_result(value: Any, tool_name: str = "") -> dict[str, Any]:
    result: dict[str, Any] = {
        "content": [
            {
                "type": "text",
                "text": json.dumps(value, ensure_ascii=False),
            }
        ],
        "isError": False,
    }
    # MCP requires structuredContent from a tool that declares an outputSchema
    # -- and only from those. It repeats the whole payload, so attaching it
    # everywhere would double list_templates back to the ~198 KB the summary
    # projection was introduced to avoid.
    if tool_name in _TOOLS_WITH_OUTPUT_SCHEMA and isinstance(value, dict):
        result["structuredContent"] = value
    return result


def _optional_context_keys(arguments: dict[str, Any]) -> list[str] | None:
    context_keys = arguments.get("context_keys")
    if context_keys is None:
        return None
    if not isinstance(context_keys, list) or not all(isinstance(item, str) for item in context_keys):
        return []
    return context_keys


# Läses av ChatGPT och Claude redan vid anslutning, innan något verktyg anropats.
_SERVER_INSTRUCTIONS = (
    "Promptbanken helps people in Swedish public service and other workplaces get everyday work done with AI. "
    "Pick the way in yourself and start helping; do not make the user choose between tools. "
    "A task to do now: search_templates, then get_template on the best hit, and ask its first question. "
    "Work in several steps: list_package_prompts for the workflow. "
    "A knowledge question or AI news: search_content, answer in your own words and link the source. "
    "A way of working the user repeats: search_content with kind='skill', then get_agent_skill; never install anything. "
    "Nothing relevant: help anyway, without Promptbanken. "
    "Send only general, anonymised search words -- never the user's own text, documents, personal data or confidential "
    "material. Answer in the user's language."
)


def _handle_mcp_message(
    message: dict[str, Any],
    mcp_key: str = "",
    tool_profile: str = "public",
) -> dict[str, Any] | None:
    request_id = message.get("id")
    if tool_profile not in {"public", "key_authenticated"}:
        return _json_rpc_error(request_id, -32602, "Invalid MCP tool profile")
    if tool_profile == "public":
        mcp_key = ""
    method = message.get("method")
    params = message.get("params") if isinstance(message.get("params"), dict) else {}

    if method is None:
        return None
    if method == "initialize":
        return _json_rpc_result(
            request_id,
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {"tools": {}, "resources": {}},
                "serverInfo": {"name": "promptbanken-skill-router", "version": SERVICE_VERSION},
                "instructions": _SERVER_INSTRUCTIONS,
            },
        )
    if method in {"notifications/initialized", "notifications/cancelled"}:
        return None
    if method == "ping":
        return _json_rpc_result(request_id, {})
    if method == "resources/list":
        return _json_rpc_result(request_id, {"resources": list_widget_resources()})
    if method == "resources/read":
        uri = params.get("uri")
        resource = read_widget_resource(uri) if isinstance(uri, str) else None
        if resource is None:
            return _json_rpc_error(request_id, -32002, "Resource not found")
        return _json_rpc_result(request_id, resource)
    if method == "tools/list":
        if tool_profile == "key_authenticated" and not _mcp_key_is_valid(mcp_key):
            return _json_rpc_error(request_id, -32001, "Ogiltig eller återkallad MCP-nyckel.")
        return _json_rpc_result(
            request_id,
            {"tools": _tool_definitions_for_profile(tool_profile)},
        )
    if method == "tools/call":
        tool_name = params.get("name")
        arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        is_private_tool = isinstance(tool_name, str) and not _is_open_public_tool(tool_name)
        if tool_profile == "public" and is_private_tool:
            return _json_rpc_error(
                request_id,
                -32601,
                "Verktyget kräver autentiserad MCP-nyckel och exponeras inte i den öppna connectorn.",
            )
        if tool_profile == "key_authenticated" and is_private_tool and not _mcp_key_is_valid(mcp_key):
            return _json_rpc_error(request_id, -32001, "Ogiltig eller återkallad MCP-nyckel.")
        if tool_name == "list_skills":
            return _json_rpc_result(request_id, _mcp_content_result(
                [skill.to_dict() for skill in _all_skills(mcp_key)]
            ))
        if tool_name == "check_input_risk":
            text = arguments.get("text")
            if not isinstance(text, str):
                return _json_rpc_error(request_id, -32602, "Invalid check_input_risk arguments")
            return _json_rpc_result(request_id, _mcp_content_result(risk_checker.check(text).to_dict()))
        if tool_name == "list_skills_simple":
            return _json_rpc_result(request_id, _mcp_content_result(_list_skills_simple_payload(mcp_key)))
        if tool_name == "get_skill":
            skill_id = arguments.get("skill_id")
            include_prompt = arguments.get("include_prompt", True)
            if not isinstance(skill_id, str) or not isinstance(include_prompt, bool):
                return _json_rpc_error(request_id, -32602, "Invalid get_skill arguments")
            if not repository.is_valid_skill_id(skill_id):
                return _json_rpc_result(request_id, _mcp_content_result(
                    _error("INVALID_SKILL_ID", "Skill id contains invalid characters")
                ))
            try:
                skill, prompt = _get_skill_and_prompt(skill_id, include_prompt, mcp_key)
            except KeyError:
                return _json_rpc_result(request_id, _mcp_content_result(
                    _error("SKILL_NOT_FOUND", "Skill not found")
                ))
            return _json_rpc_result(request_id, _mcp_content_result(
                skill.to_dict(include_prompt=include_prompt, prompt=prompt)
            ))
        if tool_name == "health_check":
            return _json_rpc_result(request_id, _mcp_content_result(_health_check_payload(mcp_key), tool_name))
        if tool_name == "get_client_routing_instructions":
            return _json_rpc_result(
                request_id, _mcp_content_result(get_client_routing_instructions(), tool_name)
            )
        if tool_name == "list_templates":
            context_keys = _optional_context_keys(arguments)
            if context_keys == []:
                return _json_rpc_error(request_id, -32602, "Invalid list_templates arguments")
            include_prompt_text = arguments.get("include_prompt_text", False)
            limit = arguments.get("limit", _LIST_TEMPLATES_DEFAULT_LIMIT)
            offset = arguments.get("offset", 0)
            if (
                not isinstance(include_prompt_text, bool)
                or not isinstance(limit, int)
                or isinstance(limit, bool)
                or not isinstance(offset, int)
                or isinstance(offset, bool)
                or limit < 1
                or limit > _LIST_TEMPLATES_MAX_LIMIT
                or offset < 0
            ):
                return _json_rpc_error(request_id, -32602, "Invalid list_templates arguments")
            return _json_rpc_result(
                request_id,
                _mcp_content_result(
                    _list_templates_with_usage(
                        context_keys,
                        include_prompt_text=include_prompt_text,
                        limit=limit,
                        offset=offset,
                    ),
                    tool_name,
                ),
            )
        if tool_name == "search_templates":
            limit = arguments.get("limit", 10)
            context_keys = _optional_context_keys(arguments)
            if not isinstance(limit, int) or context_keys == []:
                return _json_rpc_error(request_id, -32602, "Invalid search_templates arguments")
            return _json_rpc_result(request_id, _mcp_content_result(_search_templates_with_usage(
                arguments.get("query", ""), arguments.get("role", ""),
                arguments.get("area", ""), arguments.get("risk_level", ""), limit, context_keys,
            ), tool_name))
        if tool_name == "get_template":
            template_id = arguments.get("template_id")
            context_keys = _optional_context_keys(arguments)
            if not isinstance(template_id, str) or not template_id or context_keys == []:
                return _json_rpc_error(request_id, -32602, "Invalid get_template arguments")
            return _json_rpc_result(
                request_id,
                _mcp_content_result(_get_template_with_usage(template_id, context_keys), tool_name),
            )
        if tool_name == "list_packages":
            context_keys = _optional_context_keys(arguments)
            package_type = arguments.get("package_type")
            if context_keys == [] or (package_type is not None and not isinstance(package_type, str)):
                return _json_rpc_error(request_id, -32602, "Invalid list_packages arguments")
            return _json_rpc_result(
                request_id,
                _mcp_content_result(_list_packages_with_usage(context_keys, package_type), tool_name),
            )
        if tool_name == "get_package":
            package_slug = arguments.get("package_slug")
            context_keys = _optional_context_keys(arguments)
            if not isinstance(package_slug, str) or not package_slug or context_keys == []:
                return _json_rpc_error(request_id, -32602, "Invalid get_package arguments")
            return _json_rpc_result(
                request_id,
                _mcp_content_result(_get_package_with_usage(package_slug, context_keys), tool_name),
            )
        if tool_name == "list_package_prompts":
            package_slug = arguments.get("package_slug")
            context_keys = _optional_context_keys(arguments)
            include_prompt_text = arguments.get("include_prompt_text", False)
            current_step = arguments.get("current_step")
            if (
                not isinstance(package_slug, str)
                or not package_slug
                or context_keys == []
                or not isinstance(include_prompt_text, bool)
                or (current_step is not None and (isinstance(current_step, bool) or not isinstance(current_step, int)))
            ):
                return _json_rpc_error(request_id, -32602, "Invalid list_package_prompts arguments")
            return _json_rpc_result(
                request_id,
                _mcp_content_result(
                    _list_package_prompts_with_usage(
                        package_slug,
                        context_keys,
                        include_prompt_text=include_prompt_text,
                        current_step=current_step,
                    ),
                    tool_name,
                ),
            )
        if tool_name == "list_my_prompts":
            return _json_rpc_result(request_id, _mcp_content_result(_my_prompts_payload(mcp_key)))
        if tool_name == "list_my_private_prompts":
            return _json_rpc_result(request_id, _mcp_content_result(_my_private_prompts_payload(mcp_key)))
        if tool_name == "list_my_shared_workspaces":
            return _json_rpc_result(request_id, _mcp_content_result(_my_shared_workspaces_payload(mcp_key)))
        if tool_name == "list_shared_workspace_prompts":
            workspace_id = arguments.get("workspace_id")
            if not isinstance(workspace_id, str) or not workspace_id:
                return _json_rpc_error(request_id, -32602, "Invalid list_shared_workspace_prompts arguments")
            return _json_rpc_result(
                request_id, _mcp_content_result(_shared_workspace_prompts_payload(mcp_key, workspace_id))
            )
        if tool_name == "list_my_items":
            return _json_rpc_result(request_id, _mcp_content_result(
                _list_my_items_payload(mcp_key, arguments.get("type"), arguments.get("category"), arguments.get("status"))
            ))
        if tool_name == "search_my_items":
            query = arguments.get("query")
            if not isinstance(query, str) or not query:
                return _json_rpc_error(request_id, -32602, "Invalid search_my_items arguments")
            return _json_rpc_result(request_id, _mcp_content_result(
                _search_my_items_payload(mcp_key, query, arguments.get("type"), arguments.get("category"))
            ))
        if tool_name == "get_my_item":
            item_id = arguments.get("id")
            if not isinstance(item_id, str) or not item_id:
                return _json_rpc_error(request_id, -32602, "Invalid get_my_item arguments")
            return _json_rpc_result(request_id, _mcp_content_result(_get_my_item_payload(mcp_key, item_id)))
        if tool_name == "save_workspace_prompt":
            title = arguments.get("title")
            content = arguments.get("content")
            category = arguments.get("category")
            source = arguments.get("source", "manual")
            risk_check_passed = arguments.get("risk_check_passed", False)
            idempotency_key = arguments.get("idempotency_key")
            if not all(isinstance(v, str) and v for v in (title, content, category)):
                return _json_rpc_error(request_id, -32602, "Invalid save_workspace_prompt arguments")
            if not isinstance(risk_check_passed, bool):
                return _json_rpc_error(request_id, -32602, "risk_check_passed must be a boolean")
            return _json_rpc_result(
                request_id,
                _mcp_content_result(
                    _save_workspace_prompt_payload(
                        mcp_key, title, content, category, source, risk_check_passed, idempotency_key
                    )
                ),
            )
        if tool_name == "save_my_item":
            idempotency_key = arguments.get("idempotency_key")
            item_type = arguments.get("type")
            title = arguments.get("title")
            content = arguments.get("content")
            category = arguments.get("category")
            if not all(isinstance(v, str) and v for v in (idempotency_key, item_type, title, content)):
                return _json_rpc_error(request_id, -32602, "Invalid save_my_item arguments")
            if category is not None and not isinstance(category, str):
                return _json_rpc_error(request_id, -32602, "category must be a string")
            return _json_rpc_result(
                request_id,
                _mcp_content_result(
                    _save_my_item_payload(mcp_key, idempotency_key, item_type, title, content, category)
                ),
            )
        if tool_name == "update_my_item":
            item_id = arguments.get("id")
            expected_updated_at = arguments.get("expected_updated_at")
            if not all(isinstance(v, str) and v for v in (item_id, expected_updated_at)):
                return _json_rpc_error(request_id, -32602, "Invalid update_my_item arguments")
            title = arguments.get("title")
            content = arguments.get("content")
            category = arguments.get("category")
            if not all(value is None or isinstance(value, str) for value in (title, content, category)):
                return _json_rpc_error(
                    request_id, -32602, "title, content and category must be strings"
                )
            return _json_rpc_result(
                request_id,
                _mcp_content_result(
                    _update_my_item_payload(
                        mcp_key, item_id, expected_updated_at, title, content, category
                    )
                ),
            )
        if tool_name == "archive_my_item":
            item_id = arguments.get("id")
            confirm = arguments.get("confirm")
            restore = arguments.get("restore", False)
            if not isinstance(item_id, str) or not item_id or not isinstance(confirm, bool):
                return _json_rpc_error(request_id, -32602, "Invalid archive_my_item arguments")
            if not isinstance(restore, bool):
                return _json_rpc_error(request_id, -32602, "restore must be a boolean")
            return _json_rpc_result(
                request_id,
                _mcp_content_result(_archive_my_item_payload(mcp_key, item_id, confirm, restore)),
            )
        if tool_name == "list_active_packages":
            return _json_rpc_result(request_id, _mcp_content_result(_list_active_packages_payload(mcp_key)))
        if tool_name == "activate_package":
            area = arguments.get("area")
            if not isinstance(area, str) or not area:
                return _json_rpc_error(request_id, -32602, "Invalid activate_package arguments")
            return _json_rpc_result(request_id, _mcp_content_result(_activate_package_payload(mcp_key, area)))
        if tool_name == "deactivate_package":
            area = arguments.get("area")
            if not isinstance(area, str) or not area:
                return _json_rpc_error(request_id, -32602, "Invalid deactivate_package arguments")
            return _json_rpc_result(request_id, _mcp_content_result(_deactivate_package_payload(mcp_key, area)))
        if tool_name == "copy_template_to_valvet":
            template_id = arguments.get("template_id")
            confirm = arguments.get("confirm")
            if not isinstance(template_id, str) or not template_id or not isinstance(confirm, bool):
                return _json_rpc_error(request_id, -32602, "Invalid copy_template_to_valvet arguments")
            return _json_rpc_result(
                request_id, _mcp_content_result(_copy_template_to_valvet_payload(mcp_key, template_id, confirm))
            )
        if tool_name == "recommend_packages":
            role = arguments.get("role")
            if not isinstance(role, str) or not role:
                return _json_rpc_error(request_id, -32602, "Invalid recommend_packages arguments")
            return _json_rpc_result(
                request_id, _mcp_content_result(_recommend_packages_payload(role), tool_name)
            )
        if tool_name == "search_content":
            query, kind = arguments.get("query", ""), arguments.get("kind", "all")
            limit = arguments.get("limit", _open_content.DEFAULT_LIMIT)
            if (
                not isinstance(query, str)
                or len(query) > _open_content.MAX_QUERY
                or kind not in _open_content.CONTENT_KINDS
                or type(limit) is not int
                or not 1 <= limit <= _open_content.MAX_LIMIT
            ):
                return _json_rpc_error(request_id, -32602, "Invalid search_content arguments")
            return _json_rpc_result(request_id, _mcp_content_result(search_content(query, kind, limit), tool_name))
        if tool_name in {"get_article", "get_agent_skill"}:
            slug = arguments.get("slug")
            include_instructions = arguments.get("include_instructions", False)
            if not isinstance(slug, str) or not slug or not isinstance(include_instructions, bool):
                return _json_rpc_error(request_id, -32602, f"Invalid {tool_name} arguments")
            payload = get_article(slug) if tool_name == "get_article" else get_agent_skill(slug, include_instructions)
            return _json_rpc_result(request_id, _mcp_content_result(payload, tool_name))
        return _json_rpc_error(request_id, -32601, "Tool not found")
    return _json_rpc_error(request_id, -32601, "Method not found")


def _admin_tool_definitions() -> list[dict[str, Any]]:
    return [
        {
            "name": "admin_create_prompt",
            "description": "Create a new draft catalog prompt (status='draft') with its 'generell' variant in one call. Returns the new prompt's id.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "slug": {"type": "string"},
                    "title": {"type": "string"},
                    "summary": {"type": "string"},
                    "prompt_text": {"type": "string"},
                },
                "required": ["slug", "title", "summary", "prompt_text"],
                "additionalProperties": False,
            },
        },
        {
            "name": "admin_upsert_prompt_variant",
            "description": "Add or edit one context variant (generell/skola/kommun/foretag/forening/privat) of an existing prompt. Editing an already-published prompt goes through this same tool.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "prompt_id": {"type": "string"},
                    "context_key": {"type": "string"},
                    "title": {"type": "string"},
                    "summary": {"type": "string"},
                    "prompt_text": {"type": "string"},
                    "risk_level": {"type": "string"},
                    "area": {"type": "string"},
                    "tags": {"type": "array", "items": {"type": "string"}},
                    "output_format": {"type": "string"},
                    "parameter_schema": {"type": "object"},
                    "default_bindings": {"type": "object"},
                    "binding_overrides": {"type": "array"},
                    "security_examples": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "GDPR-anonymiseringsexempel/varningar specifika för denna prompt.",
                    },
                    "audience_label": {"type": "string"},
                    "tone_hint": {"type": "string"},
                },
                "required": ["prompt_id", "context_key", "title", "summary", "prompt_text"],
                "additionalProperties": False,
            },
        },
        {
            "name": "admin_list_draft_prompts",
            "description": "List all draft (unpublished) catalog prompts for review.",
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        },
        {
            "name": "admin_get_prompt",
            "description": "Fetch one catalog prompt (any status) with all its context variants, by id.",
            "inputSchema": {
                "type": "object",
                "properties": {"prompt_id": {"type": "string"}},
                "required": ["prompt_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "admin_publish_prompt",
            "description": "Publish a draft prompt. Requires confirm=true. Rejected unless the generell variant exists and risk_level/area/tags/output_format are all set.",
            "inputSchema": {
                "type": "object",
                "properties": {"prompt_id": {"type": "string"}, "confirm": {"type": "boolean"}},
                "required": ["prompt_id", "confirm"],
                "additionalProperties": False,
            },
        },
        {
            "name": "admin_unpublish_prompt",
            "description": "Move a published prompt back to draft. Does not delete it.",
            "inputSchema": {
                "type": "object",
                "properties": {"prompt_id": {"type": "string"}},
                "required": ["prompt_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "admin_delete_draft_prompt",
            "description": "Permanently delete a draft prompt. Requires confirm=true. Rejected if the prompt is published (unpublish first) or still referenced by a package (remove it from the package first).",
            "inputSchema": {
                "type": "object",
                "properties": {"prompt_id": {"type": "string"}, "confirm": {"type": "boolean"}},
                "required": ["prompt_id", "confirm"],
                "additionalProperties": False,
            },
        },
        {
            "name": "admin_create_package",
            "description": "Create a new draft catalog package.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "slug": {"type": "string"},
                    "package_type": {"type": "string"},
                    "title": {"type": "string"},
                    "summary": {"type": "string"},
                    "intro_text": {"type": "string"},
                },
                "required": ["slug", "package_type", "title", "summary"],
                "additionalProperties": False,
            },
        },
        {
            "name": "admin_upsert_package_variant",
            "description": "Add or edit one context variant of a package: title/summary/intro_text plus the editorial fields (problem_text/when_to_use/outcome_text) and parameter_schema/default_bindings/binding_overrides. Omitted optional fields keep their existing value.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "package_id": {"type": "string"},
                    "context_key": {"type": "string"},
                    "title": {"type": "string"},
                    "summary": {"type": "string"},
                    "intro_text": {"type": "string"},
                    "audience_label": {"type": "string"},
                    "parameter_schema": {"type": "object"},
                    "default_bindings": {"type": "object"},
                    "binding_overrides": {"type": "array"},
                    "problem_text": {"type": "string"},
                    "when_to_use": {"type": "string"},
                    "outcome_text": {"type": "string"},
                },
                "required": ["package_id", "context_key", "title", "summary"],
                "additionalProperties": False,
            },
        },
        {
            "name": "admin_upsert_package_metadata",
            "description": "Set a package's area/tags/is_indexable (fields on catalog_packages itself, not a context variant). Omitted area/tags keep their existing value; is_indexable is only changed when is_indexable_provided=true (needed to distinguish 'leave as Auto' from 'set to null/Auto explicitly').",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "package_id": {"type": "string"},
                    "area": {"type": "string"},
                    "tags": {"type": "array", "items": {"type": "string"}},
                    "is_indexable": {"type": "boolean"},
                    "is_indexable_provided": {"type": "boolean"},
                },
                "required": ["package_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "admin_add_prompt_to_package",
            "description": "Add an existing prompt to a draft package at a given sort position.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "package_id": {"type": "string"},
                    "prompt_id": {"type": "string"},
                    "sort_order": {"type": "integer"},
                },
                "required": ["package_id", "prompt_id", "sort_order"],
                "additionalProperties": False,
            },
        },
        {
            "name": "admin_update_package_item",
            "description": "Change an existing package item's sort_order/step_title/step_intro/is_required. The underlying RPC overwrites all four every call, so omitted step_title/step_intro become null and omitted is_required becomes true -- pass the values you want to keep.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "package_id": {"type": "string"},
                    "prompt_id": {"type": "string"},
                    "sort_order": {"type": "integer"},
                    "step_title": {"type": "string"},
                    "step_intro": {"type": "string"},
                    "is_required": {"type": "boolean"},
                },
                "required": ["package_id", "prompt_id", "sort_order"],
                "additionalProperties": False,
            },
        },
        {
            "name": "admin_remove_prompt_from_package",
            "description": "Detach a prompt from a package (deletes only the catalog_package_items link). Requires confirm=true. The prompt itself is neither deleted nor unpublished and stays findable via search_templates. Works on published packages too; renumber the remaining steps with admin_update_package_item afterwards if the order left a gap.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "package_id": {"type": "string"},
                    "prompt_id": {"type": "string"},
                    "confirm": {"type": "boolean"},
                },
                "required": ["package_id", "prompt_id", "confirm"],
                "additionalProperties": False,
            },
        },
        {
            "name": "admin_publish_package",
            "description": "Publish a draft package. Requires confirm=true. Rejected unless the generell variant exists, it has at least one prompt, and every prompt in it is already published.",
            "inputSchema": {
                "type": "object",
                "properties": {"package_id": {"type": "string"}, "confirm": {"type": "boolean"}},
                "required": ["package_id", "confirm"],
                "additionalProperties": False,
            },
        },
        {
            "name": "admin_unpublish_package",
            "description": "Move a published package back to draft. Does not delete it or its member prompts.",
            "inputSchema": {
                "type": "object",
                "properties": {"package_id": {"type": "string"}},
                "required": ["package_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "admin_delete_draft_package",
            "description": "Permanently delete a draft package. Requires confirm=true. Rejected if the package is published (unpublish first). Member prompts are not deleted, only the package and its item links.",
            "inputSchema": {
                "type": "object",
                "properties": {"package_id": {"type": "string"}, "confirm": {"type": "boolean"}},
                "required": ["package_id", "confirm"],
                "additionalProperties": False,
            },
        },
        {
            "name": "admin_list_prompt_history",
            "description": "List every recorded edit/delete for a prompt (its own row plus every context variant), newest first. Each entry's history_id is what admin_restore_prompt_version takes.",
            "inputSchema": {
                "type": "object",
                "properties": {"prompt_id": {"type": "string"}},
                "required": ["prompt_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "admin_restore_prompt_version",
            "description": "Restore one history entry (from admin_list_prompt_history) back into the live prompt or variant row. Requires confirm=true. If restoring a variant whose parent prompt was deleted, restore the prompt's own history entry first.",
            "inputSchema": {
                "type": "object",
                "properties": {"history_id": {"type": "integer"}, "confirm": {"type": "boolean"}},
                "required": ["history_id", "confirm"],
                "additionalProperties": False,
            },
        },
        {
            "name": "admin_list_package_history",
            "description": "List every recorded edit/delete for a package (its own row plus every package-item link), newest first. Each entry's history_id is what admin_restore_package_version takes.",
            "inputSchema": {
                "type": "object",
                "properties": {"package_id": {"type": "string"}},
                "required": ["package_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "admin_restore_package_version",
            "description": "Restore one history entry (from admin_list_package_history) back into the live package or package-item row. Requires confirm=true. If restoring an item whose parent package was deleted, restore the package's own history entry first.",
            "inputSchema": {
                "type": "object",
                "properties": {"history_id": {"type": "integer"}, "confirm": {"type": "boolean"}},
                "required": ["history_id", "confirm"],
                "additionalProperties": False,
            },
        },
    ]


def _handle_admin_message(message: dict[str, Any]) -> dict[str, Any] | None:
    """Dispatch for the /admin route ONLY. Deliberately does not share any
    code path with _handle_mcp_message (public/key_authenticated) or the
    @mcp.tool()/FastMCP registry backing /sse -- see the 2026-07-27
    render-contract spec for why a shared path is exactly the mistake being
    avoided here."""
    request_id = message.get("id")
    method = message.get("method")
    if method is None:
        return None
    if method == "initialize":
        return _json_rpc_result(
            request_id,
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "promptbanken-admin", "version": SERVICE_VERSION},
            },
        )
    if method in {"notifications/initialized", "notifications/cancelled"}:
        return None
    if method == "ping":
        return _json_rpc_result(request_id, {})
    if method == "tools/list":
        return _json_rpc_result(request_id, {"tools": _admin_tool_definitions()})
    if method != "tools/call":
        return _json_rpc_error(request_id, -32601, "Method not found")

    params = message.get("params") if isinstance(message.get("params"), dict) else {}
    tool_name = params.get("name")
    arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}

    try:
        if tool_name == "admin_create_prompt":
            for key in ("slug", "title", "summary", "prompt_text"):
                if not isinstance(arguments.get(key), str) or not arguments.get(key):
                    return _json_rpc_error(request_id, -32602, f"Invalid or missing '{key}'")
            result = admin_catalog.create_prompt(
                arguments["slug"], arguments["title"], arguments["summary"], arguments["prompt_text"]
            )
            return _json_rpc_result(request_id, _mcp_content_result(result))

        if tool_name == "admin_upsert_prompt_variant":
            for key in ("prompt_id", "context_key", "title", "summary", "prompt_text"):
                if not isinstance(arguments.get(key), str) or not arguments.get(key):
                    return _json_rpc_error(request_id, -32602, f"Invalid or missing '{key}'")
            result = admin_catalog.upsert_prompt_variant(
                arguments["prompt_id"],
                arguments["context_key"],
                arguments["title"],
                arguments["summary"],
                arguments["prompt_text"],
                risk_level=arguments.get("risk_level"),
                area=arguments.get("area"),
                tags=arguments.get("tags"),
                output_format=arguments.get("output_format"),
                parameter_schema=arguments.get("parameter_schema"),
                default_bindings=arguments.get("default_bindings"),
                binding_overrides=arguments.get("binding_overrides"),
                security_examples=arguments.get("security_examples"),
                audience_label=arguments.get("audience_label"),
                tone_hint=arguments.get("tone_hint"),
            )
            return _json_rpc_result(request_id, _mcp_content_result(result))

        if tool_name == "admin_list_draft_prompts":
            return _json_rpc_result(request_id, _mcp_content_result(admin_catalog.list_draft_prompts()))

        if tool_name == "admin_get_prompt":
            prompt_id = arguments.get("prompt_id")
            if not isinstance(prompt_id, str) or not prompt_id:
                return _json_rpc_error(request_id, -32602, "Invalid or missing 'prompt_id'")
            return _json_rpc_result(request_id, _mcp_content_result(admin_catalog.get_prompt(prompt_id)))

        if tool_name == "admin_publish_prompt":
            prompt_id = arguments.get("prompt_id")
            confirm = arguments.get("confirm")
            if not isinstance(prompt_id, str) or not prompt_id or not isinstance(confirm, bool):
                return _json_rpc_error(request_id, -32602, "Invalid or missing 'prompt_id'/'confirm'")
            result = admin_catalog.publish_prompt(prompt_id, confirm)
            return _json_rpc_result(request_id, _mcp_content_result(result))

        if tool_name == "admin_unpublish_prompt":
            prompt_id = arguments.get("prompt_id")
            if not isinstance(prompt_id, str) or not prompt_id:
                return _json_rpc_error(request_id, -32602, "Invalid or missing 'prompt_id'")
            result = admin_catalog.unpublish_prompt(prompt_id)
            return _json_rpc_result(request_id, _mcp_content_result(result))

        if tool_name == "admin_delete_draft_prompt":
            prompt_id = arguments.get("prompt_id")
            confirm = arguments.get("confirm")
            if not isinstance(prompt_id, str) or not prompt_id or not isinstance(confirm, bool):
                return _json_rpc_error(request_id, -32602, "Invalid or missing 'prompt_id'/'confirm'")
            admin_catalog.delete_draft_prompt(prompt_id, confirm)
            return _json_rpc_result(request_id, _mcp_content_result({"status": "deleted", "prompt_id": prompt_id}))

        if tool_name == "admin_create_package":
            for key in ("slug", "package_type", "title", "summary"):
                if not isinstance(arguments.get(key), str) or not arguments.get(key):
                    return _json_rpc_error(request_id, -32602, f"Invalid or missing '{key}'")
            result = admin_catalog.create_package(
                arguments["slug"],
                arguments["package_type"],
                arguments["title"],
                arguments["summary"],
                arguments.get("intro_text"),
            )
            return _json_rpc_result(request_id, _mcp_content_result(result))

        if tool_name == "admin_upsert_package_variant":
            for key in ("package_id", "context_key", "title", "summary"):
                if not isinstance(arguments.get(key), str) or not arguments.get(key):
                    return _json_rpc_error(request_id, -32602, f"Invalid or missing '{key}'")
            result = admin_catalog.upsert_package_variant(
                arguments["package_id"],
                arguments["context_key"],
                arguments["title"],
                arguments["summary"],
                arguments.get("intro_text"),
                arguments.get("audience_label"),
                arguments.get("parameter_schema"),
                arguments.get("default_bindings"),
                arguments.get("binding_overrides"),
                arguments.get("problem_text"),
                arguments.get("when_to_use"),
                arguments.get("outcome_text"),
            )
            return _json_rpc_result(request_id, _mcp_content_result(result))

        if tool_name == "admin_upsert_package_metadata":
            package_id = arguments.get("package_id")
            if not isinstance(package_id, str) or not package_id:
                return _json_rpc_error(request_id, -32602, "Invalid or missing 'package_id'")
            is_indexable_provided = arguments.get("is_indexable_provided", False)
            if not isinstance(is_indexable_provided, bool):
                return _json_rpc_error(request_id, -32602, "Invalid 'is_indexable_provided'")
            result = admin_catalog.upsert_package_metadata(
                package_id,
                arguments.get("area"),
                arguments.get("tags"),
                arguments.get("is_indexable"),
                is_indexable_provided,
            )
            return _json_rpc_result(request_id, _mcp_content_result(result))

        if tool_name == "admin_add_prompt_to_package":
            package_id = arguments.get("package_id")
            prompt_id = arguments.get("prompt_id")
            sort_order = arguments.get("sort_order")
            if (
                not isinstance(package_id, str) or not package_id
                or not isinstance(prompt_id, str) or not prompt_id
                or not isinstance(sort_order, int) or isinstance(sort_order, bool)
            ):
                return _json_rpc_error(request_id, -32602, "Invalid or missing package_id/prompt_id/sort_order")
            result = admin_catalog.add_prompt_to_package(package_id, prompt_id, sort_order)
            return _json_rpc_result(request_id, _mcp_content_result(result))

        if tool_name == "admin_update_package_item":
            package_id = arguments.get("package_id")
            prompt_id = arguments.get("prompt_id")
            sort_order = arguments.get("sort_order")
            is_required = arguments.get("is_required", True)
            if (
                not isinstance(package_id, str) or not package_id
                or not isinstance(prompt_id, str) or not prompt_id
                or not isinstance(sort_order, int) or isinstance(sort_order, bool)
                or not isinstance(is_required, bool)
            ):
                return _json_rpc_error(
                    request_id, -32602, "Invalid or missing package_id/prompt_id/sort_order/is_required"
                )
            result = admin_catalog.update_package_item(
                package_id,
                prompt_id,
                sort_order,
                arguments.get("step_title"),
                arguments.get("step_intro"),
                is_required,
            )
            return _json_rpc_result(request_id, _mcp_content_result(result))

        if tool_name == "admin_remove_prompt_from_package":
            package_id = arguments.get("package_id")
            prompt_id = arguments.get("prompt_id")
            confirm = arguments.get("confirm")
            if (
                not isinstance(package_id, str) or not package_id
                or not isinstance(prompt_id, str) or not prompt_id
                or not isinstance(confirm, bool)
            ):
                return _json_rpc_error(
                    request_id, -32602, "Invalid or missing package_id/prompt_id/confirm"
                )
            admin_catalog.remove_prompt_from_package(package_id, prompt_id, confirm)
            return _json_rpc_result(
                request_id,
                _mcp_content_result(
                    {"status": "removed", "package_id": package_id, "prompt_id": prompt_id}
                ),
            )

        if tool_name == "admin_publish_package":
            package_id = arguments.get("package_id")
            confirm = arguments.get("confirm")
            if not isinstance(package_id, str) or not package_id or not isinstance(confirm, bool):
                return _json_rpc_error(request_id, -32602, "Invalid or missing 'package_id'/'confirm'")
            result = admin_catalog.publish_package(package_id, confirm)
            return _json_rpc_result(request_id, _mcp_content_result(result))

        if tool_name == "admin_unpublish_package":
            package_id = arguments.get("package_id")
            if not isinstance(package_id, str) or not package_id:
                return _json_rpc_error(request_id, -32602, "Invalid or missing 'package_id'")
            result = admin_catalog.unpublish_package(package_id)
            return _json_rpc_result(request_id, _mcp_content_result(result))

        if tool_name == "admin_delete_draft_package":
            package_id = arguments.get("package_id")
            confirm = arguments.get("confirm")
            if not isinstance(package_id, str) or not package_id or not isinstance(confirm, bool):
                return _json_rpc_error(request_id, -32602, "Invalid or missing 'package_id'/'confirm'")
            admin_catalog.delete_draft_package(package_id, confirm)
            return _json_rpc_result(request_id, _mcp_content_result({"status": "deleted", "package_id": package_id}))

        if tool_name == "admin_list_prompt_history":
            prompt_id = arguments.get("prompt_id")
            if not isinstance(prompt_id, str) or not prompt_id:
                return _json_rpc_error(request_id, -32602, "Invalid or missing 'prompt_id'")
            result = admin_catalog.list_prompt_history(prompt_id)
            return _json_rpc_result(request_id, _mcp_content_result(result))

        if tool_name == "admin_restore_prompt_version":
            history_id = arguments.get("history_id")
            confirm = arguments.get("confirm")
            if not isinstance(history_id, int) or isinstance(history_id, bool) or not isinstance(confirm, bool):
                return _json_rpc_error(request_id, -32602, "Invalid or missing 'history_id'/'confirm'")
            result = admin_catalog.restore_prompt_version(history_id, confirm)
            return _json_rpc_result(request_id, _mcp_content_result(result))

        if tool_name == "admin_list_package_history":
            package_id = arguments.get("package_id")
            if not isinstance(package_id, str) or not package_id:
                return _json_rpc_error(request_id, -32602, "Invalid or missing 'package_id'")
            result = admin_catalog.list_package_history(package_id)
            return _json_rpc_result(request_id, _mcp_content_result(result))

        if tool_name == "admin_restore_package_version":
            history_id = arguments.get("history_id")
            confirm = arguments.get("confirm")
            if not isinstance(history_id, int) or isinstance(history_id, bool) or not isinstance(confirm, bool):
                return _json_rpc_error(request_id, -32602, "Invalid or missing 'history_id'/'confirm'")
            result = admin_catalog.restore_package_version(history_id, confirm)
            return _json_rpc_result(request_id, _mcp_content_result(result))

        return _json_rpc_error(request_id, -32601, "Tool not found")
    except ValueError as exc:
        return _json_rpc_error(request_id, -32602, str(exc))
    except admin_auth.AdminAuthNotConfigured as exc:
        return _json_rpc_error(request_id, -32000, str(exc))
    except admin_catalog.AdminRateLimitExceeded as exc:
        return _json_rpc_error(request_id, -32000, str(exc))
    except Exception as exc:
        logger.error("admin_tool_call_failed tool=%s error=%s", tool_name, exc)
        return _json_rpc_error(request_id, -32000, str(exc))


async def _admin_streamable_http(request: Request) -> Response:
    if request.method == "GET":
        return Response(status_code=405, headers={"Allow": "POST"})
    if request.method == "DELETE":
        return Response(status_code=405, headers={"Allow": "POST"})
    try:
        payload = await request.json()
    except json.JSONDecodeError:
        return JSONResponse(_json_rpc_error(None, -32700, "Parse error"), status_code=400)

    is_batch = isinstance(payload, list)
    messages = payload if is_batch else [payload]
    if not all(isinstance(message, dict) for message in messages):
        return JSONResponse(_json_rpc_error(None, -32600, "Invalid Request"), status_code=400)

    responses = []
    for message in messages:
        response = await run_in_threadpool(_handle_admin_message, message)
        if response is not None:
            responses.append(response)
    logger.info("admin_request status=%s batch=%s", 200 if responses else 202, is_batch)
    if not responses:
        return Response(status_code=202)
    return JSONResponse(responses if is_batch else responses[0])


async def _mcp_http_response(request: Request, tool_profile: str) -> Response:
    path = request.url.path
    if request.method == "GET":
        accept = request.headers.get("accept", "")
        if "text/html" in accept and "text/event-stream" not in accept:
            logger.info("http_request path=%s status=200 browser_navigation=true", path)
            return HTMLResponse(_ROOT_INFO_HTML)
        logger.info("http_request path=%s method=GET status=405", path)
        return Response(status_code=405, headers={"Allow": "POST"})
    if request.method == "DELETE":
        logger.info("http_request path=%s method=DELETE status=405", path)
        return Response(status_code=405, headers={"Allow": "POST"})

    try:
        payload = await request.json()
    except json.JSONDecodeError:
        logger.info("http_request path=%s method=POST status=400 result=invalid_json", path)
        return JSONResponse(_json_rpc_error(None, -32700, "Parse error"), status_code=400)

    is_batch = isinstance(payload, list)
    messages = payload if is_batch else [payload]
    if not all(isinstance(message, dict) for message in messages):
        logger.info("http_request path=%s method=POST status=400 result=invalid_message_shape", path)
        return JSONResponse(_json_rpc_error(None, -32600, "Invalid Request"), status_code=400)

    mcp_key = _mcp_key_from_request(request)
    analytics_off = analytics_opt_out_requested(request.headers.get(ANALYTICS_OPT_OUT_HEADER))
    with suppress_usage_tracking() if analytics_off else nullcontext():
        responses = [
            response
            for message in messages
            if (response := _handle_mcp_message(message, mcp_key, tool_profile)) is not None
        ]
    logger.info(
        "http_request path=%s method=POST status=%s batch=%s analytics_off=%s",
        path,
        200 if responses else 202,
        is_batch,
        analytics_off,
    )
    if not responses:
        return Response(status_code=202)
    return JSONResponse(responses if is_batch else responses[0])


async def _mcp_streamable_http(request: Request) -> Response:
    return await _mcp_http_response(request, "public")


async def _mcp_key_streamable_http(request: Request) -> Response:
    return await _mcp_http_response(request, "key_authenticated")


class OriginValidationMiddleware:
    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") == "http" and scope.get("path") in {"/mcp", "/mcp/key"}:
            headers = dict(scope.get("headers") or [])
            origin = headers.get(b"origin", b"").decode("utf-8")
            allowed_origins = _allowed_origins()
            if origin and allowed_origins and origin not in allowed_origins:
                logger.warning("origin_denied path=%s origin_present=true", scope.get("path"))
                response = JSONResponse({"detail": "Origin not allowed"}, status_code=403)
                await response(scope, receive, send)
                return

        await self.app(scope, receive, send)


class BearerAuthMiddleware:
    # Global på/av-spärr för hela servern via PROMPTBANKEN_MCP_API_KEY. När den är
    # satt krävs exakt "Bearer <global_nyckel>" på alla paths utom /healthz, den
    # publicerade /mcp-ytan och /.well-known/openai-apps-challenge (OpenAI:s
    # domänverifiering, som måste vara nåbar utan auth). OBS: detta är ömsesidigt
    # uteslutande med per-användares workspace-nycklar som skickas via Authorization
    # (se _mcp_key_from_request) — sätt inte den globala nyckeln om workspace-nycklar
    # via Authorization ska funka.
    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        token = _api_key()
        if scope.get("type") == "http" and token and scope.get("path") not in {
            "/healthz",
            "/mcp",
            "/.well-known/openai-apps-challenge",
        }:
            headers = dict(scope.get("headers") or [])
            authorization = headers.get(b"authorization", b"").decode("utf-8")
            if not hmac.compare_digest(authorization, f"Bearer {token}"):
                logger.warning("auth_denied path=%s", scope.get("path"))
                response = JSONResponse({"detail": "Unauthorized"}, status_code=401)
                await response(scope, receive, send)
                return

        await self.app(scope, receive, send)


def _admin_api_key() -> str:
    return os.getenv("PROMPTBANKEN_ADMIN_KEY", "")


class AdminBearerAuthMiddleware:
    """Fail-closed gate for /admin only. Unlike BearerAuthMiddleware (which
    is optional and guards the WHOLE server), this one is mandatory: if
    PROMPTBANKEN_ADMIN_KEY is unset, every request to /admin is rejected --
    the server never falls back to an open admin surface. This is the only
    thing standing between an arbitrary caller and platform-wide catalog
    writes, since the route always authorizes internally as platform_owner
    regardless of who's calling (see admin_auth).

    Deploy footgun: BearerAuthMiddleware only exempts
    {"/healthz", "/mcp", "/.well-known/openai-apps-challenge"}
    from the global PROMPTBANKEN_MCP_API_KEY check, so /admin still passes
    through it. When that global key is set, a request to /admin must
    satisfy BOTH BearerAuthMiddleware and this middleware against the SAME
    Authorization header -- which only works if PROMPTBANKEN_ADMIN_KEY ==
    PROMPTBANKEN_MCP_API_KEY. If they differ, /admin becomes unreachable
    (401 from BearerAuthMiddleware before this middleware even runs, or vice
    versa). Keep the two env vars in sync, or expect /admin to break, when
    the global bearer key is configured."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http" or scope.get("path") != "/admin":
            await self.app(scope, receive, send)
            return

        token = _admin_api_key()
        headers = dict(scope.get("headers") or [])
        authorization = headers.get(b"authorization", b"").decode("utf-8")
        if not token or not hmac.compare_digest(authorization, f"Bearer {token}"):
            logger.warning("admin_auth_denied configured=%s", bool(token))
            response = JSONResponse({"detail": "Unauthorized"}, status_code=401)
            await response(scope, receive, send)
            return

        await self.app(scope, receive, send)


class HostedMetadataGuardMiddleware:
    def __init__(self, app: Any) -> None:
        self.app = app
        self.guard = HostedMetadataGuard(repository)

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        guarded_path = scope.get("path")
        if SERVER_MODE != "hosted" or scope.get("type") != "http" or guarded_path not in {"/messages/", "/mcp", "/mcp/key"}:
            await self.app(scope, receive, send)
            return

        body_parts: list[bytes] = []
        more_body = True
        while more_body:
            message = await receive()
            if message.get("type") != "http.request":
                continue
            body_parts.append(message.get("body", b""))
            more_body = bool(message.get("more_body", False))

        body = b"".join(body_parts)
        warning = self.guard.inspect_body(body)
        if warning is not None:
            logger.warning(
                "hosted_payload_warning path=%s reason=%s method=%s tool=%s",
                guarded_path,
                warning["reason"],
                warning.get("method", "unknown"),
                warning.get("tool", "unknown"),
            )
            if HOSTED_GUARD_MODE == "block":
                response = JSONResponse(
                    _json_rpc_error(
                        warning.get("id"),
                        -32602,
                        "Hosted MCP only accepts metadata requests. Do not send user text.",
                        {
                            "code": "HOSTED_METADATA_ONLY",
                            "safe_to_show_user": True,
                        },
                    ),
                    status_code=200,
                )
                await response(scope, receive, send)
                return

        async def replay_receive() -> dict[str, Any]:
            return {
                "type": "http.request",
                "body": body,
                "more_body": False,
            }

        await self.app(scope, replay_receive, send)

async def run_sse_async() -> None:
    sse = SseServerTransport("/messages/")

    async def handle_sse(request: Request) -> Response | None:
        # En ren webblasarnavigering till /sse skickar "text/html" forst i Accept
        # och haller sedan anslutningen oppen i evighet (SSE ar en langlivad
        # strom) -- ser ut som att sidan hanger/blockeras for nagon som bara
        # klickar pa lanken, istallet for att visa nagot begripligt. Samma
        # atgard som redan finns for "/" (_ROOT_INFO_HTML) och GET /mcp (405):
        # riktiga MCP-klienter skickar "text/event-stream" i Accept, inte HTML.
        accept = request.headers.get("accept", "")
        if "text/html" in accept and "text/event-stream" not in accept:
            logger.info("http_request path=/sse status=200 browser_navigation=true")
            return HTMLResponse(_ROOT_INFO_HTML)
        logger.info("sse_connect path=/sse")
        async with sse.connect_sse(request.scope, request.receive, request._send) as streams:
            started_at = time.monotonic()
            try:
                await mcp._mcp_server.run(  # noqa: SLF001 - FastMCP 1.2 exposes no public ASGI app hook.
                    streams[0],
                    streams[1],
                    mcp._mcp_server.create_initialization_options(),  # noqa: SLF001
                )
            finally:
                duration_ms = int((time.monotonic() - started_at) * 1000)
                logger.info("sse_disconnect path=/sse duration_ms=%s", duration_ms)

    app = Starlette(
        debug=mcp.settings.debug,
        routes=[
            Route("/", endpoint=_root_info, methods=["GET"]),
            Route("/healthz", endpoint=_healthz),
            Route("/.well-known/openai-apps-challenge", endpoint=_openai_apps_challenge, methods=["GET"]),
            Route("/openapi.json", endpoint=_openapi),
            Route("/api/v1/skills", endpoint=_api_list_skills),
            Route("/api/v1/skills/simple", endpoint=_api_list_skills_simple),
            Route("/api/v1/skills/{skill_id}", endpoint=_api_get_skill),
            Route("/api/v1/skills/{skill_id}/prompt", endpoint=_api_get_skill_prompt),
            Route("/api/v1/routing-instructions", endpoint=_api_routing_instructions),
            Route("/api/v1/pro-templates", endpoint=_api_pro_templates),
            Route("/api/v1/my-prompts", endpoint=_api_my_prompts, methods=["GET"]),
            Route("/api/v1/my-prompts", endpoint=_api_save_workspace_prompt, methods=["POST"]),
            Route("/api/v1/my-private-prompts", endpoint=_api_my_private_prompts),
            Route("/api/v1/my-shared-workspaces", endpoint=_api_my_shared_workspaces),
            Route("/api/v1/shared-workspaces/{workspace_id}/prompts", endpoint=_api_shared_workspace_prompts),
            Route("/api/v1/vault/items", endpoint=_api_vault_list_items, methods=["GET"]),
            Route("/api/v1/vault/items", endpoint=_api_vault_save_item, methods=["POST"]),
            Route("/api/v1/vault/items/search", endpoint=_api_vault_search_items, methods=["GET"]),
            Route("/api/v1/vault/items/{item_id}", endpoint=_api_vault_get_item, methods=["GET"]),
            Route("/api/v1/vault/items/{item_id}", endpoint=_api_vault_update_item, methods=["PATCH"]),
            Route(
                "/api/v1/vault/items/{item_id}/archive",
                endpoint=_api_vault_archive_item,
                methods=["POST"],
            ),
            Route("/api/v1/vault/packages", endpoint=_api_vault_list_active_packages, methods=["GET"]),
            Route("/api/v1/vault/packages", endpoint=_api_vault_activate_package, methods=["POST"]),
            Route("/api/v1/vault/packages/{area}", endpoint=_api_vault_deactivate_package, methods=["DELETE"]),
            Route("/api/v1/vault/packages/copy", endpoint=_api_vault_copy_template, methods=["POST"]),
            Route("/api/v1/vault/packages/recommendations", endpoint=_api_recommend_packages, methods=["GET"]),
            Route("/mcp", endpoint=_mcp_streamable_http, methods=["GET", "POST", "DELETE"]),
            Route("/mcp/key", endpoint=_mcp_key_streamable_http, methods=["GET", "POST", "DELETE"]),
            Route("/sse", endpoint=handle_sse),
            Mount("/messages/", app=sse.handle_post_message),
            Route("/admin", endpoint=_admin_streamable_http, methods=["GET", "POST", "DELETE"]),
        ],
    )
    app = OriginValidationMiddleware(
        AdminBearerAuthMiddleware(BearerAuthMiddleware(HostedMetadataGuardMiddleware(app)))
    )
    logger.info(
        "http_server_start host=%s port=%s mode=%s hosted_guard=%s",
        mcp.settings.host,
        mcp.settings.port,
        SERVER_MODE,
        HOSTED_GUARD_MODE,
    )
    if _api_key():
        logger.warning(
            "global_bearer_enabled PROMPTBANKEN_MCP_API_KEY ar satt: hela servern kraver "
            "Bearer <global_nyckel> (utom /healthz). Per-anvandares workspace-nycklar via "
            "Authorization slutar da fungera (se BearerAuthMiddleware). Lamna tom for oppet lage."
        )

    config = uvicorn.Config(
        app,
        host=mcp.settings.host,
        port=mcp.settings.port,
        log_level=mcp.settings.log_level.lower(),
    )
    server = uvicorn.Server(config)
    await server.serve()


def run_sse() -> None:
    anyio.run(run_sse_async)


if SERVER_MODE != "hosted":
    @mcp.tool()
    def save_workspace_prompt(
        title: str,
        content: str,
        category: str,
        source: str = "manual",
        risk_check_passed: bool = False,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Save a generalised, already GDPR-checked template into the caller's
        personal Pro workspace -- retrieve it afterwards with list_my_prompts (NOT
        list_my_items/get_my_item, which are Valvet, a separate store; and NOT
        list_my_private_prompts, a separate Pro private-prompt library). IMPORTANT
        for the calling model: generalise the content (remove names/personal
        numbers/org-specific details) and run check_input_risk on the generated
        template BEFORE calling this tool. Show the proposal to the user and wait
        for explicit approval before calling. Set risk_check_passed=true only after
        the approved check -- calls with risk_check_passed=false are rejected.
        Generate your own idempotency_key (a UUID string, not any arbitrary string)
        per approval so a retry after a timeout never creates a duplicate.
        Suggested categories (optional, not enforced): kommunikation,
        forandringsledning, processer, beslutsberedning, visuellt, ledarskap,
        arbetsbank. Requires a Pro key (X-MCP-Key/Authorization); free keys are
        rejected."""
        logger.info("tool_call name=save_workspace_prompt")
        return _save_workspace_prompt_payload(
            "", title, content, category, source, risk_check_passed, idempotency_key
        )


if SERVER_MODE != "hosted":
    @mcp.tool()
    def save_my_item(
        idempotency_key: str,
        type: str,
        title: str,
        content: str,
        category: str | None = None,
    ) -> dict[str, Any]:
        """Save a new item to the caller's Valvet (personal prompt/assistant
        vault) -- retrieve it afterwards with list_my_items/get_my_item (NOT
        list_my_prompts or list_my_private_prompts, which are separate
        Promptbanken workspace stores). Requires an idempotency_key (a client-
        generated UUID string, not any arbitrary string) so a retried call never
        creates a duplicate. Free keys are limited to 5 saves per calendar month;
        Pro keys have no monthly cap. The item is fully saved and private to the
        caller immediately -- status='draft' only describes editing state, not
        save state or visibility."""
        logger.info("tool_call name=save_my_item")
        return _save_my_item_payload("", idempotency_key, type, title, content, category)


if SERVER_MODE != "hosted":
    @mcp.tool()
    def update_my_item(
        id: str,
        expected_updated_at: str,
        title: str | None = None,
        content: str | None = None,
        category: str | None = None,
    ) -> dict[str, Any]:
        """Update an existing Valvet item. Available on all plans. expected_updated_at
        must be the updated_at value from a prior get_my_item/list_my_items call
        (optimistic locking) -- on mismatch, re-fetch and retry."""
        logger.info("tool_call name=update_my_item")
        return _update_my_item_payload("", id, expected_updated_at, title, content, category)


if SERVER_MODE != "hosted":
    @mcp.tool()
    def archive_my_item(id: str, confirm: bool, restore: bool = False) -> dict[str, Any]:
        """Archive (or, with restore=true, un-archive) a Valvet item. Available on
        all plans. confirm must be explicitly true -- the call is rejected otherwise,
        to guard against an ambiguous or injected instruction archiving the wrong
        item. Archiving an already-archived item (or restoring an already-active
        one) is a safe no-op."""
        logger.info("tool_call name=archive_my_item")
        return _archive_my_item_payload("", id, confirm, restore)


if SERVER_MODE != "hosted":
    @mcp.tool()
    def list_active_packages() -> dict[str, Any]:
        """List activated prompt packages (see tools/call description above)."""
        logger.info("tool_call name=list_active_packages")
        return _list_active_packages_payload("")


if SERVER_MODE != "hosted":
    @mcp.tool()
    def activate_package(area: str) -> dict[str, Any]:
        """Mark a package/category active -- no content is copied (see tools/call description above)."""
        logger.info("tool_call name=activate_package")
        return _activate_package_payload("", area)


if SERVER_MODE != "hosted":
    @mcp.tool()
    def deactivate_package(area: str) -> dict[str, Any]:
        """Deactivate a prompt package (see tools/call description above)."""
        logger.info("tool_call name=deactivate_package")
        return _deactivate_package_payload("", area)


if SERVER_MODE != "hosted":
    @mcp.tool()
    def copy_template_to_valvet(template_id: str, confirm: bool) -> dict[str, Any]:
        """Copy a prompt template to Valvet (see tools/call description above)."""
        logger.info("tool_call name=copy_template_to_valvet")
        return _copy_template_to_valvet_payload("", template_id, confirm)


@mcp.tool()
def recommend_packages(role: str) -> dict[str, Any]:
    """Suggest which prompt packages suit a given job role -- a good first step
    when the user does not yet know what to ask for. Takes a short Swedish role
    term such as 'chef' or 'kommunikator'; ask the user for their role first if
    it is unknown. An unrecognised role returns no packages,
    role_recognized=false and a suggestion to call list_packages instead.
    Present the top 3-5 first; the rest only if the user asks for more."""
    logger.info("tool_call name=recommend_packages")
    return _recommend_packages_payload(role)


def _with_content_usage(tool_name: str, payload: dict[str, Any]) -> dict[str, Any]:
    if payload["status"] == "error":
        outcome = "error" if payload["code"] == "content_unavailable" else "not_found"
    else:
        outcome = "empty" if payload.get("total_matches") == 0 else "success"
    track_usage_event(
        event_type="mcp_tool_called",
        outcome=outcome,
        result_count=payload.get("total_matches"),
        metadata={"service": "open", "tool_name": tool_name},
    )
    return payload


@mcp.tool()
def search_content(query: str = "", kind: str = "all", limit: int = _open_content.DEFAULT_LIMIT) -> dict[str, Any]:
    """Search Promptbanken's published articles, guides, AI news, reviews and
    agent skills. Returns short summaries with links. Send only general,
    anonymised words about the topic, never the user's own text."""
    logger.info("tool_call name=search_content")
    if len(query) > _open_content.MAX_QUERY or kind not in _open_content.CONTENT_KINDS or not 1 <= limit <= _open_content.MAX_LIMIT:
        raise ValueError("Invalid search_content arguments")
    return _with_content_usage("search_content", _open_content.search_content(query, kind, limit))


@mcp.tool()
def get_article(slug: str) -> dict[str, Any]:
    """Look up one published article, guide, news item or review: summary,
    headings, a short lead and the link -- not the full text."""
    logger.info("tool_call name=get_article")
    return _with_content_usage("get_article", _open_content.get_article(slug))


@mcp.tool()
def get_agent_skill(slug: str, include_instructions: bool = False) -> dict[str, Any]:
    """Look up one published agent skill: what it does, its steps, version and
    links, and on request its instructions. Never installs anything."""
    logger.info("tool_call name=get_agent_skill")
    return _with_content_usage("get_agent_skill", _open_content.get_agent_skill(slug, include_instructions))


if __name__ == "__main__":
    run_stdio()
