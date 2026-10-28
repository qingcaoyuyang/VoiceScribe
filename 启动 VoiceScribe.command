#!/usr/bin/env bash
# macOS 双击启动器：Finder 里双击本文件即可启动并打开 VoiceScribe。
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "${SCRIPT_DIR}"

if [[ ! -x ".venv/bin/python" ]]; then
  echo "✗ 未找到 .venv/bin/python"
  echo "  请先在项目目录完成 Python 虚拟环境安装。"
  if [[ -t 0 ]]; then
    read -r -p "按回车键关闭窗口…" _
  fi
  exit 1
fi

echo "正在启动 VoiceScribe…"
./preview.sh

if [[ -t 0 && "${VS_NO_OPEN:-0}" != "1" ]]; then
  echo
  read -r -p "服务已在后台运行；可直接关闭此窗口。按回车键继续…" _
fi
