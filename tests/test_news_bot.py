import os
import unittest
from unittest.mock import Mock, patch

with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key", "DISCORD_WEBHOOK_URL": "test-url"}):
    import news_bot


class SummarizeWithGeminiTests(unittest.TestCase):
    def test_returns_gemini_summary_when_request_succeeds(self):
        response = Mock(status_code=200)
        response.json.return_value = {
            "candidates": [{"content": {"parts": [{"text": "AI digest"}]}}]
        }

        with patch.object(news_bot.requests, "post", return_value=response) as post:
            result = news_bot.summarize_with_gemini([])

        self.assertEqual(result, "AI digest")
        post.assert_called_once()

    def test_falls_back_to_rss_titles_after_repeated_service_errors(self):
        response = Mock(status_code=503)
        items = [{"title": "News story", "link": "https://example.com/news"}]

        with (
            patch.object(news_bot.requests, "post", return_value=response) as post,
            patch.object(news_bot.time, "sleep"),
        ):
            result = news_bot.summarize_with_gemini(items)

        self.assertEqual(result, "• News story\nhttps://example.com/news")
        self.assertEqual(post.call_count, news_bot.GEMINI_MAX_ATTEMPTS)


if __name__ == "__main__":
    unittest.main()
