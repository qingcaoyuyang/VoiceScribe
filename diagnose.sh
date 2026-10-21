#!/usr/bin/env bash
# diagnose.sh —— 一键诊断包（S5 T-154）
# 产物：logs/diag-<时间戳>.zip（版本 / 配置[脱敏] / 最近日志 / DB 统计 / 磁盘 / 失败任务）
# 硬约定：包内**不得有明文凭据**（TC-177）。脱敏必须是子串级的 —— API Key 是个普通 UUID，
# 正则认不出来，只有把本机真实凭据值登记进 Redactor 才可靠，所以内容生成放在 src/diag.py。
set -euo pipefail
cd "$(dirname "$0")"

LOG_DIR="logs"
PORT="${VS_PORT:-8787}"

PYTHON=""
if [[ -x ".venv/bin/python" ]]; then
  PYTHON=".venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
  PYTHON="python3"
fi
if [[ -z "${PYTHON}" ]]; then
  echo "✗ 找不到 python（.venv/bin/python 或 python3）" >&2
  exit 1
fi

mkdir -p "${LOG_DIR}"

# 服务在跑就顺手抓一份健康快照（脱敏后进包）；没跑也不影响出包 —— 诊断要在「起不来」时也能用。
snap="$(mktemp)"
trap 'rm -f "${snap}"' EXIT
health_note="服务未运行（未采集健康快照）"
if command -v curl >/dev/null 2>&1; then
  if curl -fsS --max-time 5 "http://127.0.0.1:${PORT}/api/health" -o "${snap}" 2>/dev/null; then
    health_note="已采集运行中服务的 /api/health"
  fi
fi

args=(diag --out "${LOG_DIR}")
if [[ -s "${snap}" ]]; then
  args+=(--health "${snap}")
fi

if ! "${PYTHON}" -m src.cli "${args[@]}"; then
  echo "✗ 诊断包生成失败（详见上面的报错）" >&2
  exit 1
fi

echo "  健康快照：${health_note}"
echo "  最近一份：$(ls -1t "${LOG_DIR}"/diag-*.zip 2>/dev/null | head -1)"
echo "  提示：包里只有状态与计数，不含音频、逐字稿与声纹向量；主密钥只报来源不报内容。"
