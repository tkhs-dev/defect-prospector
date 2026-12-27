"""
バグ修正に対し、LLMで再現テストを合成する（doc/test-generation.md）。

対象: バグ修正と判定された全レコード（not_bug / fix_rejected 以外）。修正に同梱されていたテストの
有無は問わず、同梱テストがあれば reproduction.existing_test（nullable）に別途保持する。

実行経路は2つ（llm.generate_on_collect）:
  - collect（既定）: bp collect の中で、レコードごとに既存テストの検証と同じ流れで生成し、既存テストと
    生成テストを同じテスト実行で検証する（TestGenerator.process(with_existing=True)）。生成に失敗した
    レコードは既存テストの検証結果だけを持ち、reproduction.generation.status=failed 等で記録される。
  - generate-tests: bp collect は既存テストの検証だけ行い、後から bp generate-tests で生成する
    （TestGenerator.run）。既存テストと生成テストの検証は別々のテスト実行になる。

llm.screening が true なら、生成の前にLLMへ「テストで再現可能か」を尋ね、不可能と答えたレコードは
生成しない（判定結果は reproduction.testability に保存し、以降の実行でも対象外のままにする）。
"""
from __future__ import annotations

import json
import logging
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from ..adapters.llm.base import LLMAdapter, TestGenerationTask
from ..config import LanguageConfig, LLMConfig
from .models.record import (
    BUGGY_BUILD_FAILED,
    BugRecord,
    ERROR,
    ExistingTestInfo,
    FIX_REJECTED,
    GEN_CONFIRMED,
    GEN_ERROR,
    GEN_FAILED,
    GEN_NOT_TESTABLE,
    GenerationInfo,
    LLM_VALID,
    NOT_BUG,
    TestabilityInfo,
    VALID,
    ValidationResult,
)
from .patch import diff_files, split_diff
from .storage import Storage
from .validator import NO_CHANGED_PACKAGE_TESTED, Validator

logger = logging.getLogger(__name__)

# バグ修正ではないため生成対象にしない validation.status
_EXCLUDED_STATUSES = {NOT_BUG, FIX_REJECTED}

# バグ修正ではあるが、今の生成方式では確認できる見込みが無いため既定で対象にしない validation.status。
# buggy_build_failed: 修正に同梱されたテストがバグ状態でコンパイルできず、同じビルドに入る生成テストも
# 実行されない（2026-12 の再生成で 0/19 件）。include_buggy_build_failed=True で対象に戻せる
_DEFERRED_STATUSES = {BUGGY_BUILD_FAILED}

# reproduction.generation.detail に残す最後のフィードバックの文字数上限
_DETAIL_LIMIT = 2000

# reproduction.generation.route の値
ROUTE_COLLECT = "collect"
ROUTE_GENERATE_TESTS = "generate-tests"

# process() が screen_only で判定だけして終えたときの戻り値
SCREENED = "screened"


def extract_existing_test(fix_diff: str, test_patterns: list[str]) -> ExistingTestInfo | None:
    """fix.diff のテストファイル差分を取り出す。同梱テストが無ければ None。"""
    _, test_diff = split_diff(fix_diff, test_patterns)
    if not test_diff.strip():
        return None
    return ExistingTestInfo(diff=test_diff, files=diff_files(test_diff))


def attach_existing_test(record: BugRecord, test_patterns: list[str]) -> bool:
    """
    record.reproduction.existing_test を fix.diff から設定する（未設定のときのみ）。
    Returns: 値を設定した（＝保存し直す必要がある）かどうか。
    """
    if record.reproduction.existing_test is not None:
        return False
    existing = extract_existing_test(record.fix.diff, test_patterns)
    if existing is None:
        return False
    record.reproduction.existing_test = existing
    return True


def is_candidate(
    record: BugRecord, retry_failed: bool = False, include_buggy_build_failed: bool = False,
    regenerate_style: str | None = None,
) -> bool:
    """
    record が bp generate-tests の対象かどうかを判定する（doc/test-generation.md 3節）。

    同梱テストの有無・同梱テストでの検証結果に関わらず、バグ修正と判定されたレコードは
    すべて対象（生成テストが confirmed になるまで）。ただし、max_attempts 回試行して確認できなかった
    （reproduction.generation.status=failed の）レコードは retry_failed=True のときだけ対象にする。
    判定失敗・セットアップ失敗等の error は毎回再挑戦する。
    validation.status=buggy_build_failed のレコードは include_buggy_build_failed=True のときだけ対象にする
    （_DEFERRED_STATUSES）。
    修正で変更したパッケージがすべてテストコマンドの対象外のレコードは対象にしない（tests_not_run_for_change）。

    regenerate_style を与えると、別のプロンプト形式（prompt_style）で生成したレコードを、その形式で
    生成し直す対象にする（bp generate-tests --regenerate）。対象は、確認済みの生成テストを別の形式で
    作ったものと、別の形式で試して failed になったもの。まだ生成していないレコードは含めない。
    この形式で試して failed になったものは retry_failed=True のときだけ、error になったものは毎回対象にする
    （確認済みのレコードが生成し直しに失敗したら、元の生成テストを残すので、途中で止めても同じ指定で再開できる）。
    """
    if not record.repository.buggy_commit or not record.repository.fix_commit:
        return False
    if record.reproduction.testability and not record.reproduction.testability.testable:
        return False
    gen = record.reproduction.generation
    generated = record.reproduction.generated_test
    confirmed = bool(generated and generated.confirmed)
    if regenerate_style is None:
        if confirmed:
            return False
        if gen is not None and gen.status == GEN_FAILED and not retry_failed:
            return False
    elif confirmed:
        if generated.prompt_style == regenerate_style:
            return False
        if gen is not None and gen.prompt_style == regenerate_style and gen.status == GEN_FAILED and not retry_failed:
            return False
    else:
        if gen is None:
            return False
        if gen.prompt_style != regenerate_style:
            if gen.status != GEN_FAILED:
                return False
        elif gen.status == GEN_FAILED:
            if not retry_failed:
                return False
        elif gen.status != GEN_ERROR:
            return False
    status = record.validation.status if record.validation else "skipped"
    if status in _DEFERRED_STATUSES and not include_buggy_build_failed:
        return False
    if tests_not_run_for_change(record):
        return False
    return status not in _EXCLUDED_STATUSES


def tests_not_run_for_change(record: BugRecord) -> bool:
    """
    修正で変更したパッケージがすべてテストコマンドの対象外（nushell の --exclude nu_plugin_polars 等）。
    再現テストを書いても実行されず確認できないので、生成の対象にしない。
    """
    v = record.validation
    return v is not None and NO_CHANGED_PACKAGE_TESTED in (v.detail or "")


class TestGenerator:
    """
    1レコード分の「生成可否の判定→生成→機械的確認」（process）と、bp generate-tests 用の
    候補レコードの一括処理（run）を行うオーケストレーター。
    """

    def __init__(
        self,
        storage: Storage | None,
        validator: Validator,
        llm: LLMAdapter,
        llm_config: LLMConfig,
        lang_config: LanguageConfig,
    ) -> None:
        self._storage = storage  # run() でだけ使う（process() は保存しない）
        self._validator = validator
        self._llm = llm
        self._llm_config = llm_config
        self._lang = lang_config
        self.outcomes: dict[str, tuple[bool, int]] = {}

    def process(
        self,
        repo_path: Path,
        record: BugRecord,
        with_existing: bool,
        route: str,
        screen_only: bool = False,
    ) -> str:
        """
        record について生成可否の判定・再現テスト生成・確認を行い、結果を record に書き込む（保存はしない）。

        with_existing=True のときは既存テストの検証も行い record.validation を上書きする。可能なら
        生成テストと同じテスト実行で判定し、生成しない／できなかった場合は既存テストだけを検証する。

        Returns: reproduction.generation.status（GEN_*）。screen_only で判定だけした場合は SCREENED
        （判定失敗なら GEN_ERROR、再現不可能なら GEN_NOT_TESTABLE。いずれも generation は書かない）。
        """
        task = self._build_task(record)

        if self._llm_config.screening and record.reproduction.testability is None:
            error = self._screen(record, task)
            if error is not None:
                if screen_only:
                    return GEN_ERROR
                return self._give_up(repo_path, record, with_existing, route, GEN_ERROR, error)
        testability = record.reproduction.testability
        if testability is not None and not testability.testable:
            if screen_only:
                return GEN_NOT_TESTABLE
            return self._give_up(
                repo_path, record, with_existing, route, GEN_NOT_TESTABLE,
                f"screened as not testable ({testability.category})",
            )
        if screen_only:
            return SCREENED

        source_diff, _ = split_diff(record.fix.diff, self._lang.test_patterns)
        result = self._validator.validate_with_generated_test(
            repo_path=repo_path,
            fix_ref=record.fix.commit,
            source_diff=source_diff,
            llm=self._llm,
            task=task,
            bug_id=record.id,
            max_attempts=self._llm_config.max_attempts,
            existing_diff=record.fix.diff if with_existing else None,
            buggy_ref=record.repository.buggy_commit or None,
            review=self._llm_config.review_tests,
        )
        self.outcomes[record.id] = (result.confirmed, result.attempts)
        self._validator.apply_environment(record.reproduction.environment)

        if with_existing:
            record.validation = result.existing_validation or ValidationResult(status=ERROR)
            logger.info(f"  [{record.id}] existing tests: validation={record.validation.status}")

        prompt_style = self._llm_config.claude_code.prompt_style
        if result.confirmed:
            status = GEN_CONFIRMED
            if record.reproduction.generated_test is not None:
                # 生成テストを作り直したので、元のテストで測ったカバレッジ・ミューテーション解析の結果は使えない
                # （同梱テストの結果ごと捨て、次の bp coverage / bp mutation で測り直す）
                record.coverage = None
                record.mutation = None
            record.reproduction.generated_test = replace(result.generated_test, prompt_style=prompt_style)
            # 同梱テストでFAIL→PASSを確認済み（valid）のレコードは、そのステータスを保つ
            if record.validation is None:
                record.validation = ValidationResult(status=LLM_VALID)
            elif record.validation.status != VALID:
                record.validation = replace(record.validation, status=LLM_VALID)
            logger.info(f"  [{record.id}] generated test confirmed ({result.attempts} attempt(s))")
        else:
            # attempts=0 はセットアップ失敗・例外等で一度も生成させられなかったもの
            status = GEN_FAILED if result.attempts > 0 else GEN_ERROR
            logger.info(
                f"  [{record.id}] test generation {status} after {result.attempts} attempt(s)"
                + ("; validated with existing tests only" if with_existing else "")
            )
        record.reproduction.generation = GenerationInfo(
            status=status,
            attempts=result.attempts,
            detail="" if result.confirmed else result.last_feedback[-_DETAIL_LIMIT:],
            provider=self._llm.provider,
            attempted_at=datetime.now(timezone.utc),
            route=route,
            rejected_reviews=result.rejected_reviews,
            prompt_style=prompt_style,
        )
        return status

    def run(
        self,
        repo_path: Path,
        records: list[BugRecord],
        screen_only: bool = False,
        retry_failed: bool = False,
        include_buggy_build_failed: bool = False,
        regenerate: bool = False,
    ) -> tuple[int, int, int, int]:
        """
        bp generate-tests: 候補レコードごとに生成テストを作って確認し、保存する。既存テストの検証は
        行わない（collect 時の結果をそのまま残す）。screen_only=True のときは生成可否の判定だけ行う。
        regenerate=True のときは、別の prompt_style で生成したレコードを今の prompt_style で生成し直す
        （is_candidate の regenerate_style）。

        Returns: (confirmed, failed, skipped, excluded)
          failed:   生成に失敗した（failed / error）件数
          excluded: 生成可否の判定で「テストで再現不可能」とされ、生成対象から外した件数
        """
        assert self._storage is not None, "run() needs a Storage"
        confirmed = failed = skipped = excluded = 0
        self.outcomes = {}
        for record in records:
            # 既存レコードにも同梱テストの列を補完する（生成対象かどうかに関わらず）
            backfilled = attach_existing_test(record, self._lang.test_patterns)
            if not is_candidate(
                record, retry_failed=retry_failed, include_buggy_build_failed=include_buggy_build_failed,
                regenerate_style=self._llm_config.claude_code.prompt_style if regenerate else None,
            ):
                if backfilled:
                    self._storage.save(record)
                skipped += 1
                continue

            had_verdict = record.reproduction.testability is not None
            status = self.process(
                repo_path, record, with_existing=False, route=ROUTE_GENERATE_TESTS, screen_only=screen_only,
            )
            if status == GEN_CONFIRMED:
                confirmed += 1
            elif status in (GEN_FAILED, GEN_ERROR):
                failed += 1
            elif status == GEN_NOT_TESTABLE:
                excluded += 1

            if not screen_only:
                self._storage.save(record)
            elif backfilled or (not had_verdict and record.reproduction.testability is not None):
                # 判定だけの実行では、新たに得た判定結果だけを保存する（generation は書かない）
                self._storage.save(record)

        return confirmed, failed, skipped, excluded

    def _give_up(
        self, repo_path: Path, record: BugRecord, with_existing: bool, route: str, status: str, detail: str,
    ) -> str:
        """生成せずに終える。with_existing なら既存テストの検証だけ行う。"""
        if with_existing:
            record.validation = self._validator.validate(
                repo_path=repo_path, fix_ref=record.fix.commit, unified_diff=record.fix.diff, bug_id=record.id,
                buggy_ref=record.repository.buggy_commit or None,
            )
            self._validator.apply_environment(record.reproduction.environment)
            logger.info(f"  [{record.id}] existing tests only: validation={record.validation.status}")
        record.reproduction.generation = GenerationInfo(
            status=status,
            attempts=0,
            detail=detail[-_DETAIL_LIMIT:],
            provider=self._llm.provider,
            attempted_at=datetime.now(timezone.utc),
            route=route,
            prompt_style=self._llm_config.claude_code.prompt_style,
        )
        return status

    def _screen(self, record: BugRecord, task: TestGenerationTask) -> str | None:
        """LLMに生成可否を判定させ、結果を record に書き込む。判定に失敗したらその理由を返す。"""
        try:
            verdict = self._llm.assess_testability(task)
        except Exception as e:
            logger.warning(f"  [{record.id}] testability screening failed: {e}")
            return f"testability screening failed: {e}"
        record.reproduction.testability = TestabilityInfo(
            testable=verdict.testable,
            category=verdict.category,
            reason=verdict.reason,
            provider=self._llm.provider,
            model=verdict.model,
            assessed_at=datetime.now(timezone.utc),
        )
        label = "testable" if verdict.testable else f"NOT testable ({verdict.category})"
        logger.info(f"  [{record.id}] screening: {label}: {verdict.reason}")
        return None

    def _build_task(self, record: BugRecord) -> TestGenerationTask:
        source_diff, _ = split_diff(record.fix.diff, self._lang.test_patterns)
        limit = self._llm_config.max_context_chars
        return TestGenerationTask(
            issue_title=record.source.title,
            issue_body=_truncate(record.source.body or "", limit),
            source_diff=_truncate(source_diff, limit),
            test_patterns=self._lang.test_patterns,
            language=self._lang.type,
            test_command=self._lang.test_command,
            bug_id=record.id,
        )


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "\n... [truncated]"


def export_generated_tests(records: list[BugRecord], out_dir: Path) -> list[tuple[BugRecord, Path]]:
    """
    reproduction.generated_test を持つレコードのテストソースをファイルとして書き出す（bp export-tests）。

    出力: <out_dir>/<bug_id>/ に、作成・変更したテストファイルすべて（generated_test.files。旧データは
    主ファイルのみ）と meta.json。差分を持つデータでは、fix コミットに `git apply` で当てられる
    generated.patch も書き出す。
    Returns: 書き出した (レコード, 主ファイルのパス) のリスト。
    """
    exported: list[tuple[BugRecord, Path]] = []
    for record in records:
        g = record.reproduction.generated_test
        if g is None:
            continue
        bug_dir = out_dir / record.id
        contents = {f.path: f.content for f in g.files} or {g.file_path: g.source_code}
        contents.setdefault(g.file_path, g.source_code)
        for rel, content in contents.items():
            path = bug_dir / _safe_relative_path(rel)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        test_path = bug_dir / _safe_relative_path(g.file_path)
        patch = "".join(f.diff for f in g.files if f.diff)
        if patch:
            (bug_dir / "generated.patch").write_text(patch, encoding="utf-8")

        meta = {
            "bug_id": record.id,
            "issue_url": record.source.issue_url,
            "title": record.source.title,
            "buggy_commit": record.repository.buggy_commit,
            "fix_commit": record.repository.fix_commit,
            "validation_status": record.validation.status if record.validation else None,
            "file_path": g.file_path,
            "files": [{"path": f.path, "change": f.change} for f in g.files],
            "function_name": g.function_name,
            "case_names": g.case_names,
            "reproducing_cases": g.reproducing_cases,
            "buggy_outcome": g.buggy_outcome,
            "prompt_style": g.prompt_style,
            "framework": g.framework,
            "provider": g.provider,
            "model": g.model,
            "attempts": g.attempts,
            "confirmed": g.confirmed,
            "generated_at": g.generated_at.isoformat(),
        }
        (bug_dir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        exported.append((record, test_path))
    return exported


def _safe_relative_path(file_path: str) -> Path:
    """LLMが決めたパスが出力先ディレクトリの外を指さないよう、絶対パス・".."を取り除く。"""
    parts = [p for p in PurePosixPath(file_path.replace("\\", "/")).parts if p not in ("", ".", "..", "/")]
    parts = [p for p in parts if not p.endswith(":")]  # Windowsのドライブ指定（"C:"）
    return Path(*parts) if parts else Path("generated_test")
