"""
修正（buggy → fix のソース差分）で変更した関数を求める（bp coverage / bp mutation の関数単位の評価）。

修正行だけでは範囲が狭く（0% か 100% に偏る）、ワークスペース全体では広すぎる（共通の初期化処理等で
埋もれる）。その中間として、修正した関数の全体を対象にする。関数の範囲は言語アダプタ
（LanguageAdapter.function_ranges）が fix 側のソースから求める。

  - 変更した関数: fix 側で、意味のある追加行（空行・コメントだけの行を除く）を含む関数と、関数の内側で
    意味のある行を削除した関数。行は、その行を含む最も内側の関数のものとする（入れ子の関数は外側の
    関数に数えない）
  - 関数の行: 関数の範囲から、内側の入れ子の関数の範囲を除いた行
  - ソースファイル内のテスト（#[cfg(test)] 等。LanguageAdapter.inline_test_ranges）の関数は含めない
  - 関数ごと削除した修正は、fix 側に関数が無いので数えない
"""
from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from .process import run_command

_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


@dataclass(frozen=True)
class ChangedFunction:
    """修正で変更した関数。lines: 関数の行（入れ子の関数を除く。fix 側の行番号）。"""
    file: str
    name: str
    start: int
    end: int
    lines: frozenset[int] = field(default_factory=frozenset, compare=False)


@dataclass
class DiffChanges:
    """1ファイル分の差分: 追加した行（新しい側の行番号）と、削除した箇所（新しい側で直後に来る行の番号）。"""
    added: list[int] = field(default_factory=list)
    deleted_before: list[int] = field(default_factory=list)


def _significant(text: str) -> bool:
    t = text.strip()
    return bool(t) and not t.startswith("//")


def diff_changes(diff_text: str) -> dict[str, DiffChanges]:
    """
    unified diff から、ファイル（新しい側のパス）ごとの追加行と削除箇所を求める。空行・コメントだけの行の
    追加・削除は数えない。削除したファイルは含めない。
    """
    result: dict[str, DiffChanges] = {}
    current: DiffChanges | None = None
    lineno = 0
    in_hunk = False
    for raw in diff_text.splitlines():
        if raw.startswith("diff --git ") or (raw.startswith("--- ") and not in_hunk):
            in_hunk = False
            continue
        if raw.startswith("+++ ") and not in_hunk:
            target = raw[4:].strip().split("\t")[0]
            if target == "/dev/null":
                current = None
            else:
                current = result.setdefault(target[2:] if target.startswith("b/") else target, DiffChanges())
            continue
        m = _HUNK.match(raw)
        if m:
            in_hunk = True
            lineno = int(m.group(1))
            continue
        if not in_hunk:
            continue
        tag = raw[:1]
        if tag == "-":
            if current is not None and _significant(raw[1:]):
                if not current.deleted_before or current.deleted_before[-1] != lineno:
                    current.deleted_before.append(lineno)
        elif tag in ("+", " ", ""):
            if tag == "+" and current is not None and _significant(raw[1:]):
                current.added.append(lineno)
            lineno += 1
        elif tag == "\\":
            continue
        else:
            in_hunk = False
    return {p: c for p, c in result.items() if c.added or c.deleted_before}


def owned_lines(spans) -> dict[int, object]:
    """行 → その行を含む最も内側の関数（spans の要素。start / end を持つもの）。"""
    owner: dict[int, object] = {}
    # 外側から順に書き込み、内側の関数で上書きする
    for sp in sorted(spans, key=lambda s: (s.start, -s.end)):
        for n in range(sp.start, sp.end + 1):
            owner[n] = sp
    return owner


def changed_functions_in(
    path: str, changes: DiffChanges, spans, test_ranges: list[tuple[int, int]] = (),
) -> list[ChangedFunction]:
    """
    1ファイル分: changes（diff_changes の結果）と関数の範囲 spans から、変更した関数を求める。
    test_ranges（ソースファイル内のテストの範囲）に始まる関数は除く。
    """
    spans = [sp for sp in spans if not any(a <= sp.start <= b for a, b in test_ranges)]
    owner = owned_lines(spans)
    hit: list = []

    def mark(sp) -> None:
        if sp is not None and sp not in hit:
            hit.append(sp)

    for n in changes.added:
        mark(owner.get(n))
    for n in changes.deleted_before:
        # 削除した行は n-1 行目と n 行目の間にあった。両方が同じ関数の行なら、その関数の内側の削除
        before, after = owner.get(n - 1), owner.get(n)
        if before is not None and before is after:
            mark(before)
    result = []
    for sp in sorted(hit, key=lambda s: s.start):
        lines = frozenset(n for n, o in owner.items() if o is sp)
        result.append(ChangedFunction(file=path, name=sp.name, start=sp.start, end=sp.end, lines=lines))
    return result


def find_changed_functions(worktree: Path, diff_text: str, adapter) -> dict[str, list[ChangedFunction]]:
    """
    worktree（fix 側のソースがあるディレクトリ）で、diff_text（buggy → fix）が変更した関数をファイルごとに
    求める。アダプタが関数の範囲を返さない言語・読めないファイルは含めない。
    """
    if adapter is None:
        return {}
    result: dict[str, list[ChangedFunction]] = {}
    for path, changes in sorted(diff_changes(diff_text).items()):
        try:
            content = (worktree / path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        spans = adapter.function_ranges(path, content)
        if not spans:
            continue
        functions = changed_functions_in(path, changes, spans, adapter.inline_test_ranges(path, content))
        if functions:
            result[path] = functions
    return result


def function_owner(functions: dict[str, list[ChangedFunction]], path: str, line: int) -> ChangedFunction | None:
    """path の line 行が、変更した関数のどれかの行ならその関数。"""
    for f in functions.get(path, ()):
        if line in f.lines:
            return f
    return None


def source_diff(worktree: Path, buggy: str, fix: str, files: list[str], ignore_whitespace: bool = True) -> str:
    """buggy → fix の、files に限った git diff（ignore_whitespace なら -w）。失敗すれば RuntimeError。"""
    if not files:
        return ""
    cmd = ["git", "diff", "--no-color", "--no-ext-diff"]
    if ignore_whitespace:
        cmd.append("-w")
    cmd += [buggy, fix, "--", *files]
    try:
        r = run_command(cmd, cwd=worktree, timeout=300)
    except subprocess.TimeoutExpired:
        raise RuntimeError("git diff timed out") from None
    if r.returncode != 0:
        raise RuntimeError(f"git diff failed: {(r.stderr or '')[-500:]}")
    return r.stdout
