#!/usr/bin/env bash
# backup.sh —— 一键备份（S5 T-153）
# 内容：数据库（含声纹库）+ 可选主密钥 + 可选工程目录；**绝不含 .env**。
# 默认不把主密钥放进同一个包：否则拿到备份即可解密声纹，违背本地隐私定位。
# 用法：./backup.sh [--with-projects] [--with-key [--yes]]
#       产物：backups/voicescribe-<时间戳>.tar.gz
set -euo pipefail
cd "$(dirname "$0")"

DATA_DIR="data"
DB_FILE="${DATA_DIR}/voicescribe.db"
KEY_FILE="${DATA_DIR}/.keyfile"
PROJECTS_DIR="${DATA_DIR}/projects"
BACKUP_DIR="backups"
WITH_PROJECTS=0
WITH_KEY=0
ASSUME_YES=0

for arg in "$@"; do
  case "${arg}" in
    --with-projects) WITH_PROJECTS=1 ;;
    --with-key) WITH_KEY=1 ;;
    --yes) ASSUME_YES=1 ;;
    -h|--help) echo "用法：./backup.sh [--with-projects] [--with-key [--yes]]"; exit 0 ;;
    *) echo "✗ 未知参数：${arg}（只支持 --with-projects / --with-key / --yes）" >&2; exit 2 ;;
  esac
done

command -v tar >/dev/null 2>&1 || { echo "✗ 缺少 tar" >&2; exit 1; }
[[ -f "${DB_FILE}" ]] || { echo "✗ 找不到数据库 ${DB_FILE}（服务还没启动过？）" >&2; exit 1; }

# BUG-43 A：密钥和数据库放在同一个包里，等于拿到包就能解密声纹库。
# 因此 --with-key 不是普通开关，而是一次高风险动作：
#   · 有人在终端前 → 必须亲手输入 yes；
#   · 自动化/非交互 → 必须显式 --yes，防止旧脚本静默复制密钥。
if [[ "${WITH_KEY}" == "1" && "${ASSUME_YES}" != "1" ]]; then
  if [[ ! -t 0 ]]; then
    echo "✗ --with-key 需要风险确认；非交互执行请显式加 --yes" >&2
    exit 2
  fi
  echo "⚠ 本操作会把主密钥打包；拿到该备份的人可解密声纹库。"
  read -r -p "确认请完整输入 yes（其他任何输入都会取消）：" answer
  if [[ "${answer}" != "yes" ]]; then
    echo "✗ 未确认，未生成备份" >&2
    exit 2
  fi
fi

PYTHON=""
if [[ -x ".venv/bin/python" ]]; then
  PYTHON=".venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
  PYTHON="python3"
fi

# WAL 落盘：不 checkpoint 的话，最新写入还留在 -wal 里，备份出来是「上一次的库」
if [[ -n "${PYTHON}" ]]; then
  "${PYTHON}" - <<'PY'
import sqlite3

con = sqlite3.connect("data/voicescribe.db", timeout=10)
try:
    row = con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
finally:
    con.close()
if row and int(row[0]) != 0:
    print("… 数据库正被占用，WAL 未完全落盘（备份仍可用，但可能略旧）")
PY
else
  echo "… 未找到 python，跳过 WAL 落盘（备份可能略旧）" >&2
fi

ts="$(date +%Y%m%d-%H%M%S)"
# 版本号纯属清单里的说明文字：取不到（比如脚本被单独拷出去跑）也不该让备份失败
version="$(sed -n 's/^__version__ = "\(.*\)"/\1/p' src/__init__.py 2>/dev/null || true)"
version="${version:-未知}"
commit="$(git rev-parse --short HEAD 2>/dev/null || echo '非-git-工作区')"

mkdir -p "${BACKUP_DIR}"
out="${BACKUP_DIR}/voicescribe-${ts}.tar.gz"

stage="$(mktemp -d)"
trap 'rm -rf "$stage"' EXIT

mkdir -p "${stage}/data"
cp -p "${DB_FILE}" "${stage}/data/voicescribe.db"

key_note="未包含（data/.keyfile 不存在）"
if [[ -f "${KEY_FILE}" ]]; then
  if [[ "${WITH_KEY}" == "1" ]]; then
    cp -p "${KEY_FILE}" "${stage}/data/.keyfile"
    chmod 600 "${stage}/data/.keyfile"
    key_note="已包含 data/.keyfile（--with-key；此包可解密声纹，请单独保管）"
  else
    key_note="未包含（默认安全模式；需要整机灾备时显式加 --with-key）"
  fi
fi

proj_note="未包含（需要时加 --with-projects）"
if [[ "${WITH_PROJECTS}" == "1" ]]; then
  if [[ -d "${PROJECTS_DIR}" ]]; then
    mkdir -p "${stage}/data/projects"
    cp -R -p "${PROJECTS_DIR}/." "${stage}/data/projects/"
    proj_note="已包含 data/projects（$(du -sh "${PROJECTS_DIR}" | cut -f1)）"
  else
    proj_note="目录不存在，跳过"
  fi
fi

{
  echo "VoiceScribe 备份清单"
  echo "生成时间: ${ts}"
  echo "版本: ${version}"
  echo "Git 提交: ${commit}"
  echo "数据库: data/voicescribe.db（$(du -h "${DB_FILE}" | cut -f1)）"
  echo "主密钥: ${key_note}"
  echo "工程目录: ${proj_note}"
  echo "备份范围不含 .env —— 凭据永不进备份包"
} > "${stage}/MANIFEST.txt"

tar -czf "${out}" -C "${stage}" .

# 红线自检：包内出现 .env 就自毁产物（TC-176）
if tar -tzf "${out}" | grep -q '\.env'; then
  rm -f "${out}"
  echo "✗ 备份包内出现 .env，已删除该产物。请把这条当缺陷上报。" >&2
  exit 1
fi

echo "✓ 备份完成：${out}（$(du -h "${out}" | cut -f1)）"
echo "  主密钥：${key_note}"
echo "  工程：${proj_note}"
if [[ -f "${KEY_FILE}" ]]; then
  if [[ "${WITH_KEY}" == "1" ]]; then
    echo "  ⚠ 本包内含主密钥，等同于声纹库钥匙：请与普通备份分开保管。"
  else
    echo "  ⚠ 主密钥未进包：请单独保管 data/.keyfile；缺了它声纹库无法恢复。"
  fi
elif [[ "$(uname -s)" == "Darwin" ]]; then
  echo "  ⚠ 主密钥在 macOS 钥匙串里（不在备份包内）：换机恢复前先在钥匙串恢复该密钥。"
fi
echo "  恢复：./restore.sh ${out}"
