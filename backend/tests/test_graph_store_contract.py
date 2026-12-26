"""GraphStore 契约测试：同一组断言跑 ZepGraphStore(内存假 SDK) 与 LocalGraphStore。

不变量：任何 GraphStore 实现都必须满足这些断言（返回对象字段、合并规则、批处理状态机、
检索 scope/limit、删除清理）。后端已知差异不在此断言：
  - get_graph 未命中：Zep 抛 NotFoundError / local 返回 None；
  - 处理时机：Zep 异步、local 走后台 worker —— 用 settle() 收敛后再断言。
"""

from types import SimpleNamespace

import pytest

from app.services.graph_store import ZepGraphStore
from app.services.local_graph_store import LocalGraphStore
from fake_zep_sdk import FakeZepClient


def fake_extractor(_ontology, text):
    if "失败" in text:
        raise RuntimeError("extractor boom")
    if "澜舟科技" not in text:
        return {"entities": [], "edges": []}
    return {
        "entities": [
            {"name": "澜舟科技", "type": "Company", "summary": "风电智能运维公司"},
            {"name": "周岚", "type": "Person", "summary": "首席执行官"},
            {"name": "智巡平台", "type": "Product", "summary": "识别风机叶片异常"},
        ],
        "edges": [
            {"source": "周岚", "target": "澜舟科技", "type": "CEO_OF",
             "fact": "周岚自 2024 年起担任澜舟科技首席执行官"},
            {"source": "澜舟科技", "target": "智巡平台", "type": "DEVELOPS",
             "fact": "澜舟科技研发了智巡平台"},
        ],
    }


def settle(store):
    if hasattr(store, "wait_idle"):
        assert store.wait_idle(timeout=10), "local worker did not drain"


def batch_item(graph_id, text):
    return SimpleNamespace(
        type="graph_episode", graph_id=graph_id, data=text, data_type="text",
        source_description="chunk", metadata={},
    )


@pytest.fixture(params=["zep", "local"])
def store(request, tmp_path):
    if request.param == "zep":
        s = ZepGraphStore(FakeZepClient(extractor=fake_extractor))
    else:
        s = LocalGraphStore(str(tmp_path / "contract.sqlite3"), extractor=fake_extractor)
    s.create_graph(graph_id="g1", name="demo", description="contract")
    yield s
    if hasattr(s, "close"):
        s.close()


def ingest(store, graph_id="g1", text="周岚自2024年起担任澜舟科技首席执行官。"):
    episode = store.add_episode(
        graph_id=graph_id, data=text, created_at="2026-01-05T09:00:00+00:00",
        source_description="sim", metadata={"round": 1},
    )
    settle(store)
    return episode


# --------------------------------------------------------------- 生命周期
def test_create_and_get_graph(store):
    graph = store.get_graph("g1")

    assert getattr(graph, "name", None) == "demo"


def test_set_ontology_accepts_typed_entity_and_edge_definitions(store):
    class Company:
        """公司"""

        model_fields = {"identifier": SimpleNamespace(description="稳定标识")}

    class CEO_OF:
        """担任首席执行官"""

    source_target = SimpleNamespace(source="Person", target="Company")

    store.set_ontology(
        graph_ids=["g1"],
        entities={"Company": Company},
        edges={"CEO_OF": (CEO_OF, [source_target])},
    )

    assert getattr(store.get_graph("g1"), "name", None) == "demo"


def test_delete_graph_removes_its_data(store):
    ingest(store)
    assert store.list_nodes("g1")

    store.delete_graph("g1")

    assert store.list_nodes("g1") == []
    assert store.list_edges("g1") == []


# --------------------------------------------------------------- 写入与合并
def test_add_episode_becomes_processed(store):
    episode = store.add_episode(
        graph_id="g1", data="周岚担任澜舟科技首席执行官。",
        created_at="2026-01-05T09:00:00+00:00", source_description="sim", metadata={},
    )
    assert getattr(episode, "uuid_", None) or getattr(episode, "uuid", None)

    settle(store)

    episode_uuid = getattr(episode, "uuid_", None) or episode.uuid
    assert store.get_episode(episode_uuid).processed is True


def test_ingest_creates_typed_nodes_and_edges(store):
    ingest(store)

    nodes = {node.name: node for node in store.list_nodes("g1")}
    assert set(nodes) == {"澜舟科技", "周岚", "智巡平台"}
    assert "Company" in nodes["澜舟科技"].labels
    assert "Person" in nodes["周岚"].labels
    assert nodes["周岚"].summary == "首席执行官"
    assert isinstance(nodes["周岚"].attributes, dict)

    edges = {edge.name: edge for edge in store.list_edges("g1")}
    assert set(edges) == {"CEO_OF", "DEVELOPS"}
    assert edges["CEO_OF"].fact.startswith("周岚自 2024 年起")
    assert edges["CEO_OF"].source_node_uuid == nodes["周岚"].uuid_
    assert edges["CEO_OF"].target_node_uuid == nodes["澜舟科技"].uuid_
    assert edges["CEO_OF"].valid_at is not None


def test_same_entity_and_edge_are_merged_across_episodes(store):
    ingest(store)
    ingest(store, text="澜舟科技由周岚带领，继续研发智巡平台。")

    nodes = store.list_nodes("g1")
    edges = store.list_edges("g1")
    assert len([node for node in nodes if node.name == "周岚"]) == 1
    assert len([edge for edge in edges if edge.name == "CEO_OF"]) == 1
    assert len(edges) == 2


# --------------------------------------------------------------- 读取
def test_get_node_and_list_node_edges(store):
    ingest(store)
    zhou = next(node for node in store.list_nodes("g1") if node.name == "周岚")

    detail = store.get_node(zhou.uuid_)
    edges = store.list_node_edges(zhou.uuid_)

    assert detail.name == "周岚"
    assert [edge.name for edge in edges] == ["CEO_OF"]
    for attr in ("uuid_", "name", "fact", "source_node_uuid", "target_node_uuid",
                 "attributes", "created_at", "valid_at", "invalid_at", "expired_at"):
        assert hasattr(edges[0], attr), attr


def test_list_edges_respects_max_items(store):
    ingest(store)

    assert len(store.list_edges("g1", max_items=1)) == 1


def test_list_nodes_and_edges_return_everything_even_with_small_pages(store):
    ingest(store)

    assert len(store.list_nodes("g1", page_size=1)) == 3
    assert len(store.list_edges("g1", page_size=1)) == 2
    assert len(store.list_nodes("g1", page_size=1, max_items=2)) == 2


# --------------------------------------------------------------- 检索
def test_search_edges_by_literal_term_and_limit(store):
    ingest(store)

    result = store.search(graph_id="g1", query="澜舟科技", limit=10, scope="edges",
                          reranker="cross_encoder")

    assert {edge.name for edge in result.edges} == {"CEO_OF", "DEVELOPS"}
    assert result.nodes == []
    limited = store.search(graph_id="g1", query="澜舟科技", limit=1, scope="edges",
                           reranker="cross_encoder")
    assert len(limited.edges) == 1


def test_search_nodes_scope(store):
    ingest(store)

    result = store.search(graph_id="g1", query="周岚", limit=10, scope="nodes",
                          reranker="cross_encoder")

    assert [node.name for node in result.nodes] == ["周岚"]


def test_search_both_scope_returns_edges_and_nodes(store):
    ingest(store)

    result = store.search(graph_id="g1", query="澜舟科技", limit=10, scope="both",
                          reranker="cross_encoder")

    assert result.edges and result.nodes


def test_search_unknown_term_returns_nothing(store):
    ingest(store)

    result = store.search(graph_id="g1", query="完全无关的词汇", limit=10, scope="both",
                          reranker="cross_encoder")

    assert result.edges == [] and result.nodes == []


# --------------------------------------------------------------- 批处理
def test_batch_lifecycle_reaches_succeeded_with_progress(store):
    batch = store.create_batch(metadata={"op": "op-1"})
    store.add_batch_items(batch_id=batch.batch_id, items=[
        batch_item("g1", "周岚担任澜舟科技首席执行官。"),
        batch_item("g1", "澜舟科技研发了智巡平台。"),
    ])

    store.process_batch(batch_id=batch.batch_id)
    settle(store)

    info = store.get_batch(batch_id=batch.batch_id)
    assert info.status == "succeeded"
    assert info.progress.percent_complete == 100
    assert info.progress.succeeded_items == 2
    items = store.list_batch_items(batch_id=batch.batch_id, limit=10, cursor=None)
    assert [item.sequence_index for item in items.items] == [0, 1]
    assert {item.status for item in items.items} == {"succeeded"}


def test_batch_partial_failure_is_reported_per_item(store):
    batch = store.create_batch(metadata={})
    store.add_batch_items(batch_id=batch.batch_id, items=[
        batch_item("g1", "周岚担任澜舟科技首席执行官。"),
        batch_item("g1", "这条会失败"),
    ])

    store.process_batch(batch_id=batch.batch_id)
    settle(store)

    info = store.get_batch(batch_id=batch.batch_id)
    assert info.status == "partial"
    assert info.progress.succeeded_items == 1
    assert info.progress.failed_items == 1


def test_list_batches_includes_created_batch(store):
    batch = store.create_batch(metadata={"op": "op-list"})

    page = store.list_batches(limit=10, cursor=None)

    assert batch.batch_id in [item.batch_id for item in page.batches]


# --------------------------------------------------------------- 实现等价性
def test_both_backends_produce_the_same_ingest_shape(tmp_path):
    zep = ZepGraphStore(FakeZepClient(extractor=fake_extractor))
    local = LocalGraphStore(str(tmp_path / "equivalence.sqlite3"), extractor=fake_extractor)

    shapes = []
    for candidate in (zep, local):
        candidate.create_graph(graph_id="g1", name="demo", description="d")
        candidate.add_episode(
            graph_id="g1", data="周岚自2024年起担任澜舟科技首席执行官。",
            created_at="2026-01-05T09:00:00+00:00", source_description="sim", metadata={},
        )
        settle(candidate)
        nodes = candidate.list_nodes("g1")
        edges = candidate.list_edges("g1")
        found = candidate.search(graph_id="g1", query="澜舟科技", limit=10, scope="both",
                                 reranker="cross_encoder")
        shapes.append({
            "nodes": sorted((node.name, tuple(sorted(node.labels)), node.summary) for node in nodes),
            "edges": sorted((edge.name, edge.fact) for edge in edges),
            "search_facts": sorted(edge.fact for edge in found.edges),
        })

    assert shapes[0] == shapes[1]
    local.close()
