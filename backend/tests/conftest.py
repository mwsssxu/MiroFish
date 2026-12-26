"""Shared pytest fixtures: keep the unit suite hermetic (no network).

单测不联网：默认关闭 embedding / rerank 的模型配置（避免读到 .env 后发起真实请求），
并把图谱后端钉在 zep —— 既有 Zep 契约测试用 `service.client = fake_zep_client` 注入，
需要走 ZepGraphStore 适配器；生产默认后端是 local（P6），local 用例自行
monkeypatch `Config.GRAPH_BACKEND = "local"`（见 test_local_* / test_*_contract）。
"""

import pytest

from app.config import Config


@pytest.fixture(autouse=True)
def _disable_embedding_api_by_default(monkeypatch):
    """默认关闭 embedding / rerank 模型配置与 zep 后端，避免单测联网或误写真实库。

    需要验证向量检索、重排或本地后端的用例自行注入依赖或 monkeypatch 配置。
    """

    monkeypatch.setattr(Config, "EMBEDDING_MODEL", "")
    monkeypatch.setattr(Config, "RERANK_MODEL", "")
    monkeypatch.setattr(Config, "GRAPH_BACKEND", "zep")
