"""
生成テストの差分を、テストを実行する前に機械的に検査する（doc/test-generation.md 6.3.2節）。

buggy:FAIL / fix:PASS を満たしていても、再現テストとして不適切な生成物がある。実行で確かめられる性質
ではないので、差分の形と内容から次を検出して棄却し、理由をフィードバックとして次の試行に渡す。

  - 既存テストの削除・変更（既存の行を消す／書き換える差分。ファイルの削除も含む）
  - テストパターン外のファイルの変更（ソースの書き換え等。ビルドツールが作る生成物は除く）
  - 作業の残骸に見えるファイルの追加（*.orig / *.bak / *.new 等）
  - 言語ごとの禁止構文（LanguageAdapter.forbidden_test_constructs。Rust: ソースファイルを読んで
    文字列検査する、テストの中から cargo を起動する等）
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass

from .models.record import FILE_MODIFIED, GeneratedTestFile

# 作業の残骸とみなす拡張子（エディタ・パッチツール・LLM の一時ファイル）
_STRAY_SUFFIXES = (".orig", ".rej", ".bak", ".new", ".old", ".tmp", ".swp", "~")


@dataclass(frozen=True)
class ForbiddenConstruct:
    """生成テストの追加行に現れてはならない構文（LanguageAdapter.forbidden_test_constructs）。"""
    pattern: str        # 追加行に対する正規表現（re.search）
    message: str        # 違反時にLLMへ返す説明（何が駄目で、代わりにどうするか）


def lint_generated_test(
    files: list[GeneratedTestFile],
    non_test_paths: list[str] | None = None,
    deleted_paths: list[str] | None = None,
    forbidden: list[ForbiddenConstruct] | None = None,
) -> list[str]:
    """
    生成テストの違反を、LLMへのフィードバックにそのまま使える文の一覧で返す（違反が無ければ空）。

    files:          生成テストとして作成・変更されたテストファイル（fix コミットからの差分つき）
    non_test_paths: test_patterns に一致しないのに作成・変更されたファイル（無視してよい生成物は除いておく）
    deleted_paths:  削除されたファイル
    forbidden:      言語ごとの禁止構文
    """
    problems: list[str] = []
    for path in deleted_paths or []:
        problems.append(f"{path}: an existing file was deleted. Do not delete existing files.")
    for path in non_test_paths or []:
        problems.append(
            f"{path}: a file outside the test file patterns was changed. Do not modify source code "
            "or any other non-test file."
        )
    for f in files:
        if f.path.endswith(_STRAY_SUFFIXES):
            problems.append(
                f"{f.path}: this looks like a leftover backup/temporary file. Do not leave such files behind."
            )
        if f.change == FILE_MODIFIED:
            changed = changed_existing_lines(f.diff)
            if changed:
                shown = "\n".join(f"    {line}" for line in changed[:5])
                more = f"\n    ... and {len(changed) - 5} more" if len(changed) > 5 else ""
                problems.append(
                    f"{f.path}: existing lines were removed or rewritten (including whitespace-only edits):\n"
                    f"{shown}{more}\n"
                    "  Only ADD a new test; leave every existing test and line of the file exactly as it was."
                )
        added = added_lines(f.diff)
        for rule in forbidden or []:
            hits = [line for line in added if re.search(rule.pattern, line)]
            if hits:
                problems.append(f"{f.path}: {rule.message}\n    offending line: {hits[0].strip()}")
    return problems


def added_lines(diff: str) -> list[str]:
    """unified diff の追加行（先頭の "+" を除く）。"""
    return [line[1:] for line in diff.splitlines() if line.startswith("+") and not line.startswith("+++")]


def changed_existing_lines(diff: str) -> list[str]:
    """
    既存ファイルの差分で、消された（書き換えられた）既存の行。

    git diff は追記でも行の対応づけによって同じ内容の行を "-" と "+" に分けて出すことがある
    （末尾改行の追加、閉じ括弧の位置のずれ等）。消えた行と同じ内容の行が追加側にあれば相殺し、
    空白だけの行は数えない。残ったものが本当に消えた・書き換えられた行。
    """
    removed: list[str] = []
    added: Counter[str] = Counter()
    for line in diff.splitlines():
        if line.startswith("-") and not line.startswith("---"):
            removed.append(line[1:])
        elif line.startswith("+") and not line.startswith("+++"):
            added[line[1:]] += 1
    changed: list[str] = []
    for line in removed:
        if not line.strip():
            continue
        if added[line] > 0:
            added[line] -= 1
            continue
        changed.append(line)
    return changed
