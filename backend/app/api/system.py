"""系统健康 / 就绪信息：给外部部署的探针与运维使用，不输出任何密钥内容。"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any, Dict

from ..config import Config
from ..utils.auth import configured_tokens
from ..utils.logger import get_logger

logger = get_logger("mirofish.system")


def _local_graph_stats() -> Dict[str, Any]:
    try:
        from ..services.graph_store import graph_store_for

        store = graph_store_for(None)
        stats = store.stats()
        return {"ok": True, **stats}
    except Exception as error:  # 数据库不可读时健康检查要报 degraded，而不是 500
        logger.warning(f"健康检查读取本地图谱库失败: {error}")
        return {"ok": False, "error": str(error)[:200]}


def health_payload() -> Dict[str, Any]:
    """返回 `{status, ready, ...}`：ready=False 时 /health 返回 503。"""

    payload: Dict[str, Any] = {
        "status": "ok",
        "ready": True,
        "service": "MiroFish Backend",
        "version": os.environ.get("MIROFISH_VERSION", "0.1.0"),
        "graph_backend": Config.GRAPH_BACKEND,
        "auth_required": bool(configured_tokens()),
        "llm_configured": bool(Config.LLM_API_KEY),
        "embedding_configured": bool(Config.EMBEDDING_MODEL),
        "rerank_configured": bool(Config.RERANK_MODEL),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    if Config.GRAPH_BACKEND == "local":
        payload["graph_db"] = _local_graph_stats()
        if not payload["graph_db"]["ok"]:
            payload["status"] = "degraded"
            payload["ready"] = False
    else:
        payload["zep_configured"] = bool(Config.ZEP_API_KEY)

    errors = Config.validate()
    if errors:
        payload["config_errors"] = errors
        payload["status"] = "degraded"
        payload["ready"] = False
    return payload
