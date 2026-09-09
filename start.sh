#!/usr/bin/env bash
# start.sh —— 一条命令起服务（N6/T-007）
# 行为：命令预检 → 依赖自检 → 端口占用检查 → 后台启动 → 写 PID → 健康探测 → 打印访问地址
# 停：./stop.sh   查：./status.sh   只占 8787 一个端口。
set -euo pipefail
cd "$(dirname "$0")"

PID_FILE="voicescribe.pid"
LOG_DIR="logs"
LOG_FILE="$LOG_DIR/voicescribe.log"
BOOT_LOG="$LOG_DIR/boot.out"
PORT="8787"

# ── 命令预检：先把「本脚本自己要用的命令」找齐，否则后面的报错会误导人 ─────────
# 典型场景：uv 装在 ~/.local/bin，但从 GUI 快捷方式 / 精简 PATH 的终端里跑本脚本时
# 找不到 uv，旧版本会打印「✗ 自检未通过」——用户以为是凭据或 ffmpeg 坏了，其实是 uv 不在 PATH。
# 这里先补两个常见安装目录再判定，报错时也直接给出可执行的下一步。
for extra_path in "$HOME/.local/bin" /opt/homebrew/bin /usr/local/bin; do
  [[ -d "$extra_path" && ":$PATH:" != *":$extra_path:"* ]] && PATH="$extra_path:$PATH"
done
export PATH

require_cmd() {
  local cmd="$1" hint="$2"
  if ! command -v "$cmd" >/dev/null 2>&1; then
    echo "✗ 缺少命令：$cmd" >&2
    echo "  $hint" >&2
    exit 1
  fi
}

require_cmd uv    "安装：curl -LsSf https://astral.sh/uv/install.sh | sh（装完重开终端）"
require_cmd curl  "健康探测需要 curl（macOS 自带；若被精简请装回）"
require_cmd lsof  "端口占用检查需要 lsof（macOS 自带）"

# 已在跑？
if [[ -f "$PID_FILE" ]] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null; then
  echo "VoiceScribe 已在运行（PID $(cat "$PID_FILE")）→ http://127.0.0.1:$PORT"
  echo "如需重启：./stop.sh && ./start.sh"
  exit 0
fi

# 端口被别的东西占了？（避免起来一半报错难排查）
if lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
  echo "✗ 端口 $PORT 已被占用（不是本服务的 PID 文件）：" >&2
  lsof -nP -iTCP:"$PORT" -sTCP:LISTEN | tail -n +2 >&2
  echo "  请先停掉占用者，或改 .env 的 VS_PORT。" >&2
  exit 1
fi

# 依赖与凭据自检（失败会指出缺哪个键，TC-006）
if ! uv run python -m src.cli selftest; then
  echo "✗ 自检未通过，服务未启动（按上面列出的缺失项补齐后重试）。" >&2
  exit 1
fi

mkdir -p "$LOG_DIR"

# 后台启动：nohup + setsid 语义（父 shell 退出不受影响）
nohup uv run python -m src.main >>"$BOOT_LOG" 2>&1 &
echo $! >"$PID_FILE"

# 健康探测（最多等 20s）
ok=0
for _ in $(seq 1 40); do
  if curl -sf -m 1 "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1; then ok=1; break; fi
  if ! kill -0 "$(cat "$PID_FILE")" 2>/dev/null; then break; fi
  sleep 0.5
done

if [[ "$ok" != "1" ]]; then
  echo "✗ 服务未就绪，最后 20 行启动日志：" >&2
  tail -20 "$BOOT_LOG" >&2 || true
  rm -f "$PID_FILE"
  exit 1
fi

echo "✓ VoiceScribe 已启动（PID $(cat "$PID_FILE")）"
echo "  打开浏览器 → http://127.0.0.1:$PORT"
echo "  日志：tail -f $LOG_FILE"
echo "  停止：./stop.sh"
