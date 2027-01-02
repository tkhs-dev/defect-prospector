from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from pathlib import Path

import click
from dotenv import load_dotenv

from bug_prospector.core.models.record import SCOPES

load_dotenv()


def _exit_on_termination_signals() -> None:
    """
    SIGTERM / SIGHUP（kill や screen のウィンドウを閉じたとき）を SystemExit に変える。外部コマンドは
    別のプロセスグループで動かしている（core/process.py）ので端末からのシグナルが届かない。例外にすれば
    run_command がプロセスグループごと止め、finally の後始末（worktree の削除等）も走る。
    """
    import signal

    def _handler(signum, _frame):
        raise SystemExit(128 + signum)

    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, _handler)


@click.group()
@click.option(
    "--dataset-dir",
    default="./dataset",
    show_default=True,
    envvar="BP_DATASET_DIR",
    help="Dataset storage directory",
)
@click.option("--verbose", "-v", is_flag=True)
@click.option(
    "--log-file",
    default=None,
    type=click.Path(),
    help="Write a detailed (DEBUG) run log here [default: <dataset-dir>/logs/<command>-<timestamp>.log]",
)
@click.option("--no-log-file", is_flag=True, help="Do not write a run log file")
@click.pass_context
def cli(ctx: click.Context, dataset_dir: str, verbose: bool, log_file: str | None, no_log_file: bool) -> None:
    ctx.ensure_object(dict)
    _exit_on_termination_signals()
    ctx.obj["dataset_dir"] = Path(dataset_dir).resolve()
    ctx.obj["verbose"] = verbose

    # コンソールは今まで通り（-v で DEBUG）。ログファイルには常に DEBUG を出し、
    # セットアップ・テスト実行の全出力を残して失敗の原因を後から追えるようにする。
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    console = logging.StreamHandler()
    console.setLevel(logging.DEBUG if verbose else logging.INFO)
    console.setFormatter(logging.Formatter("%(message)s"))
    root.addHandler(console)

    ctx.obj["log_path"] = None
    if not no_log_file:
        path = Path(log_file) if log_file else (
            ctx.obj["dataset_dir"] / "logs"
            / f"{(ctx.invoked_subcommand or 'bp')}-{datetime.now().strftime('%Y%m%d-%H%M%S')}.log"
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(path, encoding="utf-8")
        handler.setLevel(logging.DEBUG)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s"))
        root.addHandler(handler)
        ctx.obj["log_path"] = path

    # root を DEBUG にしたので、黙らせないとHTTP・gitの内部ログでログファイルが埋まる
    for noisy in ("urllib3", "requests", "git", "github", "httpx", "httpcore", "asyncio"):
        logging.getLogger(noisy).setLevel(logging.INFO)


@cli.command()
@click.option(
    "--project", "-p",
    "project_file",
    default=None,
    type=click.Path(exists=True),
    help="Per-project YAML config file (recommended)",
)
@click.option(
    "--tracker-url",
    default=None,
    help="GitHub repository URL (used without --project)",
)
@click.option(
    "--repo-url",
    default=None,
    help="Git clone URL (defaults to tracker-url)",
)
@click.option(
    "--token",
    envvar="GITHUB_TOKEN",
    default=None,
    show_default="env:GITHUB_TOKEN",
    help="GitHub personal access token",
)
@click.option(
    "--labels",
    default=None,
    help="Override: comma-separated issue labels (e.g. bug,regression)",
)
@click.option("--limit", type=int, default=None, help="Override: max issues to process")
@click.option(
    "--since",
    default=None,
    metavar="DATE",
    help="Override: collect issues created on/after DATE (ISO 8601)",
)
@click.option(
    "--source", "sources", multiple=True,
    type=click.Choice(["issues", "pull_requests", "commits"]),
    help="Override sources.*.enabled: collect only from these sources (repeatable)",
)
@click.option("--dry-run", is_flag=True, help="Preview only. Nothing is saved.")
@click.pass_context
def collect(
    ctx: click.Context,
    project_file: str | None,
    tracker_url: str | None,
    repo_url: str | None,
    token: str | None,
    labels: str | None,
    limit: int | None,
    since: str | None,
    sources: tuple[str, ...],
    dry_run: bool,
) -> None:
    """Collect bug records.

    Use --project to load a per-project YAML config (recommended).
    CLI options override values in the config file.

    \b
    Examples:
      bp collect --project clap.yaml
      bp collect --project clap.yaml --limit 10 --dry-run
      bp collect --tracker-url https://github.com/clap-rs/clap --token $TOKEN
      bp collect --project serde.yaml --source pull_requests --source commits
    """
    from bug_prospector.config import ProjectConfig, SearchConfig, TrackerAuth
    from bug_prospector.core.collector import Collector, generates_on_collect
    from bug_prospector.core.storage import Storage

    dataset_dir: Path = ctx.obj["dataset_dir"]

    # --- Config の組み立て ---
    if project_file:
        project = ProjectConfig.from_file(Path(project_file))
        # CLI オプションでの上書き
        if token:
            project.tracker_auth = TrackerAuth(token=token)
        if tracker_url:
            project.tracker_url = tracker_url
        if repo_url:
            project.repo_url = repo_url
        if labels:
            project.search.labels = [l.strip() for l in labels.split(",") if l.strip()]
        if since:
            project.search.since = since
    else:
        # --project なし → CLI オプションから最小限の ProjectConfig を生成
        if not tracker_url:
            raise click.UsageError("Either --project or --tracker-url is required.")
        effective_token = token or os.environ.get("GITHUB_TOKEN", "")
        from bug_prospector.config import (
            LanguageConfig, ValidationConfig, ProjectConfig, SearchConfig, TrackerAuth
        )
        project = ProjectConfig(
            project_id="",
            repo_url=repo_url or tracker_url,
            tracker_url=tracker_url,
            tracker_auth=TrackerAuth(token=effective_token),
            search=SearchConfig(
                labels=[l.strip() for l in (labels or "bug").split(",")],
                require_pr=True,
                since=since,
                limit=limit,
            ),
        )

    if sources:
        for name in ("issues", "pull_requests", "commits"):
            getattr(project.sources, name).enabled = name in sources

    if dry_run:
        click.echo("[dry-run] No data will be saved.")
    click.echo(f"Collecting bugs from {project.tracker_url} ...")
    if project.validation.enabled:
        click.echo(f"  Validation enabled  (strategy={project.validation.strategy})")
    enabled_sources = [n for n in ("issues", "pull_requests", "commits") if getattr(project.sources, n).enabled]
    click.echo(f"  Sources: {', '.join(enabled_sources) or '(none)'}")
    for name in enabled_sources:
        checks = getattr(project.sources, name).fix_checks
        modes = {n: checks.mode(n) for n in ("revert", "follow_up_fix", "release", "ci") if checks.mode(n) != "off"}
        if modes:
            click.echo(f"    {name} fix checks: " + ", ".join(f"{k}={v}" for k, v in modes.items()))
    if project.sources.issues.enabled and not project.search.labels:
        click.echo("  No label filter: every closed issue with an identifiable fix is considered")
    if project.llm.classify_bugs:
        click.echo("  LLM bug classification enabled  (non-bugs are recorded as validation=not_bug)"
                   + ("  [skipped in dry-run]" if dry_run else ""))
    if generates_on_collect(project):
        click.echo("  LLM test generation enabled  (existing and generated tests are validated together)"
                   + ("  [skipped in dry-run]" if dry_run else ""))
    elif project.llm.enabled and project.llm.generate_on_collect:
        click.echo("  LLM test generation skipped: it needs validation.enabled: true")

    from bug_prospector.core.collector import CollectionInterrupted
    from bug_prospector.core.process import DiskFullError
    from bug_prospector.adapters.llm.base import LLMUnavailableError

    storage = Storage(dataset_dir)
    collector = Collector(storage=storage, dataset_dir=dataset_dir)

    def _echo_validation_counts(counts: dict[str, int]) -> None:
        if not counts:
            return
        breakdown = ", ".join(
            f"{s}={n}" for s, n in sorted(counts.items(), key=lambda x: -x[1])
        )
        click.echo(f"  validation status: {breakdown}")

    def _echo_generation_counts() -> None:
        counts = collector.generation_counts()
        if counts:
            breakdown = ", ".join(f"{s}={n}" for s, n in sorted(counts.items(), key=lambda x: -x[1]))
            click.echo(f"  test generation: {breakdown}")

    def _echo_llm_cost() -> None:
        usage = getattr(collector.llm, "usage_records", [])
        if usage:
            cost = sum(u.get("total_cost_usd") or 0.0 for u in usage)
            click.echo(f"  LLM usage: {len(usage)} call(s), ${cost:.4f}")

    def _echo_log_path() -> None:
        if ctx.obj.get("log_path"):
            click.echo(f"  detailed log: {ctx.obj['log_path']}")

    try:
        new, skipped, failed, validation_counts = collector.run_project(
            project=project,
            limit_override=limit,
            dry_run=dry_run,
        )
        click.echo(f"\nCollected: {new} new  |  {skipped} skipped  |  {failed} failed")
        _echo_validation_counts(validation_counts)
        _echo_generation_counts()
        if len(collector.source_counts) > 1:
            for name, t in collector.source_counts.items():
                click.echo(f"  [{name}] {t.new} new  |  {t.skipped} skipped  |  {t.failed} failed")
        _echo_llm_cost()
        _echo_log_path()
    except CollectionInterrupted as e:
        click.echo(
            f"\n[interrupted] Collected so far: {e.new} new  |  {e.skipped} skipped  |  {e.failed} failed"
        )
        _echo_validation_counts(e.validation_counts)
        _echo_generation_counts()
        _echo_llm_cost()
        _echo_log_path()
        raise SystemExit(1)
    except DiskFullError as e:
        # 処理中のレコードは保存していない（次回の実行で収集し直す）
        click.echo(f"\n[aborted] {e}\n  Free up disk space and run the command again.", err=True)
        _echo_generation_counts()
        _echo_llm_cost()
        _echo_log_path()
        raise SystemExit(1)
    except LLMUnavailableError as e:
        # 処理中のレコードは保存していない（ログインし直して同じコマンドを実行すれば続きから収集する）
        click.echo(f"\n[aborted] {e}\n  Log in again (`claude` → /login) and run the same command to resume.", err=True)
        _echo_generation_counts()
        _echo_llm_cost()
        _echo_log_path()
        raise SystemExit(1)


@cli.command()
@click.option("--tracker", default=None, help="Filter by tracker URL (prefix match)")
@click.option("--json", "as_json", is_flag=True, help="Output as JSON")
@click.pass_context
def stats(ctx: click.Context, tracker: str | None, as_json: bool) -> None:
    """Show statistics of the collected dataset."""
    import json
    import statistics

    from bug_prospector.core.storage import Storage
    from bug_prospector.core.models.record import (
        BASELINE_BROKEN, BUGGY_BUILD_FAILED, BUILD_FAILED, PATCH_FAILED, SETUP_FAILED, TIMEOUT, ERROR, SKIPPED,
    )

    dataset_dir: Path = ctx.obj["dataset_dir"]
    storage = Storage(dataset_dir)
    records = storage.list_all()

    if tracker:
        records = [r for r in records if r.source.tracker_url.startswith(tracker)]

    total = len(records)
    if total == 0:
        click.echo("No records found.")
        return

    # --- language breakdown ---
    lang_counts: dict[str, int] = {}
    for r in records:
        lang = r.reproduction.environment.language or "unknown"
        lang_counts[lang] = lang_counts.get(lang, 0) + 1

    # --- tracker breakdown ---
    tracker_counts: dict[str, int] = {}
    for r in records:
        key = r.source.tracker_url
        tracker_counts[key] = tracker_counts.get(key, 0) + 1

    # --- validation status ---
    val_counts: dict[str, int] = {}
    for r in records:
        if r.validation:
            s = r.validation.status
        else:
            s = SKIPPED
        val_counts[s] = val_counts.get(s, 0) + 1

    # --- LLM bug classification (bp collect, llm.classify_bugs) ---
    # --- source kind（出自: issue / pull_request / commit）と、出自ごとの validation status ---
    kind_counts: dict[str, int] = {}
    status_by_kind: dict[str, dict[str, int]] = {}
    for r in records:
        kind = getattr(r.source, "kind", "issue")
        kind_counts[kind] = kind_counts.get(kind, 0) + 1
        s = r.validation.status if r.validation else SKIPPED
        per = status_by_kind.setdefault(kind, {})
        per[s] = per.get(s, 0) + 1

    # --- fix checks（doc/fix-checks.md）: 確認ごとの pass / fail / unknown ---
    check_counts: dict[str, dict[str, int]] = {}
    for r in records:
        for name, result in (r.fix_checks or {}).items():
            outcome = {True: "pass", False: "fail", None: "unknown"}[result.passed]
            per = check_counts.setdefault(name, {"pass": 0, "fail": 0, "unknown": 0})
            per[outcome] += 1

    classification_counts: dict[str, int] = {}
    for r in records:
        c = r.bug_classification
        if c is None:
            continue
        key = "bug" if c.is_bug else f"not a bug: {c.category}"
        classification_counts[key] = classification_counts.get(key, 0) + 1

    # --- LLM testability screening (bp generate-tests, llm.screening) ---
    screening_counts: dict[str, int] = {}
    for r in records:
        t = r.reproduction.testability
        if t is None:
            continue
        key = "testable" if t.testable else f"not testable: {t.category}"
        screening_counts[key] = screening_counts.get(key, 0) + 1

    # --- generated tests (doc/generated-test-verification-fix.md) ---
    generation_counts: dict[str, int] = {}
    buggy_outcome_counts: dict[str, int] = {}
    # レビュー（llm.review_tests, doc/test-generation.md 6.3.4節）: 採用したテストの扱いと、不採用にした指摘の内訳
    review_counts: dict[str, int] = {}
    review_problem_counts: dict[str, int] = {}
    for r in records:
        g = r.reproduction.generation
        if g is not None:
            generation_counts[g.status] = generation_counts.get(g.status, 0) + 1
            for rv in g.rejected_reviews:
                for p in rv.problems:
                    review_problem_counts[p] = review_problem_counts.get(p, 0) + 1
            if g.rejected_reviews:
                key = "confirmed after rejection(s)" if g.status == "confirmed" else "gave up after rejection(s)"
                review_counts[key] = review_counts.get(key, 0) + 1
        gt_ = r.reproduction.generated_test
        if gt_ is not None and gt_.confirmed:
            key = "accepted by review" if gt_.review is not None else "confirmed without review"
            review_counts[key] = review_counts.get(key, 0) + 1
        gt = r.reproduction.generated_test
        if gt is not None and gt.confirmed:
            key = gt.buggy_outcome or "failed"
            buggy_outcome_counts[key] = buggy_outcome_counts.get(key, 0) + 1

    # --- 既存テストでの検証結果（validation.status）ごとの、テスト生成の結果 ---
    # 生成テストが必要なのは既存テストで再現できなかったレコードなので、そこでの成功率を見る
    generation_by_validation: dict[str, dict[str, int]] = {}
    for r in records:
        g = r.reproduction.generation
        if g is None:
            continue
        v = r.validation.status if r.validation else SKIPPED
        per = generation_by_validation.setdefault(v, {})
        per[g.status] = per.get(g.status, 0) + 1

    # --- LLM の費用（dataset/llm-usage/*.jsonl）を、レコードの現在の生成結果ごとに集計する ---
    llm_cost = _llm_cost_by_outcome(dataset_dir / "llm-usage", {r.id: r for r in records})

    # --- 生成テストの LLVM カバレッジ（bp coverage、doc/coverage.md） ---
    from bug_prospector.core.coverage import summarize as summarize_coverage
    coverage_summary = summarize_coverage(records)
    from bug_prospector.core.mutation import summarize as summarize_mutation
    mutation_summary = summarize_mutation(records)

    # --- flaky tests excluded by repeated runs (validation.repeat) ---
    flaky_records = sum(1 for r in records if r.validation and r.validation.flaky_tests)
    flaky_tests_total = sum(len(r.validation.flaky_tests) for r in records if r.validation)

    # --- why tests could not be measured (setup_failed / baseline_broken / timeout / ...) ---
    unmeasured_reasons: dict[str, dict[str, int]] = {}
    for r in records:
        v = r.validation
        if v is None or v.status not in (
            SETUP_FAILED, BUILD_FAILED, BUGGY_BUILD_FAILED, BASELINE_BROKEN, TIMEOUT, PATCH_FAILED, ERROR,
        ):
            continue
        reason = (v.detail.strip().splitlines() or ["(no detail recorded)"])[0][:70]
        per = unmeasured_reasons.setdefault(v.status, {})
        per[reason] = per.get(reason, 0) + 1

    # --- fix size stats ---
    lines_added = [r.fix.lines_added for r in records]
    lines_deleted = [r.fix.lines_deleted for r in records]
    changed_files = [len(r.fix.changed_files) for r in records]

    def _stats(vals: list[int]) -> dict:
        if not vals:
            return {}
        return {
            "min": min(vals),
            "max": max(vals),
            "mean": round(sum(vals) / len(vals), 1),
            "median": round(statistics.median(vals), 1),
        }

    # --- date range ---
    dates = sorted(r.metadata.collected_at for r in records)
    date_range = (dates[0].date().isoformat(), dates[-1].date().isoformat())

    # --- issue age (days from created_at to closed_at) ---
    ages = []
    for r in records:
        if r.source.created_at and r.source.closed_at:
            ages.append((r.source.closed_at - r.source.created_at).days)

    # --- test case stats ---
    # validation がある全レコードを対象に集計する

    # テスト実行自体の失敗内訳
    exec_fail_counts: dict[str, int] = {}
    for s in (PATCH_FAILED, SETUP_FAILED, BUILD_FAILED, BUGGY_BUILD_FAILED, BASELINE_BROKEN, TIMEOUT, ERROR):
        n = val_counts.get(s, 0)
        if n:
            exec_fail_counts[s] = n

    # ケース単位のデータがあるレコードで集計
    # fixed       : buggy FAIL → fix PASS（バグ修正で直ったテスト）
    # preexisting : buggy FAIL → fix FAIL（修正に無関係な既存失敗）
    # regression  : buggy PASS → fix FAIL（修正で新たに壊れたテスト）
    n_with_cases = 0
    n_fallback = 0  # test_cases なし・全体結果のみ
    fixed_counts: list[int] = []
    preexisting_counts: list[int] = []
    regression_counts: list[int] = []

    for r in records:
        v = r.validation
        if v is None or v.fix_result is None or v.buggy_result is None:
            continue
        fr, br = v.fix_result, v.buggy_result
        if fr.test_cases and br.test_cases:
            n_with_cases += 1
            fix_passed  = {tc.name for tc in fr.test_cases if     tc.passed}
            fix_failed  = {tc.name for tc in fr.test_cases if not tc.passed}
            buggy_passed = {tc.name for tc in br.test_cases if     tc.passed}
            buggy_failed = {tc.name for tc in br.test_cases if not tc.passed}
            fixed_counts.append(len(buggy_failed & fix_passed))
            preexisting_counts.append(len(buggy_failed & fix_failed))
            regression_counts.append(len(buggy_passed & fix_failed))
        else:
            n_fallback += 1

    def _dist(vals: list[int]) -> dict[str, int]:
        d: dict[str, int] = {}
        for n in vals:
            if n == 0:
                k = "0"
            elif n == 1:
                k = "1"
            elif n == 2:
                k = "2"
            elif n <= 5:
                k = "3-5"
            elif n <= 10:
                k = "6-10"
            else:
                k = "11+"
            d[k] = d.get(k, 0) + 1
        return d

    test_stats = {
        "with_case_data": n_with_cases,
        "fallback_overall_only": n_fallback,
        "exec_failures": exec_fail_counts,
        "fixed_per_bug":       _stats(fixed_counts),
        "preexisting_per_bug": _stats(preexisting_counts),
        "regression_per_bug":  _stats(regression_counts),
        "fixed_distribution":       _dist(fixed_counts),
        "preexisting_distribution": _dist(preexisting_counts),
    }

    result = {
        "total": total,
        "date_range": {"from": date_range[0], "to": date_range[1]},
        "by_language": lang_counts,
        "by_tracker": tracker_counts,
        "validation": val_counts,
        "by_source_kind": kind_counts,
        "validation_by_source_kind": status_by_kind,
        "fix_checks": check_counts,
        "bug_classification": classification_counts,
        "testability_screening": screening_counts,
        "test_generation": generation_counts,
        "generated_test_buggy_outcome": buggy_outcome_counts,
        "generated_test_review": {"records": review_counts, "rejections_by_problem": review_problem_counts},
        "test_generation_by_validation": generation_by_validation,
        "llm_cost": llm_cost,
        "generated_test_coverage": coverage_summary,
        "generated_test_mutation": mutation_summary,
        "unmeasured_reasons": unmeasured_reasons,
        "flaky": {"records": flaky_records, "tests": flaky_tests_total},
        "fix_lines_added": _stats(lines_added),
        "fix_lines_deleted": _stats(lines_deleted),
        "changed_files_per_bug": _stats(changed_files),
        "issue_age_days": _stats(ages) if ages else {},
        "test_cases": test_stats,
    }

    if as_json:
        click.echo(json.dumps(result, ensure_ascii=False, indent=2))
        return

    def _bar(counts: dict[str, int], total: int, width: int = 20) -> None:
        for key, n in sorted(counts.items(), key=lambda x: -x[1]):
            pct = n / total * 100
            bar = "#" * round(pct / 100 * width)
            click.echo(f"  {key:<35}  {n:>5}  ({pct:5.1f}%)  {bar}")

    def _fmt_stats(s: dict) -> str:
        if not s:
            return "n/a"
        return f"min={s['min']}  max={s['max']}  mean={s['mean']}  median={s['median']}"

    click.echo(f"\n{'='*60}")
    click.echo(f"  Dataset statistics  (total: {total})")
    click.echo(f"  Collected: {date_range[0]} to {date_range[1]}")
    click.echo(f"{'='*60}")

    click.echo("\n[Language]")
    _bar(lang_counts, total)

    click.echo("\n[Tracker]")
    _bar(tracker_counts, total)

    click.echo("\n[Validation status]")
    _bar(val_counts, total)

    if set(kind_counts) - {"issue"}:
        click.echo("\n[Source kind]  (issue: independent bug report / pull_request: PR only / commit: direct commit)")
        _bar(kind_counts, total)
        click.echo("\n[Validation status by source kind]")
        for kind, per in status_by_kind.items():
            breakdown = ", ".join(f"{s}={n}" for s, n in sorted(per.items(), key=lambda x: -x[1]))
            click.echo(f"  {kind:<14} {breakdown}")

    if check_counts:
        click.echo("\n[Fix checks]  (pass / fail / unknown)")
        for name, per in check_counts.items():
            click.echo(f"  {name:<15} {per['pass']:>5} / {per['fail']:>5} / {per['unknown']:>5}")

    if classification_counts:
        n_classified = sum(classification_counts.values())
        click.echo(f"\n[LLM bug classification]  (classified: {n_classified})")
        _bar(classification_counts, n_classified)

    if screening_counts:
        n_screened = sum(screening_counts.values())
        click.echo(f"\n[LLM testability screening]  (screened: {n_screened})")
        _bar(screening_counts, n_screened)

    if generation_counts:
        n_gen = sum(generation_counts.values())
        click.echo(f"\n[Test generation]  (attempted: {n_gen})")
        _bar(generation_counts, n_gen)
    if buggy_outcome_counts:
        n_conf = sum(buggy_outcome_counts.values())
        click.echo("\n[Confirmed generated tests by outcome at buggy state]  (not_built: accepted build failure)")
        _bar(buggy_outcome_counts, n_conf)

    if generation_by_validation:
        click.echo("\n[Test generation by validation status]  (confirmed / failed / error / not_testable; llm_valid = reproduced only by a generated test)")
        for v, per in sorted(generation_by_validation.items(), key=lambda kv: -sum(kv[1].values())):
            # LLM に生成させたもの（confirmed / failed）に占める confirmed の割合。error は試行0回
            tried = per.get("confirmed", 0) + per.get("failed", 0)
            rate = f"{per.get('confirmed', 0) / tried * 100:5.1f}% of attempted" if tried else "       n/a"
            click.echo(
                f"  {v:<20} {per.get('confirmed', 0):>5} / {per.get('failed', 0):>5} / {per.get('error', 0):>5}"
                f" / {per.get('not_testable', 0):>5}   {rate}"
            )

    if llm_cost["calls"]:
        click.echo(
            f"\n[LLM cost by current generation outcome]  (total ${llm_cost['total_usd']:.2f}, "
            f"{llm_cost['calls']} call(s))"
        )
        for k, c in sorted(llm_cost["by_generation_status"].items(), key=lambda kv: -kv[1]):
            pct = c / llm_cost["total_usd"] * 100 if llm_cost["total_usd"] else 0.0
            click.echo(f"  {k:<20} ${c:>9.2f}  ({pct:5.1f}%)")
        click.echo("  by call kind: " + ", ".join(
            f"{k}=${c:.2f}" for k, c in sorted(llm_cost["by_kind"].items(), key=lambda kv: -kv[1])
        ))
        if llm_cost["broken_lines"]:
            click.echo(f"  ({llm_cost['broken_lines']} unreadable line(s) in the usage logs were skipped)")

    if any(k != "confirmed without review" for k in review_counts):
        click.echo("\n[Generated test review]  (records)")
        for k, v in review_counts.items():
            click.echo(f"  {k:<32} {v}")
        if review_problem_counts:
            click.echo("  rejections by problem (attempts):")
            for k, v in sorted(review_problem_counts.items(), key=lambda kv: -kv[1]):
                click.echo(f"    {k:<30} {v}")

    if coverage_summary["status"] or coverage_summary["stale"] or coverage_summary["outdated"]:
        click.echo("\n[Generated test coverage (LLVM, bp coverage)]")
        _echo_coverage_summary(coverage_summary)

    if mutation_summary["status"] or mutation_summary["stale"] or mutation_summary["outdated"]:
        click.echo("\n[Generated test mutation analysis on the changed lines and functions (bp mutation)]")
        _echo_mutation_summary(mutation_summary)

    if flaky_records:
        click.echo(f"\n[Flaky tests excluded by repeated runs]  {flaky_tests_total} test(s) in {flaky_records} record(s)")

    if unmeasured_reasons:
        click.echo("\n[Why tests could not be measured]")
        for status, per in unmeasured_reasons.items():
            click.echo(f"  {status}")
            for reason, n in sorted(per.items(), key=lambda x: -x[1])[:5]:
                click.echo(f"    {n:>5}  {reason}")

    click.echo("\n[Fix size]")
    click.echo(f"  lines added   : {_fmt_stats(_stats(lines_added))}")
    click.echo(f"  lines deleted : {_fmt_stats(_stats(lines_deleted))}")
    click.echo(f"  changed files : {_fmt_stats(_stats(changed_files))}")

    if ages:
        click.echo("\n[Issue age (days to close)]")
        click.echo(f"  {_fmt_stats(_stats(ages))}")

    n_with_cases = test_stats["with_case_data"]
    n_fallback   = test_stats["fallback_overall_only"]
    exec_fails   = test_stats["exec_failures"]

    click.echo(f"\n[Test cases]")
    click.echo(f"  with per-case data   : {n_with_cases}")
    click.echo(f"  fallback (overall)   : {n_fallback}")
    if exec_fails:
        click.echo("  execution failures:")
        for s, n in sorted(exec_fails.items(), key=lambda x: -x[1]):
            click.echo(f"    {s:<20} {n}")

    def _dist_bar(dist: dict[str, int], base: int, label: str) -> None:
        if not dist:
            return
        click.echo(f"  {label}:")
        for bucket in ["0", "1", "2", "3-5", "6-10", "11+"]:
            n = dist.get(bucket, 0)
            if n == 0:
                continue
            pct = n / base * 100
            bar = "#" * round(pct / 100 * 20)
            click.echo(f"    {bucket:>5}  {n:>5}  ({pct:5.1f}%)  {bar}")

    if n_with_cases:
        click.echo(f"\n  [buggy FAIL -> fix PASS  (bug-fixing tests)]")
        click.echo(f"    {_fmt_stats(test_stats['fixed_per_bug'])}")
        _dist_bar(test_stats["fixed_distribution"], n_with_cases, "distribution")

        click.echo(f"\n  [FAIL in both states  (pre-existing failures)]")
        click.echo(f"    {_fmt_stats(test_stats['preexisting_per_bug'])}")
        _dist_bar(test_stats["preexisting_distribution"], n_with_cases, "distribution")

        if any(v > 0 for v in test_stats["regression_per_bug"].values()):
            click.echo(f"\n  [buggy PASS -> fix FAIL  (regressions)]")
            click.echo(f"    {_fmt_stats(test_stats['regression_per_bug'])}")

    click.echo("")


@cli.command()
@click.option("--tracker", default=None, help="Filter by tracker URL (prefix match)")
@click.option(
    "--status", "status_filter", default=None,
    help="Filter by validation status (valid/invalid/setup_failed/patch_failed/timeout/error/skipped)",
)
@click.option(
    "--bug-id", "bug_ids", multiple=True,
    help="Filter by exact bug ID (repeatable)",
)
@click.option("--dry-run", is_flag=True, help="Preview only. Nothing is deleted.")
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation prompt")
@click.pass_context
def delete(
    ctx: click.Context,
    tracker: str | None,
    status_filter: str | None,
    bug_ids: tuple[str, ...],
    dry_run: bool,
    yes: bool,
) -> None:
    """Delete collected records so they can be re-collected (e.g. after fixing a bug).

    At least one of --tracker / --status / --bug-id is required, as a safety guard
    against accidentally wiping the whole dataset. Also removes the matching
    patch files and test logs under the dataset directory, if any.

    \b
    Examples:
      bp delete --tracker https://github.com/BurntSushi/ripgrep --status error
      bp delete --bug-id github-BurntSushi-ripgrep-3419 --bug-id github-BurntSushi-ripgrep-3180
      bp delete --tracker https://github.com/BurntSushi/ripgrep --status error --dry-run
    """
    from bug_prospector.core.storage import Storage

    if not (tracker or status_filter or bug_ids):
        raise click.UsageError("At least one filter is required: --tracker, --status, or --bug-id")

    dataset_dir: Path = ctx.obj["dataset_dir"]
    storage = Storage(dataset_dir)
    records = storage.list_all()

    def _matches(r) -> bool:
        if tracker and not r.source.tracker_url.startswith(tracker):
            return False
        if status_filter:
            s = r.validation.status if r.validation else "skipped"
            if s != status_filter:
                return False
        if bug_ids and r.id not in bug_ids:
            return False
        return True

    targets = [r for r in records if _matches(r)]

    click.echo(f"{len(targets)} record(s) match the filter.")
    if not targets:
        return

    preview = targets[:20]
    for r in preview:
        s = r.validation.status if r.validation else "skipped"
        click.echo(f"  {r.id}  (validation={s})")
    if len(targets) > len(preview):
        click.echo(f"  ... and {len(targets) - len(preview)} more")

    if dry_run:
        click.echo("[dry-run] Nothing deleted.")
        return

    if not yes and not click.confirm(f"Delete {len(targets)} record(s) from the dataset?"):
        click.echo("Aborted.")
        return

    deleted_files = 0
    for r in targets:
        storage.delete(r.id)
        for pattern in (f"**/{r.id}.patch", f"**/{r.id}-*.log"):
            for p in dataset_dir.glob(pattern):
                p.unlink(missing_ok=True)
                deleted_files += 1
        for d in [*dataset_dir.glob(f"coverage/*/{r.id}"), *dataset_dir.glob(f"mutation/*/{r.id}")]:
            # bp coverage の lcov、bp mutation の変異ごとの結果
            if d.is_dir():
                import shutil
                shutil.rmtree(d, ignore_errors=True)
                deleted_files += 1

    suffix = f" and {deleted_files} related file(s)" if deleted_files else ""
    click.echo(f"Deleted {len(targets)} record(s){suffix}. Re-run `bp collect` to re-collect them.")


@cli.command(name="export-tests")
@click.option("--tracker", default=None, help="Filter by tracker URL (prefix match)")
@click.option(
    "--bug-id", "bug_ids", multiple=True,
    help="Filter by exact bug ID (repeatable)",
)
@click.option(
    "--out-dir", default=None, type=click.Path(file_okay=False),
    help="Output directory (default: <dataset-dir>/generated-tests)",
)
@click.pass_context
def export_tests(
    ctx: click.Context,
    tracker: str | None,
    bug_ids: tuple[str, ...],
    out_dir: str | None,
) -> None:
    """Export LLM-generated reproduction tests (from `bp generate-tests`) as files.

    Writes each record's reproduction.generated_test.source_code to
    <out-dir>/<bug_id>/<file_path>, plus a meta.json with the issue URL,
    buggy/fix commits, model and attempt count. Existing files are overwritten.

    \b
    Examples:
      bp export-tests
      bp export-tests --tracker https://github.com/clap-rs/clap --out-dir ./clap-tests
      bp export-tests --bug-id github-clap-rs-clap-4326
    """
    from bug_prospector.core.storage import Storage
    from bug_prospector.core.test_generator import export_generated_tests

    dataset_dir: Path = ctx.obj["dataset_dir"]
    target_dir = Path(out_dir) if out_dir else dataset_dir / "generated-tests"

    records = Storage(dataset_dir).list_all()
    if tracker:
        records = [r for r in records if r.source.tracker_url.startswith(tracker)]
    if bug_ids:
        records = [r for r in records if r.id in bug_ids]

    exported = export_generated_tests(records, target_dir)
    click.echo(f"Exported {len(exported)} generated test(s) to {target_dir}")
    for r, path in exported:
        g = r.reproduction.generated_test
        status = "confirmed" if g.confirmed else "unconfirmed"
        click.echo(f"  {r.id}  ({status}, {g.attempts} attempt(s))  {path.relative_to(target_dir)}")


@cli.command(name="export-dataset")
@click.option("--project", "-p", "project_file", default=None, type=click.Path(exists=True),
              help="Export the records of this project's tracker")
@click.option("--tracker", default=None, help="Filter by tracker URL (prefix match)")
@click.option("--out", "out_dir", default=None, type=click.Path(file_okay=False),
              help="Output directory (default: <dataset-dir>/export)")
@click.option("--profile", type=click.Choice(["strict", "default", "lenient"]), default="default", show_default=True,
              help="strict: valid only, bug classification required, revert/follow_up_fix/ci failures excluded. "
                   "default: valid/llm_valid, classification required except issue-sourced records, revert "
                   "failures excluded. lenient: valid/llm_valid regardless of classification and fix checks.")
@click.option("--include-status", default=None,
              help="Comma-separated validation statuses to include (overrides the profile)")
@click.option("--exclude-check", default=None,
              help="Comma-separated fix checks whose failure excludes a record (overrides the profile; '' for none)")
@click.pass_context
def export_dataset_cmd(
    ctx: click.Context,
    project_file: str | None,
    tracker: str | None,
    out_dir: str | None,
    profile: str,
    include_status: str | None,
    exclude_check: str | None,
) -> None:
    """Export the dataset for distribution, filtered by quality.

    Writes dataset.jsonl (one record per line, without full test output),
    excluded.jsonl (excluded record ids with reasons) and, per record, the fix
    patch, the tests shipped with the fix, confirmed generated tests and
    meta.json. Included records carry quality_flags (e.g. a follow-up fix was
    found, the bug was reproduced only by a build failure, or there is no
    independent bug report). See doc/collection-quality-fix.md 4.9.

    \b
    Examples:
      bp export-dataset
      bp export-dataset --project ripgrep.yaml --profile strict --out ./ripgrep-dataset
    """
    from bug_prospector.config import ProjectConfig
    from bug_prospector.core.export import export_dataset
    from bug_prospector.core.storage import Storage

    dataset_dir: Path = ctx.obj["dataset_dir"]
    records = Storage(dataset_dir).list_all()
    prefix = tracker or (ProjectConfig.from_file(Path(project_file)).tracker_url if project_file else None)
    if prefix:
        records = [r for r in records if r.source.tracker_url.startswith(prefix)]
    target = Path(out_dir) if out_dir else dataset_dir / "export"
    statuses = {s.strip() for s in include_status.split(",") if s.strip()} if include_status else None
    checks = {s.strip() for s in exclude_check.split(",") if s.strip()} if exclude_check is not None else None
    included, excluded = export_dataset(
        records, target, profile=profile, include_status=statuses, exclude_checks=checks,
    )
    click.echo(f"Exported {included} record(s) to {target} ({excluded} excluded; see excluded.jsonl)")


@cli.command(name="generate-tests")
@click.option(
    "--project", "-p",
    "project_file",
    required=True,
    type=click.Path(exists=True),
    help="Per-project YAML config file (must include an `llm:` block; see doc/test-generation.md)",
)
@click.option(
    "--tracker", default=None,
    help="Filter by tracker URL (prefix match; defaults to the project's tracker_url)",
)
@click.option(
    "--status", "status_filter", default=None,
    help="Only target records currently at this validation status "
         "(default: any status without a confirmed reproduction, e.g. invalid/setup_failed/...)",
)
@click.option(
    "--bug-id", "bug_ids", multiple=True,
    help="Filter by exact bug ID (repeatable)",
)
@click.option(
    "--kind", "kinds", multiple=True,
    type=click.Choice(["issue", "pull_request", "commit"]),
    help="Only target records of these source kinds (repeatable). "
         "Without an independent bug report (pull_request/commit), a generated test can only "
         "reflect the fix's own behaviour, so llm_valid there is weaker evidence.",
)
@click.option("--limit", type=int, default=None, help="Max candidate records to process")
@click.option("--max-attempts", type=int, default=None, help="Override llm.max_attempts from the config")
@click.option(
    "--screen-only", is_flag=True,
    help="Only run the testability screening (requires llm.screening: true); do not generate tests.",
)
@click.option(
    "--rescreen", is_flag=True,
    help="Discard previous screening verdicts of the selected records and ask the LLM again.",
)
@click.option(
    "--retry-failed", is_flag=True,
    help="Also target records whose earlier generation ran out of attempts (generation.status=failed).",
)
@click.option(
    "--include-buggy-build-failed", is_flag=True,
    help="Also target records at validation=buggy_build_failed (skipped by default: the fix's own tests "
         "do not compile at the buggy state, so a generated test in the same build is never run).",
)
@click.option(
    "--prompt-style", type=click.Choice(["single", "contrast"]), default=None,
    help="Override llm.claude_code.prompt_style from the config.",
)
@click.option(
    "--regenerate", is_flag=True,
    help="Regenerate records whose test was generated with another prompt style (confirmed ones and ones "
         "that failed), using the current prompt style. A confirmed record keeps its old test if "
         "regeneration fails; when it succeeds, its coverage/mutation results are discarded.",
)
@click.option("--dry-run", is_flag=True, help="List candidates only. No LLM calls are made.")
@click.pass_context
def generate_tests(
    ctx: click.Context,
    project_file: str,
    tracker: str | None,
    status_filter: str | None,
    bug_ids: tuple[str, ...],
    kinds: tuple[str, ...],
    limit: int | None,
    max_attempts: int | None,
    screen_only: bool,
    rescreen: bool,
    retry_failed: bool,
    include_buggy_build_failed: bool,
    prompt_style: str | None,
    regenerate: bool,
    dry_run: bool,
) -> None:
    """Generate reproduction tests for already-collected bug-fix records.

    By default `bp collect` generates tests itself (llm.generate_on_collect:
    true) and validates existing and generated tests in the same test runs.
    This command is the deferred route for `llm.generate_on_collect: false`
    (or for retrying): the existing tests were validated by `bp collect`, and
    the generated tests are validated here in separate runs.

    Targets every bug-fix record (anything except not_bug / fix_rejected) that
    has no confirmed generated test yet (see doc/test-generation.md),
    regardless of whether the fix already ships tests. Tests shipped with the
    fix are kept separately in reproduction.existing_test (null when there
    are none). Uses the project's `llm:` config to synthesize a
    new test, then verifies it mechanically (fails on the buggy commit, passes
    on the fix commit) using the same worktree/reverse-patch machinery as
    `bp collect`'s validation step. Confirmed records keep the generated test
    source; their validation.status becomes "llm_valid" unless it is already
    "valid" (existing tests confirmed FAIL->PASS).
    Every attempt is recorded in reproduction.generation (status confirmed /
    failed / error / not_testable). Records that ran out of attempts (failed)
    are not retried unless --retry-failed is given; errors (screening/setup
    failures) are retried on the next run.

    With `llm.screening: true`, each candidate is first screened: the LLM is
    asked whether the bug can be reproduced by a test at all (e.g. it is not
    caused by the program itself, or depends on the environment). Records
    judged untestable are excluded, and the verdict is stored in
    reproduction.testability so they stay excluded on later runs
    (use --rescreen to ask again).

    With --regenerate, the targets are instead the records generated with a
    prompt style other than the current one (llm.claude_code.prompt_style, or
    --prompt-style): confirmed records and records whose generation failed.
    Records never generated are not included. A confirmed record keeps its old
    test if regeneration fails; when it succeeds, the new test replaces the old
    one and the record's coverage/mutation results are discarded (measure them
    again). Records that already failed with the current style are retried
    only with --retry-failed, so an interrupted run resumes with the same
    command.

    \b
    Examples:
      bp generate-tests --project clap.yaml --dry-run
      bp generate-tests --project clap.yaml --limit 5
      bp generate-tests --project clap.yaml --bug-id github-clap-rs-clap-1234
      bp generate-tests --project clap.yaml --screen-only
      bp generate-tests --project clap.yaml --prompt-style contrast --regenerate
    """
    from bug_prospector.adapters.llm import get_llm_adapter
    from bug_prospector.adapters.tracker.github import GitHubAdapter
    from bug_prospector.adapters.vcs.git import GitAdapter
    from bug_prospector.config import ProjectConfig
    from bug_prospector.core.storage import Storage
    from bug_prospector.core.models.record import BUGGY_BUILD_FAILED
    from bug_prospector.core.process import DiskFullError
    from bug_prospector.adapters.llm.base import LLMUnavailableError
    from bug_prospector.core.test_generator import TestGenerator, is_candidate, tests_not_run_for_change
    from bug_prospector.core.validator import Validator

    dataset_dir: Path = ctx.obj["dataset_dir"]
    project = ProjectConfig.from_file(Path(project_file))

    if not project.llm.enabled:
        raise click.UsageError(
            "llm.enabled is false in the project config. Set `llm: {enabled: true}` to use this command."
        )
    if max_attempts is not None:
        project.llm.max_attempts = max_attempts
    if prompt_style is not None:
        project.llm.claude_code.prompt_style = prompt_style
    regenerate_style = project.llm.claude_code.prompt_style if regenerate else None
    if (screen_only or rescreen) and not project.llm.screening:
        raise click.UsageError("--screen-only/--rescreen require `llm.screening: true` in the project config.")

    storage = Storage(dataset_dir)
    tracker_prefix = tracker or project.tracker_url
    # 対象のトラッカーのレコードだけを読む（プロジェクトごとの実行を並べてもメモリが足りるように）
    records = storage.list_by_tracker(tracker_prefix)
    if status_filter:
        records = [r for r in records if (r.validation.status if r.validation else "skipped") == status_filter]
    if bug_ids:
        records = [r for r in records if r.id in bug_ids]
    if kinds:
        records = [r for r in records if getattr(r.source, "kind", "issue") in kinds]
    if rescreen:
        # メモリ上でだけ判定結果を消す。再判定に成功したレコードは TestGenerator が上書き保存する
        for r in records:
            r.reproduction.testability = None

    screened_out = [
        r for r in records
        if r.reproduction.testability and not r.reproduction.testability.testable
    ]
    candidates = [
        r for r in records
        if is_candidate(
            r, retry_failed=retry_failed, include_buggy_build_failed=include_buggy_build_failed,
            regenerate_style=regenerate_style,
        )
    ]
    deferred = [
        r for r in records
        if not include_buggy_build_failed and r.validation and r.validation.status == BUGGY_BUILD_FAILED
        and is_candidate(r, retry_failed=retry_failed, include_buggy_build_failed=True,
                         regenerate_style=regenerate_style)
    ]
    untested = [r for r in records if tests_not_run_for_change(r)]
    gave_up = [
        r for r in records
        if r.reproduction.generation and r.reproduction.generation.status == "failed"
        and (regenerate_style is None or r.reproduction.generation.prompt_style == regenerate_style)
        and (regenerate_style is not None
             or not (r.reproduction.generated_test and r.reproduction.generated_test.confirmed))
    ]
    if limit is not None:
        candidates = candidates[:limit]

    if regenerate_style is None:
        click.echo(f"{len(candidates)} candidate record(s) found (bug fixes without a confirmed generated test).")
    else:
        n_confirmed = sum(
            1 for r in candidates if r.reproduction.generated_test and r.reproduction.generated_test.confirmed
        )
        click.echo(
            f"{len(candidates)} candidate record(s) to regenerate with prompt_style={regenerate_style} "
            f"({n_confirmed} confirmed, {len(candidates) - n_confirmed} without a confirmed test)."
        )
    if screened_out:
        click.echo(f"  ({len(screened_out)} record(s) excluded earlier by screening as not testable)")
    if gave_up and not retry_failed:
        click.echo(f"  ({len(gave_up)} record(s) whose earlier generation failed; use --retry-failed to retry)")
    if deferred:
        click.echo(
            f"  ({len(deferred)} record(s) at validation=buggy_build_failed skipped; "
            "use --include-buggy-build-failed to target them)"
        )
    if untested:
        click.echo(
            f"  ({len(untested)} record(s) skipped: every package the fix changes is outside the test command)"
        )
    if not candidates:
        return

    preview = candidates[:20]
    for r in preview:
        s = r.validation.status if r.validation else "skipped"
        t = r.reproduction.testability
        screening = "" if not project.llm.screening else (
            "  screening=pending" if t is None else "  screening=testable"
        )
        g = r.reproduction.generation
        previous = f"  last_generation={g.status} ({g.prompt_style})" if g else ""
        click.echo(f"  {r.id}  (validation={s}){screening}{previous}")
    if len(candidates) > len(preview):
        click.echo(f"  ... and {len(candidates) - len(preview)} more")

    if dry_run:
        click.echo("[dry-run] No LLM calls made.")
        return

    slug = GitHubAdapter.parse_slug(project.tracker_url)
    repo_slug_flat = slug.replace("/", "-")
    local_repo = dataset_dir / "repos" / repo_slug_flat
    if not screen_only:  # 生成可否の判定はIssue・diffだけで行うため、クローンは不要
        GitAdapter().ensure_repo(project.repo_url, local_repo)

    worktree_path = dataset_dir / "worktrees" / repo_slug_flat
    validator = Validator(project.language, project.validation, worktree_path=worktree_path)
    usage_log_path = dataset_dir / "llm-usage" / f"{project.project_id}.jsonl"
    llm = get_llm_adapter(project.llm, usage_log_path=usage_log_path)
    generator = TestGenerator(
        storage=storage, validator=validator, llm=llm,
        llm_config=project.llm, lang_config=project.language,
    )

    if screen_only:
        click.echo(f"\nScreening {len(candidates)} candidate record(s) for testability...")
    else:
        click.echo(f"\nGenerating reproduction tests for {len(candidates)} candidate record(s)...")
    try:
        confirmed, failed, _skipped, excluded = generator.run(
            local_repo, candidates, screen_only=screen_only, retry_failed=retry_failed,
            include_buggy_build_failed=include_buggy_build_failed, regenerate=regenerate,
        )
    except DiskFullError as e:
        # 処理中のレコードは保存していない（次回の実行で対象に残る）
        click.echo(f"\n[aborted] {e}\n  Free up disk space and run the command again.", err=True)
        raise SystemExit(1)
    except LLMUnavailableError as e:
        # 処理中のレコードは保存していない（次回の実行で対象に残る）
        click.echo(f"\n[aborted] {e}\n  Log in again (`claude` → /login) and run the same command to resume.", err=True)
        raise SystemExit(1)
    finally:
        validator.close()
        _print_llm_usage(getattr(llm, "usage_records", []), getattr(generator, "outcomes", {}), usage_log_path)

    if screen_only:
        click.echo(f"\nScreening: {excluded} excluded as not testable  |  {failed} screening error(s)")
    else:
        click.echo(f"\nGenerated: {confirmed} confirmed  |  {failed} failed  |  {excluded} excluded by screening")


@cli.command(name="coverage")
@click.option(
    "--project", "-p", "project_file", required=True, type=click.Path(exists=True),
    help="Per-project YAML config file (language and validation settings are used to build and run tests)",
)
@click.option("--tracker", default=None, help="Filter by tracker URL (prefix match; defaults to the project's tracker_url)")
@click.option("--bug-id", "bug_ids", multiple=True, help="Filter by exact bug ID (repeatable)")
@click.option(
    "--kind", "kinds", multiple=True, type=click.Choice(["issue", "pull_request", "commit"]),
    help="Only records of these source kinds (repeatable)",
)
@click.option(
    "--sample", default=None, metavar="N|P%",
    help="Measure a random sample of N records (or P percent) instead of all of them. "
         "The sample is drawn from the records sorted by ID, so the same --seed gives the same sample.",
)
@click.option("--seed", type=int, default=None, help="Random seed for --sample (default: random; it is printed)")
@click.option(
    "--compare-existing", is_flag=True,
    help="Also measure the tests shipped with the fix that detected the bug (validation=valid), for comparison.",
)
@click.option("--remeasure", is_flag=True, help="Measure again even if the current generated test was measured.")
@click.option(
    "--out", "out_file", default=None, type=click.Path(dir_okay=False),
    help="Write the per-record results and the summary of the selected records as JSON.",
)
@click.option("--dry-run", is_flag=True, help="List the selected records only. Nothing is built or run.")
@click.pass_context
def coverage_cmd(
    ctx: click.Context,
    project_file: str,
    tracker: str | None,
    bug_ids: tuple[str, ...],
    kinds: tuple[str, ...],
    sample: str | None,
    seed: int | None,
    compare_existing: bool,
    remeasure: bool,
    out_file: str | None,
    dry_run: bool,
) -> None:
    """Measure LLVM source-based coverage of confirmed generated tests.

    Targets records with a confirmed generated test. For each one, the
    generated test is put back on the fix commit and only its test cases are
    built and run with `-C instrument-coverage`; llvm-profdata / llvm-cov then
    give the share of the lines added or changed by the fix that the test
    executes (changed-line coverage), and the line and function coverage of
    the workspace sources. Results are stored in BugRecord.coverage, and
    records whose current generated test was already measured are skipped
    (use --remeasure). Rust only. See doc/coverage.md.

    \b
    Examples:
      bp coverage --project clap.yaml --dry-run
      bp coverage --project clap.yaml                         # all records
      bp coverage --project clap.yaml --sample 20 --seed 1    # random sample of 20
      bp coverage --project clap.yaml --sample 10% --compare-existing --out cov.json
    """
    import json
    import random

    from bug_prospector.adapters.tracker.github import GitHubAdapter
    from bug_prospector.adapters.vcs.git import GitAdapter
    from bug_prospector.config import ProjectConfig
    from bug_prospector.core.coverage import (
        CoverageMeasurer, is_coverage_candidate, needs_measurement, select_records, summarize,
    )
    from bug_prospector.core.process import DiskFullError
    from bug_prospector.core.storage import Storage
    from bug_prospector.core.validator import Validator

    dataset_dir: Path = ctx.obj["dataset_dir"]
    project = ProjectConfig.from_file(Path(project_file))
    if project.language.type.lower() != "rust":
        raise click.UsageError(f"bp coverage supports Rust projects only (language.type={project.language.type})")

    storage = Storage(dataset_dir)
    prefix = tracker or project.tracker_url
    records = storage.list_by_tracker(prefix)
    if bug_ids:
        records = [r for r in records if r.id in bug_ids]
    if kinds:
        records = [r for r in records if getattr(r.source, "kind", "issue") in kinds]
    population = [r for r in records if is_coverage_candidate(r)]

    if sample is not None and seed is None:
        seed = random.SystemRandom().randrange(2 ** 31)
    try:
        selected = select_records(population, sample, seed or 0)
    except ValueError as e:
        raise click.BadParameter(str(e), param_hint="--sample")
    todo = [r for r in selected if needs_measurement(r, remeasure)]

    click.echo(f"{len(population)} record(s) with a confirmed generated test.")
    if sample is not None:
        click.echo(f"  Random sample: {len(selected)} record(s)  (--sample {sample} --seed {seed})")
    else:
        click.echo(f"  All {len(selected)} record(s) selected.")
    if len(todo) < len(selected):
        click.echo(f"  ({len(selected) - len(todo)} already measured with the current generated test; "
                   "use --remeasure to measure again)")

    for r in todo[:20]:
        g = r.reproduction.generated_test
        click.echo(f"  {r.id}  ({len(g.case_names)} generated case(s))")
    if len(todo) > 20:
        click.echo(f"  ... and {len(todo) - 20} more")
    if dry_run:
        click.echo("[dry-run] Nothing was built or run.")
        return

    if todo:
        slug = GitHubAdapter.parse_slug(project.tracker_url)
        repo_slug_flat = slug.replace("/", "-")
        local_repo = dataset_dir / "repos" / repo_slug_flat
        GitAdapter().ensure_repo(project.repo_url, local_repo)
        validator = Validator(
            project.language, project.validation, worktree_path=dataset_dir / "worktrees" / repo_slug_flat,
        )
        measurer = CoverageMeasurer(
            validator, project.language, project.coverage,
            report_dir=dataset_dir / "coverage" / project.project_id,
        )
        click.echo(f"\nMeasuring coverage of {len(todo)} record(s)...")
        try:
            for i, r in enumerate(todo, 1):
                click.echo(f"[{i}/{len(todo)}] {r.id}")
                r.coverage = measurer.measure(local_repo, r, compare_existing=compare_existing)
                storage.save(r)
                click.echo(f"  {_coverage_line(r)}")
        except DiskFullError as e:
            click.echo(f"\n[aborted] {e}\n  Free up disk space and run the command again.", err=True)
            raise SystemExit(1)
        finally:
            validator.close()

    summary = summarize(selected)
    click.echo("\n[Coverage of the selected records]")
    _echo_coverage_summary(summary)

    if out_file:
        rows = []
        for r in selected:
            c = r.coverage
            rows.append({
                "bug_id": r.id,
                "status": c.status if c else None,
                "stale": bool(c and c.status == "measured" and c.is_stale(r.reproduction.generated_test)),
                "outdated": bool(c and c.is_outdated),
                "method_version": c.method_version if c else None,
                "detail": c.detail if c else "",
                "toolchain": c.toolchain if c else "",
                "measured_at": c.measured_at.isoformat() if c else None,
                "generated": _metrics_dict(c.generated) if c and c.generated else None,
                "existing": _metrics_dict(c.existing) if c and c.existing else None,
            })
        payload = {
            "project_id": project.project_id,
            "population": len(population),
            "sample": sample,
            "seed": seed if sample is not None else None,
            "summary": summary,
            "records": rows,
        }
        Path(out_file).parent.mkdir(parents=True, exist_ok=True)
        Path(out_file).write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        click.echo(f"\nWrote {out_file}")


def _metrics_dict(m) -> dict:
    from dataclasses import asdict

    return {
        **asdict(m),
        "changed_line_ratio": m.changed_line_ratio,
        "changed_function_lines": m.changed_function_lines,
        "changed_function_lines_covered": m.changed_function_lines_covered,
        "changed_function_line_ratio": m.changed_function_line_ratio,
        "changed_functions_measured": m.changed_functions_measured,
        "changed_functions_entered": m.changed_functions_entered,
        "changed_function_entry_ratio": m.changed_function_entry_ratio,
        "line_ratio": m.line_ratio,
    }


def _pct(ratio: float | None) -> str:
    return "n/a" if ratio is None else f"{ratio * 100:.1f}%"


def _coverage_line(record) -> str:
    """1レコードのカバレッジ結果の1行要約。"""
    c = record.coverage
    if c is None:
        return "not measured"
    if c.generated is None:
        return f"{c.status}: {(c.detail.strip().splitlines() or [''])[0][:150]}"
    def part(m) -> str:
        return (
            f"changed lines {m.changed_lines_covered}/{m.changed_lines} ({_pct(m.changed_line_ratio)}), "
            f"changed functions {m.changed_functions_entered}/{m.changed_functions_measured} entered, "
            f"their lines {m.changed_function_lines_covered}/{m.changed_function_lines} "
            f"({_pct(m.changed_function_line_ratio)})"
        )

    text = f"{part(c.generated)}, workspace lines {_pct(c.generated.line_ratio)}"
    if c.existing is not None:
        text += f"  | existing tests: {part(c.existing)}"
    return text


def _echo_coverage_summary(summary: dict) -> None:
    status = ", ".join(f"{k}={v}" for k, v in sorted(summary["status"].items(), key=lambda kv: -kv[1]))
    click.echo(f"  status: {status or '(none measured)'}" + (
        f"  ({summary['stale']} stale: the generated test was regenerated after measuring)" if summary["stale"] else ""
    ) + (
        f"  ({summary['outdated']} outdated: measured with an older method; run bp coverage again)"
        if summary.get("outdated") else ""
    ))
    rows = (
        ("changed_line_coverage", "changed-line coverage"),
        ("changed_function_line_coverage", "changed-function line coverage"),
        ("changed_function_entry", "changed functions entered"),
    )
    for label in ("generated", "existing"):
        s = summary.get(label)
        if not s or not s["records"]:
            continue
        click.echo(
            f"  {label} ({s['records']} record(s))  "
            f"workspace line coverage mean {_pct(s['workspace_line_coverage_mean'])}"
        )
        for key, title in rows:
            x = s[key]
            click.echo(
                f"    {title:<31} mean {_pct(x['mean'])}, median {_pct(x['median'])}, pooled {_pct(x['pooled'])}"
                "  | " + ", ".join(f"{k}={v}" for k, v in x["distribution"].items())
            )
    for key, title in (
        ("paired_changed_line_coverage", "changed lines"),
        ("paired_changed_function_line_coverage", "changed-function lines"),
    ):
        cmp = summary.get(key)
        if cmp:
            click.echo(f"  generated vs existing ({title}, same record): " + ", ".join(f"{k}={v}" for k, v in cmp.items()))


@cli.command(name="mutation")
@click.option(
    "--project", "-p", "project_file", required=True, type=click.Path(exists=True),
    help="Per-project YAML config file (language and validation settings are used to build and run tests)",
)
@click.option("--tracker", default=None, help="Filter by tracker URL (prefix match; defaults to the project's tracker_url)")
@click.option("--bug-id", "bug_ids", multiple=True, help="Filter by exact bug ID (repeatable)")
@click.option(
    "--kind", "kinds", multiple=True, type=click.Choice(["issue", "pull_request", "commit"]),
    help="Only records of these source kinds (repeatable)",
)
@click.option(
    "--sample", default=None, metavar="N|P%",
    help="Analyze a random sample of N records (or P percent) instead of all of them. "
         "Same sampling as bp coverage: the same --seed gives the same sample.",
)
@click.option("--seed", type=int, default=None, help="Random seed for --sample (default: random; it is printed)")
@click.option(
    "--compare-existing", is_flag=True,
    help="Also run the tests shipped with the fix that detected the bug (validation=valid) against the same mutants.",
)
@click.option("--reanalyze", is_flag=True, help="Analyze again even if the current generated test was analyzed.")
@click.option(
    "--out", "out_file", default=None, type=click.Path(dir_okay=False),
    help="Write the per-record results and the summary of the selected records as JSON.",
)
@click.option("--dry-run", is_flag=True, help="List the selected records only. Nothing is built or run.")
@click.pass_context
def mutation_cmd(
    ctx: click.Context,
    project_file: str,
    tracker: str | None,
    bug_ids: tuple[str, ...],
    kinds: tuple[str, ...],
    sample: str | None,
    seed: int | None,
    compare_existing: bool,
    reanalyze: bool,
    out_file: str | None,
    dry_run: bool,
) -> None:
    """Mutation analysis of confirmed generated tests, limited to the changed lines.

    Targets records with a confirmed generated test. For each one, the
    generated test is put back on the fix commit, cargo-mutants lists the
    mutants on the lines added or changed by the fix (ignoring whitespace-only
    changes by default), and each mutant is applied, built and tested with the
    project's test command, running only the generated test cases. The share
    of mutants that make a generated case fail is the mutation score. Results
    are stored in BugRecord.mutation. Rust only; needs cargo-mutants
    (`cargo install --locked cargo-mutants`). See doc/mutation.md.

    \b
    Examples:
      bp mutation --project clap.yaml --dry-run
      bp mutation --project clap.yaml --sample 10% --seed 1 --compare-existing --out mut.json
    """
    import json
    import random

    from bug_prospector.adapters.tracker.github import GitHubAdapter
    from bug_prospector.adapters.vcs.git import GitAdapter
    from bug_prospector.config import ProjectConfig
    from bug_prospector.core.coverage import is_coverage_candidate, select_records
    from bug_prospector.core.mutation import MutationAnalyzer, needs_analysis, summarize
    from bug_prospector.core.process import DiskFullError
    from bug_prospector.core.storage import Storage
    from bug_prospector.core.validator import Validator

    dataset_dir: Path = ctx.obj["dataset_dir"]
    project = ProjectConfig.from_file(Path(project_file))
    if project.language.type.lower() != "rust":
        raise click.UsageError(f"bp mutation supports Rust projects only (language.type={project.language.type})")

    storage = Storage(dataset_dir)
    prefix = tracker or project.tracker_url
    records = storage.list_by_tracker(prefix)
    if bug_ids:
        records = [r for r in records if r.id in bug_ids]
    if kinds:
        records = [r for r in records if getattr(r.source, "kind", "issue") in kinds]
    population = [r for r in records if is_coverage_candidate(r)]

    if sample is not None and seed is None:
        seed = random.SystemRandom().randrange(2 ** 31)
    try:
        selected = select_records(population, sample, seed or 0)
    except ValueError as e:
        raise click.BadParameter(str(e), param_hint="--sample")
    todo = [r for r in selected if needs_analysis(r, reanalyze)]

    click.echo(f"{len(population)} record(s) with a confirmed generated test.")
    if sample is not None:
        click.echo(f"  Random sample: {len(selected)} record(s)  (--sample {sample} --seed {seed})")
    else:
        click.echo(f"  All {len(selected)} record(s) selected.")
    if len(todo) < len(selected):
        click.echo(f"  ({len(selected) - len(todo)} already analyzed with the current generated test; "
                   "use --reanalyze to analyze again)")
    for r in todo[:20]:
        click.echo(f"  {r.id}  ({len(r.reproduction.generated_test.case_names)} generated case(s))")
    if len(todo) > 20:
        click.echo(f"  ... and {len(todo) - 20} more")
    if dry_run:
        click.echo("[dry-run] Nothing was built or run.")
        return

    if todo:
        slug = GitHubAdapter.parse_slug(project.tracker_url)
        repo_slug_flat = slug.replace("/", "-")
        local_repo = dataset_dir / "repos" / repo_slug_flat
        GitAdapter().ensure_repo(project.repo_url, local_repo)
        validator = Validator(
            project.language, project.validation, worktree_path=dataset_dir / "worktrees" / repo_slug_flat,
        )
        analyzer = MutationAnalyzer(
            validator, project.language, project.mutation,
            report_dir=dataset_dir / "mutation" / project.project_id,
        )
        click.echo(f"\nAnalyzing {len(todo)} record(s)...")
        try:
            for i, r in enumerate(todo, 1):
                click.echo(f"[{i}/{len(todo)}] {r.id}")
                r.mutation = analyzer.analyze(local_repo, r, compare_existing=compare_existing)
                storage.save(r)
                click.echo(f"  {_mutation_line(r)}")
        except DiskFullError as e:
            click.echo(f"\n[aborted] {e}\n  Free up disk space and run the command again.", err=True)
            raise SystemExit(1)
        finally:
            validator.close()

    summary = summarize(selected)
    click.echo("\n[Mutation analysis of the selected records]")
    _echo_mutation_summary(summary)

    if out_file:
        from dataclasses import asdict

        def metrics(m):
            if m is None:
                return None
            scores = {}
            for scope in SCOPES:
                for kind in ("all", "operator", "function"):
                    sub = m.subset(kind, scope)
                    scores[f"{scope}.{kind}"] = {"score": sub.score, "killed": sub.killed, "viable": sub.viable}
            return {**asdict(m), "scores": scores}

        rows = []
        for r in selected:
            m = r.mutation
            rows.append({
                "bug_id": r.id,
                "status": m.status if m else None,
                "stale": bool(m and m.status == "measured" and m.is_stale(r.reproduction.generated_test)),
                "outdated": bool(m and m.is_outdated),
                "method_version": m.method_version if m else None,
                "detail": m.detail if m else "",
                "tool": m.tool if m else "",
                "toolchain": m.toolchain if m else "",
                "measured_at": m.measured_at.isoformat() if m else None,
                "ignore_whitespace": m.ignore_whitespace if m else None,
                "mutants_listed": m.mutants_listed if m else 0,
                "changed_lines": m.changed_lines if m else 0,
                "unmutated_file_lines": m.unmutated_file_lines if m else 0,
                "mutated_lines": m.mutated_lines if m else 0,
                "operator_mutated_lines": m.operator_mutated_lines if m else 0,
                "fallback_mutants": m.fallback_mutants if m else 0,
                "uncompiled_mutants": m.uncompiled_mutants if m else 0,
                "changed_functions": m.changed_functions if m else 0,
                "mutated_functions": m.mutated_functions if m else 0,
                "function_mutants_listed": m.function_mutants_listed if m else 0,
                "uncompiled_function_mutants": m.uncompiled_function_mutants if m else 0,
                "generated": metrics(m.generated) if m else None,
                "existing": metrics(m.existing) if m else None,
            })
        payload = {
            "project_id": project.project_id,
            "population": len(population),
            "sample": sample,
            "seed": seed if sample is not None else None,
            "summary": summary,
            "records": rows,
        }
        Path(out_file).parent.mkdir(parents=True, exist_ok=True)
        Path(out_file).write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        click.echo(f"\nWrote {out_file}")


def _mutation_line(record) -> str:
    """1レコードのミューテーション解析の1行要約。"""
    m = record.mutation
    if m is None:
        return "not analyzed"
    if m.generated is None:
        return f"{m.status}: {(m.detail.strip().splitlines() or [''])[0][:150]}"

    def part(x) -> str:
        texts = []
        for scope, title in (("changed_lines", "lines"), ("changed_functions", "functions")):
            op, fn = x.subset("operator", scope), x.subset("function", scope)
            texts.append(
                f"{title}: operator {op.killed}/{op.viable} ({_pct(op.score)}), "
                f"fn-value {fn.killed}/{fn.viable} ({_pct(fn.score)})"
            )
        return "; ".join(texts) + (f"; unviable {x.count('unviable')}" if x.count("unviable") else "")

    lines = (
        f"{m.mutated_lines}/{m.changed_lines} changed line(s), "
        f"{m.mutated_functions}/{m.changed_functions} changed function(s) mutated"
    )
    if not m.generated.mutants:
        reason = next((n for n in reversed(m.detail.strip().splitlines()) if n.startswith(("no changed line", "no mutant", "all "))), "")
        return f"no mutant ({lines})" + (f": {reason[:150]}" if reason else "")
    text = f"{len(m.generated.mutants)} mutant(s) ({lines}): {part(m.generated)}"
    if m.existing is not None:
        text += f"  | existing tests: {part(m.existing)}"
    return text


def _echo_mutation_summary(summary: dict) -> None:
    status = ", ".join(f"{k}={v}" for k, v in sorted(summary["status"].items(), key=lambda kv: -kv[1]))
    click.echo(f"  status: {status or '(none analyzed)'}" + (
        f"  ({summary['stale']} stale: the generated test was regenerated after analyzing)" if summary["stale"] else ""
    ) + (
        f"  ({summary['outdated']} outdated: analyzed with an older method; run bp mutation again)"
        if summary.get("outdated") else ""
    ))
    reach = summary.get("reach")
    if reach and reach["lines"]["changed"]:
        lines, mutants, without = reach["lines"], reach["mutants"], reach["records_without_mutants"]
        fns = reach["functions"]
        click.echo(
            f"  changed lines with a mutant: {lines['mutated']}/{lines['changed']} ({_pct(lines['mutated_ratio'])}), "
            f"with an operator mutant: {lines['operator_mutated']} ({_pct(lines['operator_mutated_ratio'])})"
        )
        click.echo(
            f"  changed functions with a mutant: {fns['mutated']}/{fns['changed']} ({_pct(fns['mutated_ratio'])})"
        )
        click.echo(
            f"  mutants listed: {mutants['listed']} on changed lines (via --Zmutate-file {mutants['fallback']}, "
            f"not compiled {mutants['uncompiled']}), {mutants['function_listed']} more in changed functions "
            f"(not compiled {mutants['function_uncompiled']})"
        )
        if any(without.values()):
            click.echo("  records without a changed-line mutant: " + ", ".join(f"{k}={v}" for k, v in without.items() if v))
    for label in ("generated", "existing"):
        s = summary.get(label)
        if not s or not s["records"]:
            continue
        click.echo(f"  {label} ({s['records']} record(s))")
        for scope in SCOPES:
            click.echo(f"    [{scope}]")
            for kind in ("operator", "function", "all"):
                ms, counts = s[scope]["mutation_score"][kind], s[scope]["mutants"][kind]
                click.echo(
                    f"      {kind:<9} score: mean {_pct(ms['mean'])}, median {_pct(ms['median'])}, "
                    f"pooled {_pct(ms['pooled'])}  | "
                    + ", ".join(f"{k}={v}" for k, v in counts.items() if v)
                )
                click.echo("                distribution: " + ", ".join(f"{k}={v}" for k, v in ms["distribution"].items()))
    cmp = summary.get("paired_mutation_score")
    if cmp:
        click.echo("  generated vs existing (same record, same mutants):")
        for scope in SCOPES:
            click.echo(f"    [{scope}]")
            for kind in ("operator", "function", "all"):
                click.echo(
                    f"      {kind:<9} score: " + ", ".join(f"{k}={v}" for k, v in cmp[scope][kind].items())
                    + "  | per mutant: "
                    + ", ".join(f"{k}={v}" for k, v in summary["paired_mutants"][scope][kind].items())
                )


def _llm_cost_by_outcome(usage_dir: Path, records_by_id: dict) -> dict:
    """
    LLM の使用量ログ（<dataset>/llm-usage/*.jsonl）の費用を、対象レコードの現在の生成結果
    （reproduction.generation.status。生成を試みていなければ "(no generation)"）ごと・呼び出しの種類ごとに
    合計する。対象レコード（records_by_id）以外の呼び出しは数えない。読めない行（書き込み途中で
    ディスクが一杯になった等）は飛ばして件数を数える。
    """
    import json

    by_status: dict[str, float] = {}
    by_kind: dict[str, float] = {}
    calls = broken = 0
    total = 0.0
    for path in sorted(usage_dir.glob("*.jsonl")) if usage_dir.is_dir() else []:
        with path.open(encoding="utf-8", errors="replace") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    broken += 1
                    continue
                record = records_by_id.get(entry.get("bug_id"))
                if record is None:
                    continue
                cost = entry.get("total_cost_usd") or 0.0
                g = record.reproduction.generation
                key = g.status if g is not None else "(no generation)"
                by_status[key] = by_status.get(key, 0.0) + cost
                kind = entry.get("kind") or "unknown"
                by_kind[kind] = by_kind.get(kind, 0.0) + cost
                calls += 1
                total += cost
    return {
        "total_usd": round(total, 4),
        "calls": calls,
        "by_generation_status": {k: round(v, 4) for k, v in by_status.items()},
        "by_kind": {k: round(v, 4) for k, v in by_kind.items()},
        "broken_lines": broken,
    }


def _print_llm_usage(usage_records: list[dict], outcomes: dict[str, tuple[bool, int]], log_path: Path) -> None:
    """bp generate-tests 実行後に、レコード単位のトークン使用量・コストを表示する。"""
    if not usage_records:
        return
    keys = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    per_bug: dict[str, dict] = {}
    for u in usage_records:
        agg = per_bug.setdefault(u["bug_id"], {"calls": 0, "cost": 0.0, "turns": 0, **{k: 0 for k in keys}})
        agg["calls"] += 1
        agg["cost"] += u.get("total_cost_usd") or 0.0
        agg["turns"] += u.get("num_turns") or 0
        for k in keys:
            agg[k] += u.get(k) or 0

    click.echo("\nLLM usage (per record):")
    header = ("bug_id", "result", "calls", "turns", "input", "output", "cache_w", "cache_r", "cost_usd")
    fmt = "  {:<36} {:<10} {:>5} {:>5} {:>8} {:>8} {:>10} {:>11} {:>9}"
    click.echo(fmt.format(*header))
    total = {"calls": 0, "cost": 0.0, "turns": 0, **{k: 0 for k in keys}}
    for bug_id, agg in per_bug.items():
        if bug_id in outcomes:
            result = "confirmed" if outcomes[bug_id][0] else "failed"
        else:
            result = "screened"  # 生成まで進まなかった（判定のみ）
        click.echo(fmt.format(
            bug_id, result, agg["calls"], agg["turns"],
            *(agg[k] for k in keys), f"{agg['cost']:.4f}",
        ))
        for k in total:
            total[k] += agg[k]
    click.echo(fmt.format("TOTAL", "", total["calls"], total["turns"], *(total[k] for k in keys), f"{total['cost']:.4f}"))
    click.echo(f"  (raw per-call log: {log_path})")


if __name__ == "__main__":
    cli()

