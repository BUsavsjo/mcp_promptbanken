"""MCP Apps-widgets för Connect: små kort ovanpå verktygens textsvar.

Stil och brygga (widgets/base.css och widgets/bridge.js) är kopior från
Promptbanken Open 1.4.0 (mcp-server/widgets), så att korten ser likadana ut.
Ändra där först. Widgetarna laddar inget utifrån och anropar inga verktyg:
en knapp skickar bara ett meddelande i samtalet, som användaren ser.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

MIME_TYPE = "text/html;profile=mcp-app"
_DIR = Path(__file__).resolve().parent / "widgets"
# Höj när widgetarna ändras: klienterna cachar en widget på dess adress.
_URI_VERSION = "v1"

WIDGETS: dict[str, tuple[str, str]] = {
    "my-list": ("Promptbanken – mitt", "Egna skills, bibliotek, bundles, inskick eller träffar i katalogen att välja bland."),
    "my-detail": ("Promptbanken – min skill, prompt eller bundle", "En egen skill, prompt eller bundle; texten kan fällas ut."),
    "my-confirm": ("Promptbanken – godkänn ändring", "Vad som sparas eller skickas, med ja eller nej, och besked när det är klart."),
}

# get_connect_context, get_support och get_open_item används i bakgrunden och har ingen widget.
TOOL_WIDGETS: dict[str, str] = {
    "list_my_skills": "my-list",
    "list_published_skills": "my-list",
    "list_my_library": "my-list",
    "list_my_bundles": "my-list",
    "search_open_catalog": "my-list",
    "get_submission_status": "my-list",
    "get_my_skill": "my-detail",
    "get_my_library_prompt": "my-detail",
    "get_my_bundle": "my-detail",
    "save_my_profile": "my-confirm",
    "save_my_way_of_working": "my-confirm",
    "restore_my_version": "my-confirm",
    "create_my_skill": "my-confirm",
    "update_my_skill": "my-confirm",
    "set_my_skill_active": "my-confirm",
    "submit_to_promptbanken": "my-confirm",
    "withdraw_submission": "my-confirm",
    "save_my_bundle": "my-confirm",
}


def widget_uri(name: str) -> str:
    return f"ui://promptbanken-connect/{name}-{_URI_VERSION}.html"


@lru_cache(maxsize=None)
def render_widget(name: str) -> str:
    def read(file: str) -> str:
        return (_DIR / file).read_text(encoding="utf-8")

    return read(f"{name}.html").replace("/*PB_BASE_CSS*/", read("base.css")).replace("/*PB_BRIDGE_JS*/", read("bridge.js"))


def _meta(domain: str) -> dict[str, object]:
    csp: dict[str, list[str]] = {"connectDomains": [], "resourceDomains": [], "frameDomains": []}
    return {"ui": {"prefersBorder": True, "domain": domain, "csp": csp}}


def list_resources(domain: str) -> list[dict[str, object]]:
    return [
        {"uri": widget_uri(name), "name": title, "description": description, "mimeType": MIME_TYPE, "_meta": _meta(domain)}
        for name, (title, description) in WIDGETS.items()
    ]


def read_resource(uri: object, domain: str) -> dict[str, object] | None:
    for name in WIDGETS:
        if widget_uri(name) == uri:
            return {"contents": [{"uri": uri, "mimeType": MIME_TYPE, "text": render_widget(name), "_meta": _meta(domain)}]}
    return None


def with_widget(tool: dict[str, object]) -> dict[str, object]:
    name = TOOL_WIDGETS.get(str(tool["name"]))
    return {**tool, "_meta": {"ui": {"resourceUri": widget_uri(name)}}} if name else tool
