#!/usr/bin/env bash
# MiroFish 本地图谱后端 · 安装后自检：容器健康 → /health 就绪 → 离线演示（22 项）→ 备份与校验
set -euo pipefail

CONTAINER="${MIROFISH_CONTAINER:-mirofish-local}"
VERSION="__VERSION__"
fail=0

printf '[verify] MiroFish 本地后端自检（镜像 mirofish-local:%s）\n' "$VERSION"

printf '\n== 1/4 容器健康 ==\n'
status="$(docker inspect --format '{{.State.Health.Status}}' "$CONTAINER" 2>/dev/null || echo missing)"
if [ "$status" = "healthy" ]; then
  printf '  ✓ %s: healthy\n' "$CONTAINER"
else
  printf '  ✗ %s: %s\n' "$CONTAINER" "$status"
  docker logs --tail 20 "$CONTAINER" 2>&1 || true
  exit 1
fi

printf '\n== 2/4 /health 就绪 ==\n'
if docker exec "$CONTAINER" python -c "import json,urllib.request; d=json.loads(urllib.request.urlopen('http://127.0.0.1:5001/health', timeout=5).read()); print('  ready=%s backend=%s auth_required=%s graphs=%s' % (d['ready'], d['graph_backend'], d['auth_required'], d['graph_db'].get('graphs'))); raise SystemExit(0 if d['ready'] else 1)"; then
  printf '  ✓ /health ready\n'
else
  printf '  ✗ /health 未就绪（看 config_errors）\n'
  fail=1
fi

printf '\n== 3/4 离线演示（22 项检查）==\n'
if demo_json="$(docker exec "$CONTAINER" python -c "
import json, subprocess, sys
r = subprocess.run(['python', 'scripts/demo_local_offering.py', '--work-dir', '/tmp/mirofish-verify'], capture_output=True, text=True)
text = r.stdout
try:
    payload = json.loads(text[text.rfind('\n{'):])
except Exception:
    payload = {}
print(json.dumps(payload.get('checks', {'passed': 0, 'failed': ['demo failed to produce summary']}), ensure_ascii=False))
if r.returncode:
    sys.stderr.write(r.stdout[-800:] + r.stderr[-400:])
sys.exit(r.returncode)
")"; then
  printf '  ✓ 离线演示通过: %s\n' "$demo_json"
else
  printf '  ✗ 离线演示失败\n'
  fail=1
fi

printf '\n== 4/4 备份与校验 ==\n'
backup_path="$(docker exec "$CONTAINER" python -c "import json,subprocess; out=subprocess.check_output(['python','scripts/backup_local_graph.py','backup','--keep','7']); print(json.loads(out)['backup_path'])")"
printf '  ✓ 备份已生成: %s\n' "$backup_path"
if docker exec "$CONTAINER" python scripts/backup_local_graph.py verify "$backup_path" >/dev/null; then
  printf '  ✓ 备份校验通过（integrity + manifest）\n'
else
  printf '  ✗ 备份校验失败\n'
  fail=1
fi

if [ "$fail" -eq 0 ]; then
  printf '\n[verify] 全部通过 ✅\n'
  exit 0
fi
printf '\n[verify] 存在失败项 ❌\n'
exit 1
