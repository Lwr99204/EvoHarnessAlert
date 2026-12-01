"""阶段3-2：BM25 + 向量混合检索 + rerank 测试。

验证 KnowledgeService 的混合检索管线：
1. BM25 关键词召回正确性
2. 向量召回与 BM25 融合排序
3. 本地重排（rerank）效果
4. 权重配置对融合结果的影响
5. 无向量时纯 BM25 降级
6. 空查询/空库边界情况
7. tokenize / bm25_scores / rerank_score 单元测试
8. retrieve 端到端集成
"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.config import Settings
from app.models.entities import KnowledgeChunk


@pytest.fixture()
def db():
    """每个测试用独立的临时 sqlite 库。"""
    import app.models.entities  # noqa: F401
    import app.core.database as database

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=__import__("sqlalchemy.pool", fromlist=["StaticPool"]).StaticPool,
    )
    database.Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, autoflush=False, autocommit=False)()
    yield session
    session.close()
    engine.dispose()


@pytest.fixture()
def settings_no_vector(tmp_path):
    """禁用向量检索，仅使用 BM25 + rerank。"""
    return Settings(
        knowledge_vector_enabled=False,
        knowledge_vector_required=False,
        knowledge_top_k=4,
        knowledge_candidate_k=16,
        knowledge_hybrid_vector_weight=0.65,
        knowledge_hybrid_bm25_weight=0.35,
        knowledge_rerank_enabled=True,
        project_root=str(tmp_path),
    )


@pytest.fixture()
def settings_with_vector(tmp_path):
    """启用向量检索（但测试中 mock embedding）。"""
    return Settings(
        knowledge_vector_enabled=True,
        knowledge_vector_required=False,
        openai_api_key="sk-test-key",
        chroma_persist_dir=str(tmp_path / "chroma"),
        chroma_collection_name="test_hybrid",
        chroma_snapshot_dir=str(tmp_path / "snapshots"),
        knowledge_top_k=4,
        knowledge_candidate_k=16,
        knowledge_hybrid_vector_weight=0.65,
        knowledge_hybrid_bm25_weight=0.35,
        knowledge_rerank_enabled=True,
        project_root=str(tmp_path),
    )


def _seed_chunks(db, chunks_data: list[dict]) -> list[KnowledgeChunk]:
    """批量插入知识分块并返回实体列表。"""
    rows = []
    for data in chunks_data:
        row = KnowledgeChunk(**data)
        db.add(row)
        rows.append(row)
    db.flush()
    return rows


# ---------------------------------------------------------------- tokenize / bm25 / rerank 单元测试

def test_tokenize_chinese_and_english():
    """tokenize 正确处理中英文混合文本。"""
    from app.services.knowledge import tokenize

    tokens = tokenize("CPU 使用率过高 alert")
    assert "cpu" in tokens
    assert "alert" in tokens
    # 中文单字和双字组合
    assert "使" in tokens or "用" in tokens
    assert any(len(t) == 2 for t in tokens if all("\u4e00" <= c <= "\u9fff" for c in t))


def test_tokenize_empty_returns_empty():
    from app.services.knowledge import tokenize
    assert tokenize("") == []
    assert tokenize("   ") == []


def test_bm25_scores_rank_relevant_higher(db):
    """BM25 对包含查询词的分块打分更高。"""
    from app.services.knowledge import bm25_scores

    chunks = _seed_chunks(db, [
        {"source": "a.md", "source_index": 0, "content": "CPU 使用率过高需要检查进程"},
        {"source": "b.md", "source_index": 0, "content": "数据库备份策略说明"},
        {"source": "c.md", "source_index": 0, "content": "CPU 温度过高可能导致降频"},
    ])

    scores = bm25_scores("CPU 过高", chunks)
    # CPU 相关的分块应有正分
    cpu_scores = [scores.get(c.id, 0) for c in chunks if "CPU" in c.content]
    non_cpu_scores = [scores.get(c.id, 0) for c in chunks if "CPU" not in c.content]
    assert all(s > 0 for s in cpu_scores)
    assert all(s == 0 for s in non_cpu_scores)


def test_bm25_scores_empty_query_returns_empty(db):
    from app.services.knowledge import bm25_scores
    chunks = _seed_chunks(db, [{"source": "x.md", "source_index": 0, "content": "内容"}])
    assert bm25_scores("", chunks) == {}


def test_rerank_score_boosts_phrase_match():
    """完全短语匹配时 rerank_score 应高于部分匹配。"""
    from app.services.knowledge import rerank_score

    full_match = rerank_score("CPU 使用率过高", "CPU 使用率过高时需要重启服务", 0.8)
    partial_match = rerank_score("CPU 使用率过高", "内存泄漏检测方法", 0.8)
    assert full_match > partial_match


def test_rerank_score_respects_base_score():
    """base_score 越高，rerank_score 越高（其他条件相同）。"""
    from app.services.knowledge import rerank_score

    high = rerank_score("CPU", "CPU 检查", 0.9)
    low = rerank_score("CPU", "CPU 检查", 0.3)
    assert high > low


# ---------------------------------------------------------------- BM25 召回

def test_retrieve_bm25_returns_relevant_results(db, settings_no_vector):
    """_retrieve_bm25 返回与查询相关的分块。"""
    from app.services.knowledge import KnowledgeService

    _seed_chunks(db, [
        {"source": "cpu.md", "source_index": 0, "content": "CPU 使用率过高排查步骤：top 命令查看进程"},
        {"source": "cpu.md", "source_index": 1, "content": "CPU 温度监控与告警阈值设置"},
        {"source": "db.md", "source_index": 0, "content": "数据库连接池配置优化方案"},
        {"source": "net.md", "source_index": 0, "content": "网络延迟排查使用 ping 和 traceroute"},
    ])

    service = KnowledgeService(db, settings_no_vector)
    results = service._retrieve_bm25("CPU 过高", top_k=4)

    assert len(results) >= 2
    # CPU 相关结果排在前面
    sources = [r.source for r in results[:2]]
    assert all(s == "cpu.md" for s in sources)


def test_retrieve_bm25_empty_when_no_match(db, settings_no_vector):
    from app.services.knowledge import KnowledgeService

    _seed_chunks(db, [{"source": "x.md", "source_index": 0, "content": "完全不相关的内容"}])
    service = KnowledgeService(db, settings_no_vector)
    results = service._retrieve_bm25("xyz_not_exist", top_k=4)
    assert results == []


# ---------------------------------------------------------------- 融合排序

def test_fuse_and_rerank_combines_vector_and_bm25(db, settings_no_vector):
    """_fuse_and_rerank 正确融合两个来源的结果。"""
    from app.services.knowledge import KnowledgeService, SearchResult

    service = KnowledgeService(db, settings_no_vector)

    vector_results = [
        SearchResult(1, "a.md", "向量命中A", 0.9),
        SearchResult(2, "b.md", "向量命中B", 0.7),
    ]
    bm25_results = [
        SearchResult(2, "b.md", "向量命中B", 0.8),  # 与向量重叠
        SearchResult(3, "c.md", "BM25独有C", 0.6),
    ]

    ranked = service._fuse_and_rerank("测试查询", vector_results, bm25_results, top_k=3)
    assert len(ranked) <= 3
    # 重叠的 b.md 应被去重
    chunk_ids = [r.chunk_id for r in ranked]
    assert len(chunk_ids) == len(set(chunk_ids))


def test_fuse_zero_weights_falls_back_to_bm25(db, tmp_path):
    """双零权重时退回纯 BM25。"""
    from app.services.knowledge import KnowledgeService, SearchResult

    s = Settings(
        knowledge_vector_enabled=False,
        knowledge_hybrid_vector_weight=0.0,
        knowledge_hybrid_bm25_weight=0.0,
        knowledge_rerank_enabled=False,
        project_root=str(tmp_path),
    )
    service = KnowledgeService(db, s)

    bm25_results = [SearchResult(1, "a.md", "内容A", 0.9)]
    ranked = service._fuse_and_rerank("q", [], bm25_results, top_k=2)
    assert len(ranked) == 1
    assert ranked[0].chunk_id == 1


# ---------------------------------------------------------------- 端到端 retrieve

def test_retrieve_end_to_end_bm25_only(db, settings_no_vector):
    """禁用向量时 retrieve 走纯 BM25 + rerank 路径。"""
    from app.services.knowledge import KnowledgeService

    _seed_chunks(db, [
        {"source": "runbook.md", "source_index": 0, "content": "支付超时排查：检查网关日志和数据库连接"},
        {"source": "runbook.md", "source_index": 1, "content": "订单创建失败需验证库存和价格计算"},
        {"source": "guide.md", "source_index": 0, "content": "系统部署文档和环境变量配置"},
    ])

    service = KnowledgeService(db, settings_no_vector)
    results = service.retrieve("支付超时", top_k=2)

    assert len(results) >= 1
    # 第一条应是支付相关
    assert "支付" in results[0].content


def test_retrieve_empty_db_returns_empty(db, settings_no_vector):
    from app.services.knowledge import KnowledgeService
    service = KnowledgeService(db, settings_no_vector)
    assert service.retrieve("any query") == []


# ---------------------------------------------------------------- 权重影响

def test_higher_bm25_weight_boosts_keyword_results(db, tmp_path):
    """提高 BM25 权重使关键词匹配结果排名更靠前。"""
    from app.services.knowledge import KnowledgeService, SearchResult

    s_low = Settings(
        knowledge_vector_enabled=False,
        knowledge_hybrid_vector_weight=0.9,
        knowledge_hybrid_bm25_weight=0.1,
        knowledge_rerank_enabled=False,
        project_root=str(tmp_path),
    )
    s_high = Settings(
        knowledge_vector_enabled=False,
        knowledge_hybrid_vector_weight=0.1,
        knowledge_hybrid_bm25_weight=0.9,
        knowledge_rerank_enabled=False,
        project_root=str(tmp_path),
    )

    svc_low = KnowledgeService(db, s_low)
    svc_high = KnowledgeService(db, s_high)

    vector_results = [SearchResult(1, "v.md", "语义相关但无关键词", 0.95)]
    bm25_results = [SearchResult(2, "k.md", "精确关键词匹配内容", 0.9)]

    ranked_low = svc_low._fuse_and_rerank("关键词", vector_results, bm25_results, top_k=2)
    ranked_high = svc_high._fuse_and_rerank("关键词", vector_results, bm25_results, top_k=2)

    # BM25 权重高时，关键词匹配的应排第一
    assert ranked_high[0].chunk_id == 2
    # 向量权重高时，语义相关的应排第一
    assert ranked_low[0].chunk_id == 1


# ---------------------------------------------------------------- rerank toggle

def test_rerank_disabled_returns_fused_order(db, tmp_path):
    """关闭 rerank 时直接返回融合排序结果。"""
    from app.services.knowledge import KnowledgeService, SearchResult

    s = Settings(
        knowledge_vector_enabled=False,
        knowledge_rerank_enabled=False,
        project_root=str(tmp_path),
    )
    service = KnowledgeService(db, s)

    candidates = [
        SearchResult(1, "a.md", "A", 0.9),
        SearchResult(2, "b.md", "B", 0.5),
    ]
    result = service._rerank("query", candidates, top_k=2)
    # 顺序应与输入一致（已按分数降序）
    assert result[0].chunk_id == 1
    assert result[1].chunk_id == 2
