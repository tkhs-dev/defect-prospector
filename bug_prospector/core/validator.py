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
import re
import subprocess
import time
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

import git

from ..adapters.language import get_language_adapter
from ..adapters.llm.base import LLMAdapter, TestGenerationTask
from ..config import LanguageConfig, ValidationConfig
from .models.record import (
    BASELINE_BROKEN,
    PATCH_FAILED,
    SETUP_FAILED,
    SKIPPED,
    ERROR,
    GeneratedTestInfo,
    TestRunResult,
    ValidationResult,
)
from .patch import apply_reverse_patch, is_test_file, split_diff

logger = logging.getLogger(__name__)

_VALID = "valid"
_INVALID = "invalid"

# 生成テストファイルからテスト関数/メソッド名を抽出する言語別パターン（ベストエフォート）。
_TEST_NAME_PATTERNS: dict[str, re.Pattern[str]] = {
    "rust": re.compile(r'^\s*(?:pub\s+)?(?:async\s+)?fn\s+(\w+)\s*\(', re.MULTILINE),
    "python": re.compile(r'^\s*(?:async\s+)?def\s+(test_\w+)\s*\(', re.MULTILINE),
    "java": re.compile(r'\bvoid\s+(\w+)\s*\(\s*\)'),
}


@dataclass
class GenerationAttemptResult:
    """LLMによる再現テスト生成の試行結果（doc/test-generation.md 6.3節）。"""
    confirmed: bool
    generated_test: GeneratedTestInfo | None = None
    attempts: int = 0
    last_feedback: str = ""
    # existing_diff を渡したときの既存テストの検証結果（validate() と同じ意味）
    existing_validation: ValidationResult | None = None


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
    """
    if fix_result.test_cases and buggy_result.test_cases:
        fix_passed = {tc.name for tc in fix_result.test_cases if tc.passed}
        buggy_failed = {tc.name for tc in buggy_result.test_cases if not tc.passed}
        return bool(fix_passed & buggy_failed)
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
    ) -> ValidationResult:
        """
        fix_ref のスナップショットに逆パッチを当ててテストを実行し、
        FAIL→PASS が確認できたら status="valid" を返す。
        """
        if not self._val.enabled:
            return ValidationResult(status=SKIPPED)

        repo = git.Repo(repo_path)
        worktree, created_temp = self._acquire_worktree(repo, fix_ref)

        try:
            # --- 環境セットアップ ---
            ok, err = self._run_setup(worktree)
            if not ok:
                logger.warning(f"  setup failed: {err[:300]}")
                return ValidationResult(status=SETUP_FAILED)
            return self._validate_in_worktree(worktree, fix_ref, unified_diff, bug_id)

        except Exception as e:
            logger.exception(f"Validation error: {e}")
            return ValidationResult(status=ERROR)

        finally:
            self._release_worktree(repo, worktree, fix_ref, created_temp)

    def _validate_in_worktree(
        self, worktree: Path, fix_ref: str, unified_diff: str, bug_id: str | None,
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

        # 逆パッチ前から壊れているなら、比較しても「テストが反応しない」証拠にならない
        if _baseline_broken(fix_result):
            logger.warning(
                f"  baseline broken: no test ran at the fix commit (exit={fix_result.exit_code}); "
                "skipping reverse patch"
            )
            _log_run_output("fix (baseline)", fix_result)
            return ValidationResult(status=BASELINE_BROKEN, fix_result=fix_result)

        # --- リバースパッチ適用 ---
        patch_save_path = self._patch_save_path(bug_id, fix_ref)
        ok, err = apply_reverse_patch(worktree, self._patch_target(unified_diff), save_path=patch_save_path)
        if not ok:
            logger.warning(f"  reverse patch failed: {err[:300]}")
            return ValidationResult(status=PATCH_FAILED, fix_result=fix_result)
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

        return ValidationResult(
            status=_VALID if _is_valid(fix_result, buggy_result) else _INVALID,
            fix_result=fix_result,
            buggy_result=buggy_result,
        )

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
    ) -> GenerationAttemptResult:
        """
        LLMAdapter で再現テストを生成し、fix:PASS / buggy:FAIL を機械的に確認する
        （doc/test-generation.md 6.3節）。confirmed に至るまで最大 max_attempts 回試行する。

        existing_diff（fix.diff 全体）を渡すと、既存テストの検証（validate() 相当）も同時に行い
        結果を existing_validation に入れる。生成テストの fix/buggy 実行は既存テストも含めて
        テストスイート全体を走らせるので、その結果から生成テストのケースを除いて判定する
        （_combined_existing_validation）。同時判定できる試行が無かった場合だけ、最後に生成テスト
        抜きの worktree で既存テストを別途検証する。
        """
        repo = git.Repo(repo_path)
        worktree, created_temp = self._acquire_worktree(repo, fix_ref)
        lang_adapter = self._lang_adapter
        want_existing = existing_diff is not None
        # 同時判定できるのは、既存テストの検証と逆パッチ対象が同じ（＝ソース差分）ときだけ
        can_combine = want_existing and self._patch_target(existing_diff).strip() == source_diff.strip()
        existing: ValidationResult | None = None

        try:
            ok, err = self._run_setup(worktree)
            if not ok:
                logger.warning(f"  [{bug_id}] generated-test setup failed: {err[:300]}")
                return GenerationAttemptResult(
                    confirmed=False, attempts=0, last_feedback=err,
                    existing_validation=ValidationResult(status=SETUP_FAILED) if want_existing else None,
                )

            # 生成前に素の fix 状態で一度流し、環境が成立しているか確かめる。壊れていれば
            # 生成テストが通ることはないので、LLM呼び出しを使い切る前に打ち切る
            baseline = self._run_tests(worktree)
            if lang_adapter:
                baseline.test_cases = lang_adapter.parse_test_output(baseline.stdout, baseline.stderr)
            if _baseline_broken(baseline):
                logger.warning(
                    f"  [{bug_id}] baseline broken: no test ran at the fix commit "
                    f"(exit={baseline.exit_code}); skipping test generation"
                )
                _log_run_output(f"{bug_id} fix (baseline)", baseline)
                return GenerationAttemptResult(
                    confirmed=False, attempts=0,
                    last_feedback=_tail(baseline.stderr or baseline.stdout),
                    existing_validation=(
                        ValidationResult(status=BASELINE_BROKEN, fix_result=baseline)
                        if want_existing else None
                    ),
                )

            result = self._generation_loop(
                worktree, fix_ref, source_diff, llm, task, bug_id, max_attempts, lang_adapter,
                combine=can_combine,
            )
            existing = result.existing_validation
            if want_existing and existing is None:
                logger.debug(f"  [{bug_id}] validating existing tests separately")
                self._reset_worktree(worktree, fix_ref)
                existing = self._validate_in_worktree(worktree, fix_ref, existing_diff, bug_id)
            result.existing_validation = existing
            return result

        except Exception as e:
            logger.exception(f"  [{bug_id}] generated-test validation error: {e}")
            return GenerationAttemptResult(
                confirmed=False, last_feedback=str(e),
                existing_validation=existing if existing else (ValidationResult(status=ERROR) if want_existing else None),
            )

        finally:
            self._release_worktree(repo, worktree, fix_ref, created_temp)

    def _generation_loop(
        self,
        worktree: Path,
        fix_ref: str,
        source_diff: str,
        llm: LLMAdapter,
        task: TestGenerationTask,
        bug_id: str,
        max_attempts: int,
        lang_adapter,
        combine: bool,
    ) -> GenerationAttemptResult:
        """生成→fix実行→逆パッチ→buggy実行の試行ループ。combine なら既存テストの判定も拾う。"""
        feedback: str | None = None
        existing: ValidationResult | None = None
        for attempt in range(1, max_attempts + 1):
            try:
                model = llm.generate_test(worktree, task, feedback)
            except Exception as e:
                logger.warning(f"  [{bug_id}] attempt {attempt}: generation failed: {e}")
                feedback = f"Test generation failed: {e}"
                self._reset_worktree(worktree, fix_ref)
                continue

            new_files = _new_test_files(worktree, task.test_patterns)
            if not new_files:
                logger.debug(f"  [{bug_id}] attempt {attempt}: no new test file matching test_patterns")
                feedback = (
                    "No new or modified file matching one of these patterns was found: "
                    f"{task.test_patterns}"
                )
                self._reset_worktree(worktree, fix_ref)
                continue

            combined_source = "\n".join(new_files.values())
            candidates = _extract_test_names(combined_source, task.language)

            # --- fix状態: 生成テストがPASSすること ---
            fix_result = self._run_tests(worktree)
            if lang_adapter:
                fix_result.test_cases = lang_adapter.parse_test_output(fix_result.stdout, fix_result.stderr)
            if not _generated_test_outcome(fix_result, candidates, want_passed=True):
                logger.debug(f"  [{bug_id}] attempt {attempt}: generated test did not pass at fix state")
                feedback = (
                    "The generated test did not pass when run against the FIX commit "
                    "(it should pass here, since the bug is already fixed).\n"
                    f"stdout:\n{fix_result.stdout[-2000:]}\nstderr:\n{fix_result.stderr[-2000:]}"
                )
                self._reset_worktree(worktree, fix_ref)
                continue

            # --- buggy状態: ソース差分のみ逆パッチして生成テストがFAILすること ---
            ok, err = apply_reverse_patch(worktree, source_diff)
            if not ok:
                logger.debug(f"  [{bug_id}] attempt {attempt}: reverse patch failed: {err[:300]}")
                feedback = f"Reverse-applying the fix's source diff failed:\n{err[:1000]}"
                if combine and existing is None and _separable(fix_result, candidates):
                    # 既存テストの検証でも同じ逆パッチが失敗する
                    existing = ValidationResult(
                        status=PATCH_FAILED, fix_result=_without_cases(fix_result, candidates),
                    )
                self._reset_worktree(worktree, fix_ref)
                continue

            buggy_result = self._run_tests(worktree)
            if lang_adapter:
                buggy_result.test_cases = lang_adapter.parse_test_output(buggy_result.stdout, buggy_result.stderr)

            if combine and existing is None:
                existing = _combined_existing_validation(fix_result, buggy_result, candidates)

            if _generated_test_outcome(buggy_result, candidates, want_passed=False):
                file_path, source_code = next(iter(new_files.items()))
                generated = GeneratedTestInfo(
                    file_path=file_path,
                    function_name=candidates[0] if candidates else None,
                    source_code=source_code,
                    framework=task.language,
                    provider=llm.provider,
                    model=model,
                    attempts=attempt,
                    confirmed=True,
                    generated_at=datetime.now(timezone.utc),
                )
                logger.info(f"  [{bug_id}] generated test confirmed ({attempt} attempt(s))")
                return GenerationAttemptResult(
                    confirmed=True, generated_test=generated, attempts=attempt, existing_validation=existing,
                )

            logger.debug(f"  [{bug_id}] attempt {attempt}: generated test did not fail at buggy state")
            feedback = (
                "The generated test passed against the FIX commit but did NOT fail when "
                "the fix's source changes were reverted (it should fail here, to "
                "demonstrate it reproduces the bug).\n"
                f"stdout:\n{buggy_result.stdout[-2000:]}\nstderr:\n{buggy_result.stderr[-2000:]}"
            )
            self._reset_worktree(worktree, fix_ref)

        return GenerationAttemptResult(
            confirmed=False, attempts=max_attempts, last_feedback=feedback or "", existing_validation=existing,
        )

    # ------------------------------------------------------------------
    # private
    # ------------------------------------------------------------------

    def _acquire_worktree(self, repo: git.Repo, fix_ref: str) -> tuple[Path, bool]:
        """fix_ref のスナップショットを持つworktreeを用意する。Returns: (worktree, created_temp)。"""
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
            return worktree, False

        worktree = Path(repo.working_dir).parent / f"{Path(repo.working_dir).name}-validate-{uuid.uuid4().hex[:8]}"
        logger.debug(f"Creating temp worktree at {worktree} for {fix_ref[:8]}")
        repo.git.worktree("add", str(worktree), fix_ref)
        return worktree, True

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
                r = subprocess.run(
                    cmd, shell=True, cwd=cwd, encoding="utf-8", errors="replace",
                    capture_output=True, text=True, timeout=300,
                )
            except subprocess.TimeoutExpired:
                logger.warning(f"  setup command timed out: {cmd}")
                return False, "setup command timed out"
            _log_command_output(f"setup: {cmd}", r.returncode, r.stdout, r.stderr)
            if r.returncode != 0:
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
                r = subprocess.run(
                    cmd, shell=True, cwd=cwd, encoding="utf-8", errors="replace",
                    capture_output=True, text=True, timeout=300,
                )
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
        start = time.monotonic()
        try:
            r = subprocess.run(
                self._lang.test_command, shell=True, cwd=cwd,
                encoding="utf-8", errors="replace",
                capture_output=True, text=True,
                timeout=self._lang.test_timeout,
            )
            duration = time.monotonic() - start
            if log_path is not None:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                log_path.write_text(
                    f"exit_code: {r.returncode}  duration: {duration:.1f}s\n"
                    f"=== stdout ===\n{r.stdout}\n"
                    f"=== stderr ===\n{r.stderr}",
                    encoding="utf-8",
                )
                logger.debug(f"  test output saved: {log_path}")
            # save_test_output の有無に関わらず、全出力をログファイルにも残す
            _log_command_output(
                f"test run: {self._lang.test_command} at {cwd} ({duration:.1f}s)",
                r.returncode, r.stdout, r.stderr,
            )
            return TestRunResult(
                passed=r.returncode == 0,
                exit_code=r.returncode,
                stdout=r.stdout,
                stderr=r.stderr,
                duration_seconds=duration,
            )
        except subprocess.TimeoutExpired:
            return TestRunResult(
                passed=False,
                exit_code=-1,
                stderr="[test run timed out]",
                duration_seconds=self._lang.test_timeout,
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
# 生成テストの検出・結果判定（validate_with_generated_test 用）
# ---------------------------------------------------------------------------

def _new_test_files(worktree: Path, test_patterns: list[str]) -> dict[str, str]:
    """
    直前の reset からの新規/変更ファイルのうち、test_patterns にマッチするものを
    パス→内容の辞書で返す（LLMAdapter.generate_test が worktree に書き込んだファイルの検出）。
    """
    result = subprocess.run(
        # --untracked-files=all: 新規ディレクトリを "?? dir/" に畳まず個々のファイルを列挙させる
        ["git", "status", "--porcelain", "--untracked-files=all"],
        cwd=worktree, capture_output=True, text=True,
        encoding="utf-8", errors="replace",
    )
    files: dict[str, str] = {}
    for line in result.stdout.splitlines():
        if len(line) < 4:
            continue
        status, path = line[:2].strip(), line[3:].strip()
        if status not in ("??", "A", "M", "AM", "MM"):
            continue
        if not is_test_file(path, test_patterns):
            continue
        try:
            files[path] = (worktree / path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
    return files


def _extract_test_names(source_code: str, language: str) -> list[str]:
    """生成されたテストファイルの内容からテスト関数/メソッド名を抽出する（ベストエフォート）。"""
    pattern = _TEST_NAME_PATTERNS.get(language.lower())
    if pattern is None:
        return []
    return pattern.findall(source_code)


def _generated_test_outcome(result: TestRunResult, candidates: list[str], want_passed: bool) -> bool:
    """
    生成テストが期待どおりの結果（want_passed）だったかを判定する。
    ケース単位の結果があり、candidates のいずれかの名前にマッチするテストが見つかれば
    そのテスト単体の結果で判定する。見つからなければ全体結果にフォールバックする。
    """
    if candidates and result.test_cases:
        matched = {tc.name for tc in result.test_cases if tc.passed == want_passed}
        if any(any(c in name for name in matched) for c in candidates):
            return True
        other = {tc.name for tc in result.test_cases if tc.passed != want_passed}
        if any(any(c in name for name in other) for c in candidates):
            return False
    return result.passed == want_passed


# ---------------------------------------------------------------------------
# 既存テストの同時検証（validate_with_generated_test 用）
# ---------------------------------------------------------------------------

def _is_generated_case(name: str, candidates: list[str]) -> bool:
    return any(c in name for c in candidates)


def _separable(result: TestRunResult, candidates: list[str]) -> bool:
    """
    テスト実行結果から生成テストのケースを切り分けられるか。ケース単位の結果があり、
    生成テストのケースがその中に見つかる（＝生成テストがビルドされ実行された）ことが条件。
    """
    return bool(candidates) and any(_is_generated_case(tc.name, candidates) for tc in result.test_cases)


def _without_cases(result: TestRunResult, candidates: list[str]) -> TestRunResult:
    """
    生成テストのケースを除いた結果。全体の passed も残りのケースから決め直す
    （既存テストのケースが1件も無ければ「落ちた既存テストは無い」ので True）。
    """
    cases = [tc for tc in result.test_cases if not _is_generated_case(tc.name, candidates)]
    return replace(result, test_cases=cases, passed=all(tc.passed for tc in cases))


def _combined_existing_validation(
    fix_result: TestRunResult, buggy_result: TestRunResult, candidates: list[str],
) -> ValidationResult | None:
    """
    生成テスト込みの fix/buggy 実行結果から、既存テストだけの検証結果（validate() 相当）を作る。
    生成テストのケースを切り分けられない場合は None（呼び出し側で別途 validate する）。

    buggy 側でケース単位の結果が取れない（逆パッチでビルドが壊れた等）ときは、validate() と
    同じく全体結果へのフォールバックになる。ビルドが壊れていれば生成テストの有無に関係なく
    全体 FAIL なので、validate() 単独の場合と同じ判定になる。ただしケースは取れていて
    生成テストだけが落ちている場合は、生成テストを除いた結果で判定する。
    """
    if not _separable(fix_result, candidates):
        return None
    fix_existing = _without_cases(fix_result, candidates)
    if buggy_result.test_cases and not _separable(buggy_result, candidates):
        return None
    buggy_existing = _without_cases(buggy_result, candidates) if buggy_result.test_cases else buggy_result
    return ValidationResult(
        status=_VALID if _is_valid(fix_existing, buggy_existing) else _INVALID,
        fix_result=fix_existing,
        buggy_result=buggy_existing,
    )
