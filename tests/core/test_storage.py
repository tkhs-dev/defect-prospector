from __future__ import annotations

from datetime import datetime, timezone

import pytest

from bug_prospector.core.models.environment import EnvironmentInfo
from bug_prospector.core.models.issue import IssueInfo, UserInfo
from bug_prospector.core.models.record import (
    BugRecord,
    FixInfo,
    GeneratedTestInfo,
    GenerationInfo,
    LLM_VALID,
    MetaInfo,
    RepoInfo,
    ReproInfo,
    TestReviewInfo,
    ValidationResult,
)
from bug_prospector.core.storage import Storage


def _record(bug_id: str, tracker_url: str = "https://github.com/example/repo") -> BugRecord:
    now = datetime.now(timezone.utc)
    return BugRecord(
        id=bug_id,
        source=IssueInfo(
            tracker_type="github",
            tracker_url=tracker_url,
            issue_id="1",
            issue_url=f"{tracker_url}/issues/1",
            title="title",
            body="body",
            labels=["bug"],
            reporter=UserInfo(login="someone"),
            created_at=now,
        ),
        repository=RepoInfo(vcs_type="git", url=tracker_url, buggy_commit="a", fix_commit="b"),
        reproduction=ReproInfo(environment=EnvironmentInfo(language="rust")),
        fix=FixInfo(commit="b", message="fix", author_name="someone", committed_at=now, diff=""),
        metadata=MetaInfo(collected_at=now),
    )


@pytest.fixture
def storage(tmp_path) -> Storage:
    return Storage(tmp_path / "dataset")


class TestStorage:
    def test_save_and_exists(self, storage):
        storage.save(_record("bug-1"))
        assert storage.exists("bug-1") is True
        assert storage.exists("bug-2") is False

    def test_delete_removes_record(self, storage):
        storage.save(_record("bug-1"))
        storage.save(_record("bug-2"))

        storage.delete("bug-1")

        assert storage.exists("bug-1") is False
        assert storage.exists("bug-2") is True
        assert storage.count() == 1

    def test_delete_nonexistent_is_noop(self, storage):
        storage.save(_record("bug-1"))
        storage.delete("does-not-exist")
        assert storage.count() == 1

    def test_list_all_after_delete(self, storage):
        storage.save(_record("bug-1"))
        storage.save(_record("bug-2"))
        storage.delete("bug-1")

        remaining = {r.id for r in storage.list_all()}
        assert remaining == {"bug-2"}

    def test_generated_test_round_trips(self, storage):
        now = datetime.now(timezone.utc)
        record = _record("bug-1")
        record.reproduction.generated_test = GeneratedTestInfo(
            file_path="tests/test_generated_bug_1.py",
            function_name="test_reproduces_bug",
            source_code="def test_reproduces_bug():\n    assert foo('') is not None\n",
            framework="python",
            provider="claude_code",
            model="claude-opus-5",
            attempts=2,
            confirmed=True,
            generated_at=now,
        )
        record.validation = ValidationResult(status=LLM_VALID)
        storage.save(record)

        loaded = storage.get("bug-1")

        assert loaded.validation.status == LLM_VALID
        assert loaded.validation.is_confirmed_bug is True
        gen = loaded.reproduction.generated_test
        assert gen.file_path == "tests/test_generated_bug_1.py"
        assert gen.provider == "claude_code"
        assert gen.confirmed is True
        assert gen.attempts == 2
        assert gen.generated_at == now

    def test_review_results_round_trip(self, storage):
        now = datetime.now(timezone.utc)
        record = _record("bug-1")
        accepted = TestReviewInfo(acceptable=True, problems=[], explanation="ok", provider="claude_code",
                                  model="m", reviewed_at=now)
        rejected = TestReviewInfo(acceptable=False, problems=["weak_assertion"], explanation="bare should_panic",
                                  provider="claude_code", model="m", reviewed_at=now)
        record.reproduction.generated_test = GeneratedTestInfo(
            file_path="tests/t.py", function_name="test_x", source_code="", framework="python",
            provider="claude_code", model="m", attempts=2, confirmed=True, generated_at=now, review=accepted,
        )
        record.reproduction.generation = GenerationInfo(
            status="confirmed", attempts=2, detail="", provider="claude_code", attempted_at=now,
            rejected_reviews=[rejected],
        )
        storage.save(record)

        loaded = storage.get("bug-1")
        assert loaded.reproduction.generated_test.review == accepted
        assert loaded.reproduction.generation.rejected_reviews == [rejected]

    def test_record_without_generated_test_round_trips_as_none(self, storage):
        storage.save(_record("bug-1"))
        loaded = storage.get("bug-1")
        assert loaded.reproduction.generated_test is None
