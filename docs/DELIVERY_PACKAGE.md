# 可演示的对外交付包（P9 收尾）

把本地图谱后端的对外方案打包成**一个 tar.gz**：源码快照 + 生产部署文件 + 文档 + 离线演示脚本/记录 +
验收清单 + MANIFEST（全部文件 sha256）。交付时给客户这一份即可，离线可演示、联网可验收。

## 1. 怎么生成

```bash
# 仓库根目录
python3 scripts/build_delivery_package.py                       # → dist/mirofish-local-offering-<version>.tar.gz
python3 scripts/build_delivery_package.py --version 0.1.0       # 指定版本
python3 scripts/build_delivery_package.py --skip-demo           # 不跑离线演示（不带 transcript）
python3 scripts/build_delivery_package.py --with-image          # 额外 docker save 镜像（约 1.5GB）
```

产物：

| 文件 | 说明 |
|---|---|
| `dist/mirofish-local-offering-<version>.tar.gz` | 交付包（约 1.3MB，不含镜像） |
| `dist/mirofish-local-offering-<version>.tar.gz.sha256` | 包体校验（在 `dist/` 下执行 `shasum -a 256 -c mirofish-local-offering-<version>.tar.gz.sha256`） |

构建时会自动跑一次离线演示（`demo_local_offering.py`）并把记录写进包内 `demo/transcript.md`；
演示失败会直接中止构建——**不能演示的包不允许出包**。

## 2. 包内结构

```
mirofish-local-offering-<version>/
├── README.md                  交付包说明 + 5 分钟演示步骤
├── ACCEPTANCE.md              客户侧验收清单（13 项：命令 + 期望）
├── VERSION / MANIFEST.json    版本 + 全部文件 sha256/大小 + git 提交 + 演示结果
├── Dockerfile.prod            多阶段生产镜像（Node 构建前端 → gcc 阶段装 .venv → Python 运行时）
├── docker-compose.prod.yml    单容器 + 卷 ./data/uploads + healthcheck + 8080:5001
├── .env.example               环境变量模板（LLM / embedding / rerank / API Token）
├── docs/
│   ├── OFFERING_LOCAL_BACKEND.md   对外方案（客户/形态/差距/硬件/成本/合规/里程碑）
│   ├── LOCAL_GRAPH_BACKEND.md      架构与实现（P0–P9）
│   └── DELIVERY_PACKAGE.md         本文件
├── demo/transcript.md         构建时的离线演示记录（22 项检查）
├── backend/                   后端源码 + 脚本（demo / validate / backup）+ 测试
├── frontend/ locales/         前端源码与多语言（不含 node_modules / dist）
└── scripts/                   交付包构建脚本
```

**不含**：`.git`、`node_modules`、`.venv`、`uploads/`、`dist/`、`data/`、`.env`、截图资源（`static/`）。
`.env` 永不入包（`.env.example` 只有占位）。

## 3. 演示（客户侧，5 分钟）

Docker 路径（推荐）：

```bash
cp .env.example .env                    # 填 LLM_API_KEY / LLM_BASE_URL / LLM_MODEL_NAME；
                                        # 对外部署建议设 MIROFISH_API_TOKEN=<随机长串>
docker compose -f docker-compose.prod.yml up -d --build
curl -fsS http://127.0.0.1:8080/health  # ready: true

# 离线演示（容器内，不联网、不耗 token，22 项检查，约 3 秒）
docker exec mirofish-local python scripts/demo_local_offering.py --work-dir /tmp/mirofish-demo

# 真实网关验收（30 项）
docker exec mirofish-local python scripts/validate_local_graph_backend.py

# 备份 / 校验 / 恢复
docker exec mirofish-local python scripts/backup_local_graph.py backup --keep 7
docker exec mirofish-local python scripts/backup_local_graph.py verify uploads/backups/local_graph-<ts>.sqlite3
```

无 Docker 路径（评审/开发）：

```bash
cd backend && uv sync
uv run python scripts/demo_local_offering.py            # 离线演示
uv run python scripts/demo_local_offering.py --live     # 真实网关验收（需 .env）
uv run python scripts/demo_local_offering.py --live --with-simulation --max-rounds 1
```

### 离线演示覆盖的 7 步（`backend/scripts/demo_local_offering.py`）

1. `/health` 就绪检查：HTTP 200、`ready=true`、`graph_backend=local`、`graph_db.ok=true`、`auth_required=true`
2. API Token 鉴权：无 Token `/api/*` → 401；`Authorization: Bearer <token>` → 200；`/health` 免鉴权
3. 前端 SPA 同源托管：`GET /` 与深链 `/projects/demo` 均返回 index（无 `frontend/dist` 时自动跳过）
4. 建图（真实 HTTP API）：`POST /api/graph/build` → 轮询 `/api/graph/task/<id>` → `GET /api/graph/data/<graph_id>`（3 节点 / 2 边 / 本体类型生效）
5. 实体接口：`GET /api/simulation/entities/<graph_id>?enrich=false` → 3 个实体
6. 检索：FTS5 命中「澜舟科技」、向量命中「周岚」（首席执行官）
7. 备份 / 校验 / 恢复：备份 + manifest → verify 通过 → 篡改 manifest 被拒 → 恢复后行数一致

离线演示用注入的确定性抽取器与 2 维玩具向量器（不调用 LLM / embedding 网关），
走的是**同一套 Flask 应用与 HTTP 路由**，只替换 `LocalGraphStore` 的抽取/向量回调；
所有临时文件写在工作目录（默认 `mkdtemp`），不碰仓库 `uploads/`。

### 真实网关演示（`--live`）

- 图谱验收：`validate_local_graph_backend.py`（9 阶段 30 项，实测 30/30，约 39s）
- 完整模拟（加 `--with-simulation`）：`validate_local_simulation_e2e.py --max-rounds 1 --platform parallel`（8 阶段 23 项，实测 23/23，约 210s）

## 4. 验收与排障

- 客户侧 13 项验收见包内 `ACCEPTANCE.md`（对应方案 §5 验收清单）。
- 包完整性：`cd dist && shasum -a 256 -c mirofish-local-offering-<version>.tar.gz.sha256`；
  包内 `MANIFEST.json` 列了每个文件的 sha256/大小，可逐个核对。
- 常见问题：
  - `/health` 返回 503：看 `config_errors`（常见是缺 `LLM_API_KEY`）或 `graph_db.ok=false`（卷权限/路径）。
  - 前端 401：确认 `.env` 里的 `MIROFISH_API_TOKEN` 与镜像构建参数一致（compose 已把同名变量传给 `VITE_API_TOKEN`）。
  - 镜像在 arm64 上构建：`Dockerfile.prod` 的 python-deps 阶段带 gcc（psutil 需源码编译），运行镜像不含 gcc。
  - 容器内离线演示找不到前端：镜像里 `FRONTEND_DIST=/app/frontend/dist`，用镜像自带 dist 即可。


## 5. 离线安装器（P10）

目标机无外网时用离线安装器：预构建镜像（`docker save` + gzip）+ 一条命令 `install.sh` 完成导入镜像、
生成配置与随机 Token、启动容器、等待健康检查。详见 [`docs/OFFLINE_INSTALL.md`](OFFLINE_INSTALL.md)。

```bash
python3 scripts/build_offline_installer.py --build
# → dist/mirofish-local-offering-<version>-<arch>-offline-installer.tar.gz
# 目标机：tar -xzf … && cd mirofish-local-offering-<version> && sudo ./install.sh
```
