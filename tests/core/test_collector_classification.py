from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from bug_prospector.adapters.llm.base import BugVerdict, LLMAdapter, LLMUnavailableError, TestGenerationTask
from bug_prospector.config import LanguageConfig, LLMConfig, ProjectConfig, ValidationConfig
from bug_prospector.core.collector import Collector, generates_on_collect
from bug_prospector.core.models.issue import IssueInfo, UserInfo
from bug_prospector.core.models.record import GEN_FAILED, NOT_BUG, GenerationInfo, PRInfo, ValidationResult
from bug_prospector.core.storage import Storage

_DIFF = """diff --git a/src/lib.rs b/src/lib.rs
--- a/src/lib.rs
+++ b/src/lib.rs
@@ -1 +1 @@
-fn f() -> u8 { 1 }
+fn f() -> u8 { 2 }
diff --git a/tests/t.rs b/tests/t.rs
--- a/tests/t.rs
+++ b/tests/t.rs
@@ -1 +1,2 @@
 #[test] fn t() {}
+#[test] fn u() {}
"""


class _FakeLLM(LLMAdapter):
    provider = "fake"

    def __init__(self, verdict: BugVerdict | BaseException) -> None:
        self._verdict = verdict
        self.tasks: list[TestGenerationTask] = []

    def generate_test(self, worktree: Path, task: TestGenerationTask, feedback: str | None = None) -> str:
        raise AssertionError("not used")

    def classify_bug(self, task: TestGenerationTask) -> BugVerdict:
        self.tasks.append(task)
        if isinstance(self._verdict, BaseException):
            raise self._verdict
        return self._verdict


class _FakeVCS:
    def find_buggy_commit(self, repo, fix_sha):
        return "buggy"

    def get_diff(self, repo, buggy, fix):
        return SimpleNamespace(unified_diff=_DIFF, changed_files=["src/lib.rs", "tests/t.rs"], lines_added=2, lines_deleted=1)

    def get_commit_info(self, repo, sha):
        return SimpleNamespace(message="Fix f\n\nlonger body", author_name="a", committed_at=datetime.now(timezone.utc))

    def detect_language(self, repo, ref=None):
        return "rust"


class _FakeTracker:
    def __init__(self, pr: PRInfo) -> None:
        self._pr = pr

    def get_linked_pr(self, issue_number, slug, accept_mentioned=False):
        return self._pr

    def get_pull_details(self, slug, number):
        return {"base_ref": "main", "merge_commit_sha": self._pr.merge_commit, "head_sha": "head",
                "commit_subjects": ["Fix f"]}


@pytest.fixture(autouse=True)
def _no_git_range_resolution(monkeypatch):
    """修正範囲の決定（クローンを使う）はここでは対象外なので、マージコミットとその親を返す。"""
    from bug_prospector.core import collector as collector_module
    from bug_prospector.core.sources import FixRange
    monkeypatch.setattr(collector_module, "resolve_fix_commit", lambda repo, merge, head, ref: (merge, "merge_commit"))
    monkeypatch.setattr(collector_module, "resolve_pr_fix_range",
                        lambda repo, sha, subjects: FixRange("buggy", sha, "squash"))


class _FakeValidator:
    def __init__(self) -> None:
        self.calls = 0

    def validate(self, **kwargs):
        self.calls += 1
        return ValidationResult(status="valid")

    def apply_environment(self, environment) -> None:
        pass


def _issue() -> IssueInfo:
    return IssueInfo(
        tracker_type="github", tracker_url="https://github.com/o/r",
        issue_id="7", issue_url="https://github.com/o/r/issues/7",
        title="f returns 1", body="should be 2", labels=[],
        reporter=UserInfo(login="u"), created_at=datetime.now(timezone.utc),
    )


def _project(classify: bool = True) -> ProjectConfig:
    return ProjectConfig(
        project_id="o-r", repo_url="https://github.com/o/r", tracker_url="https://github.com/o/r",
        language=LanguageConfig(type="rust", test_patterns=["tests/**"], test_command="cargo test"),
        llm=LLMConfig(classify_bugs=classify),
    )


class _FakeGenerator:
    """TestGenerator.process の代わり。既存テスト込みで検証した体で record に結果を書く。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, bool, str]] = []

    def process(self, repo_path, record, with_existing, route, screen_only=False):
        self.calls.append((record.id, with_existing, route))
        record.validation = ValidationResult(status="invalid")
        record.reproduction.generation = GenerationInfo(
            status=GEN_FAILED, attempts=3, detail="x", provider="fake",
            attempted_at=datetime.now(timezone.utc), route=route,
        )
        return GEN_FAILED


def _build(tmp_path, llm: _FakeLLM | None, pr: PRInfo | None = None, generator: _FakeGenerator | None = None):
    pr = pr or PRInfo(pr_number=3, pr_url="u", title="Fix f returning 1", merge_commit="fix")
    validator = _FakeValidator()
    collector = Collector(Storage(tmp_path), tmp_path)
    record = collector._build_record(
        bug_id="github-o-r-7", issue=_issue(), project=_project(), slug="o/r",
        local_repo=tmp_path, tracker=_FakeTracker(pr), vcs=_FakeVCS(),  # type: ignore[arg-type]
        validator=validator, dry_run=False, classifier=llm,  # type: ignore[arg-type]
        generator=generator,  # type: ignore[arg-type]
    )
    return record, validator


class TestCollectorTestGeneration:
    def test_generation_runs_in_the_collect_flow_with_existing_tests(self, tmp_path):
        generator = _FakeGenerator()
        record, validator = _build(tmp_path, None, generator=generator)

        assert generator.calls == [("github-o-r-7", True, "collect")]
        assert validator.calls == 0  # 既存テストの検証は生成と同じ流れで行う
        assert record.validation.status == "invalid"
        assert record.reproduction.generation.status == GEN_FAILED
        assert record.reproduction.existing_test.files == ["tests/t.rs"]

    def test_non_bug_is_not_generated(self, tmp_path):
        generator = _FakeGenerator()
        llm = _FakeLLM(BugVerdict(is_bug=False, category="question", reason=""))
        record, validator = _build(tmp_path, llm, generator=generator)

        assert generator.calls == []
        assert validator.calls == 0
        assert record.validation.status == NOT_BUG
        assert record.reproduction.generation is None


class TestGeneratesOnCollect:
    @pytest.mark.parametrize(
        "llm_enabled, on_collect, validation, expected",
        [
            (True, True, True, True),
            (True, False, True, False),   # 後から bp generate-tests で生成する経路
            (False, True, True, False),
            (True, True, False, False),   # テスト実行が無いと生成テストを確認できない
        ],
    )
    def test_flags(self, llm_enabled, on_collect, validation, expected):
        project = _project(classify=False)
        project.llm = LLMConfig(enabled=llm_enabled, generate_on_collect=on_collect)
        project.validation = ValidationConfig(enabled=validation)
        assert generates_on_collect(project) is expected

    def test_default_is_on_collect(self):
        assert LLMConfig().generate_on_collect is True


class TestCollectorBugClassification:
    def test_non_bug_skips_validation_and_is_marked_not_bug(self, tmp_path):
        llm = _FakeLLM(BugVerdict(is_bug=False, category="feature_request", reason="asks for X", model="m"))
        record, validator = _build(tmp_path, llm)

        assert validator.calls == 0
        assert record.validation.status == NOT_BUG
        assert record.bug_classification.is_bug is False
        assert record.bug_classification.category == "feature_request"
        assert record.bug_classification.provider == "fake"

    def test_bug_is_validated_as_usual(self, tmp_path):
        llm = _FakeLLM(BugVerdict(is_bug=True, category="bug", reason="wrong value"))
        record, validator = _build(tmp_path, llm)

        assert validator.calls == 1
        assert record.validation.status == "valid"
        assert record.bug_classification.is_bug is True

    def test_task_has_source_only_diff_and_pr_title(self, tmp_path):
        llm = _FakeLLM(BugVerdict(is_bug=True, category="bug", reason=""))
        _build(tmp_path, llm)

        [task] = llm.tasks
        assert "src/lib.rs" in task.source_diff
        assert "tests/t.rs" not in task.source_diff
        assert task.fix_title == "Fix f returning 1"
        assert task.issue_title == "f returns 1"

    def test_commit_closed_issue_uses_commit_subject_as_fix_title(self, tmp_path):
        llm = _FakeLLM(BugVerdict(is_bug=True, category="bug", reason=""))
        pr = PRInfo(pr_number=0, pr_url="", title="(closed by commit)", merge_commit="fix")
        _build(tmp_path, llm, pr)

        assert llm.tasks[0].fix_title == "Fix f"

    def test_classification_error_raises_so_record_is_not_saved(self, tmp_path):
        llm = _FakeLLM(RuntimeError("claude -p timed out"))
        with pytest.raises(RuntimeError, match="bug classification failed"):
            _build(tmp_path, llm)

    def test_llm_unavailable_is_not_wrapped_so_the_run_stops(self, tmp_path):
        llm = _FakeLLM(LLMUnavailableError("claude -p could not authenticate"))
        with pytest.raises(LLMUnavailableError):
            _build(tmp_path, llm)
        assert Storage(tmp_path).count() == 0

    def test_without_classifier_record_has_no_classification(self, tmp_path):
        record, validator = _build(tmp_path, None)

        assert validator.calls == 1
        assert record.bug_classification is None

    def test_classification_round_trips_through_storage(self, tmp_path):
        llm = _FakeLLM(BugVerdict(is_bug=False, category="question", reason="usage question"))
        record, _ = _build(tmp_path, llm)
        storage = Storage(tmp_path / "ds")
        storage.save(record)

        [loaded] = storage.list_all()
        assert loaded.bug_classification == record.bug_classification
        assert loaded.validation.status == NOT_BUG
