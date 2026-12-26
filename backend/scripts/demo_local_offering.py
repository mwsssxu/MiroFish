#!/usr/bin/env python3
"""本地图谱后端 · 对外方案演示脚本（可离线运行，也可切真实网关）。

用法：
  python scripts/demo_local_offering.py                    # 离线演示：不联网，注入确定性抽取器/向量器
  python scripts/demo_local_offering.py --live             # 真实网关演示：跑 validate_local_graph_backend.py（30 项）
  python scripts/demo_local_offering.py --live --with-simulation --max-rounds 1
  python scripts/demo_local_offering.py --work-dir /tmp/demo --transcript /tmp/demo.md

离线演示走真实 HTTP API（Flask test client），覆盖对外交付的关键能力：
  1) /health 就绪检查  2) API Token 鉴权（401/200，/health 免鉴权）  3) 前端 SPA 同源托管
  4) 建图（POST /api/graph/build → 轮询任务 → GET /api/graph/data）
  5) 实体接口  6) 检索（FTS5 + 向量 + RRF）  7) 备份 / 校验 / 恢复
所有临时文件都写在工作目录（默认 mkdtemp），不碰仓库 uploads/。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_DIR = BACKEND_DIR.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

DEMO_TOKEN = "demo-token-local-offering"

DEMO_TEXT = (
    "澜舟科技（LZ-TECH）是一家专注风电智能运维的公司，总部位于星港市。"
    "周岚自 2024 年起担任澜舟科技首席执行官。"
    "公司研发了智巡平台（ZHIXUN-01），用于识别风机叶片异常。"
    "2026 年 3 月，澜舟科技与海岳能源签署 HY-2026-01 协议，"
    "并计划于 2026 年 6 月将总部迁至海城市。"
)

DEMO_ONTOLOGY = {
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


def demo_extractor(_ontology, text):
    """离线确定性抽取器：不调用 LLM，按演示语料返回固定实体/关系。"""

    if "澜舟科技" not in text:
        return {"entities": [], "edges": []}
    return {
        "entities": [
            {"name": "澜舟科技", "type": "Company", "summary": "风电智能运维公司"},
            {"name": "周岚", "type": "Person", "summary": "澜舟科技首席执行官"},
            {"name": "智巡平台", "type": "Product", "summary": "识别风机叶片异常"},
        ],
        "edges": [
            {"source": "周岚", "target": "澜舟科技", "type": "CEO_OF",
             "fact": "周岚自 2024 年起担任澜舟科技首席执行官"},
            {"source": "澜舟科技", "target": "智巡平台", "type": "DEVELOPS",
             "fact": "澜舟科技研发了智巡平台"},
        ],
    }


def demo_embedder(texts):
    """离线 2 维玩具向量：让向量通道 + RRF 在无网关时也能演示。"""

    return [
        [float(any(key in text for key in ("CEO", "首席", "负责人"))),
         float(any(key in text for key in ("平台", "产品")))]
        for text in texts
    ]


class Demo:
    def __init__(self) -> None:
        self.checks = []
        self.steps = []
        self.lines = ["# MiroFish 本地图谱后端 · 对外方案演示记录", ""]

    def check(self, label: str, condition: bool, detail="") -> bool:
        ok = bool(condition)
        self.checks.append({"label": label, "ok": ok, "detail": str(detail)[:300]})
        mark = "✓" if ok else "✗"
        print(f"  {mark} {label}" + ("" if ok else f" — {detail}"), flush=True)
        self.lines.append(f"- {mark} {label}" + ("" if ok else f" — `{detail}`"))
        return ok

    def step(self, title: str) -> None:
        self.steps.append(title)
        print(f"\n[{len(self.steps)}] {title}", flush=True)
        self.lines += ["", f"## {len(self.steps)}. {title}", ""]

    def summary(self, extra=None) -> dict:
        failed = [item["label"] for item in self.checks if not item["ok"]]
        payload = {
            "checks": {"passed": len(self.checks) - len(failed), "failed": failed},
            "steps": self.steps,
        }
        if extra:
            payload.update(extra)
        return payload


def run_offline(args: argparse.Namespace) -> int:
    from app import create_app
    from app.config import Config
    from app.models.project import ProjectManager, ProjectStatus
    from app.services import graph_store as graph_store_module
    from app.services.local_graph_store import LocalGraphStore
    import backup_local_graph as backup

    work_dir = args.work_dir or tempfile.mkdtemp(prefix="mirofish-demo-")
    work_dir = os.path.abspath(work_dir)
    os.makedirs(work_dir, exist_ok=True)
    db_path = os.path.join(work_dir, "graphs", "local_graph.sqlite3")
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    started = time.time()

    Config.GRAPH_BACKEND = "local"
    Config.GRAPH_DB_PATH = db_path
    Config.UPLOAD_FOLDER = os.path.join(work_dir, "uploads")
    Config.LLM_API_KEY = Config.LLM_API_KEY or "demo-offline-key"
    Config.ZEP_API_KEY = None
    ProjectManager.PROJECTS_DIR = os.path.join(work_dir, "uploads", "projects")
    os.environ["MIROFISH_API_TOKEN"] = DEMO_TOKEN
    graph_store_module.reset_local_stores()
    store = LocalGraphStore(db_path, extractor=demo_extractor, embedder=demo_embedder)
    graph_store_module._LOCAL_STORES[db_path] = store

    demo = Demo()
    print(f"MiroFish 本地后端离线演示 · 工作目录 {work_dir}", flush=True)
    demo.lines.append(f"工作目录：`{work_dir}`（不写仓库 uploads/）")

    app = create_app()
    client = app.test_client()
    auth = {"Authorization": f"Bearer {DEMO_TOKEN}"}

    # 1) /health
    demo.step("/health 就绪检查")
    health = client.get("/health")
    body = health.get_json() or {}
    demo.check("HTTP 200 且 ready=true", health.status_code == 200 and body.get("ready") is True,
               body)
    demo.check("graph_backend=local", body.get("graph_backend") == "local", body.get("graph_backend"))
    demo.check("graph_db.ok=true", (body.get("graph_db") or {}).get("ok") is True, body.get("graph_db"))
    demo.check("auth_required=true", body.get("auth_required") is True)

    # 2) API Token 鉴权
    demo.step("API Token 鉴权")
    no_token = client.get("/api/graph/tasks")
    with_token = client.get("/api/graph/tasks", headers=auth)
    demo.check("无 Token 访问 /api/* 返回 401",
               no_token.status_code == 401 and (no_token.get_json() or {}).get("success") is False,
               no_token.status_code)
    demo.check("带 Bearer Token 返回 200",
               with_token.status_code == 200 and (with_token.get_json() or {}).get("success") is True,
               with_token.status_code)
    demo.check("/health 免鉴权", client.get("/health").status_code == 200)

    # 3) 前端 SPA 同源托管
    demo.step("前端同源托管（SPA）")
    dist_dir = Path(os.environ.get("FRONTEND_DIST") or (REPO_DIR / "frontend" / "dist"))
    dist_index = dist_dir / "index.html"
    if dist_index.is_file():
        page = client.get("/")
        deep = client.get("/projects/demo")
        demo.check("GET / 返回前端 index", page.status_code == 200
                   and "<html" in page.get_data(as_text=True).lower(), page.status_code)
        demo.check("前端深链回退到 index（SPA）", deep.status_code == 200
                   and "<html" in deep.get_data(as_text=True).lower(), deep.status_code)
    else:
        demo.check("前端 dist 未构建（可先 npm run build 再演示 SPA）", True,
                   "frontend/dist/index.html 不存在")

    # 4) 建图（HTTP API：POST /api/graph/build → 轮询任务 → GET /api/graph/data）
    demo.step("建图（HTTP API：POST /api/graph/build → 任务轮询 → 读图）")
    project = ProjectManager.create_project("对外方案演示")
    ProjectManager.save_extracted_text(project.project_id, DEMO_TEXT)
    project.ontology = DEMO_ONTOLOGY
    project.status = ProjectStatus.ONTOLOGY_GENERATED
    project.chunk_size = 500
    project.chunk_overlap = 50
    ProjectManager.save_project(project)

    build = client.post("/api/graph/build", headers=auth,
                        json={"project_id": project.project_id, "graph_name": "对外方案演示图谱"})
    build_body = build.get_json() or {}
    task_id = ((build_body.get("data") or {}).get("task_id"))
    demo.check("POST /api/graph/build 接受请求", build.status_code == 200
               and build_body.get("success") is True and bool(task_id), build_body)

    task = {}
    deadline = time.time() + (args.timeout or 60)
    while task_id and time.time() < deadline:
        task = (client.get(f"/api/graph/task/{task_id}", headers=auth).get_json() or {}).get("data") or {}
        if task.get("status") in ("completed", "failed"):
            break
        time.sleep(0.2)
    demo.check("建图任务完成（completed）", task.get("status") == "completed",
               task.get("error") or task.get("status"))

    refreshed = ProjectManager.get_project(project.project_id)
    graph_id = refreshed.graph_id if refreshed else None
    demo.check("项目已绑定 graph_id", bool(graph_id), graph_id)

    graph_data = {}
    if graph_id:
        graph_data = (client.get(f"/api/graph/data/{graph_id}", headers=auth).get_json() or {}).get("data") or {}
    nodes = graph_data.get("nodes") or []
    edges = graph_data.get("edges") or []
    demo.check("图谱有节点（≥3）", len(nodes) >= 3, len(nodes))
    demo.check("图谱有边（≥2）", len(edges) >= 2, len(edges))
    demo.check("本体类型生效", {"Company", "Person", "Product"}.issubset(
        {label for node in nodes for label in node.get("labels", [])}),
        sorted({label for node in nodes for label in node.get("labels", [])}))

    # 5) 实体接口
    demo.step("实体接口（/api/simulation/entities）")
    entities = {}
    if graph_id:
        entities = (client.get(f"/api/simulation/entities/{graph_id}?enrich=false",
                               headers=auth).get_json() or {}).get("data") or {}
    names = sorted(item["name"] for item in entities.get("entities", []))
    demo.check("实体列表返回 3 个实体", names == ["周岚", "智巡平台", "澜舟科技"], names)

    # 6) 检索（FTS5 + 向量 + RRF）
    demo.step("检索（FTS5 + 向量 + RRF）")
    if graph_id:
        fts = store.search(graph_id=graph_id, query="澜舟科技", limit=5, scope="nodes", reranker="rrf")
        semantic = store.search(graph_id=graph_id, query="首席执行官", limit=5, scope="nodes",
                                reranker="rrf")
        demo.check("全文检索命中「澜舟科技」", "澜舟科技" in [n.name for n in fts.nodes],
                   [n.name for n in fts.nodes])
        demo.check("向量检索命中「周岚」（首席执行官）", "周岚" in [n.name for n in semantic.nodes],
                   [n.name for n in semantic.nodes])

    # 7) 备份 / 校验 / 恢复
    demo.step("备份 / 校验 / 恢复（scripts/backup_local_graph.py）")
    out_dir = os.path.join(work_dir, "backups")
    backup_result = backup.backup_database(db_path, out_dir, keep=3)
    demo.check("备份生成 manifest 且 integrity_check=ok",
               backup_result["integrity_check"] == "ok"
               and os.path.isfile(backup_result["manifest_path"]), backup_result.get("counts"))
    verified = backup.verify_backup(backup_result["backup_path"])
    demo.check("verify 通过且与 manifest 一致",
               verified["ok"] is True and verified.get("manifest_match") is True, verified.get("counts"))
    manifest_path = Path(backup_result["manifest_path"])
    original_manifest = manifest_path.read_text(encoding="utf-8")
    manifest = json.loads(original_manifest)
    manifest["sha256"] = "0" * 64
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    tampered = backup.verify_backup(backup_result["backup_path"])
    demo.check("篡改 manifest 后 verify 拒绝", tampered["ok"] is False
               and tampered.get("manifest_mismatch") == ["sha256"], tampered.get("manifest_mismatch"))
    manifest_path.write_text(original_manifest, encoding="utf-8")  # 复原，继续演示恢复
    restored = backup.restore_backup(backup_result["backup_path"],
                                     os.path.join(work_dir, "restored.sqlite3"), assume_yes=True)
    demo.check("恢复后行数一致", restored["counts"]["nodes"] == backup_result["counts"]["nodes"]
               and restored["counts"]["edges"] == backup_result["counts"]["edges"],
               restored.get("counts"))

    elapsed = round(time.time() - started, 1)
    summary = demo.summary({
        "mode": "offline",
        "work_dir": work_dir,
        "graph_id": graph_id,
        "nodes": len(nodes),
        "edges": len(edges),
        "elapsed_seconds": elapsed,
    })
    demo.lines += ["", f"耗时 {elapsed}s；检查 {summary['checks']['passed']} 通过 / "
                       f"{len(summary['checks']['failed'])} 失败", ""]
    transcript_path = args.transcript or os.path.join(work_dir, "transcript.md")
    Path(transcript_path).parent.mkdir(parents=True, exist_ok=True)
    Path(transcript_path).write_text("\n".join(demo.lines), encoding="utf-8")
    summary["transcript"] = transcript_path
    print("\n" + json.dumps(summary, ensure_ascii=False, indent=2), flush=True)

    if graph_id:
        ProjectManager.delete_project(project.project_id)
    graph_store_module.reset_local_stores()
    store.close()
    if args.clean_work_dir:
        shutil.rmtree(work_dir, ignore_errors=True)
    return 0 if not summary["checks"]["failed"] else 1


def run_live(args: argparse.Namespace) -> int:
    """真实网关演示：调用既有验收脚本（P5 30 项 / P7 完整模拟 23 项）。"""

    commands = [(
        "图谱验收（真实网关，validate_local_graph_backend.py）",
        [sys.executable, str(SCRIPTS_DIR / "validate_local_graph_backend.py")],
    )]
    if args.with_simulation:
        commands.append((
            "完整模拟验收（真实网关，validate_local_simulation_e2e.py）",
            [sys.executable, str(SCRIPTS_DIR / "validate_local_simulation_e2e.py"),
             "--max-rounds", str(args.max_rounds), "--platform", "parallel"],
        ))
    demo = Demo()
    demo.lines.append("模式：真实网关（需 .env 中配置 LLM / EMBEDDING / RERANK）")
    started = time.time()
    for label, command in commands:
        demo.step(label)
        print(f"$ {' '.join(command)}", flush=True)
        result = subprocess.run(command, cwd=str(BACKEND_DIR), text=True,
                                capture_output=True, timeout=args.timeout or 900)
        tail = (result.stdout or "").strip().splitlines()[-25:]
        for line in tail:
            print("  " + line, flush=True)
        demo.lines += ["```", *tail, "```"]
        demo.check(f"{label} 退出码 0", result.returncode == 0,
                   (result.stderr or result.stdout or "")[-200:])
    elapsed = round(time.time() - started, 1)
    summary = demo.summary({"mode": "live", "elapsed_seconds": elapsed})
    transcript_path = args.transcript or os.path.join(
        tempfile.mkdtemp(prefix="mirofish-demo-live-"), "transcript.md")
    Path(transcript_path).parent.mkdir(parents=True, exist_ok=True)
    Path(transcript_path).write_text("\n".join(demo.lines), encoding="utf-8")
    summary["transcript"] = transcript_path
    print("\n" + json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    return 0 if not summary["checks"]["failed"] else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="MiroFish 本地图谱后端 · 对外方案演示")
    parser.add_argument("--live", action="store_true", help="走真实网关（调用验收脚本）")
    parser.add_argument("--with-simulation", action="store_true",
                        help="--live 时同时跑完整模拟验收（约 3–4 分钟）")
    parser.add_argument("--max-rounds", type=int, default=1)
    parser.add_argument("--work-dir", default=None, help="离线演示工作目录（默认 mkdtemp）")
    parser.add_argument("--transcript", default=None, help="演示记录输出路径")
    parser.add_argument("--clean-work-dir", action="store_true", help="结束后删除工作目录")
    parser.add_argument("--timeout", type=int, default=0)
    args = parser.parse_args(argv)
    return run_live(args) if args.live else run_offline(args)


if __name__ == "__main__":
    raise SystemExit(main())
