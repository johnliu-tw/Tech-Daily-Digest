"""
crawler.py - 通用內容抓取器，支援三種模式：
  - rss     : RSS / Atom feed（feedparser）
  - sitemap : XML sitemap，含 Google News sitemap 格式
  - web     : 通用網頁（trafilatura 自動提取，相當於瀏覽器閱讀模式）
  - juejin  : 掘金公開 JSON API（RSS 已被反爬蟲頁面取代）

日期過濾策略（多層 fallback）：
  1. Feed / sitemap 的原生時間欄位
  2. trafilatura 提取的 metadata 日期
  3. HTML 中的 JSON-LD / OpenGraph / <time> 標籤
  4. URL 中的日期樣式（/2025/02/21/、/20250221/ 等）
只精確到「日」的日期以「日」比對回溯區間（見 _in_window），
跨天重複由 main.py 依 archive/ 已推播紀錄排除。
"""

import calendar
import json
import logging
import re
import time as time_module
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime
from typing import Optional
from urllib.parse import urljoin, urlparse

import feedparser
import requests
import trafilatura
from bs4 import BeautifulSoup
from dateutil import parser as dateparser

logger = logging.getLogger(__name__)

# ── 常數 ──────────────────────────────────────────────────────────────────────

# XML sitemap namespace
NS = {
    "sm":    "http://www.sitemaps.org/schemas/sitemap/0.9",
    "news":  "http://www.google.com/schemas/sitemap-news/0.9",
    "image": "http://www.google.com/schemas/sitemap-image/1.1",
}

# URL 中常見的日期樣式，用於最後 fallback
_DATE_IN_URL = re.compile(
    r"/(\d{4})[/-](\d{2})[/-](\d{2})/"  # /2025/02/21/  or  /2025-02-21/
    r"|/(\d{8})/"                         # /20250221/
)


# ── 工具函式 ──────────────────────────────────────────────────────────────────

def _make_session(user_agent: str, timeout: int) -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": user_agent})
    s._host_last_request = {}
    s._host_intervals = {}

    def request(method, url, **kw):
        host = urlparse(url).netloc.lower()
        now = time_module.monotonic()
        ready_at = s._host_last_request.get(host, 0)
        if ready_at > now:
            time_module.sleep(ready_at - now)
        response = requests.Session.request(
            s, method, url, timeout=kw.pop("timeout", timeout), **kw
        )
        interval = s._host_intervals.get(host, 0)
        retry_after = response.headers.get("Retry-After") if response.status_code == 429 else None
        try:
            interval = max(interval, float(retry_after or 0))
        except ValueError:
            if retry_after:
                try:
                    retry_at = parsedate_to_datetime(retry_after)
                    interval = max(
                        interval,
                        (_to_utc(retry_at) - datetime.now(timezone.utc)).total_seconds(),
                    )
                except (TypeError, ValueError):
                    pass
        s._host_last_request[host] = time_module.monotonic() + interval
        return response

    s.request = request
    return s


def _to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_date_str(s: str) -> Optional[datetime]:
    """將任意日期字串解析為 UTC datetime"""
    try:
        return _to_utc(dateparser.parse(s))
    except Exception:
        return None


def _is_day_precision(dt: datetime) -> bool:
    """
    日期只精確到「日」（例如 trafilatura / sitemap lastmod / URL 只給 2026-11-30）。
    這類值解析後會是 UTC 00:00:00；若用小時精確比對，前一天的文章常會被擋掉。
    """
    return (dt.hour, dt.minute, dt.second, dt.microsecond) == (0, 0, 0, 0) \
        and dt.utcoffset() == timedelta(0)


def _in_window(pub_dt: datetime, cutoff: datetime) -> bool:
    """回溯區間判斷：精確時間用 cutoff 比對；只有日期的以「日」比對（cutoff 當天以後都收）"""
    if _is_day_precision(pub_dt):
        return pub_dt.date() >= cutoff.astimezone(timezone.utc).date()
    return pub_dt >= cutoff


def _date_from_url(url: str) -> Optional[datetime]:
    """從 URL 路徑提取日期（最後 fallback）"""
    m = _DATE_IN_URL.search(url)
    if not m:
        return None
    try:
        if m.group(1):  # /YYYY/MM/DD/ 格式
            y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        else:           # /YYYYMMDD/ 格式
            raw = m.group(4)
            y, mo, d = int(raw[:4]), int(raw[4:6]), int(raw[6:8])
        return datetime(y, mo, d, tzinfo=timezone.utc)
    except Exception:
        return None


def _extract_date_from_html(html: str, url: str) -> Optional[datetime]:
    """
    多層策略從 HTML 提取日期：
    1. JSON-LD (datePublished / dateModified)
    2. OpenGraph (article:published_time)
    3. <time datetime="..."> 標籤
    4. URL 中的日期樣式
    """
    try:
        soup = BeautifulSoup(html, "lxml")

        # 1. JSON-LD
        for tag in soup.find_all("script", type="application/ld+json"):
            try:
                data = json.loads(tag.string or "")
                if isinstance(data, list):
                    data = data[0]
                for field in ("datePublished", "dateModified", "dateCreated"):
                    if field in data:
                        dt = _parse_date_str(data[field])
                        if dt:
                            return dt
            except Exception:
                pass

        # 2. OpenGraph / meta tags
        for prop in ("article:published_time", "article:modified_time",
                     "og:updated_time", "date", "pubdate", "DC.date"):
            tag = soup.find("meta", attrs={"property": prop}) or \
                  soup.find("meta", attrs={"name": prop})
            if tag and tag.get("content"):
                dt = _parse_date_str(tag["content"])
                if dt:
                    return dt

        # 3. <time> 標籤
        for time_tag in soup.find_all("time"):
            dt_attr = time_tag.get("datetime") or time_tag.get_text(strip=True)
            if dt_attr:
                dt = _parse_date_str(dt_attr)
                if dt:
                    return dt

    except Exception:
        pass

    # 4. URL fallback
    return _date_from_url(url)


def _html_to_text(html: str, max_chars: int) -> str:
    """快速 HTML → 純文字，限制長度"""
    try:
        soup = BeautifulSoup(html, "lxml")
        return soup.get_text(" ", strip=True)[:max_chars]
    except Exception:
        return html[:max_chars]


def _extract_article_links(html: str, base_url: str, selector: Optional[str]) -> list[str]:
    """
    從列表頁找文章連結。
    - 優先使用使用者指定的 CSS selector
    - 否則用啟發式方法：找 <article>/<h2>/<h3>/<h4> 內的 <a>，
      排除導覽、footer、標籤/分類頁等雜訊連結
    """
    try:
        soup = BeautifulSoup(html, "lxml")
        if selector:
            anchors = soup.select(selector)
        else:
            # 啟發式：從語義性容器中找連結
            containers = (
                soup.find_all("article") or
                soup.select("main h2 a, main h3 a, main h4 a") or
                soup.select(".post-title a, .entry-title a, .article-title a, "
                            ".news-title a, .item-title a, h2 > a, h3 > a")
            )
            anchors = containers if selector else []
            # 若啟發式找不到，退而求其次抓全部 <a>
            if not anchors:
                anchors = soup.find_all("a", href=True)

        # 過濾並正規化 URL
        noise_patterns = re.compile(
            r"/(tag|tags|category|categories|author|page|search|login|signup"
            r"|about|contact|privacy|terms)/|#|javascript:|mailto:",
            re.I
        )
        seen, links = set(), []
        for a in anchors:
            href = (a.get("href") if hasattr(a, "get") else
                    a.get("href") if a.name == "a" else
                    a.find("a", href=True) and a.find("a")["href"])
            if not href:
                continue
            full = urljoin(base_url, str(href))
            parsed = urlparse(full)
            # 只接受 http(s)，同域或明確的文章路徑
            if parsed.scheme not in ("http", "https"):
                continue
            if noise_patterns.search(parsed.path):
                continue
            if full not in seen:
                seen.add(full)
                links.append(full)

        return links

    except Exception as e:
        logger.warning(f"連結提取失敗: {e}")
        return []


# ── RSS ───────────────────────────────────────────────────────────────────────

def _feedparser_entry_date(entry) -> Optional[datetime]:
    for attr in ("published_parsed", "updated_parsed", "created_parsed"):
        val = getattr(entry, attr, None)
        if val:
            try:
                # feedparser returns a UTC struct_time; mktime would treat it
                # as local time and shift publication dates by the host offset.
                ts = calendar.timegm(val)
                return datetime.fromtimestamp(ts, tz=timezone.utc)
            except Exception:
                pass
    for attr in ("published", "updated", "created"):
        val = getattr(entry, attr, None)
        if val:
            dt = _parse_date_str(val)
            if dt:
                return dt
    return None


def fetch_rss(source: dict, cutoff: datetime, max_per_source: int,
              max_chars: int, session: requests.Session) -> list[dict]:
    """抓取 RSS / Atom feed"""
    try:
        resp = session.get(source["url"])
        resp.raise_for_status()
        feed = feedparser.parse(resp.content)
    except Exception as e:
        logger.warning(f"[{source['name']}] RSS 抓取失敗: {e}")
        return []

    articles = []
    missing_dates = 0
    outside_window = 0
    for entry in feed.entries:
        if len(articles) >= max_per_source:
            break
        pub_dt = _feedparser_entry_date(entry)
        if pub_dt is None:
            # Some feeds omit dates. Recover one from the article page instead
            # of silently discarding a potentially new post.
            link = getattr(entry, "link", "").strip()
            if link:
                detail = _scrape_article(link, max_chars, session)
                pub_dt = detail.get("pub_dt") if detail else None
                if detail:
                    entry.summary = detail.get("summary") or getattr(entry, "summary", "")
            if pub_dt is None:
                missing_dates += 1
                continue
        if not _in_window(pub_dt, cutoff):
            outside_window += 1
            continue

        raw = ""
        if hasattr(entry, "summary"):
            raw = entry.summary
        elif hasattr(entry, "content") and entry.content:
            raw = entry.content[0].get("value", "")

        articles.append({
            "title":        getattr(entry, "title", "").strip(),
            "url":          getattr(entry, "link", source["url"]).strip(),
            "published_at": pub_dt.isoformat(),
            "summary":      _html_to_text(raw, max_chars) if raw else "",
            "source":       source["name"],
            "category":     source.get("category", "tech"),
        })

    logger.info(
        f"[{source['name']}] RSS: {len(articles)} 篇 "
        f"(feed entries={len(feed.entries)}, 超出回溯區間={outside_window}, 日期不明={missing_dates})"
    )
    return articles


# ── Sitemap ───────────────────────────────────────────────────────────────────

def _resolve_sitemaps(root_url: str, session: requests.Session) -> list[str]:
    """
    從 sitemap index 展開到所有子 sitemap URL。
    若給定 URL 本身不是 index，直接回傳。
    """
    try:
        resp = session.get(root_url)
        resp.raise_for_status()
        root = ET.fromstring(resp.content)
        tag = root.tag.lower()
        # sitemapindex 格式
        if "sitemapindex" in tag:
            return [
                loc.text.strip()
                for loc in root.iter(f"{{{NS['sm']}}}loc")
                if loc.text
            ]
    except Exception:
        pass
    return [root_url]


def fetch_sitemap(source: dict, cutoff: datetime, max_per_source: int,
                  max_chars: int, session: requests.Session) -> list[dict]:
    """
    解析 XML sitemap（支援一般格式與 Google News sitemap）
    新聞 sitemap 含精確 <news:publication_date>，準確度高。
    一般 sitemap 只有 <lastmod>（常只到「日」），以「日」比對回溯區間。

    選用設定：
      url_include : regex，只收符合的 URL（例如只要 /blog/ 底下的文章）
      url_exclude : regex，排除符合的 URL（例如 /intl/ 區域版文章）
    沒有 <news:title> 時會抓文章頁補標題與摘要（最多 max_per_source 篇）。
    """
    sitemap_urls = _resolve_sitemaps(source["url"], session)
    include = re.compile(source["url_include"]) if source.get("url_include") else None
    exclude = re.compile(source["url_exclude"]) if source.get("url_exclude") else None
    candidates = []
    sitemap_entries = 0
    outside_window = 0

    for sm_url in sitemap_urls:
        try:
            resp = session.get(sm_url)
            resp.raise_for_status()
            root = ET.fromstring(resp.content)
        except Exception as e:
            logger.warning(f"[{source['name']}] Sitemap 解析失敗 {sm_url}: {e}")
            continue

        for url_el in root.iter(f"{{{NS['sm']}}}url"):
            sitemap_entries += 1
            loc_el = url_el.find(f"{{{NS['sm']}}}loc")
            if loc_el is None or not loc_el.text:
                continue
            article_url = loc_el.text.strip()
            if urlparse(article_url).path.strip("/") == "":
                continue  # 首頁不是文章
            if include and not include.search(article_url):
                continue
            if exclude and exclude.search(article_url):
                continue

            # 嘗試取日期：Google News > lastmod > 略過
            pub_dt = None
            news_date = url_el.find(f"{{{NS['news']}}}publication_date")
            if news_date is not None and news_date.text:
                pub_dt = _parse_date_str(news_date.text)
            if pub_dt is None:
                lastmod = url_el.find(f"{{{NS['sm']}}}lastmod")
                if lastmod is not None and lastmod.text:
                    pub_dt = _parse_date_str(lastmod.text)
            if pub_dt is None:
                continue
            if not _in_window(pub_dt, cutoff):
                outside_window += 1
                continue

            news_title = url_el.find(f"{{{NS['news']}}}title")
            title = news_title.text.strip() if news_title is not None and news_title.text else ""
            candidates.append((pub_dt, article_url, title))

    # sitemap 通常不依時間排序：取最新的 max_per_source 篇
    candidates.sort(key=lambda c: c[0], reverse=True)
    articles = []
    for pub_dt, article_url, title in candidates[:max_per_source]:
        summary = ""
        if not title:
            detail = _scrape_article(article_url, max_chars, session)
            if detail:
                title = detail.get("title") or ""
                summary = detail.get("summary") or ""
        articles.append({
            "title":        title or article_url,
            "url":          article_url,
            "published_at": pub_dt.isoformat(),
            "summary":      summary,
            "source":       source["name"],
            "category":     source.get("category", "tech"),
        })

    logger.info(
        f"[{source['name']}] Sitemap: {len(articles)} 篇 "
        f"(sitemap URLs={sitemap_entries}, 區間內={len(candidates)}, 超出回溯區間={outside_window})"
    )
    return articles


# ── 掘金（官方網站使用的公開 JSON API；juejin.cn/rss 已改回傳反爬蟲頁面）──────────

JUEJIN_FEED_API = "https://api.juejin.cn/recommend_api/v1/article/recommend_all_feed?aid=2608&uuid=0"


def fetch_juejin(source: dict, cutoff: datetime, max_per_source: int,
                 max_chars: int, session: requests.Session) -> list[dict]:
    """
    抓掘金熱門文章（sort_type=3，約近 3 天熱門），保留回溯區間內的，依按讚 + 收藏排序。
    """
    payload = {
        "id_type": 2, "client_type": 2608,
        "sort_type": source.get("sort_type", 3),
        "cursor": "0", "limit": source.get("fetch_limit", 40),
    }
    try:
        resp = session.post(JUEJIN_FEED_API, json=payload)
        resp.raise_for_status()
        data = resp.json()
        if data.get("err_no") != 0:
            raise ValueError(f"err_no={data.get('err_no')} {data.get('err_msg')}")
    except Exception as e:
        logger.warning(f"[{source['name']}] 掘金 API 抓取失敗: {e}")
        return []

    items, outside_window = [], 0
    for item in data.get("data") or []:
        info = (item.get("item_info") or {}).get("article_info")
        if not info or not info.get("article_id"):
            continue  # 廣告等非文章項目
        try:
            pub_dt = datetime.fromtimestamp(int(info["ctime"]), tz=timezone.utc)
        except (KeyError, ValueError, TypeError):
            continue
        if not _in_window(pub_dt, cutoff):
            outside_window += 1
            continue
        score = int(info.get("digg_count") or 0) + int(info.get("collect_count") or 0)
        items.append((score, pub_dt, info))

    items.sort(key=lambda t: t[0], reverse=True)
    articles = [{
        "title":        info.get("title", "").strip(),
        "url":          f"https://juejin.cn/post/{info['article_id']}",
        "published_at": pub_dt.isoformat(),
        "summary":      (info.get("brief_content") or "")[:max_chars],
        "source":       source["name"],
        "category":     source.get("category", "tech"),
    } for _, pub_dt, info in items[:max_per_source]]

    logger.info(
        f"[{source['name']}] Juejin: {len(articles)} 篇 "
        f"(API items={len(data.get('data') or [])}, 超出回溯區間={outside_window})"
    )
    return articles


# ── Web（通用網頁爬取）────────────────────────────────────────────────────────

def _scrape_article(url: str, max_chars: int,
                    session: requests.Session) -> Optional[dict]:
    """
    抓取單篇文章頁面，使用 trafilatura 提取正文 + metadata。
    trafilatura 實作了 Mozilla Readability 演算法，能處理大多數文章網頁。
    回傳 None 表示無法提取有效內容。
    """
    try:
        resp = session.get(url)
        resp.raise_for_status()
        html = resp.text
    except Exception as e:
        logger.debug(f"  文章抓取失敗 {url}: {e}")
        return None

    # trafilatura 提取（JSON 格式取得 metadata）
    raw_json = trafilatura.extract(
        html,
        url=url,
        output_format="json",
        with_metadata=True,         # trafilatura 2.x API（舊版為 include_metadata）
        include_comments=False,
        no_fallback=False,
        favor_recall=True,          # 提高召回率，適合部落格頁面
    )
    if raw_json:
        try:
            data = json.loads(raw_json)
            title   = data.get("title") or ""
            text    = (data.get("text") or "")[:max_chars]
            date_str = data.get("date") or ""
            pub_dt  = _parse_date_str(date_str) if date_str else None
        except Exception:
            title, text, pub_dt = "", "", None
    else:
        # trafilatura 提取失敗，退回到 BeautifulSoup
        title = ""
        text  = _html_to_text(html, max_chars)
        pub_dt = None

    # 日期再 fallback 到 HTML 解析
    if pub_dt is None:
        pub_dt = _extract_date_from_html(html, url)

    return {
        "title":    title,
        "url":      url,
        "pub_dt":   pub_dt,
        "summary":  text,
    }


def fetch_web(source: dict, cutoff: datetime, max_per_source: int,
              max_chars: int, session: requests.Session) -> list[dict]:
    """
    通用網頁爬取：
    1. 抓取列表頁，提取文章連結
    2. 逐篇抓取，用 trafilatura 提取內容與日期
    3. 依時間過濾（回溯區間內）
    """
    selector    = source.get("article_selector")
    max_to_check = source.get("max_articles", max_per_source * 3)

    # Step 1: 抓列表頁
    try:
        resp = session.get(source["url"])
        resp.raise_for_status()
        listing_html = resp.text
    except Exception as e:
        logger.warning(f"[{source['name']}] 列表頁抓取失敗: {e}")
        return []

    links = _extract_article_links(listing_html, source["url"], selector)
    logger.debug(f"[{source['name']}] 找到 {len(links)} 個候選連結")

    # Step 2 & 3: 逐篇抓取並過濾
    articles = []
    checked  = 0
    outside_window = 0
    missing_dates = 0

    for link in links:
        if len(articles) >= max_per_source:
            break
        if checked >= max_to_check:
            break
        checked += 1

        result = _scrape_article(link, max_chars, session)
        if result is None:
            continue

        pub_dt = result["pub_dt"]

        # 若完全找不到日期，策略：保留文章讓 Claude 判斷（標記為 unknown）
        if pub_dt is None:
            logger.debug(f"  [日期不明] {result['title'] or link}")
            missing_dates += 1
            pub_dt_str = "unknown"
        elif not _in_window(pub_dt, cutoff):
            outside_window += 1
            continue
        else:
            pub_dt_str = pub_dt.isoformat()

        title = result["title"] or link
        articles.append({
            "title":        title.strip(),
            "url":          link,
            "published_at": pub_dt_str,
            "summary":      result["summary"],
            "source":       source["name"],
            "category":     source.get("category", "tech"),
        })

        # 禮貌性延遲，避免對目標網站造成壓力
        time_module.sleep(0.5)

    logger.info(
        f"[{source['name']}] Web: 檢查 {checked} 篇，收錄 {len(articles)} 篇 "
        f"(超出回溯區間={outside_window}, 日期不明={missing_dates})"
    )
    return articles


# ── 主入口 ────────────────────────────────────────────────────────────────────

def crawl_all(sources_config: dict, settings: dict) -> list[dict]:
    """
    依 sources.json 設定，分派到對應爬取策略，回傳合併文章列表。
    """
    cfg            = settings.get("crawler", {})
    lookback_hours = cfg.get("lookback_hours", 36)
    max_per_source = cfg.get("max_articles_per_source", 5)
    max_chars      = cfg.get("max_content_chars", 500)
    timeout        = cfg.get("request_timeout", 15)
    user_agent     = cfg.get("user_agent", "TechCrawlerBot/1.0")

    cutoff  = datetime.now(tz=timezone.utc) - timedelta(hours=lookback_hours)
    session = _make_session(user_agent, timeout)

    dispatch = {
        "rss":     fetch_rss,
        "sitemap": fetch_sitemap,
        "web":     fetch_web,
        "juejin":  fetch_juejin,
    }

    all_articles = []
    for source in sources_config.get("sources", []):
        # 跳過純文件欄位（_section, _doc 開頭的 key-only 物件）
        if "url" not in source or "name" not in source:
            continue

        src_type = source.get("type", "rss")
        host = urlparse(source["url"]).netloc.lower()
        interval = source.get("request_interval_seconds", 0)
        if interval:
            session._host_intervals[host] = max(
                session._host_intervals.get(host, 0), interval
            )
        fetcher  = dispatch.get(src_type)

        if fetcher is None:
            logger.warning(f"[{source['name']}] 未知 type: {src_type}，跳過")
            continue

        try:
            articles = fetcher(
                source=source,
                cutoff=cutoff,
                max_per_source=max_per_source,
                max_chars=max_chars,
                session=session,
            )
            all_articles.extend(articles)
        except Exception as e:
            logger.error(f"[{source['name']}] 爬取例外: {e}", exc_info=True)

    logger.info(f"共抓取 {len(all_articles)} 篇文章（來自 {len(sources_config.get('sources', []))} 個來源）")
    return all_articles
