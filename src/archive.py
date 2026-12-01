"""
archive.py - 將每日成功推播到 LINE 的文章存檔到 repo，按月份分檔

輸出：archive/YYYY-MM.md
  - 每天一個 `## YYYY-MM-DD` 區段，新的日期排在最上面
  - 同一天重跑時會覆蓋當天區段（idempotent），不會重複
日期以台灣時間（UTC+8）為準，與推播時間一致。
"""

import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

TW_TZ = timezone(timedelta(hours=8))
_DAY_HEADER = re.compile(r"^## (\d{4}-\d{2}-\d{2})\s*$", re.M)


def _md_escape(text: str) -> str:
    return str(text or "").replace("\n", " ").replace("[", "\\[").replace("]", "\\]").strip()


def _render_items(items: list) -> list:
    lines = []
    for i, e in enumerate(items, 1):
        title = _md_escape(e.get("title", "N/A"))
        url = str(e.get("url", "")).strip()
        head = f"[{title}]({url})" if url else title
        lines.append(f"{i}. **[{e.get('category', 'Other')}]** {head}")
        meta = []
        if e.get("summary"):
            meta.append(_md_escape(e["summary"]))
        if e.get("source"):
            meta.append(f"_via {_md_escape(e['source'])}_")
        if meta:
            lines.append(f"   {' — '.join(meta)}")
    return lines


def render_day(date_str: str, events: dict) -> str:
    lines = [f"## {date_str}", ""]
    main_items = events.get("main") or []
    beginner_items = events.get("beginner") or []
    if main_items:
        lines += ["### 今日精選", ""] + _render_items(main_items) + [""]
    if beginner_items:
        lines += ["### 新手友善", ""] + _render_items(beginner_items) + [""]
    return "\n".join(lines).rstrip() + "\n"


def _split_days(body: str) -> dict:
    """把月檔內容拆成 {date: section_text}"""
    days = {}
    matches = list(_DAY_HEADER.finditer(body))
    for idx, m in enumerate(matches):
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(body)
        days[m.group(1)] = body[m.start():end].rstrip() + "\n"
    return days


def save_archive(events: dict, archive_dir: Path, now: Optional[datetime] = None) -> Path:
    """寫入（或更新）當月存檔，回傳檔案路徑"""
    now = (now or datetime.now(tz=timezone.utc)).astimezone(TW_TZ)
    date_str = now.strftime("%Y-%m-%d")
    month_str = now.strftime("%Y-%m")

    archive_dir = Path(archive_dir)
    archive_dir.mkdir(parents=True, exist_ok=True)
    path = archive_dir / f"{month_str}.md"

    days = _split_days(path.read_text(encoding="utf-8")) if path.exists() else {}
    days[date_str] = render_day(date_str, events)

    header = f"# Tech Daily Digest — {month_str}\n\n"
    body = "\n".join(days[d] for d in sorted(days, reverse=True))
    path.write_text(header + body, encoding="utf-8")

    logger.info(f"已存檔 {date_str} 到 {path}")
    return path
