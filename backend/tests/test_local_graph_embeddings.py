"""LocalGraphStore 的 embedding 混合检索测试：注入玩具 embedder，不联网。"""

from types import SimpleNamespace

import pytest

from app.config import Config
from app.services.local_graph_store import LocalGraphStore


def toy_embedder(texts):
    """3 维玩具向量：语义近义（CEO≈首席≈负责人 / 风电≈风机≈运维 / 平台≈产品）落在同一维。"""
    vectors = []
    for text in texts:
        vector = [0.0, 0.0, 0.0]
        if any(key in text for key in ("CEO", "首席", "负责人")):
            vector[0] = 1.0
        if any(key in text for key in ("风电", "风机", "运维")):
            vector[1] = 1.0
        if any(key in text for key in ("平台", "产品")):
            vector[2] = 1.0
        vectors.append(vector)
    return vectors


def fake_extractor(ontology, text):
    if "澜舟科技" not in text:
        return {"entities": [], "edges": []}
    return {
        "entities": [
            {"name": "澜舟科技", "type": "Company", "summary": "风电智能运维公司"},
            {"name": "周岚", "type": "Person", "summary": "首席执行官"},
        ],
        "edges": [
            {"source": "周岚", "target": "澜舟科技", "type": "CEO_OF",
             "fact": "周岚自 2024 年起担任澜舟科技首席执行官"},
        ],
    }


def make_store(tmp_path, *, embedder=None):
    return LocalGraphStore(
        str(tmp_path / "graph.sqlite3"),
        extractor=fake_extractor,
        embedder=embedder,
    )


def seed(store, graph_id="g1", text="周岚自2024年起担任澜舟科技首席执行官。"):
    store.create_graph(graph_id=graph_id, name="demo", description="d")
    store.set_ontology(
        graph_ids=[graph_id],
        entities={"Company": type("C", (), {"__doc__": "公司"}),
                  "Person": type("P", (), {"__doc__": "人物"})},
        edges={"CEO_OF": (type("E", (), {"__doc__": "担任CEO"}), [])},
    )
    store.add_episode(
        graph_id=graph_id,
        data=text,
        created_at="2026-01-05T09:00:00+00:00",
        source_description="sim",
        metadata={},
    )
    assert store.wait_idle(timeout=10)


def test_hybrid_search_recalls_edge_without_keyword_overlap(tmp_path):
    store = make_store(tmp_path, embedder=toy_embedder)
    seed(store)

    # 「负责人」与 fact（首席执行官）和边名（CEO_OF）都无字面重叠，FTS 命中为空，靠向量召回
    result = store.search(graph_id="g1", query="负责人", limit=10,
                          scope="edges", reranker="cross_encoder")

    assert [edge.name for edge in result.edges] == ["CEO_OF"]
    assert "首席执行官" in result.edges[0].fact


def test_fts_only_store_cannot_recall_the_same_query(tmp_path):
    store = make_store(tmp_path)  # 无 embedder、EMBEDDING_MODEL 为空
    seed(store)

    assert store._embeddings_enabled() is False
    result = store.search(graph_id="g1", query="负责人", limit=10,
                          scope="edges", reranker="cross_encoder")

    assert result.edges == []


def test_embeddings_written_for_nodes_and_edges(tmp_path):
    store = make_store(tmp_path, embedder=toy_embedder)
    seed(store)

    node_vectors = store._conn.execute("SELECT COUNT(*) AS n FROM node_embeddings").fetchone()["n"]
    edge_vectors = store._conn.execute("SELECT COUNT(*) AS n FROM edge_embeddings").fetchone()["n"]
    model = store._conn.execute("SELECT DISTINCT model FROM edge_embeddings").fetchone()["model"]

    assert node_vectors == 2
    assert edge_vectors == 1
    assert model == "custom"


def test_embedding_failure_degrades_to_fts(tmp_path):
    def broken_embedder(_texts):
        raise RuntimeError("embedding api down")

    store = make_store(tmp_path, embedder=broken_embedder)
    seed(store)

    assert store._conn.execute("SELECT COUNT(*) AS n FROM edge_embeddings").fetchone()["n"] == 0
    result = store.search(graph_id="g1", query="澜舟科技", limit=10,
                          scope="edges", reranker="cross_encoder")
    assert [edge.name for edge in result.edges] == ["CEO_OF"]


def test_embed_graph_backfills_missing_vectors(tmp_path):
    store = make_store(tmp_path)  # 先不启用 embedding
    seed(store)
    assert store._conn.execute("SELECT COUNT(*) AS n FROM edge_embeddings").fetchone()["n"] == 0

    store._embedder = toy_embedder
    count = store.embed_graph("g1")

    assert count == 3  # 2 nodes + 1 edge
    assert store._conn.execute("SELECT COUNT(*) AS n FROM edge_embeddings").fetchone()["n"] == 1
    result = store.search(graph_id="g1", query="负责人", limit=10,
                          scope="edges", reranker="cross_encoder")
    assert [edge.name for edge in result.edges] == ["CEO_OF"]
    assert store.embed_graph("g1") == 0  # 幂等：已补齐则不再重复


def test_vectors_from_other_model_are_ignored(tmp_path, monkeypatch):
    store = make_store(tmp_path, embedder=toy_embedder)
    seed(store)
    assert store._load_vectors("edges", "g1")

    monkeypatch.setattr(Config, "EMBEDDING_MODEL", "another-model")
    assert store._load_vectors("edges", "g1") == []


def test_delete_graph_clears_embeddings(tmp_path):
    store = make_store(tmp_path, embedder=toy_embedder)
    seed(store)

    store.delete_graph("g1")

    assert store._conn.execute("SELECT COUNT(*) AS n FROM node_embeddings").fetchone()["n"] == 0
    assert store._conn.execute("SELECT COUNT(*) AS n FROM edge_embeddings").fetchone()["n"] == 0


def test_rrf_fusion_prefers_items_hit_by_both_rankings():
    fused = LocalGraphStore._rrf(["a", "b"], ["b", "c"])

    assert fused[0] == "b"
    assert set(fused) == {"a", "b", "c"}


@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [([1.0, 0.0], [1.0, 0.0], 1.0), ([1.0, 0.0], [0.0, 1.0], 0.0),
     ([0.0, 0.0], [1.0, 0.0], 0.0), ([1.0], [1.0, 0.0], 0.0)],
)
def test_cosine_edge_cases(left, right, expected):
    assert LocalGraphStore._cosine(left, right) == pytest.approx(expected)


def test_embed_texts_batches_requests_for_the_gateway_limit(tmp_path, monkeypatch):
    """DashScope 兼容网关单次 input 上限 10 条：超过必须分批，否则整批失败无向量。"""
    calls = []

    class FakeEmbeddings:
        def create(self, *, model, input):
            calls.append((model, list(input)))
            return SimpleNamespace(data=[
                SimpleNamespace(index=i, embedding=[float(len(text))])
                for i, text in enumerate(input)
            ])

    store = LocalGraphStore(str(tmp_path / "batch.sqlite3"))
    store._embedding_client_instance = SimpleNamespace(embeddings=FakeEmbeddings())
    monkeypatch.setattr(Config, "EMBEDDING_MODEL", "text-embedding-v3")
    monkeypatch.setattr(Config, "EMBEDDING_BATCH_SIZE", 10)

    texts = [f"doc-{index}" for index in range(25)]
    vectors = store._embed_texts(texts)

    assert [len(batch) for _, batch in calls] == [10, 10, 5]
    assert {model for model, _ in calls} == {"text-embedding-v3"}
    assert len(vectors) == 25
    assert vectors[0] == [float(len("doc-0"))]
    assert vectors[-1] == [float(len("doc-24"))]
