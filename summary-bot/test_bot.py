import os
import unittest
from unittest.mock import Mock, patch

with patch.dict(os.environ, TELEGRAM_BOT_TOKEN="test", SUMMARY_API_KEY="test"):
    import bot


class SummaryTests(unittest.TestCase):
    def test_short_and_exact_limit(self):
        for text in ("short", "x" * 4096):
            self.assertEqual(list(bot.split_message(text)), [text])

    def test_long_summaries(self):
        for length in (4961, 5367):
            first = "a" * 3000
            second = "link " + "b" * (length - 3007)
            text = first + "\n\n" + second
            self.assertEqual(len(text), length)
            self.assertEqual(list(bot.split_message(text)), [first, second])

    def test_line_and_word_boundaries(self):
        for separator in ("\n", " "):
            parts = ["a" * 3500, "b" * 700]
            self.assertEqual(list(bot.split_message(separator.join(parts))), parts)

    def test_unbroken_unicode(self):
        text = "\U0001f600" * 8300
        parts = list(bot.split_message(text))
        self.assertEqual("".join(parts), text)
        self.assertTrue(all(0 < len(part) <= 4096 for part in parts))

    @patch("bot.time.sleep")
    @patch("bot.requests.post")
    def test_only_failed_part_retried_as_plain_text(self, post, sleep):
        failed = Mock()
        failed.raise_for_status.side_effect = bot.requests.HTTPError()
        post.side_effect = [Mock(), failed, Mock()]
        first = "a" * 4096
        bot.send_message(42, first + "\n\nend")
        payloads = [call.kwargs["json"] for call in post.call_args_list]
        self.assertEqual([p["text"] for p in payloads], [first, "end", "end"])
        self.assertEqual([p.get("parse_mode") for p in payloads], ["Markdown", "Markdown", None])
        sleep.assert_called_once_with(1)
