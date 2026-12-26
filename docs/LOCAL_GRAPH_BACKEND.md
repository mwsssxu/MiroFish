# MiroFish 本地图谱后端（`local`）——架构与实现

> 一句话：把对 Zep Cloud 的依赖抽成一个 17 原语的 `GraphStore` 接口，本地用 **SQLite + FTS5 + 向量 + RRF + 可选 cross-encoder 重排** 实现同一接口，`GRAPH_BACKEND=local` 即默认启用（数据不出域、离线可跑、不需要 `ZEP_API_KEY`），`GRAPH_BACKEND=zep` 仍可随时切回。
>
> 现状：`main` @ `ac6b059`，**235 个单测全绿**；真实网关端到端验收：图谱验收 30/30（41.4s）、带报告 32/32（146.6s）、完整模拟 23/23（198s）。

---

## 1. 为什么做、做了什么

| 问题 | Zep Cloud 现状 | 本地后端 |
|---|---|---|
| 数据边界 | 文档分块与模拟活动要发到 Zep 云 | 全部落在 `uploads/graphs/local_graph.sqlite3` |
| 可用性 | 依赖公网与配额 | 单文件 SQLite，离线可跑 |
| 额度/类型限制 | Free 计划有项目/类型数上限 | 无限制 |
| 可控性 | 检索排序、抽取提示不可调 | 提示、RRF、重排全部在仓内可改 |
| 成本 | 免费额度外按量 | 只有 LLM/embedding/rerank 的 token 费 |

架构上只做了一件事：**一个接口、两个实现、一个开关**。业务代码（建图、实体读取、检索、记忆写回、报告）一行没改语义，只把对 `zep_cloud` 客户端的调用换成对 `GraphStore` 的调用。

```
┌───────────────────────────────────────────────────────────────────────────┐
│  Flask API  app/api/graph.py · app/api/simulation.py · app/api/report.py  │
│  门禁：Config.requires_zep() and not Config.ZEP_API_KEY（仅 zep 后端拦）   │
└───────────────────────────────┬───────────────────────────────────────────┘
                                │
┌───────────────────────────────▼───────────────────────────────────────────┐
│  服务层  graph_builder · zep_tools · zep_entity_reader                    │
│          zep_graph_memory_updater · oasis_profile_generator               │
│  每个服务：self.client = create_backend_client(api_key, get_zep_client)   │
│            @property store -> graph_store_for(self.client)               │
└───────────────────────────────┬───────────────────────────────────────────┘
                                │  GraphStore Protocol（17 原语，同步）
        ┌───────────────────────┴───────────────────────┐
┌───────▼───────────────────────┐   ┌───────────────────▼───────────────────┐
│ ZepGraphStore（透传）          │   │ LocalGraphStore（SQLite）              │
│ zep_cloud SDK 原样调用         │   │ 表 graphs/nodes/edges/episodes/…       │
└───────┬───────────────────────┘   │ FTS5 trigram · 向量表 · RRF · rerank   │
        │                           │ 后台 worker 线程（抽取 + 嵌入）          │
        ▼                           ▼                                       │
   Zep Cloud                   uploads/graphs/local_graph.sqlite3 (WAL)      │
```

---

## 2. 配置

全部来自 `.env`（`app/config.py`）：

| 变量 | 默认 | 作用 |
|---|---|---|
| `GRAPH_BACKEND` | `local` | `local` / `zep`；其它值报错 |
| `GRAPH_DB_PATH` | `backend/uploads/graphs/local_graph.sqlite3` | 本地库路径（自动建目录） |
| `LLM_REASONING_EFFORT` | 空（不发送） | 思考型模型设 `none` 关闭思考（抽取/报告更快） |
| `EMBEDDING_MODEL` | 空 | 留空 = 不做向量召回（仅 FTS5）；如 `text-embedding-v3` |
| `EMBEDDING_API_KEY` / `EMBEDDING_BASE_URL` | 回退 `LLM_*` | embedding 网关 |
| `EMBEDDING_BATCH_SIZE` | `10` | 单次 embeddings 请求条数上限（DashScope 兼容网关为 10） |
| `RERANK_MODEL` | 空 | 留空 = 只做 RRF；如 `qwen3-rerank` |
| `RERANK_API_KEY` / `RERANK_BASE_URL` | 回退 `LLM_*` | rerank 网关 |
| `ZEP_API_KEY` | 空 | 仅 `GRAPH_BACKEND=zep` 时必需 |
| `MIROFISH_API_TOKEN` | 空（不鉴权） | 对外部署：设置后 `/api/*` 需 `Authorization: Bearer` 或 `X-API-Key`；`/health` 与 CORS 预检放行 |
| `FRONTEND_DIST` | `frontend/dist` | 对外部署：存在 `index.html` 时后端同源托管 SPA |
| `GRAPH_BACKUP_DIR` | `backend/uploads/backups` | 备份脚本默认输出目录 |

`Config.validate()` 只在 `requires_zep()`（即显式 `zep`）时检查 `ZEP_API_KEY`；默认 `local` 只需 `LLM_API_KEY`。

**降级矩阵**（任何一环缺失或失败都不会阻塞主流程）：

| 缺失/失败 | 行为 |
|---|---|
| `EMBEDDING_MODEL` 为空 | 检索只走 FTS5/LIKE/名字兜底 |
| embedding 请求失败 | 记 warning，该批不写向量，检索退化为词法 |
| `RERANK_MODEL` 为空，或调用方传 `reranker="rrf"` | 直接用 RRF 顺序 |
| rerank 失败 / 返回条数不符 | 记 warning，回退 RRF 顺序 |
| 抽取 LLM 失败 | episode 保持 `processed=0`，batch 标 `failed`，其它 episode 继续 |

---

## 3. `GraphStore` 契约（`backend/app/services/graph_store.py`，270 行）

### 3.1 17 个原语

| 分组 | 方法 |
|---|---|
| 图谱生命周期 | `create_graph` / `get_graph` / `delete_graph` / `set_ontology` |
| 记忆写入 | `add_episode` / `get_episode` |
| 检索 | `search(graph_id, query, limit, scope, reranker)` / `get_node` / `list_node_edges` / `list_nodes` / `list_edges` |
| 批量摄入 | `create_batch` / `list_batches` / `add_batch_items` / `process_batch` / `get_batch` / `list_batch_items` |

全部同步方法；重试由实现内部或调用方负责（服务层沿用原有 `call_zep_read_with_retry` 等包装）。

### 3.2 返回对象契约（鸭子类型，不绑定 Zep 类）

```
node      : uuid_ 或 uuid, name, labels, summary, attributes
edge      : uuid_ 或 uuid, name, fact, source_node_uuid, target_node_uuid,
            created_at, valid_at, invalid_at, expired_at, attributes
episode   : uuid_ 或 uuid, processed
search    : edges[], nodes[]
batch     : batch_id, status, progress.percent_complete, progress.succeeded_items
batch_item: sequence_index, episode_uuid
batch 页  : batches[], next_cursor
item 页   : items[], next_cursor
```

两处**不写进契约**的差异（用 `settle()` / `wait_idle()` 收敛，不做等价断言）：
- `get_graph` 未命中：Zep 抛错，local 返回 `None`；
- 抽取时机：Zep 是远端异步，local 是后台 worker 线程。

### 3.3 工厂与缓存

```python
create_backend_client(api_key, get_zep_client)  # zep → 调 get_zep_client(key)；local → None
graph_store_for(client=None, *, backend=None, db_path=None)  # zep → ZepGraphStore(client)
                                                             # local → LocalGraphStore(db_path) 按路径缓存
_LOCAL_STORES: Dict[str, Any]   # 按 db_path 缓存单例
reset_local_stores()            # 测试用清空
```

两个关键设计：

1. **`store` 是 property、不缓存**：`service.client = fake_zep_client` 的既有注入点继续有效，135+ 既有 Zep 测试一行未改。
2. **`get_zep_client` 作为参数传入**：各模块原有的 `monkeypatch.setattr(module, "get_zep_client", ...)` 注入点仍然生效。

---

## 4. `LocalGraphStore` 实现（`backend/app/services/local_graph_store.py`，1127 行）

### 4.1 数据模型

| 表 | 关键列 | 约束/索引 |
|---|---|---|
| `graphs` | `graph_id` PK, `name`, `description`, `ontology`(JSON), `created_at` | |
| `nodes` | `uuid` PK, `graph_id`, `name`, `name_norm`, `type`, `labels`(JSON), `summary`, `attributes`(JSON), `created_at` | UNIQUE(`graph_id`,`type`,`name_norm`) |
| `edges` | `uuid` PK, `graph_id`, `name`, `fact`, `source_node_uuid`, `target_node_uuid`, `attributes`, `created_at`, `valid_at`, `invalid_at`, `expired_at` | UNIQUE(`graph_id`,`source`,`target`,`name`) |
| `episodes` | `uuid` PK, `graph_id`, `data`, `created_at`, `source_description`, `metadata`, `processed` | |
| `batches` | `batch_id` PK, `status`, `metadata`, `created_at` | |
| `batch_items` | (`batch_id`,`sequence_index`) PK, `episode_uuid`, `status`, `error` | |
| `nodes_fts` / `edges_fts` | FTS5 虚表，`tokenize='trigram'` | `uuid UNINDEXED` + 文本列 |
| `node_embeddings` / `edge_embeddings` | `uuid` PK, `model`, `dim`, `vector`(BLOB, `array('f')`) | 按 `model` 关联 |

连接：`sqlite3.connect(path, check_same_thread=False)`，`PRAGMA journal_mode=WAL`，`row_factory=sqlite3.Row`，单连接 + `threading.RLock` 串行化。

### 4.2 写入与抽取流水线

```
add_episode(...) ──► INSERT episodes(processed=0) ──► _enqueue("episode", uuid)
                                                          │（后台 daemon 线程 local-graph-worker）
                                                          ▼
                                        _process_episode(uuid)
                                          ├─ 取 graph.ontology
                                          ├─ _extract(ontology, data)   ← LLMClient.chat_json（可注入 extractor）
                                          ├─ _merge_extraction(...)     ← 实体/边 upsert（按唯一索引归并）→ 返回 pending
                                          ├─ _refresh_embeddings(pending) ← 分批 ≤ EMBEDDING_BATCH_SIZE 写向量表
                                          └─ UPDATE episodes SET processed=1
```

- `_extract` 提示由 `_build_extract_prompt(ontology, text)` 生成，输出 JSON（`entities` / `edges`），`temperature=0.1`、`max_tokens=2000`；请求失败按 `EXTRACT_MAX_ATTEMPTS`（3）与 `EXTRACT_RETRY_BACKOFF_SECONDS`（1.0s 递增）重试，注入的 extractor 不重试。
- 抽取失败或结果不是 JSON 对象时：episode 保持 `processed=0`，并在内存里打 `extraction_failed` / `extraction_error` 标记（`get_episode` 返回），`ZepGraphMemoryUpdater` 的写回 drain 看到标记立刻抛错而不是等满 ingest 超时；`batch_items.error` 记录原因。
- `_merge_extraction` 的归并用 `nodes_identity` / `edges_identity` 唯一索引：同类型同名节点合并（新 summary 更长且未被包含时以「；」追加、attributes 合并），同源同目标同名边合并（新 fact 不重复时以「；」追加、`valid_at` 更新）。
- 抽取结果做类型归一：只接受字符串字段（非字符串按空处理）；设置了本体时，实体类型不在 `entity_types` 里归为 `Entity`，关系类型不在 `edge_types` 里归为 `RELATED_TO`。
- 写入前校验图谱仍存在：图谱已删除时丢弃本次抽取结果（不会给已删图谱留下孤儿节点）。
- 边端点自动补建的节点也进向量队列（`_pending_text_for_node`），pending 按 (kind, uuid) 去重，同一节点/边在一次抽取里只嵌入一次。
- 注入点（测试/自定义）：`LocalGraphStore(db_path, llm_client=..., extractor=..., embedder=..., reranker=...)`；注入的 callable 优先于配置。
- `wait_idle(timeout)`：等队列与在途任务清空（测试与验收脚本用它替代 sleep）。

### 4.3 批处理

`create_batch`（状态 `draft`）→ `add_batch_items`（逐条建 episode 并入队，状态 `pending`）→ `process_batch`（异步入队 `"batch"`）→ `_process_batch` 顺序处理每个 item，写回 `batch_items.status`，汇总 `batches.status`：

- 全部成功 → `succeeded`；部分失败 → `partial`；全部失败 → `failed`（`TERMINAL_BATCH_STATES = {"succeeded","partial","failed"}`）。
- 每个 item 单独 try/except：单条异常只把该条标 `failed`（`error` 写原因），不会让整个 batch 停在 `processing`。
- `get_batch` 返回 `progress.percent_complete` / `progress.succeeded_items`，与 Zep 的 batch 形状对齐，`graph_builder._wait_for_batch` 无需分支。
- `list_batches(limit, cursor)` 支持 `cursor` 分页（`OFFSET`，按 `created_at DESC, batch_id DESC` 排序，`next_cursor` 满页时给下一页偏移）。

### 4.4 检索：三路召回 → RRF → 可选精排

```
_ranked_uuids(kind, graph_id, text, limit, reranker)
  pool = max(limit * 3, 20)
  lexical  = _fts_or_like(kind, graph_id, text, pool)   # ① FTS5 trigram BM25 → ② LIKE → ③ 名字兜底
  semantic = _vector_rank(kind, graph_id, text, pool)   # ④ 查询向量 × 库内向量余弦（>0 才保留）
  fused    = _rrf(lexical, semantic)[:pool]             # RRF k=60
  if not fused or reranker == "rrf" or not _rerank_enabled():
      return fused[:limit]
  return _rerank_uuids(kind, text, fused, limit)        # ⑤ cross-encoder 精排
```

各步细节：

| 步骤 | 行为 |
|---|---|
| ① FTS5 | 查询按空白切成词，≥3 字符的词进 `MATCH`（trigram 要求 ≥3 字符）；`ORDER BY bm25(...)` |
| ② LIKE | FTS 无结果或抛 `OperationalError` 时，用首个词 `LIKE %term%` 兜底 |
| ③ 名字兜底 | 长自然语言查询（如「关于X的所有信息、活动、事件、关系和背景」）FTS/LIKE 全空时，找**名字出现在查询文本里**的节点（长的优先），查边时返回这些节点的关联边（`_mention_fallback`）；单字名与通用词（`MENTION_FALLBACK_GENERIC_NAMES`，如「公司」「平台」）不参与匹配 |
| ④ 向量 | `EMBEDDING_MODEL` 配置或注入 embedder 时启用；向量表按 `model` 关联，切模型后旧向量自动忽略；余弦 `> 0.0` 才保留，按相似度降序取 `pool` |
| ⑤ 精排 | 候选池 `max(limit*3, 20)` → `POST {RERANK_BASE_URL}/rerank`，body `{model, query, documents}`，超时 30s，解析 `results[{index, relevance_score}]` 按 index 还原；结果缺任何一条（`_rerank_scores_from_payload` 返回 `None`）、条数不符或异常 → 回退 RRF |

`reranker` 参数尊重调用方意图：`zep_tools.search_graph` 传 `cross_encoder`（精排），`oasis_profile_generator` 传 `rrf`（不精排）。

`embed_graph(graph_id)` 用于补齐/回填某图谱缺失的向量，返回**实际写入**的向量条数（embedding 请求失败时为 0）；向量按 `EMBEDDING_BATCH_SIZE` 分批请求与写入，单批失败只跳过该批。

### 4.5 记忆写回

模拟运行时 `ZepGraphMemoryUpdater` 把 agent 活动按批写入：local 后端下 `client=None`，`store` 为 `LocalGraphStore`，`add_episode(data=活动摘要, source_description="MiroFish simulation activity batch")` → 后台 worker 抽取 → 新实体/边并入图谱。实测一次 2 轮模拟写回 4 批 episode，节点/边随活动增长。drain 轮询 `get_episode(uuid).processed`，遇到 `extraction_failed` 立即抛错（不等待 ingest 超时）。

### 4.6 生命周期

| 方法 | 行为 |
|---|---|
| `delete_graph(graph_id)` | 先删该图谱 episode 的 batch_items、再删 `metadata.graph_id` 命中的 batches，然后删 nodes/edges/episodes、孤儿 FTS/向量行与 `graphs` 行（顺序保证不会漏删） |
| `close()` | 投递哨兵停掉 worker 线程并 `join`，再关闭连接；可重复调用，关闭后 `add_episode` / `create_batch` 等抛 `RuntimeError` |
| `wait_idle(timeout)` | 等待后台任务清空 |
| `embed_graph(graph_id)` | 回填向量（返回实际写入条数） |
| `get_episode(uuid)` | `processed`；抽取永久失败时额外带 `extraction_failed` / `extraction_error` |

---

## 5. 服务层接入点

| 文件 | 改动 | 说明 |
|---|---|---|
| `app/config.py` | `SUPPORTED_GRAPH_BACKENDS=('local','zep')`、`GRAPH_BACKEND` 默认 `local`、`GRAPH_DB_PATH`、`requires_zep()`、`validate()` 条件化、`EMBEDDING_*`/`RERANK_*`/`EMBEDDING_BATCH_SIZE`/`LLM_REASONING_EFFORT` | 单一开关 |
| `app/api/graph.py`（3 处）、`app/api/simulation.py`（3 处） | `if Config.requires_zep() and not Config.ZEP_API_KEY` | local 后端不再被 500 拦 |
| `app/services/graph_builder.py` | `create_backend_client` + `self.store` 走 `create_graph/get_graph/set_ontology/create_batch/add_batch_items/process_batch/get_batch/list_batch_items/get_episode/list_nodes/list_edges/delete_graph` | 建图流程不变 |
| `app/services/zep_tools.py` | 同上；`search_graph` 传 `reranker="cross_encoder"` | 报告工具检索 |
| `app/services/zep_entity_reader.py` | 同上；`list_nodes/list_edges/list_node_edges/get_node` | 实体过滤与边上下文 |
| `app/services/zep_graph_memory_updater.py` | 同上 | 活动写回 |
| `app/services/oasis_profile_generator.py` | `create_backend_client` + `_graph_search_enabled()`（local 无需 client）；`_search_zep_for_entity` 传 `reranker="rrf"` | 人设检索在无 Zep key 时也生效 |
| `app/__init__.py` | 启动日志打印当前图谱后端 | 运维可见 |
| `app/utils/openai_chat_compat.py`、`app/utils/llm_client.py` | `reasoning_effort` 透传（仅非空时发送） | 思考型模型可用 |

---

## 6. 与 Zep 后端的行为差异

| 维度 | Zep Cloud | local |
|---|---|---|
| 抽取时机 | 远端异步，`episode.processed` 稍后变 true | 后台 worker 线程，`wait_idle()` 可确定性等待 |
| 检索排序 | 服务端混合检索 + reranker | 本地 FTS5 + 向量 → RRF(60) → 可选 cross-encoder |
| `get_graph` 未命中 | 抛异常 | 返回 `None`（服务层均按 `None` 处理） |
| 实体类型 | 服务端按 ontology 约束 | 抽取提示里带 ontology；落库按 `type` 归并 |
| 批量状态 | `succeeded/partial/failed` | 同名同义 |
| 记忆写回 | `client.graph.add` / batch API | `add_episode` 入队 → worker 抽取 |
| 图谱上限 | Free 计划有项目/类型限制 | 无 |

---

## 7. 测试与验收

### 7.1 自动化测试（235 passed，`uv run --python 3.11 pytest -q`，约 4–5s）

| 文件 | 用例 | 覆盖 |
|---|---|---|
| `tests/test_graph_store.py` | 9 | P0 接口抽取：`ZepGraphStore` 透传、工厂、缓存、未知后端报错 |
| `tests/test_local_graph_store.py` | 12 | 本地建图/抽取/合并/检索/批处理/生命周期、长查询兜底、配置校验 |
| `tests/test_local_graph_embeddings.py` | 10 | 向量通道、RRF、余弦边界、**embedding 分批** |
| `tests/test_local_graph_rerank.py` | 9 | 候选池、`reranker` 语义、rerank 解析与降级 |
| `tests/fake_zep_sdk.py` | — | 内存 Zep SDK 假实现（含分页游标、batch 状态机） |
| `tests/test_graph_store_contract.py` | 17 个用例函数 = 16×2 后端 + 1 等价性（33 例） | 双后端同跑同一批断言（含分页、批处理部分失败、合并归并） |
| `tests/test_service_contract.py` | 7 个用例函数 ×2 后端（14 例） | 服务层契约（entity_reader / zep_tools / memory_updater） |
| `tests/test_local_backend_e2e.py` | 5 | Flask `test_client` + 本地库 + 假抽取器/嵌入器（含 zep 缺 key 仍 500 的门禁回归） |
| `tests/test_backend_default.py` | 5 | 默认后端 = local（子进程验证）、zep 仍需 key、人设检索在 local 可用 |

`tests/conftest.py` 的 autouse fixture 把 `EMBEDDING_MODEL`/`RERANK_MODEL` 置空、`GRAPH_BACKEND` 钉为 `zep`（既有 Zep 契约测试注入假 client 需要适配器），local 用例自行 monkeypatch 为 `local`。

### 7.2 手工验收脚本（不进单测，需网关）

| 脚本 | 用途 | 实测（真实网关） |
|---|---|---|
| `scripts/validate_local_graph_backend.py` | 图谱链路：配置 → 建图 → 实体读取 → 工具 → 记忆写回 → 时序更新 → Flask API 冒烟 → 报告工具（`--with-report` 跑 ReportAgent） | **30/30，41.4s**；`--with-report` **32/32，146.6s**（报告 4 节 8402 字） |
| `scripts/validate_local_simulation_e2e.py` | 完整模拟：ontology → build → create → prepare → start(parallel, `--max-rounds`) → stop → report；uploads 重定向到临时目录 | **23/23，198s**（9 实体 → 9 节点 19 边、9 agents、双平台各 8 actions、episode 3→7、向量 9/9+19/19、报告 3 节 5199 字） |
| `scripts/validate_zep_cloud_integration.py` | Zep Cloud 验收（已锁定 `Config.GRAPH_BACKEND="zep"`） | 保留 |

跑法：

```bash
cd backend
uv run --python 3.11 pytest -q
.venv/bin/python scripts/validate_local_graph_backend.py --with-report
.venv/bin/python scripts/validate_local_simulation_e2e.py --max-rounds 2
```

---

## 8. 运维与已知限制

| 项 | 现状 / 建议 |
|---|---|
| store 单例缓存 | `_LOCAL_STORES` 按 db_path 进程内缓存。多进程部署（gunicorn 多 worker）会各自持有连接 → 建议单 worker 或确保同一路径 + WAL；跨进程写入未做协调 |
| embedding 批上限 | DashScope 兼容网关单次 ≤10 条；`EMBEDDING_BATCH_SIZE` 可调（OpenAI 可设大） |
| rerank 形状 | 适配扁平 `{model, query, documents}`（如 `qwen3-rerank`）；`gte-rerank-v2` 的嵌套 `input.*` 未适配 |
| 抽取吞吐 | 单 worker 串行调 LLM：建图耗时 ≈ chunk 数 × 单次 LLM 延迟（500 字/块）；`graph_builder._wait_for_batch` 默认 600s 超时，超大文档（≈120+ chunk）可能撞超时 |
| 名字兜底是启发式 | 只跳过单字名与固定通用词表；新领域通用词需要补进 `MENTION_FALLBACK_GENERIC_NAMES` |
| 向量与模型 | 向量表按 `model` 关联；换 embedding 模型后旧向量被忽略，用 `embed_graph(graph_id)` 回填 |
| 单平台模拟脚本 | `run_twitter_simulation.py` / `run_reddit_simulation.py` 不写 `actions.jsonl`，`SimulationRunner` 观察不到完成 → 用 `platform=parallel`（前端默认） |
| 模拟收尾 | OASIS 脚本最后一轮后停在「等待命令」态，需 `POST /api/simulation/stop` 退出并完成写回 drain（与前端点停止一致） |
| 抽取提示 | `_build_extract_prompt` 为中文提示，输出 `entities`/`edges` JSON；换模型时需回归 `test_local_graph_store` 的抽取断言 |

---

## 9. 变更索引（`main` 上的 P0–P8）

| commit | 阶段 | 内容 |
|---|---|---|
| `c2730ca` | 前置 | `reasoning_effort` 支持 |
| `c4f05af` | P0 | `GraphStore` 接口 + `ZepGraphStore` 透传（行为不变） |
| `e7d7811` | P1 | `LocalGraphStore`（SQLite + FTS5） |
| `bcbbc67` | P2 | embedding 混合检索 + RRF |
| `2c60337` | P3 | cross-encoder 重排 |
| `cb5727c` | P4 | 双后端契约测试（假 Zep SDK） |
| `b691f6a` | P5 | 本地图谱验收脚本 + Flask API 端到端测试 |
| `adcdc54` | P6 | 默认后端切 `local` + 长查询名字兜底 |
| `ac6b059` | P7 | 完整模拟验收脚本 + embedding 分批修复 |
| — | P8 | 合入 `main` |
| — | 审查修复 | 删图连带清 batches/batch_items、畸形抽取输出不卡 batch、抽取重试 + 失败标记快速失败、删图竞态、close 停 worker、embed_graph 返回实际写入数、embedding 分批容错、list_batches 分页、名字兜底过滤、未知类型归并、空后端回退 local、rerank 缺条目回退 RRF |
| — | P9 | 对外提供方案：API Token 鉴权、`/health` 就绪检查、备份/校验/恢复脚本、`Dockerfile.prod` + `docker-compose.prod.yml` + `run_prod.py`（waitress 单进程）、前端同源托管；见 `docs/OFFERING_LOCAL_BACKEND.md` |
| — | P10 | 离线安装器：预构建镜像 + `deploy/offline/{install.sh,uninstall.sh,verify.sh}`、前端运行时 Token 注入（`window.__MIROFISH_TOKEN__`）；见 `docs/OFFLINE_INSTALL.md` |
| — | P11 | 离线安装器多架构：构建器 `--arch amd64|arm64|all`（buildx 交叉构建，前端 `$BUILDPLATFORM`）、镜像 tag `mirofish-local:<v>-<arch>` + 载入后自动 tag 与架构校验 |
