"""配布用の書き出し（doc/collection-quality-fix.md 4.9節）。"""
from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from bug_prospector.core.export import evaluate, export_dataset
from bug_prospector.core.models.environment import EnvironmentInfo
from bug_prospector.core.models.issue import IssueInfo, UserInfo
from bug_prospector.core.models.record import (
    BugClassificationInfo, BugRecord, FixCheckResult, FixInfo, GeneratedTestFile, GeneratedTestInfo,
    MetaInfo, RepoInfo, ReproInfo, TestCaseResult, TestRunResult, ValidationResult,
)

NOW = datetime.now(timezone.utc)


def _record(status="valid", kind="pull_request", is_bug: bool | None = True, checks=None, generated=False,
            buggy_outcome="failed") -> BugRecord:
    fix_run = TestRunResult(passed=True, exit_code=0, test_cases=[TestCaseResult(name="t::a", passed=True, target="x")])
    buggy_run = TestRunResult(passed=False, exit_code=1, test_cases=[TestCaseResult(name="t::a", passed=False, target="x")])
    g = GeneratedTestInfo(
        file_path="tests/gen.rs", function_name="gen", source_code="#[test] fn gen() {}\n", framework="rust",
        provider="fake", model="m", attempts=1, confirmed=True, generated_at=NOW,
        files=[GeneratedTestFile(path="tests/gen.rs", change="added", content="#[test] fn gen() {}\n", diff="D\n")],
        case_names=["x::gen"], reproducing_cases=["x::gen"],
    ) if generated else None
    return BugRecord(
        id="bug-1",
        source=IssueInfo(tracker_type="github", tracker_url="https://github.com/o/r", issue_id="1",
                         issue_url="https://github.com/o/r/pull/1", title="Fix crash", body="b", labels=[],
                         reporter=UserInfo(login="u"), created_at=NOW, closed_at=NOW, kind=kind),
        repository=RepoInfo(vcs_type="git", url="https://github.com/o/r", buggy_commit="a", fix_commit="b"),
        reproduction=ReproInfo(environment=EnvironmentInfo(language="rust", language_version="rustc 1", os_hint="Linux"),
                               generated_test=g),
        fix=FixInfo(commit="b", message="m", author_name="u", committed_at=NOW, diff="FIXDIFF\n"),
        metadata=MetaInfo(collected_at=NOW),
        validation=ValidationResult(status=status, fix_result=fix_run, buggy_result=buggy_run, buggy_outcome=buggy_outcome),
        bug_classification=None if is_bug is None else BugClassificationInfo(
            is_bug=is_bug, category="bug" if is_bug else "feature_request", reason="r", provider="p", model="m",
            assessed_at=NOW),
        fix_checks={k: FixCheckResult(passed=v, detail=k) for k, v in (checks or {}).items()},
    )


class TestEvaluate:
    def test_default_includes_classified_bug(self):
        v = evaluate(_record())
        assert v.included and "no_independent_bug_report:pull_request" in v.flags

    def test_not_a_bug_is_excluded_in_every_profile(self):
        for profile in ("strict", "default", "lenient"):
            assert not evaluate(_record(is_bug=False), profile).included

    @pytest.mark.parametrize("kind, profile, included", [
        ("pull_request", "default", False),   # バグ報告の無い出自は判定が必須
        ("issue", "default", True),           # Issue はバグ報告があるので、判定が無くても含める（知らせる）
        ("issue", "strict", False),
        ("pull_request", "lenient", True),
    ])
    def test_unclassified(self, kind, profile, included):
        assert evaluate(_record(kind=kind, is_bug=None), profile).included is included

    def test_llm_valid_is_not_strict(self):
        assert evaluate(_record(status="llm_valid"), "default").included
        assert not evaluate(_record(status="llm_valid"), "strict").included

    def test_fix_checks(self):
        r = _record(checks={"revert": False})
        assert not evaluate(r, "default").included
        r = _record(checks={"follow_up_fix": False})
        assert evaluate(r, "default").included and "fix_check_failed:follow_up_fix" in evaluate(r).flags
        assert not evaluate(r, "strict").included
        assert evaluate(_record(checks={"revert": False}), "default", exclude_checks=set()).included

    def test_build_failure_reproduction_is_flagged(self):
        assert "reproduced_by_build_failure" in evaluate(_record(buggy_outcome="not_built")).flags

    def test_unmeasured_status_is_excluded(self):
        v = evaluate(_record(status="buggy_build_failed"))
        assert not v.included and "validation status is buggy_build_failed" in v.reasons


class TestExportDataset:
    def test_writes_rows_files_and_exclusions(self, tmp_path):
        good = _record(status="llm_valid", generated=True)
        bad = _record(is_bug=False)
        bad.id = "bug-2"
        included, excluded = export_dataset([good, bad], tmp_path)

        assert (included, excluded) == (1, 1)
        [row] = [json.loads(l) for l in (tmp_path / "dataset.jsonl").read_text().splitlines()]
        assert row["id"] == "bug-1"
        assert row["validation"]["fixed_tests"] == ["x::t::a"]
        assert row["environment"]["toolchain"] == "rustc 1"
        assert row["generated_test"]["case_names"] == ["x::gen"]
        assert "stdout" not in json.dumps(row)
        assert (tmp_path / "bug-1" / "fix.patch").read_text() == "FIXDIFF\n"
        assert (tmp_path / "bug-1" / "generated" / "tests" / "gen.rs").exists()
        assert (tmp_path / "bug-1" / "generated" / "generated.patch").read_text() == "D\n"
        [ex] = [json.loads(l) for l in (tmp_path / "excluded.jsonl").read_text().splitlines()]
        assert ex["id"] == "bug-2" and ex["reasons"][0].startswith("classified as not a bug")


def test_flaky_tests_are_flagged_and_not_listed_as_fixed():
    r = _record()
    r.validation.flaky_tests = ["x::t::a"]
    r.validation.repeats = 3
    v = evaluate(r)
    assert "flaky_tests_excluded" in v.flags
    from bug_prospector.core.export import summarize
    row = summarize(r, v.flags)
    assert row["validation"]["fixed_tests"] == [] and row["validation"]["flaky_tests"] == ["x::t::a"]
    assert row["validation"]["repeats"] == 3
