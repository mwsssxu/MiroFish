"""本地图谱库备份 / 校验 / 恢复脚本测试（不联网）。"""

import json
import sys
from pathlib import Path

import pytest

from app.services.local_graph_store import LocalGraphStore

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import backup_local_graph as backup  # noqa: E402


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


def seed_db(path):
    store = LocalGraphStore(str(path), extractor=fake_extractor)
    store.create_graph(graph_id="g1", name="demo", description="d")
    store.add_episode(graph_id="g1", data="周岚在澜舟科技任首席执行官",
                      created_at="2026-01-05T09:00:00+00:00", source_description="doc", metadata={})
    assert store.wait_idle(timeout=10)
    stats = store.stats()
    store.close()
    return stats


def test_backup_creates_manifest_and_verifies(tmp_path):
    db = tmp_path / "graph.sqlite3"
    stats = seed_db(db)
    out = tmp_path / "backups"

    result = backup.backup_database(str(db), str(out), keep=7)

    assert result["integrity_check"] == "ok"
    assert result["counts"]["nodes"] == stats["nodes"] == 2
    assert result["counts"]["edges"] == stats["edges"] == 1
    manifest = json.loads(Path(result["manifest_path"]).read_text(encoding="utf-8"))
    assert manifest["sha256"] == result["sha256"]
    assert manifest["counts"] == result["counts"]
    assert Path(result["backup_path"]).stat().st_size == result["size_bytes"]

    verified = backup.verify_backup(result["backup_path"])
    assert verified["ok"] is True and verified["manifest_match"] is True


def test_verify_detects_corrupt_or_tampered_backup(tmp_path):
    db = tmp_path / "graph.sqlite3"
    seed_db(db)
    result = backup.backup_database(str(db), str(tmp_path / "backups"))

    manifest_path = Path(result["manifest_path"])
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["sha256"] = "0" * 64
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    tampered = backup.verify_backup(result["backup_path"])
    assert tampered["ok"] is False and tampered["manifest_mismatch"] == ["sha256"]

    corrupt = tmp_path / "corrupt.sqlite3"
    corrupt.write_bytes(b"this is not a sqlite database")
    broken = backup.verify_backup(str(corrupt))
    assert broken["ok"] is False

    assert backup.verify_backup(str(tmp_path / "missing.sqlite3"))["ok"] is False


def test_restore_replaces_db_and_keeps_pre_restore_copy(tmp_path):
    db = tmp_path / "graph.sqlite3"
    seed_db(db)
    result = backup.backup_database(str(db), str(tmp_path / "backups"))

    store = LocalGraphStore(str(db), extractor=fake_extractor)
    store.add_episode(graph_id="g1", data="周岚在澜舟科技任首席执行官（第二份）",
                      created_at="2026-01-06T09:00:00+00:00", source_description="doc", metadata={})
    assert store.wait_idle(timeout=10)
    grown = store.stats()
    store.close()
    assert grown["episodes"] > result["counts"]["episodes"]

    with pytest.raises(RuntimeError, match="--yes"):
        backup.restore_backup(result["backup_path"], str(db))

    restored = backup.restore_backup(result["backup_path"], str(db), assume_yes=True)

    assert restored["ok"] is True
    assert restored["counts"]["nodes"] == result["counts"]["nodes"]
    assert restored["counts"]["episodes"] == result["counts"]["episodes"]
    pre_restore = Path(restored["pre_restore_backup"])
    assert pre_restore.exists()
    pre_counts = backup._counts(str(pre_restore))
    assert pre_counts["episodes"] == grown["episodes"]

    # 恢复后的库能被正常打开
    reopened = LocalGraphStore(str(db), extractor=fake_extractor)
    assert reopened.stats()["nodes"] == 2
    reopened.close()


def test_rotate_keeps_newest_backups(tmp_path):
    out = tmp_path / "backups"
    out.mkdir()
    names = []
    for stamp in ("20260101-000001", "20260102-000001", "20260103-000001"):
        name = f"{backup.BACKUP_PREFIX}{stamp}.sqlite3"
        (out / name).write_bytes(b"x")
        (out / f"{name}.manifest.json").write_text("{}", encoding="utf-8")
        names.append(name)

    removed = backup.rotate_backups(str(out), keep=2)

    assert removed == [names[0]]
    remaining = sorted(p.name for p in out.iterdir())
    assert remaining == [names[1], f"{names[1]}.manifest.json",
                         names[2], f"{names[2]}.manifest.json"]


def test_cli_backup_and_verify_exit_codes(tmp_path, capsys):
    db = tmp_path / "graph.sqlite3"
    seed_db(db)
    out = tmp_path / "backups"

    assert backup.main(["backup", "--db", str(db), "--out", str(out), "--keep", "2"]) == 0
    payload = json.loads(capsys.readouterr().out)
    backup_path = payload["backup_path"]

    assert backup.main(["verify", backup_path]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    assert backup.main(["verify", str(tmp_path / "missing.sqlite3")]) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False

    assert backup.main(["restore", backup_path, "--db", str(db)]) == 1
    assert "--yes" in json.loads(capsys.readouterr().out)["error"]
