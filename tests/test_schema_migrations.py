"""老库结构补丁的回归测试。

背景：`Base.metadata.create_all` 只建缺失的表，不给已有表补列。
多租户字段上线后，用旧数据卷启动的实例在写入时会报
`Unknown column 'tenant_id' in 'field list'`，这里确保补列逻辑能兜住。
"""

from sqlalchemy import create_engine, inspect, text

from app.core.schema_migrations import ColumnAddition, apply_pending_migrations


def _legacy_engine(tmp_path, tables=("alert_events", "incidents")):
    """造一个「没有 tenant_id 列」的老库。"""

    engine = create_engine(f"sqlite:///{tmp_path / 'legacy.sqlite3'}")
    with engine.begin() as connection:
        for table in tables:
            connection.execute(text(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, title TEXT NOT NULL)"))
            connection.execute(text(f"INSERT INTO {table} (title) VALUES ('历史数据')"))
    return engine


def test_adds_missing_tenant_column_to_legacy_tables(tmp_path):
    engine = _legacy_engine(tmp_path)

    applied = apply_pending_migrations(engine)

    assert len(applied) == 4  # 两张表各一条 ADD COLUMN + 一条 CREATE INDEX
    inspector = inspect(engine)
    for table in ("alert_events", "incidents"):
        assert "tenant_id" in {item["name"] for item in inspector.get_columns(table)}
        assert "ix_{0}_tenant_id".format(table) in {item["name"] for item in inspector.get_indexes(table)}


def test_existing_rows_get_default_tenant(tmp_path):
    engine = _legacy_engine(tmp_path)

    apply_pending_migrations(engine)

    with engine.connect() as connection:
        for table in ("alert_events", "incidents"):
            values = [row[0] for row in connection.execute(text(f"SELECT tenant_id FROM {table}"))]
            assert values == ["default"]


def test_idempotent_on_second_run(tmp_path):
    engine = _legacy_engine(tmp_path)
    apply_pending_migrations(engine)

    assert apply_pending_migrations(engine) == []


def test_skips_missing_tables(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'empty.sqlite3'}")

    assert apply_pending_migrations(engine) == []


def test_custom_modification_is_applied_once(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'custom.sqlite3'}")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE demo (id INTEGER PRIMARY KEY)"))
    change = ColumnAddition(table="demo", column="trace_id", ddl_type="VARCHAR(32) NOT NULL DEFAULT ''", index=False)

    first = apply_pending_migrations(engine, (change,))
    second = apply_pending_migrations(engine, (change,))

    assert first == ["ALTER TABLE demo ADD COLUMN trace_id"]
    assert second == []
    assert "trace_id" in {item["name"] for item in inspect(engine).get_columns("demo")}


def _accounts_engine(path):
    """只建 user_accounts 表，模拟「已经播种过账号」的历史库。"""

    import app.models.entities  # noqa: F401  注册表结构
    from app.core.database import Base

    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.tables["user_accounts"].create(bind=engine)
    return engine


def test_legacy_viewer_admin_role_is_demoted(tmp_path):
    """历史库里 viewer 仍是 ROLE_ADMIN，数据修复必须把它收回 ROLE_VIEWER。"""

    engine = _accounts_engine(tmp_path / "legacy.sqlite3")
    with engine.begin() as connection:
        connection.execute(text("INSERT INTO user_accounts (username, display_name, password_hash, roles_csv, tenant_id, created_at) VALUES ('admin','管理员','x','ROLE_ADMIN','default',CURRENT_TIMESTAMP)"))
        connection.execute(text("INSERT INTO user_accounts (username, display_name, password_hash, roles_csv, tenant_id, created_at) VALUES ('viewer','值班员','x','ROLE_ADMIN','default',CURRENT_TIMESTAMP)"))

    applied = apply_pending_migrations(engine)

    assert any("viewer 种子账号去管理员角色" in item for item in applied)
    with engine.begin() as connection:
        roles = dict(connection.execute(text("SELECT username, roles_csv FROM user_accounts")).all())
    assert roles["viewer"] == "ROLE_VIEWER"
    assert roles["admin"] == "ROLE_ADMIN"


def test_data_fix_is_idempotent(tmp_path):
    """第二次执行不应再改到任何行。"""

    engine = _accounts_engine(tmp_path / "legacy2.sqlite3")
    with engine.begin() as connection:
        connection.execute(text("INSERT INTO user_accounts (username, display_name, password_hash, roles_csv, tenant_id, created_at) VALUES ('viewer','值班员','x','ROLE_ADMIN','default',CURRENT_TIMESTAMP)"))

    assert any("viewer" in item for item in apply_pending_migrations(engine))
    assert apply_pending_migrations(engine) == []


def test_data_fix_skipped_when_table_missing(tmp_path):
    """老库里连账号表都没有时不应报错。"""

    engine = create_engine(f"sqlite:///{tmp_path / 'empty.sqlite3'}")

    assert apply_pending_migrations(engine) == []
