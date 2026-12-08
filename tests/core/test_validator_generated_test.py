from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import git
import pytest

from bug_prospector.adapters.llm.base import LLMAdapter, TestGenerationTask, TestReviewVerdict
from bug_prospector.config import DependencyPinningConfig, LanguageConfig, ValidationConfig
from bug_prospector.core.models.record import TestCaseResult, TestRunResult
from bug_prospector.core.patch import split_diff
from bug_prospector.core.validator import (
    REASON_CASE_NOT_FOUND,
    REASON_LINT,
    REASON_REVIEW,
    _failure_excerpt,
    REASON_NOT_BUILT,
    Validator,
    _baseline_broken,
    _combined_existing_validation,
    _new_test_files,
    _primary_file,
)
from bug_prospector.core.models.record import (
    FILE_ADDED,
    FILE_MODIFIED,
    GeneratedTestFile,
)

TEST_PATTERNS = ["tests/**", "test_*.py", "*_test.py"]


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
        v = _combined_existing_validation(fix, buggy, {_GEN})
        assert v.status == "valid"
        assert [tc.name for tc in v.fix_result.test_cases] == [_EXISTING, _OTHER]

    def test_invalid_when_only_generated_test_flips(self):
        # 生成テストだけが FAIL→PASS → 既存テストは修正に反応していない
        fix = _run({_GEN: True, _OTHER: True})
        buggy = _run({_GEN: False, _OTHER: True})
        v = _combined_existing_validation(fix, buggy, {_GEN})
        assert v.status == "invalid"
        assert v.buggy_result.passed is True

    def test_invalid_when_suite_has_only_generated_test(self):
        v = _combined_existing_validation(_run({_GEN: True}), _run({_GEN: False}), {_GEN})
        assert v.status == "invalid"

    def test_none_when_generated_test_not_found_in_cases(self):
        fix = TestRunResult(passed=True, exit_code=0)
        assert _combined_existing_validation(fix, _run({_OTHER: True}), {_GEN}) is None

    def test_none_without_generated_cases(self):
        assert _combined_existing_validation(_run({_OTHER: True}), _run({_OTHER: True}), set()) is None

    def test_buggy_without_cases_falls_back_to_overall(self):
        # 逆パッチでビルドが壊れた等。validate() 単独でも全体結果で valid になるケース
        fix = _run({_GEN: True, _EXISTING: True})
        buggy = TestRunResult(passed=False, exit_code=101)
        assert _combined_existing_validation(fix, buggy, {_GEN}).status == "valid"

    def test_exact_match_only(self):
        # 旧実装は部分一致だったため、生成ケース名を含む既存テストまで除いていた
        gen = "tests/test_gen.py::test_text"
        lookalike = "tests/test_foo.py::test_text_wrapping"
        fix = _run({gen: True, lookalike: True})
        buggy = _run({gen: False, lookalike: False})
        v = _combined_existing_validation(fix, buggy, {gen})
        assert [tc.name for tc in v.fix_result.test_cases] == [lookalike]
        assert v.status == "valid"


class TestPrimaryFile:
    def _f(self, path, change, content):
        return GeneratedTestFile(path=path, change=change, content=content)

    def test_prefers_file_containing_the_case(self):
        # ripgrep: tests/tests.rs への mod 追加と、本体の新規ファイル
        registry = self._f("tests/tests.rs", FILE_MODIFIED, "mod json;\nmod generated;\n")
        body = self._f("tests/generated.rs", FILE_ADDED, "rgtest!(r3178_stats, |dir, cmd| {});\n")
        assert _primary_file([registry, body], ["generated::r3178_stats"]) is body

    def test_prefers_added_file_when_name_not_found(self):
        modified = self._f("tests/a.rs", FILE_MODIFIED, "x")
        added = self._f("tests/b.rs", FILE_ADDED, "y")
        assert _primary_file([modified, added], ["nope"]) is added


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


def _validator(tmp_path, accept_build_failure: bool = False) -> Validator:
    lang = LanguageConfig(
        type="python", test_patterns=TEST_PATTERNS,
        test_command=f'"{sys.executable}" -B -m pytest -v -p no:cacheprovider',
    )
    return Validator(
        lang, ValidationConfig(enabled=True, accept_build_failure=accept_build_failure),
        worktree_path=tmp_path / "wt",
    )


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
        # baseline / fix / buggy と、フレーキー除外の繰り返し（validation.repeat=3: バグ状態・fix 状態で各2回）。
        # 既存テスト用の別の実行は無い（生成テストと既存テストの FAIL→PASS を同じ繰り返しでまとめて確かめる）
        assert len(runs) == 3 + 2 * 2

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
            "bug_prospector.core.validator.run_command",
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


# ---------------------------------------------------------------------------
# 生成テストの判定（doc/generated-test-verification-fix.md 5.1節）
# ---------------------------------------------------------------------------

def _make_repo(tmp_path, name: str, fix_source: str, fix_tests: dict[str, str] | None = None,
               base_tests: dict[str, str] | None = None):
    """buggy（foo()==1）→ fix（src/foo.py を fix_source に）の2コミットを持つ Python リポジトリ。"""
    repo = tmp_path / name
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "user.email", "t@example.com")
    (repo / "conftest.py").write_text("import sys, os\nsys.path.insert(0, os.path.join(os.path.dirname(__file__), 'src'))\n")
    (repo / "src" / "foo.py").write_text("def foo():\n    return 1\n")
    for path, content in (base_tests or {"tests/test_bar.py": "def test_bar():\n    assert True\n"}).items():
        (repo / path).write_text(content)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "buggy")
    (repo / "src" / "foo.py").write_text(fix_source)
    for path, content in (fix_tests or {}).items():
        (repo / path).write_text(content)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "fix")
    diff = subprocess.run(
        ["git", "diff", "HEAD~1", "HEAD"], cwd=repo, capture_output=True, text=True, check=True,
    ).stdout
    return repo, diff


_FIXED = "def foo():\n    return 2\n"
_REPRO = "from foo import foo\n\ndef test_repro():\n    assert foo() == 2\n"


class _FilesLLM(LLMAdapter):
    """worktree にファイルを書く（append=True のパスは既存内容の末尾に追記する）偽LLM。"""
    provider = "fake"

    def __init__(self, files: dict[str, str], append: set[str] | None = None) -> None:
        self._files = files
        self._append = append or set()
        self.calls = 0
        self.feedbacks: list[str | None] = []

    def generate_test(self, worktree, task, feedback=None) -> str:
        self.calls += 1
        self.feedbacks.append(feedback)
        for rel, content in self._files.items():
            path = worktree / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            prefix = path.read_text() if rel in self._append and path.exists() else ""
            path.write_text(prefix + content)
        return "m"

    def assess_testability(self, task):
        raise NotImplementedError


def _generate(tmp_path, repo_and_diff, llm, max_attempts=1, accept_build_failure=False, validator=None, review=False):
    repo, diff = repo_and_diff
    source_diff, _ = split_diff(diff, TEST_PATTERNS)
    v = validator or _validator(tmp_path, accept_build_failure=accept_build_failure)
    try:
        return v.validate_with_generated_test(
            repo_path=repo, fix_ref="HEAD", source_diff=source_diff, llm=llm, task=_task(),
            bug_id="bug-1", max_attempts=max_attempts, existing_diff=diff, review=review,
        )
    finally:
        v.close()


class TestCaseBasedJudgement:
    def test_test_defined_without_def_is_identified_from_output(self, tmp_path):
        # Rust の rgtest!(name, ...) のように、ソースから名前を抜けない定義でも、実行結果に
        # 新しく現れたケースとして特定できる
        repo = _make_repo(tmp_path, "r", _FIXED)
        src = (
            "from foo import foo\n\n"
            "def _make():\n    def t():\n        assert foo() == 2\n    return t\n\n"
            "test_made_by_factory = _make()\n"
        )
        result = _generate(tmp_path, repo, _FilesLLM({"tests/test_gen.py": src}))

        assert result.confirmed is True
        g = result.generated_test
        assert g.case_names == ["tests/test_gen.py::test_made_by_factory"]
        assert g.reproducing_cases == g.case_names
        assert g.function_name == "test_made_by_factory"
        assert g.buggy_outcome == "failed"

    def test_appending_to_existing_file_judges_only_the_new_case(self, tmp_path):
        # ripgrep #3190: 既存ファイルに追記すると、旧実装はファイル内の補助関数名で無関係な
        # 既存テストを引き当てていた。新しい判定は新しく現れたケースだけを見る
        util = (
            "def text():\n    return 'x'\n\n"
            "def test_plain_text():\n    assert text() == 'x'\n"
        )
        repo = _make_repo(tmp_path, "r", _FIXED, base_tests={"tests/test_util.py": util})
        llm = _FilesLLM({"tests/test_util.py": "\n" + _REPRO.split("\n\n", 1)[0] + "\n\n" + _REPRO.split("\n\n", 1)[1]},
                        append={"tests/test_util.py"})

        result = _generate(tmp_path, repo, llm)

        assert result.confirmed is True
        assert result.generated_test.case_names == ["tests/test_util.py::test_repro"]
        [f] = result.generated_test.files
        assert f.change == FILE_MODIFIED and f.diff.startswith("diff --git")
        # 同梱テストが無いので、生成テストの FAIL→PASS が既存テストの valid に混入しない
        assert result.existing_validation.status == "invalid"

    def test_all_changed_test_files_are_saved(self, tmp_path):
        # 新規ファイル＋登録用の既存ファイル変更（ripgrep の tests/tests.rs への mod 追加に相当）
        repo = _make_repo(tmp_path, "r", _FIXED)
        llm = _FilesLLM(
            {"tests/test_gen.py": _REPRO, "tests/test_bar.py": "# registers test_gen\n"},
            append={"tests/test_bar.py"},
        )
        result = _generate(tmp_path, repo, llm)

        assert result.confirmed is True
        g = result.generated_test
        assert {(f.path, f.change) for f in g.files} == {
            ("tests/test_gen.py", FILE_ADDED), ("tests/test_bar.py", FILE_MODIFIED),
        }
        assert g.file_path == "tests/test_gen.py"  # 主ファイルはテスト本体
        assert all(f.diff for f in g.files)

    def test_not_confirmed_when_no_new_case_appears(self, tmp_path, py_repo):
        # 旧実装はテスト名を抽出できないと全体成否で判定し、同梱テスト test_foo がバグ状態で
        # 落ちるだけで確認済みにしていた
        llm = _FilesLLM({"tests/helpers_gen.py": "def helper():\n    return 1\n"})
        result = _generate(tmp_path, py_repo, llm, max_attempts=2)

        assert result.confirmed is False
        assert result.judgement.reason == REASON_CASE_NOT_FOUND
        assert "registered" in llm.feedbacks[1]
        assert result.existing_validation.status == "valid"  # 同梱テストの検証は別途行われる

    def test_build_failure_at_buggy_state_is_not_a_reproduction_by_default(self, tmp_path):
        # 修正で追加された API を使うテストは、バグ状態では収集（ビルド）すらされない
        repo = _make_repo(tmp_path, "r", "def foo():\n    return 2\n\ndef bar():\n    return 3\n")
        src = "from foo import foo, bar\n\ndef test_repro():\n    assert foo() == 2 and bar() == 3\n"

        rejected = _generate(tmp_path, repo, _FilesLLM({"tests/test_gen.py": src}))
        assert rejected.confirmed is False
        assert rejected.judgement.reason == REASON_NOT_BUILT

        accepted = _generate(tmp_path, repo, _FilesLLM({"tests/test_gen.py": src}), accept_build_failure=True)
        assert accepted.confirmed is True
        assert accepted.generated_test.buggy_outcome == "not_built"
        assert accepted.generated_test.reproducing_cases == []


class TestUnmeasurableDetails:
    def test_timeout_is_recorded_as_timeout_with_detail(self, tmp_path, py_repo):
        repo, diff = py_repo
        v = Validator(
            LanguageConfig(type="python", test_patterns=TEST_PATTERNS, test_command="sleep 5", test_timeout=1),
            ValidationConfig(enabled=True), worktree_path=tmp_path / "wt",
        )
        try:
            result = v.validate(repo_path=repo, fix_ref="HEAD", unified_diff=diff, bug_id="bug-1")
        finally:
            v.close()
        assert result.status == "timeout"
        assert "timed out after 1s" in result.detail
        assert result.fix_result.timed_out is True

    def test_generation_stops_on_baseline_timeout(self, tmp_path, py_repo):
        v = Validator(
            LanguageConfig(type="python", test_patterns=TEST_PATTERNS, test_command="sleep 5", test_timeout=1),
            ValidationConfig(enabled=True), worktree_path=tmp_path / "wt",
        )
        llm = _FilesLLM({"tests/test_gen.py": _REPRO})
        result = _generate(tmp_path, py_repo, llm, validator=v)
        assert llm.calls == 0
        assert result.existing_validation.status == "timeout"

    def test_setup_failure_keeps_the_reason(self, tmp_path, py_repo):
        repo, diff = py_repo
        v = Validator(
            LanguageConfig(type="python", test_patterns=TEST_PATTERNS, test_command="true",
                           setup_commands=["echo boom >&2; exit 1"]),
            ValidationConfig(enabled=True), worktree_path=tmp_path / "wt",
        )
        try:
            result = v.validate(repo_path=repo, fix_ref="HEAD", unified_diff=diff, bug_id="bug-1")
        finally:
            v.close()
        assert result.status == "setup_failed"
        assert "boom" in result.detail

    def test_baseline_broken_keeps_the_reason(self, tmp_path, unbuildable_repo):
        repo, diff = unbuildable_repo
        v = _validator(tmp_path)
        try:
            result = v.validate(repo_path=repo, fix_ref="HEAD", unified_diff=diff, bug_id="bug-1")
        finally:
            v.close()
        assert result.status == "baseline_broken"
        assert "module_that_does_not_exist" in result.detail


# ---------------------------------------------------------------------------
# 事前ビルドとビルド失敗（doc/collection-quality-fix.md 4.3・4.4節）
# ---------------------------------------------------------------------------

_BAR = "def foo():\n    return 2\n\ndef bar():\n    return 3\n"


def _build_validator(monkeypatch, tmp_path, build_command: str, accept_build_failure=False,
                     build_timeout=60) -> Validator:
    v = Validator(
        LanguageConfig(type="python", test_patterns=TEST_PATTERNS,
                       test_command=f'"{sys.executable}" -B -m pytest -v -p no:cacheprovider',
                       build_timeout=build_timeout),
        ValidationConfig(enabled=True, accept_build_failure=accept_build_failure),
        worktree_path=tmp_path / "wt",
    )
    # 言語アダプタは言語ごとに共有されるので、monkeypatch でテスト後に戻す
    monkeypatch.setattr(v._lang_adapter, "build_command", lambda command: build_command)
    return v


def _validate(v, repo_and_diff):
    repo, diff = repo_and_diff
    try:
        return v.validate(repo_path=repo, fix_ref="HEAD", unified_diff=diff, bug_id="bug-1")
    finally:
        v.close()


# 修正で追加された bar() を参照する「ビルド」: バグ状態では失敗する
_NEEDS_BAR = f'"{sys.executable}" -c "import sys; sys.path.insert(0, \'src\'); import foo; foo.bar"'


class TestBuildStep:
    def test_build_failure_at_fix_is_build_failed(self, monkeypatch, tmp_path, py_repo):
        result = _validate(_build_validator(monkeypatch, tmp_path, "echo boom; exit 1"), py_repo)
        assert result.status == "build_failed"
        assert "build failed at the fix commit" in result.detail
        assert result.fix_result.build.succeeded is False

    def test_build_timeout_is_separate_from_test_timeout(self, monkeypatch, tmp_path, py_repo):
        result = _validate(_build_validator(monkeypatch, tmp_path, "sleep 5", build_timeout=1), py_repo)
        assert result.status == "build_failed"
        assert "build timed out" in result.detail

    def test_successful_build_is_recorded(self, monkeypatch, tmp_path, py_repo):
        result = _validate(_build_validator(monkeypatch, tmp_path, "true"), py_repo)
        assert result.status == "valid"
        assert result.buggy_outcome == "failed"
        assert result.fix_result.build.succeeded and result.buggy_result.build.succeeded
        assert result.fix_result.command.endswith("pytest -v -p no:cacheprovider")


class TestBuggyBuildFailure:
    def test_not_a_reproduction_by_default(self, monkeypatch, tmp_path):
        repo = _make_repo(tmp_path, "r", _BAR, fix_tests={"tests/test_foo.py": _REPRO})
        result = _validate(_build_validator(monkeypatch, tmp_path, _NEEDS_BAR), repo)
        assert result.status == "buggy_build_failed"
        assert "at the buggy state" in result.detail

    def test_accepted_when_configured(self, monkeypatch, tmp_path):
        repo = _make_repo(tmp_path, "r", _BAR, fix_tests={"tests/test_foo.py": _REPRO})
        result = _validate(_build_validator(monkeypatch, tmp_path, _NEEDS_BAR, accept_build_failure=True), repo)
        assert result.status == "valid"
        assert result.buggy_outcome == "not_built"


class TestCaseKeys:
    def test_same_name_in_other_target_does_not_make_it_valid(self):
        # 別のテスト対象にある同名テスト（一方は常に失敗・もう一方は常に成功）で valid にしない
        from bug_prospector.core.validator import _is_valid
        fix = TestRunResult(passed=False, exit_code=1, test_cases=[
            TestCaseResult(name="tests::basic", passed=True, target="a"),
            TestCaseResult(name="tests::basic", passed=False, target="b"),
        ])
        buggy = TestRunResult(passed=False, exit_code=1, test_cases=[
            TestCaseResult(name="tests::basic", passed=True, target="a"),
            TestCaseResult(name="tests::basic", passed=False, target="b"),
        ])
        assert _is_valid(fix, buggy) is False


class TestCommandNormalization:
    def test_can_be_disabled(self, tmp_path):
        (tmp_path / "Cargo.toml").write_text("[workspace]\nmembers = []\n")
        on = Validator(LanguageConfig(type="rust", test_command="cargo test"), ValidationConfig())
        off = Validator(LanguageConfig(type="rust", test_command="cargo test", normalize_test_command=False),
                        ValidationConfig())
        assert on._test_command(tmp_path) == "cargo test --workspace --no-fail-fast"
        assert off._test_command(tmp_path) == "cargo test"


class TestEnvironment:
    def test_environment_is_recorded(self, tmp_path, py_repo):
        from bug_prospector.core.models.environment import EnvironmentInfo
        repo, diff = py_repo
        v = _validator(tmp_path)
        try:
            v.validate(repo_path=repo, fix_ref="HEAD", unified_diff=diff, bug_id="bug-1")
        finally:
            v.close()
        env = EnvironmentInfo(language="python")
        v.apply_environment(env)
        assert env.os_hint
        assert env.test_commands == [v._lang.test_command]


# ---------------------------------------------------------------------------
# フレーキーなテストの除外（validation.repeat）
# ---------------------------------------------------------------------------

def _alternating_test(counter: Path, name: str = "test_flaky") -> str:
    """実行のたびに PASS / FAIL が入れ替わるテスト（1回目 PASS・2回目 FAIL・3回目 PASS ...）。"""
    return (
        "from pathlib import Path\n\n"
        f"def {name}():\n"
        f"    p = Path({str(counter)!r})\n"
        "    n = int(p.read_text()) + 1 if p.exists() else 1\n"
        "    p.write_text(str(n))\n"
        "    assert n % 2 == 1\n"
    )


def _repeat_validator(tmp_path, repeat: int) -> Validator:
    return Validator(
        LanguageConfig(type="python", test_patterns=TEST_PATTERNS,
                       test_command=f'"{sys.executable}" -B -m pytest -v -p no:cacheprovider'),
        ValidationConfig(enabled=True, repeat=repeat),
        worktree_path=tmp_path / "wt",
    )


class TestFlakyExistingTests:
    def test_flaky_flip_is_not_a_reproduction(self, tmp_path):
        # 修正に同梱されたテストが「fix で PASS・バグ状態で FAIL」になったのは偶然（交互に結果が変わるだけ）
        repo = _make_repo(tmp_path, "r", _FIXED, fix_tests={"tests/test_flaky.py": _alternating_test(tmp_path / "n")})
        result = _validate(_repeat_validator(tmp_path, 3), repo)

        assert result.status == "invalid"
        assert result.repeats == 3
        assert result.flaky_tests == ["tests/test_flaky.py::test_flaky"]
        assert "flaky test(s) excluded after 3 runs" in result.detail

    def test_stable_flip_survives_next_to_a_flaky_one(self, tmp_path):
        repo = _make_repo(tmp_path, "r", _FIXED, fix_tests={
            "tests/test_flaky.py": _alternating_test(tmp_path / "n"),
            "tests/test_foo.py": _REPRO,
        })
        result = _validate(_repeat_validator(tmp_path, 3), repo)

        assert result.status == "valid"
        assert result.flaky_tests == ["tests/test_flaky.py::test_flaky"]

    def test_repeat_one_disables_the_check(self, tmp_path):
        repo = _make_repo(tmp_path, "r", _FIXED, fix_tests={"tests/test_flaky.py": _alternating_test(tmp_path / "n")})
        result = _validate(_repeat_validator(tmp_path, 1), repo)
        assert result.status == "valid" and result.repeats == 1

    def test_stable_reproduction_records_repeats(self, tmp_path, py_repo):
        result = _validate(_repeat_validator(tmp_path, 3), py_repo)
        assert result.status == "valid"
        assert (result.repeats, result.flaky_tests) == (3, [])


class TestFlakyGeneratedTests:
    def test_flaky_generated_test_is_rejected_with_feedback(self, tmp_path):
        repo = _make_repo(tmp_path, "r", _FIXED)
        llm = _FilesLLM({"tests/test_gen.py": _alternating_test(tmp_path / "n", "test_gen")})
        result = _generate(tmp_path, repo, llm, max_attempts=1, validator=_repeat_validator(tmp_path, 3))

        assert result.confirmed is False
        assert result.judgement.reason == "flaky"
        assert result.judgement.flaky_cases == ["tests/test_gen.py::test_gen"]
        assert "same result in every one of 3 runs" in result.judgement.feedback

    def test_stable_generated_test_is_confirmed(self, tmp_path):
        repo = _make_repo(tmp_path, "r", _FIXED)
        result = _generate(tmp_path, repo, _FilesLLM({"tests/test_gen.py": _REPRO}),
                           validator=_repeat_validator(tmp_path, 3))
        assert result.confirmed is True
        assert result.generated_test.flaky_cases == []


class TestStaticCheck:
    def test_rewriting_an_existing_test_is_rejected_before_running(self, tmp_path):
        repo = _make_repo(tmp_path, "r", _FIXED)
        # 既存の test_bar を消して置き換える（tokio #8771 / toml #912 に相当）
        llm = _FilesLLM({"tests/test_bar.py": _REPRO})
        result = _generate(tmp_path, repo, llm, max_attempts=2)

        assert result.confirmed is False
        assert result.judgement.reason == REASON_LINT
        assert "existing lines were removed or rewritten" in llm.feedbacks[1]
        assert result.existing_validation is not None  # 既存テストの検証は別途行われる

    def test_changing_a_source_file_is_rejected(self, tmp_path):
        repo = _make_repo(tmp_path, "r", _FIXED)
        llm = _FilesLLM({"tests/test_gen.py": _REPRO, "src/extra.py": "X = 1\n"})
        result = _generate(tmp_path, repo, llm)

        assert result.confirmed is False
        assert result.judgement.reason == REASON_LINT

    def test_clean_addition_is_still_confirmed(self, tmp_path):
        repo = _make_repo(tmp_path, "r", _FIXED)
        result = _generate(tmp_path, repo, _FilesLLM({"tests/test_gen.py": _REPRO}))
        assert result.confirmed is True


# ---------------------------------------------------------------------------
# 生成テストのレビュー（llm.review_tests, doc/test-generation.md 6.3.4節）
# ---------------------------------------------------------------------------

class _ReviewingLLM(_FilesLLM):
    """生成は _FilesLLM と同じ。review_test は verdicts を順に返す（例外なら送出する）。"""

    def __init__(self, files, verdicts):
        super().__init__(files)
        self._verdicts = list(verdicts)
        self.review_requests = []

    def review_test(self, task, request):
        self.review_requests.append(request)
        v = self._verdicts.pop(0)
        if isinstance(v, Exception):
            raise v
        return v


def _verdict(acceptable, problems=(), feedback=""):
    return TestReviewVerdict(
        acceptable=acceptable, problems=list(problems), explanation="because", feedback=feedback, model="rev",
    )


class TestGeneratedTestReview:
    def test_rejected_test_is_regenerated_with_the_review_as_feedback(self, tmp_path):
        repo = _make_repo(tmp_path, "r", _FIXED)
        llm = _ReviewingLLM(
            {"tests/test_gen.py": _REPRO},
            [_verdict(False, ["implementation_detail"], "check the return value instead"), _verdict(True)],
        )
        result = _generate(tmp_path, repo, llm, max_attempts=3, review=True)

        assert result.confirmed is True
        assert result.attempts == 2
        assert "implementation_detail" in llm.feedbacks[1]
        assert "check the return value instead" in llm.feedbacks[1]
        review = result.generated_test.review
        assert review.acceptable is True and review.model == "rev" and review.provider == "fake"
        [rejected] = result.rejected_reviews
        assert rejected.acceptable is False and rejected.problems == ["implementation_detail"]

    def test_review_sees_the_test_diff_and_failure_output(self, tmp_path):
        repo = _make_repo(tmp_path, "r", _FIXED)
        llm = _ReviewingLLM({"tests/test_gen.py": _REPRO}, [_verdict(True)])
        _generate(tmp_path, repo, llm, review=True)

        [req] = llm.review_requests
        assert "+def test_repro():" in req.test_diff
        assert req.reproducing_cases == ["tests/test_gen.py::test_repro"]
        assert "test_repro" in req.failure_output

    def test_gives_up_when_the_fix_is_not_a_defect(self, tmp_path):
        repo = _make_repo(tmp_path, "r", _FIXED)
        llm = _ReviewingLLM({"tests/test_gen.py": _REPRO}, [_verdict(False, ["not_a_defect"])])
        result = _generate(tmp_path, repo, llm, max_attempts=3, review=True)

        assert result.confirmed is False
        assert result.attempts == 1 and llm.calls == 1
        assert result.judgement.reason == REASON_REVIEW
        assert result.existing_validation is not None

    def test_rejected_until_attempts_run_out(self, tmp_path):
        repo = _make_repo(tmp_path, "r", _FIXED)
        llm = _ReviewingLLM({"tests/test_gen.py": _REPRO}, [_verdict(False, ["weak_assertion"])] * 2)
        result = _generate(tmp_path, repo, llm, max_attempts=2, review=True)

        assert result.confirmed is False
        assert result.attempts == 2
        assert result.judgement.reason == REASON_REVIEW
        assert "weak_assertion" in result.last_feedback
        assert len(result.rejected_reviews) == 2

    def test_review_failure_keeps_the_confirmed_test(self, tmp_path):
        repo = _make_repo(tmp_path, "r", _FIXED)
        llm = _ReviewingLLM({"tests/test_gen.py": _REPRO}, [RuntimeError("timeout")])
        result = _generate(tmp_path, repo, llm, review=True)

        assert result.confirmed is True
        assert result.generated_test.review is None

    def test_not_reviewed_when_disabled(self, tmp_path):
        repo = _make_repo(tmp_path, "r", _FIXED)
        llm = _ReviewingLLM({"tests/test_gen.py": _REPRO}, [])
        result = _generate(tmp_path, repo, llm)

        assert result.confirmed is True
        assert llm.review_requests == [] and result.generated_test.review is None


class TestFailureExcerpt:
    def test_extracts_cargo_failure_block(self):
        out = (
            "running 2 tests\ntest a::ok ... ok\ntest a::repro ... FAILED\n\nfailures:\n\n"
            "---- a::repro stdout ----\nthread 'a::repro' panicked at tests/a.rs:3:5:\nassert failed\n\n"
            "---- a::other stdout ----\nunrelated\n\nfailures:\n    a::repro\n"
        )
        excerpt = _failure_excerpt(TestRunResult(passed=False, exit_code=101, stdout=out), ["tests/a.rs (a)::a::repro"])
        assert excerpt.startswith("---- a::repro stdout ----")
        assert "assert failed" in excerpt and "unrelated" not in excerpt


class TestUnhealthyBaselineSkipsGeneration:
    def test_llm_is_not_called_when_most_existing_tests_fail_at_fix(self, tmp_path):
        # ツールチェーンの変化等で、修正済みのコミットでも既存テストの大半が落ちる環境では、
        # 生成テストも通らないので LLM を呼ばない。既存テストの検証は通常どおり行う
        broken = "".join(f"def test_broken_{i}():\n    assert False\n\n" for i in range(6))
        repo = _make_repo(tmp_path, "r", _FIXED, base_tests={
            "tests/test_env.py": broken + "def test_ok():\n    assert True\n",
        })
        llm = _FilesLLM({"tests/test_gen.py": _REPRO})

        result = _generate(tmp_path, repo, llm)

        assert llm.calls == 0
        assert result.confirmed is False and result.attempts == 0
        assert result.last_feedback.startswith("baseline unhealthy: 6 of 7")
        assert result.existing_validation is not None
