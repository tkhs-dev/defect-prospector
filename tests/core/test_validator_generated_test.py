from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import git
import pytest

from bug_prospector.adapters.llm.base import LLMAdapter, TestGenerationTask
from bug_prospector.config import DependencyPinningConfig, LanguageConfig, ValidationConfig
from bug_prospector.core.models.record import TestCaseResult, TestRunResult
from bug_prospector.core.patch import split_diff
from bug_prospector.core.validator import (
    Validator,
    _baseline_broken,
    _combined_existing_validation,
    _extract_test_names,
    _generated_test_outcome,
    _new_test_files,
)

TEST_PATTERNS = ["tests/**", "test_*.py", "*_test.py"]


class TestExtractTestNames:
    def test_python(self):
        src = "def test_reproduces_bug():\n    assert foo() == 2\n"
        assert _extract_test_names(src, "python") == ["test_reproduces_bug"]

    def test_rust(self):
        src = '#[test]\nfn reproduces_bug() {\n    assert_eq!(foo(), 2);\n}\n'
        assert _extract_test_names(src, "rust") == ["reproduces_bug"]

    def test_java(self):
        src = "@Test\npublic void reproducesBug() {\n    assertEquals(2, foo());\n}\n"
        assert _extract_test_names(src, "java") == ["reproducesBug"]

    def test_unknown_language_returns_empty(self):
        assert _extract_test_names("def test_x(): pass", "cobol") == []

    def test_no_match_returns_empty(self):
        assert _extract_test_names("x = 1\n", "python") == []


class TestGeneratedTestOutcome:
    def test_case_level_match_passed(self):
        result = TestRunResult(
            passed=False, exit_code=1,
            test_cases=[
                TestCaseResult(name="tests/test_gen.py::test_reproduces_bug", passed=True),
                TestCaseResult(name="tests/test_other.py::test_unrelated", passed=False),
            ],
        )
        assert _generated_test_outcome(result, ["test_reproduces_bug"], want_passed=True) is True

    def test_case_level_match_failed_when_expecting_pass(self):
        result = TestRunResult(
            passed=False, exit_code=1,
            test_cases=[TestCaseResult(name="tests/test_gen.py::test_reproduces_bug", passed=False)],
        )
        assert _generated_test_outcome(result, ["test_reproduces_bug"], want_passed=True) is False

    def test_fallback_to_overall_when_no_case_match(self):
        result = TestRunResult(passed=True, exit_code=0, test_cases=[])
        assert _generated_test_outcome(result, ["test_reproduces_bug"], want_passed=True) is True
        assert _generated_test_outcome(result, [], want_passed=True) is True

    def test_fallback_when_candidate_name_not_found_among_cases(self):
        result = TestRunResult(
            passed=False, exit_code=1,
            test_cases=[TestCaseResult(name="tests/test_other.py::test_unrelated", passed=True)],
        )
        # 生成テスト名がケース一覧に見当たらない → 全体結果にフォールバック
        assert _generated_test_outcome(result, ["test_reproduces_bug"], want_passed=True) is False


class TestNewTestFiles:
    @pytest.fixture
    def repo(self, tmp_path):
        r = git.Repo.init(tmp_path)
        with r.config_writer() as cw:
            cw.set_value("user", "name", "test")
            cw.set_value("user", "email", "test@example.com")
        (tmp_path / "README.md").write_text("hello\n", encoding="utf-8")
        r.index.add(["README.md"])
        r.index.commit("initial")
        return tmp_path

    def test_detects_new_untracked_test_file(self, repo):
        (repo / "tests").mkdir()
        (repo / "tests" / "test_new.py").write_text("def test_x(): pass\n", encoding="utf-8")

        files = _new_test_files(repo, TEST_PATTERNS)

        assert files == {"tests/test_new.py": "def test_x(): pass\n"}

    def test_ignores_non_test_files(self, repo):
        (repo / "src").mkdir()
        (repo / "src" / "main.py").write_text("x = 1\n", encoding="utf-8")

        assert _new_test_files(repo, TEST_PATTERNS) == {}

    def test_empty_when_nothing_changed(self, repo):
        assert _new_test_files(repo, TEST_PATTERNS) == {}


# ---------------------------------------------------------------------------
# 既存テストの同時検証
# ---------------------------------------------------------------------------

def _run(cases: dict[str, bool]) -> TestRunResult:
    return TestRunResult(
        passed=all(cases.values()), exit_code=0 if all(cases.values()) else 1,
        test_cases=[TestCaseResult(name=n, passed=p) for n, p in cases.items()],
    )


_GEN = "tests/test_gen.py::test_repro"
_EXISTING = "tests/test_foo.py::test_foo"
_OTHER = "tests/test_bar.py::test_bar"


class TestCombinedExistingValidation:
    def test_valid_when_existing_test_flips_excluding_generated(self):
        fix = _run({_GEN: True, _EXISTING: True, _OTHER: True})
        buggy = _run({_GEN: False, _EXISTING: False, _OTHER: True})
        v = _combined_existing_validation(fix, buggy, ["test_repro"])
        assert v.status == "valid"
        assert [tc.name for tc in v.fix_result.test_cases] == [_EXISTING, _OTHER]

    def test_invalid_when_only_generated_test_flips(self):
        # 生成テストだけが FAIL→PASS → 既存テストは修正に反応していない
        fix = _run({_GEN: True, _OTHER: True})
        buggy = _run({_GEN: False, _OTHER: True})
        v = _combined_existing_validation(fix, buggy, ["test_repro"])
        assert v.status == "invalid"
        assert v.buggy_result.passed is True

    def test_invalid_when_suite_has_only_generated_test(self):
        v = _combined_existing_validation(_run({_GEN: True}), _run({_GEN: False}), ["test_repro"])
        assert v.status == "invalid"

    def test_none_when_generated_test_not_found_in_cases(self):
        fix = TestRunResult(passed=True, exit_code=0)
        assert _combined_existing_validation(fix, _run({_OTHER: True}), ["test_repro"]) is None

    def test_buggy_without_cases_falls_back_to_overall(self):
        # 逆パッチでビルドが壊れた等。validate() 単独でも全体結果で valid になるケース
        fix = _run({_GEN: True, _EXISTING: True})
        buggy = TestRunResult(passed=False, exit_code=101)
        assert _combined_existing_validation(fix, buggy, ["test_repro"]).status == "valid"


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def py_repo(tmp_path):
    """buggy → fix（ソース修正＋既存テスト追加）の2コミットを持つ Python リポジトリ。"""
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "user.email", "t@example.com")
    (repo / "conftest.py").write_text("import sys, os\nsys.path.insert(0, os.path.join(os.path.dirname(__file__), 'src'))\n")
    (repo / "src" / "foo.py").write_text("def foo():\n    return 1\n")
    (repo / "tests" / "test_bar.py").write_text("def test_bar():\n    assert True\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "buggy")
    (repo / "src" / "foo.py").write_text("def foo():\n    return 2\n")
    (repo / "tests" / "test_foo.py").write_text("from foo import foo\n\ndef test_foo():\n    assert foo() == 2\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "fix")
    diff = subprocess.run(
        ["git", "diff", "HEAD~1", "HEAD"], cwd=repo, capture_output=True, text=True, check=True,
    ).stdout
    return repo, diff


class _WritingLLM(LLMAdapter):
    provider = "fake"

    def __init__(self, source: str) -> None:
        self._source = source
        self.calls = 0

    def generate_test(self, worktree, task, feedback=None) -> str:
        self.calls += 1
        (worktree / "tests" / "test_gen.py").write_text(self._source)
        return "m"

    def assess_testability(self, task):
        raise NotImplementedError


def _validator(tmp_path) -> Validator:
    lang = LanguageConfig(
        type="python", test_patterns=TEST_PATTERNS,
        test_command=f'"{sys.executable}" -B -m pytest -v -p no:cacheprovider',
    )
    return Validator(lang, ValidationConfig(enabled=True), worktree_path=tmp_path / "wt")


def _task() -> TestGenerationTask:
    return TestGenerationTask(
        issue_title="t", issue_body="b", source_diff="", test_patterns=TEST_PATTERNS,
        language="python", test_command="", bug_id="bug-1",
    )


class TestValidateWithExistingTests:
    def _call(self, tmp_path, py_repo, llm, max_attempts=1):
        repo, diff = py_repo
        source_diff, _ = split_diff(diff, TEST_PATTERNS)
        v = _validator(tmp_path)
        try:
            return v.validate_with_generated_test(
                repo_path=repo, fix_ref="HEAD", source_diff=source_diff, llm=llm, task=_task(),
                bug_id="bug-1", max_attempts=max_attempts, existing_diff=diff,
            )
        finally:
            v.close()

    def test_both_validated_from_the_same_runs(self, tmp_path, py_repo, monkeypatch):
        llm = _WritingLLM("from foo import foo\n\ndef test_repro():\n    assert foo() != 1\n")
        runs = []
        orig = Validator._run_tests
        monkeypatch.setattr(Validator, "_run_tests", lambda self, *a, **k: runs.append(1) or orig(self, *a, **k))

        result = self._call(tmp_path, py_repo, llm)

        assert result.confirmed is True
        assert result.existing_validation.status == "valid"
        names = [tc.name for tc in result.existing_validation.fix_result.test_cases]
        assert not any("test_repro" in n for n in names)
        # baseline / fix / buggy の3回だけ（既存テスト用の追加実行なし）
        assert len(runs) == 3

    def test_falls_back_to_separate_validation_when_generation_never_passes(self, tmp_path, py_repo):
        llm = _WritingLLM("def test_repro():\n    assert False\n")

        result = self._call(tmp_path, py_repo, llm, max_attempts=2)

        assert result.confirmed is False
        assert llm.calls == 2
        assert result.existing_validation.status == "valid"


# ---------------------------------------------------------------------------
# コミット切り替え時の成果物クリーンアップ
# ---------------------------------------------------------------------------

@pytest.fixture
def rust_repo(tmp_path):
    """Cargo.lock を gitignore した、2コミットを持つリポジトリ。"""
    repo = tmp_path / "rust-repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "user.email", "t@example.com")
    (repo / ".gitignore").write_text("/Cargo.lock\n")
    (repo / "Cargo.toml").write_text("[package]\nname = \"x\"\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "first")
    (repo / "Cargo.toml").write_text("[package]\nname = \"x\"\nversion = \"0.2.0\"\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "second")
    return repo


def _sha(repo: Path, rev: str) -> str:
    """worktree ごとに解決が変わる HEAD ではなく、実際の呼び出しと同じ具体的なSHAを使う。"""
    return subprocess.run(
        ["git", "rev-parse", rev], cwd=repo, capture_output=True, text=True, check=True,
    ).stdout.strip()


def _rust_validator(worktree: Path) -> Validator:
    return Validator(
        LanguageConfig(type="rust", test_patterns=["tests/**"], test_command="true"),
        ValidationConfig(enabled=True, strategy="reverse_patch_source"),
        worktree_path=worktree,
    )


class TestStalePathCleanup:
    def test_removes_ignored_lockfile_when_switching_commits(self, tmp_path, rust_repo):
        first, second = _sha(rust_repo, "HEAD~1"), _sha(rust_repo, "HEAD")
        v = _rust_validator(tmp_path / "wt")
        repo = git.Repo(rust_repo)
        try:
            worktree, _ = v._acquire_worktree(repo, first)
            # 前のコミットのセットアップが Cargo.lock を残した状態を作る
            (worktree / "Cargo.lock").write_text("# stale\n")

            v._acquire_worktree(repo, second)

            assert not (worktree / "Cargo.lock").exists()
        finally:
            v.close()

    def test_keeps_lockfile_on_same_commit_reset(self, tmp_path, rust_repo):
        # 生成テストの試行ループ中の reset では消さない（依存解決をやり直させない）
        head = _sha(rust_repo, "HEAD")
        v = _rust_validator(tmp_path / "wt")
        repo = git.Repo(rust_repo)
        try:
            worktree, _ = v._acquire_worktree(repo, head)
            (worktree / "Cargo.lock").write_text("# fresh\n")

            v._reset_worktree(worktree, head)

            assert (worktree / "Cargo.lock").read_text() == "# fresh\n"
        finally:
            v.close()

    def test_keeps_tracked_lockfile(self, tmp_path, rust_repo):
        # Cargo.lock をコミットしているリポジトリ（バイナリcrate等）では reset が正しい内容に
        # 戻すので消してはいけない
        _git(rust_repo, "rm", "-q", "--cached", ".gitignore")
        (rust_repo / ".gitignore").unlink()
        (rust_repo / "Cargo.lock").write_text("# tracked\n")
        _git(rust_repo, "add", "-A")
        _git(rust_repo, "commit", "-qm", "track lockfile")
        before, tracked = _sha(rust_repo, "HEAD~1"), _sha(rust_repo, "HEAD")

        v = _rust_validator(tmp_path / "wt")
        repo = git.Repo(rust_repo)
        try:
            worktree, _ = v._acquire_worktree(repo, before)
            v._acquire_worktree(repo, tracked)

            assert (worktree / "Cargo.lock").read_text() == "# tracked\n"
        finally:
            v.close()

    def test_no_cleanup_for_languages_without_stale_paths(self, tmp_path, rust_repo):
        first, second = _sha(rust_repo, "HEAD~1"), _sha(rust_repo, "HEAD")
        v = Validator(
            LanguageConfig(type="python", test_patterns=TEST_PATTERNS, test_command="true"),
            ValidationConfig(enabled=True, strategy="reverse_patch_source"),
            worktree_path=tmp_path / "wt",
        )
        repo = git.Repo(rust_repo)
        try:
            worktree, _ = v._acquire_worktree(repo, first)
            (worktree / "Cargo.lock").write_text("# stale\n")

            v._acquire_worktree(repo, second)

            assert (worktree / "Cargo.lock").exists()
        finally:
            v.close()


# ---------------------------------------------------------------------------
# ベースライン検査（fix状態でテストが1件も走らない）
# ---------------------------------------------------------------------------

class TestBaselineBroken:
    def test_detects_when_nothing_ran(self):
        # ビルドが壊れて1件も実行されなかった
        assert _baseline_broken(TestRunResult(passed=False, exit_code=101, test_cases=[])) is True

    def test_not_broken_when_tests_ran_and_failed(self):
        # テストは走ったが落ちた（修正と無関係な既存失敗）→ ベースライン崩壊ではない
        r = TestRunResult(
            passed=False, exit_code=1,
            test_cases=[TestCaseResult(name="t::a", passed=True), TestCaseResult(name="t::b", passed=False)],
        )
        assert _baseline_broken(r) is False

    def test_not_broken_when_suite_passes(self):
        assert _baseline_broken(TestRunResult(passed=True, exit_code=0, test_cases=[])) is False


@pytest.fixture
def unbuildable_repo(tmp_path):
    """fix コミットの時点でテストスイートが収集エラーになるリポジトリ。"""
    repo = tmp_path / "broken"
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "user.email", "t@example.com")
    (repo / "src" / "foo.py").write_text("def foo():\n    return 1\n")
    (repo / "tests" / "test_bar.py").write_text("def test_bar():\n    assert True\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "buggy")
    (repo / "src" / "foo.py").write_text("def foo():\n    return 2\n")
    # 収集時に必ず落ちるテストファイル（環境が壊れている状況の再現）
    (repo / "tests" / "test_broken.py").write_text("import module_that_does_not_exist\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "fix")
    diff = subprocess.run(
        ["git", "diff", "HEAD~1", "HEAD"], cwd=repo, capture_output=True, text=True, check=True,
    ).stdout
    return repo, diff


class TestBaselineBrokenValidation:
    def test_existing_tests_recorded_as_baseline_broken(self, tmp_path, unbuildable_repo):
        repo, diff = unbuildable_repo
        v = _validator(tmp_path)
        try:
            result = v.validate(repo_path=repo, fix_ref="HEAD", unified_diff=diff, bug_id="bug-1")
        finally:
            v.close()
        # 「テストが差分に反応しない(invalid)」ではなく、計測不能として区別される
        assert result.status == "baseline_broken"
        assert result.buggy_result is None  # 逆パッチまで進まない

    def test_generation_skipped_without_calling_the_llm(self, tmp_path, unbuildable_repo):
        repo, diff = unbuildable_repo
        source_diff, _ = split_diff(diff, TEST_PATTERNS)
        llm = _WritingLLM("def test_repro():\n    assert True\n")
        v = _validator(tmp_path)
        try:
            result = v.validate_with_generated_test(
                repo_path=repo, fix_ref="HEAD", source_diff=source_diff, llm=llm, task=_task(),
                bug_id="bug-1", max_attempts=3, existing_diff=diff,
            )
        finally:
            v.close()
        assert result.confirmed is False
        assert result.attempts == 0
        assert llm.calls == 0  # 無駄なLLM呼び出しをしない
        assert result.existing_validation.status == "baseline_broken"


# ---------------------------------------------------------------------------
# 依存の時代ピン留め（validation.dependency_pinning）
# ---------------------------------------------------------------------------

def _pinning_validator(tmp_path, pinning: DependencyPinningConfig, lang_type="rust") -> Validator:
    return Validator(
        LanguageConfig(type=lang_type, test_patterns=["tests/**"], test_command="true",
                       setup_commands=["true"]),
        ValidationConfig(enabled=True, dependency_pinning=pinning),
        worktree_path=tmp_path / "wt",
    )


class TestDependencyPinning:
    def test_disabled_by_default(self, tmp_path):
        marker = tmp_path / "ran"
        v = _pinning_validator(tmp_path, DependencyPinningConfig(
            commands=[f"touch {marker}"],  # enabled=False なので実行されない
        ))
        tmp_path.joinpath("cwd").mkdir()
        assert v._run_setup(tmp_path / "cwd") == (True, "")
        assert not marker.exists()

    def test_runs_configured_command_before_setup(self, tmp_path):
        order = tmp_path / "order"
        v = Validator(
            LanguageConfig(type="rust", test_patterns=["tests/**"], test_command="true",
                           setup_commands=[f"echo setup >> {order}"]),
            ValidationConfig(enabled=True, dependency_pinning=DependencyPinningConfig(
                enabled=True, commands=[f"echo pin >> {order}"],
            )),
            worktree_path=tmp_path / "wt",
        )
        tmp_path.joinpath("cwd").mkdir()
        assert v._run_setup(tmp_path / "cwd") == (True, "")
        assert order.read_text().split() == ["pin", "setup"]

    def test_uses_language_default_when_no_command_given(self, tmp_path, monkeypatch):
        ran = []
        monkeypatch.setattr(
            "bug_prospector.core.validator.subprocess.run",
            lambda cmd, **kw: ran.append(cmd) or SimpleNamespace(returncode=0, stdout="", stderr=""),
        )
        v = _pinning_validator(tmp_path, DependencyPinningConfig(enabled=True))
        v._run_setup(tmp_path)
        assert ran[0] == "cargo -Z direct-minimal-versions update"

    def test_failure_does_not_fail_setup(self, tmp_path):
        # nightly 未導入等でピン留めが失敗しても、通常の依存解決で検証を続ける
        v = _pinning_validator(tmp_path, DependencyPinningConfig(
            enabled=True, commands=["exit 3"],
        ))
        tmp_path.joinpath("cwd").mkdir()
        assert v._run_setup(tmp_path / "cwd") == (True, "")

    def test_warns_when_language_has_no_default(self, tmp_path, caplog):
        v = _pinning_validator(tmp_path, DependencyPinningConfig(enabled=True), lang_type="python")
        tmp_path.joinpath("cwd").mkdir()
        with caplog.at_level("WARNING"):
            assert v._run_setup(tmp_path / "cwd") == (True, "")
        assert "no command is available" in caplog.text
