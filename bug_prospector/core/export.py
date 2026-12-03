"""
配布用のデータセットの書き出し（bp export-dataset。doc/collection-quality-fix.md 4.9節）。

品質の条件（プロファイル）でレコードを選び、1行1レコードの JSONL と、レコードごとのパッチ・テストファイルを
書き出す。除外したレコードは理由つきで excluded.jsonl に出す。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from .models.issue import KIND_ISSUE
from .models.record import LLM_VALID, VALID, BugRecord
from .test_generator import _safe_relative_path

PROFILES = ("strict", "default", "lenient")

# 修正の機械的な確認（fix_checks）のうち、不合格なら除外するもの（プロファイルごと）
_EXCLUDING_CHECKS = {
    "strict": {"revert", "follow_up_fix", "ci"},
    "default": {"revert"},
    "lenient": set(),
}


@dataclass
class Verdict:
    included: bool
    reasons: list[str] = field(default_factory=list)   # 除外の理由
    flags: list[str] = field(default_factory=list)     # 含めたうえで利用者に知らせる品質上の注意


def evaluate(
    record: BugRecord,
    profile: str = "default",
    include_status: set[str] | None = None,
    exclude_checks: set[str] | None = None,
) -> Verdict:
    """
    record を書き出すかを判定する。

    - 検証: validation.status が include_status（既定 valid / llm_valid。strict は valid のみ）
    - バグ判定: strict は bug_classification.is_bug=true が必須。default は Issue 起点（独立したバグ報告がある）
      なら判定が無くても含める（unclassified_issue として知らせる）が、PR 起点・直接コミットは判定が必須。
      lenient は判定を問わない。いずれも is_bug=false は除外
    - 修正の確認: exclude_checks（既定はプロファイルごと）の確認に落ちたものは除外。それ以外の不合格は知らせる
    - バグ状態でビルドできなかったものを再現とみなしたもの（buggy_outcome=not_built）は知らせる
    """
    if profile not in PROFILES:
        raise ValueError(f"unknown profile: {profile!r} (choose from {', '.join(PROFILES)})")
    statuses = include_status or ({VALID} if profile == "strict" else {VALID, LLM_VALID})
    excluding = _EXCLUDING_CHECKS[profile] if exclude_checks is None else exclude_checks
    reasons: list[str] = []
    flags: list[str] = []

    status = record.validation.status if record.validation else "skipped"
    if status not in statuses:
        reasons.append(f"validation status is {status}")

    c = record.bug_classification
    kind = getattr(record.source, "kind", KIND_ISSUE)
    if c is not None and not c.is_bug:
        reasons.append(f"classified as not a bug ({c.category})")
    elif c is None:
        if profile == "strict" or (profile == "default" and kind != KIND_ISSUE):
            reasons.append(f"no bug classification ({kind})")
        else:
            flags.append("unclassified_issue" if kind == KIND_ISSUE else f"unclassified_{kind}")

    for name, result in (record.fix_checks or {}).items():
        if result.passed is False:
            if name in excluding:
                reasons.append(f"fix check failed: {name} ({result.detail})")
            else:
                flags.append(f"fix_check_failed:{name}")

    v = record.validation
    if v is not None and v.buggy_outcome == "not_built":
        flags.append("reproduced_by_build_failure")
    g = record.reproduction.generated_test
    if status == LLM_VALID and g is not None and g.buggy_outcome == "not_built":
        flags.append("generated_test_reproduced_by_build_failure")
    if v is not None and v.flaky_tests:
        flags.append("flaky_tests_excluded")
    if v is not None and "changed package not covered by test command" in (v.detail or ""):
        flags.append("changed_package_not_tested")
    if kind != KIND_ISSUE:
        flags.append(f"no_independent_bug_report:{kind}")

    return Verdict(included=not reasons, reasons=reasons, flags=flags)


def summarize(record: BugRecord, flags: list[str]) -> dict:
    """dataset.jsonl の1行（テスト出力の全文は含めない）。"""
    v = record.validation
    fixed_tests: list[str] = []
    if v and v.fix_result and v.buggy_result:
        fix_passed = {tc.key for tc in v.fix_result.test_cases if tc.passed}
        fixed_tests = [tc.key for tc in v.buggy_result.test_cases if not tc.passed and tc.key in fix_passed]
    g = record.reproduction.generated_test
    env = record.reproduction.environment
    c = record.bug_classification
    return {
        "id": record.id,
        "source": {
            "kind": getattr(record.source, "kind", KIND_ISSUE),
            "url": record.source.issue_url,
            "title": record.source.title,
            "body": record.source.body,
            "labels": record.source.labels,
            "created_at": record.source.created_at.isoformat() if record.source.created_at else None,
            "closed_at": record.source.closed_at.isoformat() if record.source.closed_at else None,
        },
        "repository": {
            "url": record.repository.url,
            "buggy_commit": record.repository.buggy_commit,
            "fix_commit": record.repository.fix_commit,
        },
        "pr": {"number": record.pr.pr_number, "url": record.pr.pr_url, "merge_method": record.pr.merge_method}
        if record.pr else None,
        "fix": {
            "message": record.fix.message,
            "changed_files": record.fix.changed_files,
            "lines_added": record.fix.lines_added,
            "lines_deleted": record.fix.lines_deleted,
        },
        "bug_classification": {"is_bug": c.is_bug, "category": c.category, "reason": c.reason, "model": c.model}
        if c else None,
        "validation": {
            "status": v.status if v else None,
            "buggy_outcome": v.buggy_outcome if v else "",
            "detail": v.detail if v else "",
            "fixed_tests": [k for k in fixed_tests if not v or k not in v.flaky_tests],
            "flaky_tests": v.flaky_tests if v else [],
            "repeats": v.repeats if v else 1,
        },
        "existing_test": {"files": record.reproduction.existing_test.files} if record.reproduction.existing_test else None,
        "generated_test": {
            "files": [f.path for f in g.files] or [g.file_path],
            "case_names": g.case_names,
            "reproducing_cases": g.reproducing_cases,
            "buggy_outcome": g.buggy_outcome,
            "model": g.model,
            "attempts": g.attempts,
        } if g and g.confirmed else None,
        "fix_checks": {name: r.passed for name, r in (record.fix_checks or {}).items()},
        "environment": {
            "language": env.language,
            "toolchain": env.language_version,
            "os": env.os_hint,
            "test_commands": env.test_commands,
            "build_commands": env.build_commands,
        },
        "quality_flags": flags,
    }


def export_dataset(
    records: list[BugRecord],
    out_dir: Path,
    profile: str = "default",
    include_status: set[str] | None = None,
    exclude_checks: set[str] | None = None,
) -> tuple[int, int]:
    """
    書き出す。Returns: (含めた件数, 除外した件数)。

    <out_dir>/dataset.jsonl     含めたレコード（summarize の形）
    <out_dir>/excluded.jsonl    除外したレコードの id と理由
    <out_dir>/<bug_id>/fix.patch            修正の差分（buggy → fix）
    <out_dir>/<bug_id>/existing_test.patch  修正に同梱されたテストの差分（あれば）
    <out_dir>/<bug_id>/generated/...        確認済みの生成テストのファイル（llm_valid 等）と generated.patch
    <out_dir>/<bug_id>/meta.json            dataset.jsonl の該当行
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    included = excluded = 0
    with open(out_dir / "dataset.jsonl", "w", encoding="utf-8") as ds, \
            open(out_dir / "excluded.jsonl", "w", encoding="utf-8") as ex:
        for record in records:
            verdict = evaluate(record, profile, include_status, exclude_checks)
            if not verdict.included:
                ex.write(json.dumps({"id": record.id, "reasons": verdict.reasons}, ensure_ascii=False) + "\n")
                excluded += 1
                continue
            row = summarize(record, verdict.flags)
            ds.write(json.dumps(row, ensure_ascii=False) + "\n")
            _write_files(out_dir / record.id, record, row)
            included += 1
    return included, excluded


def _write_files(bug_dir: Path, record: BugRecord, row: dict) -> None:
    bug_dir.mkdir(parents=True, exist_ok=True)
    (bug_dir / "fix.patch").write_text(record.fix.diff, encoding="utf-8")
    if record.reproduction.existing_test:
        (bug_dir / "existing_test.patch").write_text(record.reproduction.existing_test.diff, encoding="utf-8")
    g = record.reproduction.generated_test
    if g is not None and g.confirmed:
        gen_dir = bug_dir / "generated"
        contents = {f.path: f.content for f in g.files} or {g.file_path: g.source_code}
        for rel, content in contents.items():
            path = gen_dir / _safe_relative_path(rel)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        patch = "".join(f.diff for f in g.files if f.diff)
        if patch:
            (gen_dir / "generated.patch").write_text(patch, encoding="utf-8")
    (bug_dir / "meta.json").write_text(json.dumps(row, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
