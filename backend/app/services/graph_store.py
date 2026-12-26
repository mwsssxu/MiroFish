"""GraphStore：图谱后端的抽象接口 + Zep Cloud 适配器。

P0 只做接口抽取：`ZepGraphStore` 是唯一实现，逐调用透传到原 Zep 客户端，
行为与原代码完全一致。后续本地实现（如 SQLite）实现同一 Protocol 即可。

返回对象契约（鸭子类型，不绑定 Zep 类）：
  node     : uuid_ 或 uuid, name, labels, summary, attributes
  edge     : uuid_ 或 uuid, name, fact, source_node_uuid, target_node_uuid,
             created_at, valid_at, invalid_at, expired_at, attributes
  episode  : uuid_ 或 uuid, processed
  search   : edges[], nodes[]
  batch    : batch_id, status, progress.percent_complete, progress.succeeded_items
  batch_item: sequence_index, episode_uuid
  batch页  : batches[], next_cursor
  item页   : items[], next_cursor
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Protocol

from ..config import Config
from ..utils.zep_paging import fetch_all_edges, fetch_all_nodes


class GraphStore(Protocol):
    """图谱读写原语。所有方法均为同步调用，重试由调用方或实现内部负责。"""

    client: Any

    # ---- 图谱生命周期 ----
    def create_graph(self, *, graph_id: str, name: str, description: str) -> None: ...

    def get_graph(self, graph_id: str) -> Any: ...

    def delete_graph(self, graph_id: str) -> None: ...

    def set_ontology(
        self,
        *,
        graph_ids: List[str],
        entities: Dict[str, Any],
        edges: Optional[Dict[str, Any]],
    ) -> None: ...

    # ---- 记忆写入 / 处理状态 ----
    def add_episode(
        self,
        *,
        graph_id: str,
        data: str,
        created_at: str,
        source_description: str,
        metadata: Dict[str, Any],
        data_type: str = "text",
    ) -> Any: ...

    def get_episode(self, episode_uuid: str) -> Any: ...

    # ---- 检索 ----
    def search(
        self,
        *,
        graph_id: str,
        query: str,
        limit: int,
        scope: str,
        reranker: str,
    ) -> Any: ...

    def get_node(self, node_uuid: str) -> Any: ...

    def list_node_edges(self, node_uuid: str) -> List[Any]: ...

    def list_nodes(
        self,
        graph_id: str,
        page_size: int = 100,
        max_items: Optional[int] = None,
    ) -> List[Any]: ...

    def list_edges(
        self,
        graph_id: str,
        page_size: int = 100,
        max_items: Optional[int] = None,
    ) -> List[Any]: ...

    # ---- 批量摄入（文档分块） ----
    def create_batch(self, *, metadata: Dict[str, Any]) -> Any: ...

    def list_batches(self, *, limit: int, cursor: Optional[int]) -> Any: ...

    def add_batch_items(self, *, batch_id: str, items: List[Any]) -> List[Any]: ...

    def process_batch(self, *, batch_id: str) -> Any: ...

    def get_batch(self, *, batch_id: str) -> Any: ...

    def list_batch_items(
        self,
        *,
        batch_id: str,
        limit: int,
        cursor: Optional[int],
    ) -> Any: ...


class ZepGraphStore:
    """Zep Cloud 实现：纯透传，不改变任何请求形状。"""

    def __init__(self, client: Any):
        self.client = client

    # ---- 图谱生命周期 ----
    def create_graph(self, *, graph_id: str, name: str, description: str) -> None:
        self.client.graph.create(graph_id=graph_id, name=name, description=description)

    def get_graph(self, graph_id: str) -> Any:
        return self.client.graph.get(graph_id)

    def delete_graph(self, graph_id: str) -> None:
        self.client.graph.delete(graph_id=graph_id)

    def set_ontology(
        self,
        *,
        graph_ids: List[str],
        entities: Dict[str, Any],
        edges: Optional[Dict[str, Any]],
    ) -> None:
        self.client.graph.set_ontology(graph_ids=graph_ids, entities=entities, edges=edges)

    # ---- 记忆写入 / 处理状态 ----
    def add_episode(
        self,
        *,
        graph_id: str,
        data: str,
        created_at: str,
        source_description: str,
        metadata: Dict[str, Any],
        data_type: str = "text",
    ) -> Any:
        return self.client.graph.add(
            graph_id=graph_id,
            type=data_type,
            data=data,
            created_at=created_at,
            source_description=source_description,
            metadata=metadata,
        )

    def get_episode(self, episode_uuid: str) -> Any:
        return self.client.graph.episode.get(uuid_=episode_uuid)

    # ---- 检索 ----
    def search(
        self,
        *,
        graph_id: str,
        query: str,
        limit: int,
        scope: str,
        reranker: str,
    ) -> Any:
        return self.client.graph.search(
            graph_id=graph_id,
            query=query,
            limit=limit,
            scope=scope,
            reranker=reranker,
        )

    def get_node(self, node_uuid: str) -> Any:
        return self.client.graph.node.get(uuid_=node_uuid)

    def list_node_edges(self, node_uuid: str) -> List[Any]:
        return self.client.graph.node.get_edges(node_uuid=node_uuid)

    def list_nodes(
        self,
        graph_id: str,
        page_size: int = 100,
        max_items: Optional[int] = None,
    ) -> List[Any]:
        return fetch_all_nodes(self.client, graph_id, page_size=page_size, max_items=max_items)

    def list_edges(
        self,
        graph_id: str,
        page_size: int = 100,
        max_items: Optional[int] = None,
    ) -> List[Any]:
        return fetch_all_edges(self.client, graph_id, page_size=page_size, max_items=max_items)

    # ---- 批量摄入（文档分块） ----
    def create_batch(self, *, metadata: Dict[str, Any]) -> Any:
        return self.client.batch.create(metadata=metadata)

    def list_batches(self, *, limit: int, cursor: Optional[int]) -> Any:
        return self.client.batch.list(limit=limit, cursor=cursor)

    def add_batch_items(self, *, batch_id: str, items: List[Any]) -> List[Any]:
        return self.client.batch.add(batch_id=batch_id, items=items)

    def process_batch(self, *, batch_id: str) -> Any:
        return self.client.batch.process(batch_id=batch_id)

    def get_batch(self, *, batch_id: str) -> Any:
        return self.client.batch.get(batch_id=batch_id)

    def list_batch_items(
        self,
        *,
        batch_id: str,
        limit: int,
        cursor: Optional[int],
    ) -> Any:
        return self.client.batch.list_items(batch_id=batch_id, limit=limit, cursor=cursor)


def create_backend_client(api_key: Optional[str], get_zep_client: Any) -> Any:
    """按 GRAPH_BACKEND 构造底层客户端：zep → Zep client，local → None。

    `get_zep_client` 由调用方传入，保持各模块原有的 monkeypatch 注入点有效。
    """

    backend = (Config.GRAPH_BACKEND or "local").strip().lower()
    if backend == "zep":
        key = api_key or Config.ZEP_API_KEY
        if not key:
            raise ValueError("ZEP_API_KEY 未配置")
        return get_zep_client(key)
    return None


_LOCAL_STORES: Dict[str, Any] = {}


def reset_local_stores() -> None:
    """测试用：清空本地 store 缓存。"""

    _LOCAL_STORES.clear()


def graph_store_for(
    client: Any = None,
    *,
    backend: Optional[str] = None,
    db_path: Optional[str] = None,
) -> GraphStore:
    """按 `Config.GRAPH_BACKEND` 返回 GraphStore（zep / local）。"""

    name = (backend or Config.GRAPH_BACKEND or "local").strip().lower()
    if name == "zep":
        return ZepGraphStore(client)
    if name == "local":
        from .local_graph_store import LocalGraphStore

        path = str(db_path or Config.GRAPH_DB_PATH)
        store = _LOCAL_STORES.get(path)
        if store is None or getattr(store, "_closed", False):
            store = LocalGraphStore(path)
            _LOCAL_STORES[path] = store
        return store
    raise ValueError(
        f"GRAPH_BACKEND={name!r} 尚未实现"
        f"（当前仅支持 {', '.join(Config.SUPPORTED_GRAPH_BACKENDS)}）"
    )
