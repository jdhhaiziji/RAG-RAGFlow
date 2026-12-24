#!/usr/bin/env bash
# switch_to_0.27.2.sh — 生产切换到 ragflow-gpu:v0.27.2(N1,2026-10-23 影子验证全绿后定稿)。
#
# 前置(全部已满足):
#   · ragflow-gpu:v0.27.2 镜像已构建(0329538f76f6,冒烟:v0.27.2/CUDA provider/RTX6000Ada/P4 3×20)
#   · ragflow/patches/patches-next/ 四文件为 0.27.2+补丁版(apply_patches.sh --fuzz=0 生成)
#   · 备份:mysql_data 快照或 phase3_archive 已跑(docker-compose 数据盘 /mnt/ssd4t/ragflow)
# 用法: 周六低峰窗口 ./switch_to_0.27.2.sh [--yes]
set -euo pipefail
YES="${1:-}"
HERE="$(cd "$(dirname "$0")" && pwd)"   # = ragflow/
cd "$HERE"

if [ "$YES" != "--yes" ]; then
  echo "dry-run。将执行:"
  echo "  1. cp patches/patches-next/*.py patches/   (原 0.27.0 版整文件备份到 patches/v0.27.0/)"
  echo "  2. docker compose -f docker-compose.yml -f docker-compose.override.yml 停 ragflow-cpu"
  echo "  3. override.yml: image: ragflow-gpu:latest → ragflow-gpu:v0.27.2"
  echo "  4. 起 ragflow-cpu + 等 health"
  echo "  5. .venv/bin/python scripts/route_health_check.py(五路线全绿才收工)"
  echo "确认加 --yes"
  exit 0
fi

TS=$(date +%Y%m%d_%H%M%S)
mkdir -p patches/v0.27.0
for f in naive.py misc_utils.py file_service.py pdf_parser.py; do
  cp "patches/$f" "patches/v0.27.0/$f"          # 留 0.27.0 版原样
  cp "patches/patches-next/$f" "patches/$f"      # 换 0.27.2 版
done
cp docker-compose.override.yml "docker-compose.override.yml.bak-$TS"
sed -i 's|image: ragflow-gpu:latest|image: ragflow-gpu:v0.27.2|' docker-compose.override.yml

docker compose -f docker-compose.yml -f docker-compose.override.yml stop ragflow-cpu || true
docker compose -f docker-compose.yml -f docker-compose.override.yml up -d ragflow-cpu
echo "等待 120s 后跑看护…"; sleep 120
exec ../.venv/bin/python -X utf8 ../scripts/route_health_check.py
