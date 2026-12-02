"""阶段3-1：Chroma 向量检索真实接入测试。

验证 ChromaKnowledgeStore 的核心能力：
1. 初始化与 can_embed 状态判定
2. upsert_chunks / sync_chunks 写入与同步
3. query 向量检索返回正确结果
4. embed_texts 调用 OpenAI API（mock）
5. has_exact_chunk_ids / delete_source / count
6. snapshot 快照生成与清理
7. VectorStoreUnavailable 异常路径
8. KnowledgeService._retrieve_vector 集成向量召回
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.config import Settings
from app.models.entities import KnowledgeChunk

def _chromadb_available() -> bool:
    """chromadb 是可选重依赖：缺失时相关用例跳过，而不是整片报红。

    Windows + Python 3.12 上没有 chromadb 0.5.x 的 wheel（依赖的
    chroma-hnswlib 未提供 cp312 轮子，源码构建需要 MSVC），因此本地
    开发环境可能装不上；CI 会安装 requirements 中的版本。
    """
    try:
        import chromadb  # noqa: F401
    except Exception:
        return False
    return True


requires_chroma = pytest.mark.skipif(
    not _chromadb_available(),
    reason="未安装 chromadb（Windows/py3.12 无 wheel）；CI 安装后运行",
)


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
def settings(tmp_path):
    """使用临时目录作为 Chroma 持久化路径，避免污染项目目录。"""
    return Settings(
        knowledge_vector_enabled=True,
        knowledge_vector_required=False,
        chroma_persist_dir=str(tmp_path / "chroma"),
        chroma_collection_name="test_collection",
        chroma_snapshot_dir=str(tmp_path / "snapshots"),
        chroma_snapshot_keep=2,
        openai_api_key="sk-test-key-for-unit-tests",
        openai_embedding_model="text-embedding-3-small",
        openai_base_url="https://api.openai.com/v1",
        embedding_timeout_seconds=5.0,
        project_root=str(tmp_path),
    )


@pytest.fixture()
def mock_embeddings():
    """Mock OpenAI embeddings API 返回固定维度向量。"""
    def fake_post(url, headers=None, json=None, timeout=None):
        texts = json.get("input", []) if json else []
        data = [
            {"index": i, "embedding": [0.1 * (i + 1)] * 128}
            for i in range(len(texts))
        ]
        resp = MagicMock()
        resp.json.return_value = {"data": data}
        resp.raise_for_status = MagicMock()
        return resp
    return fake_post


# ---------------------------------------------------------------- 初始化与状态

@requires_chroma
def test_store_initializes_with_valid_config(settings):
    """有效配置下 can_embed=True，无 error。"""
    from app.services.vector_store import ChromaKnowledgeStore

    store = ChromaKnowledgeStore(settings)
    assert store.can_embed is True
    assert store.error == ""


def test_store_disabled_when_vector_not_enabled(tmp_path):
    """knowledge_vector_enabled=False 时 can_embed=False。"""
    from app.services.vector_store import ChromaKnowledgeStore

    s = Settings(knowledge_vector_enabled=False, project_root=str(tmp_path))
    store = ChromaKnowledgeStore(s)
    assert store.can_embed is False
    assert "未启用" in store.error


def test_store_missing_api_key_non_required(tmp_path):
    """缺少 API key 且非必需时降级，不抛异常。"""
    from app.services.vector_store import ChromaKnowledgeStore

    s = Settings(
        knowledge_vector_enabled=True,
        knowledge_vector_required=False,
        openai_api_key="",
        project_root=str(tmp_path),
    )
    store = ChromaKnowledgeStore(s)
    assert store.can_embed is False
    assert "OPENAI_API_KEY" in store.error


def test_store_missing_api_key_required_raises(tmp_path):
    """缺少 API key 且必需时抛出 VectorStoreUnavailable。"""
    from app.services.vector_store import ChromaKnowledgeStore, VectorStoreUnavailable

    s = Settings(
        knowledge_vector_enabled=True,
        knowledge_vector_required=True,
        openai_api_key="",
        project_root=str(tmp_path),
    )
    with pytest.raises(VectorStoreUnavailable, match="OPENAI_API_KEY"):
        ChromaKnowledgeStore(s)


# ---------------------------------------------------------------- upsert / sync / query

@requires_chroma
def test_upsert_and_query_returns_hits(db, settings, mock_embeddings):
    """upsert_chunks 写入后 query 能返回命中结果。"""
    from app.services.vector_store import ChromaKnowledgeStore

    store = ChromaKnowledgeStore(settings)

    chunks = [
        KnowledgeChunk(id=1, source="runbook.md", source_index=0, content="CPU 使用率过高排查步骤"),
        KnowledgeChunk(id=2, source="runbook.md", source_index=1, content="内存泄漏检测方法"),
    ]
    db.add_all(chunks)
    db.flush()

    with patch("httpx.post", side_effect=mock_embeddings):
        embeddings = store.embed_texts([c.content for c in chunks])
        count = store.upsert_chunks(chunks, embeddings)

    assert count == 2
    assert store.count() == 2

    # 查询应返回结果
    with patch("httpx.post", side_effect=mock_embeddings):
        query_emb = store.embed_texts(["CPU 高"])[0]
    hits = store.query(query_emb, top_k=2)
    assert len(hits) > 0
    assert all(h.score > 0 for h in hits)
    assert all(h.content for h in hits)


@requires_chroma
def test_sync_chunks_removes_stale_entries(db, settings, mock_embeddings):
    """sync_chunks 删除不再存在的分块并写入新的。"""
    from app.services.vector_store import ChromaKnowledgeStore

    store = ChromaKnowledgeStore(settings)

    # 先写入 3 条
    old_chunks = [
        KnowledgeChunk(id=1, source="a.md", source_index=0, content="旧内容A"),
        KnowledgeChunk(id=2, source="a.md", source_index=1, content="旧内容B"),
        KnowledgeChunk(id=3, source="a.md", source_index=2, content="旧内容C"),
    ]
    db.add_all(old_chunks)
    db.flush()

    with patch("httpx.post", side_effect=mock_embeddings):
        old_embs = store.embed_texts([c.content for c in old_chunks])
        store.upsert_chunks(old_chunks, old_embs)

    assert store.count() == 3

    # 同步为 2 条（id=1 和 id=4），id=2,3 应被删除
    new_chunks = [
        KnowledgeChunk(id=1, source="a.md", source_index=0, content="旧内容A"),
        KnowledgeChunk(id=4, source="a.md", source_index=1, content="新内容D"),
    ]
    db.add(new_chunks[1])
    db.flush()

    with patch("httpx.post", side_effect=mock_embeddings):
        new_embs = store.embed_texts([c.content for c in new_chunks])
        count = store.sync_chunks(new_chunks, new_embs)

    assert count == 2
    assert store.count() == 2
    current_ids = set(store.collection.get().get("ids", []))
    assert "knowledge-chunk-2" not in current_ids
    assert "knowledge-chunk-3" not in current_ids
    assert "knowledge-chunk-1" in current_ids
    assert "knowledge-chunk-4" in current_ids


@requires_chroma
def test_has_exact_chunk_ids(db, settings, mock_embeddings):
    """has_exact_chunk_ids 精确匹配分块 ID 集合。"""
    from app.services.vector_store import ChromaKnowledgeStore

    store = ChromaKnowledgeStore(settings)

    chunks = [
        KnowledgeChunk(id=10, source="x.md", source_index=0, content="内容X"),
        KnowledgeChunk(id=20, source="x.md", source_index=1, content="内容Y"),
    ]
    db.add_all(chunks)
    db.flush()

    with patch("httpx.post", side_effect=mock_embeddings):
        embs = store.embed_texts([c.content for c in chunks])
        store.upsert_chunks(chunks, embs)

    assert store.has_exact_chunk_ids(chunks) is True

    # 多一条不存在的
    extra = chunks + [KnowledgeChunk(id=99, source="x.md", source_index=2, content="Z")]
    assert store.has_exact_chunk_ids(extra) is False


@requires_chroma
def test_delete_source_removes_matching_entries(db, settings, mock_embeddings):
    """delete_source 按来源删除所有分块。"""
    from app.services.vector_store import ChromaKnowledgeStore

    store = ChromaKnowledgeStore(settings)

    chunks_a = [
        KnowledgeChunk(id=1, source="a.md", source_index=0, content="A内容"),
        KnowledgeChunk(id=2, source="a.md", source_index=1, content="A内容2"),
    ]
    chunks_b = [
        KnowledgeChunk(id=3, source="b.md", source_index=0, content="B内容"),
    ]
    db.add_all(chunks_a + chunks_b)
    db.flush()

    with patch("httpx.post", side_effect=mock_embeddings):
        all_embs = store.embed_texts([c.content for c in chunks_a + chunks_b])
        store.upsert_chunks(chunks_a + chunks_b, all_embs)

    assert store.count() == 3
    store.delete_source("a.md")
    assert store.count() == 1


# ---------------------------------------------------------------- embed_texts

@requires_chroma
def test_embed_texts_calls_openai_api(settings, mock_embeddings):
    """embed_texts 正确调用 OpenAI embeddings 接口并解析返回。"""
    from app.services.vector_store import ChromaKnowledgeStore

    store = ChromaKnowledgeStore(settings)

    with patch("httpx.post", side_effect=mock_embeddings) as mock_post:
        result = store.embed_texts(["hello", "world"])

    assert len(result) == 2
    assert len(result[0]) == 128
    mock_post.assert_called_once()
    call_kwargs = mock_post.call_args
    assert "embeddings" in call_kwargs[0][0]


def test_embed_texts_raises_when_disabled(tmp_path):
    """can_embed=False 时 embed_texts 抛出 VectorStoreUnavailable。"""
    from app.services.vector_store import ChromaKnowledgeStore, VectorStoreUnavailable

    s = Settings(knowledge_vector_enabled=False, project_root=str(tmp_path))
    store = ChromaKnowledgeStore(s)
    with pytest.raises(VectorStoreUnavailable):
        store.embed_texts(["test"])


# ---------------------------------------------------------------- snapshot

@requires_chroma
def test_snapshot_creates_and_prunes(settings, mock_embeddings):
    """snapshot 创建快照目录并按 keep 数量清理旧快照。"""
    import time
    from app.services.vector_store import ChromaKnowledgeStore

    store = ChromaKnowledgeStore(settings)

    chunks = [KnowledgeChunk(id=1, source="s.md", source_index=0, content="快照测试")]
    with patch("httpx.post", side_effect=mock_embeddings):
        embs = store.embed_texts([c.content for c in chunks])
        store.upsert_chunks(chunks, embs)

    # 创建 3 个快照（keep=2，应只保留最近 2 个）
    # 每次间隔确保时间戳唯一（Windows 微秒精度可能重复）
    snapshots = []
    for _ in range(3):
        snap = store.snapshot()
        assert snap is not None
        snapshots.append(snap)
        time.sleep(0.05)

    snapshot_root = Path(settings.chroma_snapshot_dir)
    remaining = sorted([p for p in snapshot_root.iterdir() if p.is_dir()])
    assert len(remaining) == 2


# ---------------------------------------------------------------- KnowledgeService integration

@requires_chroma
def test_knowledge_service_retrieve_vector_integration(db, settings, mock_embeddings):
    """KnowledgeService._retrieve_vector 通过向量召回返回 SearchResult。"""
    from app.services.knowledge import KnowledgeService

    service = KnowledgeService(db, settings)

    # 注入知识
    chunks = [
        KnowledgeChunk(id=1, source="cpu-runbook.md", source_index=0, content="CPU 使用率过高时检查进程列表"),
        KnowledgeChunk(id=2, source="cpu-runbook.md", source_index=1, content="top 命令查看 CPU 占用"),
    ]
    db.add_all(chunks)
    db.flush()

    with patch("httpx.post", side_effect=mock_embeddings):
        results = service._retrieve_vector("CPU 高", top_k=2)

    assert len(results) > 0
    assert all(r.score > 0 for r in results)
    assert all(r.source == "cpu-runbook.md" for r in results)


def test_knowledge_service_retrieve_degrades_when_vector_unavailable(db, tmp_path):
    """向量不可用时 _retrieve_vector 返回空列表而非抛异常。"""
    from app.services.knowledge import KnowledgeService

    s = Settings(
        knowledge_vector_enabled=False,
        knowledge_vector_required=False,
        project_root=str(tmp_path),
    )
    service = KnowledgeService(db, s)
    results = service._retrieve_vector("any query", top_k=4)
    assert results == []
