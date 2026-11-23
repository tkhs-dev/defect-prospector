#!/usr/bin/env python
"""
再現テスト生成（bp generate-tests 相当）のモデル間比較実験。

同一のバグ集合に対して claude の opus / sonnet / haiku でテストを生成し、
いずれも同じ機械的検証（fix状態でPASS・ソース差分を逆パッチした状態でFAIL）にかけて
確認できたかどうか・試行回数・トークン使用量を比較する。

本番の `bp generate-tests` と違い、
  - dataset.db には一切書き込まない（llm_valid への昇格をしないので、同じレコードを
    何度でも・どのモデルでも対象にできる）
  - 確認できなかった試行で生成されたテストもすべてファイルとして保存する
  - 生成可否の事前判定（screening）は行わない（対象は screening 済みのものから選ぶ）

使い方:
    export PATH="$HOME/.cargo/bin:$PATH"          # asdf の rust shim を避ける
    uv run python experiments/model_comparison.py --model opus
    uv run python experiments/model_comparison.py --summarize
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bug_prospector.adapters.llm import get_llm_adapter  # noqa: E402
from bug_prospector.adapters.llm.base import LLMAdapter, TestGenerationTask  # noqa: E402
from bug_prospector.adapters.tracker.github import GitHubAdapter  # noqa: E402
from bug_prospector.adapters.vcs.git import GitAdapter  # noqa: E402
from bug_prospector.config import ProjectConfig  # noqa: E402
from bug_prospector.core.patch import split_diff  # noqa: E402
from bug_prospector.core.storage import Storage  # noqa: E402
from bug_prospector.core.validator import Validator, _new_test_files  # noqa: E402

logger = logging.getLogger("experiment")

# 比較対象のバグ（clap-rs/clap、いずれも screening で testable と判定済み）。
# 前半7件は以前 opus で生成テストが確認できたもの（＝テストで再現可能なことが実証済み）、
# 後半3件はまだ確認できていないもの。難易度の幅を持たせるための意図的な混合。
BUG_IDS = [
    "github-clap-rs-clap-1889",   # print_help() と --help の差異
    "github-clap-rs-clap-2130",   # ColoredHelp が Usage 見出しを色付けしない
    "github-clap-rs-clap-2499",   # flag_subcommands と引数リスト
    "github-clap-rs-clap-2624",   # min_values(0) と短縮形
    "github-clap-rs-clap-2792",   # ignore_case の unicode 対応
    "github-clap-rs-clap-3022",   # clap_generate: zsh の複数値引数
    "github-clap-rs-clap-3215",   # long_help() に long_version() が混入
    "github-clap-rs-clap-2712",   # 多層サブコマンドでの unnecessary braces 警告
    "github-clap-rs-clap-3245",   # default_value_t での unused_braces 警告
    "github-clap-rs-clap-3358",   # clap_man が [=<VALUE>] を描画しない
]

MODELS = ["opus", "sonnet", "haiku"]


class RecordingAdapter(LLMAdapter):
    """LLMAdapter をラップし、各試行で生成されたテストと使用量を記録する。"""

    def __init__(self, inner: LLMAdapter) -> None:
        self._inner = inner
        self.provider = inner.provider
        self.attempts: list[dict] = []
        self._bug_dir: Path | None = None

    def start_record(self, bug_dir: Path) -> None:
        self.attempts = []
        self._bug_dir = bug_dir
        self._usage_mark = len(getattr(self._inner, "usage_records", []))

    def generate_test(self, worktree: Path, task: TestGenerationTask, feedback: str | None = None) -> str:
        n = len(self.attempts) + 1
        entry: dict = {
            "attempt": n,
            # この試行に渡された、前回の試行の失敗理由（1回目は None）
            "feedback_in": feedback,
            "error": None,
            "files": {},
        }
        started = time.time()
        try:
            model = self._inner.generate_test(worktree, task, feedback)
            entry["model_reported"] = model
        except Exception as e:
            entry["error"] = str(e)[:4000]
            entry["model_reported"] = ""
            raise
        finally:
            entry["duration_sec"] = round(time.time() - started, 1)
            entry["usage"] = list(getattr(self._inner, "usage_records", [])[self._usage_mark:])
            self._usage_mark = len(getattr(self._inner, "usage_records", []))
            # 生成されたテストファイル（この試行が失敗しても保存する）
            try:
                files = _new_test_files(worktree, task.test_patterns)
            except Exception:
                files = {}
            entry["files"] = {p: len(src) for p, src in files.items()}
            if self._bug_dir is not None:
                for path, source in files.items():
                    out = self._bug_dir / f"attempt-{n}" / _safe_rel(path)
                    out.parent.mkdir(parents=True, exist_ok=True)
                    out.write_text(source, encoding="utf-8")
            self.attempts.append(entry)
        return model


def _safe_rel(file_path: str) -> Path:
    parts = [p for p in PurePosixPath(file_path.replace("\\", "/")).parts if p not in ("", ".", "..", "/")]
    return Path(*parts) if parts else Path("generated_test")


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "\n... [truncated]"


def run_model(args: argparse.Namespace) -> None:
    project = ProjectConfig.from_file(Path(args.project))
    project.llm.claude_code.model = args.model
    project.llm.claude_code.timeout = args.llm_timeout
    project.llm.max_attempts = args.max_attempts

    # worktree の作成は git リポジトリ側を cwd として走るため、相対パスのままだと
    # リポジトリ配下に作られてしまう。絶対パスに正規化しておく。
    dataset_dir = Path(args.dataset_dir).resolve()
    out_dir = (Path(args.out_dir) / args.model).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    _setup_logging(out_dir / "run.log")
    logger.info(f"model={args.model} max_attempts={args.max_attempts} bugs={len(BUG_IDS)}")

    storage = Storage(dataset_dir)
    by_id = {r.id: r for r in storage.list_all()}
    bug_ids = list(args.bug_id) if args.bug_id else BUG_IDS
    missing = [b for b in bug_ids if b not in by_id]
    if missing:
        raise SystemExit(f"records not found in dataset: {missing}")
    records = [by_id[b] for b in bug_ids]

    slug = GitHubAdapter.parse_slug(project.tracker_url).replace("/", "-")
    local_repo = dataset_dir / "repos" / slug
    GitAdapter().ensure_repo(project.repo_url, local_repo)

    # モデルごとに別のworktreeを使う（並列実行しても干渉しないようにするため）
    worktree_path = dataset_dir / "worktrees" / f"{slug}-cmp-{args.model}"
    validator = Validator(project.language, project.validation, worktree_path=worktree_path)
    usage_log = out_dir / "llm-usage.jsonl"
    adapter = RecordingAdapter(get_llm_adapter(project.llm, usage_log_path=usage_log))

    results: list[dict] = []
    try:
        for i, record in enumerate(records, 1):
            bug_dir = out_dir / record.id
            bug_dir.mkdir(parents=True, exist_ok=True)
            source_diff, _ = split_diff(record.fix.diff, project.language.test_patterns)
            limit = project.llm.max_context_chars
            task = TestGenerationTask(
                issue_title=record.source.title,
                issue_body=_truncate(record.source.body, limit),
                source_diff=_truncate(source_diff, limit),
                test_patterns=project.language.test_patterns,
                language=project.language.type,
                test_command=project.language.test_command,
                bug_id=record.id,
            )

            logger.info(f"[{i}/{len(records)}] {record.id}: generating with {args.model}")
            adapter.start_record(bug_dir)
            started = time.time()
            result = validator.validate_with_generated_test(
                repo_path=local_repo,
                fix_ref=record.fix.commit,
                source_diff=source_diff,
                llm=adapter,
                task=task,
                bug_id=record.id,
                max_attempts=args.max_attempts,
            )
            elapsed = round(time.time() - started, 1)

            attempts = adapter.attempts
            # 試行 k の失敗理由は、次の試行に渡された feedback（最後の試行は result.last_feedback）
            for k, a in enumerate(attempts):
                nxt = attempts[k + 1]["feedback_in"] if k + 1 < len(attempts) else None
                reason = nxt if nxt is not None else (None if result.confirmed else result.last_feedback)
                a["failure_feedback"] = _truncate(reason, 4000) if reason else None

            entry = {
                "bug_id": record.id,
                "issue_url": record.source.issue_url,
                "title": record.source.title,
                "model_requested": args.model,
                "confirmed": result.confirmed,
                "attempts_used": len(attempts),
                "max_attempts": args.max_attempts,
                "duration_sec": elapsed,
                "prior_validation_status": record.validation.status if record.validation else None,
                "fix_commit": record.fix.commit,
                "buggy_commit": record.repository.buggy_commit,
                "confirmed_test": (
                    {
                        "file_path": result.generated_test.file_path,
                        "function_name": result.generated_test.function_name,
                        "model": result.generated_test.model,
                        "attempts": result.generated_test.attempts,
                    }
                    if result.generated_test else None
                ),
                "attempt_log": attempts,
            }
            (bug_dir / "result.json").write_text(
                json.dumps(entry, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            results.append(entry)
            logger.info(
                f"[{i}/{len(records)}] {record.id}: "
                f"{'CONFIRMED' if result.confirmed else 'failed'} "
                f"({len(attempts)} attempt(s), {elapsed}s)"
            )
    finally:
        validator.close()
        (out_dir / "results.json").write_text(
            json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

    confirmed = sum(1 for r in results if r["confirmed"])
    logger.info(f"done: {confirmed}/{len(results)} confirmed  -> {out_dir}")


def summarize(args: argparse.Namespace) -> None:
    """各モデルの results.json を突き合わせ、summary.json / summary.md を書き出す。"""
    root = Path(args.out_dir)
    # results.json（実行終了時に書かれる）ではなく、レコード単位の result.json を集める。
    # 途中で中断された実行でも、そこまでの結果を集計できるようにするため。
    per_model: dict[str, list[dict]] = {}
    for model in MODELS:
        results = []
        for bug_id in BUG_IDS:
            path = root / model / bug_id / "result.json"
            if path.exists():
                results.append(json.loads(path.read_text(encoding="utf-8")))
        if results:
            per_model[model] = results
            # 実行が途中で中断された場合、run 側の results.json は一部しか含まないので
            # ここで全レコード分に揃え直す
            (root / model / "results.json").write_text(
                json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
    if not per_model:
        raise SystemExit(f"no results under {root}")

    def usage_of(entry: dict) -> dict:
        agg = {"calls": 0, "turns": 0, "input": 0, "output": 0, "cache_w": 0, "cache_r": 0, "cost": 0.0}
        for a in entry["attempt_log"]:
            for u in a.get("usage", []):
                agg["calls"] += 1
                agg["turns"] += u.get("num_turns") or 0
                agg["input"] += u.get("input_tokens") or 0
                agg["output"] += u.get("output_tokens") or 0
                agg["cache_w"] += u.get("cache_creation_input_tokens") or 0
                agg["cache_r"] += u.get("cache_read_input_tokens") or 0
                agg["cost"] += u.get("total_cost_usd") or 0.0
        return agg

    summary = {"models": {}, "per_bug": {}}
    for model, results in per_model.items():
        totals = {"confirmed": 0, "bugs": len(results), "attempts": 0, "duration_sec": 0.0,
                  "calls": 0, "turns": 0, "input": 0, "output": 0, "cache_w": 0, "cache_r": 0, "cost": 0.0}
        for r in results:
            u = usage_of(r)
            totals["confirmed"] += 1 if r["confirmed"] else 0
            totals["attempts"] += r["attempts_used"]
            totals["duration_sec"] += r["duration_sec"]
            for k in ("calls", "turns", "input", "output", "cache_w", "cache_r", "cost"):
                totals[k] += u[k]
            bug = summary["per_bug"].setdefault(r["bug_id"], {"title": r["title"], "models": {}})
            bug["models"][model] = {
                "confirmed": r["confirmed"],
                "attempts": r["attempts_used"],
                "duration_sec": r["duration_sec"],
                "model_reported": next(
                    (a.get("model_reported") for a in r["attempt_log"] if a.get("model_reported")), ""
                ),
                "cost": round(u["cost"], 4),
                "turns": u["turns"],
                "test_file": (r["confirmed_test"] or {}).get("file_path"),
            }
        totals["cost"] = round(totals["cost"], 4)
        totals["duration_sec"] = round(totals["duration_sec"], 1)
        summary["models"][model] = totals

    (root / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    lines = ["# モデル間比較: LLMによる再現テスト生成", "",
             f"対象: clap-rs/clap の {len(summary['per_bug'])} バグ / 各モデル最大 "
             f"{per_model[next(iter(per_model))][0]['max_attempts']} 試行", "",
             "## モデル別サマリ", "",
             "| model | confirmed | 試行回数計 | claude呼び出し | turns計 | 所要時間(s) | in | out | cache_r | cost(USD) |",
             "|---|---|---|---|---|---|---|---|---|---|"]
    for model, t in summary["models"].items():
        lines.append(
            f"| {model} | {t['confirmed']}/{t['bugs']} | {t['attempts']} | {t['calls']} | {t['turns']} | "
            f"{t['duration_sec']:.0f} | {t['input']} | {t['output']} | {t['cache_r']} | {t['cost']:.4f} |"
        )
    lines += ["", "## バグ別の結果", "",
              "| bug | " + " | ".join(MODELS) + " |", "|---|" + "---|" * len(MODELS)]
    for bug_id, bug in summary["per_bug"].items():
        cells = []
        for m in MODELS:
            d = bug["models"].get(m)
            if d is None:
                cells.append("-")
            else:
                mark = "OK" if d["confirmed"] else "NG"
                cells.append(f"{mark} ({d['attempts']}試行, {d['duration_sec']:.0f}s)")
        lines.append(f"| [{bug_id.rsplit('-', 1)[-1]}] {bug['title'][:60]} | " + " | ".join(cells) + " |")
    lines.append("")
    (root / "summary.md").write_text("\n".join(lines), encoding="utf-8")
    print("\n".join(lines))


def _setup_logging(log_path: Path) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    fh = logging.FileHandler(log_path, encoding="utf-8")
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(fmt)
    sh = logging.StreamHandler()
    sh.setLevel(logging.INFO)
    sh.setFormatter(fmt)
    root.handlers = [fh, sh]
    logging.getLogger("git").setLevel(logging.WARNING)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--model", help="claude -p に渡すモデル（opus / sonnet / haiku）")
    p.add_argument("--project", default="clap.yaml")
    p.add_argument("--dataset-dir", default="dataset")
    p.add_argument("--out-dir", default="experiments/model-comparison")
    p.add_argument("--bug-id", action="append", help="BUG_IDS の代わりに対象を指定（複数可。動作確認用）")
    p.add_argument("--max-attempts", type=int, default=2)
    p.add_argument("--llm-timeout", type=int, default=900)
    p.add_argument("--summarize", action="store_true", help="各モデルの結果を集計する")
    args = p.parse_args()

    if args.summarize:
        summarize(args)
        return
    if not args.model:
        p.error("--model か --summarize のどちらかが必要です")
    run_model(args)


if __name__ == "__main__":
    main()
