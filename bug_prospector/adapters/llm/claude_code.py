"""
`claude -p`（Claude Code CLIの非対話/printモード）をサブプロセスとして呼び出すLLMAdapter実装。

Claude Code自身がRead/Write/Edit/Bash等のツールを持つエージェントであるため、worktreeを
カレントディレクトリとして起動し、自身のツールでリポジトリを探索してテストファイルを
直接書かせる（他のLLMAdapter実装のような「プロンプト→diffテキスト」という単純な往復はしない）。

フラグの組み合わせは claude-code 2.1.290 で実機確認済み（doc/test-generation.md 6.1.1節）:
  --restricted を付けないと、--allowedTools で Write を許可しても worktree 外への書き込みを
  防げない（Writeツール自体はcwd外にも書き込めてしまう）。--restricted は同時にBash等の
  コード実行系ツールを一旦すべて外すため、テスト実行に使う分だけ --tools で戻す。
"""
from __future__ import annotations

import json
import logging
import re
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from ...config import ClaudeCodeConfig
from ...core.process import run_command
from ...core.models.record import BUG_CATEGORIES, REVIEW_PROBLEMS, TESTABILITY_CATEGORIES
from .base import (
    BugVerdict,
    LLMAdapter,
    LLMUnavailableError,
    TestabilityVerdict,
    TestGenerationTask,
    TestReviewRequest,
    TestReviewVerdict,
)

logger = logging.getLogger(__name__)

# claude -p の出力のうち、ログインの期限切れ・認証失敗で LLM をまったく使えないことを示す文言
# （例: "Failed to authenticate: this login reached its time limit and cannot be renewed. Run /login"）
_AUTH_FAILURE = re.compile(
    r"Failed to authenticate|Invalid API key|Please run /login|Not logged in|OAuth token (?:has )?expired",
    re.IGNORECASE,
)

_TASK_PROMPT = """\
You are generating a regression test that reproduces a real, already-fixed bug \
in this repository, for an automated bug-dataset collection tool. The current \
working directory is a disposable git worktree checked out at the FIX commit \
(the bug is already fixed here).

{goal}
Requirements:
  - Put the new test in a path matching one of these patterns: {test_patterns}. \
    You may either add it to an existing test file or create a new file. If a new \
    file has to be registered to be compiled and run (e.g. a `mod` declaration in \
    the crate's test entry point when the project sets `autotests = false`), make \
    that minimal registration change as well.
  - Do not modify any file that does not match those patterns (no source changes).
  - Only ADD code. Do not delete, rewrite or reformat any existing test or line, \
    even whitespace, and do not leave backup or temporary files behind.
  - The test must exercise the behaviour by running the code. Do not read the \
    project's source files and check their text, and do not run a build tool (cargo, \
    pip, maven, ...) from inside the test (no nested builds of examples or other targets).
  - Test the bug itself, not an incidental detail of the fix (exact wording of an \
    unrelated message, Debug output, internal names).
  - Create and edit files with the Write/Edit tools. Shell redirection, heredocs \
    and scripts that write files are not permitted and will be denied.
  - Give the test a name that does not duplicate any existing test's name: the \
    new test is identified as the test case that newly appears in the test output.
  - Use only APIs that already exist before the fix. If the test does not even \
    compile against the pre-fix code, it does not demonstrate the bug.
  - Use the project's existing test framework and conventions (feel free to \
    read existing test files under the repository for style/imports/fixtures).
  - You may run the project's test command ({test_command}) to check your new \
    test passes here before finishing.

## Issue
Title: {issue_title}

{issue_body}

## Fix (source-only diff; any test changes from the original fix, if present, are omitted)
```diff
{source_diff}
```
"""

# prompt_style ごとの「何を書くか」の部分（_TASK_PROMPT の {goal}）。
# single: 再現テストを1つだけ書かせる（従来）。
# contrast: 再現ケースに加え、修正した条件の反対側・境界を確かめる対照ケースも書かせ、出力を厳密に比べさせる
#   （生成テストが条件の片側しか試さず、修正行の変異を見逃していたため。experiments/prompt-comparison/）。
_GOAL_SINGLE = """\
Write exactly one new test that:
  - would FAIL if the fix below were reverted (i.e. it reproduces the bug)
  - PASSES against the current (already-fixed) code in this working directory
"""

_GOAL_CONTRAST = """\
Write a small set of new test cases (typically 2-4) for this fix:
  - At least one case must reproduce the bug: it would FAIL if the fix below \
    were reverted and PASSES against the current (already-fixed) code in this \
    working directory.
  - Add contrast cases that pin the behaviour the fix must preserve: inputs on \
    the other side of each condition the fix changed (the case that does NOT \
    trigger the bug, the other option/variant/match arm the fix touches), and \
    values at the boundary of any changed comparison. These cases are expected \
    to pass both before and after the fix; they guard against a fix that is too \
    broad. Every case must still pass against the current code.

Before writing the tests, read the diff and list for yourself every condition, \
match arm, comparison and arithmetic expression the fix adds or changes, and \
which inputs take each side. Choose the cases from that list.

Assertions:
  - Assert the exact observable result (the full output, return value or error \
    kind), not just "contains"/"does not contain", `is_ok()`/`is_err()`, or \
    "did not panic".
  - Pick input values for which a different operator would give a different \
    result (avoid 0, 1 and 2 when the fix does arithmetic, e.g. 2+2 == 2*2), and \
    test comparisons at the exact boundary (e.g. len == limit).
  - Keep every case deterministic and fast, and do not duplicate cases that \
    existing tests already cover. Each case is a separate test function.
"""

PROMPT_STYLES = {"single": _GOAL_SINGLE, "contrast": _GOAL_CONTRAST}

_FEEDBACK_SUFFIX = """

## Previous attempt failed
{feedback}

Revise the test file and try again. You may edit the file you created previously.
"""

# Rust向け: RUG (Cheng et al., "Turbo LLM for Rust Unit Test Generation") の核心アイデア
# ――型依存をノード単位に分解し、各ステップをコンパイラで検証してから積み上げる――を
# プロンプトでの指示として移植したもの（doc/rug-integration-note.md 参照）。
# 専用の型依存グラフ(MIRコンパイラプラグイン)は作らず、Claude Code自身のRead/Grep/Globと
# `cargo check`での自己検証に置き換えている。
_RUST_BOTTOM_UP_ADDENDUM = """

## Rust-specific guidance: build bottom-up, verify as you go

Constructing values for Rust functions (especially with generics, trait bounds, or
nested/composed types) in one shot tends to cascade into many compile errors at
once. Work bottom-up and verify incrementally instead:

1. Identify which types/values you need to construct to exercise the buggy code
   path (function arguments, trait objects, builder chains, etc).
2. For each nontrivial one, starting from the simplest/most primitive dependency
   and working up toward the type you actually need: write a small, standalone
   snippet that constructs just that value, and check it compiles on its own
   (`cargo check`) before moving on to something that depends on it. Reuse a
   snippet you already got to compile rather than re-deriving it.
3. If a type is only defined via a generic `impl<T> Trait for T where T: ...`
   ("blanket"/proxy implementation), search the crate and resolve the trait
   bounds for a concrete type that already satisfies them, rather than guessing.
4. Only assemble the final test file once each piece is known to compile on its
   own. Re-run `cargo check` as you put the pieces together.
5. If a particular piece still won't compile after a couple of tries, fall back
   to a simpler construction that still exercises the buggy code path rather
   than spending unlimited attempts on it.
"""


_SCREENING_PROMPT = """You are screening candidate bugs for an automated bug-dataset collection tool. Each candidate is a GitHub issue that was closed by a merged fix. A later step will ask an LLM to write a regression test that FAILS on the code before the fix and PASSES after it. Decide whether such a test can realistically be written for this candidate, so that unsuitable candidates are excluded from the dataset.

Answer testable=true only if ALL of the following hold:
  - The root cause is in the program's own source code (its logic/behaviour),     and the fix below changes that behaviour.
  - The behavioural difference can be observed deterministically by an automated     test using the project's test framework ({language}; test command:     `{test_command}`), without special hardware, a specific OS/terminal, real     network services, manual interaction, or timing luck.

Otherwise answer testable=false. Typical reasons:
  - not_program_bug: documentation/typo, CI or build configuration, packaging,     dependency or toolchain version bumps, refactoring with no behaviour change,     or the actual cause lies outside this project (upstream crate, compiler, user error).
  - environment_dependent: the bug only shows up on a particular platform,     terminal, locale, filesystem, network condition or timing, and cannot be     reproduced reliably in a test.
  - insufficient_information: the issue and diff do not make clear what behaviour     differs before and after the fix.
Use category=program_bug when testable=true.

Judge only from the information below; do not ask questions. Keep the reason to one or two sentences.

## Issue
Title: {issue_title}

{issue_body}

## Fix (source-only diff; any test changes from the original fix, if present, are omitted)
```diff
{source_diff}
```
"""

_SCREENING_SCHEMA = {
    "type": "object",
    "properties": {
        "testable": {"type": "boolean"},
        "category": {"type": "string", "enum": list(TESTABILITY_CATEGORIES)},
        "reason": {"type": "string"},
    },
    "required": ["testable", "category", "reason"],
    "additionalProperties": False,
}

_REVIEW_PROMPT = """\
You are reviewing a regression test that an LLM wrote for an automated bug-dataset \
collection tool. The test has already been verified mechanically: it PASSES on the \
fix commit and FAILS when the fix's source changes are reverted. Mechanical checks \
cannot tell whether it is a *meaningful* reproduction, so judge that: would a \
maintainer of this project accept it as the regression test for this bug?

Set acceptable=false and list every problem that applies:
  - not_the_bug: it does not exercise the defect described below. It checks a \
    different or incidental change that happens to be in the same diff (a side \
    effect, an unrelated message tweak), or a different code path from the one reported.
  - implementation_detail: it inspects internals instead of observable behaviour: \
    Debug output, internal type/field/function names, the project's source text, \
    or the mechanism the fix uses rather than the symptom the bug causes. Also \
    contrived constructions that exist only to make an otherwise invisible \
    (e.g. compile-time) difference observable at run time.
  - weak_assertion: whether it fails does not really depend on the bug: e.g. a bare \
    `should_panic` / `catch_unwind(..).is_err()` / `is_err()` that any panic or error \
    would satisfy, assertions that are vacuous, or a test that passes only because \
    the FIXED code panics or errors.
  - nondeterministic: it depends on wall-clock timing, sleeps, randomness, hash \
    order, thread scheduling, the machine or the environment.
  - not_a_defect: the change is not a defect fix at all (new feature, intentional \
    behaviour or default change, error-message rewording, refactoring or performance \
    work), so any test of it only pins the new behaviour. Use this only when no test \
    could be a genuine regression test here, not for a test that merely chose a bad target.
  - other: anything else that makes it an unnatural regression test.

Be pragmatic. Asserting exact output, a snapshot or an error message is fine when \
that output is what the bug is about. Do not reject for style, naming, or for being \
similar to a test that came with the fix. When acceptable=true, problems must be empty.

When acceptable=false, write `feedback`: concise, concrete instructions to the \
test's author on what to test instead (unless the only problem is not_a_defect). \
Keep `explanation` to one to three sentences.

## Issue / PR
Title: {issue_title}

{issue_body}

## Fix (source-only diff)
```diff
{source_diff}
```

## Generated test (diff against the fix commit)
```diff
{test_diff}
```

## Test case(s) that fail with the fix reverted
{reproducing_cases}

## Failure output with the fix reverted (excerpt)
```
{failure_output}
```
"""

_REVIEW_SCHEMA = {
    "type": "object",
    "properties": {
        "acceptable": {"type": "boolean"},
        "problems": {"type": "array", "items": {"type": "string", "enum": list(REVIEW_PROBLEMS)}},
        "explanation": {"type": "string"},
        "feedback": {"type": "string"},
    },
    "required": ["acceptable", "problems", "explanation", "feedback"],
    "additionalProperties": False,
}

_BUG_CLASSIFICATION_PROMPT = """\
You are filtering GitHub issues for an automated bug-dataset collection tool. \
The issue below was closed, and the change shown below was identified as its \
fix (from a merged pull request or commit that references the issue; this \
link is heuristic and may be wrong).

Decide whether this is a genuine BUG that the change fixes: the issue reports \
behaviour of the project's own code that is incorrect (wrong output, crash/panic, \
spurious error, regression, code that should compile but doesn't because of the \
project, etc.), and the change corrects that behaviour in the project's source.

Answer is_bug=false when any of these apply:
  - feature_request: the issue asks for new functionality or an enhancement \
    to behaviour that was working as designed.
  - question: a usage question or support request, or the reporter's own mistake.
  - documentation: only documentation, comments or examples are wrong or changed.
  - maintenance: build/CI/packaging/dependency/toolchain chores, refactoring \
    or performance work with no incorrect behaviour.
  - unrelated_fix: the issue describes a bug, but the change shown does not \
    actually fix it (the link between issue and change is wrong).
  - other: spam, discussion, or anything else that is not a bug fix.
Use category=bug when is_bug=true.

Judge by whether the behaviour BEFORE the change was wrong: it contradicted \
the documentation, the evident intent of the code, an established convention of \
the project, or what users could reasonably rely on. A change that only makes \
the program do something it was never designed to do is not a bug fix, even if \
it is small or its title says "fix".
  - Typically NOT bug fixes (feature_request): adding a file type, language, \
    syntax or format to a list of supported ones; a new option, flag, command, \
    setting or API (including new trait implementations); extending existing \
    behaviour to new inputs; new diagnostics or messages that were simply absent.
  - Typically NOT bug fixes (maintenance): rewording messages that were not \
    misleading, refactoring, performance improvements, dependency updates.
  - Bug fixes: crashes/panics, wrong or missing output for supported input, \
    regressions, misleading or incorrect error messages, behaviour that \
    contradicts the documentation.

Judge only from the information below; do not ask questions. Keep the reason to \
one or two sentences.

## Issue
Title: {issue_title}
Labels: {labels}

{issue_body}

## Change identified as the fix
Title: {fix_title}

Source-only diff (any test changes are omitted):
```diff
{source_diff}
```
"""

# PR起点・直接コミット用: 独立したバグ報告（Issue）は無く、修正者自身の説明しかない
_FIX_ONLY_CLASSIFICATION_PROMPT = """\
You are filtering code changes for an automated bug-dataset collection tool. \
The change below was merged into the default branch {origin}. There is NO \
separate bug report: the only description is the one written by the author \
of the change itself, so judge mainly from what the code change actually does.

Decide whether this change is a genuine BUG FIX: before the change, the \
project's own code behaved incorrectly (wrong output, crash/panic, spurious \
error, regression, code that should compile but doesn't because of the \
project, etc.), and the change corrects that behaviour in the project's source.

Answer is_bug=false when any of these apply:
  - feature_request: the change adds new functionality or enhances behaviour \
    that was working as designed.
  - documentation: only documentation, comments or examples are changed.
  - maintenance: build/CI/packaging/dependency/toolchain chores, lint or \
    warning cleanups, refactoring or performance work with no incorrect behaviour.
  - other: anything else that is not a bug fix.
Use category=bug when is_bug=true.

Judge by whether the behaviour BEFORE the change was wrong: it contradicted \
the documentation, the evident intent of the code, an established convention of \
the project, or what users could reasonably rely on. A change that only makes \
the program do something it was never designed to do is not a bug fix, even if \
it is small or its title says "fix".
  - Typically NOT bug fixes (feature_request): adding a file type, language, \
    syntax or format to a list of supported ones; a new option, flag, command, \
    setting or API (including new trait implementations); extending existing \
    behaviour to new inputs; new diagnostics or messages that were simply absent.
  - Typically NOT bug fixes (maintenance): rewording messages that were not \
    misleading, refactoring, performance improvements, dependency updates.
  - Bug fixes: crashes/panics, wrong or missing output for supported input, \
    regressions, misleading or incorrect error messages, behaviour that \
    contradicts the documentation.

Judge only from the information below; do not ask questions. Keep the reason to \
one or two sentences.

## {description_heading}
Title: {issue_title}
Labels: {labels}

{issue_body}

## Source-only diff (any test changes are omitted)
```diff
{source_diff}
```
"""

_BUG_CLASSIFICATION_SCHEMA = {
    "type": "object",
    "properties": {
        "is_bug": {"type": "boolean"},
        "category": {"type": "string", "enum": list(BUG_CATEGORIES)},
        "reason": {"type": "string"},
    },
    "required": ["is_bug", "category", "reason"],
    "additionalProperties": False,
}


class ClaudeCodeAdapter(LLMAdapter):

    provider = "claude_code"

    def __init__(self, config: ClaudeCodeConfig, usage_log_path: Path | None = None) -> None:
        self._config = config
        # claude -p 1回ごとのトークン使用量・コスト（--output-format json の usage 等）。
        # usage_log_path が指定されていれば JSONL として追記もする。
        self._usage_log_path = usage_log_path
        self.usage_records: list[dict] = []

    def generate_test(
        self,
        worktree: Path,
        task: TestGenerationTask,
        feedback: str | None = None,
    ) -> str:
        prompt = _TASK_PROMPT.format(
            goal=PROMPT_STYLES[self._config.prompt_style],
            test_patterns=", ".join(task.test_patterns),
            test_command=task.test_command,
            issue_title=task.issue_title,
            issue_body=task.issue_body,
            source_diff=task.source_diff,
        )
        is_rust = task.language.lower() == "rust"
        if is_rust and self._config.rust_bottom_up:
            prompt += _RUST_BOTTOM_UP_ADDENDUM
        if feedback:
            prompt += _FEEDBACK_SUFFIX.format(feedback=feedback)

        bash_patterns = [f"Bash({_test_command_prefix(task.test_command)} *)"]
        if is_rust:
            # test_command が "cargo test" 以外(例: "cargo nextest run", ラッパー経由等)でも、
            # ボトムアップ構築での `cargo check` による自己検証は常に使えるようにする。
            bash_patterns.append("Bash(cargo *)")
        allowed_tools = f"{self._config.allowed_tools}," + ",".join(bash_patterns)

        cmd = [
            self._config.command, "-p", prompt,
            "--output-format", "json",
            "--permission-prompts", "none",
            "--restricted",
            # --tools は「利用可能なツールの完全なリスト」なので、Bash だけでなく
            # Read/Write/Edit 等も明示しないとファイルを書けなくなる（2.1.317で確認）
            "--tools", f"{self._config.allowed_tools},Bash",
            "--allowedTools", allowed_tools,
        ] + self._model_args("generate")

        data = self._run(cmd, worktree, task, kind="generate")

        denials = data.get("permission_denials") or []
        if denials:
            logger.debug(f"  claude -p: {len(denials)} permission denial(s) (expected for out-of-scope calls)")

        return _extract_model(data)

    def assess_testability(self, task: TestGenerationTask) -> TestabilityVerdict:
        prompt = _SCREENING_PROMPT.format(
            language=task.language,
            test_command=task.test_command,
            issue_title=task.issue_title,
            issue_body=task.issue_body,
            source_diff=task.source_diff,
        )
        verdict, model = self._judge(prompt, _SCREENING_SCHEMA, "testable", task, kind="screen")
        return TestabilityVerdict(
            testable=verdict["testable"],
            category=str(verdict.get("category", "")),
            reason=str(verdict.get("reason", "")),
            model=model,
        )

    def classify_bug(self, task: TestGenerationTask) -> BugVerdict:
        if task.source_kind == "issue":
            prompt = _BUG_CLASSIFICATION_PROMPT.format(
                issue_title=task.issue_title,
                issue_body=task.issue_body,
                fix_title=task.fix_title or "(unknown)",
                source_diff=task.source_diff,
                labels=", ".join(task.labels) or "(none)",
            )
        else:
            is_pr = task.source_kind == "pull_request"
            prompt = _FIX_ONLY_CLASSIFICATION_PROMPT.format(
                origin="through a pull request" if is_pr else "as a direct commit (no pull request)",
                description_heading="Pull request description" if is_pr else "Commit message",
                issue_title=task.issue_title,
                issue_body=task.issue_body or "(empty)",
                source_diff=task.source_diff,
                labels=", ".join(task.labels) or "(none)",
            )
        verdict, model = self._judge(prompt, _BUG_CLASSIFICATION_SCHEMA, "is_bug", task, kind="classify")
        return BugVerdict(
            is_bug=verdict["is_bug"],
            category=str(verdict.get("category", "")),
            reason=str(verdict.get("reason", "")),
            model=model,
        )

    def review_test(self, task: TestGenerationTask, request: TestReviewRequest) -> TestReviewVerdict:
        prompt = _REVIEW_PROMPT.format(
            issue_title=task.issue_title,
            issue_body=task.issue_body or "(empty)",
            source_diff=task.source_diff,
            test_diff=request.test_diff,
            reproducing_cases="\n".join(f"- {c}" for c in request.reproducing_cases) or "(none recorded)",
            failure_output=request.failure_output or "(not available)",
        )
        verdict, model = self._judge(prompt, _REVIEW_SCHEMA, "acceptable", task, kind="review")
        problems = [str(p) for p in verdict.get("problems") or [] if str(p) in REVIEW_PROBLEMS]
        acceptable = verdict["acceptable"]
        if not acceptable and not problems:
            problems = ["other"]
        return TestReviewVerdict(
            acceptable=acceptable,
            problems=[] if acceptable else problems,
            explanation=str(verdict.get("explanation", "")),
            feedback=str(verdict.get("feedback", "")),
            model=model,
        )

    def _judge(
        self, prompt: str, schema: dict, decision_key: str, task: TestGenerationTask, kind: str,
    ) -> tuple[dict, str]:
        """ツールなしの claude -p に構造化出力で判定させ、(判定結果の dict, モデル名) を返す。"""
        # 判定はプロンプト内の情報だけで行わせる（ツールは一切与えない）。
        # cwd に CLAUDE.md 等が無い空ディレクトリを使い、無関係な文脈が混ざらないようにする。
        cmd = [
            self._config.command, "-p", prompt,
            "--output-format", "json",
            "--permission-prompts", "none",
            "--restricted",
            "--tools", "",
            "--json-schema", json.dumps(schema),
        ] + self._model_args(kind)
        with tempfile.TemporaryDirectory(prefix=f"bp-{kind}-") as cwd:
            data = self._run(cmd, Path(cwd), task, kind=kind)

        verdict = data.get("structured_output")
        if not isinstance(verdict, dict):
            verdict = _parse_json(str(data.get("result", "")))
        if not isinstance(verdict, dict) or not isinstance(verdict.get(decision_key), bool):
            raise RuntimeError(f"claude -p returned no usable {kind} verdict: {str(data.get('result', ''))[:2000]}")
        return verdict, _extract_model(data)

    def _model_args(self, kind: str) -> list[str]:
        """用途別（kind: "classify" / "screen" / "generate" / "review"）のモデルを --model で指定する。
        review は review_model、空なら generate_model。対応するものが空なら model にフォールバックし、
        それも空ならclaudeの既定モデルを使う。"""
        if kind == "classify":
            specific = self._config.classify_model
        elif kind == "review":
            specific = self._config.review_model or self._config.generate_model
        else:
            specific = self._config.generate_model
        model = (specific or self._config.model or "").strip()
        return ["--model", model] if model else []

    def _run(self, cmd: list[str], cwd: Path, task: TestGenerationTask, kind: str) -> dict:
        """claude -p を実行し、使用量を記録したうえで JSON 出力を返す。失敗時は RuntimeError。"""
        try:
            # タイムアウト時は claude が起動したビルド・テスト等もまとめて止める
            result = run_command(cmd, cwd=cwd, timeout=self._config.timeout)
        except subprocess.TimeoutExpired as e:
            raise RuntimeError(f"claude -p timed out after {self._config.timeout}s") from e

        data = _parse_json(result.stdout)
        self._record_usage(task, data, result.returncode, kind)
        message = str(data.get("result", "")) if data else f"{result.stdout}\n{result.stderr}"
        if (data is None or data.get("is_error")) and _AUTH_FAILURE.search(message):
            raise LLMUnavailableError(f"claude -p could not authenticate: {message.strip()[:500]}")
        if data is None:
            raise RuntimeError(
                f"claude -p produced no parseable JSON output "
                f"(exit={result.returncode}): {result.stderr[:2000]}"
            )
        if data.get("is_error"):
            raise RuntimeError(f"claude -p reported an error: {data.get('result', '')[:2000]}")
        return data

    def _record_usage(self, task: TestGenerationTask, data: dict | None, returncode: int, kind: str) -> None:
        data = data or {}
        usage = data.get("usage") or {}
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "bug_id": task.bug_id,
            "kind": kind,  # "screen"（生成可否の判定） / "generate"（テスト生成）
            "model": _extract_model(data),
            "exit_code": returncode,
            "is_error": bool(data.get("is_error")) if data else True,
            "num_turns": data.get("num_turns"),
            "duration_ms": data.get("duration_ms"),
            "total_cost_usd": data.get("total_cost_usd"),
            "input_tokens": usage.get("input_tokens", 0),
            "output_tokens": usage.get("output_tokens", 0),
            "cache_creation_input_tokens": usage.get("cache_creation_input_tokens", 0),
            "cache_read_input_tokens": usage.get("cache_read_input_tokens", 0),
            "model_usage": data.get("modelUsage"),
            "permission_denials": data.get("permission_denials") or [],
            "result_excerpt": str(data.get("result", ""))[-2000:],
        }
        self.usage_records.append(entry)
        if self._usage_log_path:
            self._usage_log_path.parent.mkdir(parents=True, exist_ok=True)
            with self._usage_log_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _test_command_prefix(test_command: str) -> str:
    """test_command の先頭トークンをBash許可パターンの土台にする（近似。詳細はdoc参照）。"""
    parts = test_command.split()
    return parts[0] if parts else test_command


def _parse_json(stdout: str) -> dict | None:
    try:
        data = json.loads(stdout)
    except (json.JSONDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _extract_model(data: dict) -> str:
    model_usage = data.get("modelUsage")
    if isinstance(model_usage, dict) and model_usage:
        return next(iter(model_usage))
    return ""
