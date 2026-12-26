"""对外部署能力测试：API Token 鉴权、/health 就绪检查、前端构建产物托管。"""

import pytest

from app import create_app
from app.config import Config
from app.services import graph_store as graph_store_module
from app.services.local_graph_store import LocalGraphStore


def fake_extractor(_ontology, text):
    if "澜舟科技" not in text:
        return {"entities": [], "edges": []}
    return {
        "entities": [
            {"name": "澜舟科技", "type": "Company", "summary": "风电智能运维公司"},
            {"name": "周岚", "type": "Person", "summary": "首席执行官"},
        ],
        "edges": [
            {"source": "周岚", "target": "澜舟科技", "type": "CEO_OF", "fact": "周岚任首席执行官"},
        ],
    }


@pytest.fixture()
def app_env(tmp_path, monkeypatch):
    """本地后端 + 一个已建图的库；默认不配置 API token。"""

    path = str(tmp_path / "offering.sqlite3")
    graph_store_module.reset_local_stores()
    store = LocalGraphStore(path, extractor=fake_extractor)
    store.create_graph(graph_id="g1", name="demo", description="d")
    store.add_episode(graph_id="g1", data="周岚在澜舟科技任首席执行官",
                      created_at="2026-01-05T09:00:00+00:00", source_description="doc", metadata={})
    assert store.wait_idle(timeout=10)
    graph_store_module._LOCAL_STORES[path] = store

    monkeypatch.setattr(Config, "GRAPH_BACKEND", "local")
    monkeypatch.setattr(Config, "GRAPH_DB_PATH", path)
    monkeypatch.setattr(Config, "LLM_API_KEY", "test-llm-key")
    monkeypatch.setattr(Config, "ZEP_API_KEY", None)
    monkeypatch.delenv("MIROFISH_API_TOKEN", raising=False)
    monkeypatch.delenv("FRONTEND_DIST", raising=False)
    yield {"store": store, "db_path": path, "app": create_app()}
    graph_store_module.reset_local_stores()


def test_api_is_open_when_no_token_configured(app_env):
    client = app_env["app"].test_client()

    response = client.get("/api/graph/tasks")

    assert response.status_code == 200
    assert response.get_json()["success"] is True


def test_api_requires_token_when_configured(app_env, monkeypatch):
    monkeypatch.setenv("MIROFISH_API_TOKEN", "secret-one, secret-two")
    client = app_env["app"].test_client()

    missing = client.get("/api/graph/tasks")
    wrong = client.get("/api/graph/tasks", headers={"Authorization": "Bearer nope"})
    bearer = client.get("/api/graph/tasks", headers={"Authorization": "Bearer secret-two"})
    api_key = client.get("/api/graph/tasks", headers={"X-API-Key": "secret-one"})

    assert missing.status_code == 401 and missing.get_json()["success"] is False
    assert wrong.status_code == 401
    assert bearer.status_code == 200 and bearer.get_json()["success"] is True
    assert api_key.status_code == 200 and api_key.get_json()["success"] is True


def test_cors_preflight_is_not_blocked_by_token(app_env, monkeypatch):
    monkeypatch.setenv("MIROFISH_API_TOKEN", "secret-one")
    client = app_env["app"].test_client()

    response = client.options(
        "/api/graph/tasks",
        headers={"Origin": "http://localhost:3000",
                 "Access-Control-Request-Method": "GET"},
    )

    assert response.status_code in (200, 204)


def test_health_is_public_and_reports_readiness(app_env, monkeypatch):
    monkeypatch.setenv("MIROFISH_API_TOKEN", "secret-one")
    client = app_env["app"].test_client()

    response = client.get("/health")
    body = response.get_json()

    assert response.status_code == 200
    assert body["status"] == "ok" and body["ready"] is True
    assert body["graph_backend"] == "local"
    assert body["auth_required"] is True
    assert body["llm_configured"] is True
    assert body["graph_db"]["ok"] is True
    assert body["graph_db"]["nodes"] == 2 and body["graph_db"]["edges"] == 1
    # 不泄露任何密钥/Token 明文
    raw = response.get_data(as_text=True)
    assert "secret-one" not in raw and "test-llm-key" not in raw


def test_health_is_degraded_when_config_is_incomplete(app_env, monkeypatch):
    monkeypatch.setattr(Config, "LLM_API_KEY", None)
    client = app_env["app"].test_client()

    response = client.get("/health")
    body = response.get_json()

    assert response.status_code == 503
    assert body["ready"] is False and body["status"] == "degraded"
    assert any("LLM_API_KEY" in error for error in body["config_errors"])


def test_health_is_degraded_when_graph_db_is_unreadable(app_env, monkeypatch, tmp_path):
    broken = tmp_path / "not-a-db"
    broken.mkdir()
    monkeypatch.setattr(Config, "GRAPH_DB_PATH", str(broken))
    graph_store_module.reset_local_stores()
    client = app_env["app"].test_client()

    response = client.get("/health")
    body = response.get_json()

    assert response.status_code == 503
    assert body["ready"] is False and body["graph_db"]["ok"] is False


def test_frontend_dist_is_served_with_spa_fallback(tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<html><body>mirofish-spa</body></html>", encoding="utf-8")
    (dist / "assets" / "app.js").write_text("console.log('mirofish')", encoding="utf-8")
    monkeypatch.setenv("FRONTEND_DIST", str(dist))
    monkeypatch.setenv("MIROFISH_API_TOKEN", "secret-one")
    monkeypatch.setattr(Config, "GRAPH_BACKEND", "local")
    monkeypatch.setattr(Config, "GRAPH_DB_PATH", str(tmp_path / "spa.sqlite3"))
    monkeypatch.setattr(Config, "LLM_API_KEY", "test-key")
    graph_store_module.reset_local_stores()

    client = create_app().test_client()

    root = client.get("/")
    spa_route = client.get("/projects/123")
    asset = client.get("/assets/app.js")
    api_404 = client.get("/api/does-not-exist", headers={"Authorization": "Bearer secret-one"})
    api_ok = client.get("/api/graph/tasks", headers={"Authorization": "Bearer secret-one"})

    assert root.status_code == 200 and "mirofish-spa" in root.get_data(as_text=True)
    assert spa_route.status_code == 200 and "mirofish-spa" in spa_route.get_data(as_text=True)
    assert asset.status_code == 200 and "mirofish" in asset.get_data(as_text=True)
    assert api_404.status_code == 404 and api_404.get_json()["success"] is False
    assert api_ok.status_code == 200
    graph_store_module.reset_local_stores()
