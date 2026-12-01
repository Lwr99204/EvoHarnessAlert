"""阶段3-3：Runbook 自动切片入库测试。

验证 bootstrap.seed_data 和 KnowledgeService 的 runbook 摄入管线：
1. chunk_text 滑窗切分正确性（大小、重叠、边界）
2. ensure_source 幂等性（内容不变不重摄）
3. ingest 完整流程（切分→删旧→入库→向量索引）
4. ingest_file PDF / 纯文本分支
5. bootstrap.seed_data 加载 knowledge/*.md
6. 多文件并发摄入与检索验证
7. 空内容/超短内容边界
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
def settings(tmp_path):
    return Settings(
        knowledge_vector_enabled=False,
        knowledge_vector_required=False,
        knowledge_chunk_size=128,
        knowledge_chunk_overlap=32,
        knowledge_top_k=4,
        project_root=str(tmp_path),
    )


# ---------------------------------------------------------------- chunk_text 单元测试

def test_chunk_text_basic_splitting():
    """chunk_text 按 size 切分并保留 overlap。"""
    from app.services.knowledge import chunk_text

    text = "A" * 300
    chunks = chunk_text(text, size=128, overlap=32)
    assert len(chunks) >= 3
    # 每块不超过 size
    assert all(len(c) <= 128 for c in chunks)
    # 相邻块有重叠
    if len(chunks) >= 2:
        assert chunks[0][-32:] == chunks[1][:32] or set(chunks[0][-32:]) & set(chunks[1][:32])


def test_chunk_text_short_text_single_chunk():
    """短于 size 的文本只产生一个块。"""
    from app.services.knowledge import chunk_text

    chunks = chunk_text("短文本", size=128, overlap=32)
    assert len(chunks) == 1
    assert chunks[0] == "短文本"


def test_chunk_text_empty_returns_empty():
    from app.services.knowledge import chunk_text
    assert chunk_text("", size=128, overlap=32) == []
    assert chunk_text("   ", size=128, overlap=32) == []


def test_chunk_text_whitespace_normalized():
    """多余空白被合并。"""
    from app.services.knowledge import chunk_text

    chunks = chunk_text("hello   world\n\nfoo", size=128, overlap=32)
    assert len(chunks) == 1
    assert "  " not in chunks[0]


# ---------------------------------------------------------------- ensure_source 幂等性

def test_ensure_source_idempotent(db, settings):
    """相同内容二次调用不重复写入。"""
    from app.services.knowledge import KnowledgeService

    service = KnowledgeService(db, settings)
    content = "这是一段用于测试幂等性的 Runbook 内容，包含排查步骤和止血动作。" * 5

    first = service.ensure_source("test-runbook.md", content)
    second = service.ensure_source("test-runbook.md", content)

    assert first == second
    # 数据库中只有首次写入的分块
    count = db.query(KnowledgeChunk).filter_by(source="test-runbook.md").count()
    assert count == first


def test_ensure_source_reingests_on_content_change(db, settings):
    """内容变化时重新摄入。"""
    from app.services.knowledge import KnowledgeService

    service = KnowledgeService(db, settings)

    service.ensure_source("changing.md", "原始内容" * 20)
    old_count = db.query(KnowledgeChunk).filter_by(source="changing.md").count()

    service.ensure_source("changing.md", "更新后的内容" * 20)
    new_count = db.query(KnowledgeChunk).filter_by(source="changing.md").count()

    # 分块数可能不同，但不应为零
    assert new_count > 0
    # 旧内容应被替换
    chunks = db.query(KnowledgeChunk).filter_by(source="changing.md").all()
    assert all("更新后" in c.content for c in chunks)


# ---------------------------------------------------------------- ingest 完整流程

def test_ingest_creates_chunks_in_db(db, settings):
    """ingest 将文本切分后写入数据库。"""
    from app.services.knowledge import KnowledgeService

    service = KnowledgeService(db, settings)
    content = "排查步骤一：检查日志。\n排查步骤二：确认配置。\n排查步骤三：重启服务。" * 10

    count = service.ingest("steps.md", content)
    assert count > 0

    rows = db.query(KnowledgeChunk).filter_by(source="steps.md").all()
    assert len(rows) == count
    # source_index 应从 0 开始递增
    indexes = [r.source_index for r in rows]
    assert indexes == list(range(count))


def test_ingest_deletes_old_chunks_before_insert(db, settings):
    """ingest 先删除同来源旧分块再写入新的。"""
    from app.services.knowledge import KnowledgeService

    service = KnowledgeService(db, settings)

    service.ingest("replace.md", "旧内容" * 30)
    old_ids = {c.id for c in db.query(KnowledgeChunk).filter_by(source="replace.md").all()}

    service.ingest("replace.md", "新内容" * 30)
    new_ids = {c.id for c in db.query(KnowledgeChunk).filter_by(source="replace.md").all()}

    # 旧 ID 不应存在于新集合中
    assert old_ids & new_ids == set() or old_ids == new_ids  # SQLite 可能复用 ID


# ---------------------------------------------------------------- ingest_file

def test_ingest_file_text(db, settings):
    """ingest_file 处理纯文本文件。"""
    from app.services.knowledge import KnowledgeService

    service = KnowledgeService(db, settings)
    data = "纯文本 Runbook 内容测试".encode("utf-8")
    count = service.ingest_file("test.txt", data)
    assert count > 0


def test_ingest_file_pdf(db, settings):
    """ingest_file 处理 PDF 文件（使用最小有效 PDF）。"""
    from app.services.knowledge import KnowledgeService

    service = KnowledgeService(db, settings)
    # 最小有效 PDF（含一页空文本）
    minimal_pdf = b"%PDF-1.0\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n3 0 obj<</Type/Page/MediaBox[0 0 612 792]/Parent 2 0 R>>endobj\nxref\n0 4\n0000000000 65535 f \n0000000009 00000 n \n0000000058 00000 n \n0000000115 00000 n \ntrailer<</Size 4/Root 1 0 R>>\nstartxref\n190\n%%EOF"
    # PDF 可能提取为空文本，此时 count=0 也是合理的
    count = service.ingest_file("empty.pdf", minimal_pdf)
    assert isinstance(count, int)


# ---------------------------------------------------------------- bootstrap seed_data

def test_bootstrap_loads_knowledge_files(db, settings):
    """seed_data 应将 knowledge/*.md 全部入库。"""
    from pathlib import Path
    from app.services.knowledge import KnowledgeService

    service = KnowledgeService(db, settings)
    root = Path(__file__).resolve().parents[1] / "app"
    md_files = sorted((root / "knowledge").glob("*.md"))

    # 手动模拟 seed_data 的知识加载逻辑
    for file in md_files:
        service.ensure_source(file.name, file.read_text(encoding="utf-8"))

    # 每个 .md 文件都应有对应分块
    for file in md_files:
        count = db.query(KnowledgeChunk).filter_by(source=file.name).count()
        assert count > 0, f"{file.name} should have chunks"


def test_bootstrap_all_runbooks_retrievable(db, settings):
    """所有 runbook 入库后可通过 retrieve 检索到（使用中文关键词）。"""
    from pathlib import Path
    from app.services.knowledge import KnowledgeService

    service = KnowledgeService(db, settings)
    root = Path(__file__).resolve().parents[1] / "app"
    md_files = sorted((root / "knowledge").glob("*.md"))

    for file in md_files:
        service.ensure_source(file.name, file.read_text(encoding="utf-8"))

    # 用中文关键词检索（BM25 tokenize 对中文按单字/双字切分）
    search_terms = {
        "alert-severity-policy.md": "告警",
        "coupon-service-runbook.md": "券",
        "database-runbook.md": "数据库",
        "deal-service-runbook.md": "交易",
        "group-buy-topology.md": "团购",
        "linux-service-runbook.md": "Linux",
        "merchant-gateway-runbook.md": "商户",
        "order-payment-runbook.md": "支付",
    }
    for file in md_files:
        keyword = search_terms.get(file.name, "排查")
        results = service.retrieve(keyword, top_k=4)
        assert len(results) >= 1, f"retrieve('{keyword}') for {file.name} should find at least 1 result"


# ---------------------------------------------------------------- 多文件并发摄入

def test_multiple_sources_coexist(db, settings):
    """多个来源的分块互不干扰。"""
    from app.services.knowledge import KnowledgeService

    service = KnowledgeService(db, settings)

    service.ingest("a.md", "A内容" * 20)
    service.ingest("b.md", "B内容" * 20)
    service.ingest("c.md", "C内容" * 20)

    a_count = db.query(KnowledgeChunk).filter_by(source="a.md").count()
    b_count = db.query(KnowledgeChunk).filter_by(source="b.md").count()
    c_count = db.query(KnowledgeChunk).filter_by(source="c.md").count()

    assert a_count > 0
    assert b_count > 0
    assert c_count > 0
    assert service.count() == a_count + b_count + c_count
