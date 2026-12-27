#!/usr/bin/env python
"""
テスト生成プロンプトの比較実験（llm.claude_code.prompt_style、experiments/prompt-comparison/README.md）。

修正行ミューテーション解析（experiments/mutation/）の標本のうち解析できたレコードについて、指定した
prompt_style でテストを生成し直し、同じ機械的確認（fix で PASS・修正を戻して FAIL）とレビューにかける。
確認できたら、そのテストで修正行のミューテーション解析を行い、dataset.db に記録済みの結果
（元の生成テストと既存テスト）と、同じ変異の上で比べる。

本番の bp generate-tests / bp mutation と違い、
  - dataset.db には一切書き込まない（レコードはメモリ上の複製を使う）
  - 結果はレコードごとに experiments/prompt-comparison/<project>-<style>.jsonl に追記する（再実行時は続きから）
  - LLM の使用量は dataset/prompt-comparison/llm-usage/ に、変異ごとの判定は
    dataset/prompt-comparison/mutation/ に保存する

使い方:
    uv run python experiments/prompt_comparison.py --project clap --style contrast
    uv run python experiments/prompt_comparison.py --summarize
"""
from __future__ import annotations

import argparse
import copy
import json
import logging
import sys
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from bug_prospector.adapters.llm import get_llm_adapter  # noqa: E402
from bug_prospector.adapters.tracker.github import GitHubAdapter  # noqa: E402
from bug_prospector.adapters.vcs.git import GitAdapter  # noqa: E402
from bug_prospector.config import ProjectConfig  # noqa: E402
from bug_prospector.core.models.record import FUNCTION_GENRES, MUT_CAUGHT, MUT_MISSED, MUT_TIMEOUT  # noqa: E402
from bug_prospector.core.mutation import MutationAnalyzer  # noqa: E402
from bug_prospector.core.storage import Storage  # noqa: E402
from bug_prospector.core.test_generator import TestGenerator  # noqa: E402
from bug_prospector.core.validator import Validator  # noqa: E402

logger = logging.getLogger("experiment")

OUT_DIR = ROOT / "experiments" / "prompt-comparison"
MUTATION_DIR = ROOT / "experiments" / "mutation"
ROUTE = "prompt_comparison"
KILLED = (MUT_CAUGHT, MUT_TIMEOUT)
VIABLE = (MUT_CAUGHT, MUT_MISSED, MUT_TIMEOUT)


def sample_ids(project: str) -> list[str]:
    """experiments/mutation/<project>.json の標本のうち、元の生成テストと既存テストの両方を解析できたもの。"""
    data = json.loads((MUTATION_DIR / f"{project}.json").read_text(encoding="utf-8"))
    return [
        r["bug_id"] for r in data["records"]
        if r["status"] == "measured" and not r["outdated"] and r.get("generated") and r.get("existing")
    ]


def outcomes(metrics) -> dict[str, tuple[str, str]]:
    """変異名 → (genre, outcome)。"""
    return {m.name: (m.genre, m.outcome) for m in metrics.mutants} if metrics else {}


def run(project: str, style: str, dataset_dir: Path, limit: int | None, bug_ids: list[str]) -> None:
    cfg = ProjectConfig.from_file(ROOT / f"{project}.yaml")
    cfg.llm.claude_code.prompt_style = style
    out_path = OUT_DIR / f"{project}-{style}.jsonl"
    done = set()
    if out_path.exists():
        done = {json.loads(line)["bug_id"] for line in out_path.read_text(encoding="utf-8").splitlines() if line}

    ids = bug_ids or sample_ids(project)
    todo = [i for i in ids if i not in done]
    if limit is not None:
        todo = todo[:limit]
    print(f"{project} / {style}: {len(ids)} record(s), {len(done)} done, {len(todo)} to run", flush=True)
    if not todo:
        return

    storage = Storage(dataset_dir)
    records = {r.id: r for r in storage.list_by_tracker(cfg.tracker_url)}
    slug = GitHubAdapter.parse_slug(cfg.tracker_url).replace("/", "-")
    local_repo = dataset_dir / "repos" / slug
    GitAdapter().ensure_repo(cfg.repo_url, local_repo)
    validator = Validator(cfg.language, cfg.validation, worktree_path=dataset_dir / "worktrees" / slug)
    exp_dir = dataset_dir / "prompt-comparison"
    llm = get_llm_adapter(cfg.llm, usage_log_path=exp_dir / "llm-usage" / f"{project}-{style}.jsonl")
    generator = TestGenerator(
        storage=None, validator=validator, llm=llm, llm_config=cfg.llm, lang_config=cfg.language,
    )
    analyzer = MutationAnalyzer(
        validator, cfg.language, cfg.mutation, report_dir=exp_dir / "mutation" / style / cfg.project_id,
    )
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    try:
        for i, bug_id in enumerate(todo, 1):
            original = records.get(bug_id)
            if original is None:
                print(f"[{i}/{len(todo)}] {bug_id}: not in dataset.db, skipped", flush=True)
                continue
            print(f"[{i}/{len(todo)}] {bug_id}", flush=True)
            record = copy.deepcopy(original)
            record.reproduction.generated_test = None
            usage_mark = len(llm.usage_records)
            status = generator.process(local_repo, record, with_existing=False, route=ROUTE)
            usage = llm.usage_records[usage_mark:]
            gen = record.reproduction.generation
            g = record.reproduction.generated_test
            row = {
                "bug_id": bug_id,
                "style": style,
                "finished_at": datetime.now(timezone.utc).isoformat(),
                "generation_status": status,
                "attempts": gen.attempts if gen else 0,
                "rejected_reviews": len(gen.rejected_reviews) if gen and gen.rejected_reviews else 0,
                "detail": gen.detail if gen else "",
                "cost_usd": sum(u.get("total_cost_usd") or 0 for u in usage),
                "llm_calls": [{"kind": u["kind"], "model": u["model"], "cost_usd": u.get("total_cost_usd")}
                              for u in usage],
                "case_names": g.case_names if g else [],
                "reproducing_cases": g.reproducing_cases if g else [],
                "files": [{"path": f.path, "content": f.content} for f in g.files] if g else [],
                "old_case_names": original.reproduction.generated_test.case_names,
                "old_generated": outcomes(original.mutation.generated),
                "existing": outcomes(original.mutation.existing),
            }
            if g is not None:
                info = analyzer.analyze(local_repo, record, compare_existing=False)
                row["mutation_status"] = info.status
                row["mutation_detail"] = info.detail
                row["new_generated"] = outcomes(info.generated)
                print(f"  confirmed: {len(g.case_names)} case(s); mutation {info.status}", flush=True)
            else:
                print(f"  {status}: {row['detail'][-200:]}", flush=True)
            with out_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
    finally:
        validator.close()


def summarize() -> None:
    """プロジェクト・style ごとに、確認率・ケース数・費用と、同じ変異の上での3者のスコアを出す。"""
    for path in sorted(OUT_DIR.glob("*.jsonl")):
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
        if not rows:
            continue
        confirmed = [r for r in rows if r["generation_status"] == "confirmed"]
        analyzed = [r for r in confirmed if r.get("mutation_status") == "measured"]
        print(f"\n== {path.stem}: {len(rows)} record(s)")
        print(f"  confirmed: {len(confirmed)}/{len(rows)}  "
              f"attempts(mean): {sum(r['attempts'] for r in rows) / len(rows):.2f}  "
              f"review rejections: {sum(r['rejected_reviews'] for r in rows)}  "
              f"cost: ${sum(r['cost_usd'] for r in rows):.2f}")
        if confirmed:
            print(f"  cases(mean): new {sum(len(r['case_names']) for r in confirmed) / len(confirmed):.2f}  "
                  f"old {sum(len(r['old_case_names']) for r in confirmed) / len(confirmed):.2f}")
        for kind in ("operator", "function"):
            # 3者がそろって解析できた（ビルドでき、判定が出た）変異だけで比べる
            n = 0
            kills = {"new": 0, "old": 0, "existing": 0}
            only = {"new_not_old": 0, "old_not_new": 0, "new_not_existing": 0, "existing_not_new": 0}
            for r in analyzed:
                for name, (genre, out_new) in r["new_generated"].items():
                    if (genre in FUNCTION_GENRES) != (kind == "function"):
                        continue
                    out_old = r["old_generated"].get(name, (None, None))[1]
                    out_ex = r["existing"].get(name, (None, None))[1]
                    if not all(o in VIABLE for o in (out_new, out_old, out_ex)):
                        continue
                    n += 1
                    k_new, k_old, k_ex = (out_new in KILLED, out_old in KILLED, out_ex in KILLED)
                    kills["new"] += k_new
                    kills["old"] += k_old
                    kills["existing"] += k_ex
                    only["new_not_old"] += k_new and not k_old
                    only["old_not_new"] += k_old and not k_new
                    only["new_not_existing"] += k_new and not k_ex
                    only["existing_not_new"] += k_ex and not k_new
            if n:
                pct = {k: f"{100 * v / n:.1f}%" for k, v in kills.items()}
                print(f"  {kind}: {n} mutant(s) in {len(analyzed)} record(s)  "
                      f"new {pct['new']}  old {pct['old']}  existing {pct['existing']}  {only}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--project", help="project config name (<project>.yaml)")
    ap.add_argument("--style", default="contrast", choices=["single", "contrast"])
    ap.add_argument("--bug-id", action="append", default=[])
    ap.add_argument("--limit", type=int)
    ap.add_argument("--dataset-dir", default=str(ROOT / "dataset"))
    ap.add_argument("--summarize", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if args.summarize:
        summarize()
        return
    if not args.project:
        ap.error("--project is required")
    run(args.project, args.style, Path(args.dataset_dir), args.limit, args.bug_id)


if __name__ == "__main__":
    main()
