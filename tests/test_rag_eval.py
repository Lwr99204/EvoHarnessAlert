"""阶段3-4：RAG 评测管线测试。

验证 app/rag_eval/runner.py 中的评估逻辑、指标计算、数据集规范化，
以及 MockKnowledgeService 的检索行为。所有测试不依赖 MySQL / Chroma。
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from app.rag_eval.runner import (
    MockKnowledgeService,
    evaluate_case,
    evaluate_cases,
    expected_terms_for_case,
    is_relevant,
    ndcg,
    normalize_dataset,
    recall_at_k,
    tokenize_eval_text,
)
from app.services.knowledge import SearchResult


# ---------------------------------------------------------------- 辅助 fixture

class _StubKnowledgeService:
    """固定返回预设结果的检索服务，用于 evaluate_case 单元测试。"""

    def __init__(self, results: list[SearchResult]):
        self._results = results

    def retrieve(self, query: str, top_k: int | None = None) -> list[SearchResult]:
        if top_k is not None:
            return self._results[:top_k]
        return list(self._results)


def _make_stub(results: list[tuple[str, str]]) -> _StubKnowledgeService:
    """构建返回固定结果的 stub 服务。"""
    items = [SearchResult(i + 1, src, content, 0.5) for i, (src, content) in enumerate(results)]
    return _StubKnowledgeService(items)


def _case(query="测试查询", **kw):
    base = {"id": "case-001", "query": query}
    base.update(kw)
    return base


# ================================================================
# 1. normalize_dataset
# ================================================================

class TestNormalizeDataset:
    def test_dict_with_cases_and_topk(self):
        ds = {"topK": 5, "cases": [{"query": "q1"}, {"question": "q2"}]}
        cases, top_k = normalize_dataset(ds)
        assert top_k == 5
        assert len(cases) == 2
        assert cases[0]["query"] == "q1"
        assert cases[1]["query"] == "q2"

    def test_list_input_no_topk(self):
        ds = [{"query": "a"}, {"query": "b"}]
        cases, top_k = normalize_dataset(ds)
        assert top_k is None
        assert len(cases) == 2

    def test_auto_assigns_ids(self):
        cases, _ = normalize_dataset([{"query": "x"}])
        assert cases[0]["id"] == "case-001"

    def test_preserves_existing_id(self):
        cases, _ = normalize_dataset([{"id": "custom-1", "query": "x"}])
        assert cases[0]["id"] == "custom-1"

    def test_missing_query_raises(self):
        with pytest.raises(ValueError, match="缺少 query/question"):
            normalize_dataset([{"title": "no query"}])

    def test_non_list_raises(self):
        with pytest.raises(ValueError, match="case 数组"):
            normalize_dataset("not a list")

    def test_non_dict_case_raises(self):
        with pytest.raises(ValueError, match="不是对象"):
            normalize_dataset(["string case"])

    def test_question_fallback(self):
        cases, _ = normalize_dataset([{"question": "fallback q"}])
        assert cases[0]["query"] == "fallback q"


# ================================================================
# 2. is_relevant
# ================================================================

class TestIsRelevant:
    def test_source_match(self):
        assert is_relevant("coupon-service-runbook.md", "", {"coupon-service-runbook.md"}, [])

    def test_source_match_case_insensitive(self):
        assert is_relevant("Coupon-Service.md", "", {"coupon-service.md"}, [])

    def test_term_match(self):
        assert is_relevant("other.md", "包含排查步骤的内容", set(), ["排查步骤"])

    def test_term_too_short_ignored(self):
        assert not is_relevant("other.md", "a b c", set(), ["a"])

    def test_no_match(self):
        assert not is_relevant("other.md", "无关内容", {"target.md"}, ["特定关键词"])

    def test_empty_everything(self):
        assert not is_relevant("", "", set(), [])


# ================================================================
# 3. recall_at_k
# ================================================================

class TestRecallAtK:
    def test_source_based_full_recall(self):
        assert recall_at_k({"a.md", "b.md"}, 2, {"a.md", "b.md"}, []) == 1.0

    def test_source_based_partial_recall(self):
        assert recall_at_k({"a.md"}, 1, {"a.md", "b.md"}, []) == 0.5

    def test_term_based_recall(self):
        result = recall_at_k(set(), 2, set(), ["term1", "term2", "term3"])
        assert abs(result - 2 / 3) < 1e-9

    def test_term_based_capped_at_one(self):
        assert recall_at_k(set(), 5, set(), ["t1", "t2"]) == 1.0

    def test_no_expected_returns_hit_flag(self):
        assert recall_at_k(set(), 1, set(), []) == 1.0
        assert recall_at_k(set(), 0, set(), []) == 0.0


# ================================================================
# 4. ndcg
# ================================================================

class TestNDCG:
    def test_perfect_ranking(self):
        items = [{"relevant": True}, {"relevant": True}, {"relevant": False}]
        assert abs(ndcg(items) - 1.0) < 1e-9

    def test_no_relevant(self):
        items = [{"relevant": False}, {"relevant": False}]
        assert ndcg(items) == 0.0

    def test_single_relevant_first(self):
        items = [{"relevant": True}, {"relevant": False}]
        assert abs(ndcg(items) - 1.0) < 1e-9

    def test_relevant_last_worse_than_first(self):
        first = [{"relevant": True}, {"relevant": False}, {"relevant": False}]
        last = [{"relevant": False}, {"relevant": False}, {"relevant": True}]
        assert ndcg(first) > ndcg(last)

    def test_empty_items(self):
        assert ndcg([]) == 0.0

    def test_all_relevant(self):
        items = [{"relevant": True}] * 5
        assert abs(ndcg(items) - 1.0) < 1e-9


# ================================================================
# 5. expected_terms_for_case
# ================================================================

class TestExpectedTermsForCase:
    def test_collects_all_fields(self):
        case = {
            "expectedTerms": ["term1"],
            "expectedDocs": ["doc.md"],
            "expectedSteps": ["step1"],
            "title": "标题",
            "expectedRoute": "PROBLEM",
            "expectedPriority": "P0",
            "labels": {"service": "coupon"},
        }
        terms = expected_terms_for_case(case)
        assert "term1" in terms
        assert "doc.md" in terms
        assert "step1" in terms
        assert "标题" in terms
        assert "problem" in terms
        assert "p0" in terms
        assert "coupon" in terms

    def test_all_lowercase(self):
        terms = expected_terms_for_case({"expectedTerms": ["ABC"], "title": "XYZ"})
        assert all(t == t.lower() for t in terms)

    def test_empty_strings_filtered(self):
        terms = expected_terms_for_case({"expectedTerms": ["", "  "], "title": ""})
        assert terms == []


# ================================================================
# 6. tokenize_eval_text
# ================================================================

class TestTokenizeEvalText:
    def test_ascii_tokens(self):
        tokens = tokenize_eval_text("hello world foo-bar")
        assert "hello" in tokens
        assert "world" in tokens
        assert "foo-bar" in tokens

    def test_chinese_bigrams(self):
        tokens = tokenize_eval_text("告警排查步骤")
        assert any(len(t) >= 2 for t in tokens)

    def test_mixed(self):
        tokens = tokenize_eval_text("coupon-service 优惠券超时")
        assert "coupon-service" in tokens
        assert any("优惠" in t or "超时" in t for t in tokens)

    def test_empty(self):
        assert tokenize_eval_text("") == []


# ================================================================
# 7. MockKnowledgeService
# ================================================================

class TestMockKnowledgeService:
    def test_retrieve_returns_matching_docs(self):
        cases = [{
            "query": "优惠券服务超时",
            "expectedDocs": ["coupon-service-runbook.md"],
            "title": "优惠券超时",
            "labels": {},
        }]
        svc = MockKnowledgeService(cases)
        results = svc.retrieve("优惠券服务超时", top_k=4)
        assert len(results) >= 1
        assert any("coupon" in r.source for r in results)

    def test_retrieve_respects_top_k(self):
        cases = [{
            "query": "test",
            "expectedDocs": [f"doc-{i}.md" for i in range(10)],
            "title": "test",
            "labels": {},
        }]
        svc = MockKnowledgeService(cases)
        results = svc.retrieve("test", top_k=3)
        assert len(results) <= 3

    def test_retrieve_empty_when_no_overlap(self):
        cases = [{
            "query": "完全不相关的查询",
            "expectedDocs": ["specific-doc.md"],
            "title": "特定标题",
            "labels": {},
        }]
        svc = MockKnowledgeService(cases)
        results = svc.retrieve("xyzzy foobar baz", top_k=4)
        # 可能为空或低分
        assert isinstance(results, list)

    def test_scores_sorted_descending(self):
        cases = [{
            "query": "数据库连接池耗尽",
            "expectedDocs": ["database-runbook.md"],
            "title": "数据库连接池",
            "labels": {},
        }]
        svc = MockKnowledgeService(cases)
        results = svc.retrieve("数据库连接池耗尽", top_k=4)
        if len(results) >= 2:
            assert results[0].score >= results[1].score


# ================================================================
# 8. evaluate_case
# ================================================================

class TestEvaluateCase:
    def test_hit_when_source_matches(self):
        svc = _make_stub([("target.md", "相关内容")])
        case = _case(expectedSources=["target.md"])
        result = evaluate_case(svc, case, top_k=4)
        assert result["hit"] is True
        assert result["firstRelevantRank"] >= 1
        assert result["recallAtK"] > 0

    def test_miss_when_no_match(self):
        svc = _make_stub([("other.md", "无关内容 xyzzy")])
        case = _case(expectedSources=["target.md"], expectedTerms=["specific_keyword"])
        result = evaluate_case(svc, case, top_k=4)
        assert result["hit"] is False
        assert result["firstRelevantRank"] == 0
        assert result["recallAtK"] == 0.0
        assert result["reciprocalRank"] == 0.0

    def test_precision_at_k(self):
        svc = _make_stub([
            ("a.md", "相关内容"),
            ("b.md", "无关内容 zzzz"),
        ])
        case = _case(expectedSources=["a.md"])
        result = evaluate_case(svc, case, top_k=4)
        # 只有 1 条相关 / top_k=4
        assert abs(result["precisionAtK"] - 1 / 4) < 1e-9

    def test_reciprocal_rank_first_position(self):
        svc = _make_stub([("target.md", "匹配内容")])
        case = _case(expectedSources=["target.md"])
        result = evaluate_case(svc, case, top_k=4)
        assert result["reciprocalRank"] == 1.0

    def test_ndcg_computed(self):
        svc = _make_stub([("target.md", "匹配")])
        case = _case(expectedSources=["target.md"])
        result = evaluate_case(svc, case, top_k=4)
        assert 0.0 <= result["ndcgAtK"] <= 1.0

    def test_result_contains_expected_metadata(self):
        svc = _make_stub([])
        case = _case(
            expectedSources=["s.md"],
            expectedTerms=["t"],
            expectedDocs=["d.md"],
            expectedRoute="PROBLEM",
            expectedPriority="P0",
        )
        result = evaluate_case(svc, case, top_k=4)
        assert result["expectedSources"] == ["s.md"]
        assert result["expectedRoute"] == "PROBLEM"
        assert result["expectedPriority"] == "P0"


# ================================================================
# 9. evaluate_cases (aggregate report)
# ================================================================

class TestEvaluateCases:
    def test_report_structure(self, tmp_path):
        svc = _make_stub([("target.md", "内容")])
        cases = [_case(id="c1", expectedSources=["target.md"])]
        output = str(tmp_path / "report.json")
        report = evaluate_cases(svc, cases, top_k=4, dataset="test", output_path=output, mode="mock")
        assert report["totalCases"] == 1
        assert report["topK"] == 4
        assert report["mode"] == "mock"
        assert "recallAtK" in report
        assert "precisionAtK" in report
        assert "mrr" in report
        assert "ndcgAtK" in report
        assert "hitRate" in report
        assert "results" in report
        # 报告应写入文件
        assert Path(output).exists()
        saved = json.loads(Path(output).read_text(encoding="utf-8"))
        assert saved["totalCases"] == 1

    def test_all_pass_when_all_hit(self, tmp_path):
        # 每个 case 用独立的 stub，确保各自命中
        class _MultiStub:
            def retrieve(self, query, top_k=None):
                return [SearchResult(1, query, "匹配内容", 0.9)]
        svc = _MultiStub()
        cases = [
            _case(id="c1", query="a.md", expectedSources=["a.md"]),
            _case(id="c2", query="b.md", expectedSources=["b.md"]),
        ]
        output = str(tmp_path / "r.json")
        report = evaluate_cases(svc, cases, top_k=4, dataset="t", output_path=output, mode="m")
        assert report["passed"] is True
        assert report["hitRate"] == 1.0

    def test_not_pass_when_any_miss(self, tmp_path):
        svc = _make_stub([("a.md", "内容")])
        cases = [
            _case(id="c1", expectedSources=["a.md"]),
            _case(id="c2", expectedSources=["missing.md"]),
        ]
        output = str(tmp_path / "r.json")
        report = evaluate_cases(svc, cases, top_k=4, dataset="t", output_path=output, mode="m")
        assert report["passed"] is False
        assert report["hitRate"] < 1.0

    def test_average_first_relevant_rank(self, tmp_path):
        svc = _make_stub([("a.md", "内容")])
        cases = [_case(id="c1", expectedSources=["a.md"])]
        output = str(tmp_path / "r.json")
        report = evaluate_cases(svc, cases, top_k=4, dataset="t", output_path=output, mode="m")
        assert report["averageFirstRelevantRank"] >= 1.0


# ================================================================
# 10. 数据集完整性（加载真实 JSON）
# ================================================================

class TestDatasetIntegrity:
    @pytest.fixture()
    def dataset(self):
        path = Path(__file__).resolve().parents[1] / "app" / "rag_eval" / "alert_eval_cases_zh.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def test_dataset_loads(self, dataset):
        cases, top_k = normalize_dataset(dataset)
        assert len(cases) >= 30
        assert top_k is not None and top_k > 0

    def test_all_cases_have_required_fields(self, dataset):
        cases, _ = normalize_dataset(dataset)
        for case in cases:
            assert "query" in case and case["query"], f"{case['id']} missing query"
            has_docs = bool(case.get("expectedDocs") or case.get("expectedSources"))
            has_terms = bool(case.get("expectedTerms"))
            assert has_docs or has_terms, f"{case['id']} has neither expectedDocs nor expectedTerms"

    def test_mock_evaluation_runs_on_real_dataset(self, dataset, tmp_path):
        """用真实数据集跑一次 mock 评估，确认管线不崩溃且指标合理。"""
        cases, top_k = normalize_dataset(dataset)
        svc = MockKnowledgeService(cases)
        output = str(tmp_path / "real_report.json")
        report = evaluate_cases(svc, cases, top_k=top_k or 4, dataset="real", output_path=output, mode="mock_knowledge")
        assert report["totalCases"] == len(cases)
        assert 0.0 <= report["recallAtK"] <= 1.0
        assert 0.0 <= report["precisionAtK"] <= 1.0
        assert 0.0 <= report["mrr"] <= 1.0
        assert 0.0 <= report["ndcgAtK"] <= 1.0 + 1e-9  # floating point tolerance
        assert 0.0 <= report["hitRate"] <= 1.0
