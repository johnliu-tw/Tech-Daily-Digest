import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from tests.helpers import ev

from archive import save_archive


class ArchiveTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "archive"

    def tearDown(self):
        self.tmp.cleanup()

    def test_monthly_file_uses_taiwan_date(self):
        # 2026-11-30 17:00 UTC = 2026-12-01 01:00 台灣時間 → 應存進 2026-12.md
        events = {"main": [ev("Hello [x]", "AI")], "beginner": [ev("b", "DevTools")]}
        path = save_archive(events, self.dir, datetime(2026, 11, 30, 17, 0, tzinfo=timezone.utc))
        self.assertEqual(path.name, "2026-12.md")
        text = path.read_text(encoding="utf-8")
        self.assertIn("## 2026-12-01", text)
        self.assertIn("### 今日精選", text)
        self.assertIn("### 新手友善", text)
        self.assertIn("[Hello \\[x\\]](https://example.com/Hello [x])", text)

    def test_appends_days_newest_first_and_rerun_is_idempotent(self):
        d1 = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
        d2 = datetime(2026, 12, 2, 0, 0, tzinfo=timezone.utc)
        save_archive({"main": [ev("day1", "AI")]}, self.dir, d1)
        save_archive({"main": [ev("day2-v1", "AI")]}, self.dir, d2)
        save_archive({"main": [ev("day2-v2", "Cloud")]}, self.dir, d2)  # 同日重跑
        text = (self.dir / "2026-12.md").read_text(encoding="utf-8")
        self.assertEqual(text.count("## 2026-12-02"), 1)
        self.assertNotIn("day2-v1", text)
        self.assertLess(text.index("## 2026-12-02"), text.index("## 2026-12-01"))
        self.assertTrue(text.startswith("# Tech Daily Digest — 2026-12"))

    def test_new_month_new_file(self):
        save_archive({"main": [ev("nov", "AI")]}, self.dir, datetime(2026, 11, 15, tzinfo=timezone.utc))
        save_archive({"main": [ev("dec", "AI")]}, self.dir, datetime(2026, 12, 15, tzinfo=timezone.utc))
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["2026-11.md", "2026-12.md"])


if __name__ == "__main__":
    unittest.main()


class SentUrlsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_normalize_url(self):
        from archive import normalize_url
        self.assertEqual(
            normalize_url("https://www.InfoQ.com/news/2026/11/x/?utm_campaign=a&utm_source=b#top"),
            normalize_url("https://infoq.com/news/2026/11/x"),
        )
        self.assertNotEqual(normalize_url("https://a.com/p?id=1"), normalize_url("https://a.com/p?id=2"))

    def test_loads_recent_days_across_months_excluding_today(self):
        from archive import load_sent_urls, normalize_url
        at = lambda y, m, d: datetime(y, m, d, 1, tzinfo=timezone.utc)
        save_archive({"main": [ev("nov28", "AI", url="https://a.com/nov28?utm_source=x")]}, self.dir, at(2026, 11, 28))
        save_archive({"main": [ev("nov01", "AI", url="https://a.com/nov01")]}, self.dir, at(2026, 11, 1))
        save_archive({"main": [ev("dec01", "AI", url="https://a.com/dec01")],
                      "beginner": [ev("b", "DevTools", url="https://a.com/dec01-b")]}, self.dir, at(2026, 12, 1))
        save_archive({"main": [ev("today", "AI", url="https://a.com/today")]}, self.dir, at(2026, 12, 2))

        urls = load_sent_urls(self.dir, days=14, now=at(2026, 12, 2))
        self.assertIn(normalize_url("https://a.com/nov28"), urls)
        self.assertIn(normalize_url("https://a.com/dec01"), urls)
        self.assertIn(normalize_url("https://a.com/dec01-b"), urls)
        self.assertNotIn(normalize_url("https://a.com/nov01"), urls)   # 超過 14 天
        self.assertNotIn(normalize_url("https://a.com/today"), urls)   # 今天重跑不該被排除

    def test_missing_dir(self):
        from archive import load_sent_urls
        self.assertEqual(load_sent_urls(self.dir / "nope"), set())
