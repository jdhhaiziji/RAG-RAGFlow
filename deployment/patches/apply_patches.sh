#!/usr/bin/env bash
# apply_patches.sh — 把本仓 RAGFlow 补丁套到指定版本源文件(N6 资产化,2026-10-23)。
#
# 用法:
#   ./apply_patches.sh <version>            # 从 GitHub 拉该版本原始文件→打补丁→出 ragflow/patches-next/
#   ./apply_patches.sh v0.27.2
#
# 输出: ../patches-next/<file>  可直接整文件 bind-mount(与现有 patches/ 同用法),
#       或复制进 ragflow/patches/ 完成升级切换。
# 判据: patch 不能干净适用(含 fuzz>0)即失败退出 —— 补丁漂移必须人工重放,不静默。
set -euo pipefail
VER="${1:?用法: apply_patches.sh <version 如 v0.27.2>}"
HERE="$(cd "$(dirname "$0")" && pwd)"
PATCHES="$HERE/../patchfiles"
OUT="$HERE/patches-next"
rm -rf "$OUT"; mkdir -p "$OUT"

declare -A PATHS=(
  [naive.py]="rag/app/naive.py"
  [misc_utils.py]="common/misc_utils.py"
  [file_service.py]="api/db/services/file_service.py"
  [pdf_parser.py]="deepdoc/parser/pdf_parser.py"
)

for f in "${!PATHS[@]}"; do
  src="/tmp/pristine_${VER}_${f}"
  # contents API 走 base64(raw 偶发 404/超时,实测 v0.27.2 misc_utils)
  curl -s --max-time 60 "https://api.github.com/repos/infiniflow/ragflow/contents/${PATHS[$f]}?ref=$VER" \
    | python3 -c "import json,sys,base64; d=json.load(sys.stdin); sys.stdout.buffer.write(base64.b64decode(d['content']))" \
    > "$src"
  [ "$(stat -c%s "$src")" -lt 500 ] && { echo "❌ 拉取失败 $f@$VER"; exit 1; }
  cp "$src" "$OUT/$f"
  # --fuzz=0:任何 fuzz 都算失败(补丁漂移显式暴露)
  ( cd "$OUT" && patch -p1 --fuzz=0 --silent < "$PATCHES/$f.patch" ) \
    && echo "✅ $f@$VER" || { echo "❌ $f@$VER 补丁冲突,需人工重放(对照 ragflow/patchfiles/$f.patch)"; exit 1; }
done
echo "完成: $OUT/(4 文件,整文件可直接 bind-mount)"
