"""本地后端的健壮性回归测试（代码审查 P1/P2 修复）：

- 删除图谱要连带清掉该图谱的 batches / batch_items（此前顺序写反 + 直接跳过）
- 畸形 LLM 输出（非对象 JSON / 非字符串字段）不能让 batch 卡在 processing
- 抽取请求失败重试；永久失败时在 episode 上打标记，写回 drain 快速失败
- 删除图谱期间在途抽取不得写回孤儿节点；close() 停掉 worker 线程
- embed_graph 返回实际写入数；单批 embedding 失败不影响其它批
- list_batches 支持 cursor 分页；长查询名字兜底跳过通用短名
- 未知实体/关系类型按本体归并；空 GRAPH_BACKEND 统一回退 local
- rerank 响应缺条目时回退 RRF
"""

import threading
import time
from types import SimpleNamespace

import httpx
import pytest

from app.config import Config
from app.services import graph_store as graph_store_module
from app.services import local_graph_store as local_graph_module
from app.services.graph_store import create_backend_client, graph_store_for
from app.services.local_graph_store import LocalGraphStore
from app.services.zep_graph_memory_updater import ZepGraphMemoryUpdater


def entity_extractor(_ontology, text):
    return {
        "entities": [
            {"name": "周岚", "type": "Person", "summary": "澜舟科技首席执行官"},
            {"name": "澜舟科技", "type": "Company", "summary": "风电运维公司"},
        ],
        "edges": [
            {"source": "周岚", "target": "澜舟科技", "type": "CEO_OF",
             "fact": "周岚自 2024 年起担任澜舟科技首席执行官"},
        ],
    }


def make_store(tmp_path, name="robust.sqlite3", **kwargs):
    store = LocalGraphStore(str(tmp_path / name), extractor=kwargs.pop("extractor", entity_extractor),
                            **kwargs)
    store.create_graph(graph_id="g1", name="demo", description="d")
    return store


def batch_item(graph_id, text):
    return SimpleNamespace(
        type="graph_episode", graph_id=graph_id, data=text, data_type="text",
        source_description="chunk", metadata={},
    )


# ------------------------------------------------------------------ 删除图谱
def test_delete_graph_removes_its_batches_and_batch_items(tmp_path):
    store = make_store(tmp_path)
    store.create_graph(graph_id="g2", name="other", description="d")
    batch = store.create_batch(metadata={"graph_id": "g1"})
    store.add_batch_items(batch_id=batch.batch_id, items=[batch_item("g1", "周岚担任首席执行官")])
    store.process_batch(batch_id=batch.batch_id)
    other_batch = store.create_batch(metadata={"graph_id": "g2"})
    store.add_batch_items(batch_id=other_batch.batch_id, items=[batch_item("g2", "别的图谱")])
    assert store.wait_idle(timeout=10)

    store.delete_graph("g1")

    assert store.get_batch(batch_id=batch.batch_id).status != "succeeded"
    remaining_batches = store._conn.execute("SELECT batch_id FROM batches").fetchall()
    assert [row["batch_id"] for row in remaining_batches] == [other_batch.batch_id]
    remaining_items = store._conn.execute(
        "SELECT batch_id, episode_uuid FROM batch_items"
    ).fetchall()
    assert {row["batch_id"] for row in remaining_items} == {other_batch.batch_id}
    episodes = store._conn.execute("SELECT COUNT(*) AS n FROM episodes WHERE graph_id='g1'").fetchone()
    assert episodes["n"] == 0
    store.close()


def test_delete_graph_during_inflight_extraction_leaves_no_orphans(tmp_path):
    started = threading.Event()
    release = threading.Event()

    def slow_extractor(_ontology, _text):
        started.set()
        release.wait(timeout=5)
        return entity_extractor(_ontology, _text)

    store = LocalGraphStore(str(tmp_path / "race.sqlite3"), extractor=slow_extractor)
    store.create_graph(graph_id="g1", name="demo", description="d")
    store.add_episode(graph_id="g1", data="周岚担任首席执行官",
                      created_at="2026-01-05T09:00:00+00:00", source_description="doc", metadata={})
    assert started.wait(timeout=5)

    store.delete_graph("g1")
    release.set()
    assert store.wait_idle(timeout=10)

    assert store._conn.execute(
        "SELECT COUNT(*) AS n FROM nodes WHERE graph_id='g1'"
    ).fetchone()["n"] == 0
    assert store._conn.execute(
        "SELECT COUNT(*) AS n FROM edges WHERE graph_id='g1'"
    ).fetchone()["n"] == 0
    store.close()


# ------------------------------------------------------------ 畸形抽取输出
def test_non_dict_extraction_fails_items_without_wedging_the_batch(tmp_path):
    store = LocalGraphStore(str(tmp_path / "list.sqlite3"), extractor=lambda _o, _t: [1, 2, 3])
    store.create_graph(graph_id="g1", name="demo", description="d")
    batch = store.create_batch(metadata={"graph_id": "g1"})
    store.add_batch_items(batch_id=batch.batch_id, items=[
        batch_item("g1", "a"), batch_item("g1", "b"),
    ])

    store.process_batch(batch_id=batch.batch_id)
    assert store.wait_idle(timeout=10)

    info = store.get_batch(batch_id=batch.batch_id)
    items = store._conn.execute("SELECT status, error FROM batch_items").fetchall()
    assert info.status == "failed"
    assert info.progress.percent_complete == 100.0
    assert [row["status"] for row in items] == ["failed", "failed"]
    assert all("JSON" in (row["error"] or "") for row in items)
    store.close()


def test_malformed_entity_fields_are_coerced_instead_of_crashing(tmp_path):
    def malformed(_ontology, _text):
        return {
            "entities": [
                {"name": "周岚", "type": 123, "summary": 7, "attributes": [1, 2]},
                {"name": None, "type": "Person", "summary": "无名"},
            ],
            "edges": [
                {"source": None, "target": "周岚", "type": 5, "fact": None},
                {"source": "周岚", "target": "澜舟科技", "type": "CEO_OF", "fact": "事实"},
            ],
        }

    store = LocalGraphStore(str(tmp_path / "malformed.sqlite3"), extractor=malformed)
    store.create_graph(graph_id="g1", name="demo", description="d")
    batch = store.create_batch(metadata={"graph_id": "g1"})
    store.add_batch_items(batch_id=batch.batch_id, items=[batch_item("g1", "x")])
    store.process_batch(batch_id=batch.batch_id)
    assert store.wait_idle(timeout=10)

    info = store.get_batch(batch_id=batch.batch_id)
    rows = store._conn.execute("SELECT name, type, labels, summary FROM nodes").fetchall()
    assert info.status == "succeeded"
    # 周岚：type 123 → Entity、summary 7 → 空；澜舟科技是边端点自动补的 Entity 节点
    assert {(row["name"], row["type"], row["summary"]) for row in rows} == {
        ("周岚", "Entity", ""), ("澜舟科技", "Entity", "")
    }
    labels = {row["name"]: row["labels"] for row in rows}
    assert labels["周岚"] == '["Entity"]'
    store.close()


# ------------------------------------------------------------ 重试与失败标记
def test_extraction_retries_transient_llm_failures(tmp_path, monkeypatch):
    class FlakyLLM:
        def __init__(self):
            self.calls = 0

        def chat_json(self, **_kwargs):
            self.calls += 1
            if self.calls < 3:
                raise RuntimeError("gateway 502")
            return entity_extractor({}, "")

    monkeypatch.setattr(local_graph_module, "EXTRACT_RETRY_BACKOFF_SECONDS", 0)
    llm = FlakyLLM()
    store = LocalGraphStore(str(tmp_path / "retry.sqlite3"), llm_client=llm)
    store.create_graph(graph_id="g1", name="demo", description="d")
    episode = store.add_episode(graph_id="g1", data="周岚担任首席执行官",
                                created_at="2026-01-05T09:00:00+00:00",
                                source_description="doc", metadata={})
    assert store.wait_idle(timeout=10)

    state = store.get_episode(episode.uuid_)
    assert llm.calls == 3
    assert state.processed is True and state.extraction_failed is False
    assert store._conn.execute("SELECT COUNT(*) AS n FROM nodes").fetchone()["n"] == 2
    store.close()


def test_permanent_extraction_failure_is_flagged_for_fast_drain(tmp_path, monkeypatch):
    class DeadLLM:
        def __init__(self):
            self.calls = 0

        def chat_json(self, **_kwargs):
            self.calls += 1
            raise RuntimeError("gateway down")

    monkeypatch.setattr(local_graph_module, "EXTRACT_RETRY_BACKOFF_SECONDS", 0)
    llm = DeadLLM()
    store = LocalGraphStore(str(tmp_path / "dead.sqlite3"), llm_client=llm)
    store.create_graph(graph_id="g1", name="demo", description="d")
    episode = store.add_episode(graph_id="g1", data="周岚担任首席执行官",
                                created_at="2026-01-05T09:00:00+00:00",
                                source_description="sim", metadata={})
    assert store.wait_idle(timeout=10)

    state = store.get_episode(episode.uuid_)
    assert llm.calls == 3
    assert state.processed is False
    assert state.extraction_failed is True
    assert "gateway down" in (state.extraction_error or "")

    # 模拟写回 drain：看到失败标记要立刻报错，而不是等满 ingest 超时
    monkeypatch.setattr(Config, "GRAPH_BACKEND", "local")
    monkeypatch.setattr(Config, "GRAPH_DB_PATH", store.db_path)
    graph_store_module.reset_local_stores()
    graph_store_module._LOCAL_STORES[store.db_path] = store
    updater = object.__new__(ZepGraphMemoryUpdater)
    updater.graph_id = "g1"
    updater.client = None
    updater._pending_episode_uuids = [episode.uuid_]
    started = time.time()
    with pytest.raises(RuntimeError, match="抽取失败"):
        updater._wait_for_pending_episodes(deadline=time.time() + 30)
    assert time.time() - started < 5
    graph_store_module.reset_local_stores()
    store.close()


def test_extraction_error_is_surfaced_on_batch_items(tmp_path):
    def boom(_ontology, _text):
        raise RuntimeError("429 rate limited")

    store = LocalGraphStore(str(tmp_path / "err.sqlite3"), extractor=boom)
    store.create_graph(graph_id="g1", name="demo", description="d")
    batch = store.create_batch(metadata={"graph_id": "g1"})
    store.add_batch_items(batch_id=batch.batch_id, items=[batch_item("g1", "x")])
    store.process_batch(batch_id=batch.batch_id)
    assert store.wait_idle(timeout=10)

    row = store._conn.execute("SELECT status, error FROM batch_items").fetchone()
    assert row["status"] == "failed"
    assert "429 rate limited" in row["error"]
    store.close()


# ---------------------------------------------------------------- 生命周期
def test_close_stops_the_worker_thread(tmp_path):
    store = make_store(tmp_path, name="close.sqlite3")
    store.add_episode(graph_id="g1", data="周岚担任首席执行官",
                      created_at="2026-01-05T09:00:00+00:00", source_description="doc", metadata={})
    assert store.wait_idle(timeout=10)
    worker = store._worker
    assert worker is not None and worker.is_alive()

    store.close()
    store.close()  # 幂等

    assert not worker.is_alive()
    with pytest.raises(RuntimeError, match="已关闭"):
        store.add_episode(graph_id="g1", data="x", created_at="2026-01-05T09:00:00+00:00",
                          source_description="doc", metadata={})


def test_graph_store_for_does_not_reuse_a_closed_store(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "GRAPH_BACKEND", "local")
    monkeypatch.setattr(Config, "GRAPH_DB_PATH", str(tmp_path / "cached.sqlite3"))
    graph_store_module.reset_local_stores()

    first = graph_store_for(None)
    first.close()
    second = graph_store_for(None)

    assert second is not first
    assert getattr(second, "_closed", False) is False
    graph_store_module.reset_local_stores()
    second.close()


# ------------------------------------------------------------------ 向量
def test_embed_graph_returns_actual_written_count(tmp_path, monkeypatch):
    store = make_store(tmp_path, name="embed.sqlite3")
    store.add_episode(graph_id="g1", data="周岚担任首席执行官",
                      created_at="2026-01-05T09:00:00+00:00", source_description="doc", metadata={})
    assert store.wait_idle(timeout=10)

    class FailingEmbeddings:
        def create(self, *, model, input):
            raise RuntimeError("gateway 500")

    monkeypatch.setattr(Config, "EMBEDDING_MODEL", "text-embedding-v3")
    store._embedding_client_instance = SimpleNamespace(embeddings=FailingEmbeddings())
    assert store.embed_graph("g1") == 0
    assert store._conn.execute("SELECT COUNT(*) AS n FROM node_embeddings").fetchone()["n"] == 0

    store._embedder = lambda texts: [[1.0, 0.0] for _ in texts]
    assert store.embed_graph("g1") == 3  # 2 nodes + 1 edge
    store.close()


def test_embedding_batch_failure_keeps_other_batches(tmp_path, monkeypatch):
    store = make_store(tmp_path, name="batchfail.sqlite3")
    store.add_episode(graph_id="g1", data="周岚担任首席执行官",
                      created_at="2026-01-05T09:00:00+00:00", source_description="doc", metadata={})
    assert store.wait_idle(timeout=10)

    calls = {"n": 0}

    class FlakyEmbeddings:
        def create(self, *, model, input):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("429")
            return SimpleNamespace(data=[
                SimpleNamespace(index=i, embedding=[1.0, 0.0]) for i in range(len(input))
            ])

    monkeypatch.setattr(Config, "EMBEDDING_MODEL", "text-embedding-v3")
    monkeypatch.setattr(Config, "EMBEDDING_BATCH_SIZE", 1)
    store._embedding_client_instance = SimpleNamespace(embeddings=FlakyEmbeddings())

    written = store.embed_graph("g1")

    total = (
        store._conn.execute("SELECT COUNT(*) AS n FROM node_embeddings").fetchone()["n"]
        + store._conn.execute("SELECT COUNT(*) AS n FROM edge_embeddings").fetchone()["n"]
    )
    assert written == 2 and total == 2
    assert calls["n"] == 3
    store.close()


# ------------------------------------------------------------------ 检索
def test_list_batches_paginates_with_cursor(tmp_path):
    store = LocalGraphStore(str(tmp_path / "pages.sqlite3"))
    created = []
    for index in range(3):
        batch = store.create_batch(metadata={"graph_id": "g1", "i": index})
        created.append(batch.batch_id)
        time.sleep(0.002)

    seen, cursor = [], None
    for _ in range(4):
        page = store.list_batches(limit=1, cursor=cursor)
        seen.extend(item.batch_id for item in page.batches)
        cursor = page.next_cursor
        if cursor is None:
            break

    assert sorted(seen) == sorted(created)
    assert len(seen) == 3
    store.close()


def test_mention_fallback_skips_generic_and_single_char_names(tmp_path):
    def generic_extractor(_ontology, _text):
        return {"entities": [{"name": "公司", "type": "Company", "summary": "s"},
                             {"name": "周岚", "type": "Person", "summary": "s"}],
                "edges": []}

    store = LocalGraphStore(str(tmp_path / "mention.sqlite3"), extractor=generic_extractor)
    store.create_graph(graph_id="g1", name="demo", description="d")
    store.add_episode(graph_id="g1", data="x", created_at="2026-01-05T09:00:00+00:00",
                      source_description="doc", metadata={})
    assert store.wait_idle(timeout=10)

    unrelated = store.search(graph_id="g1", query="关于火星公司殖民计划的全部资料",
                             limit=5, scope="nodes", reranker="rrf")
    related = store.search(graph_id="g1", query="关于周岚的所有信息、活动、事件、关系和背景",
                           limit=5, scope="nodes", reranker="rrf")

    assert [node.name for node in unrelated.nodes] == []
    assert [node.name for node in related.nodes] == ["周岚"]
    store.close()


def test_unknown_types_are_clamped_to_the_ontology(tmp_path):
    class Person:
        """人员"""

        model_fields = {}

    class WorksAt:
        """任职"""

    def wild_extractor(_ontology, _text):
        return {
            "entities": [{"name": "周岚", "type": "Person", "summary": "s"},
                         {"name": "外星人", "type": "Alien", "summary": "s"}],
            "edges": [{"source": "外星人", "target": "周岚", "type": "ABDUCTS", "fact": "f"}],
        }

    store = LocalGraphStore(str(tmp_path / "clamp.sqlite3"), extractor=wild_extractor)
    store.create_graph(graph_id="g1", name="demo", description="d")
    store.set_ontology(graph_ids=["g1"], entities={"Person": Person},
                       edges={"WORKS_AT": (WorksAt, [])})
    store.add_episode(graph_id="g1", data="x", created_at="2026-01-05T09:00:00+00:00",
                      source_description="doc", metadata={})
    assert store.wait_idle(timeout=10)

    nodes = {row["name"]: row["type"] for row in
             store._conn.execute("SELECT name, type FROM nodes").fetchall()}
    edge_names = [row["name"] for row in store._conn.execute("SELECT name FROM edges").fetchall()]
    assert nodes == {"周岚": "Person", "外星人": "Entity"}
    assert edge_names == ["RELATED_TO"]
    store.close()


def test_rerank_incomplete_payload_falls_back_to_rrf(tmp_path, monkeypatch):
    store = make_store(tmp_path, name="rerank.sqlite3")
    store.add_episode(graph_id="g1", data="周岚担任首席执行官",
                      created_at="2026-01-05T09:00:00+00:00", source_description="doc", metadata={})
    assert store.wait_idle(timeout=10)

    baseline = [edge.name for edge in store.search(
        graph_id="g1", query="澜舟科技", limit=5, scope="edges", reranker="rrf").edges]

    class PartialResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {"results": [{"index": 0, "relevance_score": 0.99}]}  # 只回了一条

    monkeypatch.setattr(httpx, "post", lambda *a, **k: PartialResponse())
    monkeypatch.setattr(Config, "RERANK_MODEL", "qwen3-rerank")

    reranked = [edge.name for edge in store.search(
        graph_id="g1", query="澜舟科技", limit=5, scope="edges", reranker="cross_encoder").edges]

    assert reranked == baseline
    store.close()


# ---------------------------------------------------------------- 后端回退
def test_empty_graph_backend_falls_back_to_local_consistently(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "GRAPH_BACKEND", "")
    monkeypatch.setattr(Config, "GRAPH_DB_PATH", str(tmp_path / "fallback.sqlite3"))
    graph_store_module.reset_local_stores()

    assert isinstance(graph_store_for(None), LocalGraphStore)
    assert create_backend_client(None, lambda _key: object()) is None
    graph_store_module.reset_local_stores()


# --------------------------------------------------- 端点节点与 pending 去重
def test_auto_created_endpoint_nodes_get_embeddings(tmp_path, monkeypatch):
    """边端点自动补建的节点此前永远没有向量（13 节点只有 12 条向量）。"""

    def edge_only(_ontology, _text):
        return {
            "entities": [{"name": "周岚", "type": "Person", "summary": "首席执行官"}],
            "edges": [{"source": "周岚", "target": "智巡平台", "type": "DEVELOPS", "fact": "研发"}],
        }

    monkeypatch.setattr(Config, "EMBEDDING_MODEL", "text-embedding-v3")
    store = LocalGraphStore(str(tmp_path / "endpoint.sqlite3"), extractor=edge_only)
    store.create_graph(graph_id="g1", name="demo", description="d")
    store._embedder = lambda texts: [[1.0, 0.0] for _ in texts]
    store.add_episode(graph_id="g1", data="周岚研发智巡平台", created_at="2026-01-05T09:00:00+00:00",
                      source_description="doc", metadata={})
    assert store.wait_idle(timeout=10)

    nodes = store._conn.execute("SELECT COUNT(*) AS n FROM nodes").fetchone()["n"]
    node_vectors = store._conn.execute("SELECT COUNT(*) AS n FROM node_embeddings").fetchone()["n"]
    edge_vectors = store._conn.execute("SELECT COUNT(*) AS n FROM edge_embeddings").fetchone()["n"]
    assert nodes == 2 and node_vectors == 2 and edge_vectors == 1
    store.close()


def test_duplicate_mentions_are_embedded_once(tmp_path, monkeypatch):
    def duplicate(_ontology, _text):
        return {
            "entities": [{"name": "周岚", "type": "Person", "summary": "s"},
                         {"name": "周岚", "type": "Person", "summary": "s"}],
            "edges": [{"source": "周岚", "target": "澜舟科技", "type": "CEO_OF", "fact": "f"}],
        }

    calls = []

    def embedder(texts):
        calls.append(list(texts))
        return [[1.0, 0.0] for _ in texts]

    monkeypatch.setattr(Config, "EMBEDDING_MODEL", "text-embedding-v3")
    store = LocalGraphStore(str(tmp_path / "dedupe.sqlite3"), extractor=duplicate)
    store.create_graph(graph_id="g1", name="demo", description="d")
    store._embedder = embedder
    store.add_episode(graph_id="g1", data="周岚在澜舟科技", created_at="2026-01-05T09:00:00+00:00",
                      source_description="doc", metadata={})
    assert store.wait_idle(timeout=10)

    # 周岚 + 端点节点澜舟科技 + 1 条边 = 3 个唯一对象；重复提及只嵌入一次
    assert len(calls) == 1 and len(calls[0]) == 3
    store.close()
