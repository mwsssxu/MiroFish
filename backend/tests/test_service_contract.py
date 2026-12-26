"""服务层契约测试：ZepEntityReader / ZepToolsService 在同一组断言下跑两种后端。

zep  = ZepGraphStore(内存假 SDK) + 服务 client 注入（沿用既有测试的 object.__new__ 注入法）
local= LocalGraphStore(SQLite) + graph_store_for 缓存单例
"""

from types import SimpleNamespace

import pytest

from app.config import Config
from app.services import graph_store as graph_store_module
from app.services.graph_store import ZepGraphStore
from app.services.local_graph_store import LocalGraphStore
from app.services.zep_entity_reader import ZepEntityReader
from app.services.zep_tools import ZepToolsService
from fake_zep_sdk import FakeZepClient


def fake_extractor(_ontology, text):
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


@pytest.fixture(params=["zep", "local"])
def wired(request, tmp_path, monkeypatch):
    graph_store_module.reset_local_stores()
    if request.param == "zep":
        client = FakeZepClient(extractor=fake_extractor)
        store = ZepGraphStore(client)
        monkeypatch.setattr(Config, "GRAPH_BACKEND", "zep")
    else:
        path = str(tmp_path / "service_contract.sqlite3")
        store = LocalGraphStore(path, extractor=fake_extractor)
        graph_store_module._LOCAL_STORES[path] = store
        monkeypatch.setattr(Config, "GRAPH_BACKEND", "local")
        monkeypatch.setattr(Config, "GRAPH_DB_PATH", path)
        client = None

    reader = object.__new__(ZepEntityReader)
    reader.client = client
    tools = object.__new__(ZepToolsService)
    tools.client = client
    tools._llm_client = None

    store.create_graph(graph_id="g1", name="demo", description="d")
    store.add_episode(
        graph_id="g1", data="周岚自2024年起担任澜舟科技首席执行官，公司研发智巡平台。",
        created_at="2026-01-05T09:00:00+00:00", source_description="sim", metadata={},
    )
    if hasattr(store, "wait_idle"):
        assert store.wait_idle(timeout=10)

    yield SimpleNamespace(reader=reader, tools=tools, store=store, graph_id="g1", client=client)

    if hasattr(store, "close"):
        store.close()
    graph_store_module.reset_local_stores()


def test_reader_filters_defined_entities(wired):
    filtered = wired.reader.filter_defined_entities(
        wired.graph_id, defined_entity_types=["Company", "Person", "Product"]
    )

    assert sorted(entity.name for entity in filtered.entities) == ["周岚", "智巡平台", "澜舟科技"]
    assert {entity.get_entity_type() for entity in filtered.entities} == {
        "Company", "Person", "Product",
    }
    assert filtered.filtered_count == 3


def test_reader_entity_context_has_incoming_and_outgoing_edges(wired):
    lanzhou = next(node for node in wired.store.list_nodes(wired.graph_id) if node.name == "澜舟科技")

    entity = wired.reader.get_entity_with_context(wired.graph_id, lanzhou.uuid_)

    assert entity is not None
    assert {edge["edge_name"] for edge in entity.related_edges} == {"CEO_OF", "DEVELOPS"}
    assert {edge["direction"] for edge in entity.related_edges} == {"incoming", "outgoing"}
    assert {node["name"] for node in entity.related_nodes} == {"周岚", "智巡平台"}


def test_tools_search_graph_returns_facts(wired):
    result = wired.tools.search_graph(wired.graph_id, "澜舟科技", limit=10)

    assert any("周岚" in fact and "首席执行官" in fact for fact in result.facts)
    assert {edge["name"] for edge in result.edges} == {"CEO_OF", "DEVELOPS"}
    assert all(edge["uuid"] for edge in result.edges)
    assert result.total_count == len(result.facts)


def test_tools_lists_nodes_edges_and_statistics(wired):
    nodes = wired.tools.get_all_nodes(wired.graph_id)
    edges = wired.tools.get_all_edges(wired.graph_id)
    stats = wired.tools.get_graph_statistics(wired.graph_id)

    assert len(nodes) == 3
    assert len(edges) == 2
    assert stats["total_nodes"] == 3
    assert stats["total_edges"] == 2
    assert stats["entity_types"] == {"Company": 1, "Person": 1, "Product": 1}


def test_tools_node_detail_and_node_edges(wired):
    zhou = next(node for node in wired.store.list_nodes(wired.graph_id) if node.name == "周岚")

    detail = wired.tools.get_node_detail(zhou.uuid_)
    edges = wired.tools.get_node_edges(wired.graph_id, zhou.uuid_)

    assert detail is not None and detail.name == "周岚"
    assert [edge.name for edge in edges] == ["CEO_OF"]
    assert edges[0].fact.startswith("周岚自 2024 年起")


def test_reader_get_node_edges_returns_edge_dicts(wired):
    zhou = next(node for node in wired.store.list_nodes(wired.graph_id) if node.name == "周岚")

    direct = wired.reader.get_node_edges(zhou.uuid_)
    via_graph = wired.reader.get_node_edges(zhou.uuid_, graph_id=wired.graph_id)

    for edges in (direct, via_graph):
        assert len(edges) == 1
        assert set(edges[0]) == {
            "uuid", "name", "fact", "source_node_uuid", "target_node_uuid", "attributes",
        }
        assert edges[0]["name"] == "CEO_OF"
        assert edges[0]["uuid"]


def test_memory_updater_episode_write_is_accepted_by_both_backends(wired, monkeypatch):
    from app.services import zep_graph_memory_updater as updater_module
    from app.services.zep_graph_memory_updater import AgentActivity, ZepGraphMemoryUpdater

    if wired.client is not None:
        monkeypatch.setattr(updater_module, "get_zep_client", lambda _key: wired.client)
    updater = ZepGraphMemoryUpdater(
        wired.graph_id, api_key="test-key", simulation_id="sim-contract"
    )
    activity = AgentActivity(
        platform="twitter", agent_id=1, agent_name="Agent 1", action_type="CREATE_POST",
        action_args={"content": "hello"}, round_num=1, timestamp="2026-07-22T12:00:00+08:00",
    )

    processed = updater._send_batch_activities([activity], "twitter")

    assert processed == 1
    assert len(updater._pending_episode_uuids) == 1
    if hasattr(wired.store, "wait_idle"):
        assert wired.store.wait_idle(timeout=10)
    episode = wired.store.get_episode(updater._pending_episode_uuids[0])
    assert episode.processed is True
