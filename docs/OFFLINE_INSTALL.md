# 离线安装器（P10）：安装即用

把对外交付包升级成**离线安装器**：目标机不需要外网、不需要 npm/uv/pip，只要已装 Docker，
解压 → `sudo ./install.sh` 一条命令，就得到可用的服务（健康检查通过、前端可开、API Token 已生成）。
支持 **amd64（x86_64）与 arm64（aarch64）两个架构**，按目标机架构各出一份包（P11）。

## 1. 两种包的分工

| | 在线交付包（P9，`docs/DELIVERY_PACKAGE.md`） | 离线安装包（P10，本文件） |
|---|---|---|
| 构建命令 | `python3 scripts/build_delivery_package.py` | `python3 scripts/build_offline_installer.py --build` |
| 产物 | `dist/mirofish-local-offering-<v>.tar.gz`（约 1.3MB） | `dist/mirofish-local-offering-<v>-<arch>-offline-installer.tar.gz`（约数百 MB） |
| 内容 | 源码 + 部署文件 + 文档 + 离线演示记录 | **预构建镜像** + 安装/卸载/自检脚本 + 文档 + 校验清单 |
| 目标机要求 | 有外网（或内网镜像源）能 `docker build` | **无外网**，只需 Docker（含或不含 compose 插件） |
| 使用 | `docker compose up -d --build` | `sudo ./install.sh`（导入镜像 → 生成配置与 Token → 启动 → 等待健康） |
| 前端 Token | 构建期 `VITE_API_TOKEN` 注入 | 安装时生成 → 后端**运行时注入**首页 `window.__MIROFISH_TOKEN__`，免重建 |

## 2. 前置条件（目标机）

| 项 | 要求 |
|---|---|
| 系统 | Linux x86_64（对应 `amd64` 包）或 aarch64（对应 `arm64` 包）；macOS 仅用于演示/验证 |
| Docker | Engine ≥ 20.10 且守护进程运行；`docker compose` 插件可选（缺失时安装器自动回退 `docker run`） |
| 磁盘 | 安装包镜像大小 + 2GB 可用（安装器会预检并在不足时中止） |
| 内存 | 最低 4GB，推荐 8GB |
| 网络 | 安装**不需要外网**；运行期只需出站 443 到客户 LLM 网关 |
| 其它 | `bash`、`gzip`、`od`、`sed`、`awk`（Linux 自带）；`openssl` 不需要（Token 用 `od /dev/urandom` 生成） |

安装器**不包含 Docker 本体**（不同发行版/离线仓库差异太大）；目标机没有 Docker 时需先装 Docker。

## 3. 构建（在有 Docker 的构建机）

```bash
python3 scripts/build_offline_installer.py --build                 # 本机架构（docker server arch），镜像不存在时构建
python3 scripts/build_offline_installer.py --arch amd64 --build    # 出 amd64 包（本机非 amd64 时自动 buildx --platform linux/amd64）
python3 scripts/build_offline_installer.py --arch arm64 --build
python3 scripts/build_offline_installer.py --arch all --build      # 两个架构各出一包
python3 scripts/build_offline_installer.py --image mirofish-local:p9 --version 0.1.0   # 复用已有同架构镜像
python3 scripts/build_offline_installer.py --skip-image            # 只打脚本壳（测试/预演，不含镜像 tar）
```

- **交叉架构构建**：需要 `docker buildx`（Docker Desktop 自带）与 QEMU binfmt（`docker run --platform linux/amd64 alpine uname -m` 能出 `x86_64` 即可）。
  `Dockerfile.prod` 的前端阶段用 `FROM --platform=$BUILDPLATFORM node:20-bookworm-slim`，交叉构建时 Node 走构建机原生、不走 QEMU；
  Python 依赖在目标架构下 `uv sync`（amd64 的 psutil 有 manylinux wheel，不需要编译）。
- 镜像 tag 约定：包内镜像 tag 为 `mirofish-local:<version>-<arch>`（避免与构建机上另一架构的同版本镜像撞 tag）；
  安装器 `docker load` 后自动 `docker tag` 成 `mirofish-local:<version>` 并校验镜像架构与安装包一致。
- 国内网络加速：`UV_DEFAULT_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple python3 scripts/build_offline_installer.py --arch amd64 --build`
  （构建器会以 `--build-arg UV_DEFAULT_INDEX=…` 传给 Dockerfile；实测 PyPI 直连约 1.2MB/s，清华源约 9.7MB/s，amd64 首次构建从 ~20 分钟降到 ~6 分钟）。
- 打包方式：`docker save <tag> | gzip -1`，包名带架构（`-amd64` / `-arm64`）。
- 依赖瘦身：`backend/pyproject.toml` 把 `torch==2.9.1` 钉在 **pytorch-cpu 索引**（`[[tool.uv.index]] pytorch-cpu` + `[tool.uv.sources]`）。
  本应用不跑 GPU（LLM 走网关），若不钉则 linux/amd64 会拖进 ~2GB nvidia CUDA wheel（镜像 ~8GB、安装包 ~3GB）；钉 CPU 版后 amd64 镜像 1.88GB、离线安装包约 398MB（arm64：镜像 1.57GB、安装包约 313MB）。
- 产物：`dist/mirofish-local-offering-<version>-<arch>-offline-installer.tar.gz`（arm64 ≈ 313MB，amd64 ≈ 398MB）。
- 包内 `MANIFEST.json` 列出全部文件 sha256（含镜像 tar.gz），并附 `checksums.sha256`。

## 4. 安装（目标机，3 步）

```bash
tar -xzf mirofish-local-offering-<v>-<arch>-offline-installer.tar.gz
cd mirofish-local-offering-<v>
sudo ./install.sh
```

> 安装包文件名带架构（`-amd64` / `-arm64`），解压后的目录名不带架构；`./install.sh --dry-run` 第一行会显示包架构与本机架构。

`install.sh` 做的事（6 步）：

1. **前置检查**：`docker` 存在且守护进程运行、架构匹配（不匹配报错，可 `--force`）、磁盘 ≥ 镜像大小 + 2GB、端口未被其它容器占用。
2. **导入镜像**：`docker load -i images/mirofish-local-<v>.tar.gz`（镜像已存在或 `--skip-load` 时跳过）。
3. **准备目录**：`<prefix>/data/uploads`、`<prefix>/backups`、`.env`（从 `.env.example` 复制，已存在则保留）、`docker-compose.yml`（按端口/前缀渲染）。
4. **API Token**：默认用 `od /dev/urandom` 生成 48 位十六进制 Token 写入 `.env` 的 `MIROFISH_API_TOKEN`；`--token T` 指定；`--no-auth` 关闭鉴权。
5. **启动**：`docker compose up -d`（无 compose 插件则 `docker run -d` 同参数），`--no-start` 可只准备不启动。
6. **等待就绪**：轮询容器 `HEALTHCHECK` 到 `healthy`（最多 90 秒），失败时打印最近日志；成功后打印访问地址、安装目录、Token、`/health` 摘要，并写 `<prefix>/install.json`。

| 参数 | 说明 |
|---|---|
| `--prefix DIR` | 安装目录（默认 `/opt/mirofish`，或环境变量 `MIROFISH_HOME`） |
| `--port N` | 对外端口（默认 8080） |
| `--token T` / `--no-auth` | 指定 Token / 关闭鉴权（仅限隔离内网） |
| `--dry-run` | 只打印 6 步计划，不做任何改动 |
| `--skip-load` | 跳过镜像导入（升级或改完 `.env` 重启时用） |
| `--no-start` | 只准备目录与镜像 |
| `--force` | 忽略架构不匹配 |

安装后：编辑 `<prefix>/.env` 填 `LLM_API_KEY`（以及可选的 `EMBEDDING_MODEL` / `RERANK_MODEL`），
重跑 `sudo ./install.sh --skip-load` 生效。

## 5. 前端 Token 的运行时注入（离线安装器的关键点）

离线镜像在构建时**没有** `VITE_API_TOKEN`（否则每换一次 Token 就要重建镜像/前端）。做法：

- 后端托管 `index.html` 时，如果环境里有 `MIROFISH_API_TOKEN`，把第一个 Token 注入
  `<script>window.__MIROFISH_TOKEN__="…"</script>`（`app/__init__.py` 的 `render_index`，`Cache-Control: no-store`）。
- 前端 axios 取 Token 顺序：`window.__MIROFISH_TOKEN__` → `import.meta.env.VITE_API_TOKEN`（在线镜像用）。
- 因此安装器生成 Token → 写 `.env` → 重启容器即生效，浏览器打开页面自动带 Token，不用重新构建。

安全边界：注入到 HTML 的 Token 与构建期注入等价（能打开页面的人可见），属于网关级防护；
对外暴露前仍需 P9.2 的账号登录体系。

## 6. 自检 / 升级 / 卸载 / 备份

```bash
/opt/mirofish/verify.sh                 # ① 容器 healthy ② /health ready ③ 离线演示 22 项 ④ 备份+校验
sudo ./install.sh                       # 升级：保留 .env 与 data/，重建容器（新镜像）
/opt/mirofish/uninstall.sh              # 停容器删镜像，保留数据
/opt/mirofish/uninstall.sh --purge      # 连数据目录一起删

# 每日备份 cron
10 3 * * * docker exec mirofish-local python scripts/backup_local_graph.py backup --keep 7 >> /var/log/mirofish-backup.log 2>&1
```

## 7. 故障排查

| 现象 | 原因 / 处理 |
|---|---|
| `架构不匹配：安装包为 arm64，本机为 amd64` | 换对应架构的安装包（构建机 `--arch amd64` / `--arch all`）；确认无误可 `--force` |
| `镜像架构不匹配：镜像为 arm64，安装包为 amd64` | 包内镜像与包架构不一致（拿错镜像或手工 `--image` 了另一架构）→ 用 `--build` 重新出包 |
| 交叉构建报 `exec format error` / `buildx` 不可用 | 构建机需 buildx + QEMU binfmt（Docker Desktop 默认带；Linux 上 `docker run --privileged --rm tonistiigi/binfmt --install amd64`） |
| `未找到 docker` / `Docker 守护进程未运行` | 先装/启动 Docker（`systemctl start docker`）；安装器不包含 Docker 本体 |
| `端口 8080 已被其他容器占用` | `--port 8081` 换端口 |
| `磁盘空间不足` | 清理磁盘，或 `--skip-load`（已导入过镜像时） |
| 等待就绪超时 | `docker logs --tail 30 mirofish-local`；常见是 `.env` 里 `LLM_API_KEY` 为空（`/health` 会 503 并给出 `config_errors`） |
| 页面打开但接口 401 | 确认 `.env` 的 `MIROFISH_API_TOKEN` 非空且容器已重启（`./install.sh --skip-load`）；看首页是否含 `__MIROFISH_TOKEN__` |
| 没有 `docker compose` 插件 | 安装器自动回退 `docker run`；行为一致（端口/卷/健康检查/重启策略相同） |

## 8. 已知限制

- 安装器按架构出包（`-arm64` / `-amd64` 各一份，各含对应架构镜像），不提供多架构合一 tar；构建机可用 `--arch all` 一次出两份。
- arm64 镜像仍需 gcc 编译 psutil（PyPI 无 aarch64 wheel），amd64 有 wheel 直接跳过 apt。
- 单进程 + SQLite 单写者：一个实例一个数据卷；扩容用多实例。
- Token 为共享密钥（非账号体系）；外网暴露前需 P9.2。
- 许可 **AGPL-3.0**：离线分发同样须提供完整对应源码（在线交付包 / 仓库）。
