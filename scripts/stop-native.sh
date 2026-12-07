#!/usr/bin/env bash
# 停止 run-native.sh 启动的三个本机进程
set -u
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUN="$ROOT/.run"

for name in edge source-a source-b; do
  if [[ -f "$RUN/$name.pid" ]]; then
    pid="$(cat "$RUN/$name.pid" 2>/dev/null || true)"
    if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
      kill "$pid" 2>/dev/null || true
      echo "stopped $name (pid $pid)"
    fi
    rm -f "$RUN/$name.pid"
  fi
done

# 兜底：按命令行特征清理（run-native 之外手动启动的情况）
pkill -f "source/server.py" 2>/dev/null && echo "pkill source/server.py" || true
pkill -f "uvicorn app.main:app" 2>/dev/null && echo "pkill edge uvicorn" || true

sleep 1
echo "done"
