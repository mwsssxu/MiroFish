"""SQLite + FTS5 的本地 GraphStore 实现（P1–P3）。

表：graphs / nodes / edges / episodes / batches / batch_items
    + nodes_fts / edges_fts（FTS5 trigram）+ node_embeddings / edge_embeddings。
检索：FTS5（≥3 字）+ LIKE 兜底 → 向量余弦 → RRF 融合 →（可选）cross-encoder 精排；
      embedding / rerank 都是可注入 callable，默认走 OpenAI 兼容网关，失败只降级不阻塞。
抽取：episode 文本 → LLM（LLMClient.chat_json）→ 实体/关系 → 按 (graph_id, type, name)
      消解合并；写入与抽取在后台 worker 线程执行，接口语义对齐 Zep 的异步模型。
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
import threading
import time
import uuid
from array import array
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from queue import Empty, Queue
from typing import Any, Callable, Dict, List, Optional

import httpx

from ..config import Config
from ..utils.logger import get_logger

logger = get_logger("mirofish.local_graph")

SCHEMA = """
CREATE TABLE IF NOT EXISTS graphs (
    graph_id TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    ontology TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS nodes (
    uuid TEXT PRIMARY KEY,
    graph_id TEXT NOT NULL,
    name TEXT NOT NULL,
    name_norm TEXT NOT NULL,
    type TEXT NOT NULL DEFAULT 'Entity',
    labels TEXT NOT NULL DEFAULT '[]',
    summary TEXT NOT NULL DEFAULT '',
    attributes TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS nodes_identity ON nodes(graph_id, type, name_norm);
CREATE TABLE IF NOT EXISTS edges (
    uuid TEXT PRIMARY KEY,
    graph_id TEXT NOT NULL,
    name TEXT NOT NULL,
    fact TEXT NOT NULL DEFAULT '',
    source_node_uuid TEXT NOT NULL,
    target_node_uuid TEXT NOT NULL,
    attributes TEXT NOT NULL DEFAULT '{}',
    created_at TEXT,
    valid_at TEXT,
    invalid_at TEXT,
    expired_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS edges_identity
    ON edges(graph_id, source_node_uuid, target_node_uuid, name);
CREATE TABLE IF NOT EXISTS episodes (
    uuid TEXT PRIMARY KEY,
    graph_id TEXT NOT NULL,
    data TEXT NOT NULL,
    created_at TEXT NOT NULL,
    source_description TEXT NOT NULL DEFAULT '',
    metadata TEXT NOT NULL DEFAULT '{}',
    processed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS batches (
    batch_id TEXT PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'draft',
    metadata TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS batch_items (
    batch_id TEXT NOT NULL,
    sequence_index INTEGER NOT NULL,
    episode_uuid TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    error TEXT,
    PRIMARY KEY (batch_id, sequence_index)
);
CREATE VIRTUAL TABLE IF NOT EXISTS nodes_fts
    USING fts5(uuid UNINDEXED, name, summary, tokenize='trigram');
CREATE VIRTUAL TABLE IF NOT EXISTS edges_fts
    USING fts5(uuid UNINDEXED, name, fact, tokenize='trigram');
CREATE TABLE IF NOT EXISTS node_embeddings (
    uuid TEXT PRIMARY KEY,
    model TEXT NOT NULL,
    dim INTEGER NOT NULL,
    vector BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS edge_embeddings (
    uuid TEXT PRIMARY KEY,
    model TEXT NOT NULL,
    dim INTEGER NOT NULL,
    vector BLOB NOT NULL
);
"""

TERMINAL_BATCH_STATES = {"succeeded", "partial", "failed"}
RERANK_TIMEOUT_SECONDS = 30.0

# 抽取请求失败（429/5xx/超时）的重试次数与退避基数；注入的 extractor 不走重试
EXTRACT_MAX_ATTEMPTS = 3
EXTRACT_RETRY_BACKOFF_SECONDS = 1.0

# 长查询名字兜底的过滤：单字名字与通用词（如「公司」「平台」）会误命中，不作为召回依据
MENTION_FALLBACK_MIN_NAME_LENGTH = 2
MENTION_FALLBACK_GENERIC_NAMES = frozenset({
    "公司", "平台", "系统", "项目", "集团", "客户", "产品", "技术", "市场", "团队",
    "用户", "数据", "服务", "行业", "企业", "组织", "政府", "部门", "人员", "会议",
    "协议", "合同", "总部", "业务", "方案", "能力", "客户方", "合作方",
})


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _clean_str(value: Any) -> str:
    """只接受字符串字段：LLM 偶尔返回数字/对象/None，非字符串一律按空处理。"""

    return value.strip() if isinstance(value, str) else ""


def _norm(text: str) -> str:
    return re.sub(r"\s+", "", (text or "").strip().lower())


@dataclass
class LocalNode:
    uuid_: str
    name: str
    labels: List[str] = field(default_factory=list)
    summary: str = ""
    attributes: Dict[str, Any] = field(default_factory=dict)


@dataclass
class LocalEdge:
    uuid_: str
    name: str
    fact: str = ""
    source_node_uuid: str = ""
    target_node_uuid: str = ""
    attributes: Dict[str, Any] = field(default_factory=dict)
    created_at: Optional[str] = None
    valid_at: Optional[str] = None
    invalid_at: Optional[str] = None
    expired_at: Optional[str] = None


@dataclass
class LocalEpisode:
    uuid_: str
    processed: bool
    # 抽取永久失败标记：轮询方（模拟写回 drain）据此快速失败，不再等满超时
    extraction_failed: bool = False
    extraction_error: Optional[str] = None


@dataclass
class LocalSearchResult:
    edges: List[LocalEdge]
    nodes: List[LocalNode]


@dataclass
class LocalBatchItem:
    sequence_index: int
    episode_uuid: str
    status: str
    error: Optional[str] = None


@dataclass
class LocalBatchInfo:
    batch_id: str
    status: str
    progress: Any
    metadata: Dict[str, Any] = field(default_factory=dict)


def _build_extract_prompt(ontology: Dict[str, Any], text: str) -> str:
    entity_types = ontology.get("entity_types", {})
    edge_types = ontology.get("edge_types", {})
    ent_lines = "\n".join(
        f"- {name}: {spec.get('description', '')}"
        for name, spec in entity_types.items()
    ) or "- Entity: 通用实体"
    edge_lines = "\n".join(
        f"- {name}: {spec.get('description', '')}"
        for name, spec in edge_types.items()
    ) or "- RELATED_TO: 一般关系"
    return f"""从下面的文本中抽取实体与关系，只返回 JSON。

## 可用实体类型
{ent_lines}

## 可用关系类型
{edge_lines}

## 输出格式
{{"entities":[{{"name":"","type":"","summary":"","attributes":{{}}}}],"edges":[{{"source":"","target":"","type":"","fact":""}}]}}

## 规则
- type 必须来自上面的类型名；没有合适类型就跳过
- source/target 填实体 name
- fact 用一句中文陈述，只写文本中出现的信息，不要编造

## 文本
{text}"""


class LocalGraphStore:
    """SQLite 版 GraphStore：实现与 ZepGraphStore 相同的 17 个原语。"""

    def __init__(
        self,
        db_path: Optional[str] = None,
        *,
        llm_client: Any = None,
        extractor: Optional[Callable[[Dict[str, Any], str], Dict[str, Any]]] = None,
        embedder: Optional[Callable[[List[str]], List[List[float]]]] = None,
        reranker: Optional[Callable[[str, List[str]], List[float]]] = None,
    ):
        self.db_path = str(db_path or Config.GRAPH_DB_PATH)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self.client = None
        self._llm_client = llm_client
        self._extractor = extractor
        self._embedder = embedder
        self._reranker = reranker
        self._embedding_client_instance = None
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(SCHEMA)
            self._conn.commit()
        self._queue: Queue = Queue()
        self._worker: Optional[threading.Thread] = None
        self._pending = 0
        self._idle = threading.Condition(self._lock)
        self._closed = False
        self._failed_episodes: Dict[str, str] = {}

    # ------------------------------------------------------------------ 基础
    def _ensure_worker(self) -> None:
        with self._lock:
            if self._closed:
                return
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(
                    target=self._worker_loop, name="local-graph-worker", daemon=True
                )
                self._worker.start()

    def _ensure_open(self) -> None:
        if self._closed:
            raise RuntimeError("LocalGraphStore 已关闭")

    def _enqueue(self, kind: str, payload: Any) -> None:
        with self._lock:
            self._ensure_open()
            self._pending += 1
        self._queue.put((kind, payload))
        self._ensure_worker()

    def wait_idle(self, timeout: float = 60.0) -> bool:
        """测试/脚本用：等待队列与在途任务清空。"""
        deadline = time.time() + timeout
        with self._idle:
            while self._pending > 0:
                remaining = deadline - time.time()
                if remaining <= 0:
                    return False
                self._idle.wait(remaining)
        return True

    def close(self) -> None:
        """停止后台 worker 并关闭连接（可重复调用）。"""
        with self._lock:
            self._closed = True
            worker = self._worker
            self._worker = None
        if worker is not None and worker.is_alive():
            self._queue.put((None, None))
            worker.join(timeout=2.0)
        with self._lock:
            self._conn.close()

    def stats(self) -> Dict[str, Any]:
        """行数统计（健康检查 / 备份清单用）。"""

        tables = (
            "graphs", "nodes", "edges", "episodes", "batches", "batch_items",
            "node_embeddings", "edge_embeddings",
        )
        with self._lock:
            counts = {
                table: self._conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
                for table in tables
            }
        counts["db_path"] = self.db_path
        return counts

    def _worker_loop(self) -> None:
        while True:
            try:
                kind, payload = self._queue.get(timeout=0.5)
            except Empty:
                continue
            if kind is None:  # close() 的哨兵
                break
            try:
                if kind == "episode":
                    self._process_episode(payload)
                elif kind == "batch":
                    self._process_batch(payload)
            except Exception as error:  # 单条失败不能打死 worker
                logger.error(f"local graph job failed: {kind} {payload} -> {error}")
            finally:
                with self._idle:
                    self._pending = max(0, self._pending - 1)
                    if self._pending == 0:
                        self._idle.notify_all()

    # ------------------------------------------------------------ 图谱生命周期
    def create_graph(self, *, graph_id: str, name: str, description: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO graphs(graph_id, name, description, created_at)"
                " VALUES(?,?,?,?)",
                (graph_id, name, description, _now()),
            )

    def get_graph(self, graph_id: str) -> Any:
        with self._lock:
            row = self._conn.execute(
                "SELECT graph_id, name, description FROM graphs WHERE graph_id=?",
                (graph_id,),
            ).fetchone()
        if row is None:
            return None
        return type("LocalGraph", (), dict(row))

    def delete_graph(self, graph_id: str) -> None:
        with self._lock, self._conn:
            episode_uuids = [
                row["uuid"]
                for row in self._conn.execute(
                    "SELECT uuid FROM episodes WHERE graph_id=?", (graph_id,)
                ).fetchall()
            ]
            # batch_items 必须先于 episodes 删除：它按 episode_uuid 关联
            if episode_uuids:
                placeholders = ",".join("?" * len(episode_uuids))
                self._conn.execute(
                    f"DELETE FROM batch_items WHERE episode_uuid IN ({placeholders})",
                    episode_uuids,
                )
            # graph_builder 建的 batch 都把 graph_id 写进 metadata
            self._conn.execute(
                "DELETE FROM batches WHERE json_extract(metadata, '$.graph_id') = ?",
                (graph_id,),
            )
            for table in ("edges", "nodes", "episodes"):
                self._conn.execute(f"DELETE FROM {table} WHERE graph_id=?", (graph_id,))
            self._conn.execute(
                "DELETE FROM nodes_fts WHERE uuid NOT IN (SELECT uuid FROM nodes)"
            )
            self._conn.execute(
                "DELETE FROM edges_fts WHERE uuid NOT IN (SELECT uuid FROM edges)"
            )
            self._conn.execute(
                "DELETE FROM node_embeddings WHERE uuid NOT IN (SELECT uuid FROM nodes)"
            )
            self._conn.execute(
                "DELETE FROM edge_embeddings WHERE uuid NOT IN (SELECT uuid FROM edges)"
            )
            self._conn.execute("DELETE FROM graphs WHERE graph_id=?", (graph_id,))
            for episode_uuid in episode_uuids:
                self._failed_episodes.pop(episode_uuid, None)

    def set_ontology(
        self,
        *,
        graph_ids: List[str],
        entities: Dict[str, Any],
        edges: Optional[Dict[str, Any]],
    ) -> None:
        ontology = {
            "entity_types": {
                name: {
                    "description": (getattr(cls, "__doc__", "") or "").strip(),
                    "attributes": {
                        field_name: (getattr(info, "description", "") or "")
                        for field_name, info in (getattr(cls, "model_fields", {}) or {}).items()
                    },
                }
                for name, cls in (entities or {}).items()
            },
            "edge_types": {
                name: {
                    "description": (getattr(spec[0], "__doc__", "") or "").strip(),
                    "source_targets": [
                        {
                            "source": getattr(st, "source", None),
                            "target": getattr(st, "target", None),
                        }
                        for st in (spec[1] or [])
                    ],
                }
                for name, spec in (edges or {}).items()
            },
        }
        payload = json.dumps(ontology, ensure_ascii=False)
        with self._lock, self._conn:
            for graph_id in graph_ids or []:
                self._conn.execute(
                    "UPDATE graphs SET ontology=? WHERE graph_id=?", (payload, graph_id)
                )

    # -------------------------------------------------------------- 写入 / 抽取
    def add_episode(
        self,
        *,
        graph_id: str,
        data: str,
        created_at: str,
        source_description: str,
        metadata: Dict[str, Any],
        data_type: str = "text",
    ) -> LocalEpisode:
        self._ensure_open()
        episode_uuid = uuid.uuid4().hex
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO episodes(uuid, graph_id, data, created_at, source_description,"
                " metadata, processed) VALUES(?,?,?,?,?,?,0)",
                (
                    episode_uuid,
                    graph_id,
                    data,
                    created_at or _now(),
                    source_description or "",
                    json.dumps(metadata or {}, ensure_ascii=False),
                ),
            )
        self._enqueue("episode", episode_uuid)
        return LocalEpisode(uuid_=episode_uuid, processed=False)

    def get_episode(self, episode_uuid: str) -> LocalEpisode:
        with self._lock:
            row = self._conn.execute(
                "SELECT uuid, processed FROM episodes WHERE uuid=?", (episode_uuid,)
            ).fetchone()
            error = self._failed_episodes.get(episode_uuid)
        if row is None:
            return LocalEpisode(uuid_=episode_uuid, processed=False)
        return LocalEpisode(
            uuid_=row["uuid"],
            processed=bool(row["processed"]),
            extraction_failed=error is not None and not bool(row["processed"]),
            extraction_error=error,
        )

    # ------------------------------------------------------------------- 读取
    def get_node(self, node_uuid: str) -> Optional[LocalNode]:
        with self._lock:
            row = self._conn.execute(
                "SELECT uuid, name, labels, summary, attributes FROM nodes WHERE uuid=?",
                (node_uuid,),
            ).fetchone()
        return self._node_from_row(row) if row else None

    def list_node_edges(self, node_uuid: str) -> List[LocalEdge]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM edges WHERE source_node_uuid=? OR target_node_uuid=?",
                (node_uuid, node_uuid),
            ).fetchall()
        return [self._edge_from_row(row) for row in rows]

    def list_nodes(
        self, graph_id: str, page_size: int = 100, max_items: Optional[int] = None
    ) -> List[LocalNode]:
        limit = max_items if max_items else -1
        with self._lock:
            rows = self._conn.execute(
                "SELECT uuid, name, labels, summary, attributes FROM nodes"
                " WHERE graph_id=? ORDER BY created_at, uuid LIMIT ?",
                (graph_id, limit),
            ).fetchall()
        return [self._node_from_row(row) for row in rows]

    def list_edges(
        self, graph_id: str, page_size: int = 100, max_items: Optional[int] = None
    ) -> List[LocalEdge]:
        limit = max_items if max_items else -1
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM edges WHERE graph_id=? ORDER BY created_at, uuid LIMIT ?",
                (graph_id, limit),
            ).fetchall()
        return [self._edge_from_row(row) for row in rows]

    # ------------------------------------------------------------------- 检索
    def search(
        self,
        *,
        graph_id: str,
        query: str,
        limit: int,
        scope: str,
        reranker: str,
    ) -> LocalSearchResult:
        text = (query or "").strip()
        edges: List[LocalEdge] = []
        nodes: List[LocalNode] = []
        if not text:
            return LocalSearchResult(edges=edges, nodes=nodes)
        if scope in ("edges", "both"):
            edges = self._search_edges(graph_id, text, limit, reranker)
        if scope in ("nodes", "both"):
            nodes = self._search_nodes(graph_id, text, limit, reranker)
        return LocalSearchResult(edges=edges, nodes=nodes)

    def _search_nodes(
        self, graph_id: str, text: str, limit: int, reranker: str = "cross_encoder"
    ) -> List[LocalNode]:
        uuids = self._ranked_uuids("nodes", graph_id, text, limit, reranker)
        if not uuids:
            return []
        with self._lock:
            rows = self._conn.execute(
                "SELECT uuid, name, labels, summary, attributes FROM nodes"
                f" WHERE uuid IN ({','.join('?' * len(uuids))})",
                uuids,
            ).fetchall()
        by_uuid = {row["uuid"]: self._node_from_row(row) for row in rows}
        return [by_uuid[u] for u in uuids if u in by_uuid]

    def _search_edges(
        self, graph_id: str, text: str, limit: int, reranker: str = "cross_encoder"
    ) -> List[LocalEdge]:
        uuids = self._ranked_uuids("edges", graph_id, text, limit, reranker)
        if not uuids:
            return []
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM edges WHERE uuid IN ({','.join('?' * len(uuids))})",
                uuids,
            ).fetchall()
        by_uuid = {row["uuid"]: self._edge_from_row(row) for row in rows}
        return [by_uuid[u] for u in uuids if u in by_uuid]

    def _ranked_uuids(
        self, kind: str, graph_id: str, text: str, limit: int, reranker: str
    ) -> List[str]:
        """FTS5（BM25）+ 向量余弦两路召回 → RRF 融合 →（可选）cross-encoder 精排。"""
        pool = max(limit * 3, 20)
        lexical = self._fts_or_like(kind, graph_id, text, pool)
        semantic = self._vector_rank(kind, graph_id, text, pool)
        fused = self._rrf(lexical, semantic)[:pool]
        if not fused or reranker == "rrf" or not self._rerank_enabled():
            return fused[:limit]
        return self._rerank_uuids(kind, text, fused, limit)

    def _fts_or_like(self, kind: str, graph_id: str, text: str, limit: int) -> List[str]:
        table, text_col = ("nodes", "summary") if kind == "nodes" else ("edges", "fact")
        terms = [t for t in text.split() if t]
        fts_terms = [t for t in terms if len(t) >= 3]
        if fts_terms:
            match = " OR ".join(f'"{t.replace(chr(34), chr(34) * 2)}"' for t in fts_terms)
            try:
                with self._lock:
                    rows = self._conn.execute(
                        f"SELECT f.uuid FROM {table}_fts f JOIN {table} t ON t.uuid = f.uuid"
                        f" WHERE {table}_fts MATCH ? AND t.graph_id = ?"
                        f" ORDER BY bm25({table}_fts) LIMIT ?",
                        (match, graph_id, limit),
                    ).fetchall()
                if rows:
                    return [row["uuid"] for row in rows]
            except sqlite3.OperationalError as error:
                logger.warning(f"FTS 查询失败，降级 LIKE: {error}")
        pattern = f"%{terms[0] if terms else text}%"
        with self._lock:
            rows = self._conn.execute(
                f"SELECT uuid FROM {table} WHERE graph_id=? AND (name LIKE ? OR {text_col} LIKE ?)"
                " ORDER BY created_at DESC LIMIT ?",
                (graph_id, pattern, pattern, limit),
            ).fetchall()
        if rows:
            return [row["uuid"] for row in rows]
        return self._mention_fallback(kind, graph_id, text, limit)

    def _mention_fallback(self, kind: str, graph_id: str, text: str, limit: int) -> List[str]:
        """长自然语言查询（如「关于X的所有信息…」）在 FTS/LIKE 全落空时的兜底：

        找名字直接出现在查询里的节点（长的优先）；查边时返回这些节点的关联边。
        """
        with self._lock:
            node_rows = self._conn.execute(
                "SELECT uuid, name FROM nodes WHERE graph_id=?", (graph_id,)
            ).fetchall()
        mentioned = sorted(
            (
                row
                for row in node_rows
                if row["name"]
                and len(row["name"]) >= MENTION_FALLBACK_MIN_NAME_LENGTH
                and row["name"] not in MENTION_FALLBACK_GENERIC_NAMES
                and row["name"] in text
            ),
            key=lambda row: len(row["name"]),
            reverse=True,
        )
        hits = [row["uuid"] for row in mentioned][:limit]
        if kind == "nodes" or not hits:
            return hits if kind == "nodes" else []
        placeholders = ",".join("?" * len(hits))
        with self._lock:
            rows = self._conn.execute(
                f"SELECT uuid FROM edges WHERE graph_id=?"
                f" AND (source_node_uuid IN ({placeholders}) OR target_node_uuid IN ({placeholders}))"
                " LIMIT ?",
                (graph_id, *hits, *hits, limit),
            ).fetchall()
        return [row["uuid"] for row in rows]

    # ------------------------------------------------------------------ 向量
    def _embeddings_enabled(self) -> bool:
        return self._embedder is not None or bool(Config.EMBEDDING_MODEL)

    def _embedding_model_name(self) -> str:
        if self._embedder is not None:
            return Config.EMBEDDING_MODEL or "custom"
        return Config.EMBEDDING_MODEL

    def _embedding_client(self) -> Any:
        if self._embedding_client_instance is None:
            from openai import OpenAI

            self._embedding_client_instance = OpenAI(
                api_key=Config.EMBEDDING_API_KEY,
                base_url=Config.EMBEDDING_BASE_URL,
            )
        return self._embedding_client_instance

    def _embed_texts(self, texts: List[str]) -> List[List[float]]:
        if not texts:
            return []
        if self._embedder is not None:
            return [list(map(float, vector)) for vector in self._embedder(texts)]
        if not Config.EMBEDDING_MODEL:
            return []
        batch_size = max(1, int(Config.EMBEDDING_BATCH_SIZE or 1))
        vectors: List[List[float]] = []
        for start in range(0, len(texts), batch_size):
            batch = texts[start:start + batch_size]
            response = self._embedding_client().embeddings.create(
                model=Config.EMBEDDING_MODEL, input=batch
            )
            vectors.extend(
                list(item.embedding) for item in sorted(response.data, key=lambda d: d.index)
            )
        return vectors

    def _refresh_embeddings(self, pending: List[tuple]) -> int:
        """为本次抽取涉及的节点/边写入向量；返回实际写入条数。

        按 EMBEDDING_BATCH_SIZE 分批请求、分批写入：单批失败只跳过该批，不影响其它批。
        """
        if not pending or not self._embeddings_enabled():
            return 0
        model = self._embedding_model_name()
        batch_size = max(1, int(Config.EMBEDDING_BATCH_SIZE or 1))
        written = 0
        for start in range(0, len(pending), batch_size):
            chunk = pending[start:start + batch_size]
            try:
                vectors = self._embed_texts([text for _, _, text in chunk])
            except Exception as error:
                logger.warning(
                    f"embedding 写入失败，跳过 {len(chunk)} 条，检索退化为 FTS：{error}"
                )
                continue
            with self._lock, self._conn:
                for (kind, item_uuid, _), vector in zip(chunk, vectors):
                    table = "node_embeddings" if kind == "node" else "edge_embeddings"
                    self._conn.execute(
                        f"INSERT OR REPLACE INTO {table}(uuid, model, dim, vector)"
                        " VALUES(?,?,?,?)",
                        (item_uuid, model, len(vector), array("f", vector).tobytes()),
                    )
                    written += 1
        return written

    def embed_graph(self, graph_id: str) -> int:
        """为缺少当前模型向量的节点/边补写向量（切换 embedding 模型后调用）。

        返回实际写入的向量条数（embedding 请求失败时为 0）。
        """
        if not self._embeddings_enabled():
            return 0
        model = self._embedding_model_name()
        with self._lock:
            node_rows = self._conn.execute(
                "SELECT n.uuid, n.name, n.summary FROM nodes n LEFT JOIN node_embeddings e"
                " ON e.uuid = n.uuid AND e.model = ? WHERE n.graph_id = ? AND e.uuid IS NULL",
                (model, graph_id),
            ).fetchall()
            edge_rows = self._conn.execute(
                "SELECT g.uuid, g.name, g.fact FROM edges g LEFT JOIN edge_embeddings e"
                " ON e.uuid = g.uuid AND e.model = ? WHERE g.graph_id = ? AND e.uuid IS NULL",
                (model, graph_id),
            ).fetchall()
        pending = [
            ("node", row["uuid"], f"{row['name']}\n{row['summary'] or ''}") for row in node_rows
        ]
        pending += [
            ("edge", row["uuid"], f"{row['name']}\n{row['fact'] or ''}") for row in edge_rows
        ]
        return self._refresh_embeddings(pending)

    def _load_vectors(self, kind: str, graph_id: str) -> List[tuple]:
        table, owner = (
            ("node_embeddings", "nodes") if kind == "nodes" else ("edge_embeddings", "edges")
        )
        with self._lock:
            rows = self._conn.execute(
                f"SELECT e.uuid, e.vector FROM {table} e JOIN {owner} o ON o.uuid = e.uuid"
                " WHERE o.graph_id = ? AND e.model = ?",
                (graph_id, self._embedding_model_name()),
            ).fetchall()
        vectors = []
        for row in rows:
            values = array("f")
            values.frombytes(row["vector"])
            vectors.append((row["uuid"], values))
        return vectors

    def _vector_rank(self, kind: str, graph_id: str, text: str, top_n: int) -> List[str]:
        if not self._embeddings_enabled():
            return []
        vectors = self._load_vectors(kind, graph_id)
        if not vectors:
            return []
        try:
            query_vector = self._embed_texts([text])[0]
        except Exception as error:
            logger.warning(f"query embedding 失败，退化为 FTS：{error}")
            return []
        scored = [
            (self._cosine(query_vector, vector), item_uuid)
            for item_uuid, vector in vectors
        ]
        scored.sort(key=lambda pair: pair[0], reverse=True)
        return [item_uuid for score, item_uuid in scored[:top_n] if score > 0.0]

    @staticmethod
    def _rrf(*rankings: List[str], k: int = 60) -> List[str]:
        scores: Dict[str, float] = {}
        for ranking in rankings:
            for rank, item_uuid in enumerate(ranking, start=1):
                scores[item_uuid] = scores.get(item_uuid, 0.0) + 1.0 / (k + rank)
        return sorted(scores, key=lambda item_uuid: -scores[item_uuid])

    @staticmethod
    def _cosine(left: Any, right: Any) -> float:
        if len(left) != len(right):
            return 0.0
        dot = sum(a * b for a, b in zip(left, right))
        norm_left = math.sqrt(sum(a * a for a in left))
        norm_right = math.sqrt(sum(b * b for b in right))
        if norm_left == 0.0 or norm_right == 0.0:
            return 0.0
        return dot / (norm_left * norm_right)

    # ------------------------------------------------------------------ 重排
    def _rerank_enabled(self) -> bool:
        return self._reranker is not None or bool(Config.RERANK_MODEL)

    def _rerank_scores(self, query: str, documents: List[str]) -> Optional[List[float]]:
        if not documents:
            return []
        if self._reranker is not None:
            return [float(score) for score in self._reranker(query, documents)]
        if not Config.RERANK_MODEL:
            return []
        response = httpx.post(
            f"{Config.RERANK_BASE_URL.rstrip('/')}/rerank",
            headers={"Authorization": f"Bearer {Config.RERANK_API_KEY or ''}"},
            json={"model": Config.RERANK_MODEL, "query": query, "documents": documents},
            timeout=RERANK_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        return self._rerank_scores_from_payload(response.json(), len(documents))

    @staticmethod
    def _rerank_scores_from_payload(payload: Dict[str, Any], count: int) -> Optional[List[float]]:
        """把 {results:[{index, relevance_score}]} 还原成与 documents 同序的分数。

        结果缺任何一条都返回 None（调用方回退 RRF 顺序）：拿 0 补齐会把缺失候选排到最后，
        看起来像“精排过”，其实是坏响应。
        """
        scores: List[Optional[float]] = [None] * count
        for item in payload.get("results") or []:
            index = item.get("index")
            if isinstance(index, int) and 0 <= index < count:
                scores[index] = float(item.get("relevance_score") or 0.0)
        if any(score is None for score in scores):
            return None
        return [float(score) for score in scores]

    def _candidate_texts(self, kind: str, uuids: List[str]) -> Dict[str, str]:
        table, text_col = ("nodes", "summary") if kind == "nodes" else ("edges", "fact")
        with self._lock:
            rows = self._conn.execute(
                f"SELECT uuid, name, {text_col} AS body FROM {table}"
                f" WHERE uuid IN ({','.join('?' * len(uuids))})",
                uuids,
            ).fetchall()
        return {row["uuid"]: f"{row['name']}\n{row['body'] or ''}" for row in rows}

    def _rerank_uuids(self, kind: str, text: str, uuids: List[str], limit: int) -> List[str]:
        texts = self._candidate_texts(kind, uuids)
        documents = [texts.get(item_uuid, "") for item_uuid in uuids]
        try:
            scores = self._rerank_scores(text, documents)
        except Exception as error:
            logger.warning(f"rerank 失败，退化为 RRF 顺序：{error}")
            return uuids[:limit]
        if scores is None or len(scores) != len(uuids):
            logger.warning("rerank 返回条数与候选数不一致，退化为 RRF 顺序")
            return uuids[:limit]
        ranked = sorted(zip(uuids, scores), key=lambda pair: pair[1], reverse=True)
        return [item_uuid for item_uuid, _ in ranked[:limit]]

    # ------------------------------------------------------------------- 批处理
    def create_batch(self, *, metadata: Dict[str, Any]) -> Any:
        self._ensure_open()
        batch_id = uuid.uuid4().hex
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO batches(batch_id, status, metadata, created_at) VALUES(?,?,?,?)",
                (batch_id, "draft", json.dumps(metadata or {}, ensure_ascii=False), _now()),
            )
        return type("LocalBatch", (), {"batch_id": batch_id, "status": "draft"})()

    def list_batches(self, *, limit: int, cursor: Optional[int]) -> Any:
        offset = int(cursor or 0)
        with self._lock:
            rows = self._conn.execute(
                "SELECT batch_id, status, metadata FROM batches"
                " ORDER BY created_at DESC, batch_id DESC LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
        batches = [
            type(
                "LocalBatch",
                (),
                {
                    "batch_id": row["batch_id"],
                    "status": row["status"],
                    "metadata": json.loads(row["metadata"] or "{}"),
                },
            )()
            for row in rows
        ]
        next_cursor = offset + limit if len(rows) == limit else None
        return type("LocalBatchPage", (), {"batches": batches, "next_cursor": next_cursor})()

    def add_batch_items(self, *, batch_id: str, items: List[Any]) -> List[LocalBatchItem]:
        self._ensure_open()
        created: List[LocalBatchItem] = []
        with self._lock, self._conn:
            base = self._conn.execute(
                "SELECT COALESCE(MAX(sequence_index) + 1, 0) AS n FROM batch_items WHERE batch_id=?",
                (batch_id,),
            ).fetchone()["n"]
            for offset, item in enumerate(items):
                sequence_index = base + offset
                episode_uuid = uuid.uuid4().hex
                metadata = getattr(item, "metadata", None) or {}
                self._conn.execute(
                    "INSERT INTO episodes(uuid, graph_id, data, created_at, source_description,"
                    " metadata, processed) VALUES(?,?,?,?,?,?,0)",
                    (
                        episode_uuid,
                        getattr(item, "graph_id", ""),
                        getattr(item, "data", "") or "",
                        _now(),
                        getattr(item, "source_description", "") or "",
                        json.dumps(metadata, ensure_ascii=False),
                    ),
                )
                self._conn.execute(
                    "INSERT INTO batch_items(batch_id, sequence_index, episode_uuid, status)"
                    " VALUES(?,?,?,'pending')",
                    (batch_id, sequence_index, episode_uuid),
                )
                created.append(
                    LocalBatchItem(
                        sequence_index=sequence_index,
                        episode_uuid=episode_uuid,
                        status="pending",
                    )
                )
        return created

    def process_batch(self, *, batch_id: str) -> Any:
        self._ensure_open()
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE batches SET status='processing' WHERE batch_id=?", (batch_id,)
            )
        self._enqueue("batch", batch_id)
        return type("LocalBatch", (), {"batch_id": batch_id, "status": "processing"})()

    def get_batch(self, *, batch_id: str) -> LocalBatchInfo:
        with self._lock:
            row = self._conn.execute(
                "SELECT batch_id, status, metadata FROM batches WHERE batch_id=?", (batch_id,)
            ).fetchone()
            counts = self._conn.execute(
                "SELECT status, COUNT(*) AS n FROM batch_items WHERE batch_id=? GROUP BY status",
                (batch_id,),
            ).fetchall()
        total = sum(c["n"] for c in counts)
        succeeded = sum(c["n"] for c in counts if c["status"] == "succeeded")
        failed = sum(c["n"] for c in counts if c["status"] == "failed")
        done = succeeded + failed
        progress = type(
            "LocalBatchProgress",
            (),
            {
                "percent_complete": (done / total * 100) if total else 0.0,
                "succeeded_items": succeeded,
                "failed_items": failed,
                "total_items": total,
            },
        )()
        if row is None:
            return LocalBatchInfo(batch_id=batch_id, status="failed", progress=progress)
        return LocalBatchInfo(
            batch_id=row["batch_id"],
            status=row["status"],
            progress=progress,
            metadata=json.loads(row["metadata"] or "{}"),
        )

    def list_batch_items(
        self, *, batch_id: str, limit: int, cursor: Optional[int]
    ) -> Any:
        offset = int(cursor or 0)
        with self._lock:
            rows = self._conn.execute(
                "SELECT sequence_index, episode_uuid, status, error FROM batch_items"
                " WHERE batch_id=? ORDER BY sequence_index LIMIT ? OFFSET ?",
                (batch_id, limit, offset),
            ).fetchall()
        items = [
            LocalBatchItem(
                sequence_index=row["sequence_index"],
                episode_uuid=row["episode_uuid"],
                status=row["status"],
                error=row["error"],
            )
            for row in rows
        ]
        next_cursor = offset + limit if len(items) == limit else None
        return type("LocalBatchItemPage", (), {"items": items, "next_cursor": next_cursor})()

    # ------------------------------------------------------------------- 内部
    @staticmethod
    def _node_from_row(row: sqlite3.Row) -> LocalNode:
        return LocalNode(
            uuid_=row["uuid"],
            name=row["name"],
            labels=json.loads(row["labels"] or "[]"),
            summary=row["summary"] or "",
            attributes=json.loads(row["attributes"] or "{}"),
        )

    @staticmethod
    def _edge_from_row(row: sqlite3.Row) -> LocalEdge:
        return LocalEdge(
            uuid_=row["uuid"],
            name=row["name"],
            fact=row["fact"] or "",
            source_node_uuid=row["source_node_uuid"],
            target_node_uuid=row["target_node_uuid"],
            attributes=json.loads(row["attributes"] or "{}"),
            created_at=row["created_at"],
            valid_at=row["valid_at"],
            invalid_at=row["invalid_at"],
            expired_at=row["expired_at"],
        )

    def _extract(self, ontology: Dict[str, Any], text: str) -> Dict[str, Any]:
        if self._extractor is not None:
            return self._extractor(ontology, text)
        if self._llm_client is None:
            from ..utils.llm_client import LLMClient

            self._llm_client = LLMClient()
        prompt = _build_extract_prompt(ontology, text)
        messages = [
            {"role": "system", "content": "你是知识图谱抽取器，只返回 JSON。"},
            {"role": "user", "content": prompt},
        ]
        attempts = max(1, int(EXTRACT_MAX_ATTEMPTS))
        for attempt in range(1, attempts + 1):
            try:
                return self._llm_client.chat_json(
                    messages=messages, temperature=0.1, max_tokens=2000
                )
            except Exception as error:
                if attempt >= attempts:
                    raise
                logger.warning(f"抽取请求失败（第 {attempt}/{attempts} 次），将重试: {error}")
                time.sleep(EXTRACT_RETRY_BACKOFF_SECONDS * attempt)

    def _process_episode(self, episode_uuid: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT graph_id, data, processed FROM episodes WHERE uuid=?", (episode_uuid,)
            ).fetchone()
        if row is None or row["processed"]:
            with self._lock:
                self._failed_episodes.pop(episode_uuid, None)
            return True
        graph_id = row["graph_id"]
        with self._lock:
            graph = self._conn.execute(
                "SELECT ontology FROM graphs WHERE graph_id=?", (graph_id,)
            ).fetchone()
        if graph is None:
            logger.warning(f"图谱 {graph_id} 已删除，跳过 episode {episode_uuid[:8]}")
            return True
        ontology = json.loads(graph["ontology"] or "{}") if graph else {}
        try:
            result = self._extract(ontology, row["data"])
        except Exception as error:
            logger.error(f"episode 抽取失败 {episode_uuid[:8]}: {error}")
            self._mark_episode_failed(episode_uuid, str(error))
            return False
        if not isinstance(result, dict):
            message = f"抽取结果不是 JSON 对象（{type(result).__name__}）"
            logger.error(f"episode {episode_uuid[:8]} {message}")
            self._mark_episode_failed(episode_uuid, message)
            return False
        pending = self._merge_extraction(graph_id, result, ontology)
        self._refresh_embeddings(pending)
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE episodes SET processed=1 WHERE uuid=?", (episode_uuid,)
            )
            self._failed_episodes.pop(episode_uuid, None)
        return True

    def _mark_episode_failed(self, episode_uuid: str, error: str) -> None:
        with self._lock:
            self._failed_episodes[episode_uuid] = (error or "unknown error")[:300]

    def _process_batch(self, batch_id: str) -> None:
        with self._lock:
            rows = self._conn.execute(
                "SELECT sequence_index, episode_uuid FROM batch_items"
                " WHERE batch_id=? ORDER BY sequence_index",
                (batch_id,),
            ).fetchall()
        failed = 0
        for row in rows:
            try:
                ok = self._process_episode(row["episode_uuid"])
            except Exception as error:  # 单条异常不能让整个 batch 停在 processing
                logger.error(f"batch item 处理异常 {row['episode_uuid'][:8]}: {error}")
                self._mark_episode_failed(row["episode_uuid"], str(error))
                ok = False
            error_text = None
            if not ok:
                with self._lock:
                    error_text = self._failed_episodes.get(row["episode_uuid"])
                error_text = (error_text or "processing failed")[:300]
            with self._lock, self._conn:
                self._conn.execute(
                    "UPDATE batch_items SET status=?, error=? WHERE batch_id=? AND sequence_index=?",
                    (
                        "succeeded" if ok else "failed",
                        error_text,
                        batch_id,
                        row["sequence_index"],
                    ),
                )
            failed += 0 if ok else 1
        status = "succeeded" if failed == 0 else ("partial" if failed < len(rows) else "failed")
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE batches SET status=? WHERE batch_id=?", (status, batch_id)
            )

    @staticmethod
    def _ontology_names(ontology: Optional[Dict[str, Any]], key: str) -> set:
        section = (ontology or {}).get(key)
        if isinstance(section, dict):
            return {name for name in section if isinstance(name, str) and name}
        if isinstance(section, list):
            return {name for name in section if isinstance(name, str) and name}
        return set()

    def _merge_extraction(
        self, graph_id: str, result: Dict[str, Any], ontology: Optional[Dict[str, Any]] = None
    ) -> List[tuple]:
        """写入实体/关系，返回待写入向量的 (kind, uuid, text) 列表。"""
        if not isinstance(result, dict):
            logger.warning(f"抽取结果不是 JSON 对象，已忽略: {type(result).__name__}")
            return []
        entities = result.get("entities") or []
        edges = result.get("edges") or []
        if not isinstance(entities, list):
            entities = []
        if not isinstance(edges, list):
            edges = []
        entity_types = self._ontology_names(ontology, "entity_types")
        edge_types = self._ontology_names(ontology, "edge_types")
        now = _now()
        pending: List[tuple] = []
        with self._lock, self._conn:
            if self._conn.execute(
                "SELECT 1 FROM graphs WHERE graph_id=?", (graph_id,)
            ).fetchone() is None:
                logger.warning(f"图谱 {graph_id} 已删除，丢弃本次抽取结果")
                return []
            resolved: Dict[str, str] = {}
            for entity in entities:
                if not isinstance(entity, dict):
                    continue
                name = _clean_str(entity.get("name"))
                if not name:
                    continue
                etype = _clean_str(entity.get("type")) or "Entity"
                if entity_types and etype not in entity_types:
                    logger.debug(f"实体 {name} 的类型 {etype!r} 不在本体中，归为 Entity")
                    etype = "Entity"
                summary = _clean_str(entity.get("summary"))
                attributes = entity.get("attributes") or {}
                if not isinstance(attributes, dict):
                    attributes = {}
                node_uuid = self._upsert_node(
                    graph_id, name, etype, summary, attributes, now
                )
                resolved[_norm(name)] = node_uuid
                pending.append(("node", node_uuid, f"{name}\n{summary}"))
            for edge in edges:
                if not isinstance(edge, dict):
                    continue
                source_name = _clean_str(edge.get("source"))
                target_name = _clean_str(edge.get("target"))
                edge_type = _clean_str(edge.get("type")) or "RELATED_TO"
                if edge_types and edge_type not in edge_types:
                    edge_type = "RELATED_TO"
                fact = _clean_str(edge.get("fact"))
                if not source_name or not target_name:
                    continue
                source_uuid = resolved.get(_norm(source_name))
                if source_uuid is None:
                    source_uuid = self._ensure_node(graph_id, source_name, now)
                    pending.append(
                        ("node", source_uuid, self._pending_text_for_node(source_uuid, source_name))
                    )
                target_uuid = resolved.get(_norm(target_name))
                if target_uuid is None:
                    target_uuid = self._ensure_node(graph_id, target_name, now)
                    pending.append(
                        ("node", target_uuid, self._pending_text_for_node(target_uuid, target_name))
                    )
                edge_uuid = self._upsert_edge(
                    graph_id, edge_type, fact, source_uuid, target_uuid, now
                )
                pending.append(("edge", edge_uuid, f"{edge_type}\n{fact}"))
        # 同一节点/边在一次抽取里可能被多次引用：按 (kind, uuid) 去重，最后写入的文本为准
        deduped: Dict[tuple, str] = {}
        for kind, item_uuid, text in pending:
            deduped[(kind, item_uuid)] = text
        return [(kind, item_uuid, text) for (kind, item_uuid), text in deduped.items()]

    def _pending_text_for_node(self, node_uuid: str, fallback_name: str) -> str:
        """边端点自动补建的节点也要进向量队列（否则它们永远没有向量）。"""

        row = self._conn.execute(
            "SELECT name, summary FROM nodes WHERE uuid=?", (node_uuid,)
        ).fetchone()
        name = row["name"] if row else fallback_name
        summary = (row["summary"] or "") if row else ""
        return f"{name}\n{summary}"

    def _upsert_node(
        self,
        graph_id: str,
        name: str,
        etype: str,
        summary: str,
        attributes: Dict[str, Any],
        now: str,
    ) -> str:
        name_norm = _norm(name)
        row = self._conn.execute(
            "SELECT uuid, summary, attributes FROM nodes WHERE graph_id=? AND type=? AND name_norm=?",
            (graph_id, etype, name_norm),
        ).fetchone()
        if row is None:
            node_uuid = uuid.uuid4().hex
            labels = ["Entity"] if etype == "Entity" else ["Entity", etype]
            self._conn.execute(
                "INSERT INTO nodes(uuid, graph_id, name, name_norm, type, labels, summary,"
                " attributes, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    node_uuid,
                    graph_id,
                    name,
                    name_norm,
                    etype,
                    json.dumps(labels, ensure_ascii=False),
                    summary,
                    json.dumps(attributes, ensure_ascii=False),
                    now,
                ),
            )
            self._index_node(node_uuid, name, summary)
            return node_uuid
        merged_attributes = json.loads(row["attributes"] or "{}")
        merged_attributes.update(attributes)
        merged_summary = row["summary"] or ""
        if len(summary) > len(merged_summary) and summary not in merged_summary:
            merged_summary = f"{merged_summary}；{summary}" if merged_summary else summary
        self._conn.execute(
            "UPDATE nodes SET summary=?, attributes=? WHERE uuid=?",
            (
                merged_summary,
                json.dumps(merged_attributes, ensure_ascii=False),
                row["uuid"],
            ),
        )
        self._index_node(row["uuid"], name, merged_summary)
        return row["uuid"]

    def _ensure_node(self, graph_id: str, name: str, now: str) -> str:
        row = self._conn.execute(
            "SELECT uuid FROM nodes WHERE graph_id=? AND name_norm=? LIMIT 1",
            (graph_id, _norm(name)),
        ).fetchone()
        if row:
            return row["uuid"]
        return self._upsert_node(graph_id, name, "Entity", "", {}, now)

    def _upsert_edge(
        self,
        graph_id: str,
        name: str,
        fact: str,
        source_uuid: str,
        target_uuid: str,
        now: str,
    ) -> str:
        row = self._conn.execute(
            "SELECT uuid, fact FROM edges WHERE graph_id=? AND source_node_uuid=?"
            " AND target_node_uuid=? AND name=?",
            (graph_id, source_uuid, target_uuid, name),
        ).fetchone()
        if row is None:
            edge_uuid = uuid.uuid4().hex
            self._conn.execute(
                "INSERT INTO edges(uuid, graph_id, name, fact, source_node_uuid,"
                " target_node_uuid, created_at, valid_at) VALUES(?,?,?,?,?,?,?,?)",
                (edge_uuid, graph_id, name, fact, source_uuid, target_uuid, now, now),
            )
            self._index_edge(edge_uuid, name, fact)
            return edge_uuid
        merged_fact = row["fact"] or ""
        if fact and fact != merged_fact and fact not in merged_fact:
            merged_fact = f"{merged_fact}；{fact}" if merged_fact else fact
        self._conn.execute(
            "UPDATE edges SET fact=?, valid_at=? WHERE uuid=?", (merged_fact, now, row["uuid"])
        )
        self._index_edge(row["uuid"], name, merged_fact)
        return row["uuid"]

    def _index_node(self, node_uuid: str, name: str, summary: str) -> None:
        self._conn.execute("DELETE FROM nodes_fts WHERE uuid=?", (node_uuid,))
        self._conn.execute(
            "INSERT INTO nodes_fts(uuid, name, summary) VALUES(?,?,?)",
            (node_uuid, name, summary or ""),
        )

    def _index_edge(self, edge_uuid: str, name: str, fact: str) -> None:
        self._conn.execute("DELETE FROM edges_fts WHERE uuid=?", (edge_uuid,))
        self._conn.execute(
            "INSERT INTO edges_fts(uuid, name, fact) VALUES(?,?,?)",
            (edge_uuid, name, fact or ""),
        )
