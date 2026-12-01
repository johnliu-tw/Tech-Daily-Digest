"""
analyzer.py - 使用 Gemini API 分析文章，同時選出「今日精選」與「新手友善」兩區塊
成本優化：
  - 單次 API 呼叫同時產出兩個區塊
  - response_mime_type="application/json" 強制 JSON 輸出，省去解析錯誤重試成本
"""

import json
import logging
import time
from collections import Counter

from google import genai
from google.genai import types

logger = logging.getLogger(__name__)

# Prompt 不需要再叮嚀「輸出合法 JSON、不要加 code block」
# 因為 response_mime_type 會強制保證輸出格式
PROMPT_TEMPLATE = """你是一位技術新聞編輯，需要為兩種不同讀者整理每日科技摘要。
以下是過去 {lookback_hours} 小時內從各科技媒體抓取的文章列表（JSON 格式）。
注意：部分文章的 published_at 標記為 "unknown"，請根據內容判斷是否為近期事件。

請產出兩個區塊：

【區塊 A — 今日精選 {top_n} 則】
目標讀者：資深技術人員 / 技術決策者
從所有文章中選出影響最廣、最值得關注的 {top_n} 則事件，涵蓋面要平衡，可選主題：
- AI / ML 重大進展或產品發布
- 雲端、平台、開發工具的重要更新
- 軟體工程實務、架構、資料庫、效能等技術深度內容
- 影響開發生態的開源動態
- 資安重大事件

主題平衡規則（重要）：
- 每個 category 最多 {max_per_category} 則；Security 最多 {max_security} 則
- 盡量涵蓋至少 {min_categories} 種不同 category
- Security 只收「影響面極廣」的事件：大量使用的軟體/平台的重大漏洞、大規模資料外洩、
  影響整個開發生態的供應鏈攻擊。一般的 CVE 通報、CISA KEV 清單更新、單一惡意程式／
  釣魚／勒索活動分析、地區性資安新聞，一律不選
- 同一事件只選一則，同一來源盡量不超過 3 則

另外提供「reserve」備選 {reserve_n} 則（非 Security、不得與 main / beginner 重複），
當 main 因規則被調整時用來遞補，依推薦度排序。

【區塊 B — 新手友善 最多 {beginner_n} 則】
目標讀者：0-4 年經驗工程師
從剩餘文章（不得與區塊 A 重複）中選出最多 {beginner_n} 則，優先四大方向：
1. 基礎觀念 / 工具教學：入門級技術文章、框架或工具的 how-to、最佳實踐
2. 熱門技術的淺顯解讀：把 AI、Cloud 等當紅主題用初階可理解的角度介紹
3. 開源專案 / 新工具介紹：實用 side-project、小工具、生產力類分享
4. 職涯 / 學習導向：學習資源、職涯成長、轉職、面試、軟技能
排除：
- 過於 niche 或需要深厚背景的研究性 paper
- 純產業新聞、併購、融資消息
- 技術決策層級的深度分析（那些屬於區塊 A）

**寧缺勿濫**：若當日找不到 {beginner_n} 篇真正適合初階工程師的文章，
回少於 {beginner_n} 篇（甚至空陣列 []）也可以，請勿硬湊。

摘要寫作原則（兩區塊皆適用）：
- 直接說明「發生了什麼」和「為什麼重要」
- 客觀、精簡，不加說教或建議行動
- 100 字以內，繁體中文

輸出為 JSON object，格式：
{{
  "main": [
    {{
      "rank": 1,
      "title": "事件標題（繁體中文，英文標題請翻譯）",
      "summary": "摘要（100 字內，繁體中文）",
      "url": "原文連結（保持原始 URL，不要修改）",
      "source": "來源媒體名稱",
      "category": "AI / Cloud / Security / DevTools / Engineering / Open Source / Platform / Other（只能擇一）"
    }}
  ],
  "reserve": [
    {{
      "rank": 1,
      "title": "...",
      "summary": "...",
      "url": "...",
      "source": "...",
      "category": "..."
    }}
  ],
  "beginner": [
    {{
      "rank": 1,
      "title": "...",
      "summary": "...",
      "url": "...",
      "source": "...",
      "category": "..."
    }}
  ]
}}

以下是文章資料：
{articles_json}
"""


CATEGORIES = ["AI", "Cloud", "Security", "DevTools", "Engineering", "Open Source", "Platform", "Other"]
_CATEGORY_LOOKUP = {c.lower(): c for c in CATEGORIES}


def normalize_category(raw) -> str:
    """把 'AI / ML'、'Security / AI' 等混合值收斂成單一標準 category（取第一個可辨識的）"""
    for part in str(raw or "").split("/"):
        hit = _CATEGORY_LOOKUP.get(part.strip().lower())
        if hit:
            return hit
    return "Other"


def rebalance_main(
    main: list,
    reserve: list,
    top_n: int,
    max_per_category: int,
    max_security: int,
) -> list:
    """
    以程式強制執行主題平衡（LLM 不一定會守 prompt 規則）：
      1. 依序收 main，超過 category 上限者先擱置
      2. 用 reserve 遞補
      3. 仍不足時，用擱置的「非 Security」項目補滿
    回傳重新編號 rank 的列表。
    """
    def cap(cat: str) -> int:
        return max_security if cat == "Security" else max_per_category

    picked, deferred = [], []
    counts: Counter = Counter()
    seen_urls = set()

    def try_add(e: dict, enforce_cap: bool = True) -> bool:
        url = e.get("url", "")
        if url and url in seen_urls:
            return False
        cat = e["category"]
        if enforce_cap and counts[cat] >= cap(cat):
            return False
        picked.append(e)
        counts[cat] += 1
        if url:
            seen_urls.add(url)
        return True

    for e in main:
        if len(picked) >= top_n:
            break
        if not try_add(e):
            deferred.append(e)
    for e in reserve:
        if len(picked) >= top_n:
            break
        try_add(e)
    for e in deferred:
        if len(picked) >= top_n:
            break
        if e["category"] != "Security":
            try_add(e, enforce_cap=False)

    return [{**e, "rank": i} for i, e in enumerate(picked, 1)]


def _build_articles_payload(articles: list[dict]) -> str:
    """將文章精簡化後序列化，只保留分析所需欄位以減少 token"""
    slim = [
        {
            "title":        a.get("title", ""),
            "source":       a.get("source", ""),
            "url":          a.get("url", ""),
            "published_at": a.get("published_at", "unknown"),
            "summary":      a.get("summary", "")[:400],
        }
        for a in articles
    ]
    return json.dumps(slim, ensure_ascii=False)


def analyze(articles: list[dict], settings: dict) -> dict:
    """
    呼叫 Gemini API，回傳 {"main": [...], "beginner": [...]} 兩區塊結構
    """
    if not articles:
        logger.warning("沒有文章可分析")
        return {"main": [], "beginner": []}

    gemini_cfg = settings.get("gemini", {})
    api_key    = gemini_cfg.get("api_key", "")
    model      = gemini_cfg.get("model", "gemini-2.0-flash")
    output_cfg = settings.get("output", {})
    top_n      = output_cfg.get("top_events", 7)
    beginner_n = output_cfg.get("top_beginner_events", 3)
    balance    = output_cfg.get("balance", {})
    max_per_category = balance.get("max_per_category", 3)
    max_security     = balance.get("max_security", 2)
    min_categories   = balance.get("min_categories", 4)
    reserve_n        = balance.get("reserve_events", 4)

    client = genai.Client(api_key=api_key)

    articles_json = _build_articles_payload(articles)
    prompt        = PROMPT_TEMPLATE.format(
        articles_json=articles_json,
        top_n=top_n,
        beginner_n=beginner_n,
        max_per_category=max_per_category,
        max_security=max_security,
        min_categories=min_categories,
        reserve_n=reserve_n,
        lookback_hours=settings.get("crawler", {}).get("lookback_hours", 36),
    )

    logger.info(f"呼叫 Gemini API（model={model}，文章數={len(articles)}）")

    # 503 過載時自動 retry（preview model 常見）
    last_err = None
    for attempt in range(1, 4):
        try:
            response = client.models.generate_content(
                model=model,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    max_output_tokens=8192,
                    temperature=1.0,
                ),
            )
            last_err = None
            break
        except Exception as e:
            last_err = e
            if "503" in str(e) and attempt < 3:
                wait = attempt * 15
                logger.warning(f"Gemini 503 過載，{wait} 秒後重試（第 {attempt}/3 次）...")
                time.sleep(wait)
            else:
                logger.error(f"Gemini API 呼叫失敗: {e}")
                raise

    if last_err:
        raise last_err

    # thinking model 的回應會帶有 thought_signature parts，
    # 只取 text parts 的串接結果
    raw = ""
    for part in response.candidates[0].content.parts:
        if hasattr(part, "text") and part.text:
            raw += part.text

    try:
        result = json.loads(raw)
        if not isinstance(result, dict):
            raise ValueError(f"回應不是 JSON object，收到: {type(result)}")
        if "main" not in result or "beginner" not in result:
            raise ValueError(f"回應缺少 main 或 beginner 欄位，實際 keys: {list(result.keys())}")
        if not isinstance(result["main"], list) or not isinstance(result["beginner"], list):
            raise ValueError("main / beginner 必須是陣列")
        reserve = result.get("reserve") or []
        if not isinstance(reserve, list):
            reserve = []
        result["main"]     = [e for e in result["main"] if isinstance(e, dict)]
        result["beginner"] = [e for e in result["beginner"] if isinstance(e, dict)]
        reserve            = [e for e in reserve if isinstance(e, dict)]
        for item in result["main"] + reserve + result["beginner"]:
            item["category"] = normalize_category(item.get("category"))
        before = Counter(e["category"] for e in result["main"])
        result["main"] = rebalance_main(
            result["main"], reserve, top_n, max_per_category, max_security
        )
        after = Counter(e["category"] for e in result["main"])
        if before != after:
            logger.info(f"主題平衡調整：{dict(before)} → {dict(after)}")
        result["beginner"] = result["beginner"][:beginner_n]
        result.pop("reserve", None)
    except (json.JSONDecodeError, ValueError) as e:
        logger.error(f"JSON 解析失敗: {e}\n原始回應:\n{raw}")
        raise

    # 記錄 token 用量
    usage = response.usage_metadata
    logger.info(
        f"Token 用量 — 輸入: {usage.prompt_token_count}, "
        f"輸出: {usage.candidates_token_count}, "
        f"合計: {usage.total_token_count}"
    )
    logger.info(f"選出 main={len(result['main'])} 則、beginner={len(result['beginner'])} 則")

    return result
