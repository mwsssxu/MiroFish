# 离线安装验收清单（v__VERSION__ / __ARCH__）

| # | 验收项 | 命令 | 期望 |
|---|---|---|---|
| 1 | 预演不落地 | `./install.sh --dry-run` | 打印 6 步计划，退出码 0，不改动系统 |
| 2 | 安装 | `sudo ./install.sh` | 打印访问地址与 API Token；生成 `<prefix>/{.env,docker-compose.yml,install.json,verify.sh,uninstall.sh}` |
| 3 | 镜像架构 | `docker image inspect mirofish-local:__VERSION__ --format '{{.Architecture}}'` | `__ARCH__` |
| 3b | 容器健康 | `docker inspect --format '{{.State.Health.Status}}' mirofish-local` | `healthy` |
| 4 | /health 就绪 | `docker exec mirofish-local python -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:5001/health').read().decode())"` | `ready: true`、`graph_backend: "local"`、`graph_db.ok: true` |
| 5 | 鉴权 | `curl -s -o /dev/null -w '%{http_code}' http://localhost:8080/api/graph/tasks` | `401`；带 `Authorization: Bearer <token>` 为 `200` |
| 6 | 前端 Token 运行时注入 | `curl -s http://localhost:8080/ \| grep -c '__MIROFISH_TOKEN__'` | `1`（`--no-auth` 时为 0） |
| 7 | 自检 | `/opt/mirofish/verify.sh` | 4 步全过（离线演示 22 项、备份校验通过） |
| 8 | 升级幂等 | 再跑 `sudo ./install.sh` | 保留 `.env` 与数据；容器重建后 `healthy` |
| 9 | 卸载 | `/opt/mirofish/uninstall.sh` | 容器/镜像移除，数据目录保留；`--purge` 后目录删除 |
| 10 | 包完整性 | `cd dist && shasum -a 256 -c <安装包>.sha256`；比对包内 `MANIFEST.json` | 校验通过；`checksums.sha256` 逐文件一致 |

交付签收：客户验收人 ____________　日期 ____________　备注 ____________
