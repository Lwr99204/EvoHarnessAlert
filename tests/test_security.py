"""口令加盐哈希与权限最小化的功能测试。

覆盖：
- PBKDF2 加盐哈希生成与验证
- 同一密码两次哈希结果不同（salt 随机）
- 旧版裸 SHA-256 向后兼容验证
- viewer 种子账号不再拥有 ROLE_ADMIN
"""
from __future__ import annotations

import hashlib

import pytest


# ---------------------------------------------------------------- PBKDF2 加盐

def test_hash_password_produces_salted_format():
    from app.core.security import hash_password

    hashed = hash_password("admin123")
    assert "$" in hashed, "加盐哈希应包含 $ 分隔符"
    salt_hex, dk_hex = hashed.split("$", 1)
    assert len(salt_hex) == 32, "salt 应为 16 字节（32 hex）"
    assert len(dk_hex) == 64, "PBKDF2-SHA256 输出应为 32 字节（64 hex）"


def test_same_password_produces_different_hashes():
    from app.core.security import hash_password

    h1 = hash_password("admin123")
    h2 = hash_password("admin123")
    assert h1 != h2, "随机 salt 应使同一密码产生不同哈希"


def test_verify_password_matches_correct_password():
    from app.core.security import hash_password, verify_password

    hashed = hash_password("viewer123")
    assert verify_password("viewer123", hashed) is True
    assert verify_password("wrong-password", hashed) is False


# ---------------------------------------------------------------- 向后兼容

def test_verify_password_accepts_legacy_sha256():
    """旧版裸 SHA-256 哈希仍可通过验证，确保平滑迁移。"""
    from app.core.security import verify_password

    legacy_hash = hashlib.sha256("admin123".encode("utf-8")).hexdigest()
    assert verify_password("admin123", legacy_hash) is True
    assert verify_password("wrong", legacy_hash) is False


# ---------------------------------------------------------------- 种子账号权限

def test_seed_viewer_has_no_admin_role():
    """viewer 种子账号只应有 ROLE_VIEWER，不应有 ROLE_ADMIN。"""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    import app.models.entities  # noqa: F401
    import app.core.database as database
    from app.core.bootstrap import seed_data

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=__import__("sqlalchemy.pool", fromlist=["StaticPool"]).StaticPool,
    )
    database.Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    db = Session()
    try:
        seed_data(db)
        from app.models.entities import UserAccount
        viewer = db.query(UserAccount).filter(UserAccount.username == "viewer").first()
        assert viewer is not None, "viewer 种子账号应存在"
        assert "ROLE_VIEWER" in viewer.roles, "viewer 应有 ROLE_VIEWER"
        assert "ROLE_ADMIN" not in viewer.roles, "viewer 不应有 ROLE_ADMIN"

        admin = db.query(UserAccount).filter(UserAccount.username == "admin").first()
        assert admin is not None, "admin 种子账号应存在"
        assert "ROLE_ADMIN" in admin.roles, "admin 应有 ROLE_ADMIN"
    finally:
        db.close()
        engine.dispose()
