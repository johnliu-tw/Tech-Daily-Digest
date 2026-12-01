import json
import unittest
from collections import Counter
from types import SimpleNamespace
from unittest import mock

from tests.helpers import ev

import analyzer
from analyzer import normalize_category, rebalance_main


class NormalizeCategoryTest(unittest.TestCase):
    def test_mixed_values_collapse(self):
        self.assertEqual(normalize_category("AI / ML"), "AI")
        self.assertEqual(normalize_category("Security / AI"), "Security")
        self.assertEqual(normalize_category("Platform / Open Source"), "Platform")
        self.assertEqual(normalize_category("open source"), "Open Source")
        self.assertEqual(normalize_category("職涯 / 學習導向"), "Other")
        self.assertEqual(normalize_category(None), "Other")


class RebalanceTest(unittest.TestCase):
    def test_caps_security_and_backfills_from_reserve(self):
        # 重現歷史上常見情況：7 則裡 4 則資安
        main = [ev("s1", "Security"), ev("a1", "AI"), ev("s2", "Security"), ev("s3", "Security"),
                ev("c1", "Cloud"), ev("s4", "Security"), ev("p1", "Platform")]
        reserve = [ev("d1", "DevTools"), ev("e1", "Engineering"), ev("o1", "Open Source")]
        out = rebalance_main(main, reserve, top_n=7, max_per_category=3, max_security=2)
        cats = Counter(e["category"] for e in out)
        self.assertEqual(len(out), 7)
        self.assertEqual(cats["Security"], 2)
        self.assertEqual([e["rank"] for e in out], list(range(1, 8)))
        # 原本 main 的排序保留在前
        self.assertEqual([e["title"] for e in out[:5]], ["s1", "a1", "s2", "c1", "p1"])

    def test_no_change_when_balanced(self):
        main = [ev(f"x{i}", c) for i, c in enumerate(["AI", "Cloud", "Security", "DevTools", "AI"])]
        out = rebalance_main(main, [ev("r", "Other")], top_n=5, max_per_category=3, max_security=2)
        self.assertEqual([e["title"] for e in out], [e["title"] for e in main])

    def test_non_security_overflow_used_when_reserve_short(self):
        main = [ev(f"a{i}", "AI") for i in range(5)] + [ev("s1", "Security"), ev("s2", "Security"), ev("s3", "Security")]
        out = rebalance_main(main, [], top_n=7, max_per_category=3, max_security=2)
        cats = Counter(e["category"] for e in out)
        self.assertEqual(len(out), 7)
        self.assertEqual(cats["Security"], 2)  # Security 上限是硬限制
        self.assertEqual(cats["AI"], 5)        # 其他類別不足時可放寬

    def test_dedup_by_url(self):
        main = [ev("a", "AI", url="u1"), ev("b", "Cloud", url="u1")]
        out = rebalance_main(main, [ev("c", "Cloud", url="u2")], top_n=2, max_per_category=3, max_security=2)
        self.assertEqual([e["url"] for e in out], ["u1", "u2"])


def _fake_response(payload: dict):
    part = SimpleNamespace(text=json.dumps(payload, ensure_ascii=False))
    return SimpleNamespace(
        candidates=[SimpleNamespace(content=SimpleNamespace(parts=[part]))],
        usage_metadata=SimpleNamespace(prompt_token_count=1, candidates_token_count=1, total_token_count=2),
    )


class AnalyzeTest(unittest.TestCase):
    SETTINGS = {"gemini": {"api_key": "k", "model": "m"}, "output": {"top_events": 7}}

    def _run(self, payload):
        client = mock.MagicMock()
        client.models.generate_content.return_value = _fake_response(payload)
        with mock.patch.object(analyzer.genai, "Client", return_value=client):
            result = analyzer.analyze([{"title": "t", "source": "s", "url": "u"}], self.SETTINGS)
        prompt = client.models.generate_content.call_args.kwargs["contents"]
        return result, prompt

    def test_enforces_balance_on_model_output(self):
        payload = {
            "main": [ev("s1", "Security"), ev("s2", "Security / AI"), ev("s3", "Security"),
                     ev("a1", "AI / ML"), ev("c1", "Cloud"), ev("s4", "Security"), ev("p1", "Platform")],
            "reserve": [ev("d1", "DevTools"), ev("e1", "Engineering")],
            "beginner": [ev("b1", "DevTools")],
        }
        result, prompt = self._run(payload)
        cats = Counter(e["category"] for e in result["main"])
        self.assertEqual(len(result["main"]), 7)
        self.assertEqual(cats["Security"], 2)
        self.assertNotIn("reserve", result)
        self.assertEqual(result["main"][2]["category"], "AI")
        self.assertIn("Security 最多 2 則", prompt)
        self.assertIn("reserve", prompt)

    def test_missing_reserve_is_tolerated(self):
        payload = {"main": [ev("a", "AI"), ev("c", "Cloud")], "beginner": []}
        result, _ = self._run(payload)
        self.assertEqual([e["title"] for e in result["main"]], ["a", "c"])


if __name__ == "__main__":
    unittest.main()
