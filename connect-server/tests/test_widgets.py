"""Widgetarna i Connect: ett stöd ovanpå textsvaren, aldrig ett krav."""

import re

import pytest
from starlette.testclient import TestClient

from connect_service import widgets
from connect_service import work_layer as wl
from connect_service.app import create_app
from connect_service.supports import SupportCatalog
from tests.fakes import TOKEN
from tests.test_bundles import PROMPT_ID, BundleLibrary
from tests.test_work_layer import legacy_way

RESOURCE = "https://connect-dev.promptbanken.se/mcp"


class Verifier:
    def verify(self, token):
        if token != TOKEN:
            raise ValueError("ogiltig")
        return {"sub": "user-1"}


@pytest.fixture()
def library():
    return BundleLibrary()


@pytest.fixture()
def client(library):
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
    again = rpc(client, "tools/call", {"name": confirm["name"], "arguments": confirm["arguments"]}).json()
    assert "Inget nytt sparades" in again["error"]["message"]
    assert len(call(client, "list_my_skills", {})["structuredContent"]["items"]) == 1


def test_an_old_profile_card_cannot_overwrite_a_newer_change(client):
    def preview(text):
        return call(client, "save_my_profile", {"rules": {"add": [{"text": text, "applies_to": ["all"]}]}})["_meta"]["promptbanken/confirm"]

    first, second = preview("Kortare svar"), preview("Fler exempel")
    assert call(client, second["name"], second["arguments"])["structuredContent"]["status"] == "saved"
    assert_stale(client, first)


def assert_stale(client, confirm):
    late = rpc(client, "tools/call", {"name": confirm["name"], "arguments": confirm["arguments"]}).json()
    assert "Inget nytt sparades" in late["error"]["message"]


def prepared(client, name, arguments):
    return call(client, name, arguments)["_meta"]["promptbanken/confirm"]


def save(client, name, arguments):
    confirm = prepared(client, name, arguments)
    result = call(client, name, confirm["arguments"])["structuredContent"]
    assert result["verified"] is True
    return result


def test_an_old_submission_card_cannot_send_a_later_version(client):
    sid = save(client, "create_my_skill", {"skill": SKILL})["id"]
    old = prepared(client, "submit_to_promptbanken", {"kind": "skill", "id": sid})
    save(client, "update_my_skill", {"id": sid, "changes": {"instructions": "Helt annan metod."}, "expected_version": 1})
    assert_stale(client, old)
    assert call(client, "get_submission_status", {})["structuredContent"]["items"] == []


def test_an_old_submission_card_cannot_send_a_changed_prompt_or_bundle(client, library, monkeypatch):
    prompt = {"id": PROMPT_ID, "title": "Kallelse", "content": "Skriv en kallelse.", "is_library_reference": False}
    monkeypatch.setattr(library, "get_library_prompt", lambda *, access_token, prompt_id: dict(prompt), raising=False)
    old = prepared(client, "submit_to_promptbanken", {"kind": "prompt", "id": PROMPT_ID})
    prompt["content"] = "Något annat."
    assert_stale(client, old)

    bundle = {"title": "Möten", "summary": "Före och efter.", "items": [{"kind": "prompt", "id": PROMPT_ID}]}
    bundle_id = save(client, "save_my_bundle", bundle)["id"]
    old = prepared(client, "submit_to_promptbanken", {"kind": "bundle", "id": bundle_id})
    save(client, "save_my_bundle", {"id": bundle_id, "summary": "Ny beskrivning."})
    assert_stale(client, old)


def test_old_restore_and_bundle_cards_cannot_undo_newer_changes(client):
    sid = save(client, "create_my_skill", {"skill": SKILL})["id"]
    save(client, "update_my_skill", {"id": sid, "changes": {"instructions": "Andra."}, "expected_version": 1})
    old = prepared(client, "restore_my_version", {"target": sid, "version": 1})
    save(client, "update_my_skill", {"id": sid, "changes": {"instructions": "Tredje."}, "expected_version": 2})
    assert_stale(client, old)

    bundle_id = save(client, "save_my_bundle", {"title": "Möten", "items": [{"kind": "prompt", "id": PROMPT_ID}]})["id"]
    old = prepared(client, "save_my_bundle", {"id": bundle_id, "items": []})
    save(client, "save_my_bundle", {"id": bundle_id, "summary": "Ändrad under tiden."})
    assert_stale(client, old)


def test_the_card_gets_every_field_that_will_be_saved(client):
    skill = {**SKILL, "steps": ["Läs", "Jämför"], "files": [{"path": "references/krav.md", "content": "Hemlig bilaga"}]}
    shown = str(prepared(client, "create_my_skill", {"skill": skill})["details"])
    for text in (*SKILL.values(), "Jämför", "references/krav.md", "Hemlig bilaga"):
        assert text in shown

    sid = save(client, "create_my_skill", {"skill": SKILL})["id"]
    long = "Lång text. " * 80 + "SLUTET"
    changed = prepared(client, "update_my_skill", {"id": sid, "changes": {"instructions": long}, "expected_version": 1, "note": "Min anteckning"})
    assert "SLUTET" in str(changed["details"]) and "Min anteckning" in str(changed["details"])


def test_the_question_names_the_rights_statement_and_bundle_changes(client):
    sid = save(client, "create_my_skill", {"skill": SKILL})["id"]
    text = call(client, "submit_to_promptbanken", {"kind": "skill", "id": sid, "consent_distribution": True, "rights_attested": True})
    assert "Du intygar att innehållet är ditt eget." in text["structuredContent"]["confirm_text"]
    plain = call(client, "submit_to_promptbanken", {"kind": "skill", "id": sid})["structuredContent"]["confirm_text"]
    assert "intygar" not in plain

    bundle_id = save(client, "save_my_bundle", {"title": "Möten", "summary": "Före möten.", "items": []})["id"]
    renamed = call(client, "save_my_bundle", {"id": bundle_id, "title": "Alla möten", "summary": "Även efter."})["structuredContent"]["confirm_text"]
    assert "”Möten”" in renamed and "”Alla möten”" in renamed and "Även efter." in renamed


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
    assert widgets.widget_uri("my-confirm") == "ui://promptbanken-connect/my-confirm-v3.html"


def test_the_card_never_shows_text_the_tool_does_not_use(client):
    sid = save(client, "create_my_skill", {"skill": SKILL})["id"]
    decoy = {"instructions": "SKENTEXT", "name": "SKENTEXT"}

    def shown(name, arguments):
        return str(prepared(client, name, arguments)["details"])

    changed = shown("update_my_skill", {"id": sid, "changes": {"instructions": "Riktig text."}, "expected_version": 1, "skill": decoy})
    assert "Riktig text." in changed and "SKENTEXT" not in changed
    assert "SKENTEXT" not in shown("create_my_skill", {"skill": {**SKILL, "name": "Annan"}, "changes": decoy, "note": "SKENTEXT"})
    off = {"id": sid, "active": False, "skill": decoy, "changes": decoy, "note": "SKENTEXT"}
    assert "SKENTEXT" not in shown("set_my_skill_active", off)
    assert "SKENTEXT" not in shown("submit_to_promptbanken", {"kind": "skill", "id": sid, "skill": decoy, "note": "SKENTEXT"})
    assert "SKENTEXT" not in shown("save_my_way_of_working", {"id": sid, "delete": True, **decoy, "note": "SKENTEXT"})


WAY = {"name": "Leverantörssvar", "purpose": "Svara leverantörer.", "use_when": "När en leverantör ska få svar.",
       "not_when": "Vid enkla kvitton.", "instructions": "Skilj krav från önskemål."}


def details(client, arguments, name="save_my_way_of_working"):
    return {part["label"]: part["text"] for part in prepared(client, name, arguments)["details"]}


def test_a_way_saved_as_a_skill_shows_what_is_saved_whatever_else_is_sent(client, library):
    # convert_to_skill gäller bara äldre arbetssätt; här sparas ändringen ändå, och då ska den synas.
    sid = save(client, "save_my_way_of_working", WAY)["id"]
    change = {"id": sid, "instructions": "Ny metod.", "active": False, "convert_to_skill": True, "note": "Min anteckning"}
    shown = details(client, change)
    assert shown["Instruktioner"] == "Ny metod." and shown["Anteckning"] == "Min anteckning"
    # Avstängning följer inte med en innehållsändring, så kortet får inte lova den.
    assert "Aktivt" not in shown
    save(client, "save_my_way_of_working", change)
    skill = call(client, "get_my_skill", {"id": sid})["structuredContent"]
    assert skill["is_active"] is True and "Ny metod." in str(skill)


def test_a_new_way_shows_no_note_or_status_that_is_not_saved(client):
    shown = details(client, {**WAY, "active": False, "note": "SKENTEXT"})
    assert "Aktivt" not in shown and "SKENTEXT" not in str(shown)
    assert shown["Instruktioner"] == WAY["instructions"]


def test_an_older_way_shows_its_own_fields_and_conversion_shows_the_saved_text(client, library):
    legacy_way(wl.WorkLayer(SupportCatalog(), library), WAY)
    changed = details(client, {"id": "mitt:leverantorssvar", "instructions": "Ny metod.", "active": False, "note": "Min anteckning"})
    assert changed["Arbetsinstruktion"] == "Ny metod." and changed["Aktivt"] == "Nej" and changed["Anteckning"] == "Min anteckning"
    converted = str(details(client, {"id": "mitt:leverantorssvar", "convert_to_skill": True, "instructions": "SKENTEXT", "note": "SKENTEXT"}))
    assert WAY["instructions"] in converted and "SKENTEXT" not in converted


def test_what_the_card_needs_is_not_part_of_the_answer_to_the_model(client):
    assert "saves" not in call(client, "create_my_skill", {"skill": SKILL})["structuredContent"]


def test_the_card_always_shows_the_servers_own_text():
    preview = {"status": "preview", "skill_md": "SERVERNS TEXT", "saves": {"fields": {"instructions": "Ny."}}}
    assert "SERVERNS TEXT" in str(widgets.confirm_meta("update_my_skill", {}, preview, "x"))


def test_the_question_names_every_change_to_an_older_way(client, library):
    legacy_way(wl.WorkLayer(SupportCatalog(), library), WAY)
    change = {"id": "mitt:leverantorssvar", "instructions": "Ny metod.", "active": False}
    question = call(client, "save_my_way_of_working", change)["structuredContent"]["confirm_text"]
    assert "Stänger av" in question and "arbetsinstruktion" in question
