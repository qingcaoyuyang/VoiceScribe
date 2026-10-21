#!/usr/bin/env bash
# restore.sh —— 一键恢复（S5 T-153）
# 用法：./restore.sh backups/voicescribe-<时间戳>.tar.gz
# 安全下限：先在临时目录校验（结构 + 声纹能否用随包密钥解开），再覆盖现状；覆盖前留自动快照。
set -euo pipefail
cd "$(dirname "$0")"

DATA_DIR="data"
DB_FILE="${DATA_DIR}/voicescribe.db"
KEY_FILE="${DATA_DIR}/.keyfile"
PID_FILE="voicescribe.pid"

file="${1:-}"
if [[ -z "${file}" || ! -f "${file}" ]]; then
  echo "用法：./restore.sh <backups/voicescribe-*.tar.gz>" >&2
  exit 2
fi

# 一次只认一个包：`restore.sh backups/*.tar.gz` 展开成多个时，静默取第一个会恢复错包
# —— 老的、明文声纹的包被恢复上去，用户看到的是「声纹库莫名回退」（真事故）。
if [[ $# -ne 1 ]]; then
  echo "✗ 只接受一个备份包（收到 $# 个）：请明确指定要恢复的那一个。" >&2
  exit 2
fi

# 1) 服务必须停着：运行中的库被整文件替换，等于读到半截数据
if [[ -f "${PID_FILE}" ]] && kill -0 "$(cat "${PID_FILE}")" 2>/dev/null; then
  echo "✗ 服务正在运行（PID $(cat "${PID_FILE}")），请先 ./stop.sh 再恢复。" >&2
  exit 1
fi

# 2) 先看清包里有什么：拒绝 .env、绝对路径、.. 穿越
entries="$(tar -tzf "${file}")"
if printf '%s\n' "${entries}" | grep -q '\.env'; then
  echo "✗ 该包内含 .env —— 正常备份不会这样，拒绝恢复。" >&2
  exit 1
fi
if printf '%s\n' "${entries}" | grep -qE '(^/|(^|/)\.\.(/|$))'; then
  echo "✗ 该包含绝对路径或 .. 路径，拒绝恢复。" >&2
  exit 1
fi
if ! printf '%s\n' "${entries}" | grep -q 'data/voicescribe.db$'; then
  echo "✗ 该包里没有 data/voicescribe.db，不是 VoiceScribe 备份。" >&2
  exit 1
fi

PYTHON=""
if [[ -x ".venv/bin/python" ]]; then
  PYTHON=".venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
  PYTHON="python3"
fi
if [[ -z "${PYTHON}" ]]; then
  echo "✗ 找不到 python，无法校验备份包。" >&2
  exit 1
fi

# 3) 解到临时目录校验，绝不直接覆盖现状
stage="$(mktemp -d)"
trap 'rm -rf "$stage"' EXIT
tar -xzf "${file}" -C "${stage}"

staged_db="${stage}/data/voicescribe.db"
staged_key="${stage}/data/.keyfile"
if [[ ! -f "${staged_db}" ]]; then
  echo "✗ 包里没有 data/voicescribe.db。" >&2
  exit 1
fi

echo "校验备份包（结构 + 声纹解密）…"
"${PYTHON}" - "${stage}" <<'PY'
import pathlib
import sqlite3
import sys

stage = pathlib.Path(sys.argv[1])
data_dir = stage / "data"
sys.path.insert(0, ".")

try:
    from src.storage import db, repo_speakers
    from src.util.crypto import CryptoError, get_box
except Exception as exc:  # 在仓库目录之外运行
    print(f"✗ 加载校验模块失败（请在 VoiceScribe 目录下运行 ./restore.sh）：{exc}")
    sys.exit(5)

db.close_thread_connection()
db.init_db(data_dir / "voicescribe.db")          # 顺带验证迁移能跑通
if (data_dir / ".keyfile").exists():
    # 恢复校验必须以包内密钥为准：当前机器钥匙串可能属于另一套数据。
    repo_speakers.set_secret_box(get_box(data_dir, prefer_file=True), required=True)
    print("  密钥来源：包内 data/.keyfile（不读取本机钥匙串）")
else:
    repo_speakers.set_secret_box(get_box(data_dir), required=True)
    print("  密钥来源：包内无 .keyfile，回退本机钥匙串")

try:
    rows = repo_speakers.list_speakers(include_archived=True)
except CryptoError as exc:
    print(f"✗ 声纹库无法用随包密钥解密：{exc}")
    print("  多半是主密钥不匹配（例如密钥只存在于另一台机器的钥匙串里）。")
    sys.exit(4)

broken = [r.id for r in rows if r.center is None or r.center.shape != (192,)]
if broken:
    print(f"✗ {len(broken)} 条声纹中心向量损坏，拒绝恢复。")
    sys.exit(4)

con = sqlite3.connect(data_dir / "voicescribe.db")
projects = con.execute("SELECT count(*) FROM projects").fetchone()[0]
samples = con.execute("SELECT count(*) FROM speaker_samples").fetchone()[0]
con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
con.close()
db.close_thread_connection()

print(f"  ✓ 结构与声纹均可读：工程 {projects} 个 / 声纹 {len(rows)} 人 / 样本 {samples} 条")
PY

# 4) 覆盖前留一份自动快照（出错可原地回滚）
stamp="$(date +%Y%m%d-%H%M%S)"
rollback="${DATA_DIR}/.restore-rollback-${stamp}"
mkdir -p "${rollback}"
if [[ -f "${DB_FILE}" ]]; then
  cp -p "${DB_FILE}" "${rollback}/voicescribe.db"
fi
if [[ -f "${KEY_FILE}" ]]; then
  cp -p "${KEY_FILE}" "${rollback}/.keyfile"
fi

# 5) 落地
mkdir -p "${DATA_DIR}"
cp -p "${staged_db}" "${DB_FILE}"

key_note="包内无密钥，保留本机现有密钥"
if [[ -f "${staged_key}" ]]; then
  cp -p "${staged_key}" "${KEY_FILE}"
  chmod 600 "${KEY_FILE}"
  key_note="已用包内 data/.keyfile 覆盖（权限 600）"
fi

proj_note="包内无工程目录，未动现有工程"
if [[ -d "${stage}/data/projects" ]]; then
  if [[ -d "${DATA_DIR}/projects" ]]; then
    mv "${DATA_DIR}/projects" "${DATA_DIR}/projects.pre-restore-${stamp}"
  fi
  cp -R -p "${stage}/data/projects" "${DATA_DIR}/projects"
  proj_note="已恢复工程目录（原目录另存为 data/projects.pre-restore-${stamp}）"
fi

echo "✓ 恢复完成"
echo "  数据库：${DB_FILE}"
echo "  主密钥：${key_note}"
echo "  工程：${proj_note}"
echo "  回滚快照：${rollback}（回滚：cp -p ${rollback}/voicescribe.db ${DB_FILE}）"
echo "  下一步：./start.sh，再到界面确认声纹库与工程"
