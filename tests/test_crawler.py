import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import tests.helpers  # noqa: F401  (加入 src 路徑)
import crawler

UTC = timezone.utc


class FakeResp:
    def __init__(self, body=b"", status=200, payload=None):
        self.content = body if isinstance(body, bytes) else body.encode()
        self.text = self.content.decode()
        self.status_code = status
        self._payload = payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def get(self, url, **kw):
        self.calls.append(("GET", url))
        return self.routes[url]

    def post(self, url, **kw):
        self.calls.append(("POST", url, kw.get("json")))
        return self.routes[url]


class WindowTest(unittest.TestCase):
    # 實際情境：Actions 約 UTC 05:00 才開始跑，cutoff = 前一天 05:00 UTC
    CUTOFF = datetime(2026, 12, 1, 5, 0, tzinfo=UTC)

    def test_day_precision_detection(self):
        self.assertTrue(crawler._is_day_precision(crawler._parse_date_str("2026-11-30")))
        self.assertFalse(crawler._is_day_precision(crawler._parse_date_str("2026-11-30T09:15:00Z")))
        # 台灣午夜不是 UTC 午夜，視為精確時間
        self.assertFalse(crawler._is_day_precision(crawler._parse_date_str("2026-11-30T00:00:00+08:00")))

    def test_date_only_compared_by_day(self):
        self.assertTrue(crawler._in_window(datetime(2026, 12, 1, tzinfo=UTC), self.CUTOFF))   # 以前會被擋
        self.assertTrue(crawler._in_window(datetime(2026, 12, 2, tzinfo=UTC), self.CUTOFF))
        self.assertFalse(crawler._in_window(datetime(2026, 11, 30, tzinfo=UTC), self.CUTOFF))

    def test_precise_time_uses_cutoff(self):
        self.assertFalse(crawler._in_window(datetime(2026, 12, 1, 4, 59, tzinfo=UTC), self.CUTOFF))
        self.assertTrue(crawler._in_window(datetime(2026, 12, 1, 5, 1, tzinfo=UTC), self.CUTOFF))


SITEMAP = """<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>https://blog.example.com/</loc><lastmod>2026-12-01</lastmod></url>
  <url><loc>https://blog.example.com/old-post/</loc><lastmod>2026-11-20</lastmod></url>
  <url><loc>https://blog.example.com/post-a/</loc><lastmod>2026-11-30</lastmod></url>
  <url><loc>https://blog.example.com/post-b/</loc><lastmod>2026-12-01</lastmod></url>
  <url><loc>https://blog.example.com/tag/x/</loc><lastmod>2026-12-01</lastmod></url>
  <url><loc>https://blog.example.com/intl/el/post-c/</loc><lastmod>2026-12-01</lastmod></url>
</urlset>"""


class SitemapTest(unittest.TestCase):
    def test_newest_first_skips_root_and_fills_title(self):
        sess = FakeSession({"https://blog.example.com/sitemap.xml": FakeResp(SITEMAP)})
        detail = lambda url, max_chars, session: {"title": f"T:{url[-7:-1]}", "summary": "S", "pub_dt": None}
        src = {"name": "Ex", "url": "https://blog.example.com/sitemap.xml", "type": "sitemap",
               "url_include": r"/post-", "url_exclude": r"/intl/"}
        with mock.patch.object(crawler, "_scrape_article", side_effect=detail):
            arts = crawler.fetch_sitemap(src, datetime(2026, 11, 30, 6, tzinfo=UTC), 5, 100, sess)
        self.assertEqual([a["url"] for a in arts],
                         ["https://blog.example.com/post-b/", "https://blog.example.com/post-a/"])
        self.assertEqual(arts[0]["title"], "T:post-b")
        self.assertEqual(arts[0]["summary"], "S")


class JuejinTest(unittest.TestCase):
    def test_filters_window_and_sorts_by_engagement(self):
        now = datetime(2026, 12, 1, 12, tzinfo=UTC)
        ts = lambda h: str(int((now - timedelta(hours=h)).timestamp()))
        payload = {"err_no": 0, "data": [
            {"item_info": {"article_info": {"article_id": "1", "ctime": ts(2), "title": "低互動", "digg_count": 1, "collect_count": 0, "brief_content": "b1"}}},
            {"item_info": {"article_info": {"article_id": "2", "ctime": ts(5), "title": "高互動", "digg_count": 30, "collect_count": 20, "brief_content": "b2"}}},
            {"item_info": {"article_info": {"article_id": "3", "ctime": ts(50), "title": "太舊", "digg_count": 99, "collect_count": 99}}},
            {"item_info": {"advert_info": {"title": "廣告"}}},
        ]}
        sess = FakeSession({crawler.JUEJIN_FEED_API: FakeResp(payload=payload)})
        arts = crawler.fetch_juejin({"name": "掘金", "url": "https://juejin.cn/"}, now - timedelta(hours=24), 5, 100, sess)
        self.assertEqual([a["title"] for a in arts], ["高互動", "低互動"])
        self.assertEqual(arts[0]["url"], "https://juejin.cn/post/2")
        self.assertEqual(sess.calls[0][2]["sort_type"], 3)

    def test_api_error_returns_empty(self):
        sess = FakeSession({crawler.JUEJIN_FEED_API: FakeResp(payload={"err_no": 1, "err_msg": "x"})})
        self.assertEqual(crawler.fetch_juejin({"name": "掘金", "url": "u"}, datetime.now(UTC), 5, 100, sess), [])


RSS_DATE_ONLY = """<?xml version="1.0"?><rss version="2.0"><channel><title>x</title>
<item><title>yesterday</title><link>https://x.com/y</link><pubDate>Tue, 01 Dec 2026 00:00:00 +0000</pubDate></item>
<item><title>old</title><link>https://x.com/o</link><pubDate>Mon, 30 Nov 2026 00:00:00 +0000</pubDate></item>
</channel></rss>"""


class RssTest(unittest.TestCase):
    def test_date_only_feed_entries(self):
        sess = FakeSession({"https://x.com/feed": FakeResp(RSS_DATE_ONLY)})
        arts = crawler.fetch_rss({"name": "X", "url": "https://x.com/feed"},
                                 datetime(2026, 12, 1, 5, tzinfo=UTC), 5, 100, sess)
        self.assertEqual([a["title"] for a in arts], ["yesterday"])


if __name__ == "__main__":
    unittest.main()
