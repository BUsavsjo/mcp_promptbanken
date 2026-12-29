"""MCP Apps-widgets för den öppna katalogen (sedan Promptbanken Open 1.3.0).

Widgetarna är självständiga HTML-filer i mcp-server/widgets/. Bryggan och
bas-CSS:en bakas in vid läsning så att varje resurs är en enda fil. Bara
innehållswidgetarna laddar något utifrån: bilder från den webbplats som
innehållet hämtas från.
"""
from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any

from .open_content import site_origin

WIDGET_MIME_TYPE = "text/html;profile=mcp-app"
_WIDGET_DIR = Path(__file__).resolve().parents[1] / "widgets"
_URI_PREFIX = "ui://promptbanken/"
# Höj när widgetarna ändras: klienterna cachar en widget på dess adress.
_URI_VERSION = "v2"

WIDGETS: dict[str, dict[str, str]] = {
    "package-cards": {
        "file": "package-cards.html",
        "name": "Promptbanken – paketkort",
        "description": "Lista med rekommenderade eller publicerade promptpaket och arbetsflöden att välja bland.",
    },
    "workflow-stepper": {
        "file": "workflow-stepper.html",
        "name": "Promptbanken – paketets steg",
        "description": "Stegen i ett arbetsflöde med aktuellt steg markerat, eller mallarna i en samling.",
    },
    "template-view": {
        "file": "template-view.html",
        "name": "Promptbanken – mall",
        "description": "En promptmall med syfte, risknivå och säkerhetsråd; prompttexten kan fällas ut.",
    },
    "content-list": {
        "file": "content-list.html",
        "name": "Promptbanken – artiklar och skills",
        "description": "Träffar bland artiklar, guider, nyheter, recensioner och skills.",
    },
    "content-detail": {
        "file": "content-detail.html",
        "name": "Promptbanken – artikel eller skill",
        "description": "Sammanfattning av en artikel eller skill med länk till originalet.",
    },
}

TOOL_WIDGETS: dict[str, str] = {
    "recommend_packages": "package-cards",
    "list_packages": "package-cards",
    "list_package_prompts": "workflow-stepper",
    "get_template": "template-view",
    "search_content": "content-list",
    "get_article": "content-detail",
    "get_agent_skill": "content-detail",
}

_CONTENT_WIDGETS = frozenset({"content-list", "content-detail"})


def widget_uri(name: str) -> str:
    return f"{_URI_PREFIX}{name}-{_URI_VERSION}.html"


def _widget_domain() -> str:
    return os.getenv("PROMPTBANKEN_WIDGET_DOMAIN", "https://mcp.promptbanken.se")


@lru_cache(maxsize=None)
def render_widget(name: str) -> str:
    html = (_WIDGET_DIR / WIDGETS[name]["file"]).read_text(encoding="utf-8")
    base_css = (_WIDGET_DIR / "base.css").read_text(encoding="utf-8")
    bridge = (_WIDGET_DIR / "bridge.js").read_text(encoding="utf-8")
    return html.replace("/*PB_BASE_CSS*/", base_css).replace("/*PB_BRIDGE_JS*/", bridge)


def _resource_meta(name: str) -> dict[str, Any]:
    origin = site_origin() if name in _CONTENT_WIDGETS else ""
    sites = [origin] if origin else []
    meta: dict[str, Any] = {
        "ui": {
            "prefersBorder": True,
            "domain": _widget_domain(),
            "csp": {"connectDomains": [], "resourceDomains": sites, "frameDomains": []},
        }
    }
    if sites:
        # ChatGPT öppnar länkar från widgeten bara till domäner i redirect_domains.
        meta["openai/widgetCSP"] = {"connect_domains": [], "resource_domains": sites, "redirect_domains": sites}
    return meta


def list_widget_resources() -> list[dict[str, Any]]:
    return [
        {
            "uri": widget_uri(name),
            "name": widget["name"],
            "description": widget["description"],
            "mimeType": WIDGET_MIME_TYPE,
            "_meta": _resource_meta(name),
        }
        for name, widget in WIDGETS.items()
    ]


def read_widget_resource(uri: str) -> dict[str, Any] | None:
    for name in WIDGETS:
        if widget_uri(name) == uri:
            return {
                "contents": [
                    {"uri": uri, "mimeType": WIDGET_MIME_TYPE, "text": render_widget(name), "_meta": _resource_meta(name)}
                ]
            }
    return None


def tool_ui_meta(tool_name: str) -> dict[str, Any]:
    name = TOOL_WIDGETS.get(tool_name)
    return {"ui": {"resourceUri": widget_uri(name)}} if name else {}
