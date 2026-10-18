#!/usr/bin/env bash
# release.sh —— 一条命令发版（发版纪律的落点）。
#
#   跑门禁 → bump 版本号 → 写更新说明(CHANGELOG) → 提交 → 打 tag → 推 GitHub → 建 Release
#
# 用法：
#   ./release.sh "修了 A，优化了 B"                  # 默认 bump patch：0.3.0 → 0.3.1
#   ./release.sh minor "新增了 C"                    # 0.3.x → 0.4.0
#   ./release.sh major "不兼容的改动"                 # 0.x → 1.0.0
#   ./release.sh "只改了文档" --no-bump              # 不升版本号（确实没有代码行为变化时才用）
#   VS_SKIP_TESTS=1 ./release.sh "…"                 # 跳过长测试（紧急发版用，门禁其余照跑）
#   ./release.sh "…" --dry-run                       # 预演：跑门禁 + 打印将要写的内容，不改任何文件
#
# 与界面右上角的关系（这是本脚本存在的核心理由）：
#   它改的是 src/__init__.py 的 __version__，而 /api/health 返回的 version 正是这个值，
#   界面右上角显示的「运行中 vX.Y.Z · <短sha>」就直接来自它。所以发出去的那一版
#   和页面上看到的那一版**永远一致**，不存在需要手工同步的第二处。
set -euo pipefail
cd "$(dirname "$0")"

REPO_SLUG="qingcaoyuyang/VoiceScribe"
BRANCH="master"

BUMP="patch"
NOTE=""
DO_BUMP=1
DRY=0
for arg in "$@"; do
  case "$arg" in
    patch|minor|major) BUMP="$arg" ;;
    --no-bump) DO_BUMP=0 ;;
    --dry-run) DRY=1 ;;
    --) ;;
    -*) echo "✗ 未知参数：${arg}（用法见脚本头部注释）" >&2; exit 2 ;;
    *) NOTE="$arg" ;;
  esac
done

if [[ -z "$NOTE" ]]; then
  echo "✗ 必须给出本次更新说明（它会进 CHANGELOG 与 GitHub Release）。" >&2
  echo "  例：./release.sh \"修复工程页说话人卡片偶尔不刷新的问题\"" >&2
  exit 2
fi

# python 解释器：优先项目 venv（本机 python 不在 PATH 时的唯一可靠来源），退回 uv。
PY=""
if [[ -x ".venv/bin/python" ]]; then
  PY=".venv/bin/python"
elif command -v uv >/dev/null 2>&1; then
  PY="uv run python"
fi
if [[ -z "$PY" ]]; then
  echo "✗ 找不到 python（.venv/bin/python 或 uv run）" >&2
  exit 1
fi

require_cmd() {
  if ! command -v "$1" >/dev/null 2>&1; then
    echo "✗ 缺少命令：$1  $2" >&2
    exit 1
  fi
}
require_cmd git "发版必须用 git"
require_cmd gh  "安装并 gh auth login：brew install gh"

# ── 0. 前置：远端、分支、有没有东西要发 ─────────────────────────────────────
git remote get-url origin >/dev/null 2>&1 || {
  echo "✗ 没有 origin 远端。先建库：gh repo create $REPO_SLUG --private --source=. --remote=origin" >&2
  exit 1
}
if [[ -z "$(git status --porcelain)" ]]; then
  echo "✓ 工作树是干净的，没有待发内容（若只想重发当前版本，用 git push 即可）"
  exit 0
fi

echo "── 1/6 门禁检查 ───────────────────────────────────────────"
$PY -m ruff check src tests scripts
$PY -m mypy src
if command -v node >/dev/null 2>&1; then
  # 必须按 ES module 解析：node --check 对 .js 走 CommonJS script 模式，遇到 import 就放弃，
  # 括号不配对这类真错会被吞掉（v0.11.0 设置页整页白屏就是这么漏出去的）。
  for f in web/js/*.js; do node --check --input-type=module < "${f}"; done
  echo "✓ 前端语法检查通过（$(ls web/js/*.js | wc -l | tr -d " ") 个 JS）"
else
  echo "… 本机没有 node，跳过前端语法检查" >&2
fi
$PY scripts/check_no_secrets.py
if [[ "${VS_SKIP_TESTS:-0}" == "1" ]]; then
  echo "… VS_SKIP_TESTS=1，跳过全量回归（不建议常用）" >&2
else
  $PY -m pytest -q
fi

# ── 2. 版本号 ─────────────────────────────────────────────────────────────
CUR="$($PY scripts/version.py get)"
PREV_TAG="$(git describe --tags --abbrev=0 2>/dev/null || echo "")"
if [[ "$DO_BUMP" == "1" ]]; then
  NEW="$($PY scripts/version.py bump "$BUMP")"
  $PY scripts/version.py set "$NEW"
else
  NEW="$CUR"
  echo "… --no-bump：版本号保持 $NEW"
fi
TAG="v$NEW"

if git rev-parse -q --verify "refs/tags/$TAG" >/dev/null; then
  echo "✗ tag $TAG 已存在。若不是要重发，请换一个 bump 级别。" >&2
  exit 1
fi

# ── 3. 更新说明（CHANGELOG + GitHub Release 共用一份正文）───────────────────
TODAY="$(date +%Y-%m-%d)"
STAMP="$(date +%Y-%m-%d\ %H:%M)"
NOTES_FILE="$(mktemp -t voicescribe-release-notes)"
# 改动清单直接从工作树统计（不用暂存区）：预演时也不能留下任何暂存副作用。
CHANGED_STAT="$(git diff --stat | tail -1)"
UNTRACKED="$(git ls-files --others --exclude-standard | wc -l | tr -d " ")"
{ 
  echo "## [$NEW] - $TODAY"
  echo ""
  echo "$NOTE"
  echo ""
  if [[ -n "$CHANGED_STAT" || "$UNTRACKED" != "0" ]]; then
    echo "### 本次改动"
    echo ""
    echo '```'
    [[ -n "$CHANGED_STAT" ]] && echo "$CHANGED_STAT"
    [[ "$UNTRACKED" != "0" ]] && echo "新增文件 $UNTRACKED 个"
    echo '```'
    echo ""
  fi
  if [[ -n "$PREV_TAG" ]]; then
    COMMITS="$(git log --no-merges --pretty="- %s (%h)" "${PREV_TAG}..HEAD" || true)"
    if [[ -n "$COMMITS" ]]; then
      echo "### 提交"
      echo ""
      echo "$COMMITS"
      echo ""
    fi
  fi
  echo "### 校验"
  echo ""
  echo "- 门禁：ruff / mypy / node --check / 凭据扫描 / pytest 全绿"
  echo "- 界面版本：右上角显示 \`v${NEW}\`（与本次 Release 对应）"
} > "$NOTES_FILE"

if [[ "$DRY" == "1" ]]; then
  echo ""
  echo "… --dry-run：以上为预演，未提交、未打 tag、未推送。将要发布的说明如下："
  echo "───────────────────────────────────────────────────────────"
  cat "$NOTES_FILE"
  echo "───────────────────────────────────────────────────────────"
  if [[ "$DO_BUMP" == "1" ]]; then
    $PY scripts/version.py set "$CUR" >/dev/null   # 预演不留副作用：版本号改回原值
    echo "（版本号仍为 ${CUR}）"
  fi
  rm -f "$NOTES_FILE"
  exit 0
fi

# CHANGELOG：最新在最上；文件不存在先写标题头。
if [[ ! -f CHANGELOG.md ]]; then
  {
    echo "# 更新日志 · VoiceScribe"
    echo ""
    echo "本项目每一次代码改动都会发一个版本：版本号写在 \`src/__init__.py\`（单一事实源），"
    echo "界面右上角与 GitHub Release 都读它。发版请用 \`./release.sh \"说明\"\`，不要手改版本号。"
    echo ""
  } > CHANGELOG.md
fi
BODY="$(cat "$NOTES_FILE")"
{
  head -n 5 CHANGELOG.md
  echo ""
  echo "$BODY"
  echo ""
  tail -n +6 CHANGELOG.md
} > CHANGELOG.md.tmp && mv CHANGELOG.md.tmp CHANGELOG.md

# ── 4. 提交 + 打 tag ──────────────────────────────────────────────────────
git add -A
git commit -q -m "release($TAG): $NOTE"
git tag -a "$TAG" -m "$TAG — $NOTE"
echo "✓ 已提交并打 tag：$TAG"

# ── 5. 推 GitHub（分支 + 全部 tag）─────────────────────────────────────────
git push -q origin "${BRANCH}"
git push -q origin "$TAG"
echo "✓ 已推送到 ${REPO_SLUG}（分支 ${BRANCH} + tag ${TAG}）"

# ── 6. GitHub Release（版本说明的线上落点）─────────────────────────────────
if gh release create "$TAG" --repo "$REPO_SLUG" --title "$TAG · $NOTE" --notes-file "$NOTES_FILE"; then
  echo "✓ Release 已创建"
else
  echo "… Release 创建失败（代码与 tag 已推成功，可稍后手动补：gh release create $TAG --notes-file …）" >&2
fi
rm -f "$NOTES_FILE"

echo ""
echo "───────────────────────────────────────────────────────────"
echo "✓ 发版完成：${TAG}   （${STAMP}）"
echo "  GitHub   → https://github.com/${REPO_SLUG}/releases/tag/${TAG}"
echo "  代码     → https://github.com/${REPO_SLUG}/commit/$(git rev-parse --short HEAD)"
echo "  看界面   → ./stop.sh && ./preview.sh   右上角应显示 v${NEW} · $(git rev-parse --short HEAD)"
