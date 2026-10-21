#!/usr/bin/env bash
# preview.sh —— 一键预览：确认服务在跑，然后打开浏览器。（开发完看效果就这条）
#
# 与 ./start.sh 只差「怎么起」，起完状态完全一样：
#   ./start.sh    在你自己的终端窗口里起 —— 适合日常手动操作
#   ./preview.sh  把 start.sh 放进独立会话再起 —— 适合启动器 / IDE / 自动化脚本
#
# 为什么必须有这一条：父会话结束时，同一会话里的后台进程会被一起收掉。从启动器或自动化
# 脚本里直接跑 start.sh，服务会在父会话结束的瞬间消失 —— 症状就是「链接给了却打不开」。
# 独立会话（Linux 上叫 setsid）能让它活下来；macOS 没有 setsid 命令，所以借 python 的
# start_new_session 达到同样效果。
#
# 幂等：已经在跑就直接开浏览器，不会起出第二个进程。
# 停：./stop.sh    查：./status.sh    只占 8787 一个端口（H7）。
set -euo pipefail
cd "$(dirname "$0")"

PORT="${VS_PORT:-8787}"
URL="http://127.0.0.1:${PORT}"
PID_FILE="voicescribe.pid"
LAUNCH_LOG="logs/preview.out"
WAIT_TRIES=60   # 60 次 × 0.5s = 30s，比 start.sh 自己的 20s 探测留出余量

health_ok() {
  curl -sf -m 2 "${URL}/api/health" >/dev/null 2>&1
}

if health_ok; then
  echo "✓ 服务已在运行，直接开预览"
else
  mkdir -p logs
  echo "启动服务（独立会话，父进程退出不受影响）…"
  # 这里只负责「脱离当前会话」，其余全部交给 start.sh：
  # 命令预检 / 依赖自检 / 端口占用检查 / PID 文件 / 健康探测，一份逻辑不重复实现。
  uv run python -c 'import subprocess,sys
subprocess.Popen(["/bin/bash","./start.sh"], cwd=sys.argv[1], start_new_session=True,
                 stdin=subprocess.DEVNULL,
                 stdout=open(sys.argv[2],"ab"), stderr=subprocess.STDOUT)' "$(pwd)" "${LAUNCH_LOG}"

  ok=0
  for _ in $(seq 1 "${WAIT_TRIES}"); do
    if health_ok; then ok=1; break; fi
    sleep 0.5
  done
  if [[ "${ok}" != "1" ]]; then
    echo "✗ 服务未就绪，启动日志最后 20 行：" >&2
    tail -20 "${LAUNCH_LOG}" >&2 || true
    exit 1
  fi
  echo "✓ 服务已启动（PID $(cat "${PID_FILE}" 2>/dev/null || echo '?')）"
fi

echo "  首页     → ${URL}"
echo "  实时录制 → ${URL}/record.html"
echo "  声纹库   → ${URL}/speakers.html"
echo "  设置     → ${URL}/settings.html"
echo "  停止服务 → ./stop.sh"

# VS_NO_OPEN=1 只打印地址不开浏览器（自动化 / 测试用）
if [[ "${VS_NO_OPEN:-0}" != "1" ]] && command -v open >/dev/null 2>&1; then
  open "${URL}"
fi

