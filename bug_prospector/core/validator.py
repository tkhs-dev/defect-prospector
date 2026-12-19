"""
テストの FAIL→PASS を確認してバグの有効性を検証する。

戦略 (reverse_patch_source):
  1. fix commit のスナップショットを worktree に用意（永続 or 一時）
  2. セットアップコマンドで依存関係を導入
  3. fix 状態でテスト実行  → PASS を期待
  4. ソースファイルのみ逆パッチ適用（テストファイルはそのまま保持）
  5. リバース後でテスト実行 → FAIL を期待
  6. PASS かつ NOT PASS → status="valid"（バグ認定）

worktree_path を指定すると単一ディレクトリを使い回す（ディスク節約）。
patch_dir を指定すると適用したパッチを bug_id.patch として保存する。
"""
from __future__ import annotations

import logging
import platform
import re
import shutil
import subprocess
import time
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

import git

from ..adapters.language import get_language_adapter
from ..adapters.llm.base import LLMAdapter, TestGenerationTask, TestReviewRequest
from ..config import LanguageConfig, ValidationConfig
from .models.record import (
    BASELINE_BROKEN,
    BUGGY_BUILD_FAILED,
    BUILD_FAILED,
    BuildResult,
    BUGGY_FAILED,
    BUGGY_NOT_BUILT,
    FILE_ADDED,
    FILE_MODIFIED,
    PATCH_FAILED,
    SETUP_FAILED,
    SKIPPED,
    ERROR,
    TIMEOUT,
    GeneratedTestFile,
    GeneratedTestInfo,
    REVIEW_UNFIXABLE,
    TestReviewInfo,
    TestRunResult,
    ValidationResult,
)
from .process import check_disk_full, directory_size, ensure_free_space, run_command
from .test_lint import lint_generated_test
from .patch import SplitDiff, apply_patch, apply_reverse_patch, diff_files, is_test_file, split_commit_diff, split_diff

logger = logging.getLogger(__name__)

# ValidationResult.detail に付ける注記。変更したパッケージがすべてテストコマンドの対象外（_annotate）
NO_CHANGED_PACKAGE_TESTED = "no changed package is covered by test command"

_VALID = "valid"
_INVALID = "invalid"

# AttemptJudgement.reason の値（試行が確認済みにならなかった理由）
REASON_NO_TEST_FILE = "no_test_file"        # test_patterns に一致するファイルが作成・変更されなかった
REASON_CASE_NOT_FOUND = "case_not_found"    # fix 状態の実行に新しいテストケースが現れなかった
REASON_FIX_FAILED = "fix_failed"            # 生成テストのケースが fix 状態で失敗した
REASON_PATCH_FAILED = "patch_failed"        # ソース差分の逆パッチに失敗した
REASON_BUGGY_TIMEOUT = "buggy_timeout"      # バグ状態のテスト実行がタイムアウトした
REASON_NOT_BUILT = "not_built"              # バグ状態で生成テストのケースが実行されなかった（ビルド失敗等）
REASON_NOT_REPRODUCED = "not_reproduced"    # バグ状態でも生成テストのケースがすべて成功した
REASON_FLAKY = "flaky"                      # 繰り返し実行で、生成テストの結果が毎回同じにならなかった
REASON_LINT = "lint"                        # 差分の検査で不適切な生成物と判定した（既存テストの変更・ソースの文字列検査等）
REASON_REVIEW = "review"                    # LLMのレビューで、再現テストとして不自然と判定した（llm.review_tests）

# ベースラインを「壊れている」とみなすのに必要な、失敗した既存テストのケースの最小件数（_unhealthy_baseline）
_MIN_UNHEALTHY_FAILURES = 5

_REASON_MESSAGES = {
    REASON_NO_TEST_FILE: "no new or modified file matching test_patterns",
    REASON_CASE_NOT_FOUND: "no new test case ran at fix state",
    REASON_FIX_FAILED: "generated test did not pass at fix state",
    REASON_PATCH_FAILED: "reverse patch failed",
    REASON_BUGGY_TIMEOUT: "test run timed out at buggy state",
    REASON_NOT_BUILT: "generated test was not built/run at buggy state",
    REASON_NOT_REPRODUCED: "generated test did not fail at buggy state",
    REASON_FLAKY: "generated test gave inconsistent results across repeated runs",
    REASON_LINT: "generated test was rejected by the static check",
    REASON_REVIEW: "generated test was rejected by the LLM review",
}


class SetupError(Exception):
    """setup_commands が失敗した（Validator.run_in_fix_worktree）。メッセージは出力の末尾。"""


@dataclass
class AttemptJudgement:
    """
    生成テスト1回分の判定結果（doc/generated-test-verification-fix.md 4.1節）。
    生成テストのケースは「生成前の fix 状態の実行には無く、生成後の fix 状態の実行に新しく現れた
    テストケース名」として特定し、そのケースの結果だけで判定する。
    """
    confirmed: bool
    reason: str = ""                       # REASON_*（confirmed なら空）
    feedback: str = ""                     # 次の試行でLLMに渡すフィードバック（confirmed なら空）
    files: list[GeneratedTestFile] = field(default_factory=list)
    case_names: list[str] = field(default_factory=list)
    reproducing_cases: list[str] = field(default_factory=list)
    flaky_cases: list[str] = field(default_factory=list)   # 繰り返し実行で結果が揺れた生成ケース
    buggy_outcome: str = ""                # BUGGY_*（バグ状態まで進んだときのみ）
    # 同じテスト実行から作った既存テストだけの検証結果（作れなければ None）
    existing: ValidationResult | None = None
    # バグ状態での生成テストの失敗の様子（confirmed のときのみ。レビューに渡す）
    failure_output: str = ""


@dataclass
class GenerationAttemptResult:
    """LLMによる再現テスト生成の試行結果（doc/test-generation.md 6.3節）。"""
    confirmed: bool
    generated_test: GeneratedTestInfo | None = None
    attempts: int = 0                      # 0 はセットアップ失敗・ベースライン崩壊等で判定まで進めなかった
    last_feedback: str = ""
    # existing_diff を渡したときの既存テストの検証結果（validate() と同じ意味）
    existing_validation: ValidationResult | None = None
    # 機械的には確認できたが、レビューで不採用にした試行のレビュー結果
    rejected_reviews: list[TestReviewInfo] = field(default_factory=list)
    # 最後の試行の判定
    judgement: AttemptJudgement | None = None


def _unmeasurable(fix_result: TestRunResult, timeout: int, command: str) -> ValidationResult | None:
    """
    fix 状態（無改変の upstream コミット）の実行結果が、比較の基準にならないなら、その理由を
    ステータスにした ValidationResult を返す（基準になるなら None）。

    - テストのビルドに失敗（タイムアウト含む）→ build_failed
    - タイムアウト（出力が残らずケースが取れない）→ timeout
    - ビルドやテスト収集の段階で死んでケースが1件も取れない → baseline_broken
    """
    if fix_result.build_failed:
        b = fix_result.build
        reason = "build timed out" if b.timed_out else "build failed"
        targets = f" ({', '.join(b.failed_targets)})" if b.failed_targets else ""
        return ValidationResult(
            status=BUILD_FAILED, fix_result=fix_result,
            detail=f"{reason} at the fix commit{targets}\n{b.detail}",
        )
    if fix_result.timed_out:
        return ValidationResult(
            status=TIMEOUT, fix_result=fix_result,
            detail=f"test run timed out after {timeout}s: {command}",
        )
    if _baseline_broken(fix_result):
        return ValidationResult(
            status=BASELINE_BROKEN, fix_result=fix_result,
            detail=f"no test ran at the fix commit (exit={fix_result.exit_code})\n"
                   + _tail(fix_result.stderr or fix_result.stdout),
        )
    return None


def _baseline_broken(fix_result: TestRunResult) -> bool:
    """
    fix 状態（無改変の upstream コミット）でテストが1件も実行できなかったか。

    テストが落ちた（ケースは取れている）のではなく、ビルドやテスト収集の段階で死んでいて
    ケースが1件も取れない状態を指す。この状態では逆パッチ後の結果と比較しても意味がなく、
    「このテストではバグを再現できない（invalid）」の証拠にはならない。

    依存の解決が時代とずれてサードパーティ crate がコンパイルできない、当時の
    プロジェクト構成が今のツールチェインで成立しない、といった場合に起きる。
    """
    return not fix_result.passed and not fix_result.test_cases


def _is_valid(fix_result: TestRunResult, buggy_result: TestRunResult) -> bool:
    """バグ修正の有効性を判定する。

    ケース単位のデータがある場合:
      buggy で失敗 かつ fix で成功 に変わったテストが1件以上あれば valid。
      これにより修正とは無関係に元から落ちているテストを除外できる。

    ケースデータがない場合:
      全体結果が FAIL→PASS であれば valid（フォールバック）。
    ケースは (テスト対象, 名前) の組（TestCaseResult.key）で照合する。
    ビルドを分けて実行した場合（Rust）、ケースが無いのは出力を解析できなかったことを意味するので
    フォールバックせず valid にしない（バグ状態のビルド失敗は呼び出し側で buggy_build_failed にする）。
    """
    if fix_result.test_cases and buggy_result.test_cases:
        fix_passed = {tc.key for tc in fix_result.test_cases if tc.passed}
        buggy_failed = {tc.key for tc in buggy_result.test_cases if not tc.passed}
        return bool(fix_passed & buggy_failed)
    if buggy_result.build is not None or fix_result.build is not None:
        return False
    return fix_result.passed and not buggy_result.passed


class Validator:

    def __init__(
        self,
        lang_config: LanguageConfig,
        val_config: ValidationConfig,
        worktree_path: Path | None = None,
        patch_dir: Path | None = None,
        test_log_dir: Path | None = None,
    ) -> None:
        self._lang = lang_config
        self._val = val_config
        self._worktree_path = worktree_path  # 永続worktreeのパス; None=一時worktree
        self._patch_dir = patch_dir           # パッチ保存先; None=保存しない
        self._test_log_dir = test_log_dir     # テスト出力保存先; None=保存しない
        self._active_worktree: Path | None = None
        self._worktree_repo: git.Repo | None = None
        self._lang_adapter = get_language_adapter(lang_config.type)
        # 直近の検証の実行環境（doc/collection-quality-fix.md 4.8節）。apply_environment() でレコードに写す
        self.last_environment: dict[str, str | None] = {}

    def close(self) -> None:
        """永続的な worktree を削除する。run_project の終了時に呼ぶ。"""
        if self._worktree_repo and self._active_worktree:
            try:
                self._worktree_repo.git.worktree(
                    "remove", "--force", str(self._active_worktree)
                )
                logger.debug(f"Removed persistent worktree {self._active_worktree}")
            except Exception as e:
                logger.debug(f"Failed to remove persistent worktree: {e}")
            self._active_worktree = None
            self._worktree_repo = None

    def validate(
        self,
        repo_path: Path,
        fix_ref: str,
        unified_diff: str,
        bug_id: str | None = None,
        buggy_ref: str | None = None,
    ) -> ValidationResult:
        """
        fix_ref のスナップショットに逆パッチを当ててテストを実行し、
        FAIL→PASS が確認できたら status="valid" を返す。

        buggy_ref を渡すと、逆パッチを保存済みの差分テキスト（unified_diff）ではなくコミットから作る
        （バイナリも戻せ、ソースファイル内のテストを hunk 単位で残せる。doc/collection-quality-fix.md 4.5・4.7節）。
        """
        if not self._val.enabled:
            return ValidationResult(status=SKIPPED)

        repo = git.Repo(repo_path)
        worktree, created_temp = self._acquire_worktree(repo, fix_ref)

        try:
            # --- 環境セットアップ ---
            patch = self._existing_patch(worktree, unified_diff, buggy_ref, fix_ref)
            self._record_environment(worktree)
            ok, err = self._run_setup(worktree)
            if not ok:
                logger.warning(f"  setup failed: {err[:300]}")
                return ValidationResult(status=SETUP_FAILED, detail=err)
            result = self._validate_in_worktree(worktree, fix_ref, patch, bug_id)
            return self._annotate(result, worktree, patch)

        except Exception as e:
            logger.exception(f"Validation error: {e}")
            return ValidationResult(status=ERROR, detail=str(e))

        finally:
            self._release_worktree(repo, worktree, fix_ref, created_temp)

    def run_in_fix_worktree(self, repo_path: Path, fix_ref: str, body):
        """
        fix_ref の worktree を用意してセットアップし、body(worktree) の戻り値を返す（bp coverage 用）。
        セットアップに失敗したら SetupError。終わったら worktree を元に戻す（body が書いたファイルも消える）。
        """
        repo = git.Repo(repo_path)
        worktree, created_temp = self._acquire_worktree(repo, fix_ref)
        try:
            self._record_environment(worktree)
            ok, err = self._run_setup(worktree)
            if not ok:
                raise SetupError(err)
            return body(worktree)
        finally:
            self._release_worktree(repo, worktree, fix_ref, created_temp)

    @property
    def language_adapter(self):
        return self._lang_adapter

    def test_command(self, worktree: Path) -> str:
        """worktree で実際に実行するテストコマンド（言語アダプタが補い、optional_features を足したもの）。"""
        return self._test_command(worktree)

    def source_patch(self, worktree: Path, buggy_ref: str, fix_ref: str) -> SplitDiff:
        """修正のうちソース部分（逆パッチする部分）。テストファイル・ソースファイル内のテストを除く。"""
        return self._source_patch(worktree, buggy_ref, fix_ref)

    def check_disk_full(self, cwd: Path, *outputs: str | None) -> None:
        self._check_disk_full(cwd, *outputs)

    def _validate_in_worktree(
        self, worktree: Path, fix_ref: str, patch: SplitDiff, bug_id: str | None,
    ) -> ValidationResult:
        """セットアップ済みで fix_ref の状態の worktree で、既存テストの FAIL→PASS を確認する。"""
        lang_adapter = self._lang_adapter

        # --- fix 状態でテスト ---
        log_stem = bug_id or fix_ref[:16]
        fix_log = self._test_log_dir / f"{log_stem}-fix.log" if self._test_log_dir else None
        fix_result = self._run_tests(worktree, log_path=fix_log)
        if lang_adapter:
            fix_result.test_cases = lang_adapter.parse_test_output(fix_result.stdout, fix_result.stderr)
        logger.debug(
            f"  fix tests: {'PASS' if fix_result.passed else 'FAIL'} "
            f"({fix_result.duration_seconds:.1f}s)"
        )
        if self._val.show_failed_tests and fix_result.failed_tests:
            for name in fix_result.failed_tests:
                logger.info(f"    [fix  FAIL] {name}")

        # 逆パッチ前から壊れている（タイムアウト含む）なら、比較しても「テストが反応しない」証拠にならない
        unmeasurable = self._unmeasurable(fix_result)
        if unmeasurable is not None:
            logger.warning(f"  {unmeasurable.status}: {unmeasurable.detail.splitlines()[0]}; skipping reverse patch")
            _log_run_output("fix (baseline)", fix_result)
            return unmeasurable

        # --- リバースパッチ適用 ---
        patch_save_path = self._patch_save_path(bug_id, fix_ref)
        ok, err = apply_reverse_patch(
            worktree, patch.source_patch, save_path=patch_save_path, unidiff_zero=patch.unidiff_zero,
        )
        if not ok:
            logger.warning(f"  reverse patch failed: {err[:300]}")
            return ValidationResult(status=PATCH_FAILED, fix_result=fix_result, detail=err)
        if patch_save_path:
            logger.debug(f"  patch saved: {patch_save_path}")

        # --- バグ状態でテスト ---
        buggy_log = self._test_log_dir / f"{log_stem}-buggy.log" if self._test_log_dir else None
        buggy_result = self._run_tests(worktree, log_path=buggy_log)
        if lang_adapter:
            buggy_result.test_cases = lang_adapter.parse_test_output(buggy_result.stdout, buggy_result.stderr)
        logger.debug(
            f"  buggy tests: {'PASS' if buggy_result.passed else 'FAIL'} "
            f"({buggy_result.duration_seconds:.1f}s)"
        )
        if self._val.show_failed_tests and buggy_result.failed_tests:
            for name in buggy_result.failed_tests:
                logger.info(f"    [buggy FAIL] {name}")

        if buggy_result.build_failed:
            return self._buggy_build_failed(fix_result, buggy_result)
        candidates = _flipped(fix_result, buggy_result)
        if not candidates:
            valid = _is_valid(fix_result, buggy_result)
            return ValidationResult(
                status=_VALID if valid else _INVALID,
                fix_result=fix_result,
                buggy_result=buggy_result,
                buggy_outcome="failed" if valid else "",
            )
        stable, flaky, runs = self._confirm_by_repeating(worktree, patch, candidates)
        return _with_repeats(ValidationResult(
            status=_VALID if stable else _INVALID,
            fix_result=fix_result,
            buggy_result=buggy_result,
            buggy_outcome="failed" if stable else "",
        ), flaky, runs)

    def _confirm_by_repeating(
        self, worktree: Path, patch: SplitDiff, candidates: list[str],
    ) -> tuple[list[str], list[str], int]:
        """
        フレーキーなテストを除く。candidates（fix で PASS・バグ状態で FAIL だったケースの識別子）について、
        バグ状態・fix 状態をそれぞれ合計 validation.repeat 回まで実行し、毎回同じ結果だったものだけを残す。

        呼び出し時の worktree はバグ状態（ソース差分を逆パッチ済み）。バグ状態の残りの回数を実行したあと、
        ソース差分を当て直して fix 状態に戻し、fix 状態の残りの回数を実行する（生成テスト等の未追跡ファイルを
        残すため reset はしない）。呼び出し後の worktree は fix 状態。
        候補がすべて揺れた時点で打ち切る。テストを実行しない場合（repeat <= 1）は候補をそのまま返す。

        Returns: (安定していた候補, 揺れた候補, 各状態での実行回数)
        """
        n = max(1, self._val.repeat)
        if n == 1 or not candidates:
            return list(candidates), [], 1
        unstable: set[str] = set()

        def check(want_passed: bool) -> None:
            r = self._run_parsed(worktree)
            keys = set(_case_names(r))
            for k in candidates:
                if k not in unstable and (k not in keys or _case_passed(r, k) != want_passed):
                    unstable.add(k)

        for _ in range(n - 1):
            if len(unstable) == len(candidates):
                break
            check(want_passed=False)
        if len(unstable) < len(candidates):
            ok, err = apply_patch(worktree, patch.source_patch, unidiff_zero=patch.unidiff_zero)
            if not ok:
                logger.warning(f"  could not return to the fix state for repeated runs: {err[:300]}")
                return [], list(candidates), n
            for _ in range(n - 1):
                if len(unstable) == len(candidates):
                    break
                check(want_passed=True)
        stable = [k for k in candidates if k not in unstable]
        flaky = [k for k in candidates if k in unstable]
        if flaky:
            logger.info(f"  flaky test(s) excluded after {n} runs: {', '.join(flaky[:5])}")
        return stable, flaky, n

    def _run_parsed(self, worktree: Path) -> TestRunResult:
        result = self._run_tests(worktree)
        if self._lang_adapter:
            result.test_cases = self._lang_adapter.parse_test_output(result.stdout, result.stderr)
        return result

    def _buggy_build_failed(self, fix_result: TestRunResult, buggy_result: TestRunResult) -> ValidationResult:
        """
        バグ状態でテストのビルドに失敗した場合の結果（doc/collection-quality-fix.md 4.4節）。
        validation.accept_build_failure なら再現とみなして valid（buggy_outcome=not_built）、
        そうでなければ buggy_build_failed。
        """
        b = buggy_result.build
        targets = ", ".join(b.failed_targets) if b and b.failed_targets else "unknown target"
        detail = f"{'build timed out' if b and b.timed_out else 'build failed'} at the buggy state: {targets}"
        if self._val.accept_build_failure and not (b and b.timed_out):
            return ValidationResult(
                status=_VALID, fix_result=fix_result, buggy_result=buggy_result,
                detail=detail, buggy_outcome="not_built",
            )
        return ValidationResult(
            status=BUGGY_BUILD_FAILED, fix_result=fix_result, buggy_result=buggy_result,
            detail=f"{detail}\n{b.detail if b else ''}".strip(),
        )

    def _record_environment(self, worktree: Path) -> None:
        command = self._test_command(worktree)
        self.last_environment = {
            "language_version": self._lang_adapter.toolchain_version(worktree) if self._lang_adapter else None,
            "os_hint": platform.platform(),
            "test_command": command,
            "build_command": self._lang_adapter.build_command(command) if self._lang_adapter else None,
        }

    def apply_environment(self, environment) -> None:
        """直近の検証の実行環境を EnvironmentInfo に写す。"""
        env = self.last_environment
        if not env:
            return
        environment.language_version = env.get("language_version")
        environment.os_hint = env.get("os_hint")
        environment.test_commands = [env["test_command"]] if env.get("test_command") else []
        environment.build_commands = [env["build_command"]] if env.get("build_command") else []

    def _unmeasurable(self, fix_result: TestRunResult) -> ValidationResult | None:
        return _unmeasurable(fix_result, self._lang.test_timeout, fix_result.command or self._lang.test_command)

    def _test_command(self, worktree: Path) -> str:
        """実際に実行するテストコマンド（言語アダプタが補ったもの。doc/collection-quality-fix.md 4.2節）。"""
        command = self._lang.test_command
        if self._lang.normalize_test_command and self._lang_adapter is not None:
            command = self._lang_adapter.prepare_test_command(command, worktree)
        if self._lang.optional_features and self._lang_adapter is not None:
            command = self._lang_adapter.apply_optional_features(command, worktree, self._lang.optional_features)
        return command

    def _annotate(self, result: ValidationResult, worktree: Path, patch: SplitDiff) -> ValidationResult:
        """
        検証結果の detail に補足を足す。
        - テストとソースを分けられなかったファイル（patch.notes）
        - 修正で変更したソースを含むパッケージがテストコマンドの対象外であること。テストを走らせていない
          パッケージの修正は、invalid でも「再現しない」の根拠にならないため
        - 変更したパッケージがすべて対象外であること（NO_CHANGED_PACKAGE_TESTED）。そこに再現テストを
          置いても実行されないので、bp generate-tests の対象から外す（test_generator.is_candidate）
        """
        notes = list(patch.notes)
        if result.status in (_VALID, _INVALID) and self._lang_adapter is not None:
            uncovered = self._lang_adapter.uncovered_packages(
                worktree, self._test_command(worktree), patch.source_files,
            )
            if uncovered:
                notes.append(f"changed package not covered by test command: {', '.join(uncovered)}")
                changed = self._lang_adapter.changed_packages(worktree, patch.source_files)
                if changed and set(changed) <= set(uncovered):
                    notes.append(NO_CHANGED_PACKAGE_TESTED)
        if not notes:
            return result
        return replace(result, detail="\n".join([result.detail, *notes]).strip())

    def _existing_patch(
        self, worktree: Path, unified_diff: str, buggy_ref: str | None, fix_ref: str,
    ) -> SplitDiff:
        """既存テストの検証で逆パッチする差分（validation.strategy に従う）。"""
        if buggy_ref is None:
            return SplitDiff(source_patch=self._patch_target(unified_diff))
        if self._val.strategy != "reverse_patch_source":
            patch = split_commit_diff(worktree, buggy_ref, fix_ref, [])
            return SplitDiff(source_patch=patch.source_patch)
        return self._source_patch(worktree, buggy_ref, fix_ref)

    def _source_patch(self, worktree: Path, buggy_ref: str, fix_ref: str) -> SplitDiff:
        """修正のうちソース部分（テスト以外。ソースファイル内のテストも除く）をコミットから作る。"""
        ranges = self._lang_adapter.inline_test_ranges if self._lang_adapter else None
        return split_commit_diff(worktree, buggy_ref, fix_ref, self._lang.test_patterns, ranges)

    def _patch_target(self, unified_diff: str) -> str:
        """既存テストの検証で逆パッチする差分（validation.strategy に従う）。"""
        if self._val.strategy == "reverse_patch_source":
            source_diff, _ = split_diff(unified_diff, self._lang.test_patterns)
            return source_diff if source_diff.strip() else unified_diff
        return unified_diff

    def _patch_save_path(self, bug_id: str | None, fix_ref: str) -> Path | None:
        if self._patch_dir is None:
            return None
        return self._patch_dir / f"{bug_id or fix_ref[:16]}.patch"

    def validate_with_generated_test(
        self,
        repo_path: Path,
        fix_ref: str,
        source_diff: str,
        llm: LLMAdapter,
        task: TestGenerationTask,
        bug_id: str,
        max_attempts: int,
        existing_diff: str | None = None,
        buggy_ref: str | None = None,
        review: bool = False,
    ) -> GenerationAttemptResult:
        """
        LLMAdapter で再現テストを生成し、fix:PASS / buggy:FAIL を機械的に確認する
        （doc/test-generation.md 6.3節、doc/generated-test-verification-fix.md）。
        confirmed に至るまで最大 max_attempts 回試行する。

        生成テストのケースは、生成前に素の fix 状態で流した実行（ベースライン）に無く、生成後の
        fix 状態の実行に新しく現れたケース名として特定し、そのケースの結果だけで判定する
        （_judge_attempt）。特定できなければ確認済みにしない。

        existing_diff（fix.diff 全体）を渡すと、既存テストの検証（validate() 相当）も同時に行い
        結果を existing_validation に入れる。生成テストの fix/buggy 実行は既存テストも含めて
        テストスイート全体を走らせるので、その結果から生成テストのケースを除いて判定する
        （_combined_existing_validation）。同時判定できる試行が無かった場合だけ、最後に生成テスト
        抜きの worktree で既存テストを別途検証する。

        バグ状態で生成テストのケースが実行されなかった（ビルド失敗等）場合に再現とみなすかは
        validation.accept_build_failure に従う。

        review=True なら、機械的に確認できた生成テストを LLMAdapter.review_test でレビューし、不自然と
        判定されたものは採用せず、指摘をフィードバックして次の試行に進む（doc/test-generation.md 6.3.4節）。
        """
        def body(worktree: Path, patch: SplitDiff, baseline_names: set[str], combine: bool) -> GenerationAttemptResult:
            # LLMには実際に流すコマンド（言語アダプタが補い、optional_features を足したもの）を伝える
            actual = replace(task, test_command=self._test_command(worktree))
            return self._generation_loop(
                worktree, fix_ref, patch, llm, actual, bug_id, max_attempts, baseline_names, combine, review,
            )

        return self._run_with_baseline(repo_path, fix_ref, source_diff, bug_id, existing_diff, body, buggy_ref)

    def _run_with_baseline(
        self,
        repo_path: Path,
        fix_ref: str,
        source_diff: str,
        bug_id: str,
        existing_diff: str | None,
        body,
        buggy_ref: str | None = None,
    ) -> GenerationAttemptResult:
        """
        worktree を用意してセットアップし、素の fix 状態でテストを一度流してから body を呼ぶ。

        ベースラインの実行は2つの役割を持つ。
          1. 環境が成立しているかの確認。壊れていれば（タイムアウト含む）生成テストが通ることはないので、
             LLM呼び出しを使い切る前に打ち切る
          2. 既存テストケース名の集合。生成後の実行に新しく現れたケースを生成テストとみなす

        body(worktree, patch, baseline_names, combine) が既存テストの同時判定を返さなかった場合は、最後に
        生成テスト抜きで既存テストを別途検証する（existing_diff を渡したときのみ）。
        """
        repo = git.Repo(repo_path)
        worktree, created_temp = self._acquire_worktree(repo, fix_ref)
        want_existing = existing_diff is not None
        existing: ValidationResult | None = None

        try:
            # 逆パッチ: buggy_ref があればコミットから作る（無ければ保存済みのソース差分テキスト）
            gen_patch = (
                self._source_patch(worktree, buggy_ref, fix_ref) if buggy_ref is not None
                else SplitDiff(source_patch=source_diff)
            )
            existing_patch = (
                self._existing_patch(worktree, existing_diff, buggy_ref, fix_ref) if want_existing else None
            )
            # 同時判定できるのは、既存テストの検証と逆パッチ対象が同じ（＝ソース差分）ときだけ
            can_combine = existing_patch is not None and \
                existing_patch.source_patch.strip() == gen_patch.source_patch.strip()
            self._record_environment(worktree)

            ok, err = self._run_setup(worktree)
            if not ok:
                logger.warning(f"  [{bug_id}] generated-test setup failed: {err[:300]}")
                return GenerationAttemptResult(
                    confirmed=False, attempts=0, last_feedback=err,
                    existing_validation=ValidationResult(status=SETUP_FAILED, detail=err) if want_existing else None,
                )

            baseline = self._run_tests(worktree)
            if self._lang_adapter:
                baseline.test_cases = self._lang_adapter.parse_test_output(baseline.stdout, baseline.stderr)
            unmeasurable = self._unmeasurable(baseline)
            if unmeasurable is not None:
                logger.warning(
                    f"  [{bug_id}] {unmeasurable.status}: {unmeasurable.detail.splitlines()[0]}; "
                    "skipping test generation"
                )
                _log_run_output(f"{bug_id} fix (baseline)", baseline)
                return GenerationAttemptResult(
                    confirmed=False, attempts=0, last_feedback=unmeasurable.detail,
                    existing_validation=unmeasurable if want_existing else None,
                )

            unhealthy = self._unhealthy_baseline(baseline)
            if unhealthy is not None:
                # 生成テストが fix 状態で通る見込みが無いので LLM は呼ばない。既存テストの検証は通常どおり行う
                logger.warning(f"  [{bug_id}] {unhealthy.splitlines()[0]}; skipping test generation")
                _log_run_output(f"{bug_id} fix (baseline)", baseline)
                result = GenerationAttemptResult(confirmed=False, attempts=0, last_feedback=unhealthy)
            else:
                result = body(worktree, gen_patch, set(_case_names(baseline)), can_combine)
            existing = result.existing_validation if want_existing else None
            if want_existing and existing is None:
                logger.debug(f"  [{bug_id}] validating existing tests separately")
                self._reset_worktree(worktree, fix_ref)
                existing = self._validate_in_worktree(worktree, fix_ref, existing_patch, bug_id)
            if existing is not None:
                existing = self._annotate(existing, worktree, existing_patch)
            result.existing_validation = existing
            return result

        except Exception as e:
            logger.exception(f"  [{bug_id}] generated-test validation error: {e}")
            return GenerationAttemptResult(
                confirmed=False, last_feedback=str(e),
                existing_validation=existing if existing else (
                    ValidationResult(status=ERROR, detail=str(e)) if want_existing else None
                ),
            )

        finally:
            self._release_worktree(repo, worktree, fix_ref, created_temp)

    def _unhealthy_baseline(self, baseline: TestRunResult) -> str | None:
        """
        ベースライン（素の fix 状態）で失敗した既存テストのケースの割合が validation.max_baseline_failure_ratio
        を超えていれば、その説明を返す（超えていなければ None）。

        修正済みのコミットで既存テストが大量に落ちるのは、ツールチェーンの変化でテストの前提が崩れた等、
        環境が壊れているときで、生成テストも fix 状態で通らない（cargo 1.100 の build-dir の新レイアウトで、
        `current_exe()` から rg を探す旧 ripgrep の統合テストが全滅した例がある）。
        テストの少ないプロジェクトで、元から落ちている数件だけで打ち切らないよう、失敗が
        _MIN_UNHEALTHY_FAILURES 件未満なら割合に関わらず健全とみなす。
        """
        limit = self._val.max_baseline_failure_ratio
        names = _case_names(baseline)
        if limit >= 1.0 or not names:
            return None
        failed = [n for n in names if not _case_passed(baseline, n)]
        ratio = len(failed) / len(names)
        if ratio <= limit or len(failed) < _MIN_UNHEALTHY_FAILURES:
            return None
        sample = ", ".join(failed[:10]) + (" ..." if len(failed) > 10 else "")
        return (
            f"baseline unhealthy: {len(failed)} of {len(names)} existing test case(s) "
            f"({ratio:.0%}) fail at the fix commit (validation.max_baseline_failure_ratio={limit})\n"
            f"failing: {sample}"
        )

    def _generation_loop(
        self,
        worktree: Path,
        fix_ref: str,
        patch: SplitDiff,
        llm: LLMAdapter,
        task: TestGenerationTask,
        bug_id: str,
        max_attempts: int,
        baseline_names: set[str],
        combine: bool,
        review: bool = False,
    ) -> GenerationAttemptResult:
        """
        生成→判定（_judge_attempt）→レビュー（review=True のとき）の試行ループ。combine なら既存テストの
        判定も拾う。レビューで「修正がそもそも欠陥の修正ではない」とされたら、書き直しても解決しないので打ち切る。
        """
        feedback: str | None = None
        existing: ValidationResult | None = None
        judgement: AttemptJudgement | None = None
        rejected: list[TestReviewInfo] = []
        for attempt in range(1, max_attempts + 1):
            try:
                model = llm.generate_test(worktree, task, feedback)
            except Exception as e:
                logger.warning(f"  [{bug_id}] attempt {attempt}: generation failed: {e}")
                feedback = f"Test generation failed: {e}"
                self._reset_worktree(worktree, fix_ref)
                continue

            judgement = self._judge_attempt(
                worktree, patch, task.test_patterns, baseline_names, combine and existing is None,
            )
            if existing is None and judgement.existing is not None:
                existing = judgement.existing

            if judgement.confirmed:
                generated = _build_generated_test(judgement, task.language, llm.provider, model, attempt)
                if review:
                    generated.review, judgement = _review(llm, task, judgement, bug_id, attempt)
                    if not judgement.confirmed:
                        rejected.append(generated.review)
                        feedback = judgement.feedback
                        self._reset_worktree(worktree, fix_ref)
                        if set(generated.review.problems) & set(REVIEW_UNFIXABLE):
                            logger.info(f"  [{bug_id}] review: the fix is not a defect fix; giving up")
                            return GenerationAttemptResult(
                                confirmed=False, attempts=attempt, last_feedback=feedback,
                                existing_validation=existing, judgement=judgement, rejected_reviews=rejected,
                            )
                        continue
                logger.info(
                    f"  [{bug_id}] generated test confirmed ({attempt} attempt(s)): "
                    f"{', '.join(judgement.reproducing_cases or judgement.case_names)}"
                )
                return GenerationAttemptResult(
                    confirmed=True, generated_test=generated, attempts=attempt,
                    existing_validation=existing, judgement=judgement, rejected_reviews=rejected,
                )

            logger.debug(f"  [{bug_id}] attempt {attempt}: {_REASON_MESSAGES[judgement.reason]}")
            feedback = judgement.feedback
            self._reset_worktree(worktree, fix_ref)

        return GenerationAttemptResult(
            confirmed=False, attempts=max_attempts, last_feedback=feedback or "",
            existing_validation=existing, judgement=judgement, rejected_reviews=rejected,
        )

    def _judge_attempt(
        self,
        worktree: Path,
        patch: SplitDiff,
        test_patterns: list[str],
        baseline_names: set[str],
        combine: bool,
    ) -> AttemptJudgement:
        """
        worktree に書かれた生成テストを、fix 状態 → ソース差分の逆パッチ後（バグ状態）の順に実行して判定する
        （doc/generated-test-verification-fix.md 4.1〜4.4節）。worktree は呼び出し後に逆パッチ済みのことがある。

        1. test_patterns に一致する作成・変更ファイルを集める（無ければ no_test_file）。差分を検査し、既存テストの
           変更・テスト以外のファイルの変更・言語ごとの禁止構文があれば実行せずに棄却する（lint。core/test_lint.py）
        2. fix 状態で実行し、ベースラインに無いケース名を生成テストのケースとする（無ければ case_not_found）。
           ケース名は完全一致で扱い、ソースからの関数名抽出・部分一致・全体成否へのフォールバックはしない
        3. 生成テストのケースがすべて PASS であること（でなければ fix_failed）
        4. ソース差分を逆パッチしてバグ状態で実行し、生成テストのケースを探す
           - 1つ以上が FAIL → 再現（buggy_outcome=failed）
           - すべて PASS → not_reproduced
           - 1つも出力に現れない（ビルド失敗等）→ not_built。validation.accept_build_failure なら再現とみなす
        """
        lang_adapter = self._lang_adapter
        files = _changed_test_files(worktree, test_patterns)
        if not files:
            return AttemptJudgement(
                confirmed=False, reason=REASON_NO_TEST_FILE,
                feedback=(
                    "No new or modified file matching one of these patterns was found: "
                    f"{test_patterns}. Create or edit the test file with the Write/Edit tools "
                    "(shell redirection and heredocs are not permitted)."
                ),
            )

        # --- 差分の検査: 実行しても分からない不適切な生成物を、テストを流す前に棄却する ---
        problems = lint_generated_test(
            files,
            non_test_paths=_non_test_changes(
                worktree, test_patterns, lang_adapter.generated_artifact_paths() if lang_adapter else [],
            ),
            deleted_paths=_deleted_paths(worktree),
            forbidden=lang_adapter.forbidden_test_constructs() if lang_adapter else [],
        )
        if problems:
            return AttemptJudgement(
                confirmed=False, reason=REASON_LINT, files=files,
                feedback=(
                    "The generated test was rejected before running it, because it is not an acceptable "
                    "regression test:\n- " + "\n- ".join(problems)
                ),
            )

        if lang_adapter:
            lang_adapter.invalidate_build_for(worktree, [f.path for f in files if f.change == FILE_ADDED])

        # --- fix状態: 生成テストのケースを特定し、PASSすること ---
        fix_result = self._run_tests(worktree)
        if lang_adapter:
            fix_result.test_cases = lang_adapter.parse_test_output(fix_result.stdout, fix_result.stderr)
        generated = [n for n in _case_names(fix_result) if n not in baseline_names]
        if not generated:
            if fix_result.build_failed:
                cause = (
                    "The project's tests failed to build with your change"
                    + (f" ({', '.join(fix_result.build.failed_targets)})" if fix_result.build.failed_targets else "")
                    + ". Fix the compile errors."
                )
            elif fix_result.timed_out:
                cause = f"The test run timed out after {self._lang.test_timeout}s."
            else:
                cause = "No new test case appeared in the test output compared with the run before your change."
            return AttemptJudgement(
                confirmed=False, reason=REASON_CASE_NOT_FOUND, files=files,
                feedback=(
                    f"{cause} Make sure the new test is actually compiled and run by the test command "
                    f"({fix_result.command or self._lang.test_command}): e.g. a new file may need to be registered "
                    "(a `mod` declaration in the crate's test entry point when the project sets "
                    "`autotests = false`), and the test name must not duplicate an existing test's name.\n"
                    + _run_output_excerpt(fix_result)
                ),
            )
        failed_at_fix = [n for n in generated if not _case_passed(fix_result, n)]
        if failed_at_fix:
            return AttemptJudgement(
                confirmed=False, reason=REASON_FIX_FAILED, files=files, case_names=generated,
                feedback=(
                    "The generated test did not pass when run against the FIX commit "
                    "(it should pass here, since the bug is already fixed). "
                    f"Failing test case(s): {', '.join(failed_at_fix)}\n"
                    + _run_output_excerpt(fix_result)
                ),
            )

        # --- buggy状態: ソース差分のみ逆パッチして生成テストがFAILすること ---
        ok, err = apply_reverse_patch(worktree, patch.source_patch, unidiff_zero=patch.unidiff_zero)
        if not ok:
            existing = None
            if combine:
                # 既存テストの検証でも同じ逆パッチが失敗する
                existing = ValidationResult(
                    status=PATCH_FAILED, fix_result=_without_cases(fix_result, set(generated)), detail=err,
                )
            return AttemptJudgement(
                confirmed=False, reason=REASON_PATCH_FAILED, files=files, case_names=generated,
                feedback=f"Reverse-applying the fix's source diff failed:\n{err[:1000]}",
                existing=existing,
            )

        buggy_result = self._run_tests(worktree)
        if lang_adapter:
            buggy_result.test_cases = lang_adapter.parse_test_output(buggy_result.stdout, buggy_result.stderr)
        buggy_names = set(_case_names(buggy_result))
        present = [n for n in generated if n in buggy_names]
        reproducing = [n for n in present if not _case_passed(buggy_result, n)]

        existing = None
        if combine and present:
            existing = _combined_existing_validation(fix_result, buggy_result, set(generated))

        # フレーキーなテストを除く: 生成テストの再現ケースと、同じ実行での既存テストの FAIL→PASS を
        # まとめて繰り返し実行で確かめる（呼び出し後の worktree は fix 状態）
        existing_flips = (
            _flipped(existing.fix_result, existing.buggy_result)
            if existing is not None and existing.fix_result and existing.buggy_result else []
        )
        candidates = list(dict.fromkeys(reproducing + existing_flips))
        flaky_gen: list[str] = []
        if candidates:
            stable, flaky, runs = self._confirm_by_repeating(worktree, patch, candidates)
            flaky_gen = [k for k in reproducing if k in flaky]
            if existing is not None and existing_flips:
                kept = [k for k in existing_flips if k in stable]
                existing = _with_repeats(replace(
                    existing,
                    status=_VALID if kept else _INVALID,
                    buggy_outcome="failed" if kept else "",
                ), [k for k in existing_flips if k in flaky], runs)
            if reproducing and not [k for k in reproducing if k in stable]:
                return AttemptJudgement(
                    confirmed=False, reason=REASON_FLAKY, files=files, case_names=generated,
                    flaky_cases=flaky_gen, existing=existing,
                    feedback=(
                        f"The generated test did not give the same result in every one of {runs} runs "
                        "(it must pass every time against the FIX commit and fail every time with the fix "
                        f"reverted). Inconsistent test case(s): {', '.join(flaky_gen)}. Remove sources of "
                        "nondeterminism such as timing, thread scheduling, randomness, hash iteration order, "
                        "the current time or shared global state."
                    ),
                )
            reproducing = [k for k in reproducing if k in stable]

        if reproducing:
            return AttemptJudgement(
                confirmed=True, files=files, case_names=generated, reproducing_cases=reproducing,
                flaky_cases=flaky_gen, buggy_outcome=BUGGY_FAILED, existing=existing,
                failure_output=_failure_excerpt(buggy_result, reproducing),
            )
        if buggy_result.timed_out:
            return AttemptJudgement(
                confirmed=False, reason=REASON_BUGGY_TIMEOUT, files=files, case_names=generated,
                existing=existing,
                feedback=(
                    f"With the fix's source changes reverted, the test run timed out after "
                    f"{self._lang.test_timeout}s, so the generated test's result could not be observed. "
                    "Make the test fail fast instead of hanging (e.g. bound loops or use a timeout)."
                ),
            )
        if not present:
            if self._val.accept_build_failure and not buggy_result.timed_out:
                return AttemptJudgement(
                    confirmed=True, files=files, case_names=generated,
                    buggy_outcome=BUGGY_NOT_BUILT, existing=existing,
                    failure_output="(the test was not built or run with the fix reverted)\n"
                    + _tail(buggy_result.stdout + "\n" + buggy_result.stderr, 2000),
                )
            return AttemptJudgement(
                confirmed=False, reason=REASON_NOT_BUILT, files=files, case_names=generated,
                existing=existing,
                feedback=(
                    "With the fix's source changes reverted, the generated test was not built or run at all "
                    "(it most likely fails to compile against the pre-fix code). A compile error does not "
                    "demonstrate the bug: use only APIs that already exist before the fix, and make the test "
                    "observe the buggy behaviour at run time.\n"
                    + _run_output_excerpt(buggy_result)
                ),
            )
        return AttemptJudgement(
            confirmed=False, reason=REASON_NOT_REPRODUCED, files=files, case_names=generated,
            existing=existing,
            feedback=(
                "The generated test passed against the FIX commit but did NOT fail when "
                "the fix's source changes were reverted (it should fail here, to "
                "demonstrate it reproduces the bug).\n"
                + _run_output_excerpt(buggy_result)
            ),
        )

    # ------------------------------------------------------------------
    # private
    # ------------------------------------------------------------------

    def _acquire_worktree(self, repo: git.Repo, fix_ref: str) -> tuple[Path, bool]:
        """
        fix_ref のスナップショットを持つworktreeを用意する。Returns: (worktree, created_temp)。
        先に空き容量を確かめ、validation.min_free_disk_gb を下回っていれば DiskFullError で実行全体を止める。
        """
        ensure_free_space(Path(repo.working_dir), self._val.min_free_disk_gb)
        if self._worktree_path is not None:
            worktree = self._worktree_path
            if self._active_worktree is None:
                if worktree.exists() and (worktree / ".git").exists():
                    logger.debug(f"Reusing existing worktree at {worktree}")
                else:
                    logger.debug(f"Creating persistent worktree at {worktree} for {fix_ref[:8]}")
                    repo.git.worktree("add", str(worktree), fix_ref)
                self._active_worktree = worktree
                self._worktree_repo = repo
            logger.debug(f"Switching worktree to {fix_ref[:8]}")
            # コミットが変わるので、前のコミットのセットアップが残した成果物も消す
            self._reset_worktree(worktree, fix_ref, clean_stale=True)
            self._trim_build_artifacts(worktree)
            return worktree, False

        worktree = Path(repo.working_dir).parent / f"{Path(repo.working_dir).name}-validate-{uuid.uuid4().hex[:8]}"
        logger.debug(f"Creating temp worktree at {worktree} for {fix_ref[:8]}")
        repo.git.worktree("add", str(worktree), fix_ref)
        return worktree, True

    def _trim_build_artifacts(self, worktree: Path) -> None:
        """
        使い回す worktree のビルドキャッシュ（LanguageAdapter.build_artifact_dirs）が
        validation.max_build_artifacts_gb を超えていたら削除する。コミットを切り替えるたびに成果物が
        積み重なり、ディスクを使い切ることがあるため（2026-12 に tokio の worktree でディスクが一杯になった）。
        """
        limit = self._val.max_build_artifacts_gb
        if limit <= 0 or self._lang_adapter is None:
            return
        for rel in self._lang_adapter.build_artifact_dirs():
            path = worktree / rel
            if not path.is_dir():
                continue
            size_gb = directory_size(path) / 1024 ** 3
            if size_gb > limit:
                logger.info(
                    f"  removing build artifacts {path} ({size_gb:.1f} GB > "
                    f"validation.max_build_artifacts_gb={limit})"
                )
                shutil.rmtree(path, ignore_errors=True)

    def _reset_worktree(self, worktree: Path, fix_ref: str, clean_stale: bool = False) -> None:
        """
        worktree を fix_ref の状態に戻し、未追跡ファイルを削除する。

        clean_stale: 別コミットへの切り替え時に True。gitignore されていて git clean では
        残ってしまう成果物（Rust の Cargo.lock 等）も消し、前のコミットの依存解決が
        持ち越されないようにする（LanguageAdapter.stale_paths_on_reset）。
        """
        subprocess.run(
            ["git", "reset", "--hard", fix_ref],
            cwd=worktree, capture_output=True, text=True,
            encoding="utf-8", errors="replace",
        )
        subprocess.run(
            ["git", "clean", "-fd"],
            cwd=worktree, capture_output=True, text=True,
            encoding="utf-8", errors="replace",
        )
        if clean_stale and self._lang_adapter is not None:
            for rel in self._lang_adapter.stale_paths_on_reset():
                path = worktree / rel
                # そのコミットで追跡されているファイルは reset が正しい内容に戻しているので消さない
                if path.is_file() and not _is_tracked(worktree, rel):
                    path.unlink()
                    logger.debug(f"  removed stale {rel}")

    def _release_worktree(self, repo: git.Repo, worktree: Path, fix_ref: str, created_temp: bool) -> None:
        if created_temp:
            try:
                repo.git.worktree("remove", "--force", str(worktree))
                logger.debug(f"Removed temp worktree {worktree}")
            except Exception as e:
                logger.debug(f"Failed to remove temp worktree: {e}")
        elif self._active_worktree:
            # 次回の使い回しに備えて変更を元に戻す
            self._reset_worktree(self._active_worktree, fix_ref)

    def _run_setup(self, cwd: Path) -> tuple[bool, str]:
        self._run_pinning(cwd)
        for cmd in self._lang.setup_commands:
            logger.info(f"  Running setup command: {cmd} at {cwd}")
            try:
                r = run_command(cmd, shell=True, cwd=cwd, timeout=self._lang.setup_timeout)
            except subprocess.TimeoutExpired:
                msg = f"setup command timed out after {self._lang.setup_timeout}s: {cmd}"
                logger.warning(f"  {msg}")
                return False, msg
            _log_command_output(f"setup: {cmd}", r.returncode, r.stdout, r.stderr)
            if r.returncode != 0:
                self._check_disk_full(cwd, r.stdout, r.stderr)
                # 末尾を返す。cargo/pytest ともにエラーは出力の末尾に出て、先頭は警告で埋まるため
                return False, _tail(r.stderr or r.stdout)
        return True, ""

    def _run_pinning(self, cwd: Path) -> None:
        """
        依存を当時のバージョンに寄せる（validation.dependency_pinning）。

        失敗しても検証は続行する（通常の依存解決にフォールバック）。nightly 未導入などで
        全件が setup_failed になるのを避けるため。詳細はログファイルに残す。
        """
        pin = self._val.dependency_pinning
        if not pin.enabled:
            return
        commands = pin.commands or (
            self._lang_adapter.default_pinning_commands() if self._lang_adapter else []
        )
        if not commands:
            logger.warning(
                f"  dependency pinning is enabled but no command is available for "
                f"language '{self._lang.type}'; set validation.dependency_pinning.commands"
            )
            return
        for cmd in commands:
            logger.info(f"  Running dependency pinning command: {cmd} at {cwd}")
            try:
                r = run_command(cmd, shell=True, cwd=cwd, timeout=self._lang.setup_timeout)
            except subprocess.TimeoutExpired:
                logger.warning(f"  dependency pinning timed out: {cmd} (continuing unpinned)")
                return
            _log_command_output(f"pinning: {cmd}", r.returncode, r.stdout, r.stderr)
            if r.returncode != 0:
                logger.warning(
                    f"  dependency pinning failed, continuing with the default resolution: "
                    f"{_tail(r.stderr or r.stdout, 300)}"
                )
                return

    def _run_tests(self, cwd: Path, log_path: Path | None = None) -> TestRunResult:
        """
        テストを実行する。言語アダプタがビルドコマンドを持つ場合は、先にビルドだけを build_timeout で行い、
        失敗したらテストは実行しない（doc/collection-quality-fix.md 4.3節）。標準エラーは標準出力にまとめて
        受け取る（テスト対象の見出しと結果の行の順序を保つため。4.6節）。
        """
        command = self._test_command(cwd)
        build: BuildResult | None = None
        build_command = self._lang_adapter.build_command(command) if self._lang_adapter else None
        if build_command:
            build = self._run_build(cwd, build_command)
            if not build.succeeded:
                return TestRunResult(
                    passed=False, exit_code=-1, stdout=build.detail, command=command, build=build,
                    timed_out=False,
                )

        start = time.monotonic()
        try:
            r = run_command(command, shell=True, cwd=cwd, merge_stderr=True, timeout=self._lang.test_timeout)
        except subprocess.TimeoutExpired:
            return TestRunResult(
                passed=False,
                exit_code=-1,
                stderr="[test run timed out]",
                duration_seconds=self._lang.test_timeout,
                timed_out=True,
                command=command,
                build=build,
            )
        duration = time.monotonic() - start
        if r.returncode != 0:
            self._check_disk_full(cwd, r.stdout)
        if log_path is not None:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_path.write_text(
                f"command: {command}\nexit_code: {r.returncode}  duration: {duration:.1f}s"
                + (f"  build: {build.duration_seconds:.1f}s" if build else "")
                + f"\n=== output ===\n{r.stdout}",
                encoding="utf-8",
            )
            logger.debug(f"  test output saved: {log_path}")
        # save_test_output の有無に関わらず、全出力をログファイルにも残す
        _log_command_output(f"test run: {command} at {cwd} ({duration:.1f}s)", r.returncode, r.stdout, "")
        return TestRunResult(
            passed=r.returncode == 0,
            exit_code=r.returncode,
            stdout=r.stdout,
            stderr="",
            duration_seconds=duration,
            command=command,
            build=build,
        )

    def _check_disk_full(self, cwd: Path, *outputs: str | None) -> None:
        """失敗したコマンドの出力がディスク不足を示していれば、実行全体を止める（DiskFullError）。"""
        check_disk_full(cwd, self._val.min_free_disk_gb, *outputs)

    def _run_build(self, cwd: Path, build_command: str) -> BuildResult:
        start = time.monotonic()
        try:
            r = run_command(build_command, shell=True, cwd=cwd, merge_stderr=True, timeout=self._lang.build_timeout)
        except subprocess.TimeoutExpired:
            logger.warning(f"  build timed out after {self._lang.build_timeout}s: {build_command}")
            return BuildResult(
                succeeded=False, timed_out=True, duration_seconds=self._lang.build_timeout,
                detail=f"build timed out after {self._lang.build_timeout}s: {build_command}",
            )
        duration = time.monotonic() - start
        _log_command_output(f"build: {build_command} at {cwd} ({duration:.1f}s)", r.returncode, r.stdout, "")
        if r.returncode == 0:
            return BuildResult(succeeded=True, duration_seconds=duration)
        self._check_disk_full(cwd, r.stdout)
        return BuildResult(
            succeeded=False, duration_seconds=duration,
            failed_targets=self._lang_adapter.failed_build_targets(r.stdout) if self._lang_adapter else [],
            detail=_tail(r.stdout),
        )


def _tail(text: str, limit: int = 2000) -> str:
    """出力の末尾を返す。cargo/pytest ともに本当のエラーは末尾にあり、先頭は警告で埋まるため。"""
    text = text or ""
    return text if len(text) <= limit else "... [truncated]\n" + text[-limit:]


def _log_command_output(label: str, returncode: int, stdout: str, stderr: str) -> None:
    """
    外部コマンドの全出力を DEBUG で残す。コンソールには出ず、ログファイル（--log-file）にのみ
    記録されるので、失敗の原因を後から完全な形で追える。
    """
    logger.debug(
        f"--- {label} (exit={returncode}) ---\n"
        f"=== stdout ===\n{stdout}\n=== stderr ===\n{stderr}\n--- end {label} ---"
    )


def _log_run_output(label: str, result: TestRunResult) -> None:
    _log_command_output(f"test run: {label}", result.exit_code, result.stdout, result.stderr)


def _is_tracked(worktree: Path, rel_path: str) -> bool:
    """rel_path がその worktree の HEAD で git 管理下にあるか。"""
    r = subprocess.run(
        ["git", "ls-files", "--error-unmatch", "--", rel_path],
        cwd=worktree, capture_output=True, text=True,
        encoding="utf-8", errors="replace",
    )
    return r.returncode == 0


# ---------------------------------------------------------------------------
# 生成テストの検出・結果判定（doc/generated-test-verification-fix.md）
# ---------------------------------------------------------------------------

def _changed_paths(worktree: Path) -> list[tuple[str, str]]:
    """直前の reset からの新規/変更ファイルを (git status のコード, パス) で返す。削除は含めない。"""
    result = subprocess.run(
        # --untracked-files=all: 新規ディレクトリを "?? dir/" に畳まず個々のファイルを列挙させる
        ["git", "status", "--porcelain", "--untracked-files=all"],
        cwd=worktree, capture_output=True, text=True,
        encoding="utf-8", errors="replace",
    )
    paths: list[tuple[str, str]] = []
    for line in result.stdout.splitlines():
        if len(line) < 4:
            continue
        status, path = line[:2].strip(), line[3:].strip()
        if status in ("??", "A", "M", "AM", "MM"):
            paths.append((status, path))
    return paths


def _deleted_paths(worktree: Path) -> list[str]:
    """直前の reset から削除された（git 管理下の）ファイル。"""
    result = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=worktree, capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    return [line[3:].strip() for line in result.stdout.splitlines() if len(line) >= 4 and "D" in line[:2]]


def _non_test_changes(worktree: Path, test_patterns: list[str], artifacts: list[str]) -> list[str]:
    """直前の reset からの新規/変更ファイルのうち、test_patterns に一致せず、ビルド等の生成物でもないもの。"""
    return [
        path for _status, path in _changed_paths(worktree)
        if not is_test_file(path, test_patterns) and path not in artifacts
    ]


def _new_test_files(worktree: Path, test_patterns: list[str]) -> dict[str, str]:
    """
    直前の reset からの新規/変更ファイルのうち、test_patterns にマッチするものを
    パス→内容の辞書で返す（LLMAdapter.generate_test が worktree に書き込んだファイルの検出）。
    """
    files: dict[str, str] = {}
    for _status, path in _changed_paths(worktree):
        if not is_test_file(path, test_patterns):
            continue
        try:
            files[path] = (worktree / path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
    return files


def _changed_test_files(worktree: Path, test_patterns: list[str]) -> list[GeneratedTestFile]:
    """
    生成テストのために作成・変更されたテストファイルを、内容と fix コミットからの差分つきで返す。
    test_patterns に一致しないファイルの変更は含めない（_judge_attempt の差分検査で棄却する）。
    """
    files: list[GeneratedTestFile] = []
    for status, path in _changed_paths(worktree):
        if not is_test_file(path, test_patterns):
            continue
        try:
            content = (worktree / path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        added = status in ("??", "A", "AM")
        cmd = ["git", "diff", "--no-index", "--", "/dev/null", path] if added else ["git", "diff", "HEAD", "--", path]
        diff = subprocess.run(
            cmd, cwd=worktree, capture_output=True, text=True, encoding="utf-8", errors="replace",
        ).stdout
        files.append(GeneratedTestFile(
            path=path, change=FILE_ADDED if added else FILE_MODIFIED, content=content, diff=diff,
        ))
    return files


def _case_names(result: TestRunResult) -> list[str]:
    """テストケースの識別子（TestCaseResult.key）を出現順・重複なしで返す。"""
    return list(dict.fromkeys(tc.key for tc in result.test_cases))


def _flipped(fix_result: TestRunResult, buggy_result: TestRunResult) -> list[str]:
    """fix で PASS・バグ状態で FAIL だったケースの識別子（どちらかにケース単位の結果が無ければ空）。"""
    if not fix_result.test_cases or not buggy_result.test_cases:
        return []
    fix_passed = {tc.key for tc in fix_result.test_cases if tc.passed}
    return [k for k in _case_names(buggy_result) if k in fix_passed and not _case_passed(buggy_result, k)]


def _with_repeats(result: ValidationResult, flaky: list[str], runs: int) -> ValidationResult:
    """繰り返し実行の結果（回数・除外したフレーキーなテスト）を ValidationResult に残す。"""
    if not flaky:
        return replace(result, repeats=runs, flaky_tests=[])
    note = f"flaky test(s) excluded after {runs} runs: {', '.join(flaky[:10])}" + (" ..." if len(flaky) > 10 else "")
    return replace(
        result, repeats=runs, flaky_tests=flaky, detail="\n".join(x for x in (result.detail, note) if x),
    )


def _case_passed(result: TestRunResult, key: str) -> bool:
    """key のケースがすべて PASS か（同じ識別子のケースが複数あれば1つでも FAIL なら False）。"""
    return all(tc.passed for tc in result.test_cases if tc.key == key)


def _short_name(case_name: str) -> str:
    """'<target>::path::to::test_name' や 'tests/x.py::test_name' から関数名部分を取り出す。"""
    return case_name.rsplit("::", 1)[-1].split("(", 1)[0].strip()


def _primary_file(files: list[GeneratedTestFile], case_names: list[str]) -> GeneratedTestFile:
    """
    生成テストの本体を含むファイルを選ぶ。生成ケースの名前を含むファイルを優先し、その中では
    新規ファイルを優先する。見つからなければ新規ファイル、それも無ければ最初のファイル。
    """
    names = [_short_name(n) for n in case_names]

    def rank(f: GeneratedTestFile) -> tuple[int, int]:
        has_case = any(n and n in f.content for n in names)
        return (0 if has_case else 1, 0 if f.change == FILE_ADDED else 1)

    return min(files, key=rank)


def _build_generated_test(
    judgement: AttemptJudgement, language: str, provider: str, model: str, attempts: int,
) -> GeneratedTestInfo:
    primary = _primary_file(judgement.files, judgement.case_names)
    return GeneratedTestInfo(
        file_path=primary.path,
        function_name=_short_name(judgement.case_names[0]) if judgement.case_names else None,
        source_code=primary.content,
        framework=language,
        provider=provider,
        model=model,
        attempts=attempts,
        confirmed=True,
        generated_at=datetime.now(timezone.utc),
        files=judgement.files,
        case_names=judgement.case_names,
        reproducing_cases=judgement.reproducing_cases,
        flaky_cases=judgement.flaky_cases,
        buggy_outcome=judgement.buggy_outcome,
    )


def _review(
    llm: LLMAdapter, task: TestGenerationTask, judgement: AttemptJudgement, bug_id: str, attempt: int,
) -> tuple[TestReviewInfo | None, AttemptJudgement]:
    """
    機械的に確認できた生成テストを LLM にレビューさせる。不自然と判定されたら、judgement を
    reason=review の不採用に置き換えて返す。レビュー自体が失敗したら、確認済みのテストを捨てずに
    採用する（review は None。警告を出す）。
    """
    request = TestReviewRequest(
        test_diff="".join(f.diff for f in judgement.files),
        reproducing_cases=judgement.reproducing_cases or judgement.case_names,
        failure_output=judgement.failure_output,
    )
    try:
        verdict = llm.review_test(task, request)
    except Exception as e:
        logger.warning(f"  [{bug_id}] attempt {attempt}: test review failed, accepting unreviewed: {e}")
        return None, judgement
    info = TestReviewInfo(
        acceptable=verdict.acceptable,
        problems=verdict.problems,
        explanation=verdict.explanation,
        provider=llm.provider,
        model=verdict.model,
        reviewed_at=datetime.now(timezone.utc),
    )
    if verdict.acceptable:
        logger.info(f"  [{bug_id}] review: accepted: {verdict.explanation}")
        return info, judgement
    logger.info(f"  [{bug_id}] attempt {attempt}: review rejected ({', '.join(verdict.problems)}): {verdict.explanation}")
    rejected = replace(
        judgement,
        confirmed=False,
        reason=REASON_REVIEW,
        feedback=(
            "The generated test passed against the fix and failed with the fix reverted, but a review "
            "rejected it as not a meaningful regression test for this bug "
            f"(problems: {', '.join(verdict.problems)}).\n"
            f"Reviewer's assessment: {verdict.explanation}\n"
            + (f"What to change: {verdict.feedback}\n" if verdict.feedback else "")
            + "Write a different test that exercises the reported defect through observable behaviour."
        ),
    )
    return info, rejected


def _failure_excerpt(result: TestRunResult, cases: list[str], limit: int = 3000) -> str:
    """
    バグ状態の実行出力から、cases の失敗の様子を抜き出す。cargo test の "---- <name> stdout ----" の
    ブロックがあればそれを、無ければ（他の言語等）ケース名が最後に現れた位置の前後を使う。
    """
    text = f"{result.stdout}\n{result.stderr}"
    parts: list[str] = []
    for case in cases:
        name = _short_name(case)
        if not name:
            continue
        m = re.search(r"^---- (?:\S*::)?" + re.escape(name) + r" stdout ----$", text, re.MULTILINE)
        if m:
            rest = text[m.end():]
            end = re.search(r"^(?:---- |failures:$|test result:)", rest, re.MULTILINE)
            parts.append(text[m.start():m.end() + (end.start() if end else len(rest))].strip())
            continue
        idx = text.rfind(name)
        if idx >= 0:
            parts.append(text[max(0, idx - 500):idx + 1500].strip())
    return "\n\n".join(parts)[:limit]


def _run_output_excerpt(result: TestRunResult) -> str:
    return f"stdout:\n{result.stdout[-2000:]}\nstderr:\n{result.stderr[-2000:]}"


# ---------------------------------------------------------------------------
# 既存テストの同時検証（validate_with_generated_test 用）
# ---------------------------------------------------------------------------

def _without_cases(result: TestRunResult, names: set[str]) -> TestRunResult:
    """
    names のケース（生成テストのケース）を除いた結果。全体の passed も残りのケースから決め直す
    （既存テストのケースが1件も無ければ「落ちた既存テストは無い」ので True）。
    """
    cases = [tc for tc in result.test_cases if tc.key not in names]
    return replace(result, test_cases=cases, passed=all(tc.passed for tc in cases))


def _combined_existing_validation(
    fix_result: TestRunResult, buggy_result: TestRunResult, generated: set[str],
) -> ValidationResult | None:
    """
    生成テスト込みの fix/buggy 実行結果から、既存テストだけの検証結果（validate() 相当）を作る。
    生成テストのケース（generated、完全一致）を両方の結果から除いて _is_valid() で判定する。
    生成テストのケースを切り分けられない場合は None（呼び出し側で別途 validate する）。

    buggy 側でケース単位の結果が取れない（逆パッチでビルドが壊れた等）ときは、validate() と
    同じく全体結果へのフォールバックになる。
    """
    if not generated or not any(tc.key in generated for tc in fix_result.test_cases):
        return None
    if buggy_result.test_cases and not any(tc.key in generated for tc in buggy_result.test_cases):
        return None
    fix_existing = _without_cases(fix_result, generated)
    buggy_existing = _without_cases(buggy_result, generated) if buggy_result.test_cases else buggy_result
    return ValidationResult(
        status=_VALID if _is_valid(fix_existing, buggy_existing) else _INVALID,
        fix_result=fix_existing,
        buggy_result=buggy_existing,
    )
