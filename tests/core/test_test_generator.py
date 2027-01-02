from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest

from bug_prospector.adapters.llm.base import LLMAdapter, LLMUnavailableError, TestabilityVerdict, TestGenerationTask
from bug_prospector.config import LanguageConfig, LLMConfig
from bug_prospector.core.models.environment import EnvironmentInfo
from bug_prospector.core.models.issue import IssueInfo, UserInfo
from bug_prospector.core.models.record import (
    ERROR,
    GEN_CONFIRMED,
    GEN_ERROR,
    GEN_FAILED,
    GEN_NOT_TESTABLE,
    LLM_VALID,
    BugRecord,
    FixInfo,
    GeneratedTestInfo,
    GenerationInfo,
    INVALID,
    MetaInfo,
    RepoInfo,
    ReproInfo,
    TestabilityInfo,
    VALID,
    ValidationResult,
)
from bug_prospector.core.storage import Storage
from bug_prospector.core.models.record import FILE_ADDED, FILE_MODIFIED, GeneratedTestFile
from bug_prospector.core.test_generator import (
    ROUTE_COLLECT,
    ROUTE_GENERATE_TESTS,
    TestGenerator,
    attach_existing_test,
    export_generated_tests,
    extract_existing_test,
    is_candidate,
)
from bug_prospector.core.validator import GenerationAttemptResult

TEST_PATTERNS = ["tests/**", "test_*.py", "*_test.py"]

_DIFF_SOURCE_ONLY = """diff --git a/src/foo.py b/src/foo.py
--- a/src/foo.py
+++ b/src/foo.py
@@ -1,2 +1,2 @@
-def foo(): return 1
+def foo(): return 2
"""

_DIFF_WITH_TEST = """diff --git a/src/foo.py b/src/foo.py
--- a/src/foo.py
+++ b/src/foo.py
@@ -1,2 +1,2 @@
-def foo(): return 1
+def foo(): return 2
diff --git a/tests/test_foo.py b/tests/test_foo.py
--- a/tests/test_foo.py
+++ b/tests/test_foo.py
@@ -1,2 +1,3 @@
 def test_foo():
     assert foo() == 2
+    assert True
"""


def _record(
    diff: str = _DIFF_SOURCE_ONLY,
    status: str = INVALID,
    buggy_commit: str = "a",
    fix_commit: str = "b",
    generated_test: GeneratedTestInfo | None = None,
) -> BugRecord:
    now = datetime.now(timezone.utc)
    return BugRecord(
        id="bug-1",
        source=IssueInfo(
            tracker_type="github", tracker_url="https://github.com/example/repo",
            issue_id="1", issue_url="https://github.com/example/repo/issues/1",
            title="title", body="body", labels=["bug"],
            reporter=UserInfo(login="someone"), created_at=now,
        ),
        repository=RepoInfo(vcs_type="git", url="https://github.com/example/repo",
                             buggy_commit=buggy_commit, fix_commit=fix_commit),
        reproduction=ReproInfo(environment=EnvironmentInfo(language="python"), generated_test=generated_test),
        fix=FixInfo(commit=fix_commit, message="fix", author_name="someone", committed_at=now, diff=diff),
        metadata=MetaInfo(collected_at=now),
        validation=ValidationResult(status=status) if status else None,
    )


class TestIsCandidate:
    def test_candidate_when_no_test_in_diff_and_invalid(self):
        assert is_candidate(_record(diff=_DIFF_SOURCE_ONLY, status=INVALID)) is True

    def test_candidate_even_when_diff_already_has_test(self):
        assert is_candidate(_record(diff=_DIFF_WITH_TEST, status=INVALID)) is True

    def test_candidate_when_existing_test_is_valid(self):
        assert is_candidate(_record(diff=_DIFF_WITH_TEST, status=VALID)) is True

    @pytest.mark.parametrize("status", ["not_bug", "fix_rejected"])
    def test_not_candidate_when_not_a_bug_fix(self, status):
        assert is_candidate(_record(status=status)) is False

    def test_not_candidate_when_screened_as_not_testable(self):
        r = _record(diff=_DIFF_SOURCE_ONLY, status=INVALID)
        r.reproduction.testability = _testability(False)
        assert is_candidate(r) is False

    def test_candidate_when_screened_as_testable(self):
        r = _record(diff=_DIFF_SOURCE_ONLY, status=INVALID)
        r.reproduction.testability = _testability(True)
        assert is_candidate(r) is True

    def test_not_candidate_when_no_changed_package_is_tested(self):
        # nushell の --exclude nu_plugin_polars 等: 再現テストを置いても実行されない
        r = _record(diff=_DIFF_SOURCE_ONLY, status=INVALID)
        r.validation.detail = (
            "no fail-to-pass\nchanged package not covered by test command: nu_plugin_polars\n"
            "no changed package is covered by test command"
        )
        assert is_candidate(r) is False

    def test_candidate_when_only_some_changed_packages_are_untested(self):
        r = _record(diff=_DIFF_SOURCE_ONLY, status=INVALID)
        r.validation.detail = "changed package not covered by test command: nu_plugin_polars"
        assert is_candidate(r) is True

    def test_not_candidate_without_buggy_commit(self):
        assert is_candidate(_record(diff=_DIFF_SOURCE_ONLY, buggy_commit="")) is False

    def test_not_candidate_without_fix_commit(self):
        assert is_candidate(_record(diff=_DIFF_SOURCE_ONLY, fix_commit="")) is False

    def test_not_candidate_when_already_confirmed_by_llm(self):
        generated = GeneratedTestInfo(
            file_path="tests/test_gen.py", function_name="test_bug", source_code="...",
            framework="python", provider="claude_code", model="claude-opus-5",
            attempts=1, confirmed=True, generated_at=datetime.now(timezone.utc),
        )
        assert is_candidate(_record(diff=_DIFF_SOURCE_ONLY, generated_test=generated)) is False

    def test_candidate_when_prior_attempt_unconfirmed(self):
        generated = GeneratedTestInfo(
            file_path="tests/test_gen.py", function_name="test_bug", source_code="...",
            framework="python", provider="claude_code", model="claude-opus-5",
            attempts=3, confirmed=False, generated_at=datetime.now(timezone.utc),
        )
        assert is_candidate(_record(diff=_DIFF_SOURCE_ONLY, generated_test=generated)) is True

    @pytest.mark.parametrize("status", ["valid", "invalid", "skipped", "setup_failed", "patch_failed", "timeout", "error"])
    def test_candidate_for_each_retargetable_status(self, status):
        assert is_candidate(_record(diff=_DIFF_SOURCE_ONLY, status=status)) is True

    def test_buggy_build_failed_is_skipped_by_default(self):
        r = _record(diff=_DIFF_WITH_TEST, status="buggy_build_failed")
        assert is_candidate(r) is False
        assert is_candidate(r, include_buggy_build_failed=True) is True

    def test_not_candidate_when_no_validation_result_but_status_field_none(self):
        # validation=None はフォールバックで "skipped" 扱い → 対象
        r = _record(diff=_DIFF_SOURCE_ONLY)
        r.validation = None
        assert is_candidate(r) is True


def _generated(file_path: str = "tests/test_repro.py") -> GeneratedTestInfo:
    return GeneratedTestInfo(
        file_path=file_path, function_name="test_repro", source_code="def test_repro():\n    assert True\n",
        framework="python", provider="claude_code", model="claude-opus-5-5",
        attempts=2, confirmed=True, generated_at=datetime.now(timezone.utc),
    )


class TestExportGeneratedTests:
    def test_writes_test_file_and_meta(self, tmp_path):
        record = _record(generated_test=_generated())
        exported = export_generated_tests([record], tmp_path)

        test_path = tmp_path / "bug-1" / "tests" / "test_repro.py"
        assert exported == [(record, test_path)]
        assert test_path.read_text(encoding="utf-8") == "def test_repro():\n    assert True\n"
        meta = json.loads((tmp_path / "bug-1" / "meta.json").read_text(encoding="utf-8"))
        assert meta["bug_id"] == "bug-1"
        assert meta["fix_commit"] == "b"
        assert meta["attempts"] == 2
        assert meta["model"] == "claude-opus-5-5"

    def test_skips_records_without_generated_test(self, tmp_path):
        assert export_generated_tests([_record()], tmp_path) == []
        assert not any(tmp_path.iterdir())

    @pytest.mark.parametrize("file_path", ["../../evil.py", "/abs/evil.py", r"C:\abs\evil.py"])
    def test_path_cannot_escape_bug_dir(self, tmp_path, file_path):
        record = _record(generated_test=_generated(file_path))
        [(_, path)] = export_generated_tests([record], tmp_path)
        assert path.resolve().is_relative_to((tmp_path / "bug-1").resolve())
        assert path.name == "evil.py"


def _testability(testable: bool) -> TestabilityInfo:
    return TestabilityInfo(
        testable=testable, category="program_bug" if testable else "not_program_bug", reason="r",
        provider="fake", model="m", assessed_at=datetime.now(timezone.utc),
    )


class _FakeLLM(LLMAdapter):
    provider = "fake"

    def __init__(self, verdict: TestabilityVerdict | BaseException) -> None:
        self._verdict = verdict
        self.screened: list[str] = []

    def generate_test(self, worktree: Path, task: TestGenerationTask, feedback: str | None = None) -> str:
        raise AssertionError("TestGenerator calls generate_test only via the validator")

    def assess_testability(self, task: TestGenerationTask) -> TestabilityVerdict:
        self.screened.append(task.bug_id)
        if isinstance(self._verdict, BaseException):
            raise self._verdict
        return self._verdict


class _FakeValidator:
    def __init__(self) -> None:
        self.generated_for: list[str] = []
        self.confirm = False
        self.existing_diffs: list[str | None] = []
        self.validated_alone: list[str] = []
        self.existing_result: ValidationResult | None = ValidationResult(status=VALID)
        self.attempts = 1

    def validate_with_generated_test(
        self, *, bug_id: str, existing_diff: str | None = None, **kwargs,
    ) -> GenerationAttemptResult:
        self.generated_for.append(bug_id)
        self.existing_diffs.append(existing_diff)
        existing = self.existing_result if existing_diff is not None else None
        if self.confirm:
            return GenerationAttemptResult(
                confirmed=True, generated_test=_generated(), attempts=1, existing_validation=existing,
            )
        return GenerationAttemptResult(
            confirmed=False, attempts=self.attempts, last_feedback="nope", existing_validation=existing,
        )

    def validate(self, *, bug_id: str, **kwargs) -> ValidationResult:
        self.validated_alone.append(bug_id)
        return ValidationResult(status=INVALID)

    def apply_environment(self, environment) -> None:
        environment.os_hint = "fake-os"


def _generator(tmp_path, llm: _FakeLLM, screening: bool = True):
    storage = Storage(tmp_path / "dataset")
    validator = _FakeValidator()
    generator = TestGenerator(
        storage=storage, validator=validator, llm=llm,  # type: ignore[arg-type]
        llm_config=LLMConfig(enabled=True, screening=screening),
        lang_config=LanguageConfig(type="python", test_patterns=TEST_PATTERNS),
    )
    return generator, storage, validator


class TestScreening:
    def test_not_testable_record_is_excluded_and_verdict_saved(self, tmp_path):
        llm = _FakeLLM(TestabilityVerdict(testable=False, category="not_program_bug", reason="docs", model="m"))
        generator, storage, validator = _generator(tmp_path, llm)

        confirmed, failed, skipped, excluded = generator.run(tmp_path, [_record()])

        assert (confirmed, failed, skipped, excluded) == (0, 0, 0, 1)
        assert validator.generated_for == []
        saved = storage.list_all()[0]
        assert saved.reproduction.testability.testable is False
        assert saved.reproduction.testability.category == "not_program_bug"
        assert saved.reproduction.testability.provider == "fake"
        assert saved.reproduction.generation.status == GEN_NOT_TESTABLE
        # 保存された判定により、以降の実行では候補にならない
        assert is_candidate(saved) is False

    def test_testable_record_proceeds_to_generation(self, tmp_path):
        llm = _FakeLLM(TestabilityVerdict(testable=True, category="program_bug", reason="logic"))
        generator, storage, validator = _generator(tmp_path, llm)

        confirmed, failed, _, excluded = generator.run(tmp_path, [_record()])

        assert (confirmed, failed, excluded) == (0, 1, 0)
        assert validator.generated_for == ["bug-1"]
        assert storage.list_all()[0].reproduction.testability.testable is True

    def test_already_screened_record_is_not_asked_again(self, tmp_path):
        llm = _FakeLLM(TestabilityVerdict(testable=False, category="not_program_bug", reason=""))
        generator, _, validator = _generator(tmp_path, llm)
        record = _record()
        record.reproduction.testability = _testability(True)

        generator.run(tmp_path, [record])

        assert llm.screened == []
        assert validator.generated_for == ["bug-1"]

    def test_screening_error_is_recorded_as_error_and_retried_later(self, tmp_path):
        llm = _FakeLLM(RuntimeError("claude -p timed out"))
        generator, storage, validator = _generator(tmp_path, llm)

        confirmed, failed, _, excluded = generator.run(tmp_path, [_record()])

        assert (confirmed, failed, excluded) == (0, 1, 0)
        assert validator.generated_for == []
        saved = storage.get("bug-1")
        assert saved.reproduction.testability is None
        assert saved.reproduction.generation.status == GEN_ERROR
        assert "timed out" in saved.reproduction.generation.detail
        assert is_candidate(saved) is True  # error は次回も対象

    def test_screen_only_does_not_generate(self, tmp_path):
        llm = _FakeLLM(TestabilityVerdict(testable=True, category="program_bug", reason=""))
        generator, storage, validator = _generator(tmp_path, llm)

        generator.run(tmp_path, [_record()], screen_only=True)

        assert llm.screened == ["bug-1"]
        assert validator.generated_for == []
        saved = storage.list_all()[0]
        assert saved.reproduction.testability.testable is True
        assert saved.reproduction.generation is None

    def test_screen_only_does_not_run_tests_for_untestable(self, tmp_path):
        llm = _FakeLLM(TestabilityVerdict(testable=False, category="not_program_bug", reason="docs"))
        generator, _, validator = _generator(tmp_path, llm)
        generator.run(tmp_path, [_record(status="skipped")], screen_only=True)
        assert validator.validated_alone == []

    def test_screening_disabled_skips_llm_question(self, tmp_path):
        llm = _FakeLLM(TestabilityVerdict(testable=False, category="not_program_bug", reason=""))
        generator, _, validator = _generator(tmp_path, llm, screening=False)

        generator.run(tmp_path, [_record()])

        assert llm.screened == []
        assert validator.generated_for == ["bug-1"]


class TestExistingTest:
    def test_none_when_diff_has_no_test(self):
        assert extract_existing_test(_DIFF_SOURCE_ONLY, TEST_PATTERNS) is None

    def test_extracts_test_diff_and_files(self):
        e = extract_existing_test(_DIFF_WITH_TEST, TEST_PATTERNS)
        assert e.files == ["tests/test_foo.py"]
        assert "src/foo.py" not in e.diff
        assert "assert True" in e.diff

    def test_attach_sets_once_and_reports_change(self):
        r = _record(diff=_DIFF_WITH_TEST)
        assert attach_existing_test(r, TEST_PATTERNS) is True
        assert attach_existing_test(r, TEST_PATTERNS) is False
        assert _record(diff=_DIFF_SOURCE_ONLY).reproduction.existing_test is None

    def test_round_trips_through_storage(self, tmp_path):
        storage = Storage(tmp_path)
        r = _record(diff=_DIFF_WITH_TEST)
        attach_existing_test(r, TEST_PATTERNS)
        storage.save(r)
        assert storage.get("bug-1").reproduction.existing_test == r.reproduction.existing_test

    def test_generator_backfills_existing_test_and_keeps_valid_status(self, tmp_path):
        generator, storage, validator = _generator(tmp_path, _FakeLLM(RuntimeError("unused")), screening=False)
        validator.confirm = True
        r = _record(diff=_DIFF_WITH_TEST, status=VALID)
        generator.run(tmp_path, [r])
        saved = storage.get("bug-1")
        assert saved.reproduction.existing_test.files == ["tests/test_foo.py"]
        assert saved.reproduction.generated_test is not None
        assert saved.validation.status == VALID


class TestDeferredRoute:
    """bp generate-tests（llm.generate_on_collect: false の後から生成する経路）。"""

    def test_does_not_revalidate_existing_tests(self, tmp_path):
        generator, _, validator = _generator(tmp_path, _FakeLLM(RuntimeError("unused")), screening=False)
        generator.run(tmp_path, [_record(status="skipped")])
        assert validator.existing_diffs == [None]
        assert validator.validated_alone == []

    def test_failure_is_recorded_and_not_retried_by_default(self, tmp_path):
        generator, storage, validator = _generator(tmp_path, _FakeLLM(RuntimeError("unused")), screening=False)
        generator.run(tmp_path, [_record(status=INVALID)])

        saved = storage.get("bug-1")
        assert saved.validation.status == INVALID  # 既存テストの結果はそのまま
        assert saved.reproduction.generation.status == GEN_FAILED
        assert saved.reproduction.generation.route == ROUTE_GENERATE_TESTS
        assert saved.reproduction.generation.detail == "nope"
        assert is_candidate(saved) is False
        assert is_candidate(saved, retry_failed=True) is True

    def test_confirmed_is_recorded_and_upgrades_status(self, tmp_path):
        generator, storage, validator = _generator(tmp_path, _FakeLLM(RuntimeError("unused")), screening=False)
        validator.confirm = True
        generator.run(tmp_path, [_record(status=INVALID)])

        saved = storage.get("bug-1")
        assert saved.validation.status == LLM_VALID
        assert saved.reproduction.generation.status == GEN_CONFIRMED
        assert saved.reproduction.generation.detail == ""


class TestCollectRoute:
    """bp collect 内での生成（process(with_existing=True)）。保存は Collector が行う。"""

    def _process(self, tmp_path, llm, record, screening=False, confirm=False):
        generator, storage, validator = _generator(tmp_path, llm, screening=screening)
        validator.confirm = confirm
        status = generator.process(tmp_path, record, with_existing=True, route=ROUTE_COLLECT)
        return status, storage, validator

    def test_existing_and_generated_validated_together(self, tmp_path):
        record = _record(diff=_DIFF_WITH_TEST, status="")
        status, storage, validator = self._process(tmp_path, _FakeLLM(RuntimeError("unused")), record, confirm=True)

        assert status == GEN_CONFIRMED
        assert validator.existing_diffs == [_DIFF_WITH_TEST]
        assert validator.validated_alone == []
        assert record.validation.status == VALID  # 既存テストで valid → valid のまま
        assert record.reproduction.generation.route == ROUTE_COLLECT
        assert storage.list_all() == []  # process は保存しない

    def test_generation_failure_keeps_existing_validation_and_marks_failed(self, tmp_path):
        record = _record(status="")
        status, _, _ = self._process(tmp_path, _FakeLLM(RuntimeError("unused")), record)

        assert status == GEN_FAILED
        assert record.validation.status == VALID  # 既存テストの結果（_FakeValidator は valid を返す）
        assert record.reproduction.generated_test is None
        assert record.reproduction.generation.status == GEN_FAILED

    def test_missing_existing_result_becomes_error(self, tmp_path):
        record = _record(status="")
        generator, _, validator = _generator(tmp_path, _FakeLLM(RuntimeError("unused")), screening=False)
        validator.existing_result = None
        generator.process(tmp_path, record, with_existing=True, route=ROUTE_COLLECT)
        assert record.validation.status == ERROR

    def test_untestable_validates_existing_tests_only(self, tmp_path):
        llm = _FakeLLM(TestabilityVerdict(testable=False, category="not_program_bug", reason="docs"))
        record = _record(status="")
        status, _, validator = self._process(tmp_path, llm, record, screening=True)

        assert status == GEN_NOT_TESTABLE
        assert validator.generated_for == []
        assert validator.validated_alone == ["bug-1"]
        assert record.validation.status == INVALID
        assert record.reproduction.generation.status == GEN_NOT_TESTABLE

    def test_screening_error_validates_existing_tests_only(self, tmp_path):
        record = _record(status="")
        status, _, validator = self._process(tmp_path, _FakeLLM(RuntimeError("boom")), record, screening=True)

        assert status == GEN_ERROR
        assert validator.validated_alone == ["bug-1"]
        assert record.validation.status == INVALID
        assert record.reproduction.generation.status == GEN_ERROR

    def test_setup_failure_without_attempts_is_error(self, tmp_path):
        record = _record(status="")
        generator, _, validator = _generator(tmp_path, _FakeLLM(RuntimeError("unused")), screening=False)
        validator.attempts = 0
        assert generator.process(tmp_path, record, with_existing=True, route=ROUTE_COLLECT) == GEN_ERROR

    def test_generation_round_trips_through_storage(self, tmp_path):
        record = _record(status="")
        self._process(tmp_path, _FakeLLM(RuntimeError("unused")), record)
        storage = Storage(tmp_path / "rt")
        storage.save(record)
        assert storage.get("bug-1").reproduction.generation == record.reproduction.generation


# ---------------------------------------------------------------------------
# 生成テストの保存形式・旧データ・再検証（doc/generated-test-verification-fix.md）
# ---------------------------------------------------------------------------

class TestGeneratedTestSchema:
    def test_new_fields_round_trip_through_storage(self, tmp_path):
        g = _generated()
        g.files = [GeneratedTestFile(path="tests/test_repro.py", change=FILE_ADDED, content="x", diff="d")]
        g.case_names = ["tests/test_repro.py::test_repro"]
        record = _record(generated_test=g)
        record.validation = ValidationResult(status="timeout", detail="test run timed out after 1s")
        storage = Storage(tmp_path / "dataset")
        storage.save(record)

        [loaded] = storage.list_all()
        assert loaded.reproduction.generated_test.files == g.files
        assert loaded.reproduction.generated_test.case_names == g.case_names
        assert loaded.validation.detail == "test run timed out after 1s"


class TestExportAllFiles:
    def test_writes_every_file_and_patch(self, tmp_path):
        g = _generated("tests/test_repro.py")
        g.files = [
            GeneratedTestFile(path="tests/test_repro.py", change=FILE_ADDED, content="def test_repro(): pass\n", diff="A\n"),
            GeneratedTestFile(path="tests/tests.rs", change=FILE_MODIFIED, content="mod repro;\n", diff="B\n"),
        ]
        [(_, path)] = export_generated_tests([_record(generated_test=g)], tmp_path)

        assert path == tmp_path / "bug-1" / "tests" / "test_repro.py"
        assert (tmp_path / "bug-1" / "tests" / "tests.rs").read_text() == "mod repro;\n"
        assert (tmp_path / "bug-1" / "generated.patch").read_text() == "A\nB\n"
        meta = json.loads((tmp_path / "bug-1" / "meta.json").read_text())
        assert [f["path"] for f in meta["files"]] == ["tests/test_repro.py", "tests/tests.rs"]


def _generation(status: str, prompt_style: str = "single") -> GenerationInfo:
    return GenerationInfo(
        status=status, attempts=1, detail="", provider="claude_code",
        attempted_at=datetime.now(timezone.utc), prompt_style=prompt_style,
    )


class TestRegenerate:
    """bp generate-tests --regenerate: 別の prompt_style で生成したレコードを生成し直す。"""

    def _confirmed(self, style: str = "single", generation: GenerationInfo | None = None) -> BugRecord:
        r = _record(status=LLM_VALID, generated_test=replace(_generated(), prompt_style=style))
        r.reproduction.generation = generation or _generation(GEN_CONFIRMED, style)
        return r

    def test_confirmed_with_other_style_is_candidate(self):
        r = self._confirmed("single")
        assert is_candidate(r) is False
        assert is_candidate(r, regenerate_style="contrast") is True
        assert is_candidate(self._confirmed("contrast"), regenerate_style="contrast") is False

    def test_failed_with_other_style_is_candidate_without_retry_failed(self):
        r = _record(status=INVALID)
        r.reproduction.generation = _generation(GEN_FAILED, "single")
        assert is_candidate(r, regenerate_style="contrast") is True

    def test_failed_with_same_style_needs_retry_failed(self):
        r = _record(status=INVALID)
        r.reproduction.generation = _generation(GEN_FAILED, "contrast")
        assert is_candidate(r, regenerate_style="contrast") is False
        assert is_candidate(r, regenerate_style="contrast", retry_failed=True) is True
        # 元の生成テストを残したまま、この形式で失敗したもの
        kept = self._confirmed("single", generation=_generation(GEN_FAILED, "contrast"))
        assert is_candidate(kept, regenerate_style="contrast") is False
        assert is_candidate(kept, regenerate_style="contrast", retry_failed=True) is True

    def test_error_with_same_style_is_retried(self):
        r = _record(status=INVALID)
        r.reproduction.generation = _generation(GEN_ERROR, "contrast")
        assert is_candidate(r, regenerate_style="contrast") is True
        kept = self._confirmed("single", generation=_generation(GEN_ERROR, "contrast"))
        assert is_candidate(kept, regenerate_style="contrast") is True

    def test_never_generated_or_other_errors_are_not_candidates(self):
        assert is_candidate(_record(status=INVALID), regenerate_style="contrast") is False
        r = _record(status=INVALID)
        r.reproduction.generation = _generation(GEN_ERROR, "single")
        assert is_candidate(r, regenerate_style="contrast") is False

    def _process(self, tmp_path, record, confirm):
        generator, _, validator = _generator(tmp_path, _FakeLLM(RuntimeError("unused")), screening=False)
        generator._llm_config.claude_code.prompt_style = "contrast"
        validator.confirm = confirm
        return generator.process(tmp_path, record, with_existing=False, route=ROUTE_GENERATE_TESTS)

    def test_success_replaces_test_and_discards_measurements(self, tmp_path):
        r = self._confirmed("single")
        r.coverage, r.mutation = "old coverage", "old mutation"  # type: ignore[assignment]
        assert self._process(tmp_path, r, confirm=True) == GEN_CONFIRMED
        assert r.reproduction.generated_test.prompt_style == "contrast"
        assert r.reproduction.generation.prompt_style == "contrast"
        assert r.coverage is None and r.mutation is None

    def test_failure_keeps_old_test_and_measurements(self, tmp_path):
        r = self._confirmed("single")
        old = r.reproduction.generated_test
        r.coverage = "old coverage"  # type: ignore[assignment]
        assert self._process(tmp_path, r, confirm=False) == GEN_FAILED
        assert r.reproduction.generated_test is old
        assert r.reproduction.generation.prompt_style == "contrast"
        assert r.validation.status == LLM_VALID
        assert r.coverage == "old coverage"

    def test_prompt_style_round_trips_and_defaults_to_single(self, tmp_path):
        storage = Storage(tmp_path / "dataset")
        r = self._confirmed("contrast")
        storage.save(r)
        saved = storage.get("bug-1")
        assert saved.reproduction.generated_test.prompt_style == "contrast"
        assert saved.reproduction.generation.prompt_style == "contrast"
        d = json.loads(json.dumps({"status": "failed", "attempted_at": datetime.now(timezone.utc).isoformat()}))
        assert GenerationInfo.from_dict(d).prompt_style == "single"


class TestLLMUnavailable:
    def test_run_stops_without_saving_the_record_in_progress(self, tmp_path):
        generator, storage, validator = _generator(tmp_path, _FakeLLM(RuntimeError("unused")), screening=False)

        def unavailable(**kwargs):
            raise LLMUnavailableError("claude -p could not authenticate")
        validator.validate_with_generated_test = unavailable  # type: ignore[method-assign]
        first, second = _record(status=INVALID), _record(status=INVALID)
        second.id = "bug-2"
        with pytest.raises(LLMUnavailableError):
            generator.run(tmp_path, [first, second])
        assert storage.get("bug-1") is None and storage.get("bug-2") is None

    def test_screening_does_not_record_an_error(self, tmp_path):
        generator, storage, _ = _generator(tmp_path, _FakeLLM(LLMUnavailableError("no login")))
        record = _record(status=INVALID)
        with pytest.raises(LLMUnavailableError):
            generator.run(tmp_path, [record])
        assert storage.get("bug-1") is None
        assert record.reproduction.generation is None
