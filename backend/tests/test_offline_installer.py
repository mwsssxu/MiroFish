"""离线安装器（P10）与前端运行时 Token 注入的回归测试（不联网、不碰 Docker）。"""

import hashlib
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path

from app import create_app
from app.config import Config
from app.services import graph_store as graph_store_module

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_DIR = BACKEND_DIR.parent
SCRIPTS_DIR = REPO_DIR / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import build_offline_installer as offline_builder  # noqa: E402


def test_offline_installer_shell_builds_and_dry_runs(tmp_path):
    result = offline_builder.build(out_dir=str(tmp_path), version="9.9.9", arch="arm64",
                                   skip_image=True)

    tar_path = Path(result["installer"])
    assert tar_path.name == "mirofish-local-offering-9.9.9-arm64-offline-installer.tar.gz"
    assert tar_path.is_file() and result["arch"] == "arm64"
    sidecar = Path(str(tar_path) + ".sha256")
    assert sidecar.read_text().split()[0] == result["sha256"]
    assert hashlib.sha256(tar_path.read_bytes()).hexdigest() == result["sha256"]

    top = "mirofish-local-offering-9.9.9"
    with tarfile.open(tar_path) as archive:
        names = set(archive.getnames())
        for required in ("install.sh", "uninstall.sh", "verify.sh", "docker-compose.yml.tmpl",
                         "README.md", "ACCEPTANCE.md", "VERSION", "MANIFEST.json",
                         "checksums.sha256", ".env.example", "images/README.txt",
                         "docs/OFFERING_LOCAL_BACKEND.md", "docs/LOCAL_GRAPH_BACKEND.md",
                         "docs/DELIVERY_PACKAGE.md", "docs/OFFLINE_INSTALL.md"):
            assert f"{top}/{required}" in names, required
        archive.extractall(tmp_path / "extracted")

    root = tmp_path / "extracted" / top
    install_sh = (root / "install.sh").read_text(encoding="utf-8")
    assert 'VERSION="9.9.9"' in install_sh and 'ARCH="arm64"' in install_sh
    for placeholder in ("__VERSION__", "__ARCH__", "__IMAGE_GB__", "__PREFIX__"):
        assert placeholder not in install_sh
        assert placeholder not in (root / "uninstall.sh").read_text(encoding="utf-8")
        assert placeholder not in (root / "README.md").read_text(encoding="utf-8")
        assert placeholder not in (root / "ACCEPTANCE.md").read_text(encoding="utf-8")

    for script in ("install.sh", "uninstall.sh", "verify.sh"):
        syntax = subprocess.run(["bash", "-n", str(root / script)], capture_output=True, text=True)
        assert syntax.returncode == 0, syntax.stderr

    manifest = json.loads((root / "MANIFEST.json").read_text(encoding="utf-8"))
    assert manifest["version"] == "9.9.9" and manifest["arch"] == "arm64"
    assert manifest["image"] is None
    checksum_lines = (root / "checksums.sha256").read_text(encoding="utf-8").splitlines()
    assert len(checksum_lines) == manifest["files_count"]
    for line in checksum_lines:
        digest, relative = line.split("  ", 1)
        assert hashlib.sha256((root / relative).read_bytes()).hexdigest() == digest, relative

    dry_run = subprocess.run(["./install.sh", "--dry-run"], cwd=str(root),
                             capture_output=True, text=True)
    assert dry_run.returncode == 0, dry_run.stderr
    assert "[dry-run]" in dry_run.stdout and "未执行任何改动" in dry_run.stdout
    assert "导入镜像" in dry_run.stdout and "API Token" in dry_run.stdout

    bad_arg = subprocess.run(["./install.sh", "--nope"], cwd=str(root),
                             capture_output=True, text=True)
    assert bad_arg.returncode != 0 and "未知参数" in bad_arg.stderr


def test_frontend_index_injects_runtime_token(tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text(
        "<html><head><title>spa</title></head><body>mirofish</body></html>", encoding="utf-8")
    (dist / "assets" / "app.js").write_text("console.log('mirofish')", encoding="utf-8")
    monkeypatch.setenv("FRONTEND_DIST", str(dist))
    monkeypatch.setenv("MIROFISH_API_TOKEN", 'tok-abc, second-token')
    monkeypatch.setattr(Config, "GRAPH_BACKEND", "local")
    monkeypatch.setattr(Config, "GRAPH_DB_PATH", str(tmp_path / "token.sqlite3"))
    monkeypatch.setattr(Config, "LLM_API_KEY", "test-key")
    graph_store_module.reset_local_stores()

    client = create_app().test_client()

    index = client.get("/")
    html = index.get_data(as_text=True)
    assert index.status_code == 200
    assert '<script>window.__MIROFISH_TOKEN__="tok-abc";</script>' in html
    assert html.index("__MIROFISH_TOKEN__") < html.index("</head>")
    assert index.headers.get("Cache-Control") == "no-store"
    deep = client.get("/projects/123").get_data(as_text=True)
    assert '__MIROFISH_TOKEN__="tok-abc"' in deep
    asset = client.get("/assets/app.js").get_data(as_text=True)
    assert "__MIROFISH_TOKEN__" not in asset

    monkeypatch.delenv("MIROFISH_API_TOKEN")
    plain = client.get("/").get_data(as_text=True)
    assert "__MIROFISH_TOKEN__" not in plain and "mirofish" in plain

    monkeypatch.setenv("MIROFISH_API_TOKEN", 'quote"token')
    escaped = client.get("/").get_data(as_text=True)
    assert 'window.__MIROFISH_TOKEN__="quote\\"token";' in escaped
    graph_store_module.reset_local_stores()
