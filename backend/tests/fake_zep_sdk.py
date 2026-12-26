"""内存版 Zep SDK 假实现：只覆盖 ZepGraphStore / zep_paging 用到的调用面。

用途：让「同一组契约断言」能同时跑在 ZepGraphStore(假 SDK) 与 LocalGraphStore 上。
与真实 Zep 的两处有意简化（契约测试已避开对应断言）：
  1. `graph.add` / `batch.process` 同步完成抽取（Zep 为异步，processed 稍后才翻 true）；
  2. `get_graph` 未命中时抛 KeyError（Zep 抛 NotFoundError，local 返回 None）。
"""

from __future__ import annotations

import uuid as uuidlib
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class _Page:
    def __init__(self, data: List[Any], headers: Optional[Dict[str, str]] = None):
        self.data = data
        self.headers = headers or {}


class _Episode:
    def __init__(self, graph_id: str, data: str):
        self.uuid_ = uuidlib.uuid4().hex
        self.graph_id = graph_id
        self.data = data
        self.processed = False


class FakeZepClient:
    """只实现契约测试需要的 Zep SDK 方法。"""

    def __init__(self, extractor: Optional[Callable[[Dict[str, Any], str], Dict[str, Any]]] = None):
        self._extractor = extractor
        self.graphs: Dict[str, SimpleNamespace] = {}
        self.nodes: Dict[tuple, SimpleNamespace] = {}
        self.edges: Dict[tuple, SimpleNamespace] = {}
        self.episodes: Dict[str, _Episode] = {}
        self.batches: Dict[str, SimpleNamespace] = {}
        self.batch_items: Dict[str, List[SimpleNamespace]] = {}
        self.ontologies: Dict[str, Any] = {}

        self.graph = SimpleNamespace(
            create=self._create_graph,
            get=self._get_graph,
            delete=self._delete_graph,
            set_ontology=self._set_ontology,
            add=self._add_episode,
            episode=SimpleNamespace(get=self._get_episode),
            search=self._search,
            node=SimpleNamespace(
                get=self._get_node,
                get_edges=self._get_node_edges,
                with_raw_response=SimpleNamespace(get_by_graph_id=self._nodes_page),
            ),
            edge=SimpleNamespace(
                with_raw_response=SimpleNamespace(get_by_graph_id=self._edges_page),
            ),
        )
        self.batch = SimpleNamespace(
            create=self._create_batch,
            add=self._add_batch_items,
            process=self._process_batch,
            get=self._get_batch,
            list=self._list_batches,
            list_items=self._list_batch_items,
        )

    # ---- graph ----
    def _create_graph(self, *, graph_id, name, description):
        self.graphs[graph_id] = SimpleNamespace(
            graph_id=graph_id, name=name, description=description
        )
        return self.graphs[graph_id]

    def _get_graph(self, graph_id):
        return self.graphs[graph_id]

    def _delete_graph(self, *, graph_id):
        self.graphs.pop(graph_id, None)
        for key in [k for k, v in self.nodes.items() if v.graph_id == graph_id]:
            del self.nodes[key]
        for key in [k for k, v in self.edges.items() if v.graph_id == graph_id]:
            del self.edges[key]

    def _set_ontology(self, *, graph_ids, entities, edges):
        for graph_id in graph_ids:
            self.ontologies[graph_id] = {"entities": entities, "edges": edges}

    # ---- memory ----
    def _add_episode(self, *, graph_id, type, data, created_at, source_description, metadata):
        episode = _Episode(graph_id, data)
        self.episodes[episode.uuid_] = episode
        self._extract(episode)
        return SimpleNamespace(uuid_=episode.uuid_, processed=episode.processed)

    def _get_episode(self, *, uuid_):
        episode = self.episodes[uuid_]
        return SimpleNamespace(uuid_=episode.uuid_, processed=episode.processed)

    # ---- search ----
    def _search(self, *, graph_id, query, limit, scope, reranker):
        terms = [term for term in (query or "").split() if term]

        def matches(*texts: str) -> bool:
            blob = " ".join(texts)
            return any(term in blob for term in terms)

        edges = []
        nodes = []
        if scope in ("edges", "both"):
            edges = [
                edge for edge in self.edges.values()
                if edge.graph_id == graph_id and matches(edge.name, edge.fact)
            ][:limit]
        if scope in ("nodes", "both"):
            nodes = [
                node for node in self.nodes.values()
                if node.graph_id == graph_id and matches(node.name, node.summary)
            ][:limit]
        return SimpleNamespace(edges=edges, nodes=nodes)

    # ---- node / edge reads ----
    def _get_node(self, *, uuid_):
        for node in self.nodes.values():
            if node.uuid_ == uuid_:
                return node
        raise KeyError(uuid_)

    def _get_node_edges(self, *, node_uuid):
        return [
            edge for edge in self.edges.values()
            if node_uuid in (edge.source_node_uuid, edge.target_node_uuid)
        ]

    def _nodes_page(self, graph_id, limit=100, cursor=None):
        items = [node for node in self.nodes.values() if node.graph_id == graph_id]
        return self._page(items, limit, cursor)

    def _edges_page(self, graph_id, limit=100, cursor=None):
        items = [edge for edge in self.edges.values() if edge.graph_id == graph_id]
        return self._page(items, limit, cursor)

    @staticmethod
    def _page(items: List[Any], limit: int, cursor: Optional[str]) -> _Page:
        start = int(cursor) if cursor else 0
        chunk = items[start:start + limit]
        next_start = start + len(chunk)
        headers = {"zep-next-cursor": str(next_start)} if next_start < len(items) else {}
        return _Page(chunk, headers)

    # ---- batch ----
    def _create_batch(self, *, metadata):
        batch_id = uuidlib.uuid4().hex
        self.batches[batch_id] = SimpleNamespace(
            batch_id=batch_id, status="draft", metadata=metadata or {}
        )
        self.batch_items[batch_id] = []
        return SimpleNamespace(batch_id=batch_id, status="draft")

    def _add_batch_items(self, *, batch_id, items):
        created = []
        base = len(self.batch_items[batch_id])
        for offset, item in enumerate(items):
            episode = _Episode(getattr(item, "graph_id", ""), getattr(item, "data", "") or "")
            self.episodes[episode.uuid_] = episode
            row = SimpleNamespace(
                sequence_index=base + offset,
                episode_uuid=episode.uuid_,
                status="pending",
                error=None,
            )
            self.batch_items[batch_id].append(row)
            created.append(row)
        return created

    def _process_batch(self, *, batch_id):
        rows = self.batch_items[batch_id]
        for row in rows:
            try:
                self._extract(self.episodes[row.episode_uuid])
                row.status = "succeeded"
            except Exception as error:  # 抽取失败只标 item 失败
                row.status = "failed"
                row.error = str(error)
        statuses = {row.status for row in rows}
        if statuses == {"succeeded"}:
            status = "succeeded"
        elif statuses == {"failed"}:
            status = "failed"
        else:
            status = "partial"
        self.batches[batch_id].status = status
        return SimpleNamespace(batch_id=batch_id, status=status)

    def _get_batch(self, *, batch_id):
        batch = self.batches[batch_id]
        rows = self.batch_items[batch_id]
        total = len(rows)
        succeeded = sum(1 for row in rows if row.status == "succeeded")
        failed = sum(1 for row in rows if row.status == "failed")
        progress = SimpleNamespace(
            percent_complete=((succeeded + failed) / total * 100) if total else 0.0,
            succeeded_items=succeeded,
            failed_items=failed,
            total_items=total,
        )
        return SimpleNamespace(
            batch_id=batch_id, status=batch.status, progress=progress, metadata=batch.metadata
        )

    def _list_batches(self, *, limit, cursor=None):
        batches = [
            SimpleNamespace(batch_id=b.batch_id, status=b.status, metadata=b.metadata)
            for b in list(self.batches.values())[:limit]
        ]
        return SimpleNamespace(batches=batches, next_cursor=None)

    def _list_batch_items(self, *, batch_id, limit, cursor=None):
        rows = self.batch_items[batch_id]
        start = int(cursor) if cursor else 0
        chunk = rows[start:start + limit]
        next_cursor = str(start + limit) if start + limit < len(rows) else None
        return SimpleNamespace(items=chunk, next_cursor=next_cursor)

    # ---- extraction (fake, mirrors the local store's merge rules) ----
    def _extract(self, episode: _Episode) -> None:
        if episode.processed:
            return
        if self._extractor is None:
            episode.processed = True
            return
        result = self._extractor(self.ontologies.get(episode.graph_id, {}), episode.data)
        resolved: Dict[str, SimpleNamespace] = {}
        for entity in result.get("entities") or []:
            name = (entity.get("name") or "").strip()
            if not name:
                continue
            entity_type = (entity.get("type") or "").strip() or "Entity"
            key = (episode.graph_id, entity_type, name.lower())
            summary = (entity.get("summary") or "").strip()
            node = self.nodes.get(key)
            if node is None:
                node = SimpleNamespace(
                    uuid_=uuidlib.uuid4().hex,
                    graph_id=episode.graph_id,
                    name=name,
                    labels=["Entity"] if entity_type == "Entity" else ["Entity", entity_type],
                    summary=summary,
                    attributes=entity.get("attributes") or {},
                    created_at=_now(),
                )
                self.nodes[key] = node
            elif summary and summary not in node.summary and len(summary) > len(node.summary):
                node.summary = f"{node.summary}；{summary}" if node.summary else summary
            resolved[name.lower()] = node
        for edge in result.get("edges") or []:
            source_name = (edge.get("source") or "").strip().lower()
            target_name = (edge.get("target") or "").strip().lower()
            if not source_name or not target_name:
                continue
            source = resolved.get(source_name)
            target = resolved.get(target_name)
            if source is None or target is None:
                continue
            edge_name = (edge.get("type") or "").strip() or "RELATED_TO"
            fact = (edge.get("fact") or "").strip()
            key = (episode.graph_id, source.uuid_, target.uuid_, edge_name)
            existing = self.edges.get(key)
            if existing is None:
                self.edges[key] = SimpleNamespace(
                    uuid_=uuidlib.uuid4().hex,
                    graph_id=episode.graph_id,
                    name=edge_name,
                    fact=fact,
                    source_node_uuid=source.uuid_,
                    target_node_uuid=target.uuid_,
                    attributes={},
                    created_at=_now(),
                    valid_at=_now(),
                    invalid_at=None,
                    expired_at=None,
                )
            elif fact and fact not in existing.fact:
                existing.fact = f"{existing.fact}；{fact}" if existing.fact else fact
                existing.valid_at = _now()
        episode.processed = True
