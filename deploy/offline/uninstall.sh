#!/usr/bin/env bash
# MiroFish 本地图谱后端 · 卸载（默认保留数据目录，--purge 一并删除）
set -euo pipefail

VERSION="__VERSION__"
ARCH="__ARCH__"
PREFIX="${MIROFISH_HOME:-__PREFIX__}"
CONTAINER="mirofish-local"
PURGE="0"

while [ $# -gt 0 ]; do
  case "$1" in
    --prefix) [ $# -ge 2 ] || { echo "--prefix 需要参数" >&2; exit 2; }; PREFIX="$2"; shift 2 ;;
    --purge) PURGE="1"; shift ;;
    -h|--help) echo "用法: $0 [--prefix DIR] [--purge]"; exit 0 ;;
    *) echo "未知参数: $1" >&2; exit 2 ;;
  esac
done

if docker rm -f "$CONTAINER" >/dev/null 2>&1; then
  echo "[uninstall] 已停止并删除容器 ${CONTAINER}"
else
  echo "[uninstall] 容器 ${CONTAINER} 不存在"
fi
for tag in "mirofish-local:${VERSION}" "mirofish-local:${VERSION}-${ARCH}"; do
  if docker image rm "$tag" >/dev/null 2>&1; then
    echo "[uninstall] 已删除镜像 ${tag}"
  fi
done
if [ "$PURGE" = "1" ]; then
  rm -rf "$PREFIX"
  echo "[uninstall] 已删除 ${PREFIX}（含数据与配置）"
else
  echo "[uninstall] 数据保留在 ${PREFIX}（加 --purge 可一并删除）"
fi
