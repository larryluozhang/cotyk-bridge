#!/bin/bash
# 延迟重启 kimi-bridge (9102) 并自动验证 v1.7.11 / v1.7.12
sleep 3
LOG=~/cotyk-bridge/.restart/verify.log
{
  echo "=== $(date '+%F %T %z') restarting com.cherrot.kimi-bridge ==="
  launchctl kickstart -k "gui/$(id -u)/com.cherrot.kimi-bridge"
  for i in $(seq 1 30); do
    sleep 2
    if curl -sf http://127.0.0.1:9102/healthz >/dev/null 2>&1 || curl -sf http://127.0.0.1:9102/health >/dev/null 2>&1; then
      echo "healthy after $((i*2))s"
      break
    fi
  done
  echo "--- process ---"
  ps aux | grep "uvicorn bridge.main:app --host 0.0.0.0 --port 9102" | grep -v grep
  echo "--- version endpoint ---"
  curl -s http://127.0.0.1:9102/api/v1/version
  echo
  echo "--- pyproject version ---"
  grep '^version' ~/cotyk-bridge/pyproject.toml
  echo "--- routes check (agents/{agent_id}/turns) ---"
  curl -s http://127.0.0.1:9102/openapi.json | /Users/cherrot/cotyk-bridge/.venv/bin/python -c "
import sys, json
spec = json.load(sys.stdin)
paths = [p for p in spec.get('paths', {}) if 'agents/{agent_id}/turns' in p]
print('subagent turns routes:', paths)
"
  echo "--- native first-create check (create + archive test session) ---"
  TOKEN=$(cat ~/.kimi-bridge/token 2>/dev/null || true)
  AUTH=()
  if [ -n "$TOKEN" ]; then AUTH=(-H "Authorization: Bearer $TOKEN"); fi
  RESP=$(curl -s -X POST http://127.0.0.1:9102/api/v1/sessions "${AUTH[@]}" -H 'Content-Type: application/json' -d '{"backend":"kimi","cwd":"/Users/cherrot/cotyk-bridge","metadata":{"title":"v1.7.12-selftest"}}')
  echo "$RESP"
  SID=$(echo "$RESP" | /Users/cherrot/cotyk-bridge/.venv/bin/python -c "import sys,json; d=json.load(sys.stdin); print((d.get('data') or {}).get('session_id') or (d.get('data') or {}).get('id') or '')" 2>/dev/null)
  ORIGIN=$(echo "$RESP" | /Users/cherrot/cotyk-bridge/.venv/bin/python -c "import sys,json; d=json.load(sys.stdin); print((d.get('data') or {}).get('origin') or '')" 2>/dev/null)
  echo "created sid=$SID origin=$ORIGIN"
  if [ -n "$SID" ]; then
    echo "--- main turns ---"
    curl -s "http://127.0.0.1:9102/api/v1/sessions/$SID/agents/main/turns" "${AUTH[@]}" | head -c 400
    echo
    echo "--- nonexistent subagent turns (expect 404) ---"
    curl -s -o /dev/null -w "%{http_code}\n" "http://127.0.0.1:9102/api/v1/sessions/$SID/agents/nonexistent/turns" "${AUTH[@]}"
    echo "--- cleanup archive ---"
    curl -s -X POST "http://127.0.0.1:9102/api/v1/sessions/$SID:archive" "${AUTH[@]}" | head -c 200
    echo
  fi
  echo "=== $(date '+%F %T %z') DONE ==="
} > "$LOG" 2>&1
