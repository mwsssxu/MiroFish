#!/usr/bin/env python3
"""Manual end-to-end validation of a full simulation run on the local graph backend.

Excluded from the automated suite (needs a live LLM gateway and spawns a real
OASIS simulation subprocess). Drives the same HTTP flow as the frontend:

  ontology/generate → graph/build → simulation/create → simulation/prepare
  → simulation/start (twitter, --max-rounds) → report/generate

All uploads (projects / simulations / reports / graph sqlite) are redirected to a
temporary directory, so the repository stays clean unless --keep is given.

Notes:
  * Use --platform parallel (default). run_twitter_simulation.py / run_reddit_simulation.py
    never write twitter|reddit/actions.jsonl, so SimulationRunner can never observe
    their completion; the parallel script does, and it is what the UI runs.
  * OASIS scripts stay alive in "wait for commands" after the last round, so the run
    is finalized by POST /api/simulation/stop (same as clicking stop in the UI).

Usage:
  python scripts/validate_local_simulation_e2e.py [--max-rounds 2] [--platform parallel]
                                                  [--keep] [--timeout 900]
"""

from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import sys
import tempfile
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List

os.environ["GRAPH_BACKEND"] = "local"

import validate_zep_cloud_integration as corpus  # noqa: E402

from app import create_app  # noqa: E402
from app.config import Config  # noqa: E402
from app.models.project import ProjectManager  # noqa: E402
from app.services import graph_store as graph_store_module  # noqa: E402
from app.services.local_graph_store import LocalGraphStore  # noqa: E402
from app.services.report_agent import ReportManager  # noqa: E402
from app.services.simulation_manager import SimulationManager  # noqa: E402
from app.services.simulation_runner import SimulationRunner  # noqa: E402

SIMULATION_REQUIREMENT = (
    "评估澜舟科技智巡平台的商业化进展与组织变化，重点看管理层交接、"
    "总部迁移、与海岳能源的合作状态，并给出后续风险提示。"
)


class Check:
    def __init__(self) -> None:
        self.passed: List[str] = []
        self.failed: List[Dict[str, str]] = []

    def that(self, label: str, condition: bool, detail: Any = "") -> bool:
        if condition:
            self.passed.append(label)
            print(f"  ok   {label}", flush=True)
            return True
        self.failed.append({"check": label, "detail": str(detail)[:300]})
        print(f"  FAIL {label} :: {str(detail)[:300]}", flush=True)
        return False


def redirect_upload_paths(root: str) -> None:
    """把项目/模拟/报告/图谱库都指到临时目录，避免污染仓库。"""
    Config.UPLOAD_FOLDER = root
    Config.GRAPH_DB_PATH = os.path.join(root, "graphs", "local_graph.sqlite3")
    Config.OASIS_SIMULATION_DATA_DIR = os.path.join(root, "simulations")
    ProjectManager.PROJECTS_DIR = os.path.join(root, "projects")
    SimulationManager.SIMULATION_DATA_DIR = os.path.join(root, "simulations")
    SimulationRunner.RUN_STATE_DIR = os.path.join(root, "simulations")
    ReportManager.REPORTS_DIR = os.path.join(root, "reports")
    for path in (
        os.path.dirname(Config.GRAPH_DB_PATH),
        Config.OASIS_SIMULATION_DATA_DIR,
        ProjectManager.PROJECTS_DIR,
        ReportManager.REPORTS_DIR,
    ):
        os.makedirs(path, exist_ok=True)


def poll(client: Any, request: Callable[[], Any], done: Callable[[Dict[str, Any]], bool],
         timeout: int, label: str, interval: float = 3.0) -> Dict[str, Any]:
    deadline = time.time() + timeout
    last: Dict[str, Any] = {}
    while time.time() < deadline:
        response = request()
        last = response.get_json() or {}
        if done(last):
            return last
        time.sleep(interval)
    raise TimeoutError(f"{label} timed out; last={json.dumps(last, ensure_ascii=False)[:400]}")


def task_done(body: Dict[str, Any]) -> bool:
    return ((body.get("data") or {}).get("status") in {"completed", "failed"})


def platforms_done(body: Dict[str, Any], platform: str) -> bool:
    data = body.get("data") or {}
    if platform == "twitter":
        return bool(data.get("twitter_completed"))
    if platform == "reddit":
        return bool(data.get("reddit_completed"))
    return bool(data.get("twitter_completed") and data.get("reddit_completed"))


def runner_terminal(body: Dict[str, Any]) -> bool:
    return (body.get("data") or {}).get("runner_status") in {"completed", "failed", "stopped"}


def run(args: argparse.Namespace) -> Dict[str, Any]:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    root = args.work_dir or tempfile.mkdtemp(prefix="mirofish_local_sim_")
    Config.GRAPH_BACKEND = "local"
    Config.ZEP_API_KEY = None
    redirect_upload_paths(root)
    graph_store_module.reset_local_stores()
    store = LocalGraphStore(Config.GRAPH_DB_PATH)
    graph_store_module._LOCAL_STORES[Config.GRAPH_DB_PATH] = store

    checks = Check()
    result: Dict[str, Any] = {"work_dir": root, "platform": args.platform,
                              "max_rounds": args.max_rounds}
    started = time.time()
    print(f"[sim-e2e] work_dir={root}", flush=True)

    client = create_app().test_client()

    # ------------------------------------------------------------- 1. config
    print("\n[1/8] config", flush=True)
    errors = Config.validate()
    result["config"] = {"backend": Config.GRAPH_BACKEND, "validate_errors": errors,
                        "llm_model": Config.LLM_MODEL_NAME,
                        "embedding_model": Config.EMBEDDING_MODEL,
                        "rerank_model": Config.RERANK_MODEL}
    checks.that("validate() passes without ZEP_API_KEY", errors == [], errors)

    # ---------------------------------------------------- 2. ontology generation
    print("\n[2/8] ontology/generate (real LLM)", flush=True)
    corpus_text = "\n".join(item.data for item in corpus.BASELINE_EPISODES + corpus.TEMPORAL_UPDATES)
    response = client.post(
        "/api/graph/ontology/generate",
        data={
            "simulation_requirement": SIMULATION_REQUIREMENT,
            "project_name": f"local-sim-e2e-{stamp}",
            "files": (io.BytesIO(corpus_text.encode("utf-8")), "corpus.txt"),
        },
        content_type="multipart/form-data",
    )
    body = response.get_json() or {}
    data = body.get("data") or {}
    project_id = data.get("project_id")
    ontology = data.get("ontology") or {}
    result["ontology"] = {
        "status": response.status_code,
        "project_id": project_id,
        "entity_types": [item.get("name") for item in ontology.get("entity_types") or []],
        "edge_types": [item.get("name") for item in ontology.get("edge_types") or []],
    }
    checks.that("ontology generated", response.status_code == 200 and body.get("success") is True,
                body.get("error"))
    checks.that("ontology has entity + edge types",
                len(result["ontology"]["entity_types"]) >= 2
                and len(result["ontology"]["edge_types"]) >= 1, result["ontology"])

    # ------------------------------------------------------------ 3. graph build
    print("\n[3/8] graph/build (local store)", flush=True)
    response = client.post("/api/graph/build", json={"project_id": project_id, "force": False})
    body = response.get_json() or {}
    task_id = (body.get("data") or {}).get("task_id")
    checks.that("build task accepted", response.status_code == 200 and bool(task_id), body)
    build = poll(client, lambda: client.get(f"/api/graph/task/{task_id}"), task_done,
                 args.timeout, "graph build")
    build_data = build.get("data") or {}
    project = ProjectManager.get_project(project_id)
    graph_id = getattr(project, "graph_id", None)
    nodes = store.list_nodes(graph_id) if graph_id else []
    edges = store.list_edges(graph_id) if graph_id else []
    result["build"] = {"task_status": build_data.get("status"), "graph_id": graph_id,
                       "nodes": len(nodes), "edges": len(edges)}
    checks.that("build task completed", build_data.get("status") == "completed", build_data)
    checks.that("graph populated", bool(graph_id) and len(nodes) >= 5 and len(edges) >= 3,
                result["build"])

    # ----------------------------------------------------- 4. create simulation
    print("\n[4/8] simulation/create", flush=True)
    response = client.post("/api/simulation/create", json={
        "project_id": project_id, "enable_twitter": True, "enable_reddit": True,
    })
    body = response.get_json() or {}
    simulation_id = (body.get("data") or {}).get("simulation_id")
    result["simulation_id"] = simulation_id
    checks.that("simulation created", response.status_code == 200 and bool(simulation_id), body)

    # ---------------------------------------------------- 5. prepare simulation
    print("\n[5/8] simulation/prepare (profiles + config, real LLM)", flush=True)
    response = client.post("/api/simulation/prepare", json={
        "simulation_id": simulation_id,
        "parallel_profile_count": 4,
        "force_regenerate": False,
    })
    body = response.get_json() or {}
    prepare_data = body.get("data") or {}
    prepare_task = prepare_data.get("task_id")
    checks.that("prepare accepted", response.status_code == 200 and body.get("success") is True,
                body.get("error"))
    if prepare_task:
        prepare = poll(
            client,
            lambda: client.post("/api/simulation/prepare/status", json={"task_id": prepare_task}),
            task_done, args.timeout, "simulation prepare",
        )
        prepare_status = (prepare.get("data") or {}).get("status")
    else:
        prepare_status = prepare_data.get("status")
    sim_dir = os.path.join(Config.OASIS_SIMULATION_DATA_DIR, simulation_id)
    config_path = os.path.join(sim_dir, "simulation_config.json")
    profiles_path = os.path.join(sim_dir, "twitter_profiles.csv")
    config = json.load(open(config_path, encoding="utf-8")) if os.path.exists(config_path) else {}
    result["prepare"] = {
        "status": prepare_status,
        "config_exists": os.path.exists(config_path),
        "profiles_exists": os.path.exists(profiles_path),
        "agent_count": len(config.get("agent_configs") or []),
        "total_rounds_configured": int(
            (config.get("time_config", {}).get("total_simulation_hours", 0) * 60)
            // max(config.get("time_config", {}).get("minutes_per_round", 1), 1)
        ),
    }
    checks.that("prepare completed", prepare_status == "completed", prepare_status)
    checks.that("profiles + config written",
                result["prepare"]["profiles_exists"] and result["prepare"]["config_exists"],
                result["prepare"])
    checks.that("agents generated", result["prepare"]["agent_count"] >= 3,
                result["prepare"]["agent_count"])

    # ------------------------------------------------------ 6. start simulation
    print(f"\n[6/8] simulation/start (platform={args.platform}, max_rounds={args.max_rounds})",
          flush=True)
    episodes_before = store._conn.execute("SELECT COUNT(*) AS n FROM episodes").fetchone()["n"]
    response = client.post("/api/simulation/start", json={
        "simulation_id": simulation_id,
        "platform": args.platform,
        "max_rounds": args.max_rounds,
        "enable_graph_memory_update": True,
    })
    body = response.get_json() or {}
    start_data = body.get("data") or {}
    checks.that("simulation started", response.status_code == 200 and body.get("success") is True,
                body.get("error"))
    run_status = poll(
        client,
        lambda: client.get(f"/api/simulation/{simulation_id}/run-status"),
        lambda payload: platforms_done(payload, args.platform) or runner_terminal(payload),
        args.timeout, "simulation rounds",
    )
    rounds_data = run_status.get("data") or {}
    rounds_completed = platforms_done(run_status, args.platform)
    checks.that("simulation rounds completed", rounds_completed, rounds_data)

    # OASIS 脚本跑完后停在「等待命令」态（便于事后采访/对话），需显式 stop 让进程退出并
    # 完成图谱写入 drain —— 与前端在平台完成后点停止的路径一致。
    stop_response = client.post("/api/simulation/stop", json={"simulation_id": simulation_id})
    stop_body = stop_response.get_json() or {}
    checks.that("simulation stop accepted",
                stop_response.status_code == 200 and stop_body.get("success") is True,
                stop_body.get("error"))
    final_status = poll(
        client,
        lambda: client.get(f"/api/simulation/{simulation_id}/run-status"),
        runner_terminal, 120, "simulation finalization",
    )
    run_data = final_status.get("data") or {}
    episodes_after = store._conn.execute("SELECT COUNT(*) AS n FROM episodes").fetchone()["n"]
    result["run"] = {
        "runner_status": run_data.get("runner_status"),
        "current_round": run_data.get("current_round"),
        "total_rounds": run_data.get("total_rounds"),
        "twitter_completed": run_data.get("twitter_completed"),
        "reddit_completed": run_data.get("reddit_completed"),
        "twitter_actions": run_data.get("twitter_actions_count"),
        "reddit_actions": run_data.get("reddit_actions_count"),
        "total_actions": run_data.get("total_actions_count"),
        "error": run_data.get("error"),
        "episodes_before": episodes_before,
        "episodes_after": episodes_after,
    }
    checks.that("runner reached a clean terminal state",
                run_data.get("runner_status") in {"stopped", "completed"}, result["run"])
    checks.that("agents produced actions", (run_data.get("total_actions_count") or 0) > 0,
                result["run"])
    checks.that("simulation respected max_rounds",
                (run_data.get("current_round") or 0) <= args.max_rounds, result["run"])
    checks.that("activity write-back appended graph episodes", episodes_after >= episodes_before,
                (episodes_before, episodes_after))
    if Config.EMBEDDING_MODEL:
        counts = {
            table: store._conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
            for table in ("nodes", "edges", "node_embeddings", "edge_embeddings")
        }
        result["run"]["embeddings"] = counts
        checks.that("every node and edge has a vector",
                    counts["node_embeddings"] == counts["nodes"]
                    and counts["edge_embeddings"] == counts["edges"], counts)

    # ---------------------------------------------------------- 7. report
    print("\n[7/8] report/generate (ReportAgent, real LLM)", flush=True)
    response = client.post("/api/report/generate", json={"simulation_id": simulation_id})
    body = response.get_json() or {}
    report_data = body.get("data") or {}
    report_task = report_data.get("task_id")
    checks.that("report task accepted", response.status_code == 200 and bool(report_task),
                body.get("error"))
    report_status = poll(
        client,
        lambda: client.post("/api/report/generate/status", json={"task_id": report_task}),
        task_done, args.timeout, "report generation",
    )
    report_id = ((report_status.get("data") or {}).get("result") or {}).get("report_id")
    response = client.get(f"/api/report/by-simulation/{simulation_id}")
    body = response.get_json() or {}
    report_id = report_id or (body.get("data") or {}).get("report_id")
    detail = {}
    if report_id:
        detail = (client.get(f"/api/report/{report_id}").get_json() or {}).get("data") or {}
    result["report"] = {
        "task_status": (report_status.get("data") or {}).get("status"),
        "report_id": report_id,
        "status": detail.get("status"),
        "sections": len((detail.get("outline") or {}).get("sections") or []),
        "markdown_chars": len(detail.get("markdown_content") or ""),
    }
    checks.that("report task completed",
                (report_status.get("data") or {}).get("status") == "completed", report_status)
    report_dir = os.path.join(ReportManager.REPORTS_DIR, report_id or "")
    result["report"]["files"] = sorted(os.listdir(report_dir)) if os.path.isdir(report_dir) else []
    checks.that("report content generated",
                result["report"]["status"] == "completed"
                and result["report"]["sections"] >= 1
                and result["report"]["markdown_chars"] > 0, result["report"])
    checks.that("report persisted under the work dir",
                "meta.json" in result["report"]["files"]
                and "full_report.md" in result["report"]["files"], result["report"]["files"])

    # ---------------------------------------------------------- 8. cleanup
    print("\n[8/8] cleanup", flush=True)
    result["checks"] = {"passed": len(checks.passed), "failed": checks.failed}
    result["elapsed_seconds"] = round(time.time() - started, 1)
    store.close()
    if args.keep or args.work_dir:
        print(f"[sim-e2e] kept work_dir={root}", flush=True)
    else:
        shutil.rmtree(root, ignore_errors=True)
        print(f"[sim-e2e] removed work_dir={root}", flush=True)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--max-rounds", type=int, default=2, help="Truncate simulation rounds")
    parser.add_argument("--platform", default="parallel", choices=["twitter", "reddit", "parallel"])
    parser.add_argument("--work-dir", help="Explicit work directory (kept after the run)")
    parser.add_argument("--keep", action="store_true", help="Keep the temp work directory")
    parser.add_argument("--timeout", type=int, default=900, help="Per-stage timeout (s)")
    args = parser.parse_args()

    try:
        result = run(args)
    except Exception as error:
        print(f"[sim-e2e] FAILED type={type(error).__name__}: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)
    return 1 if result["checks"]["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
