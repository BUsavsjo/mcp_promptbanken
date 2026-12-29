"""De tre nya verktygen i Promptbanken Open 1.4.0, hela vägen genom JSON-RPC."""
import asyncio
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server import mcp_server, open_content, usage_events
from server.mcp_server import _handle_mcp_message, _tool_definitions_for_profile
from tests.test_open_content import ContentCase

NEW_TOOLS = {"search_content", "get_article", "get_agent_skill"}
_CONTRACTS = Path(__file__).resolve().parents[1] / "contracts"


def _definitions() -> dict:
    return {tool["name"]: tool for tool in _tool_definitions_for_profile("public")}


def _matches(value, schema) -> bool:
    """Tillräckligt av JSON Schema för våra outputSchema: typ, fält och listor."""
    names = {"object": dict, "array": list, "string": str, "integer": int, "boolean": bool, "null": type(None)}
    kinds = schema.get("type", [])
    kinds = [kinds] if isinstance(kinds, str) else kinds
    if not any(isinstance(value, names[k]) and not (k == "integer" and isinstance(value, bool)) for k in kinds):
        return False
    if isinstance(value, dict):
        return all(_matches(value[k], sub) for k, sub in schema.get("properties", {}).items() if k in value)
    if isinstance(value, list) and "items" in schema:
        return all(_matches(item, schema["items"]) for item in value)
    return True


class ToolCase(ContentCase):
    def setUp(self) -> None:
        super().setUp()
        self.events = []
        patcher = patch.object(mcp_server, "track_usage_event", lambda **event: self.events.append(event))
        patcher.start()
        self.addCleanup(patcher.stop)

    def call(self, name: str, arguments: dict) -> dict:
        return _handle_mcp_message(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
        )

    def content(self, name: str, arguments: dict) -> dict:
        result = self.call(name, arguments)["result"]
        self.assertEqual(json.loads(result["content"][0]["text"]), result["structuredContent"])
        return result["structuredContent"]


class ContractTests(unittest.TestCase):
    def test_twelve_public_tools(self) -> None:
        self.assertEqual(len(_definitions()), 12)
        self.assertLessEqual(NEW_TOOLS, set(_definitions()))

    def test_the_nine_earlier_tools_keep_their_1_3_0_contract(self) -> None:
        earlier = json.loads((_CONTRACTS / "promptbanken-open-1.3.0.tools.json").read_text(encoding="utf-8"))["tools"]
        self.assertEqual(len(earlier), 9)
        for old in earlier:
            new = json.loads(json.dumps(_definitions()[old["name"]]))
            for tool in (old, new):
                # Adressen byts så att klienterna inte visar en cachad 1.3.0-widget.
                tool.get("_meta", {}).pop("ui", None)
            with self.subTest(old["name"]):
                self.assertEqual(new, old)

    def test_the_new_tools_are_registered_for_sse_too(self) -> None:
        names = {tool.name for tool in asyncio.run(mcp_server.mcp.list_tools())}
        self.assertLessEqual(NEW_TOOLS, names)

    def test_descriptions_promise_summaries_and_no_installation(self) -> None:
        tools = _definitions()
        self.assertIn("not the full text", tools["get_article"]["description"])
        self.assertIn("never installs", tools["get_agent_skill"]["description"])
        self.assertIn("PRIVACY", tools["search_content"]["description"])


class CallTests(ToolCase):
    def test_every_answer_matches_its_output_schema(self) -> None:
        calls = [
            ("search_content", {"query": "vad är en skill"}),
            ("search_content", {}),
            ("search_content", {"query": "zzzz-no-such-content-987654321"}),
            ("get_article", {"slug": "vad-ar-en-skill"}),
            ("get_article", {"slug": "finns-inte"}),
            ("get_agent_skill", {"slug": "utredaren"}),
            ("get_agent_skill", {"slug": "utredaren", "include_instructions": True}),
            ("get_agent_skill", {"slug": "processkartan"}),
            ("get_agent_skill", {"slug": "finns-inte"}),
        ]
        for name, arguments in calls:
            with self.subTest(tool=name, arguments=arguments):
                payload = self.content(name, arguments)
                schema = _definitions()[name]["outputSchema"]
                self.assertTrue(_matches(payload, schema))
                self.assertLessEqual(set(payload), set(schema["properties"]))

    def test_an_outage_is_an_answer_that_fits_the_schema(self) -> None:
        import httpx

        self.site.reply = httpx.Response(503)
        for name, arguments in (("search_content", {}), ("get_article", {"slug": "x"}), ("get_agent_skill", {"slug": "x"})):
            with self.subTest(name):
                payload = self.content(name, arguments)
                self.assertEqual(payload["code"], "content_unavailable")
                self.assertTrue(_matches(payload, _definitions()[name]["outputSchema"]))

    def test_invalid_arguments_are_refused(self) -> None:
        for name, arguments in (
            ("search_content", {"query": 1}),
            ("search_content", {"query": "a" * 201}),
            ("search_content", {"kind": "privat"}),
            ("search_content", {"limit": 0}),
            ("search_content", {"limit": 21}),
            ("search_content", {"limit": True}),
            ("get_article", {}),
            ("get_article", {"slug": ""}),
            ("get_agent_skill", {"slug": 3}),
            ("get_agent_skill", {"slug": "utredaren", "include_instructions": "ja"}),
        ):
            with self.subTest(tool=name, arguments=arguments):
                self.assertEqual(self.call(name, arguments)["error"]["code"], -32602)

    def test_the_hosted_guard_knows_the_tools_and_their_arguments(self) -> None:
        guard = mcp_server.HostedMetadataGuard(mcp_server.repository)

        def inspect(name, arguments):
            return guard.inspect_json_rpc_message(
                {"id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
            )

        self.assertIsNone(inspect("search_content", {"query": "möte", "kind": "guide", "limit": 5}))
        self.assertIsNone(inspect("get_article", {"slug": "vad-ar-en-skill"}))
        self.assertIsNone(inspect("get_agent_skill", {"slug": "utredaren", "include_instructions": True}))
        self.assertIsNotNone(inspect("search_content", {"document": "hemligt"}))
        self.assertIsNotNone(inspect("search_content", {"query": ["x"]}))
        self.assertIsNotNone(inspect("search_content", {"query": "a" * 201}))
        self.assertIsNotNone(inspect("get_article", {"slug": None}))
        self.assertIsNotNone(inspect("get_agent_skill", {"slug": "x", "include_instructions": 1}))


class UsageTests(ToolCase):
    def test_usage_is_counted_without_the_query(self) -> None:
        self.content("search_content", {"query": "hemlig fråga"})
        self.content("get_article", {"slug": "vad-ar-en-skill"})
        self.content("get_agent_skill", {"slug": "finns-inte"})
        self.assertEqual([e["event_type"] for e in self.events], ["mcp_tool_called"] * 3)
        self.assertEqual([e["metadata"]["tool_name"] for e in self.events], ["search_content", "get_article", "get_agent_skill"])
        self.assertEqual(self.events[2]["outcome"], "not_found")
        self.assertNotIn("hemlig", json.dumps(self.events))

    def test_only_known_tool_names_reach_the_database(self) -> None:
        self.assertEqual(
            usage_events._safe_metadata({"service": "open", "tool_name": "get_article"}),
            {"service": "open", "tool_name": "get_article"},
        )
        self.assertEqual(usage_events._safe_metadata({"service": "x", "tool_name": "fri text"}), {})


class RoutingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.flow = mcp_server.get_client_routing_instructions()["client_flow"]

    def _step(self, start: str) -> str:
        return next(step for step in self.flow if step.startswith(start))

    def test_knowledge_questions_go_to_sources(self) -> None:
        step = self._step("Kunskapsfråga")
        for word in ("search_content", "get_article", "länka", "besvara frågan"):
            self.assertIn(word, step)

    def test_recurring_ways_of_working_go_to_skills_without_installation(self) -> None:
        step = self._step("Återkommande arbetssätt")
        for word in ("kind='skill'", "get_agent_skill", "installera aldrig"):
            self.assertIn(word, step)

    def test_widgets_are_never_a_requirement(self) -> None:
        step = self._step("Widgetar är ett stöd")
        self.assertIn("aldrig ett krav", step)

    def test_initialize_tells_the_model_the_three_ways(self) -> None:
        result = _handle_mcp_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})["result"]
        text = result["instructions"]
        for tool in ("search_templates", "search_content", "get_agent_skill"):
            self.assertIn(tool, text)
        self.assertLessEqual(len(text), 1200)


if __name__ == "__main__":
    unittest.main()
