"""LocalGraphStore（SQLite + FTS5）契约测试：不联网，抽取器用假实现。"""

from types import SimpleNamespace

import pytest

from app.config import Config
from app.services import graph_store
from app.services.graph_store import create_backend_client, graph_store_for
from app.services.local_graph_store import LocalGraphStore


def fake_extractor(ontology, text):
    """固定返回澜舟科技语料的抽取结果；含 '失败' 的文本抛错用于测 partial。"""
    if "失败" in text:
        raise RuntimeError("extractor boom")
    if "澜舟科技" not in text:
        return {"entities": [], "edges": []}
    return {
        "entities": [
            {"name": "澜舟科技", "type": "Company", "summary": "风电智能运维公司"},
            {"name": "周岚", "type": "Person", "summary": "首席执行官"},
            {"name": "智巡平台", "type": "Product", "summary": "风机叶片异常识别"},
        ],
        "edges": [
            {"source": "周岚", "target": "澜舟科技", "type": "CEO_OF",
             "fact": "周岚自 2024 年起担任澜舟科技首席执行官"},
            {"source": "澜舟科技", "target": "智巡平台", "type": "DEVELOPS",
             "fact": "澜舟科技研发了智巡平台"},
        ],
    }


class FakeEntityModel:
    """模拟 Zep 动态创建的 pydantic 实体类（只用到 __doc__ 与 model_fields）。"""

    model_fields = {"identifier": SimpleNamespace(description="稳定标识")}


class FakeCompany(FakeEntityModel):
    """公司"""


class FakeProduct(FakeEntityModel):
    """产品"""


class FakeEdgeModel:
    """雇佣关系"""


class FakeSourceTarget:
    source = "Person"
    target = "Company"


@pytest.fixture()
def store(tmp_path):
    s = LocalGraphStore(str(tmp_path / "graph.sqlite3"), extractor=fake_extractor)
    yield s
    s.close()


def _batch_item(graph_id, text):
    return SimpleNamespace(
        type="graph_episode",
        graph_id=graph_id,
        data=text,
        data_type="text",
        source_description="doc chunk",
        metadata={"chunk_index": 0},
    )


def _seed_graph(store, graph_id="g1"):
    store.create_graph(graph_id=graph_id, name="demo", description="d")
    store.set_ontology(
        graph_ids=[graph_id],
        entities={"Company": FakeCompany, "Person": FakeEntityModel, "Product": FakeProduct},
        edges={"CEO_OF": (FakeEdgeModel, [FakeSourceTarget()]),
               "DEVELOPS": (FakeEdgeModel, [FakeSourceTarget()])},
    )


def test_graph_lifecycle_and_ontology_roundtrip(store):
    _seed_graph(store)

    graph = store.get_graph("g1")
    assert graph.name == "demo"

    ontology_row = store._conn.execute(
        "SELECT ontology FROM graphs WHERE graph_id='g1'"
    ).fetchone()
    assert "Company" in ontology_row["ontology"]
    assert "CEO_OF" in ontology_row["ontology"]

    store.delete_graph("g1")
    assert store.get_graph("g1") is None
    assert store.list_nodes("g1") == []
    assert store.list_edges("g1") == []


def test_batch_ingest_builds_nodes_edges_and_reports_succeeded(store):
    _seed_graph(store)
    batch = store.create_batch(metadata={"op": "op-1"})
    items = store.add_batch_items(
        batch_id=batch.batch_id,
        items=[_batch_item("g1", "澜舟科技总部位于星港市，周岚担任首席执行官。")],
    )
    assert [i.sequence_index for i in items] == [0]

    store.process_batch(batch_id=batch.batch_id)
    assert store.wait_idle(timeout=10)

    info = store.get_batch(batch_id=batch.batch_id)
    assert info.status == "succeeded"
    assert info.progress.percent_complete == 100
    assert info.progress.succeeded_items == 1
    page = store.list_batch_items(batch_id=batch.batch_id, limit=10, cursor=None)
    assert page.items[0].status == "succeeded"

    nodes = {n.name: n for n in store.list_nodes("g1")}
    assert set(nodes) == {"澜舟科技", "周岚", "智巡平台"}
    assert "Company" in nodes["澜舟科技"].labels
    assert nodes["周岚"].summary == "首席执行官"

    edges = {e.name: e for e in store.list_edges("g1")}
    assert set(edges) == {"CEO_OF", "DEVELOPS"}
    assert edges["CEO_OF"].fact.startswith("周岚自 2024 年起")
    assert edges["CEO_OF"].source_node_uuid == nodes["周岚"].uuid_
    assert edges["CEO_OF"].target_node_uuid == nodes["澜舟科技"].uuid_
    assert edges["CEO_OF"].valid_at is not None


def test_batch_partial_failure_marks_partial(store):
    _seed_graph(store)
    batch = store.create_batch(metadata={})
    store.add_batch_items(
        batch_id=batch.batch_id,
        items=[
            _batch_item("g1", "澜舟科技由周岚创立"),
            _batch_item("g1", "这段会失败"),
        ],
    )
    store.process_batch(batch_id=batch.batch_id)
    assert store.wait_idle(timeout=10)

    info = store.get_batch(batch_id=batch.batch_id)
    assert info.status == "partial"
    assert info.progress.succeeded_items == 1
    assert info.progress.failed_items == 1


def test_add_episode_processes_async_and_merges_same_entity(store):
    _seed_graph(store)

    first = store.add_episode(
        graph_id="g1",
        data="周岚是澜舟科技的首席执行官。",
        created_at="2026-01-05T09:00:00+00:00",
        source_description="sim",
        metadata={"round": 1},
    )
    assert first.processed is False

    assert store.wait_idle(timeout=10)
    assert store.get_episode(first.uuid_).processed is True

    second = store.add_episode(
        graph_id="g1",
        data="澜舟科技由周岚带领，专注风电运维。",
        created_at="2026-01-06T09:00:00+00:00",
        source_description="sim",
        metadata={"round": 2},
    )
    assert store.wait_idle(timeout=10)
    assert store.get_episode(second.uuid_).processed is True

    nodes = store.list_nodes("g1")
    assert len([n for n in nodes if n.name == "周岚"]) == 1
    zhou = next(n for n in nodes if n.name == "周岚")
    assert zhou.summary.count("首席执行官") >= 1
    assert len([e for e in store.list_edges("g1") if e.name == "CEO_OF"]) == 1


def test_search_edges_and_nodes_with_fts_and_short_query(store):
    _seed_graph(store)
    batch = store.create_batch(metadata={})
    store.add_batch_items(
        batch_id=batch.batch_id,
        items=[_batch_item("g1", "周岚自2024年起担任澜舟科技首席执行官。")],
    )
    store.process_batch(batch_id=batch.batch_id)
    assert store.wait_idle(timeout=10)

    edges = store.search(graph_id="g1", query="澜舟科技", limit=10, scope="edges", reranker="cross_encoder")
    assert {e.name for e in edges.edges} == {"CEO_OF", "DEVELOPS"}
    assert all("澜舟科技" in e.fact for e in edges.edges)
    assert edges.nodes == []

    short = store.search(graph_id="g1", query="周岚", limit=10, scope="nodes", reranker="cross_encoder")
    assert [n.name for n in short.nodes] == ["周岚"]

    both = store.search(graph_id="g1", query="澜舟科技", limit=10, scope="both", reranker="cross_encoder")
    assert both.edges and both.nodes

    none = store.search(graph_id="g1", query="不存在的词", limit=10, scope="edges", reranker="cross_encoder")
    assert none.edges == []


def test_node_detail_and_node_edges(store):
    _seed_graph(store)
    store.add_episode(
        graph_id="g1",
        data="周岚担任澜舟科技CEO",
        created_at="2026-01-05T09:00:00+00:00",
        source_description="sim",
        metadata={},
    )
    assert store.wait_idle(timeout=10)

    zhou = next(n for n in store.list_nodes("g1") if n.name == "周岚")
    detail = store.get_node(zhou.uuid_)
    assert detail.name == "周岚"
    assert store.get_node("missing") is None

    edges = store.list_node_edges(zhou.uuid_)
    assert len(edges) == 1
    assert edges[0].name == "CEO_OF"
    # 消费者（zep_entity_reader / zep_tools）依赖的属性都存在
    for attr in ("uuid_", "name", "fact", "source_node_uuid", "target_node_uuid",
                 "attributes", "created_at", "valid_at", "invalid_at", "expired_at"):
        assert hasattr(edges[0], attr)


def test_graph_store_for_local_is_cached_per_db_path(tmp_path, monkeypatch):
    graph_store.reset_local_stores()
    monkeypatch.setattr(Config, "GRAPH_BACKEND", "local")
    db_path = str(tmp_path / "cached.sqlite3")

    first = graph_store_for(db_path=db_path)
    second = graph_store_for(db_path=db_path)

    assert isinstance(first, LocalGraphStore)
    assert first is second
    graph_store.reset_local_stores()


def test_create_backend_client_returns_none_for_local(monkeypatch):
    monkeypatch.setattr(Config, "GRAPH_BACKEND", "local")

    assert create_backend_client(None, lambda _key: object()) is None


def test_create_backend_client_requires_key_for_zep(monkeypatch):
    monkeypatch.setattr(Config, "GRAPH_BACKEND", "zep")
    monkeypatch.setattr(Config, "ZEP_API_KEY", None)

    with pytest.raises(ValueError, match="ZEP_API_KEY"):
        create_backend_client(None, lambda _key: object())


def test_config_validate_local_backend_needs_no_zep_key(monkeypatch):
    monkeypatch.setattr(Config, "GRAPH_BACKEND", "local")
    monkeypatch.setattr(Config, "LLM_API_KEY", "k")
    monkeypatch.setattr(Config, "ZEP_API_KEY", None)
    monkeypatch.delenv("ZEP_API_URL", raising=False)

    assert Config.validate() == []


def test_long_natural_language_query_falls_back_to_mentioned_entity(store):
    """无向量时的兜底：「关于X的所有信息…」这类长查询按名字出现在查询里的节点召回。"""
    _seed_graph(store)
    store.add_episode(
        graph_id="g1", data="周岚担任澜舟科技首席执行官。",
        created_at="2026-01-05T09:00:00+00:00", source_description="sim", metadata={},
    )
    assert store.wait_idle(timeout=10)

    query = "关于周岚的所有信息、活动、事件、关系和背景"
    edges = store.search(graph_id="g1", query=query, limit=5, scope="edges", reranker="rrf")
    nodes = store.search(graph_id="g1", query=query, limit=5, scope="nodes", reranker="rrf")

    assert [edge.name for edge in edges.edges] == ["CEO_OF"]
    assert [node.name for node in nodes.nodes] == ["周岚"]


def test_unrelated_long_query_still_returns_nothing(store):
    _seed_graph(store)
    store.add_episode(
        graph_id="g1", data="周岚担任澜舟科技首席执行官。",
        created_at="2026-01-05T09:00:00+00:00", source_description="sim", metadata={},
    )
    assert store.wait_idle(timeout=10)

    result = store.search(graph_id="g1", query="关于火星殖民计划的全部资料",
                          limit=5, scope="both", reranker="rrf")

    assert result.edges == [] and result.nodes == []
