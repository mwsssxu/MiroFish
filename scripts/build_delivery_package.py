#!/usr/bin/env python3
"""组装「可演示的对外交付包」：源码快照 + 部署文件 + 文档 + 演示脚本/记录 + 校验清单。

用法：
  python scripts/build_delivery_package.py                       # 输出 dist/mirofish-local-offering-<version>.tar.gz
  python scripts/build_delivery_package.py --out dist --version 0.1.0
  python scripts/build_delivery_package.py --skip-demo           # 不跑离线演示（包内不带 transcript）
  python scripts/build_delivery_package.py --with-image          # 额外 docker save 镜像（约 1.5GB）
  python scripts/build_delivery_package.py --with-image --image-tag mirofish-local:p9

包内目录（mirofish-local-offering-<version>/）：
  README.md            交付包说明 + 5 分钟演示步骤
  ACCEPTANCE.md        客户侧验收清单（命令 + 期望输出）
  VERSION / MANIFEST.json
  Dockerfile.prod / docker-compose.prod.yml / .env.example
  docs/                方案与架构文档
  demo/transcript.md   离线演示记录（--skip-demo 时不含）
  backend/ frontend/ locales/ scripts/ ... 源码快照（不含 .git / node_modules / .venv / uploads / dist）
  images/              镜像 tar（仅 --with-image）
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parents[1]
PACKAGE_PREFIX = "mirofish-local-offering"

EXCLUDE_DIR_NAMES = {
    ".git", ".github", ".cursor", "node_modules", ".venv", "venv", "__pycache__",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", "dist", ".vite", "uploads",
    "logs", "data", "static", "images",
}
EXCLUDE_FILE_NAMES = {".env", ".env.local", ".DS_Store", ".gitignore"}
EXCLUDE_SUFFIXES = (".pyc", ".pyo", ".sqlite3", ".sqlite3-wal", ".sqlite3-shm", ".log",
                    ".tar.gz", ".tmp")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _default_version() -> str:
    pyproject = (REPO_DIR / "backend" / "pyproject.toml").read_text(encoding="utf-8")
    match = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.MULTILINE)
    return match.group(1) if match else "0.0.0"


def _git_info() -> dict:
    info = {"commit": None, "branch": None}
    try:
        info["commit"] = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=str(REPO_DIR), capture_output=True, text=True
        ).stdout.strip() or None
        info["branch"] = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=str(REPO_DIR),
            capture_output=True, text=True
        ).stdout.strip() or None
    except Exception:
        pass
    return info


def _excluded(relative: Path) -> bool:
    if any(part in EXCLUDE_DIR_NAMES for part in relative.parts[:-1]):
        return True
    if relative.parts and relative.parts[0] in EXCLUDE_DIR_NAMES:
        return True
    name = relative.name
    if name in EXCLUDE_FILE_NAMES or name.startswith(".env.") and name != ".env.example":
        return True
    if name.endswith(EXCLUDE_SUFFIXES) or name.endswith(".env"):
        return True
    if name == "transcript.md" and "demo" in relative.parts:
        return True
    return False


def _copy_source(stage: Path) -> int:
    copied = 0
    for current_root, dirs, files in os.walk(REPO_DIR):
        root_path = Path(current_root)
        relative_root = root_path.relative_to(REPO_DIR)
        dirs[:] = [name for name in dirs
                   if name not in EXCLUDE_DIR_NAMES
                   and not (relative_root == Path(".") and name == "dist")]
        for name in files:
            relative = relative_root / name
            if _excluded(relative):
                continue
            destination = stage / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(root_path / name, destination)
            copied += 1
    return copied


def _run_offline_demo(stage: Path) -> dict:
    """跑一次离线演示，把 transcript 放进包里；失败直接抛错（交付包必须可演示）。"""

    python = REPO_DIR / "backend" / ".venv" / "bin" / "python"
    if not python.is_file():
        python = Path(sys.executable)
    transcript = stage / "demo" / "transcript.md"
    transcript.parent.mkdir(parents=True, exist_ok=True)
    work_dir = tempfile.mkdtemp(prefix="mirofish-pkg-demo-")
    env = dict(os.environ)
    env.pop("MIROFISH_API_TOKEN", None)
    env["GRAPH_BACKEND"] = "local"
    try:
        result = subprocess.run(
            [str(python), str(REPO_DIR / "backend" / "scripts" / "demo_local_offering.py"),
             "--work-dir", work_dir, "--transcript", str(transcript)],
            cwd=str(REPO_DIR / "backend"), capture_output=True, text=True, timeout=300, env=env,
        )
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
    if result.returncode != 0:
        raise RuntimeError(
            f"离线演示失败（exit {result.returncode}）:\n{result.stdout[-1500:]}\n{result.stderr[-800:]}"
        )
    payload = {}
    stdout = result.stdout.strip()
    start = stdout.rfind("\n{")
    try:
        payload = json.loads(stdout[start + 1:] if start >= 0 else stdout)
    except Exception:
        payload = {}
    return {"transcript": "demo/transcript.md",
            "checks": payload.get("checks", {}), "elapsed_seconds": payload.get("elapsed_seconds")}


def _save_image(stage: Path, version: str, image_tag: str) -> dict:
    images_dir = stage / "images"
    images_dir.mkdir(parents=True, exist_ok=True)
    tar_path = images_dir / f"mirofish-local-{version}.tar"
    subprocess.run(["docker", "save", image_tag, "-o", str(tar_path)], check=True,
                   capture_output=True, text=True)
    return {"tag": image_tag, "file": f"images/{tar_path.name}",
            "size_bytes": tar_path.stat().st_size, "sha256": _sha256_file(tar_path)}


README_TEMPLATE = """# MiroFish 本地图谱后端 · 对外交付包 v{version}

> 单容器私有化交付：数据不出域（SQLite + FTS5 + 向量），API Token 鉴权、`/health` 就绪检查、
> SQLite 在线备份/恢复、前端同源托管。方案全文见 `docs/OFFERING_LOCAL_BACKEND.md`，
> 架构与实现见 `docs/LOCAL_GRAPH_BACKEND.md`。

生成时间：{generated_at}　Git：{git_branch}@{git_commit}

## 包内有什么

| 路径 | 说明 |
|---|---|
| `Dockerfile.prod` / `docker-compose.prod.yml` / `.env.example` | 生产部署（前端 Node 构建 → Python 运行时 + waitress） |
| `backend/scripts/demo_local_offering.py` | 离线演示脚本（22 项检查，不联网，约 3 秒） |
| `backend/scripts/validate_local_graph_backend.py` | 真实网关图谱验收（30 项） |
| `backend/scripts/validate_local_simulation_e2e.py` | 真实网关完整模拟验收（23 项） |
| `backend/scripts/backup_local_graph.py` | 备份 / 校验 / 恢复（manifest 含 sha256 + 行数 + integrity） |
| `demo/transcript.md` | 本次构建时的离线演示记录 |
| `ACCEPTANCE.md` | 客户侧验收清单 |
| `MANIFEST.json` | 全部文件 sha256、大小、版本、Git 提交 |
| `docs/` | 对外方案 + 架构实现文档 |

## 5 分钟演示（Docker）

```bash
cp .env.example .env        # 填 LLM_API_KEY / LLM_BASE_URL / LLM_MODEL_NAME；
                            # 对外部署建议设 MIROFISH_API_TOKEN=<随机长串>
docker compose -f docker-compose.prod.yml up -d --build
curl -fsS http://127.0.0.1:8080/health | python3 -m json.tool     # 看到 ready: true

# 离线演示（容器内，不联网、不消耗 token，22 项检查）
docker exec mirofish-local python scripts/demo_local_offering.py --work-dir /tmp/mirofish-demo

# 真实网关验收（消耗少量 token，30 项检查）
docker exec mirofish-local python scripts/validate_local_graph_backend.py

# 备份 / 校验 / 恢复
docker exec mirofish-local python scripts/backup_local_graph.py backup --keep 7
docker exec mirofish-local python scripts/backup_local_graph.py verify uploads/backups/local_graph-<时间戳>.sqlite3
```

浏览器打开 `http://127.0.0.1:8080`（若设置了 `MIROFISH_API_TOKEN`，镜像构建时已通过
`VITE_API_TOKEN` 注入前端，前端会自动带上 Token）。

## 无 Docker 的本地演示（开发/评审用）

```bash
cd backend && uv sync
uv run python scripts/demo_local_offering.py            # 离线演示
uv run python scripts/demo_local_offering.py --live     # 真实网关验收（需 .env）
```

## 数据与卷

- 卷：`./data/uploads → /app/backend/uploads`（图谱库 `graphs/local_graph.sqlite3`、项目、模拟产物、报告、备份 `backups/`）。
- 备份 cron 示例：`10 3 * * * cd /opt/mirofish && docker exec mirofish-local python scripts/backup_local_graph.py backup --keep 7 >> /var/log/mirofish-backup.log 2>&1`
- 恢复：停服 → `docker run --rm -v "$PWD/data/uploads:/app/backend/uploads" mirofish-local:{version} python scripts/backup_local_graph.py restore uploads/backups/<备份> --yes` → 起服 → 看 `/health`。

## 许可

本仓库为 **AGPL-3.0**：分发/提供网络服务时须提供完整对应源码（本包已含源码）。
"""

ACCEPTANCE_TEMPLATE = """# 客户侧验收清单（v{version}）

| # | 验收项 | 命令 / 操作 | 期望 |
|---|---|---|---|
| 1 | 服务就绪 | `curl -fsS http://127.0.0.1:8080/health` | HTTP 200，`ready: true`，`graph_backend: "local"`，`graph_db.ok: true` |
| 2 | 配置缺失可见 | 临时去掉 `.env` 的 `LLM_API_KEY` 重启 | `/health` 返回 503，`config_errors` 列出 `LLM_API_KEY` |
| 3 | API 鉴权 | `curl -i http://127.0.0.1:8080/api/graph/tasks` | 未带 Token 返回 401；带 `Authorization: Bearer <token>` 返回 200 |
| 4 | 健康检查免鉴权 | `curl http://127.0.0.1:8080/health`（不带 Token） | HTTP 200 |
| 5 | 前端同源 | 浏览器打开 `http://127.0.0.1:8080` | 页面加载；刷新深链（如 `/projects/xxx`）仍返回页面 |
| 6 | 离线演示 | `docker exec mirofish-local python scripts/demo_local_offering.py --work-dir /tmp/demo` | 22/22 通过（含建图、实体、检索、备份恢复） |
| 7 | 真实网关建图 | `docker exec mirofish-local python scripts/validate_local_graph_backend.py` | 30/30 通过 |
| 8 | 完整模拟（可选） | `docker exec mirofish-local python scripts/validate_local_simulation_e2e.py --max-rounds 1 --platform parallel` | 23/23 通过（约 3–4 分钟） |
| 9 | 备份 | `docker exec mirofish-local python scripts/backup_local_graph.py backup --keep 7` | 生成 `uploads/backups/local_graph-<ts>.sqlite3` 与 `.manifest.json`，`integrity_check: ok` |
| 10 | 校验 | `docker exec mirofish-local python scripts/backup_local_graph.py verify uploads/backups/<备份>` | `ok: true`、`manifest_match: true` |
| 11 | 恢复演练 | 停服 → `restore <备份> --yes` → 起服 | 恢复后 `/health` 的 `graph_db` 行数与备份一致；生成 `pre-restore` 备份 |
| 12 | 镜像健康 | `docker inspect --format '{{{{.State.Health.Status}}}}' mirofish-local` | `healthy` |
| 13 | 包完整性 | `shasum -a 256 -c <包名>.tar.gz.sha256`；比对 `MANIFEST.json` | 校验通过；`MANIFEST.json` 的 sha256 与文件一致 |

交付签收：客户验收人 ____________　日期 ____________　备注 ____________
"""


def build(out_dir: str = "dist", version: str | None = None, with_demo: bool = True,
          with_image: bool = False, image_tag: str = "mirofish-local:latest",
          keep_stage: bool = False) -> dict:
    version = version or _default_version()
    out_path = Path(out_dir)
    if not out_path.is_absolute():
        out_path = REPO_DIR / out_path
    out_path.mkdir(parents=True, exist_ok=True)

    stage_parent = Path(tempfile.mkdtemp(prefix="mirofish-pkg-"))
    stage = stage_parent / f"{PACKAGE_PREFIX}-{version}"
    stage.mkdir(parents=True)

    copied = _copy_source(stage)
    (stage / "VERSION").write_text(version + "\n", encoding="utf-8")

    demo_info = None
    if with_demo:
        demo_info = _run_offline_demo(stage)

    image_info = None
    if with_image:
        image_info = _save_image(stage, version, image_tag)

    git_info = _git_info()
    generated_at = datetime.now(timezone.utc).isoformat()
    (stage / "README.md").write_text(README_TEMPLATE.format(
        version=version, generated_at=generated_at,
        git_branch=git_info["branch"], git_commit=(git_info["commit"] or "")[:12],
    ), encoding="utf-8")
    (stage / "ACCEPTANCE.md").write_text(
        ACCEPTANCE_TEMPLATE.format(version=version), encoding="utf-8")

    manifest_files = []
    for path in sorted(stage.rglob("*")):
        if path.is_file() and path.name != "MANIFEST.json":
            relative = path.relative_to(stage).as_posix()
            manifest_files.append({
                "path": relative,
                "size": path.stat().st_size,
                "sha256": _sha256_file(path),
            })
    manifest = {
        "name": PACKAGE_PREFIX,
        "version": version,
        "generated_at": generated_at,
        "git": git_info,
        "files_count": len(manifest_files),
        "bytes_total": sum(item["size"] for item in manifest_files),
        "files": manifest_files,
        "demo": demo_info,
        "image": image_info,
    }
    (stage / "MANIFEST.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    tar_path = out_path / f"{PACKAGE_PREFIX}-{version}.tar.gz"
    with tarfile.open(tar_path, "w:gz") as archive:
        archive.add(stage, arcname=stage.name)
    digest = _sha256_file(tar_path)
    (out_path / f"{tar_path.name}.sha256").write_text(
        f"{digest}  {tar_path.name}\n", encoding="utf-8")

    if not keep_stage:
        shutil.rmtree(stage_parent, ignore_errors=True)
    return {
        "package": str(tar_path),
        "sha256": digest,
        "size_bytes": tar_path.stat().st_size,
        "version": version,
        "files_count": manifest["files_count"] + 1,
        "demo": demo_info,
        "image": image_info,
        "source_files_copied": copied,
        "stage_dir": str(stage) if keep_stage else None,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="组装 MiroFish 本地后端对外交付包")
    parser.add_argument("--out", default="dist", help="输出目录（默认 dist/）")
    parser.add_argument("--version", default=None)
    parser.add_argument("--skip-demo", action="store_true", help="不跑离线演示")
    parser.add_argument("--with-image", action="store_true", help="docker save 镜像进包")
    parser.add_argument("--image-tag", default="mirofish-local:latest")
    parser.add_argument("--keep-stage", action="store_true")
    args = parser.parse_args(argv)
    result = build(args.out, args.version, with_demo=not args.skip_demo,
                   with_image=args.with_image, image_tag=args.image_tag,
                   keep_stage=args.keep_stage)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
