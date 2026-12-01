"""離線 e2e：main() 全流程（假爬蟲 + 假 Gemini + 本地假 LINE server + 暫存 archive）"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import FakeLineServer, ev

import main as main_mod

ARTICLES = [{"title": "t", "source": "iThome 即時新聞", "url": "u", "published_at": "x", "summary": ""}]
EVENTS = {"main": [ev("a", "AI"), ev("s", "Security")], "beginner": [ev("b", "DevTools")]}


class MainFlowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.archive = Path(self.tmp.name) / "archive"
        self.env = mock.patch.dict(os.environ, {
            "ARCHIVE_DIR": str(self.archive),
            "LINE_CHANNEL_ACCESS_TOKEN": "test-token",
            "LINE_TARGET_ID": "Utest",
        })
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def _run(self, *argv):
        with mock.patch.object(main_mod, "crawl_all", return_value=ARTICLES), \
             mock.patch.object(main_mod, "analyze", return_value=EVENTS), \
             mock.patch.object(sys, "argv", ["main.py", *argv]):
            with self.assertRaises(SystemExit) as cm:
                main_mod.main()
                raise SystemExit(0)
        return cm.exception.code

    def test_success_sends_line_then_archives(self):
        line = FakeLineServer(200)
        try:
            with mock.patch.dict(os.environ, {"LINE_PUSH_URL": line.url}):
                self.assertEqual(self._run(), 0)
        finally:
            line.close()
        self.assertEqual(len(line.requests), 1)
        self.assertEqual(line.requests[0]["json"]["to"], "Utest")
        files = list(self.archive.glob("*.md"))
        self.assertEqual(len(files), 1)
        text = files[0].read_text(encoding="utf-8")
        self.assertIn("今日精選", text)
        self.assertIn("https://example.com/a", text)

    def test_line_failure_does_not_archive(self):
        line = FakeLineServer(500)
        try:
            with mock.patch.dict(os.environ, {"LINE_PUSH_URL": line.url}):
                self.assertEqual(self._run(), 1)
        finally:
            line.close()
        self.assertFalse(self.archive.exists() and any(self.archive.iterdir()))

    def test_already_sent_articles_are_excluded_before_analysis(self):
        from datetime import datetime, timedelta, timezone
        from archive import save_archive
        yesterday = datetime.now(timezone.utc) - timedelta(days=1)
        save_archive({"main": [ev("old", "AI", url="https://example.com/sent")]}, self.archive, yesterday)
        crawled = [
            {"title": "sent", "source": "S", "url": "https://www.example.com/sent/?utm_source=rss", "published_at": "x", "summary": ""},
            {"title": "fresh", "source": "S", "url": "https://example.com/fresh", "published_at": "x", "summary": ""},
        ]
        with mock.patch.object(main_mod, "crawl_all", return_value=crawled), \
             mock.patch.object(main_mod, "analyze", return_value=EVENTS) as analyze, \
             mock.patch.object(sys, "argv", ["main.py", "--dry-run"]):
            with self.assertRaises(SystemExit):
                main_mod.main()
        sent_to_llm = analyze.call_args.args[0]
        self.assertEqual([a["title"] for a in sent_to_llm], ["fresh"])

    def test_dry_run_skips_archive_unless_flag(self):
        self.assertEqual(self._run("--dry-run"), 0)
        self.assertFalse(self.archive.exists())
        self.assertEqual(self._run("--dry-run", "--archive"), 0)
        self.assertEqual(len(list(self.archive.glob("*.md"))), 1)


if __name__ == "__main__":
    unittest.main()
