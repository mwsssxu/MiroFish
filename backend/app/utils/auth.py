"""对外部署的 API 访问控制（可选启用）。

配置环境变量 `MIROFISH_API_TOKEN`（可用逗号分隔多个 token）后，除 `/health`
与 CORS 预检（OPTIONS）外，所有 `/api/*` 请求都必须携带 token：

    Authorization: Bearer <token>
    或 X-API-Key: <token>

未配置 `MIROFISH_API_TOKEN` 时不启用鉴权（保持本地开发/单机使用与既有测试兼容）。
token 用 `hmac.compare_digest` 比较，避免时序侧信道。
"""

from __future__ import annotations

import hmac
import os
from typing import List

from flask import jsonify, request

EXEMPT_PATHS = {"/health"}
EXEMPT_PREFIXES = ("/static/", "/assets/")


def configured_tokens() -> List[str]:
    """当前生效的 API token 列表；空列表表示未启用鉴权。"""

    raw = os.environ.get("MIROFISH_API_TOKEN") or ""
    return [token.strip() for token in raw.split(",") if token.strip()]


def _presented_token() -> str:
    header = request.headers.get("Authorization", "")
    if header.lower().startswith("bearer "):
        return header[7:].strip()
    return (request.headers.get("X-API-Key") or "").strip()


def token_matches(presented: str, tokens: List[str]) -> bool:
    if not presented:
        return False
    return any(hmac.compare_digest(presented, token) for token in tokens)


def enforce_api_token():
    """Flask before_request 钩子：未配置 token 时不启用；OPTIONS 与健康检查放行。"""

    tokens = configured_tokens()
    if not tokens or request.method == "OPTIONS":
        return None
    path = request.path or "/"
    if path in EXEMPT_PATHS or path.startswith(EXEMPT_PREFIXES):
        return None
    if not path.startswith("/api/"):
        return None
    if token_matches(_presented_token(), tokens):
        return None
    return (
        jsonify({
            "success": False,
            "error": "未授权：缺少或无效的 API Token（Authorization: Bearer <token> 或 X-API-Key）",
        }),
        401,
    )
