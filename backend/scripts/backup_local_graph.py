#!/usr/bin/env python3
"""本地图谱库（SQLite）的在线备份 / 校验 / 恢复 —— 对外部署运维脚本。

用法：
  python scripts/backup_local_graph.py backup  [--db PATH] [--out DIR] [--keep 7]
  python scripts/backup_local_graph.py verify  <backup.sqlite3>
  python scripts/backup_local_graph.py restore <backup.sqlite3> [--db PATH] --yes

备份用 sqlite3 在线备份 API（WAL 模式下也安全），同时写 `<backup>.manifest.json`
（sha256、大小、各表行数、integrity_check、创建时间）。恢复前会先把当前库备份成
`<db>.pre-restore-<ts>.sqlite3`。退出码 0 成功 / 1 失败；stdout 输出 JSON 摘要。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

BACKEND_DIR = Path(__file__).resolve().parents[1]
DEFAULT_DB = os.environ.get("GRAPH_DB_PATH") or str(
    BACKEND_DIR / "uploads" / "graphs" / "local_graph.sqlite3"
)
DEFAULT_OUT = os.environ.get("GRAPH_BACKUP_DIR") or str(BACKEND_DIR / "uploads" / "backups")
COUNT_TABLES = (
    "graphs", "nodes", "edges", "episodes", "batches", "batch_items",
    "node_embeddings", "edge_embeddings",
)
BACKUP_PREFIX = "local_graph-"


def _now_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")


def _sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _counts(path: str) -> Dict[str, int]:
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        existing = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        return {
            table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in COUNT_TABLES
            if table in existing
        }
    finally:
        connection.close()


def _integrity(path: str) -> str:
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return connection.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        connection.close()


def rotate_backups(out_dir: str, keep: int) -> List[str]:
    """只保留最新 keep 份备份（按文件名时间戳排序），返回被删除的文件名。"""

    if keep <= 0:
        return []
    backups = sorted(
        name for name in os.listdir(out_dir)
        if name.startswith(BACKUP_PREFIX) and name.endswith(".sqlite3")
    )
    removed: List[str] = []
    for name in backups[:-keep]:
        path = os.path.join(out_dir, name)
        for target in (path, path + ".manifest.json"):
            if os.path.exists(target):
                os.remove(target)
        removed.append(name)
    return removed


def backup_database(db_path: str = DEFAULT_DB, out_dir: str = DEFAULT_OUT,
                    keep: int = 7) -> Dict[str, Any]:
    """在线备份 + 写 manifest + 轮转；返回摘要（含备份路径）。"""

    if not os.path.isfile(db_path):
        raise FileNotFoundError(f"图谱库不存在: {db_path}")
    os.makedirs(out_dir, exist_ok=True)
    backup_path = os.path.join(out_dir, f"{BACKUP_PREFIX}{_now_stamp()}.sqlite3")
    tmp_path = backup_path + ".tmp"

    source = sqlite3.connect(db_path)
    try:
        destination = sqlite3.connect(tmp_path)
        try:
            source.backup(destination)
        finally:
            destination.close()
    finally:
        source.close()
    os.replace(tmp_path, backup_path)

    integrity = _integrity(backup_path)
    manifest = {
        "backup": os.path.basename(backup_path),
        "source_db": os.path.abspath(db_path),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "size_bytes": os.path.getsize(backup_path),
        "sha256": _sha256(backup_path),
        "integrity_check": integrity,
        "counts": _counts(backup_path),
    }
    manifest_path = backup_path + ".manifest.json"
    with open(manifest_path, "w", encoding="utf-8") as handle:
        json.dump(manifest, handle, ensure_ascii=False, indent=2)
    if integrity != "ok":
        raise RuntimeError(f"备份完整性检查失败: {integrity}")
    manifest["backup_path"] = os.path.abspath(backup_path)
    manifest["manifest_path"] = os.path.abspath(manifest_path)
    manifest["removed"] = rotate_backups(out_dir, keep)
    return manifest


def verify_backup(backup_path: str) -> Dict[str, Any]:
    """校验备份：integrity_check + 行数 + 与 manifest 的 sha256/行数比对。"""

    if not os.path.isfile(backup_path):
        return {"ok": False, "error": f"备份文件不存在: {backup_path}"}
    try:
        integrity = _integrity(backup_path)
        counts = _counts(backup_path)
    except sqlite3.Error as error:
        return {"ok": False, "backup": os.path.abspath(backup_path),
                "error": f"无法读取备份: {error}"}
    result: Dict[str, Any] = {
        "ok": integrity == "ok",
        "backup": os.path.abspath(backup_path),
        "integrity_check": integrity,
        "counts": counts,
        "size_bytes": os.path.getsize(backup_path),
        "sha256": _sha256(backup_path),
    }
    manifest_path = backup_path + ".manifest.json"
    if os.path.isfile(manifest_path):
        with open(manifest_path, encoding="utf-8") as handle:
            manifest = json.load(handle)
        mismatches = []
        if manifest.get("sha256") and manifest["sha256"] != result["sha256"]:
            mismatches.append("sha256")
        if manifest.get("counts") and manifest["counts"] != counts:
            mismatches.append("counts")
        result["manifest_match"] = not mismatches
        if mismatches:
            result["ok"] = False
            result["manifest_mismatch"] = mismatches
    else:
        result["manifest_match"] = None
    return result


def restore_backup(backup_path: str, db_path: str = DEFAULT_DB,
                   assume_yes: bool = False) -> Dict[str, Any]:
    """校验备份 → 先备份当前库 → 用备份覆盖当前库 → 回读行数。"""

    check = verify_backup(backup_path)
    if not check.get("ok"):
        raise RuntimeError(
            f"备份校验未通过，拒绝恢复: {json.dumps(check, ensure_ascii=False)}"
        )
    if not assume_yes:
        raise RuntimeError("恢复会覆盖当前图谱库，确认请加 --yes")
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    pre_restore = None
    if os.path.isfile(db_path):
        pre_restore = f"{db_path}.pre-restore-{_now_stamp()}.sqlite3"
        source = sqlite3.connect(db_path)
        try:
            destination = sqlite3.connect(pre_restore)
            try:
                source.backup(destination)
            finally:
                destination.close()
        finally:
            source.close()

    source = sqlite3.connect(f"file:{backup_path}?mode=ro", uri=True)
    try:
        destination = sqlite3.connect(db_path)
        try:
            source.backup(destination)
            destination.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            destination.close()
    finally:
        source.close()
    # 旧 WAL/SHM 与恢复后的主库不匹配，删掉让 sqlite 重新生成
    for suffix in ("-wal", "-shm"):
        sidecar = db_path + suffix
        if os.path.exists(sidecar):
            os.remove(sidecar)
    return {
        "ok": True,
        "restored_from": os.path.abspath(backup_path),
        "db_path": os.path.abspath(db_path),
        "pre_restore_backup": pre_restore,
        "counts": _counts(db_path),
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="本地图谱库备份 / 校验 / 恢复")
    sub = parser.add_subparsers(dest="command", required=True)

    backup_cmd = sub.add_parser("backup", help="在线备份并轮转")
    backup_cmd.add_argument("--db", default=DEFAULT_DB)
    backup_cmd.add_argument("--out", default=DEFAULT_OUT)
    backup_cmd.add_argument("--keep", type=int, default=7)

    verify_cmd = sub.add_parser("verify", help="校验一份备份")
    verify_cmd.add_argument("backup")

    restore_cmd = sub.add_parser("restore", help="用备份覆盖当前库（先自动备份当前库）")
    restore_cmd.add_argument("backup")
    restore_cmd.add_argument("--db", default=DEFAULT_DB)
    restore_cmd.add_argument("--yes", action="store_true", help="确认覆盖当前库")

    args = parser.parse_args(argv)
    try:
        if args.command == "backup":
            result = backup_database(args.db, args.out, args.keep)
        elif args.command == "verify":
            result = verify_backup(args.backup)
            if not result.get("ok"):
                print(json.dumps(result, ensure_ascii=False, indent=2))
                return 1
        else:
            result = restore_backup(args.backup, args.db, assume_yes=args.yes)
    except Exception as error:
        print(json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
