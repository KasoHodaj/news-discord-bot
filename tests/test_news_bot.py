import contextlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import news_bot

WEBHOOK = "https://discord.test/default"


def response(status=200, body=None, content=b"", headers=None):
    return Mock(status_code=status, ok=status < 400, content=content, headers=headers or {},
                json=Mock(return_value=body))


def gemini_response(rows):
    text = rows if isinstance(rows, str) else json.dumps(rows)
    return response(body={"candidates": [{"content": {"parts": [{"text": text}]}}]})


def summary_row(index=0, **changes):
    return {"id": index, "title": "Τίτλος", "summary": "Σύνοψη", "impact": "Σημασία",
            "confidence": "high", **changes}


def rss(links, age_days=0, dated=True):
    stamp = time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime(time.time() - age_days * 86400))
    published = f"<pubDate>{stamp}</pubDate>" if dated else ""
    entries = "".join(
        f"<item><title>T {link}</title><link>{link}</link>"
        f"<description>&lt;p&gt;Body&lt;/p&gt;</description>{published}</item>" for link in links
    )
    return (f'<rss version="2.0"><channel><title>Feed</title>{entries}</channel></rss>').encode()


def item(key="k", category="netsec", **changes):
    return {"key": key, "category": category, "source": "Feed", "title": "News story",
            "link": "https://example.com/news", "summary": "Body", "published": 0, **changes}


class BotTestCase(unittest.TestCase):
    def setUp(self):
        self.request = self.start(patch.object(news_bot.requests, "request"))
        self.sleep = self.start(patch.object(news_bot.time, "sleep"))
        self.start(patch.dict(os.environ, {"DISCORD_WEBHOOK_URL": WEBHOOK,
                                          "GEMINI_API_KEY": "test-key"}, clear=True))
        self.stderr = self.start(patch("sys.stderr", new_callable=io.StringIO))

    def start(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()


class RetryTests(BotTestCase):
    def test_retries_then_succeeds(self):
        self.request.side_effect = [response(503), requests.Timeout(), response()]
        self.assertTrue(news_bot.request_with_retry("GET", "u", label="x").ok)
        self.assertEqual([call.args[0] for call in self.sleep.call_args_list], [2, 4])

    def test_honours_retry_after_up_to_the_cap(self):
        self.request.side_effect = [response(429, headers={"Retry-After": "7.5"}),
                                    response(429, headers={"Retry-After": "9999"}), response()]
        news_bot.request_with_retry("GET", "u", label="x")
        self.assertEqual([call.args[0] for call in self.sleep.call_args_list],
                         [7.5, news_bot.MAX_RETRY_WAIT])

    def test_does_not_retry_client_errors(self):
        self.request.return_value = response(400)
        news_bot.request_with_retry("GET", "u", label="x")
        self.assertEqual(self.request.call_count, 1)

    def test_does_not_log_urls_from_exceptions(self):
        self.request.side_effect = requests.ConnectionError("https://secret.test/token")
        self.assertIsNone(news_bot.request_with_retry("GET", "u", label="x"))
        self.assertNotIn("secret", self.stderr.getvalue())


class GeminiTests(BotTestCase):
    def test_returns_structured_summaries(self):
        self.request.return_value = gemini_response([summary_row()])
        self.assertEqual(news_bot.summarize_with_gemini([item()], "key")[0]["impact"], "Σημασία")
        self.assertNotIn("key", self.request.call_args.args[1])

    def test_falls_back_after_repeated_service_errors(self):
        for failure in (response(429), response(503), requests.Timeout()):
            with self.subTest(failure=failure):
                self.request.reset_mock()
                self.request.side_effect = [failure] * news_bot.MAX_ATTEMPTS
                self.assertEqual(news_bot.summarize_with_gemini([item()], "key"), {})
                self.assertEqual(self.request.call_count, news_bot.MAX_ATTEMPTS)

    def test_falls_back_on_unusable_responses(self):
        for bad in (response(400), response(body={"candidates": []}), response(body=[]),
                    gemini_response("not json"), gemini_response("5"), gemini_response("null")):
            with self.subTest(bad=bad):
                self.request.return_value = bad
                self.assertEqual(news_bot.summarize_with_gemini([item()], "key"), {})

    def test_skips_only_the_invalid_rows(self):
        rows = [summary_row(0), summary_row(1, impact=None), summary_row(9), summary_row("2"), "x"]
        self.assertEqual(list(news_bot.parse_summaries(rows, 3)), [0])

    def test_no_key_means_no_request(self):
        self.assertEqual(news_bot.summarize_with_gemini([item()], None), {})
        self.request.assert_not_called()


class EmbedTests(BotTestCase):
    def test_embed_with_summary(self):
        embed = news_bot.build_embed(item(), summary_row())
        self.assertEqual(embed["url"], "https://example.com/news")
        self.assertEqual(embed["fields"][0]["value"], "Σημασία")
        self.assertIn("Feed", embed["footer"]["text"])
        self.assertIn("υψηλή", embed["footer"]["text"])

    def test_fallback_embed_uses_raw_title_and_link(self):
        embed = news_bot.build_embed(item(), None)
        self.assertEqual((embed["title"], embed["url"]), ("News story", "https://example.com/news"))
        self.assertNotIn("fields", embed)

    def test_messages_respect_discord_limits(self):
        items = [item(str(n)) for n in range(23)]
        long_row = summary_row(title="😀" * 500, summary="😀" * 5000, impact="😀" * 5000)
        for summaries in ({}, {n: long_row for n in range(23)}):
            messages = news_bot.build_messages(items, summaries)
            self.assertEqual([k for _, keys, _ in messages for k in keys], [i["key"] for i in items])
            for _, _, payload in messages:
                self.assertLessEqual(len(payload["embeds"]), 10)
                self.assertLessEqual(sum(map(news_bot.embed_size, payload["embeds"])), 6000)


class StateTests(BotTestCase):
    def test_key_ignores_tracking_parameters(self):
        self.assertEqual(news_bot.item_key("https://a.test/x?id=1&utm_source=rss#top"),
                         news_bot.item_key("https://a.test/x?id=1"))
        self.assertNotEqual(news_bot.item_key("https://a.test/x?id=1"),
                            news_bot.item_key("https://a.test/x?id=2"))

    def test_round_trip_drops_expired_entries_and_survives_corruption(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "new" / "sent.json"
            self.assertEqual(news_bot.load_state(path), {})
            today = date.today()
            expired = today - timedelta(days=news_bot.STATE_RETENTION_DAYS + 1)
            news_bot.save_state(path, {"new": today.isoformat(), "old": expired.isoformat()})
            self.assertEqual(news_bot.load_state(path), {"new": today.isoformat()})
            for broken in ("{oops", "[]", '{"a": 5}', '{"a": "never"}'):
                path.write_text(broken, encoding="utf-8")
                self.assertEqual(news_bot.load_state(path), {})


class RunTests(BotTestCase):
    """End-to-end runs with a fake network."""

    def setUp(self):
        super().setUp()
        categories = {
            name: {"label": name, "webhook_env": f"HOOK_{name}", "color": 1,
                   "feeds": [f"https://{name}.test/feed"]} for name in ("netsec", "aidev")
        }
        self.start(patch.object(news_bot, "CATEGORIES", categories))
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.state_file = Path(folder.name) / "sent.json"
        self.feeds = {f"https://{name}.test/feed": response(content=rss([f"https://{name}.test/1"]))
                      for name in categories}
        self.gemini = gemini_response([summary_row(0), summary_row(1)])
        self.discord = {}
        self.sent = []
        self.request.side_effect = self.route

    def route(self, method, url, **kwargs):
        if method == "GET":
            return self.feeds[url]
        if url == news_bot.GEMINI_ENDPOINT:
            return self.gemini
        self.sent.append((url, kwargs["json"]))
        return self.discord.get(url, response(204))

    def test_second_run_sends_nothing(self):
        self.assertEqual(news_bot.run(self.state_file), 0)
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(news_bot.run(self.state_file), 0)
        self.assertEqual(len(self.sent), 2)

    def test_routes_to_category_webhook_or_default(self):
        with patch.dict(os.environ, {"HOOK_aidev": "https://discord.test/ai", "HOOK_netsec": ""}):
            news_bot.run(self.state_file)
        self.assertEqual([url for url, _ in self.sent], [WEBHOOK, "https://discord.test/ai"])

    def test_failed_channel_is_retried_next_run_without_resending_others(self):
        self.discord[WEBHOOK] = response(404)
        with patch.dict(os.environ, {"HOOK_aidev": "https://discord.test/ai"}):
            self.assertEqual(news_bot.run(self.state_file), 1)
            self.assertEqual(len(self.sent), 2)
            self.sent.clear()
            self.discord.clear()
            self.assertEqual(news_bot.run(self.state_file), 0)
        self.assertEqual([url for url, _ in self.sent], [WEBHOOK])

    def test_one_dead_feed_does_not_stop_the_digest(self):
        self.feeds["https://netsec.test/feed"] = response(500)
        self.assertEqual(news_bot.run(self.state_file), 0)
        self.assertEqual(len(self.sent), 1)

    def test_all_feeds_dead_is_an_error(self):
        self.feeds = dict.fromkeys(self.feeds, response(500))
        self.assertEqual(news_bot.run(self.state_file), 1)

    def test_gemini_down_still_sends_raw_titles(self):
        self.gemini = response(429)
        self.assertEqual(news_bot.run(self.state_file), 0)
        self.assertEqual(self.sent[0][1]["embeds"][0]["title"], "T https://netsec.test/1")

    def test_missing_webhook_is_an_error(self):
        del os.environ["DISCORD_WEBHOOK_URL"]
        self.assertEqual(news_bot.run(self.state_file), 1)
        self.request.assert_not_called()

    def test_old_and_undated_deep_entries_are_skipped(self):
        self.feeds["https://netsec.test/feed"] = response(content=rss(["https://a.test/old"], 10))
        links = [f"https://b.test/{n}" for n in range(9)]
        self.feeds["https://aidev.test/feed"] = response(content=rss(links, dated=False))
        items, _ = news_bot.collect_items({})
        self.assertEqual([i["link"] for i in items], links[:news_bot.ITEMS_PER_FEED])

    def test_dry_run_prints_payload_without_sending_or_saving(self):
        del os.environ["DISCORD_WEBHOOK_URL"]
        with contextlib.redirect_stdout(io.StringIO()) as stdout:
            code = news_bot.main(["--dry-run", "--state-file", str(self.state_file)])
        self.assertEqual(code, 0)
        self.assertEqual([row["category"] for row in json.loads(stdout.getvalue())],
                         ["netsec", "aidev"])
        self.assertEqual(self.sent, [])
        self.assertFalse(self.state_file.exists())


if __name__ == "__main__":
    unittest.main()
