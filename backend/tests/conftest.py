"""Shared pytest fixtures: keep the unit suite hermetic (no network)."""

import pytest

from app.config import Config


@pytest.fixture(autouse=True)
def _disable_embedding_api_by_default(monkeypatch):
    """默认关闭 embedding 模型配置，避免单测读到 .env 后发起真实请求。

    需要验证向量检索的用例自行注入 embedder 或 monkeypatch EMBEDDING_MODEL。
    """

    monkeypatch.setattr(Config, "EMBEDDING_MODEL", "")
