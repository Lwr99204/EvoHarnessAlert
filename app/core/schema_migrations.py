"""幂等的表结构补丁。

项目没有引入 Alembic：建表靠 `Base.metadata.create_all`。它只会创建缺失的表，
不会给已存在的表补列，于是「代码已升级、库还是老结构」时会在写入处报
`Unknown column 'tenant_id' in 'field list'`。

这里在启动时做最小限度的补列：只处理已经发生过的结构变更，缺什么补什么，
重复执行无副作用。新增结构变更时追加到 MODIFICATIONS，不要回头改写历史条目。
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine


@dataclass(frozen=True)
class ColumnAddition:
    """给已存在的表补一列，并在需要时补索引。"""

    table: str
    column: str
    ddl_type: str = "VARCHAR(64) NOT NULL DEFAULT 'default'"
    index: bool = True


# 按时间顺序追加；每条都必须能在老库上重复执行。
MODIFICATIONS: tuple[ColumnAddition, ...] = (
    # 2026-11：多租户字段。老库没有这一列，写入时报 Unknown column。
    ColumnAddition(table="alert_events", column="tenant_id"),
    ColumnAddition(table="incidents", column="tenant_id"),
)


def _index_name(table: str, column: str) -> str:
    return f"ix_{table}_{column}"


def _column_names(engine: Engine, table: str) -> set[str] | None:
    inspector = inspect(engine)
    if table not in inspector.get_table_names():
        return None
    return {item["name"] for item in inspector.get_columns(table)}


def _index_names(engine: Engine, table: str) -> set[str]:
    return {item["name"] for item in inspect(engine).get_indexes(table)}


def apply_pending_migrations(
    engine: Engine,
    modifications: tuple[ColumnAddition, ...] = MODIFICATIONS,
) -> list[str]:
    """补齐缺失的列，返回本次实际执行过的 DDL 描述。"""

    applied: list[str] = []
    for change in modifications:
        columns = _column_names(engine, change.table)
        if columns is None or change.column in columns:
            continue
        with engine.begin() as connection:
            connection.execute(text(f"ALTER TABLE {change.table} ADD COLUMN {change.column} {change.ddl_type}"))
            applied.append(f"ALTER TABLE {change.table} ADD COLUMN {change.column}")
            if change.index and _index_name(change.table, change.column) not in _index_names(engine, change.table):
                connection.execute(
                    text(f"CREATE INDEX {_index_name(change.table, change.column)} ON {change.table} ({change.column})")
                )
                applied.append(f"CREATE INDEX {_index_name(change.table, change.column)}")
    return applied