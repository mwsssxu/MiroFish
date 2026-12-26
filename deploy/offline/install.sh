#!/usr/bin/env bash
# MiroFish 本地图谱后端 · 离线安装器（无需联网）
# 用法: ./install.sh [--prefix DIR] [--port N] [--token T] [--no-auth] [--dry-run] [--skip-load] [--no-start] [--force]
set -euo pipefail

VERSION="__VERSION__"
ARCH="__ARCH__"
IMAGE_GB="__IMAGE_GB__"
IMAGE_TAG="mirofish-local:${VERSION}"
PACKAGE_IMAGE_TAG="mirofish-local:${VERSION}-${ARCH}"
CONTAINER="mirofish-local"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

PREFIX="${MIROFISH_HOME:-/opt/mirofish}"
PORT="8080"
TOKEN=""
NO_AUTH="0"
DRY_RUN="0"
SKIP_LOAD="0"
NO_START="0"
FORCE="0"

log() { printf '[mirofish-install] %s\n' "$*"; }
die() { printf '[mirofish-install] 错误: %s\n' "$*" >&2; exit 1; }

usage() {
  cat <<EOF
MiroFish 本地图谱后端 离线安装器 v${VERSION} (${ARCH})
用法: $0 [选项]
  --prefix DIR    安装目录（默认 /opt/mirofish，也可用环境变量 MIROFISH_HOME）
  --port N        对外端口（默认 8080）
  --token T       指定 API Token（默认自动生成随机值，写入 .env 的 MIROFISH_API_TOKEN）
  --no-auth       不启用 API Token 鉴权（仅限隔离内网）
  --dry-run       只打印将执行的步骤，不做任何改动
  --skip-load     跳过镜像导入（目标机已有 ${IMAGE_TAG}）
  --no-start      只准备目录与镜像，不启动容器
  --force         忽略架构不匹配等检查
  -h, --help      显示帮助
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --prefix) [ $# -ge 2 ] || die "--prefix 需要参数"; PREFIX="$2"; shift 2 ;;
    --port) [ $# -ge 2 ] || die "--port 需要参数"; PORT="$2"; shift 2 ;;
    --token) [ $# -ge 2 ] || die "--token 需要参数"; TOKEN="$2"; shift 2 ;;
    --no-auth) NO_AUTH="1"; shift ;;
    --dry-run) DRY_RUN="1"; shift ;;
    --skip-load) SKIP_LOAD="1"; shift ;;
    --no-start) NO_START="1"; shift ;;
    --force) FORCE="1"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "未知参数: $1（--help 查看用法）" ;;
  esac
done

IMAGE_FILE="$SCRIPT_DIR/images/mirofish-local-${VERSION}.tar.gz"
ENV_FILE="$PREFIX/.env"

if [ "$DRY_RUN" = "1" ]; then
  log "[dry-run] 版本 ${VERSION} / 架构 ${ARCH} / 镜像 ${IMAGE_TAG}（约 ${IMAGE_GB}GB）"
  log "[dry-run] 1) 检查 docker、Docker 守护进程、架构（本机 $(uname -m) vs 包 ${ARCH}）、磁盘空间、端口 ${PORT}"
  log "[dry-run] 2) 导入镜像: docker load -i ${IMAGE_FILE}（包内 tag ${PACKAGE_IMAGE_TAG}，载入后 tag 成 ${IMAGE_TAG}；已存在则跳过）"
  log "[dry-run] 3) 准备目录: ${PREFIX}/data/uploads、${PREFIX}/backups、${ENV_FILE}、docker-compose.yml"
  log "[dry-run] 4) API Token: ${TOKEN:+使用 --token 指定的值}${TOKEN:-自动生成随机值（--no-auth 可关闭）}"
  log "[dry-run] 5) 启动容器 ${CONTAINER}: docker compose -f ${PREFIX}/docker-compose.yml up -d（无 compose 时回退 docker run）"
  log "[dry-run] 6) 等待 /health healthy（最多 90 秒），打印访问地址与 Token"
  log "[dry-run] 未执行任何改动。"
  exit 0
fi

# ---------------------------------------------------------------- 前置检查
command -v docker >/dev/null 2>&1 || die "未找到 docker，请先安装 Docker Engine（离线安装器不包含 Docker 本体）"
docker info >/dev/null 2>&1 || die "Docker 守护进程未运行（可尝试 systemctl start docker）"

host_arch="$(uname -m)"
case "$host_arch" in
  x86_64|amd64) host_arch="amd64" ;;
  aarch64|arm64) host_arch="arm64" ;;
esac
if [ "$host_arch" != "$ARCH" ] && [ "$FORCE" != "1" ]; then
  die "架构不匹配：安装包为 ${ARCH}，本机为 ${host_arch}（确认无误可加 --force，或换用对应架构安装包）"
fi

# 磁盘空间：镜像导入 + 运行需要 IMAGE_GB + 2GB
probe_dir="$PREFIX"
while [ ! -d "$probe_dir" ] && [ "$probe_dir" != "/" ]; do probe_dir="$(dirname "$probe_dir")"; done
avail_kb="$(df -Pk "$probe_dir" | awk 'NR==2 { print $4 }')"
need_kb="$(awk -v gb="$IMAGE_GB" 'BEGIN { printf "%d", (gb + 2) * 1024 * 1024 }')"
if [ -n "$avail_kb" ] && [ "$avail_kb" -lt "$need_kb" ]; then
  die "磁盘空间不足：$(awk -v kb="$avail_kb" 'BEGIN { printf "%.1f", kb/1024/1024 }')GB 可用，至少需要 $((need_kb / 1024 / 1024))GB（$probe_dir）"
fi

# 端口：若被其他容器占用则提示换端口（本产品自己的容器会被重建）
if docker ps --format '{{.Ports}}' | grep -q ":${PORT}->"; then
  if docker ps --format '{{.Names}}' | grep -qx "$CONTAINER"; then
    log "检测到已安装的 ${CONTAINER}（将重建容器，保留数据与配置）"
  else
    die "端口 ${PORT} 已被其他容器占用，请用 --port 指定其它端口"
  fi
fi

# ---------------------------------------------------------------- 导入镜像
if [ "$SKIP_LOAD" = "1" ] || docker image inspect "$IMAGE_TAG" >/dev/null 2>&1; then
  log "镜像已存在，跳过导入: ${IMAGE_TAG}"
else
  [ -f "$IMAGE_FILE" ] || die "缺少镜像文件: ${IMAGE_FILE}（已有镜像可加 --skip-load）"
  log "导入镜像 ${PACKAGE_IMAGE_TAG}（约 ${IMAGE_GB}GB，可能需要 1-3 分钟）..."
  docker load -i "$IMAGE_FILE"
fi
if ! docker image inspect "$IMAGE_TAG" >/dev/null 2>&1; then
  if docker image inspect "$PACKAGE_IMAGE_TAG" >/dev/null 2>&1; then
    docker tag "$PACKAGE_IMAGE_TAG" "$IMAGE_TAG"
  else
    die "镜像导入失败或 tag 不匹配: ${PACKAGE_IMAGE_TAG}"
  fi
fi
image_arch="$(docker image inspect --format '{{.Architecture}}' "$IMAGE_TAG" 2>/dev/null || echo unknown)"
if [ "$image_arch" != "unknown" ] && [ "$image_arch" != "$ARCH" ] && [ "$FORCE" != "1" ]; then
  die "镜像架构不匹配：镜像为 ${image_arch}，安装包为 ${ARCH}（请换用对应架构的安装包）"
fi

# ---------------------------------------------------------------- 目录与配置
mkdir -p "$PREFIX/data/uploads" "$PREFIX/backups"

if [ ! -f "$ENV_FILE" ]; then
  cp "$SCRIPT_DIR/.env.example" "$ENV_FILE"
  chmod 600 "$ENV_FILE" || true
  log "已创建 ${ENV_FILE}（请填写 LLM_API_KEY / LLM_BASE_URL / LLM_MODEL_NAME）"
else
  log "保留已有配置: ${ENV_FILE}"
fi

get_env() {
  grep "^$1=" "$2" 2>/dev/null | tail -n 1 | cut -d= -f2- || true
}

set_env() {
  key="$1"; value="$2"; file="$3"
  tmp="${file}.tmp.$$"
  grep -v "^${key}=" "$file" > "$tmp" || true
  printf '%s=%s\n' "$key" "$value" >> "$tmp"
  mv "$tmp" "$file"
}

set_env GRAPH_BACKEND local "$ENV_FILE"

generate_token() {
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -hex 24
    return 0
  fi
  if command -v od >/dev/null 2>&1; then
    od -A n -N 24 -tx1 /dev/urandom 2>/dev/null | tr -d ' \n'
    return 0
  fi
  return 1
}

existing_token="$(get_env MIROFISH_API_TOKEN "$ENV_FILE")"
GENERATED_TOKEN=""
if [ "$NO_AUTH" = "1" ]; then
  set_env MIROFISH_API_TOKEN "" "$ENV_FILE"
  log "已关闭 API Token 鉴权（--no-auth）"
elif [ -n "$TOKEN" ]; then
  set_env MIROFISH_API_TOKEN "$TOKEN" "$ENV_FILE"
else
  if [ -n "$existing_token" ]; then
    TOKEN="$existing_token"
  else
    TOKEN="$(generate_token || true)"
    [ -n "$TOKEN" ] || die "无法生成随机 API Token（缺少 openssl/od），请用 --token 指定"
    set_env MIROFISH_API_TOKEN "$TOKEN" "$ENV_FILE"
    GENERATED_TOKEN="$TOKEN"
    log "已生成随机 API Token 并写入 ${ENV_FILE}"
  fi
fi

# 渲染 compose 与运维脚本
sed -e "s|__VERSION__|${VERSION}|g" -e "s|__PORT__|${PORT}|g" -e "s|__PREFIX__|${PREFIX}|g" \
  "$SCRIPT_DIR/docker-compose.yml.tmpl" > "$PREFIX/docker-compose.yml"
sed -e "s|__VERSION__|${VERSION}|g" "$SCRIPT_DIR/verify.sh" > "$PREFIX/verify.sh"
sed -e "s|__VERSION__|${VERSION}|g" -e "s|__PREFIX__|${PREFIX}|g" "$SCRIPT_DIR/uninstall.sh" > "$PREFIX/uninstall.sh"
chmod +x "$PREFIX/verify.sh" "$PREFIX/uninstall.sh"

llm_key="$(get_env LLM_API_KEY "$ENV_FILE")"
if [ -z "$llm_key" ] || [ "$llm_key" = "your_api_key_here" ]; then
  log "提醒：${ENV_FILE} 里的 LLM_API_KEY 仍是占位值，离线演示可用，真实建图/模拟前请填写"
fi

if [ "$NO_START" = "1" ]; then
  log "--no-start：目录与镜像已就绪，未启动容器"
  exit 0
fi

# ---------------------------------------------------------------- 启动
docker rm -f "$CONTAINER" >/dev/null 2>&1 || true
if docker compose version >/dev/null 2>&1; then
  ( cd "$PREFIX" && docker compose -f docker-compose.yml up -d )
else
  log "未检测到 docker compose 插件，改用 docker run 启动"
  docker run -d --name "$CONTAINER" --restart unless-stopped \
    -p "${PORT}:5001" --env-file "$ENV_FILE" \
    -v "$PREFIX/data/uploads:/app/backend/uploads" "$IMAGE_TAG" >/dev/null
fi

log "等待服务就绪（最多 90 秒）..."
status="starting"
i=0
while [ "$i" -lt 90 ]; do
  status="$(docker inspect --format '{{.State.Health.Status}}' "$CONTAINER" 2>/dev/null || echo missing)"
  [ "$status" = "healthy" ] && break
  sleep 1
  i=$((i + 1))
done
if [ "$status" != "healthy" ]; then
  log "容器状态: ${status}；最近日志："
  docker logs --tail 30 "$CONTAINER" 2>&1 || true
  die "服务未在 90 秒内就绪（检查 ${ENV_FILE} 与 docker logs ${CONTAINER}）"
fi

printf '%s\n' "{\"version\":\"${VERSION}\",\"image\":\"${IMAGE_TAG}\",\"port\":${PORT},\"prefix\":\"${PREFIX}\",\"auth\":$([ "$NO_AUTH" = "1" ] && echo false || echo true)}" \
  > "$PREFIX/install.json"

health_summary="$(docker exec "$CONTAINER" python -c "import json,urllib.request; d=json.loads(urllib.request.urlopen('http://127.0.0.1:5001/health', timeout=5).read()); print('ready=%s backend=%s graphs=%s' % (d['ready'], d['graph_backend'], d['graph_db'].get('graphs')))" 2>/dev/null || echo "未取到 /health")"

log "安装完成 ✅"
log "访问地址: http://localhost:${PORT} （或 http://<本机IP>:${PORT}）"
log "安装目录: ${PREFIX}（数据在 ${PREFIX}/data/uploads）"
log "健康状态: ${health_summary}"
if [ "$NO_AUTH" != "1" ] && [ -n "$TOKEN" ]; then
  log "API Token: ${TOKEN}"
  log "  （前端页面会自动带上；直接调 API 用 Authorization: Bearer ${TOKEN}）"
  if [ -n "$GENERATED_TOKEN" ]; then log "  已写入 ${ENV_FILE} 的 MIROFISH_API_TOKEN；重新生成可编辑该文件后重跑 ./install.sh --skip-load"; fi
fi
log "下一步: 编辑 ${ENV_FILE} 填 LLM_API_KEY → 重跑 ./install.sh --skip-load；"
log "        验收: ${PREFIX}/verify.sh；备份: docker exec ${CONTAINER} python scripts/backup_local_graph.py backup --keep 7"
