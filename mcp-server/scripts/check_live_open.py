"""Livekontroll av Promptbanken Open mot en körande server.

    .venv/Scripts/python.exe scripts/check_live_open.py https://mcp-dev.promptbanken.se/mcp
"""
import hashlib
import json
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from server.mcp_server import SERVICE_VERSION  # noqa: E402
from server.widgets import WIDGETS, widget_uri  # noqa: E402

_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
    # Egen kontrolltrafik ska inte räknas som användning i library_usage_events.
    "X-Promptbanken-Analytics": "off",
}


def _call(client: httpx.Client, url: str, method: str, params: dict | None = None) -> dict:
    response = client.post(url, headers=_HEADERS, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})
    response.raise_for_status()
    body = response.text.strip()
    if not body.startswith("{"):
        body = next(line[5:].strip() for line in body.splitlines() if line.startswith("data:"))
    return json.loads(body)


def check_content(client: httpx.Client, check, safe, tool, site: str) -> None:
    """Artiklar och skills ska stämma med det webbplatsen publicerar just nu."""
    published = safe("webbplatsens index svarar", lambda: client.get(f"{site}/open-content.json").raise_for_status().json())
    if published is None:
        return
    for query, kind, expected in (
        ("vad är en skill", "all", "vad-ar-en-skill"),
        ("transkribera möte i copilot", "all", "transkribera-fysiska-moten-i-copilot"),
        ("utredning inför beslut", "skill", "utredaren"),
    ):
        label = f"search_content({query!r}, {kind}) hittar {expected}"
        found = safe(label, lambda query=query, kind=kind: tool("search_content", {"query": query, "kind": kind, "limit": 5}))
        if found is not None:
            check(label, expected in [r["id"] for r in found["results"]])
            check(f"{query!r} länkar till {site}", all(r["url"].startswith(site) for r in found["results"] if r["kind"] != "external"))
    for query in ("skill", "skills"):
        every = safe(f"search_content({query!r}, skill) svarar", lambda query=query: tool("search_content", {"query": query, "kind": "skill", "limit": 20}))
        if every is not None:
            check(f"{query!r} ger alla skills", every["total_matches"] == len(published["skills"]))
    news = safe("search_content(news) svarar", lambda: tool("search_content", {"kind": "news"}))
    if news is not None:
        check("nyheter är AI-nyheter", bool(news["results"]) and all(r["category"] == "AI-nyheter" for r in news["results"]))
    empty = safe("search_content (nonsens) svarar", lambda: tool("search_content", {"query": "zzzz-no-such-content-987654321"}))
    if empty is not None:
        check("nonsens ger noll träffar och ledtråd", empty["total_matches"] == 0 and bool(empty["hint"]))
    for article in published["articles"]:
        if not article["slug"]:
            continue
        answer = safe(f"get_article {article['slug']} svarar", lambda article=article: tool("get_article", {"slug": article["slug"]}))
        if answer is None:
            continue
        if "article" not in answer:
            check(f"article {article['slug']} finns", False)
            continue
        shown = answer["article"]
        check(f"artikel {article['slug']}", shown.get("title") == article["title"] and shown.get("full_text_available") is False and "search_words" not in shown)
        check(f"artikel {article['slug']} har fungerande länk", client.get(shown["url"]).status_code == 200)
    # Paketen på sidan är facit: version och checksumma får inte glida isär.
    for skill in published["skills"]:
        answer = safe(f"get_agent_skill {skill['slug']} svarar", lambda skill=skill: tool("get_agent_skill", {"slug": skill["slug"]}))
        if answer is None:
            continue
        if "skill" not in answer:
            check(f"skill {skill['slug']} finns", False)
            continue
        shown = answer["skill"]
        package = client.get(shown["download_url"])
        check(f"skill {skill['slug']} {shown.get('version')} = publicerat paket", package.status_code == 200 and hashlib.sha256(package.content).hexdigest() == shown["sha256"])
        check(f"skill {skill['slug']} förklarar saknade instruktioner", bool(shown["instructions_note"]) is not shown["instructions_available"])
        check(f"skill {skill['slug']} lämnar inte instruktioner oombedd", shown["instructions"] is None)
        image = client.get(shown["image"])
        check(f"skill {skill['slug']} har bild", image.status_code == 200 and image.headers["content-type"].startswith("image/"))
    full = safe("instruktioner på begäran", lambda: tool("get_agent_skill", {"slug": "utredaren", "include_instructions": True}))
    if full is not None:
        single = client.get(f"{site}/skills/utredaren/SKILL.md")
        check("instruktionerna = publicerad SKILL.md", single.status_code == 200 and full["skill"]["instructions"].encode() == single.content)
    for name, code in (("get_article", "article_not_found"), ("get_agent_skill", "skill_not_found"), ("get_template", "template_not_found")):
        key = {"template_id": "00000000-0000-0000-0000-000000000000"} if name == "get_template" else {"slug": "finns-inte-xyz"}
        missing = safe(f"{name} (okänd) svarar", lambda name=name, key=key: tool(name, key))
        if missing is not None:
            check(f"{name} okänd ger {code}", missing.get("code") == code)


def main(url: str) -> None:
    site = "https://dev.promptbanken.se" if "mcp-dev." in url or "127.0.0.1" in url or "localhost" in url else "https://promptbanken.se"
    failures: list[str] = []

    def check(label: str, ok: bool) -> None:
        print(("OK   " if ok else "FAIL ") + label)
        if not ok:
            failures.append(label)

    def safe(label: str, fn) -> object:
        """Run fn(); on any exception, record FAIL for label and return None."""
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 - a failing check must never crash the script
            check(label, False)
            print(f"     ({exc!r})")
            return None

    contract = json.loads((ROOT / "contracts" / f"promptbanken-open-{SERVICE_VERSION}.tools.json").read_text(encoding="utf-8"))
    with httpx.Client(timeout=30) as client:
        def tool(name: str, arguments: dict) -> dict:
            return _call(client, url, "tools/call", {"name": name, "arguments": arguments})["result"]["structuredContent"]

        init = safe("initialize svarar", lambda: _call(client, url, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "check_live_open", "version": "1"}})["result"])
        if init is not None:
            check(f"serverversion {SERVICE_VERSION}", init.get("serverInfo", {}).get("version") == SERVICE_VERSION)
            check("initialize ger instruktioner", "search_content" in init.get("instructions", ""))
            check("resources annonseras", "resources" in init.get("capabilities", {}))

        tools_list = safe("tools/list svarar", lambda: _call(client, url, "tools/list")["result"]["tools"])
        served = {t["name"]: t for t in tools_list} if tools_list is not None else {}
        expected = {t["name"]: t for t in contract["tools"]}
        if tools_list is not None:
            check("verktygsnamn = kontrakt", set(served) == set(expected))
            for name, definition in expected.items():
                check(f"{name} = kontrakt", served.get(name) == definition)

        resources = safe("resources/list svarar", lambda: _call(client, url, "resources/list")["result"]["resources"])
        if resources is not None:
            check("alla widgetresurser", {r["uri"] for r in resources} == {widget_uri(name) for name in WIDGETS})
            for resource in resources:
                content = safe(f"{resource['uri']} läsbar", lambda resource=resource: _call(client, url, "resources/read", {"uri": resource["uri"]})["result"]["contents"][0])
                if content is not None:
                    check(f"{resource['uri']} läsbar", content.get("mimeType") == "text/html;profile=mcp-app" and "window.PB" in content.get("text", ""))

        packages = safe("list_packages svarar", lambda: tool("list_packages", {})["packages"])
        if packages is not None:
            check("katalogen har paket", len(packages) > 0)
        else:
            packages = []

        search_result = safe("search_templates svarar", lambda: tool("search_templates", {"query": "zzzz-no-such-template-987654321"}))
        if search_result is not None:
            check("nonsenssökning ger 0 träffar och ledtråd", search_result.get("total_matches") == 0 and bool(search_result.get("hint")))

        unknown_pkg = safe("list_package_prompts (okänt paket) svarar", lambda: tool("list_package_prompts", {"package_slug": "finns-inte-xyz"}))
        if unknown_pkg is not None:
            check("okänt paket ger package_not_found", unknown_pkg.get("code") == "package_not_found")

        chef = safe("recommend_packages (chef) svarar", lambda: tool("recommend_packages", {"role": "chef"}))
        if chef is not None:
            check("chef ger paket med titel som etikett", bool(chef.get("packages")) and all(p.get("title") and p.get("area_label") == p.get("title") for p in chef.get("packages", [])))

        unknown = safe("recommend_packages (okänd roll) svarar", lambda: tool("recommend_packages", {"role": "xyzzy-roll"}))
        if unknown is not None:
            check("okänd roll ger tom lista och förslag", unknown.get("packages") == [] and bool(unknown.get("suggestion")))

        workflow = next((p["slug"] for p in packages if p.get("package_type") == "workflow"), None)
        check("katalogen har ett arbetsflöde", workflow is not None)
        if workflow:
            steps = safe("list_package_prompts (arbetsflöde) svarar", lambda: tool("list_package_prompts", {"package_slug": workflow, "current_step": 1}))
            if steps is not None:
                check("stegsvaret har package och current_step", (steps.get("package") or {}).get("slug") == workflow and steps.get("current_step") == 1)

        if chef is not None:
            for package in chef.get("packages", [])[:3]:
                area = package.get("area")
                label = f"template_count stämmer för {area}"
                prompts = safe(label, lambda area=area: tool("list_package_prompts", {"package_slug": area})["prompts"])
                if prompts is not None:
                    check(label, package.get("template_count") == len(prompts))

        search_hit = safe("search_templates (mejl till invånare) svarar", lambda: tool("search_templates", {"query": "svara på mejl från invånare"}))
        if search_hit is not None:
            found = search_hit.get("templates") or []
            if found:
                template_id = found[0].get("id")
                template_result = safe("get_template (mejlträff) svarar", lambda: tool("get_template", {"template_id": template_id}))
                if template_result is not None:
                    package_list = (template_result.get("template") or {}).get("packages")
                    check(
                        "mallens packages är en icke-tom lista med slug",
                        isinstance(package_list, list) and bool(package_list) and all("slug" in p for p in package_list),
                    )
            else:
                check("mejlsökningen ger minst en träff", False)

        check_content(client, check, safe, tool, site)

        routing = safe("get_client_routing_instructions svarar", lambda: tool("get_client_routing_instructions", {}))
        if routing is not None:
            client_flow = routing.get("client_flow") or []
            check(
                "client_flow[0] börjar med 'Routing först'",
                bool(client_flow) and str(client_flow[0]).startswith("Routing först"),
            )

    print(f"\n{len(failures)} fel")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "https://mcp-dev.promptbanken.se/mcp")
