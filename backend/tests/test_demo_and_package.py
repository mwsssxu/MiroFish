"""演示脚本与对外交付包构建器的回归测试（不联网）。"""

import hashlib
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_DIR = BACKEND_DIR.parent
SCRIPTS_DIR = REPO_DIR / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import build_delivery_package as package_builder  # noqa: E402


def test_offline_demo_passes_and_writes_transcript(tmp_path):
    transcript = tmp_path / "transcript.md"
    env = {key: value for key, value in os.environ.items() if key != "MIROFISH_API_TOKEN"}
    env["GRAPH_BACKEND"] = "local"
    env["LLM_API_KEY"] = "test-key"

    result = subprocess.run(
        [sys.executable, str(BACKEND_DIR / "scripts" / "demo_local_offering.py"),
         "--work-dir", str(tmp_path / "demo-work"), "--transcript", str(transcript)],
        cwd=str(BACKEND_DIR), capture_output=True, text=True, timeout=180, env=env,
    )

    assert result.returncode == 0, result.stdout[-1500:] + result.stderr[-800:]
    summary = json.loads(result.stdout[result.stdout.rfind("\n{"):].strip())
    assert summary["checks"]["failed"] == []
    assert summary["checks"]["passed"] >= 20
    assert summary["mode"] == "offline"
    assert summary["nodes"] >= 3 and summary["edges"] >= 2
    text = transcript.read_text(encoding="utf-8")
    for step in ("/health 就绪检查", "API Token 鉴权", "前端同源托管", "建图（HTTP API",
                 "实体接口", "检索（FTS5 + 向量 + RRF）", "备份 / 校验 / 恢复"):
        assert step in text, step


def test_delivery_package_contains_required_files_and_manifest(tmp_path):
    result = package_builder.build(out_dir=str(tmp_path), version="9.9.9", with_demo=True)

    tar_path = Path(result["package"])
    assert tar_path.is_file() and tar_path.name == "mirofish-local-offering-9.9.9.tar.gz"
    assert result["demo"]["checks"]["failed"] == []
    sidecar = Path(str(tar_path) + ".sha256")
    assert sidecar.read_text().split()[0] == result["sha256"]
    assert hashlib.sha256(tar_path.read_bytes()).hexdigest() == result["sha256"]

    top = "mirofish-local-offering-9.9.9"
    with tarfile.open(tar_path) as archive:
        names = set(archive.getnames())
        for required in ("README.md", "ACCEPTANCE.md", "VERSION", "MANIFEST.json",
                         "Dockerfile.prod", "docker-compose.prod.yml", ".env.example",
                         "docs/OFFERING_LOCAL_BACKEND.md", "docs/LOCAL_GRAPH_BACKEND.md",
                         "docs/DELIVERY_PACKAGE.md", "demo/transcript.md",
                         "backend/scripts/demo_local_offering.py",
                         "backend/scripts/backup_local_graph.py",
                         "backend/scripts/validate_local_graph_backend.py",
                         "locales/languages.json", "frontend/package.json"):
            assert f"{top}/{required}" in names, required
        for forbidden in (".git", "node_modules", "backend/.venv", "backend/uploads",
                          "frontend/dist", ".env", "static", "data"):
            assert not any(name == f"{top}/{forbidden}" or name.startswith(f"{top}/{forbidden}/")
                           for name in names), forbidden

        archive.extractall(tmp_path / "extracted")
    root = tmp_path / "extracted" / top
    manifest = json.loads((root / "MANIFEST.json").read_text(encoding="utf-8"))
    assert manifest["version"] == "9.9.9"
    assert manifest["demo"]["checks"]["passed"] >= 20
    assert (root / "VERSION").read_text(encoding="utf-8").strip() == "9.9.9"
    for item in manifest["files"]:
        path = root / item["path"]
        assert path.is_file(), item["path"]
        assert path.stat().st_size == item["size"], item["path"]
        assert hashlib.sha256(path.read_bytes()).hexdigest() == item["sha256"], item["path"]
