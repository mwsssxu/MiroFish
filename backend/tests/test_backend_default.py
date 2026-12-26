"""P6：默认图谱后端切到 local —— 默认值、启动校验、人设检索在 local 下可用。"""

import os
import subprocess
import sys
from pathlib import Path

from app.config import Config
from app.services import graph_store as graph_store_module
from app.services.local_graph_store import LocalGraphStore
from app.services.oasis_profile_generator import OasisProfileGenerator
from app.services.zep_entity_reader import EntityNode

BACKEND_ROOT = Path(__file__).resolve().parents[1]


def test_default_backend_is_local_without_env_override():
    """不设 GRAPH_BACKEND 时默认 local，且 validate() 不要求 ZEP_API_KEY。"""
    env = {key: value for key, value in os.environ.items() if key != "GRAPH_BACKEND"}
    env["LLM_API_KEY"] = "test-key"
    code = (
        "from app.config import Config;"
        "print(Config.GRAPH_BACKEND, Config.requires_zep(), Config.validate())"
    )

    result = subprocess.run(
        [sys.executable, "-c", code], cwd=BACKEND_ROOT, env=env,
        capture_output=True, text=True, check=True,
    )

    assert result.stdout.strip() == "local False []"


def test_local_backend_validate_ignores_missing_zep_key(monkeypatch):
    monkeypatch.setattr(Config, "GRAPH_BACKEND", "local")
    monkeypatch.setattr(Config, "LLM_API_KEY", "k")
    monkeypatch.setattr(Config, "ZEP_API_KEY", None)
    monkeypatch.delenv("ZEP_API_URL", raising=False)

    assert Config.validate() == []


def test_zep_backend_still_reported_as_requiring_its_key(monkeypatch):
    monkeypatch.setattr(Config, "GRAPH_BACKEND", "zep")
    monkeypatch.setattr(Config, "LLM_API_KEY", "k")
    monkeypatch.setattr(Config, "ZEP_API_KEY", None)
    monkeypatch.delenv("ZEP_API_URL", raising=False)

    errors = Config.validate()

    assert any("ZEP_API_KEY" in message for message in errors)


def test_profile_context_search_runs_on_local_backend_without_zep_client(tmp_path, monkeypatch):
    """local 后端没有 Zep 客户端，也必须能用人设检索拿到图谱上下文。"""
    path = str(tmp_path / "profile_context.sqlite3")
    graph_store_module.reset_local_stores()
    store = LocalGraphStore(path, extractor=lambda _o, _t: {
        "entities": [
            {"name": "周岚", "type": "Person", "summary": "澜舟科技首席执行官"},
            {"name": "澜舟科技", "type": "Company", "summary": "风电智能运维公司"},
        ],
        "edges": [
            {"source": "周岚", "target": "澜舟科技", "type": "CEO_OF",
             "fact": "周岚自 2024 年起担任澜舟科技首席执行官"},
        ],
    })
    graph_store_module._LOCAL_STORES[path] = store
    monkeypatch.setattr(Config, "GRAPH_BACKEND", "local")
    monkeypatch.setattr(Config, "GRAPH_DB_PATH", path)
    monkeypatch.setattr(Config, "ZEP_API_KEY", None)
    store.create_graph(graph_id="g1", name="demo", description="d")
    store.add_episode(graph_id="g1", data="周岚担任澜舟科技首席执行官。",
                      created_at="2026-01-05T09:00:00+00:00", source_description="sim",
                      metadata={})
    assert store.wait_idle(timeout=10)

    generator = object.__new__(OasisProfileGenerator)
    generator.zep_client = None
    generator.zep_api_key = None
    generator.graph_id = "g1"
    entity = EntityNode(uuid="node-1", name="周岚", labels=["Entity", "Person"],
                        summary="首席执行官", attributes={})

    context = generator._search_zep_for_entity(entity)

    assert any("首席执行官" in fact for fact in context["facts"]), context
    assert context["context"]
    graph_store_module.reset_local_stores()


def test_zep_backend_profile_search_stays_disabled_without_a_client(monkeypatch):
    monkeypatch.setattr(Config, "GRAPH_BACKEND", "zep")
    generator = object.__new__(OasisProfileGenerator)
    generator.zep_client = None
    generator.zep_api_key = None
    generator.graph_id = "g1"
    entity = EntityNode(uuid="node-1", name="周岚", labels=["Entity", "Person"],
                        summary="首席执行官", attributes={})

    context = generator._search_zep_for_entity(entity)

    assert context == {"facts": [], "node_summaries": [], "context": ""}
