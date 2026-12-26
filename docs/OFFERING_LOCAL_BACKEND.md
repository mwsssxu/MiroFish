# MiroFish 本地图谱后端 · 对外提供方案（P9）

> 结论先行：**首发形态选「私有化单实例授权 + 年度运维包」**——单容器 Docker 交付，数据不出域、客户自备 LLM key、按实例/年报价。P9.1 已把对外必需的 4 项基础能力做进仓库（API Token 鉴权、`/health` 就绪检查、SQLite 在线备份/校验/恢复、生产镜像 + 前端同源托管）。**还没到能签 SLA 的程度**：缺账号登录体系、多租户、审计、配额限流、OpenAPI（见 §4）。
>
> 合规红线：本仓库是 **AGPL-3.0**。私有化分发须随包提供完整对应源码；做 SaaS 前先过法务，不要先承诺闭源商业授权（见 §8）。

---

## 1. 谁付费、为什么现在

| 场景 | 客户画像 | 为什么被忽略 | 谁付费 | 最小验证动作 | 失败成本 |
|---|---|---|---|---|---|
| **A 数据不出域**（政企 / 能源 / 制造配套） | 文档不能上 Zep 云，已有内部 LLM 网关 | 以为「不用 Zep 就要重写整套图谱服务」 | 信息化 / 数字化项目预算 | 拿 1 份脱敏文档跑完整链路（ontology → 建图 → 模拟 → 报告），半天 | 1 人日演示成本 |
| **B 成本敏感的小团队** | Zep 免费额度不够、付费超预算 | 以为只有 SaaS 一条路 | 业务部门 / 个人报销 | 用 `validate_local_graph_backend.py` 实测自己的用量与月成本 | 低（脚本自动化） |
| **C 集成商 / 私有化交付商** | 给客户交付 AI 应用，需要可打包的图谱组件 | 组件必须离线 / 内网可装 | 集成商按项目批量采购 | 给对方 Docker 镜像 + 备份脚本 + 一页 API 说明，装一次 | 中（需约定二开与授权边界） |

**不做的场景**：要求公网多租户自助注册的 SaaS、要求账号协作与权限分级的团队版——这两类要等 P9.2/P9.3，用共享 Token 硬上会踩合规与安全。

---

## 2. 形态对比与推荐

| 形态 | 隔离方式 | 交付物 | 需补能力 | 交付周期 | 风险 |
|---|---|---|---|---|---|
| **私有化单实例授权（推荐）** | 一客户一实例一 SQLite | 镜像 + compose + 脚本 + 文档 | 无（P9.1 已备） | 1–2 天/实例 | 单机上限、需客户自备 LLM |
| 私有化多实例托管（客户机房 K8s） | 每实例独立卷 | Helm/清单 + 运维手册 | Helm chart、观测 | 2–3 周 | 客户 K8s 差异大 |
| 托管 SaaS 多租户 | 租户维度（待做） | 平台 | 登录、租户隔离、配额计费、审计 | 2–3 个月 | 架构改造 + AGPL 法务 |
| 纯图谱后端 API 服务 | 每租户一库 | API 服务 | OpenAPI、SDK、配额 | 3–4 周 | 与 Zep 正面竞争，价值弱 |
| 嵌入 SDK（库） | 进程内 | pip 包 | 稳定接口、版本兼容 | 3–4 周 | 被上游 API 变更拖累 |

**推荐理由（3 条）**：① 现有架构天然是单进程 + 单文件库，单实例隔离零改造；② 私有化能把「数据不出域」变成可验证的卖点（备份/恢复/审计都在客户侧）；③ 报价简单，成本可闭合（§7）。

**推荐会反转的条件**：客户明确要「多人账号 + 公网访问 + 按月订阅」→ 直接走 P9.3 SaaS；客户已在用 Zep / Neo4j 云且有预算 → 卖 Zep 版 + 托管，不硬推本地后端。

### 自建 vs 第三方（具体平台名）

| 方案 | 数据位置 | 中文全文检索 | 运维负担 | 许可/成本 | 适用 |
|---|---|---|---|---|---|
| **本方案**：SQLite + FTS5(trigram) + 向量 + RRF + 可选 rerank | 客户侧单文件 | 原生（trigram，≥3 字；短词走 LIKE + 名字兜底） | 低（单容器 + 备份脚本） | AGPL-3.0；自建无授权费 | 单机、私有化、中小规模 |
| Zep Cloud（原实现） | 第三方云 | 服务端混合检索 | 无 | 商业按 credit 计费 | 想省运维、数据可出域 |
| Neo4j AuraDB（托管） | 第三方云 | 需自建全文索引 | 低 | 商业订阅 | 图查询复杂、需要 Cypher |
| Neo4j / Memgraph / NebulaGraph 自建 | 客户侧 | 需配全文索引（中文分词） | 中高（独立服务 + 备份） | 社区版/商业版混合 | 大规模图、多团队共用 |
| Kuzu（嵌入式图库） | 客户侧单文件 | 有限 | 低 | MIT | 嵌入式分析，检索能力弱 |
| Apache AGE（PostgreSQL 扩展） | 客户侧 | PG 全文检索 | 中 | Apache-2.0 | 已有 PG 且要图查询 |

---

## 3. 对外交付架构与部署

```
客户内网
┌──────────────────────────── 单台 4C8G / 8C16G ────────────────────────────┐
│  [可选] nginx / 网关（TLS、IP 白名单、限流）                               │
│            │  :8080                                                       │
│  ┌─────────▼───────────────────────────────────────────────────────────┐  │
│  │ mirofish-local 容器（waitress 单进程 8 线程）                         │  │
│  │  ├─ Flask API /api/*（MIROFISH_API_TOKEN 鉴权）                       │  │
│  │  ├─ 前端静态（frontend/dist，SPA 回退）                               │  │
│  │  ├─ LocalGraphStore → /app/backend/uploads/graphs/local_graph.sqlite3│  │
│  │  └─ OASIS 模拟子进程（本机）                                          │  │
│  └─────────┬──────────────────────────────┬────────────────────────────┘  │
│            │ 卷 ./data/uploads             │ 出站 443                      │
│            ▼                              ▼                              │
│   备份：scripts/backup_local_graph.py    客户 LLM 网关（LLM/EMBEDDING/RERANK）│
│   cron 每日 + 保留 7 份                                                    │
└───────────────────────────────────────────────────────────────────────────┘
```

### 部署步骤（5 条命令）

> 目标机无外网时用离线安装器：`tar -xzf mirofish-local-offering-<v>-<arch>-offline-installer.tar.gz && cd mirofish-local-offering-<v> && sudo ./install.sh`（详见 `docs/OFFLINE_INSTALL.md`）。

```bash
cp .env.example .env            # 填 LLM_API_KEY / LLM_BASE_URL / LLM_MODEL_NAME；
                                # 对外部署建议设 MIROFISH_API_TOKEN=<随机长串>
docker compose -f docker-compose.prod.yml up -d --build
curl -fsS http://127.0.0.1:8080/health | python3 -m json.tool   # ready=true
# 前端：http://<host>:8080  （同源 /api，无需另起前端服务）
# 验收（可选，需真实网关）：docker exec mirofish-local python scripts/validate_local_graph_backend.py
```

- 镜像：`Dockerfile.prod`（多阶段：Node 构建前端 → 带 gcc 的 python-deps 装 `.venv` → Python 运行时 + waitress）；`backend/run_prod.py` 为生产入口；实测镜像约 1.6GB（arm64），运行时不含 gcc。
- 运行镜像必须带根目录 `locales/`（`app/utils/locale.py` 读取 `../locales/languages.json`），Dockerfile 已 `COPY locales /app/locales`。
- **单进程是硬要求**：`LocalGraphStore` 的 SQLite 连接/缓存与 `SimulationRunner` 运行态都在进程内，**不要加 worker**（`waitress --threads` 或 `gunicorn -w 1 --threads 8`）。
- 鉴权：设 `MIROFISH_API_TOKEN`（可逗号分隔多个）；`/health` 与 CORS 预检免鉴权；前端用构建参数 `VITE_API_TOKEN` 携带（compose 已透传）。
- 前端同源：`FRONTEND_DIST` 指向 `frontend/dist`；不存在 dist 时自动不注册静态路由（开发模式不受影响）。
- 数据卷：`./data/uploads → /app/backend/uploads`（图谱库、项目文件、模拟产物、报告、备份都在这里）。

### 备份 / 恢复 runbook

```bash
# 每日备份（cron 示例：每天 03:10，保留 7 份）
10 3 * * * cd /opt/mirofish && docker exec mirofish-local python scripts/backup_local_graph.py backup --keep 7 >> /var/log/mirofish-backup.log 2>&1

# 校验（备份完整性 + manifest 的 sha256/行数）
docker exec mirofish-local python scripts/backup_local_graph.py verify uploads/backups/local_graph-<时间戳>.sqlite3

# 恢复（先自动备份当前库为 <db>.pre-restore-<时间戳>.sqlite3，需 --yes）
docker compose -f docker-compose.prod.yml stop
docker run --rm -v "$PWD/data/uploads:/app/backend/uploads" mirofish-local:p9 \
  python scripts/backup_local_graph.py restore uploads/backups/local_graph-<时间戳>.sqlite3 --yes
docker compose -f docker-compose.prod.yml start
```

- 备份走 sqlite 在线备份 API（WAL 下安全，不停服）；manifest 记录 sha256、大小、各表行数、`integrity_check`。
- 恢复前会校验备份；恢复后删除不匹配的 `-wal/-shm`。
- **恢复演练每季度至少 1 次**：未演练 = 未备份。

### 升级步骤

1. 备份（上面第一条命令）。
2. 替换镜像版本并 `docker compose -f docker-compose.prod.yml up -d --build`（数据卷不动）。
3. 看 `/health` 的 `ready=true` 与 `graph_db` 行数，再跑一次验收脚本。

---

## 4. 能力现状 vs 对外必需（差距矩阵）

| 能力 | 现状 | P9.1 | 下一步 |
|---|---|---|---|
| 本地图谱后端（建图/检索/写回/报告） | P0–P8 完成，253+12 测试、真实网关验收 30/30 与 23/23 | — | 维护 |
| **API 鉴权** | 共享 Token（`MIROFISH_API_TOKEN`，Bearer / X-API-Key，时序安全比较） | ✅ | P9.2：账号登录（本地账号或 OIDC）+ RBAC |
| **健康/就绪检查** | `/health`：`ready`、后端、DB 行数、配置缺失、`auth_required`；不泄露密钥 | ✅ | P9.2：Prometheus metrics |
| **备份/校验/恢复** | `scripts/backup_local_graph.py`（backup/verify/restore + manifest + 轮转） | ✅ | P9.2：定时编排与演练脚本 |
| **生产部署** | `Dockerfile.prod` + `docker-compose.prod.yml` + `run_prod.py`（waitress 单进程）+ 前端同源托管 | ✅ | P9.2：TLS 反代样例、Helm chart |
| 多租户 | 单实例单租户（靠部署隔离） | — | P9.3：tenant 维度改造（project/simulation/report/graph） |
| 配额 / 限流 | 无 | — | P9.2 |
| 审计日志 | 仅文件日志（`backend/logs/`） | — | P9.2：操作审计（谁在何时建图/删图/生成报告） |
| OpenAPI / SDK | 无（有 README + 两份 docs） | — | P9.2 |
| 许可合规 | AGPL-3.0（见 §8） | — | 法务评估；私有化随包提供源码 |

---

## 5. 交付物清单

| 类别 | 文件 |
|---|---|
| 镜像与编排 | `Dockerfile.prod`、`docker-compose.prod.yml`、`backend/run_prod.py`、`backend/wsgi.py` |
| 对外能力代码 | `backend/app/utils/auth.py`、`backend/app/api/system.py`、`app/__init__.py`（健康检查 + 前端托管）、`LocalGraphStore.stats()` |
| 运维脚本 | `backend/scripts/backup_local_graph.py`、`validate_local_graph_backend.py`、`validate_local_simulation_e2e.py` |
| 演示 | `backend/scripts/demo_local_offering.py`（离线 22 项检查 / `--live` 真实网关验收） |
| 交付包 | `scripts/build_delivery_package.py` → `dist/mirofish-local-offering-<version>.tar.gz`（源码 + 部署 + 文档 + 演示记录 + 验收清单 + MANIFEST），说明见 `docs/DELIVERY_PACKAGE.md` |
| 离线安装器 | `scripts/build_offline_installer.py` + `deploy/offline/{install.sh,uninstall.sh,verify.sh}` → `dist/mirofish-local-offering-<version>-<arch>-offline-installer.tar.gz`（**amd64 / arm64 各一份**，预构建镜像 + 一条命令安装/卸载/自检，目标机无需外网），说明见 `docs/OFFLINE_INSTALL.md` |
| 文档 | 本文件、`docs/LOCAL_GRAPH_BACKEND.md`（架构与实现）、`docs/DELIVERY_PACKAGE.md`、README 部署段、`.env.example` |
| 测试 | `backend/tests/test_auth_and_health.py`、`backend/tests/test_backup_script.py`、`backend/tests/test_demo_and_package.py` |

**客户侧验收清单**：`/health` `ready=true` → 浏览器打开前端 → 未带 Token 的 `/api/*` 返回 401、带 Token 200 → 备份 → 校验 → 恢复演练 → 建图 → 模拟 → 报告全链路（真实 LLM 网关）。

---

## 6. 硬件与资源清单

| 档位 | 配置 | 适用 | 备注 |
|---|---|---|---|
| 最低 | 2C4G / 20GB SSD | 演示、单项目、并发 1 个模拟 | 前端 1.3MB、后端依赖约 1GB 镜像 |
| 推荐 | 4C8G / 100GB SSD | 10 个项目、文档 ≤ 5MB、并发 1–2 个模拟 | 模拟子进程吃 CPU/内存（每个 1–2GB） |
| 高配 | 8C16G / 200GB SSD | 30+ 项目、并发 3 个模拟 | 仍单实例（SQLite 单写者），扩容靠多实例 |

- **存储估算**（保守）：图谱库 = 节点数 ×（4KB 向量 + 1KB 行与 FTS）+ 边数 ×（4KB 向量 + 0.6KB 行）；1000 节点 + 3000 边 ≈ 20MB。模拟产物（OASIS DB、动作日志）与报告：每轮模拟约 1–3MB。备份空间 = 库大小 × 保留份数（默认 7）。
- **网络**：仅需出站 443 到客户 LLM 网关（LLM / embedding / rerank）；不需要入站公网（内网 + 反代）。
- **采购标准（建议写进合同/验收）**：CPU ≥ 4 核、内存 ≥ 8GB、SSD ≥ 100GB、Docker ≥ 24、能访问客户 LLM 网关、可配置每日备份 cron 与异地拷贝。

---

## 7. 成本与定价（保守口径，逐项加总）

口径：**单实例 / 年**；LLM token 由客户自付（或代采加 10% 服务费）；人力按 ¥2000/人日（可按当地行情替换）。

| 成本项 | 计算 | 年成本 |
|---|---|---|
| 首次部署（1 人日远程 + 0.5 人日验收） | 1.5 × ¥2000 | ¥3,000（一次性） |
| 远程支持（2 次/月 × 0.5 人日 × 12） | 12 × 0.5 × ¥2000 | ¥12,000 |
| 版本升级（2 次/年 × 0.5 人日） | 1 × ¥2000 | ¥2,000 |
| 直接成本合计 | — | **≈ ¥17,000/年**（首年含部署 ≈ ¥20,000） |

- **建议报价**：首年 **¥68,000/实例**（含部署与验收）；第 2 年起 **¥12,000/年** 运维（授权续期另议）。按上表直接成本，**1 个实例授权即可覆盖直接成本**（毛利 ≈ 70%+，未计销售与获客）。
- **与 Zep 云的对比**：不写死数字——Zep 按 credit 计费，随建图 chunk 数与检索次数变化。对比时用客户真实用量跑 `validate_local_graph_backend.py`（输出 episode / 节点 / 边数），按 Zep 官方计价器算出月费，再与本方案「实例授权 + 客户自付 token」并列。
- **折扣与反转**：集成商 ≥5 实例可给 40–50% 折扣（边际成本只有支持工时）；客户要求 SaaS 按月订阅 → 不走本报价，转 P9.3。
- **不按 token 加价**：token 成本不可控，转嫁给客户（自备 key）才能让报价可预期。

---

## 8. 风险与合规

| 风险 | 说明 | 缓解 |
|---|---|---|
| **AGPL-3.0 许可** | 仓库为 AGPL-3.0（`LICENSE`、`pyproject.toml`）。私有化分发须提供完整对应源码；**网络服务（SaaS）也触发源码提供义务** | 私有化随包给源码与构建脚本；SaaS 前先过法务；不要承诺「闭源商业授权」除非另行取得授权 |
| 单进程 / SQLite 单写者 | 不能横向加 worker；并发建图/写回串行 | 单实例并发模拟 ≤2；扩容用多实例（每实例独立卷） |
| 共享 Token ≠ 账号体系 | Token 泄露 = 全权限 | 仅内网/反代后使用；外网暴露前必须上 P9.2 登录体系；定期轮换 |
| LLM 供应商依赖 | 客户网关不可用 → 建图/模拟失败 | 客户自备 key + 预算告警；`/health` 暴露 `llm_configured` |
| 备份未演练 | 「有备份」不等于「能恢复」 | 每季度恢复演练；`verify` 校验 sha256/行数/完整性 |
| 数据出域 | 文档、图谱、模拟产物都在客户侧；只有发往客户 LLM 网关的文本 | 合同写明数据流向；提供内网部署说明 |
| 前端 Token 打进构建产物 | `VITE_API_TOKEN` 编译进 JS，页面可读 | 仅作网关级防护；对外暴露前用 P9.2 登录体系替代 |

---

## 9. 里程碑

| 阶段 | 目标 | 关键动作 | 完成信号 |
|---|---|---|---|
| **P9.1** | 最小可交付的私有化方案 | 鉴权、`/health`、备份/恢复、生产镜像 + 前端托管、方案文档、可演示交付包 | 265 tests passed；waitress 本地冒烟（/health 200、SPA 200、无 token 401 / 有 token 200）；`docker build -f Dockerfile.prod` 成功，容器实测 `/health` ready、SPA 200、401/200、healthcheck `healthy`（镜像 1.57GB，arm64） |
| **P10** | 离线安装器（安装即用） | 预构建镜像打包（docker save+gzip）、`install.sh`/`uninstall.sh`/`verify.sh`、Token 运行时注入（免重建前端）、安装器验收清单 | 真实安装实测：无外网安装 → 容器 healthy、`/health` ready、首页含 `__MIROFISH_TOKEN__`、401/200、离线演示 22/22、`verify.sh` 全过、重跑幂等、`uninstall.sh` 清理干净 |
| **P11（本次）** | 离线安装器支持 amd64 | 构建器 `--arch amd64|arm64|all` + `Dockerfile.prod` 前端阶段 `$BUILDPLATFORM` 交叉构建；镜像 tag `mirofish-local:<v>-<arch>` 载入后自动 tag 成正 canonical 并校验架构；卸载清理双 tag | `--arch amd64 --build` 出包（amd64 镜像 1.88GB / 包 398MB，arm64 1.57GB / 包 313MB）；amd64 镜像在 QEMU 下实测：安装（docker load→tag→healthy）、`/health` ready、Token 注入、401/200、离线演示 22/22、`verify.sh` 通过；arm64 包同流程回归通过；torch 钉 CPU 版避免 amd64 拖入 nvidia CUDA wheel |
| **P9.2** | 可签 SLA、可对外暴露 | 账号登录（本地/OIDC）、审计日志、配额限流、OpenAPI、TLS 反代样例、备份定时编排与演练、Prometheus metrics | 外网暴露安全基线（无共享密钥）；10 并发压测通过；审计可查 |
| **P9.3** | SaaS 多租户 | tenant 维度改造（project/simulation/report/graph 隔离）、计费对账、多实例调度 | 2 租户同库隔离测试通过；计费对账可闭合 |

---

## 10. 今天就能做的第一步

1. `python3 scripts/build_delivery_package.py` 出包（约 1.3MB），在测试机按 §3 起容器，`/health` 看到 `ready=true`；`docker exec mirofish-local python scripts/demo_local_offering.py` 看到 22/22。
2. 跑一次 `validate_local_graph_backend.py`（30/30）与 `validate_local_simulation_e2e.py --max-rounds 1`（23/23），确认客户网关可用。
3. 找 1 个 A 类客户，拿 1 份脱敏文档跑完整链路（半天），让对方确认「数据不出域 + 报告可用」。

**成功信号**：客户侧验收清单（§5）全部打勾 + 备份恢复演练成功。
**停止条件**：客户要求多人账号协作 / 公网直接访问 → 停，先做 P9.2，不要用共享 Token 交付。
