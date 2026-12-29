"""Widgetarna i Connect: ett stöd ovanpå textsvaren, aldrig ett krav."""

import re

import pytest
from starlette.testclient import TestClient

from connect_service import widgets
from connect_service import work_layer as wl
from connect_service.app import create_app
from connect_service.supports import SupportCatalog
from tests.fakes import TOKEN, MemoryLibrary

RESOURCE = "https://connect-dev.promptbanken.se/mcp"


class Verifier:
    def verify(self, token):
        if token != TOKEN:
            raise ValueError("ogiltig")
        return {"sub": "user-1"}


@pytest.fixture()
def client():
    library = MemoryLibrary()
    return TestClient(
        create_app(
            resource_url=RESOURCE,
            authorization_server="https://auth.example",
            token_verifier=Verifier(),
            library=library,
            work_layer=wl.WorkLayer(SupportCatalog(), library),
            tool_profile="core",
        )
    )


def rpc(client, method, params=None, token=TOKEN):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}, headers=headers)


def test_initialize_announces_resources(client):
    assert rpc(client, "initialize").json()["result"]["capabilities"]["resources"] == {}


def test_every_widget_is_listed_with_a_closed_content_policy(client):
    resources = rpc(client, "resources/list").json()["result"]["resources"]
    assert [r["uri"] for r in resources] == [widgets.widget_uri(name) for name in widgets.WIDGETS]
    for resource in resources:
        assert resource["mimeType"] == "text/html;profile=mcp-app"
        ui = resource["_meta"]["ui"]
        assert ui["csp"] == {"connectDomains": [], "resourceDomains": [], "frameDomains": []}
        assert ui["domain"] == "https://connect-dev.promptbanken.se"


def test_a_widget_is_one_complete_page(client):
    for name in widgets.WIDGETS:
        result = rpc(client, "resources/read", {"uri": widgets.widget_uri(name)}).json()["result"]
        html = result["contents"][0]["text"]
        assert html.startswith("<!doctype html>")
        assert "/*PB_" not in html
        assert len(html.encode()) <= 30_720


def test_unknown_resource_is_an_error_and_resources_need_a_login(client):
    assert rpc(client, "resources/read", {"uri": "ui://promptbanken/annat.html"}).json()["error"]["code"] == -32002
    assert rpc(client, "resources/read", {}).json()["error"]["code"] == -32002
    assert rpc(client, "resources/list", token=None).status_code == 401
    assert rpc(client, "resources/list", token="fel").status_code == 401


def test_tools_point_to_their_widget_and_background_tools_have_none(client):
    tools = {t["name"]: t for t in rpc(client, "tools/list").json()["result"]["tools"]}
    linked = {name: t["_meta"]["ui"]["resourceUri"] for name, t in tools.items() if "_meta" in t}
    assert linked == {name: widgets.widget_uri(widget) for name, widget in widgets.TOOL_WIDGETS.items()}
    assert set(widgets.TOOL_WIDGETS.values()) == set(widgets.WIDGETS)
    # Metoden följs i bakgrunden och ska inte visas som ett kort.
    assert not {"get_connect_context", "get_support", "get_open_item"} & set(linked)


def test_tools_that_ask_before_saving_share_the_confirm_card():
    asks = {t["name"] for t in wl.tool_definitions() if "confirmed" in t["inputSchema"].get("properties", {})}
    assert asks == {name for name, widget in widgets.TOOL_WIDGETS.items() if widget == "my-confirm"}


def test_tool_answers_are_the_same_with_and_without_widgets(client):
    result = rpc(client, "tools/call", {"name": "list_my_skills", "arguments": {}}).json()["result"]
    assert set(result) == {"content", "structuredContent"}
    assert result["structuredContent"]["items"] == []


@pytest.mark.parametrize("name", list(widgets.WIDGETS))
def test_sources_inject_no_html_load_nothing_and_store_nothing(name):
    html = widgets.render_widget(name)
    for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function",
                      "http://", "https://", "localStorage", "sessionStorage", "fetch(", "overflow-y"):
        assert forbidden not in html, forbidden


def call(client, name, arguments):
    return rpc(client, "tools/call", {"name": name, "arguments": arguments}).json()["result"]


SKILL = {"name": "Offertgranskaren", "description": "Granskar offerter.", "use_when": "När en offert ska bedömas.",
         "not_when": "Vid prisfrågor.", "instructions": "Granska pris och villkor."}


def test_a_preview_carries_the_exact_save_call_for_the_card_only(client):
    result = call(client, "create_my_skill", {"skill": SKILL})
    confirm = result["_meta"]["promptbanken/confirm"]
    assert confirm["name"] == "create_my_skill"
    assert confirm["arguments"]["skill"] == SKILL and confirm["arguments"]["confirmed"] is True
    # Modellen ser inte anropet: det ligger bara i _meta.
    assert "request_id" not in result["structuredContent"]
    assert confirm["arguments"]["request_id"] not in result["content"][0]["text"]

    saved = call(client, confirm["name"], confirm["arguments"])
    assert saved["structuredContent"]["status"] == "saved" and saved["structuredContent"]["verified"] is True
    assert "_meta" not in saved
    # Samma knapp en gång till, till exempel efter omladdning, sparar inte igen.
    again = call(client, confirm["name"], confirm["arguments"])
    assert again["structuredContent"]["id"] == saved["structuredContent"]["id"]
    assert len(call(client, "list_my_skills", {})["structuredContent"]["items"]) == 1


def test_an_old_profile_card_cannot_overwrite_a_newer_change(client):
    def preview(text):
        return call(client, "save_my_profile", {"rules": {"add": [{"text": text, "applies_to": ["all"]}]}})["_meta"]["promptbanken/confirm"]

    first, second = preview("Kortare svar"), preview("Fler exempel")
    assert first["arguments"]["expected_version"] == 0
    assert call(client, second["name"], second["arguments"])["structuredContent"]["status"] == "saved"
    late = rpc(client, "tools/call", first).json()
    assert "Inget sparades" in late["error"]["message"]


def test_stopped_previews_carry_no_save_call(client):
    result = call(client, "create_my_skill", {"skill": {"name": "X"}})
    assert result["structuredContent"]["status"] == "invalid" and "_meta" not in result


def test_only_tools_that_ask_first_may_be_called_from_a_card(client):
    tools = rpc(client, "tools/list").json()["result"]["tools"]
    allowed = {t["name"] for t in tools if t.get("_meta", {}).get("openai/widgetAccessible")}
    assert allowed == {name for name, widget in widgets.TOOL_WIDGETS.items() if widget == "my-confirm"}


def test_only_the_confirm_card_calls_tools_and_saved_needs_verification():
    assert "PB.callTool(" in widgets.render_widget("my-confirm")
    assert re.search(r"data\.verified === true", widgets.render_widget("my-confirm"))
    for name in ("my-list", "my-detail"):
        assert "PB.callTool(" not in widgets.render_widget(name)


def test_changed_cards_get_a_new_address():
    assert widgets.widget_uri("my-confirm") == "ui://promptbanken-connect/my-confirm-v2.html"
