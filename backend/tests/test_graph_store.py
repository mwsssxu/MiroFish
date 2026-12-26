"""GraphStore 接口与 Zep 适配器的契约测试（P0 抽接口）。"""

from types import SimpleNamespace

import pytest

from app.config import Config
from app.services.graph_store import ZepGraphStore, graph_store_for
from app.services.zep_entity_reader import ZepEntityReader
from app.services.zep_tools import ZepToolsService


class Recorder:
    """可调用的假 Zep 方法，记录 (args, kwargs)。"""

    def __init__(self, result=None):
        self.result = result
        self.calls = []

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return self.result


def fake_client():
    graph = SimpleNamespace(
        create=Recorder(),
        get=Recorder(),
        delete=Recorder(),
        set_ontology=Recorder(),
        search=Recorder(SimpleNamespace(edges=[], nodes=[])),
        add=Recorder(SimpleNamespace(uuid_="ep-1")),
        node=SimpleNamespace(
            get=Recorder(),
            get_edges=Recorder([]),
            with_raw_response=SimpleNamespace(get_by_graph_id=Recorder()),
        ),
        edge=SimpleNamespace(
            with_raw_response=SimpleNamespace(get_by_graph_id=Recorder()),
        ),
        episode=SimpleNamespace(get=Recorder(SimpleNamespace(processed=True))),
    )
    batch = SimpleNamespace(
        create=Recorder(SimpleNamespace(batch_id="batch-1")),
        list=Recorder(SimpleNamespace(batches=[], next_cursor=None)),
        add=Recorder([]),
        process=Recorder(),
        get=Recorder(),
        list_items=Recorder(SimpleNamespace(items=[], next_cursor=None)),
    )
    return SimpleNamespace(graph=graph, batch=batch)


def test_graph_store_for_defaults_to_zep_and_wraps_client():
    client = fake_client()

    store = graph_store_for(client)

    assert isinstance(store, ZepGraphStore)
    assert store.client is client


def test_graph_store_for_rejects_unsupported_backend(monkeypatch):
    monkeypatch.setattr(Config, "GRAPH_BACKEND", "sqlite")

    with pytest.raises(ValueError, match="GRAPH_BACKEND='sqlite'"):
        graph_store_for(fake_client())


def test_zep_store_delegates_graph_lifecycle():
    client = fake_client()
    store = ZepGraphStore(client)
    entities = {"A": object()}

    store.create_graph(graph_id="g1", name="n", description="d")
    store.get_graph("g1")
    store.delete_graph("g1")
    store.set_ontology(graph_ids=["g1"], entities=entities, edges=None)

    assert client.graph.create.calls == [
        ((), {"graph_id": "g1", "name": "n", "description": "d"})
    ]
    assert client.graph.get.calls == [(("g1",), {})]
    assert client.graph.delete.calls == [((), {"graph_id": "g1"})]
    assert client.graph.set_ontology.calls == [
        ((), {"graph_ids": ["g1"], "entities": entities, "edges": None})
    ]


def test_zep_store_delegates_reads():
    client = fake_client()
    store = ZepGraphStore(client)

    store.search(graph_id="g1", query="q", limit=10, scope="edges", reranker="cross_encoder")
    store.get_node("n1")
    store.list_node_edges("n1")
    store.get_episode("ep-1")

    assert client.graph.search.calls == [
        (
            (),
            {"graph_id": "g1", "query": "q", "limit": 10, "scope": "edges", "reranker": "cross_encoder"},
        )
    ]
    assert client.graph.node.get.calls == [((), {"uuid_": "n1"})]
    assert client.graph.node.get_edges.calls == [((), {"node_uuid": "n1"})]
    assert client.graph.episode.get.calls == [((), {"uuid_": "ep-1"})]


def test_zep_store_delegates_episode_write_with_text_type():
    client = fake_client()
    store = ZepGraphStore(client)

    episode = store.add_episode(
        graph_id="g1",
        data="hello",
        created_at="2026-01-01T00:00:00+00:00",
        source_description="src",
        metadata={"k": "v"},
    )

    assert episode.uuid_ == "ep-1"
    assert client.graph.add.calls == [
        (
            (),
            {
                "graph_id": "g1",
                "type": "text",
                "data": "hello",
                "created_at": "2026-01-01T00:00:00+00:00",
                "source_description": "src",
                "metadata": {"k": "v"},
            },
        )
    ]


def test_zep_store_delegates_batch_api():
    client = fake_client()
    store = ZepGraphStore(client)

    store.create_batch(metadata={"op": "1"})
    store.list_batches(limit=100, cursor=3)
    store.add_batch_items(batch_id="b1", items=["item"])
    store.process_batch(batch_id="b1")
    store.get_batch(batch_id="b1")
    store.list_batch_items(batch_id="b1", limit=100, cursor=None)

    assert client.batch.create.calls == [((), {"metadata": {"op": "1"}})]
    assert client.batch.list.calls == [((), {"limit": 100, "cursor": 3})]
    assert client.batch.add.calls == [((), {"batch_id": "b1", "items": ["item"]})]
    assert client.batch.process.calls == [((), {"batch_id": "b1"})]
    assert client.batch.get.calls == [((), {"batch_id": "b1"})]
    assert client.batch.list_items.calls == [
        ((), {"batch_id": "b1", "limit": 100, "cursor": None})
    ]


def test_services_route_through_store_and_keep_client_injection():
    client = fake_client()

    tools = object.__new__(ZepToolsService)
    tools.client = client
    reader = object.__new__(ZepEntityReader)
    reader.client = client

    assert isinstance(tools.store, ZepGraphStore)
    assert tools.store.client is client
    assert reader.store.client is client

    other = fake_client()
    tools.client = other
    assert tools.store.client is other


def test_config_validate_reports_unsupported_graph_backend(monkeypatch):
    monkeypatch.setattr(Config, "GRAPH_BACKEND", "sqlite")
    monkeypatch.setattr(Config, "LLM_API_KEY", "k")
    monkeypatch.setattr(Config, "ZEP_API_KEY", "k")
    monkeypatch.delenv("ZEP_API_URL", raising=False)

    errors = Config.validate()

    assert any("GRAPH_BACKEND" in message for message in errors)


def test_config_validate_accepts_default_backend(monkeypatch):
    monkeypatch.setattr(Config, "GRAPH_BACKEND", "zep")
    monkeypatch.setattr(Config, "LLM_API_KEY", "k")
    monkeypatch.setattr(Config, "ZEP_API_KEY", "k")
    monkeypatch.delenv("ZEP_API_URL", raising=False)

    assert Config.validate() == []
