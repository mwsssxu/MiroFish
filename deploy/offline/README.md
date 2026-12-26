# MiroFish 本地图谱后端 · 离线安装包 v__VERSION__ (__ARCH__)

> 无外网 Linux 主机一键安装：导入预构建镜像 → 生成配置与随机 Token → 启动容器 → 自检。
> 不需要 npm / uv / pip / 公网；目标机只需已装 Docker（含或不含 compose 插件均可）。
> 本包架构：**`__ARCH__`**（文件名带 `-__ARCH__`；amd64 与 arm64 各出一份包）。

## 前置条件

| 项 | 要求 |
|---|---|
| 操作系统 | Linux x86_64（用 `-amd64` 包）或 aarch64（用 `-arm64` 包），须与本包架构 `__ARCH__` 一致；macOS 仅用于演示 |
| Docker | Docker Engine ≥ 20.10 且守护进程运行；`docker compose` 插件可选（没有则用 `docker run`） |
| 磁盘 | ≥ __IMAGE_GB__ + 2 GB 可用（镜像导入 + 运行 + 备份） |
| 内存 | 最低 4GB，推荐 8GB（模拟子进程吃内存） |
| 网络 | 安装全程**不需要外网**；运行期只需能访问客户 LLM 网关（出站 443） |

## 安装（3 步）

```bash
tar -xzf mirofish-local-offering-__VERSION__-__ARCH__-offline-installer.tar.gz
cd mirofish-local-offering-__VERSION__
sudo ./install.sh            # 默认装到 /opt/mirofish、端口 8080、自动生成 API Token
# 可选：--prefix DIR --port N --token T --no-auth --dry-run --skip-load --no-start --force
```

安装完成后会打印访问地址与 API Token；编辑 `/opt/mirofish/.env` 填 `LLM_API_KEY`（及可选的
`EMBEDDING_MODEL` / `RERANK_MODEL`），再跑一次 `sudo ./install.sh --skip-load` 生效。

## 安装后自检

```bash
/opt/mirofish/verify.sh     # 容器健康 → /health 就绪 → 离线演示 22 项 → 备份 + 校验
```

## 升级

```bash
tar -xzf mirofish-local-offering-<新版本>-__ARCH__-offline-installer.tar.gz
cd mirofish-local-offering-<新版本>
sudo ./install.sh           # 保留 .env 与 data/，重建容器；--skip-load 可跳过已导入镜像
```

## 卸载

```bash
/opt/mirofish/uninstall.sh            # 停容器、删镜像，保留数据目录
/opt/mirofish/uninstall.sh --purge    # 连数据一起删
```

## 包内文件

| 文件 | 说明 |
|---|---|
| `install.sh` / `uninstall.sh` / `verify.sh` | 安装 / 卸载 / 自检 |
| `docker-compose.yml.tmpl` | 安装时渲染为 `<prefix>/docker-compose.yml` |
| `images/mirofish-local-__VERSION__.tar.gz` | 预构建生产镜像（`__ARCH__` 架构；前端 + 后端 + waitress），离线 `docker load` 后自动 tag 成 `mirofish-local:__VERSION__` |
| `.env.example` | 环境变量模板 |
| `docs/` | 对外方案 / 架构 / 交付包 / 离线安装说明 |
| `MANIFEST.json` / `checksums.sha256` | 全部文件 sha256 |
| `ACCEPTANCE.md` | 验收清单 |

## 说明与限制

- **API Token 在安装时生成并写入 `.env`**；后端把 Token 运行时注入首页 `window.__MIROFISH_TOKEN__`，
  前端无需重新构建即可带 Token 调用 API（`VITE_API_TOKEN` 仅在非离线镜像里用）。
- Token 是共享密钥（网关级防护），仅内网 / 反代后使用；外网暴露前需要账号登录体系（P9.2）。
- 单进程 / SQLite 单写者：一个实例一个数据卷；扩容用多实例（每实例独立卷）。
- 许可 **AGPL-3.0**：分发须提供完整对应源码（见在线交付包 / 仓库）。
- 备份 cron 示例：`10 3 * * * docker exec mirofish-local python scripts/backup_local_graph.py backup --keep 7 >> /var/log/mirofish-backup.log 2>&1`
