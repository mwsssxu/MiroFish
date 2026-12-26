"""本地后端端到端测试：Flask API + LocalGraphStore，全程不联网、不需要 ZEP_API_KEY。"""

from types import SimpleNamespace

import pytest

from app import create_app
from app.config import Config
from app.services import graph_store as graph_store_module
from app.services.graph_builder import GraphBuilderService
from app.services.local_graph_store import LocalGraphStore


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


def toy_embedder(texts):
    """2 维玩具向量：首席执行官 ≈ 负责人 落在同一维（验证向量通道经 API 生效）。"""
    return [
        [float(any(k in text for k in ("CEO", "首席", "负责人"))),
         float(any(k in text for k in ("平台", "产品")))]
        for text in texts
    ]


ONTOLOGY = {
    "entity_types": [
        {"name": "Company", "description": "公司", "attributes": []},
        {"name": "Person", "description": "人物", "attributes": []},
        {"name": "Product", "description": "产品", "attributes": []},
    ],
    "edge_types": [
        {"name": "CEO_OF", "description": "担任首席执行官",
         "source_targets": [{"source": "Person", "target": "Company"}], "attributes": []},
        {"name": "DEVELOPS", "description": "研发产品",
         "source_targets": [{"source": "Company", "target": "Product"}], "attributes": []},
    ],
}


@pytest.fixture()
def local_backend(tmp_path, monkeypatch):
    path = str(tmp_path / "e2e.sqlite3")
    graph_store_module.reset_local_stores()
    store = LocalGraphStore(path, extractor=fake_extractor, embedder=toy_embedder)
    graph_store_module._LOCAL_STORES[path] = store
    monkeypatch.setattr(Config, "GRAPH_BACKEND", "local")
    monkeypatch.setattr(Config, "GRAPH_DB_PATH", path)
    monkeypatch.setattr(Config, "ZEP_API_KEY", None)

    builder = GraphBuilderService()
    graph_id = "mirofish_e2e"
    builder.create_graph("e2e", graph_id=graph_id)
    builder.set_ontology(graph_id, ONTOLOGY)
    submission = builder.add_text_batches(
        graph_id,
        ["周岚自2024年起担任澜舟科技首席执行官，公司研发智巡平台。"],
        batch_size=50,
    )
    assert store.wait_idle(timeout=10)
    assert builder._wait_for_batch(submission, timeout=30)

    yield SimpleNamespace(store=store, graph_id=graph_id, client=create_app().test_client())
    graph_store_module.reset_local_stores()


def test_graph_data_endpoint_serves_the_local_graph(local_backend):
    response = local_backend.client.get(f"/api/graph/data/{local_backend.graph_id}")

    body = response.get_json()
    assert response.status_code == 200 and body["success"] is True
    data = body["data"]
    assert len(data["nodes"]) == 3
    assert len(data["edges"]) == 2
    assert {"Company", "Person", "Product"}.issubset(
        {label for node in data["nodes"] for label in node["labels"]}
    )


def test_entity_endpoints_work_without_a_zep_key(local_backend):
    client, graph_id = local_backend.client, local_backend.graph_id

    listed = client.get(f"/api/simulation/entities/{graph_id}?enrich=false")
    body = listed.get_json()
    assert listed.status_code == 200 and body["success"] is True
    entities = body["data"]["entities"]
    assert sorted(entity["name"] for entity in entities) == ["周岚", "智巡平台", "澜舟科技"]

    detail = client.get(f"/api/simulation/entities/{graph_id}/{entities[0]['uuid']}")
    assert detail.status_code == 200 and detail.get_json()["success"] is True

    by_type = client.get(f"/api/simulation/entities/{graph_id}/by-type/Person")
    body = by_type.get_json()
    assert by_type.status_code == 200 and body["data"]["count"] == 1
    assert body["data"]["entities"][0]["name"] == "周岚"


def test_report_tool_endpoints_search_and_count_the_local_graph(local_backend):
    client, graph_id = local_backend.client, local_backend.graph_id

    search = client.post("/api/report/tools/search",
                         json={"graph_id": graph_id, "query": "澜舟科技", "limit": 5})
    body = search.get_json()
    assert search.status_code == 200 and body["success"] is True
    assert any("周岚" in fact for fact in body["data"]["facts"])

    stats = client.post("/api/report/tools/statistics", json={"graph_id": graph_id})
    body = stats.get_json()
    assert stats.status_code == 200 and body["success"] is True
    assert (body["data"]["total_nodes"], body["data"]["total_edges"]) == (3, 2)


def test_semantic_query_reaches_the_graph_through_the_api(local_backend):
    """「负责人」与 fact / 边名无字面重叠：只能靠 embedding 通道命中。"""
    response = local_backend.client.post(
        "/api/report/tools/search",
        json={"graph_id": local_backend.graph_id, "query": "负责人", "limit": 5},
    )

    body = response.get_json()
    assert response.status_code == 200
    assert any("首席执行官" in fact for fact in body["data"]["facts"])


def test_zep_backend_still_requires_its_api_key(monkeypatch):
    monkeypatch.setattr(Config, "GRAPH_BACKEND", "zep")
    monkeypatch.setattr(Config, "ZEP_API_KEY", None)
    client = create_app().test_client()

    response = client.get("/api/simulation/entities/graph-1")

    body = response.get_json()
    assert response.status_code == 500 and body["success"] is False
