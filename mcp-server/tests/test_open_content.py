"""Hämtning, sökning och uppslag i Promptbankens redaktionella innehåll och skills."""
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server import open_content

URL = "https://dev.promptbanken.se/open-content.json"
INDEX = json.loads((Path(__file__).parent / "fixtures" / "open_content_2026-12-29.json").read_text(encoding="utf-8"))


class Site:
    """En låtsaswebbplats: byt `reply` för att simulera ny publicering eller fel."""

    def __init__(self, reply=INDEX):
        self.reply = reply
        self.calls = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        if isinstance(self.reply, Exception):
            raise self.reply
        if isinstance(self.reply, httpx.Response):
            return self.reply
        return httpx.Response(200, json=self.reply)


class ContentCase(unittest.TestCase):
    def setUp(self) -> None:
        self.site = Site()
        self.now = 1000.0
        for patcher in (
            patch.dict(os.environ, {"PROMPTBANKEN_CONTENT_URL": URL}),
            patch.object(open_content, "_TRANSPORT", httpx.MockTransport(self.site)),
            patch.object(open_content, "_now", lambda: self.now),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        open_content.reset_cache()
        self.addCleanup(open_content.reset_cache)


class LoadingTests(ContentCase):
    def test_the_index_is_fetched_once_within_the_ttl(self) -> None:
        open_content.search_content("skill")
        open_content.get_article("vad-ar-en-skill")
        self.assertEqual(self.site.calls, 1)
        self.now += 301
        open_content.search_content("skill")
        self.assertEqual(self.site.calls, 2)

    def test_a_failed_refresh_serves_the_last_copy_and_waits_before_retrying(self) -> None:
        open_content.search_content("skill")
        self.site.reply = httpx.ConnectError("nere")
        self.now += 301
        self.assertEqual(open_content.get_article("vad-ar-en-skill")["status"], "ok")
        open_content.search_content("skill")
        self.assertEqual(self.site.calls, 2)

    def test_a_copy_older_than_a_day_is_not_served(self) -> None:
        open_content.search_content("skill")
        self.site.reply = httpx.ConnectError("nere")
        self.now += 24 * 3600 + 1
        self.assertEqual(open_content.search_content("skill")["code"], "content_unavailable")

    def test_broken_replies_give_content_unavailable(self) -> None:
        broken = {
            "network": httpx.ConnectError("nere"),
            "status": httpx.Response(503),
            "redirect": httpx.Response(302, headers={"location": "https://promptbanken.se/open-content.json"}),
            "not json": httpx.Response(200, text="<html>"),
            "schema": {**INDEX, "schema_version": 2},
            "shape": {"schema_version": 1, "articles": "nej", "skills": []},
            "entry": {**INDEX, "articles": [{"title": "saknar allt annat"}]},
            "too large": httpx.Response(200, content=b" " * (open_content.MAX_BYTES + 1)),
        }
        for name, reply in broken.items():
            with self.subTest(name):
                open_content.reset_cache()
                self.site.reply = reply
                payload = open_content.search_content("skill")
                self.assertEqual((payload["status"], payload["code"], payload["results"]), ("error", "content_unavailable", []))
                for payload in (open_content.get_article("vad-ar-en-skill"), open_content.get_agent_skill("utredaren")):
                    self.assertEqual((payload["status"], payload["code"]), ("error", "content_unavailable"))

    def test_only_promptbankens_own_https_addresses_are_fetched(self) -> None:
        for url in (
            "",
            "http://dev.promptbanken.se/open-content.json",
            "https://example.com/open-content.json",
            "https://dev.promptbanken.se@example.com/x",
            "https://dev.promptbanken.se:8443/x",
        ):
            with self.subTest(url), patch.dict(os.environ, {"PROMPTBANKEN_CONTENT_URL": url}):
                open_content.reset_cache()
                self.assertEqual(open_content.search_content("skill")["code"], "content_unavailable")
                self.assertEqual(open_content.site_origin(), "")
        self.assertEqual(self.site.calls, 0)

    def test_an_unpublished_article_and_skill_disappear_at_the_next_refresh(self) -> None:
        self.assertEqual(open_content.get_article("vad-ar-en-skill")["status"], "ok")
        self.site.reply = {
            **INDEX,
            "articles": [a for a in INDEX["articles"] if a["slug"] != "vad-ar-en-skill"],
            "skills": [s for s in INDEX["skills"] if s["slug"] != "utredaren"],
        }
        self.now += 301
        self.assertEqual(open_content.get_article("vad-ar-en-skill")["code"], "article_not_found")
        self.assertEqual(open_content.get_agent_skill("utredaren")["code"], "skill_not_found")
        ids = [r["id"] for r in open_content.search_content("vad är en skill utredning", limit=20)["results"]]
        self.assertNotIn("vad-ar-en-skill", ids)
        self.assertNotIn("utredaren", ids)


class SearchTests(ContentCase):
    def top(self, query: str, kind: str = "all", n: int = 3) -> list[str]:
        return [r["id"] or r["title"] for r in open_content.search_content(query, kind, limit=n)["results"]]

    def test_everyday_questions_find_the_right_source(self) -> None:
        for query, expected in {
            "vad är en skill": "vad-ar-en-skill",
            "transkribera möte i copilot": "transkribera-fysiska-moten-i-copilot",
            "diktera på svenska": "diktera-pa-svenska-i-claude",
            "göra en processkarta": "gor-en-processkarta-med-ai",
            "sparar AI verkligen tid": "ai-sparade-tid-merarbete",
            "skriva bättre prompt": "kom-igang-med-att-prompta",
        }.items():
            with self.subTest(query):
                self.assertIn(expected, self.top(query))

    def test_recurring_ways_of_working_find_the_right_skill(self) -> None:
        for query, expected in {
            "utredning inför beslut": "utredaren",
            "mötesanteckningar beslut": "motessekreteraren",
            "planera workshop": "workshopledaren",
            "analysera statistik": "verksamhetsanalytikern",
        }.items():
            with self.subTest(query):
                self.assertEqual(self.top(query, "skill")[0], expected)

    def test_the_word_skill_lists_every_skill(self) -> None:
        for query in ("skill", "skills", "Skills", "vilka skills finns"):
            with self.subTest(query):
                self.assertEqual(open_content.search_content(query, "skill", limit=20)["total_matches"], 10)
        # Ordet säger inget om vilken skill det gäller och får inte störa ämnet.
        self.assertEqual(self.top("skill för workshop", "skill")[0], "workshopledaren")
        self.assertEqual(self.top("skills", n=20), self.top("skill", n=20))

    def test_kind_filters_and_news(self) -> None:
        for kind in ("article", "guide", "review", "external", "skill"):
            with self.subTest(kind):
                results = open_content.search_content("", kind, limit=20)["results"]
                self.assertTrue(results)
                self.assertEqual({r["kind"] for r in results}, {kind})
        news = open_content.search_content("", "news", limit=20)["results"]
        self.assertEqual({r["category"] for r in news}, {"AI-nyheter"})

    def test_an_empty_query_lists_the_latest_first(self) -> None:
        dates = [r["date"] for r in open_content.search_content("", "article", limit=20)["results"]]
        self.assertEqual(dates, sorted(dates, reverse=True))

    def test_nonsense_and_only_function_words_give_no_hits_and_a_hint(self) -> None:
        for query in ("zzzz-no-such-content-987654321", "vad är det"):
            with self.subTest(query):
                payload = open_content.search_content(query)
                self.assertEqual((payload["status"], payload["total_matches"], payload["results"]), ("ok", 0, []))
                self.assertTrue(payload["hint"])

    def test_limit_keeps_the_total(self) -> None:
        payload = open_content.search_content("skill", limit=2)
        self.assertEqual(payload["returned"], 2)
        self.assertGreater(payload["total_matches"], 2)

    def test_results_link_to_the_site_the_index_came_from(self) -> None:
        local = [r for r in open_content.search_content("", limit=20)["results"] if r["kind"] != "external"]
        for result in local + open_content.search_content("", "skill")["results"]:
            self.assertTrue(result["url"].startswith("https://dev.promptbanken.se/"), result["url"])
            if result["image"]:
                self.assertTrue(result["image"].startswith("https://dev.promptbanken.se/"), result["image"])

    def test_results_never_carry_the_word_list(self) -> None:
        self.assertNotIn("search_words", json.dumps(open_content.search_content("skill", limit=20)))


class LookupTests(ContentCase):
    def test_an_article_is_a_summary_with_a_link_to_the_whole_text(self) -> None:
        payload = open_content.get_article("vad-ar-en-skill")
        article = payload["article"]
        self.assertIs(article["full_text_available"], False)
        self.assertEqual(article["url"], "https://dev.promptbanken.se/artiklar/vad-ar-en-skill/")
        self.assertTrue(article["summary"] and article["headings"] and article["lead"])
        self.assertLessEqual(len(article["lead"]), 400)
        self.assertNotIn("search_words", article)
        self.assertEqual(payload["content_version"], INDEX["content_version"])

    def test_an_article_address_works_as_its_slug(self) -> None:
        payload = open_content.get_article("https://promptbanken.se/artiklar/vad-ar-en-skill/")
        self.assertEqual(payload["article"]["slug"], "vad-ar-en-skill")

    def test_a_skill_has_steps_version_and_checksum_but_instructions_only_on_request(self) -> None:
        skill = open_content.get_agent_skill("utredaren")["skill"]
        source = next(s for s in INDEX["skills"] if s["slug"] == "utredaren")
        self.assertEqual((skill["version"], skill["sha256"]), (source["version"], source["sha256"]))
        self.assertEqual(skill["steps"], source["steps"])
        self.assertEqual(skill["download_url"], "https://dev.promptbanken.se/skills/utredaren/skill.zip")
        self.assertIsNone(skill["instructions"])
        self.assertIs(skill["instructions_available"], True)
        full = open_content.get_agent_skill("utredaren", include_instructions=True)["skill"]
        self.assertEqual(full["instructions"], source["instructions"])

    def test_a_skill_that_needs_its_files_says_so(self) -> None:
        skill = open_content.get_agent_skill("processkartan", include_instructions=True)["skill"]
        self.assertIsNone(skill["instructions"])
        self.assertIs(skill["instructions_available"], False)
        self.assertIn("paket", skill["instructions_note"])
        self.assertIsNone(open_content.get_agent_skill("utredaren")["skill"]["instructions_note"])

    def test_unknown_slugs(self) -> None:
        self.assertEqual(open_content.get_article("finns-inte")["code"], "article_not_found")
        self.assertEqual(open_content.get_article("https://[trasig")["code"], "article_not_found")
        self.assertEqual(open_content.get_agent_skill("finns-inte")["code"], "skill_not_found")


if __name__ == "__main__":
    unittest.main()
