"""LocalGraphStore 的 cross-encoder 重排测试：注入假 reranker / 假 httpx，不联网。"""

import httpx
import pytest

from app.config import Config
from app.services.local_graph_store import LocalGraphStore


def fake_extractor(ontology, text):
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
             "fact": "澜舟科技研发智巡平台用于风电运维"},
        ],
    }


class Recorder:
    def __init__(self, score_fn=None):
        self.calls = []
        self.score_fn = score_fn or (lambda _query, docs: [0.0] * len(docs))

    def __call__(self, query, documents):
        self.calls.append((query, list(documents)))
        return self.score_fn(query, documents)


@pytest.fixture()
def store(tmp_path):
    s = LocalGraphStore(str(tmp_path / "graph.sqlite3"), extractor=fake_extractor)
    s.create_graph(graph_id="g1", name="demo", description="d")
    s.add_episode(graph_id="g1", data="周岚担任澜舟科技首席执行官，公司研发智巡平台。",
                  created_at="2026-01-05T09:00:00+00:00", source_description="sim", metadata={})
    assert s.wait_idle(timeout=10)
    return s


def edge_names(store, query="澜舟科技", limit=5, reranker="cross_encoder"):
    result = store.search(graph_id="g1", query=query, limit=limit, scope="edges", reranker=reranker)
    return [edge.name for edge in result.edges]


def test_rerank_disabled_by_default(store):
    assert store._rerank_enabled() is False
    assert sorted(edge_names(store, reranker="rrf")) == ["CEO_OF", "DEVELOPS"]


def test_cross_encoder_rerank_reorders_candidates(store):
    baseline = edge_names(store, reranker="rrf")
    assert len(baseline) == 2

    # 分数随候选下标递增 → 最后一个候选排第一，顺序应整体反转
    recorder = Recorder(lambda _q, docs: [float(i) for i in range(len(docs))])
    store._reranker = recorder

    assert edge_names(store, reranker="cross_encoder") == list(reversed(baseline))
    query, documents = recorder.calls[0]
    assert query == "澜舟科技"
    assert len(documents) == 2
    assert all("\n" in doc for doc in documents)  # 候选文本 = 边名 + 换行 + fact


def test_rrf_hint_skips_cross_encoder(store):
    baseline = edge_names(store, reranker="rrf")
    recorder = Recorder(lambda _q, docs: [float(i) for i in range(len(docs))])
    store._reranker = recorder

    assert edge_names(store, reranker="rrf") == baseline
    assert recorder.calls == []


def test_reranker_failure_falls_back_to_rrf_order(store):
    baseline = edge_names(store, reranker="rrf")

    def boom(_query, _documents):
        raise RuntimeError("rerank down")

    store._reranker = boom
    assert edge_names(store, reranker="cross_encoder") == baseline


def test_reranker_wrong_score_count_falls_back_to_rrf_order(store):
    baseline = edge_names(store, reranker="rrf")
    store._reranker = lambda _q, _docs: [0.5]

    assert edge_names(store, reranker="cross_encoder") == baseline


def test_rerank_limit_respected(store):
    store._reranker = lambda _q, docs: [0.1] * len(docs)

    assert len(edge_names(store, limit=1, reranker="cross_encoder")) == 1


def test_rerank_scores_payload_maps_by_index():
    payload = {"results": [{"index": 1, "relevance_score": 0.2},
                           {"index": 0, "relevance_score": 0.9},
                           {"index": 7, "relevance_score": 0.5}]}

    assert LocalGraphStore._rerank_scores_from_payload(payload, 2) == [0.9, 0.2]
    # 缺条目的响应返回 None，由调用方回退 RRF（拿 0 补齐会让坏响应看起来像精排过）
    assert LocalGraphStore._rerank_scores_from_payload({}, 2) is None
    assert LocalGraphStore._rerank_scores_from_payload(
        {"results": [{"index": 0, "relevance_score": 0.9}]}, 2) is None


def test_rerank_scores_calls_http_endpoint(store, monkeypatch):
    captured = {}

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {"results": [{"index": 0, "relevance_score": 0.7},
                                {"index": 1, "relevance_score": 0.3}]}

    def fake_post(url, headers=None, json=None, timeout=None):
        captured.update(url=url, headers=headers, json=json, timeout=timeout)
        return FakeResponse()

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr(Config, "RERANK_MODEL", "qwen3-rerank")
    monkeypatch.setattr(Config, "RERANK_BASE_URL", "https://gateway.example/v1")
    monkeypatch.setattr(Config, "RERANK_API_KEY", "test-key")

    scores = store._rerank_scores("周岚是谁", ["周岚是CEO", "平台识别叶片异常"])

    assert scores == [0.7, 0.3]
    assert captured["url"] == "https://gateway.example/v1/rerank"
    assert captured["json"]["model"] == "qwen3-rerank"
    assert captured["json"]["query"] == "周岚是谁"
    assert len(captured["json"]["documents"]) == 2
    assert captured["headers"]["Authorization"] == "Bearer test-key"
    assert captured["timeout"] == 30.0


def test_http_rerank_failure_degrades_to_rrf(store, monkeypatch):
    baseline = edge_names(store, reranker="rrf")

    def fake_post(*_args, **_kwargs):
        raise httpx.ConnectError("gateway unreachable")

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr(Config, "RERANK_MODEL", "qwen3-rerank")

    assert edge_names(store, reranker="cross_encoder") == baseline
