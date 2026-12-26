#!/usr/bin/env python3
"""构建「离线安装包」：预构建镜像（docker save + gzip）+ 安装/卸载/自检脚本 + 文档 + 校验清单。

用法：
  python3 scripts/build_offline_installer.py                     # 用已有镜像 mirofish-local:<version>
  python3 scripts/build_offline_installer.py --image mirofish-local:p9 --version 0.1.0
  python3 scripts/build_offline_installer.py --build             # 镜像不存在时先用 Dockerfile.prod 构建
  python3 scripts/build_offline_installer.py --skip-image        # 只打脚本壳（测试/预演，不含镜像 tar）

产物：
  dist/mirofish-local-offering-<version>-<arch>-offline-installer.tar.gz (+ .sha256)
包内：
  install.sh / uninstall.sh / verify.sh / docker-compose.yml.tmpl
  images/mirofish-local-<version>.tar.gz   （--skip-image 时为 images/README.txt 说明）
  docs/ .env.example README.md ACCEPTANCE.md VERSION MANIFEST.json checksums.sha256
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parents[1]
DEPLOY_OFFLINE_DIR = REPO_DIR / "deploy" / "offline"
PACKAGE_PREFIX = "mirofish-local-offering"
TEMPLATE_FILES = ("install.sh", "uninstall.sh", "verify.sh", "docker-compose.yml.tmpl",
                  "README.md", "ACCEPTANCE.md")
DOC_FILES = ("OFFERING_LOCAL_BACKEND.md", "LOCAL_GRAPH_BACKEND.md", "DELIVERY_PACKAGE.md",
             "OFFLINE_INSTALL.md")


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


def _detect_arch() -> str:
    try:
        result = subprocess.run(["docker", "version", "--format", "{{.Server.Arch}}"],
                                capture_output=True, text=True, timeout=20)
        arch = result.stdout.strip()
        if arch in ("amd64", "arm64"):
            return arch
    except Exception:
        pass
    machine = platform.machine().lower()
    return {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}.get(
        machine, machine)


def _run(command, **kwargs):
    return subprocess.run(command, capture_output=True, text=True, **kwargs)


def _image_arch(tag: str) -> str | None:
    result = _run(["docker", "image", "inspect", "--format", "{{.Architecture}}", tag])
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def _build_image(tag: str, arch: str) -> None:
    """同架构用 docker build；交叉架构用 buildx（QEMU），前端阶段走 $BUILDPLATFORM 原生 Node。"""

    if arch == _detect_arch():
        command = ["docker", "build", "-f", "Dockerfile.prod", "-t", tag, "."]
    else:
        if _run(["docker", "buildx", "version"]).returncode != 0:
            raise RuntimeError(
                f"交叉构建 {arch} 镜像需要 docker buildx（Docker Desktop 自带）与 QEMU binfmt 支持"
            )
        command = ["docker", "buildx", "build", "--platform", f"linux/{arch}", "--load",
                   "-f", "Dockerfile.prod", "-t", tag, "."]
    index_url = os.environ.get("UV_DEFAULT_INDEX")
    if index_url:
        command += ["--build-arg", f"UV_DEFAULT_INDEX={index_url}"]
    build = subprocess.run(command, cwd=str(REPO_DIR), capture_output=True, text=True)
    if build.returncode != 0:
        raise RuntimeError(f"docker build 失败:\n{build.stdout[-1200:]}\n{build.stderr[-800:]}")


def _ensure_image(package_tag: str, arch: str, source_image: str | None,
                  allow_build: bool) -> None:
    """确保 package_tag 指向目标架构的镜像；必要时重打 tag 或构建。

    source_image 缺省为同版本的 canonical tag（mirofish-local:<version>），
    方便复用构建机上已有的同架构镜像；架构不符时只有 --build 才能交叉重建。
    """

    existing_arch = _image_arch(package_tag)
    if existing_arch == arch:
        return
    if existing_arch:
        _run(["docker", "image", "rm", "-f", package_tag])
    if source_image and source_image != package_tag:
        source_arch = _image_arch(source_image)
        if source_arch == arch:
            result = _run(["docker", "tag", source_image, package_tag])
            if result.returncode != 0:
                raise RuntimeError(f"docker tag 失败: {result.stderr.strip()}")
            return
        if source_arch is not None and not allow_build:
            raise RuntimeError(
                f"源镜像 {source_image} 架构为 {source_arch}，与目标 {arch} 不符（改用 --build 交叉构建）"
            )
    if not allow_build:
        raise RuntimeError(
            f"镜像不存在: {package_tag}；请加 --build（交叉架构需 docker buildx）"
            " 或 --image <已有同架构镜像>"
        )
    _build_image(package_tag, arch)


def _save_image_gz(tag: str, destination: Path) -> int:
    destination.parent.mkdir(parents=True, exist_ok=True)
    command = f"docker save {shlex.quote(tag)} | gzip -1 > {shlex.quote(str(destination))}"
    result = subprocess.run(["sh", "-c", command], capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"docker save 失败: {result.stderr[-600:]}")
    return destination.stat().st_size


def _render(path: Path, replacements: dict) -> None:
    text = path.read_text(encoding="utf-8")
    for key, value in replacements.items():
        text = text.replace(key, str(value))
    path.write_text(text, encoding="utf-8")


def _git_info() -> dict:
    info = {"commit": None, "branch": None}
    try:
        info["commit"] = _run(["git", "rev-parse", "HEAD"], cwd=str(REPO_DIR)).stdout.strip() or None
        info["branch"] = _run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=str(REPO_DIR)
        ).stdout.strip() or None
    except Exception:
        pass
    return info


def build(out_dir: str = "dist", version: str | None = None, arch: str | None = None,
          source_image: str | None = None, allow_build: bool = False,
          skip_image: bool = False, keep_stage: bool = False) -> dict:
    version = version or _default_version()
    arch = arch or _detect_arch()
    canonical_tag = f"mirofish-local:{version}"
    package_tag = f"mirofish-local:{version}-{arch}"

    out_path = Path(out_dir)
    if not out_path.is_absolute():
        out_path = REPO_DIR / out_path
    out_path.mkdir(parents=True, exist_ok=True)

    stage_parent = Path(tempfile.mkdtemp(prefix="mirofish-offline-"))
    stage = stage_parent / f"{PACKAGE_PREFIX}-{version}"
    stage.mkdir(parents=True)

    # 安装器脚本与模板
    for name in TEMPLATE_FILES:
        shutil.copy2(DEPLOY_OFFLINE_DIR / name, stage / name)
    (stage / "docs").mkdir(parents=True, exist_ok=True)
    for name in DOC_FILES:
        shutil.copy2(REPO_DIR / "docs" / name, stage / "docs" / name)
    shutil.copy2(REPO_DIR / ".env.example", stage / ".env.example")
    (stage / "VERSION").write_text(version + "\n", encoding="utf-8")

    # 镜像
    image_info = None
    if skip_image:
        images_dir = stage / "images"
        images_dir.mkdir(parents=True, exist_ok=True)
        (images_dir / "README.txt").write_text(
            "本安装包未包含镜像（--skip-image 构建，用于预演/测试）。\n"
            "正式交付包应包含 images/mirofish-local-<version>.tar.gz，安装时 docker load 导入。\n",
            encoding="utf-8",
        )
        image_gb = 0.1
    else:
        _ensure_image(package_tag, arch, source_image or canonical_tag, allow_build)
        tar_gz = stage / "images" / f"mirofish-local-{version}.tar.gz"
        size_bytes = _save_image_gz(package_tag, tar_gz)
        image_gb = max(0.1, round(size_bytes / 1024 ** 3, 1))
        image_info = {
            "tag": package_tag,
            "canonical_tag": canonical_tag,
            "arch": arch,
            "file": f"images/{tar_gz.name}",
            "size_bytes": size_bytes,
            "sha256": _sha256_file(tar_gz),
        }

    # 占位符渲染
    replacements = {
        "__VERSION__": version,
        "__ARCH__": arch,
        "__IMAGE_GB__": f"{image_gb:.1f}",
        # 安装包里的 uninstall.sh 默认前缀；install.sh 复制到 <prefix> 时会按实际前缀重写
        "__PREFIX__": "/opt/mirofish",
    }
    for name in (*TEMPLATE_FILES, "README.md", "ACCEPTANCE.md"):
        _render(stage / name, replacements)
    for script in ("install.sh", "uninstall.sh", "verify.sh"):
        (stage / script).chmod(0o755)

    generated_at = datetime.now(timezone.utc).isoformat()
    git_info = _git_info()
    manifest_files = []
    for path in sorted(stage.rglob("*")):
        if path.is_file() and path.name not in ("MANIFEST.json", "checksums.sha256"):
            manifest_files.append({
                "path": path.relative_to(stage).as_posix(),
                "size": path.stat().st_size,
                "sha256": _sha256_file(path),
            })
    manifest = {
        "name": f"{PACKAGE_PREFIX}-offline-installer",
        "version": version,
        "arch": arch,
        "generated_at": generated_at,
        "git": git_info,
        "image": image_info,
        "files_count": len(manifest_files),
        "bytes_total": sum(item["size"] for item in manifest_files),
        "files": manifest_files,
    }
    (stage / "MANIFEST.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    (stage / "checksums.sha256").write_text(
        "".join(f"{item['sha256']}  {item['path']}\n" for item in manifest_files),
        encoding="utf-8")

    tar_path = out_path / f"{PACKAGE_PREFIX}-{version}-{arch}-offline-installer.tar.gz"
    with tarfile.open(tar_path, "w:gz") as archive:
        archive.add(stage, arcname=stage.name)
    digest = _sha256_file(tar_path)
    (out_path / f"{tar_path.name}.sha256").write_text(
        f"{digest}  {tar_path.name}\n", encoding="utf-8")

    if not keep_stage:
        shutil.rmtree(stage_parent, ignore_errors=True)
    return {
        "installer": str(tar_path),
        "sha256": digest,
        "size_bytes": tar_path.stat().st_size,
        "version": version,
        "arch": arch,
        "image": image_info,
        "files_count": manifest["files_count"] + 2,
        "stage_dir": str(stage) if keep_stage else None,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="构建 MiroFish 离线安装包")
    parser.add_argument("--out", default="dist")
    parser.add_argument("--version", default=None)
    parser.add_argument("--arch", default=None, choices=["amd64", "arm64", "all"],
                        help="目标架构（默认取构建机 docker 架构；all=两个架构各出一包）")
    parser.add_argument("--image", default=None,
                        help="已有同架构镜像 tag（会 docker tag 成 mirofish-local:<version>-<arch>）")
    parser.add_argument("--build", action="store_true",
                        help="镜像不存在时构建（交叉架构走 docker buildx --platform）")
    parser.add_argument("--skip-image", action="store_true", help="不打镜像（测试/预演）")
    parser.add_argument("--keep-stage", action="store_true")
    args = parser.parse_args(argv)
    if args.arch == "all":
        results = [build(args.out, args.version, arch, args.image, args.build,
                         args.skip_image, args.keep_stage) for arch in ("arm64", "amd64")]
        print(json.dumps(results, ensure_ascii=False, indent=2))
        return 0
    result = build(args.out, args.version, args.arch, args.image, args.build,
                   args.skip_image, args.keep_stage)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
