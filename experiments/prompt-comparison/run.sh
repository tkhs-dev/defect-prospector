#!/usr/bin/env bash
# 1プロジェクト・1 style のプロンプト比較実験を実行する（README.md）
# 使い方: run.sh <project> <style>
set -u
cd "$(dirname "$0")/../.."
export PATH="$HOME/.cargo/bin:$PATH"
p=$1; s=$2; OUT=experiments/prompt-comparison
echo "=== $(date '+%F %T') start $p ($s)"
uv run python experiments/prompt_comparison.py --project "$p" --style "$s" 2>&1 | tee -a "$OUT/$p-$s.log"
echo "=== $(date '+%F %T') end $p ($s) (exit ${PIPESTATUS[0]})"
