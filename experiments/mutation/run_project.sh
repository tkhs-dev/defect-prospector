#!/usr/bin/env bash
# 1プロジェクトの bp mutation を、README.md の標本の大きさ・seed で実行する
# 使い方: run_project.sh <project> <標本の件数>
set -u
cd "$(dirname "$0")/../.."
p=$1; n=$2; SEED=20261219; OUT=experiments/mutation
echo "=== $(date '+%F %T') start $p (sample $n, seed $SEED)"
uv run bp mutation -p "$p.yaml" --sample "$n" --seed "$SEED" --compare-existing --out "$OUT/$p.json" 2>&1 | tee "$OUT/$p.log"
echo "=== $(date '+%F %T') end $p (exit ${PIPESTATUS[0]})"
