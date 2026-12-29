"""MCP Apps-widgets för Connect: små kort ovanpå verktygens textsvar.

Stil och brygga (widgets/base.css och widgets/bridge.js) är kopior från
Promptbanken Open 1.4.0 (mcp-server/widgets), så att korten ser likadana ut.
Ändra där först. Bryggan har dessutom callTool, tellModel och _meta för
godkännandekortet. Widgetarna laddar inget utifrån. Bara godkännandekortet
anropar verktyg, och bara det anrop servern förberett i förhandsvisningen;
övriga knappar skickar ett meddelande i samtalet, som användaren ser.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from functools import lru_cache
from pathlib import Path
from uuid import uuid4

from connect_service import personal
from connect_service import skills as sk

MIME_TYPE = "text/html;profile=mcp-app"
_DIR = Path(__file__).resolve().parent / "widgets"
# Höj när widgetarna ändras: klienterna cachar en widget på dess adress.
_URI_VERSION = "v3"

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
    if name is None:
        return tool
    meta: dict[str, object] = {"ui": {"resourceUri": widget_uri(name)}}
    if name == "my-confirm":
        meta["openai/widgetAccessible"] = True
    return {**tool, "_meta": meta}


def _text(value: object) -> str:
    if value is None:
        return "Tomt"
    if isinstance(value, bool):
        return "Ja" if value else "Nej"
    if isinstance(value, Mapping):
        if "path" in value and "content" in value:
            return f"{value['path']}\n{value['content']}"
        return "\n".join(f"{key}: {_text(item)}" for key, item in value.items())
    if isinstance(value, (list, tuple)):
        return "\n".join(_text(item) for item in value) or "Tomt"
    return str(value)


def _used_fields(name: str, arguments: Mapping[str, object]) -> dict[str, object]:
    """Bara de fält som just det här verktyget sparar. Övriga argument får aldrig visas som om de gällde."""
    source: object = None
    known: Iterable[str] = sk.SPEC_FIELDS
    if name == "create_my_skill":
        source = arguments.get("skill")
    elif name == "update_my_skill":
        source = arguments.get("changes")
    elif name == "save_my_way_of_working" and arguments.get("delete") is not True and arguments.get("convert_to_skill") is not True:
        source, known = arguments, personal.WAY_FIELDS
    return {key: source[key] for key in known if key in source} if isinstance(source, Mapping) else {}


def _details(name: str, arguments: Mapping[str, object], payload: Mapping[str, object]) -> list[dict[str, str]]:
    """Allt som sparas, oavkortat, så att användaren kan läsa det innan Ja."""
    fields = _used_fields(name, arguments)
    labels = {**personal.WAY_FIELDS, **{key: label.capitalize() for key, label in sk.FIELD_LABELS.items()}}
    details = [{"label": labels.get(key, key), "text": _text(value)} for key, value in fields.items()]
    if name == "restore_my_version":
        for change in payload.get("changes") or []:  # type: ignore[union-attr]
            key = str(change.get("field"))
            details.append({"label": f"{labels.get(key, key)} blir", "text": _text(change.get("after"))})
    if payload.get("skill_md"):
        # Serverns egen text visas alltid, vad anropet än innehöll.
        details.append({"label": "Hela innehållet", "text": str(payload["skill_md"])})
    if arguments.get("note") and (name in ("save_my_profile", "update_my_skill") or (name == "save_my_way_of_working" and fields)):
        details.append({"label": "Anteckning", "text": _text(arguments["note"])})
    return details


def confirm_meta(name: str, arguments: Mapping[str, object], payload: Mapping[str, object], state: str) -> dict[str, object]:
    """Anropet som Ja-knappen gör: exakt det som förhandsvisades.

    Ligger i svarets _meta, som är till för kortet och inte för modellen. Med
    preview_state stoppar servern anropet om underlaget har ändrats sedan dess.
    """
    call = {**arguments, "confirmed": True, "request_id": str(uuid4()), "preview_state": state}
    return {"promptbanken/confirm": {"name": name, "arguments": call, "details": _details(name, arguments, payload)}}
