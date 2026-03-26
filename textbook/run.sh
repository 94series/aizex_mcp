#!/bin/bash
# 用法:
#   ./textbook/run.sh textbook/runs/calculus_v1          # 正常运行
#   ./textbook/run.sh textbook/runs/calculus_v1 resume   # 续跑失败的
set -e
RUN_DIR="$1"
MODE="${2:-run}"

if [ -z "$RUN_DIR" ]; then
    echo "用法: $0 <run_dir> [run|resume]"
    echo "例如: $0 textbook/runs/calculus_v1"
    echo "      $0 textbook/runs/calculus_v1 resume"
    exit 1
fi

if [ ! -f "$RUN_DIR/config.yaml" ]; then
    echo "❌ 找不到 $RUN_DIR/config.yaml"
    exit 1
fi

echo "═══════════════════════════════════════"
echo "▶ Step 1: prepare (生成 job.json)"
echo "═══════════════════════════════════════"
python3 textbook/prepare.py "$RUN_DIR"

echo ""
echo "═══════════════════════════════════════"
echo "▶ Step 2: batch $MODE"
echo "═══════════════════════════════════════"
python3 -m src.batch "$MODE" "$RUN_DIR/job.json"