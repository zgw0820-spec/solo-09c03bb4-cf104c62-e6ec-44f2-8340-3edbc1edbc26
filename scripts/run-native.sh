#!/usr/bin/env bash
# 无 Docker 环境下的原生三进程启动器（与 docker-compose 跑同一份代码）。
# 用法：bash scripts/run-native.sh
# 停止：bash scripts/stop-native.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUN="$ROOT/.run"
LOG="$RUN/logs"
mkdir -p "$LOG" "$ROOT/.data/edge-segments"

PY="$ROOT/.venv/bin/python"
if [[ ! -x "$PY" ]]; then
  echo "未找到 $PY"
  echo "请先创建环境：uv venv .venv --python /usr/bin/python3 && uv pip install --python .venv/bin/python -r edge/requirements.txt"
  echo "源站还需要 ffmpeg（可选）：uv pip install --python .venv/bin/python imageio-ffmpeg"
  exit 1
fi

if [[ -z "${FFMPEG_BIN:-}" ]]; then
  FFMPEG_BIN="$("$PY" -c 'import imageio_ffmpeg; print(imageio_ffmpeg.get_ffmpeg_exe())' 2>/dev/null || true)"
  [[ -z "$FFMPEG_BIN" ]] && FFMPEG_BIN="$(command -v ffmpeg || true)"
fi
echo "[run-native] ffmpeg = ${FFMPEG_BIN:-（未找到，源站自动使用纯 Python TS 兜底）}"

wait_health() {
  local url="$1" tries=40
  for ((i=0; i<tries; i++)); do
    if curl -fsS "$url" >/dev/null 2>&1; then echo "[run-native] healthy: $url"; return 0; fi
    sleep 0.5
  done
  echo "[run-native] 等待健康检查超时: $url" >&2
  return 1
}

start_source() {
  local sid="$1" port="$2" freq="$3" label="$4"
  SOURCE_ID="$sid" SOURCE_LABEL="$label" PORT="$port" \
  PROGRAM_BASE="2026-12-06T00:00:00Z" \
  MEDIA_BACKEND="${MEDIA_BACKEND:-ffmpeg}" \
  FFMPEG_BIN="${FFMPEG_BIN:-ffmpeg}" AUDIO_FREQ="$freq" \
  UVICORN_LOG_LEVEL="${UVICORN_LOG_LEVEL:-warning}" \
  nohup "$PY" "$ROOT/source/server.py" > "$LOG/source-$sid.log" 2>&1 &
  echo $! > "$RUN/source-$sid.pid"
  echo "[run-native] source-$sid pid=$(cat "$RUN/source-$sid.pid") port=$port"
}

start_source a 18081 440 "源站 A · 主编码器（检修前旧路）"
start_source b 18082 660 "源站 B · 备用编码器（切换新路）"

wait_health http://127.0.0.1:18081/healthz
wait_health http://127.0.0.1:18082/healthz

# 干净起点：重置两路源（清分片、恢复默认控制）
curl -fsS -X POST http://127.0.0.1:18081/control/reset >/dev/null || true
curl -fsS -X POST http://127.0.0.1:18082/control/reset >/dev/null || true

EDGE_PORT=8080 \
EDGE_DATA_DIR="$ROOT/.data/edge-segments" \
EDGE_ARCHIVE_DIR="$ROOT/.data/edge-segments/archive" \
ARCHIVE_GROUP_SIZE="${ARCHIVE_GROUP_SIZE:-8}" \
INITIAL_SOURCE=a \
SOURCE_A_URL="http://127.0.0.1:18081" \
SOURCE_B_URL="http://127.0.0.1:18082" \
SWITCH_BOUNDARY_GRACE=1.8 \
UVICORN_LOG_LEVEL="${UVICORN_LOG_LEVEL:-info}" \
nohup "$PY" -m uvicorn app.main:app --app-dir "$ROOT/edge" \
  --host 127.0.0.1 --port 8080 > "$LOG/edge.log" 2>&1 &
echo $! > "$RUN/edge.pid"
echo "[run-native] edge pid=$(cat "$RUN/edge.pid") port=8080"
wait_health http://127.0.0.1:8080/healthz

cat <<EOF

================ 原生栈已启动 ================
网页:        http://127.0.0.1:8080/
边缘 M3U8:   http://127.0.0.1:8080/edge/playlist.m3u8
源 A M3U8:   http://127.0.0.1:18081/hls/live.m3u8
源 B M3U8:   http://127.0.0.1:18082/hls/live.m3u8
日志:        $LOG/{source-a,source-b,edge}.log
冒烟测试:    $ROOT/.venv/bin/python $ROOT/scripts/smoke_test.py
停止:        bash $ROOT/scripts/stop-native.sh
=============================================
EOF
