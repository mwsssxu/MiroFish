#!/usr/bin/env python3
"""Manual end-to-end validation of the local graph backend (SQLite + FTS5 + vectors).

Excluded from the automated suite: it needs a live LLM/embedding/rerank gateway.
Reuses the Zep validation corpus (ontology + baseline/temporal episodes + updater
activities) so both backends are judged against the same input.

Phases:
  config → graph build (batch) → entity reader → tools → memory updater write-back
  → temporal updates → Flask API smoke → report tools → (--with-report) ReportAgent

Usage:
  python scripts/validate_local_graph_backend.py [--with-report] [--keep-graph]
                                                 [--db-path PATH] [--timeout SEC]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["GRAPH_BACKEND"] = "local"

import validate_zep_cloud_integration as corpus  # noqa: E402

from app import create_app  # noqa: E402
from app.config import Config  # noqa: E402
from app.services import graph_store as graph_store_module  # noqa: E402
from app.services.graph_builder import GraphBuilderService  # noqa: E402
from app.services.local_graph_store import LocalGraphStore  # noqa: E402
from app.services.report_agent import ReportAgent, ReportManager, ReportStatus  # noqa: E402
from app.services.zep_entity_reader import ZepEntityReader  # noqa: E402
from app.services.zep_graph_memory_updater import ZepGraphMemoryUpdater  # noqa: E402
from app.services.zep_tools import ZepToolsService  # noqa: E402

SIMULATION_REQUIREMENT = (
    "评估澜舟科技智巡平台的商业化进展与组织变化，重点看管理层交接、"
    "总部迁移、与海岳能源的合作状态，并给出后续风险提示。"
)


class Check:
    """收集断言，避免首个失败就中断整个验收。"""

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


def _settle(store: LocalGraphStore, timeout: int) -> None:
    if not store.wait_idle(timeout=timeout):
        raise TimeoutError("local graph worker did not drain")


def _search_facts(tools: ZepToolsService, graph_id: str, query: str, limit: int = 10) -> List[str]:
    return list(tools.search_graph(graph_id, query, limit=limit).facts)


def run(args: argparse.Namespace) -> Dict[str, Any]:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    db_path = args.db_path or os.path.join(
        Config.UPLOAD_FOLDER, "graphs", f"local_e2e_{stamp}.sqlite3"
    )
    Config.GRAPH_BACKEND = "local"
    Config.GRAPH_DB_PATH = db_path
    graph_store_module.reset_local_stores()
    store = LocalGraphStore(db_path)
    graph_store_module._LOCAL_STORES[db_path] = store

    graph_id = args.graph_id or f"mirofish_local_e2e_{stamp}"
    simulation_id = f"sim_local_e2e_{stamp}"
    checks = Check()
    result: Dict[str, Any] = {
        "graph_id": graph_id,
        "db_path": db_path,
        "backend": Config.GRAPH_BACKEND,
        "kept": args.keep_graph,
    }
    started = time.time()

    print(f"[local-e2e] graph_id={graph_id} db={db_path}", flush=True)

    # ---------------------------------------------------------------- 1. config
    print("\n[1/9] config", flush=True)
    errors = Config.validate()
    result["config"] = {
        "graph_backend": Config.GRAPH_BACKEND,
        "llm_model": Config.LLM_MODEL_NAME,
        "embedding_model": Config.EMBEDDING_MODEL,
        "rerank_model": Config.RERANK_MODEL,
        "validate_errors": errors,
    }
    checks.that("Config.validate() passes without ZEP_API_KEY", errors == [], errors)
    checks.that("graph store is the local SQLite implementation", isinstance(store, LocalGraphStore))

    # ------------------------------------------------------------- 2. graph build
    print("\n[2/9] graph build (batch ingest)", flush=True)
    builder = GraphBuilderService()
    builder.create_graph("MiroFish Local Backend E2E", graph_id=graph_id)
    builder.set_ontology(graph_id, corpus.ONTOLOGY)
    chunks = [item.data for item in corpus.BASELINE_EPISODES]
    submission = builder.add_text_batches(graph_id, chunks, batch_size=5)
    episode_uuids = builder._wait_for_batch(submission, timeout=args.timeout)
    _settle(store, args.timeout)
    batch = store.get_batch(batch_id=submission.batch_id)
    nodes = store.list_nodes(graph_id)
    edges = store.list_edges(graph_id)
    result["build"] = {
        "batch_status": batch.status,
        "progress_percent": batch.progress.percent_complete,
        "items": submission.item_count,
        "episode_uuids": len(episode_uuids),
        "node_count": len(nodes),
        "edge_count": len(edges),
        "custom_labels": sorted({label for node in nodes for label in node.labels
                                 if label not in ("Entity", "Node")}),
        "edge_names": sorted({edge.name for edge in edges}),
    }
    checks.that("batch succeeded", batch.status == "succeeded", batch.status)
    checks.that("all baseline episodes returned", len(episode_uuids) == len(chunks),
                len(episode_uuids))
    checks.that("nodes extracted", len(nodes) >= 8, len(nodes))
    checks.that("edges extracted", len(edges) >= 5, len(edges))
    checks.that("ontology types honoured",
                {"Company", "Person", "Product"}.issubset(set(result["build"]["custom_labels"])),
                result["build"]["custom_labels"])

    # ------------------------------------------------------------ 3. entity reader
    print("\n[3/9] entity reader", flush=True)
    reader = ZepEntityReader()
    entity_types = [item["name"] for item in corpus.ONTOLOGY["entity_types"]]
    filtered = reader.filter_defined_entities(graph_id, defined_entity_types=entity_types)
    names = sorted(entity.name for entity in filtered.entities)
    lanzhou = next((entity for entity in filtered.entities if entity.name == "澜舟科技"), None)
    context = reader.get_entity_with_context(graph_id, lanzhou.uuid) if lanzhou else None
    result["entities"] = {
        "count": len(names),
        "names": names,
        "context_edges": [edge["edge_name"] for edge in (context.related_edges if context else [])],
    }
    checks.that("defined entities filtered", len(names) >= 6, names)
    checks.that("核心实体齐全", {"澜舟科技", "周岚", "智巡平台"}.issubset(set(names)), names)
    checks.that("entity context has incoming and outgoing edges",
                bool(context) and {edge["direction"] for edge in context.related_edges}
                >= {"incoming", "outgoing"},
                result["entities"]["context_edges"])

    # ------------------------------------------------------------------ 4. tools
    print("\n[4/9] tools (search / statistics / node detail)", flush=True)
    tools = ZepToolsService()
    ceo_facts = _search_facts(tools, graph_id, "周岚 首席执行官 澜舟科技")
    product_facts = _search_facts(tools, graph_id, "智巡平台 风机叶片异常")
    stats = tools.get_graph_statistics(graph_id)
    zhou = next((node for node in nodes if node.name == "周岚"), None)
    detail = tools.get_node_detail(zhou.uuid_) if zhou else None
    node_edges = tools.get_node_edges(graph_id, zhou.uuid_) if zhou else []
    persons = tools.get_entities_by_type(graph_id, "Person")
    result["tools"] = {
        "ceo_facts": ceo_facts[:3],
        "product_facts": product_facts[:3],
        "statistics": {"nodes": stats["total_nodes"], "edges": stats["total_edges"],
                       "entity_types": stats["entity_types"]},
        "person_count": len(persons),
    }
    checks.that("search finds CEO fact", any("周岚" in fact and ("首席" in fact or "CEO" in fact)
                                             for fact in ceo_facts), ceo_facts[:3])
    checks.that("search finds product fact", any("智巡平台" in fact for fact in product_facts),
                product_facts[:3])
    checks.that("statistics match stored graph",
                (stats["total_nodes"], stats["total_edges"]) == (len(nodes), len(edges)),
                stats)
    checks.that("node detail and node edges work",
                bool(detail) and detail.name == "周岚" and len(node_edges) >= 1,
                len(node_edges))
    checks.that("entities by type works", len(persons) >= 2, len(persons))

    # ------------------------------------------------------- 5. memory updater
    print("\n[5/9] memory updater write-back", flush=True)
    updater = ZepGraphMemoryUpdater(graph_id, simulation_id=simulation_id)
    activities = list(corpus._activities())
    processed = updater._send_batch_activities(activities, "twitter")
    pending = list(updater._pending_episode_uuids)
    _settle(store, args.timeout)
    episodes_processed = [store.get_episode(episode_uuid).processed for episode_uuid in pending]
    activity_facts = _search_facts(tools, graph_id, "海城市 新总部 智巡平台")
    result["updater"] = {
        "activities": len(activities),
        "processed": processed,
        "episodes": len(pending),
        "all_processed": all(episodes_processed),
        "facts": activity_facts[:3],
    }
    checks.that("updater wrote episodes", processed == len(activities) and len(pending) >= 1,
                (processed, len(pending)))
    checks.that("updater episodes processed", all(episodes_processed), episodes_processed)
    checks.that("activity facts searchable", bool(activity_facts), activity_facts[:3])

    # ------------------------------------------------------- 6. temporal updates
    print("\n[6/9] temporal updates (leadership / HQ / partnership change)", flush=True)
    for item in corpus.TEMPORAL_UPDATES:
        store.add_episode(
            graph_id=graph_id,
            data=item.data,
            created_at=item.created_at,
            source_description=f"temporal:{item.phase}",
            metadata={"phase": item.phase},
            data_type=item.data_type,
        )
    _settle(store, args.timeout)
    successor = _search_facts(tools, graph_id, "陈屿 首席执行官 接任")
    headquarters = _search_facts(tools, graph_id, "海城 总部 迁移")
    entities_after = sorted(
        entity.name for entity in reader.filter_defined_entities(
            graph_id, defined_entity_types=entity_types, enrich_with_edges=False).entities
    )
    result["temporal"] = {
        "successor_facts": successor[:3],
        "headquarters_facts": headquarters[:3],
        "entity_count_after": len(entities_after),
    }
    checks.that("successor fact searchable", any("陈屿" in fact for fact in successor),
                successor[:3])
    checks.that("headquarters fact searchable", any("海城" in fact for fact in headquarters),
                headquarters[:3])
    checks.that("new entities appear after updates", len(entities_after) >= len(names),
                (len(names), len(entities_after)))

    # ---------------------------------------------------------------- 7. api smoke
    print("\n[7/9] Flask API smoke (no ZEP_API_KEY)", flush=True)
    client = create_app().test_client()
    api: Dict[str, Any] = {}
    response = client.get(f"/api/graph/data/{graph_id}")
    body = response.get_json() or {}
    api["graph_data"] = {"status": response.status_code, "success": body.get("success"),
                         "nodes": len((body.get("data") or {}).get("nodes") or [])}
    response = client.get(f"/api/simulation/entities/{graph_id}?enrich=false")
    body = response.get_json() or {}
    api["entities"] = {"status": response.status_code, "success": body.get("success"),
                       "count": len((body.get("data") or {}).get("entities") or [])}
    response = client.get(f"/api/simulation/entities/{graph_id}/by-type/Person")
    body = response.get_json() or {}
    api["entities_by_type"] = {"status": response.status_code, "success": body.get("success")}
    response = client.post("/api/report/tools/search",
                           json={"graph_id": graph_id, "query": "澜舟科技", "limit": 5})
    body = response.get_json() or {}
    api["tool_search"] = {"status": response.status_code, "success": body.get("success"),
                          "facts": len((body.get("data") or {}).get("facts") or [])}
    response = client.post("/api/report/tools/statistics", json={"graph_id": graph_id})
    body = response.get_json() or {}
    api["tool_statistics"] = {"status": response.status_code, "success": body.get("success")}
    result["api"] = api
    for name, payload in api.items():
        checks.that(f"API {name} returns 200 success",
                    payload["status"] == 200 and payload["success"] is True, payload)

    # -------------------------------------------------------- 8. report tools
    print("\n[8/9] report tools (insight_forge / panorama_search / quick_search)", flush=True)
    insight = tools.insight_forge(graph_id, "智巡平台商业化进展与风险", SIMULATION_REQUIREMENT,
                                  max_sub_queries=3)
    panorama = tools.panorama_search(graph_id, "澜舟科技 周岚 陈屿", limit=20)
    quick = tools.quick_search(graph_id, "海岳能源 合作 协议")
    result["report_tools"] = {
        "insight_total_facts": insight.total_facts,
        "insight_semantic_facts": len(insight.semantic_facts),
        "insight_relationship_chains": len(insight.relationship_chains),
        "panorama_edges": len(panorama.all_edges),
        "quick_facts": len(quick.facts),
    }
    checks.that("insight_forge returns facts", insight.total_facts >= 1, insight.total_facts)
    checks.that("panorama_search returns edges", len(panorama.all_edges) >= 1,
                len(panorama.all_edges))
    checks.that("quick_search returns facts", len(quick.facts) >= 1, len(quick.facts))

    # --------------------------------------------------------------- 9. report
    report_id = f"report_local_e2e_{stamp}"
    if args.with_report:
        print("\n[9/9] ReportAgent end-to-end report", flush=True)
        agent = ReportAgent(graph_id=graph_id, simulation_id=simulation_id,
                            simulation_requirement=SIMULATION_REQUIREMENT)
        report = agent.generate_report(report_id=report_id)
        result["report"] = {
            "report_id": report_id,
            "status": report.status.value,
            "sections": len(report.outline.sections) if report.outline else 0,
            "markdown_chars": len(report.markdown_content or ""),
        }
        checks.that("report completed", report.status == ReportStatus.COMPLETED,
                    report.status.value)
        checks.that("report has sections and content",
                    result["report"]["sections"] >= 1 and result["report"]["markdown_chars"] > 0,
                    result["report"])
        if not args.keep_graph:
            ReportManager.delete_report(report_id)
    else:
        print("\n[9/9] ReportAgent skipped (pass --with-report to generate one)", flush=True)
        result["report"] = {"skipped": True}

    # ---------------------------------------------------------------- cleanup
    if not args.keep_graph:
        store.delete_graph(graph_id)
        checks.that("graph deleted", store.list_nodes(graph_id) == []
                    and store.list_edges(graph_id) == [])
        if args.db_path is None:  # 脚本自建的临时库：连文件一起清掉
            store.close()
            for suffix in ("", "-wal", "-shm"):
                try:
                    os.remove(db_path + suffix)
                except FileNotFoundError:
                    pass
    else:
        print(f"[local-e2e] graph kept: {graph_id}", flush=True)

    result["checks"] = {"passed": len(checks.passed), "failed": checks.failed}
    result["elapsed_seconds"] = round(time.time() - started, 1)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--graph-id", help="Explicit graph id (default: timestamped)")
    parser.add_argument("--db-path", help="SQLite path (default: uploads/graphs/local_e2e_<ts>.sqlite3)")
    parser.add_argument("--keep-graph", action="store_true", help="Keep graph and report")
    parser.add_argument("--with-report", action="store_true", help="Also run ReportAgent")
    parser.add_argument("--timeout", type=int, default=600, help="Per-stage wait timeout (s)")
    args = parser.parse_args()

    try:
        result = run(args)
    except Exception as error:
        print(f"[local-e2e] FAILED type={type(error).__name__}: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)
    return 1 if result["checks"]["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
