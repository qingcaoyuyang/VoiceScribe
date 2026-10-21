#!/usr/bin/env bash
# stop.sh —— 优雅停服（N6：停掉后不留任何监听端口与残留进程）
# 先 SIGTERM 等 8s，仍活着再 SIGKILL；最后核对 8787 已无监听。
set -uo pipefail
cd "$(dirname "$0")"

PID_FILE="voicescribe.pid"
PORT="${VS_PORT:-8787}"

stop_pid() {
  local pid="$1"
  if ! kill -0 "$pid" 2>/dev/null; then return 0; fi
  kill -TERM "$pid" 2>/dev/null || true
  for _ in $(seq 1 16); do
    kill -0 "$pid" 2>/dev/null || return 0
    sleep 0.5
  done
  echo "  优雅退出超时，强制结束 PID $pid" >&2
  kill -KILL "$pid" 2>/dev/null || true
  sleep 0.5
}

if [[ -f "$PID_FILE" ]]; then
  pid="$(cat "$PID_FILE")"
  echo "停止 VoiceScribe（PID ${pid}）…"
  # uv run 会 fork 出真正的 python 子进程：TERM 父进程后把同组子进程也收掉
  pkill -TERM -P "$pid" 2>/dev/null || true
  stop_pid "$pid"
  rm -f "$PID_FILE"
else
  echo "未找到 PID 文件，按端口兜底清理…"
fi

# 兜底：任何仍在监听 8787 的本项目进程（例如手动前台起过）
strays="$(lsof -nP -iTCP:"$PORT" -sTCP:LISTEN -t 2>/dev/null || true)"
if [[ -n "$strays" ]]; then
  echo "  端口 $PORT 仍有监听进程：${strays}，逐一结束" >&2
  for p in $strays; do stop_pid "$p"; done
fi

if lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
  echo "✗ 端口 $PORT 仍被占用（可能有非本项目进程）：" >&2
  lsof -nP -iTCP:"$PORT" -sTCP:LISTEN | tail -n +2 >&2
  exit 1
fi

echo "✓ 已停止：无残留进程，端口 $PORT 已释放"
