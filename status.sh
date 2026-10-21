#!/usr/bin/env bash
# status.sh —— 一眼看清：在不在跑、PID、端口、版本、队列、最近日志
set -uo pipefail
cd "$(dirname "$0")"

PID_FILE="voicescribe.pid"
PORT="${VS_PORT:-8787}"
LOG_FILE="logs/voicescribe.log"

if [[ -f "$PID_FILE" ]] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null; then
  pid="$(cat "$PID_FILE")"
  echo "● 运行中  PID $pid  端口 $PORT"
else
  echo "○ 未运行（或 PID 文件失效）"
  rm -f "$PID_FILE" 2>/dev/null || true
fi

listen="$(lsof -nP -iTCP:"$PORT" -sTCP:LISTEN 2>/dev/null | tail -n +2 || true)"
if [[ -n "$listen" ]]; then
  echo "监听："
  echo "$listen" | sed 's/^/  /'
else
  echo "监听：无"
fi

health="$(curl -sf -m 2 "http://127.0.0.1:$PORT/api/health" 2>/dev/null || true)"
if [[ -n "$health" ]]; then
  echo "健康："
  echo "$health" | python3 -c 'import json,sys
d=json.load(sys.stdin)
q=d.get("queue",{})
print(f"  status={d.get(\"status\")} version={d.get(\"version\")} model={d.get(\"model_version\")}")
print(f"  ffmpeg={d.get(\"ffmpeg\")} python={d.get(\"python\")} sherpa={d.get(\"sherpa_onnx\")}")
print(f"  凭据={d.get(\"credentials_configured\")} 排队={q.get(\"queue_size\")} 运行中={len(q.get(\"running\") or {})}")' 2>/dev/null || echo "  $health"
else
  echo "健康：探测失败（服务未启动？）"
fi

echo "数据目录: $(du -sh data 2>/dev/null | cut -f1 || echo '-')"
if [[ -f "$LOG_FILE" ]]; then
  echo "最近日志 ($LOG_FILE):"
  tail -8 "$LOG_FILE" | sed 's/^/  /'
else
  echo "最近日志: 尚无 $LOG_FILE"
fi
