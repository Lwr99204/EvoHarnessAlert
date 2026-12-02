"""pytest 全局夹具。

把接入鉴权默认设为 ``INGEST_AUTH_MODE=none``，让既有功能测试不必各自
颁发 token——这是**测试环境显式的选择**，不是生产默认值：生产默认是
``token`` 模式且共享密钥为空时 fail closed（503）。

鉴权语义本身由 ``tests/test_ingest_auth.py`` 用独立 app 实例显式覆盖，
``tests/test_security.py`` 里的集成用例也会自行切回 token 模式。
"""

from __future__ import annotations

import os

import pytest


@pytest.fixture(autouse=True)
def _ingest_auth_off_for_functional_tests(monkeypatch):
    """功能测试默认关闭接入鉴权；需要验鉴权的用例自行覆盖。"""
    monkeypatch.setenv("INGEST_AUTH_MODE", "none")
    # 清掉可能由外部环境残留的密钥，避免用例之间互相污染
    monkeypatch.delenv("INGEST_SHARED_SECRET", raising=False)

    from app.core.config import get_settings

    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def pytest_configure(config):
    """在最早阶段就把编码固定为 utf-8，避免中文 Windows 下 GBK 解码失败。"""
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")