"""
差分のテスト/ソース分割およびリバースパッチ適用ユーティリティ。
"""
from __future__ import annotations

import difflib
import fnmatch
import logging
import re
import subprocess
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

logger = logging.getLogger(__name__)

_DIFF_HEADER = re.compile(r'^diff --git a/(.+?) b/(.+?)$')
_HUNK_HEADER = re.compile(r'^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@')


def is_test_file(file_path: str, patterns: list[str]) -> bool:
    """ファイルパスがテストファイルパターンにマッチするか判定する。"""
    # パス区切りを統一
    normalized = file_path.replace("\\", "/")
    path = Path(normalized)

    for pattern in patterns:
        # フルパスマッチ（ワイルドカード付き）
        if fnmatch.fnmatch(normalized, pattern):
            return True
        # ファイル名のみのマッチ
        if fnmatch.fnmatch(path.name, pattern):
            return True
        # ディレクトリ前方一致（"tests/**" → "tests" ディレクトリ以下）
        prefix = pattern.rstrip("/*")
        if any(part == prefix for part in path.parts):
            return True

    return False


def split_diff(unified_diff: str, test_patterns: list[str]) -> tuple[str, str]:
    """
    unified diff をソースファイル差分とテストファイル差分に分割する。

    Returns:
        (source_diff, test_diff)
    """
    if not unified_diff.strip():
        return "", ""

    # ファイルごとのセクションに分割
    sections: list[tuple[bool, list[str]]] = []
    current_lines: list[str] = []
    current_is_test = False
    in_section = False

    for line in unified_diff.splitlines(keepends=True):
        m = _DIFF_HEADER.match(line.rstrip("\n"))
        if m:
            if in_section:
                sections.append((current_is_test, current_lines))
                current_lines = []
            in_section = True
            current_is_test = is_test_file(m.group(1), test_patterns)
            current_lines.append(line)
        else:
            current_lines.append(line)

    if in_section and current_lines:
        sections.append((current_is_test, current_lines))

    source_diff = "".join(
        "".join(lines) for is_test, lines in sections if not is_test
    )
    test_diff = "".join(
        "".join(lines) for is_test, lines in sections if is_test
    )
    return source_diff, test_diff


def diff_files(unified_diff: str) -> list[str]:
    """unified diff に含まれるファイルパス（b側）を出現順に返す。"""
    files: list[str] = []
    for line in unified_diff.splitlines():
        m = _DIFF_HEADER.match(line)
        if m and m.group(2) not in files:
            files.append(m.group(2))
    return files


def apply_patch(repo_path: Path, diff: str, unidiff_zero: bool = False) -> tuple[bool, str]:
    """diff を順方向に適用する（逆パッチしたバグ状態から fix 状態へ戻す等）。Returns: (success, error_message)。"""
    return apply_reverse_patch(repo_path, diff, unidiff_zero=unidiff_zero, reverse=False)


def apply_reverse_patch(
    repo_path: Path,
    diff: str,
    save_path: Path | None = None,
    unidiff_zero: bool = False,
    reverse: bool = True,
) -> tuple[bool, str]:
    """
    diff の逆パッチをワーキングツリーに適用する。

    空白は書き換えない（`--whitespace=fix` はバグ状態のソースを変えてしまうため使わない）。
    unidiff_zero: 前後の文脈行が無い hunk（`git diff -U0`）を含む場合に True。

    save_path が指定された場合はパッチファイルをそこに保存して削除しない。

    Returns:
        (success, error_message)
    """
    if not diff.strip():
        return True, ""

    if save_path is not None:
        save_path.parent.mkdir(parents=True, exist_ok=True)
        patch_path = save_path
        cleanup = False
    else:
        patch_path = Path(tempfile.gettempdir()) / f"bp-patch-{uuid.uuid4().hex[:8]}.patch"
        cleanup = True

    try:
        content = diff if diff.endswith("\n") else diff + "\n"
        patch_path.write_text(content, encoding="utf-8", newline="\n")
        cmd = ["git", "apply"] + (["--reverse"] if reverse else []) + (["--unidiff-zero"] if unidiff_zero else []) \
            + [str(patch_path)]
        result = subprocess.run(cmd, cwd=repo_path, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if result.stdout or result.stderr:
            logger.debug(f"git apply{' --reverse' if reverse else ''}: {result.stdout}{result.stderr}")
        return result.returncode == 0, result.stderr
    finally:
        if cleanup:
            patch_path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# コミットからの差分の分割（doc/collection-quality-fix.md 4.5・4.7節）
# ---------------------------------------------------------------------------

# (パス, 修正後のファイル内容) -> テスト範囲（1始まりの行番号の閉区間）のリスト
InlineTestRanges = Callable[[str, str], list[tuple[int, int]]]


@dataclass
class SplitDiff:
    """修正の差分を、逆パッチするソース部分と、修正後のまま残すテスト部分に分けたもの。"""
    source_patch: str = ""
    test_patch: str = ""
    # source_patch / test_patch に文脈行の無い hunk を含む（git apply --unidiff-zero が必要）
    unidiff_zero: bool = False
    # テストとソースを分けられなかったファイル等の記録（validation.detail に残す）
    notes: list[str] = field(default_factory=list)

    @property
    def source_files(self) -> list[str]:
        return diff_files(self.source_patch)


@dataclass
class _Section:
    path: str
    header: list[str]          # "diff --git" から最初の "@@" の前まで
    hunks: list[list[str]]     # 各 hunk の行（"@@" 行を含む）

    @property
    def text(self) -> str:
        return "".join(self.header) + "".join("".join(h) for h in self.hunks)

    def with_hunks(self, hunks: list[list[str]]) -> str:
        return "".join(self.header) + "".join("".join(h) for h in hunks)

    @property
    def adds_or_deletes_file(self) -> bool:
        return any(l.startswith(("new file mode", "deleted file mode")) for l in self.header)


def _parse_sections(diff: str) -> list[_Section]:
    sections: list[_Section] = []
    for line in diff.splitlines(keepends=True):
        m = _DIFF_HEADER.match(line.rstrip("\n"))
        if m:
            sections.append(_Section(path=m.group(2), header=[line], hunks=[]))
            continue
        if not sections:
            continue
        sec = sections[-1]
        if line.startswith("@@"):
            sec.hunks.append([line])
        elif sec.hunks:
            sec.hunks[-1].append(line)
        else:
            sec.header.append(line)
    return sections


def _changed_positions(hunk: list[str]) -> list[int]:
    """
    hunk の変更行の、修正後のファイルでの位置（1始まり）。削除行はその位置の直後の行番号で表す。
    空白だけの行（テストモジュールの前の空行等）はどちらにも属さないので含めない。
    """
    m = _HUNK_HEADER.match(hunk[0])
    pos = int(m.group(1)) if m else 1
    if m and m.group(2) == "0":   # 修正後側が0行（純粋な削除）は、その位置の次の行
        pos += 1
    positions: list[int] = []
    for line in hunk[1:]:
        blank = not line[1:].strip()
        if line.startswith("+"):
            if not blank:
                positions.append(pos)
            pos += 1
        elif line.startswith("-"):
            if not blank:
                positions.append(pos)
        elif line.startswith(" "):
            pos += 1
    return positions


def _classify(hunk: list[str], ranges: list[tuple[int, int]]) -> str:
    """"test" / "source" / "mixed"。"""
    flags = {any(a <= p <= b for a, b in ranges) for p in _changed_positions(hunk)}
    if flags == {True}:
        return "test"
    if flags == {False} or not flags:
        return "source"
    return "mixed"


def _git_out(repo_path: Path, *args: str) -> str | None:
    r = subprocess.run(
        ["git", *args], cwd=repo_path, capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    return r.stdout if r.returncode == 0 else None


def _difflib_hunks(repo_path: Path, buggy_ref: str, fix_ref: str, sec: _Section) -> list[list[str]] | None:
    """sec のファイルの文脈行なし（-U0 相当）の hunk を difflib で作る。テキストで末尾が改行のときだけ。"""
    m = _DIFF_HEADER.match(sec.header[0].rstrip("\n"))
    old = _git_out(repo_path, "show", f"{buggy_ref}:{m.group(1) if m else sec.path}")
    new = _git_out(repo_path, "show", f"{fix_ref}:{sec.path}")
    if old is None or new is None or not old.endswith("\n") or not new.endswith("\n") or "\0" in old + new:
        return None
    lines = list(difflib.unified_diff(old.splitlines(True), new.splitlines(True), n=0))
    hunks: list[list[str]] = []
    for line in lines[2:]:   # "---" / "+++" はセクションの見出しにある
        if line.startswith("@@"):
            hunks.append([line])
        elif hunks:
            hunks[-1].append(line)
    return hunks


def split_commit_diff(
    repo_path: Path,
    buggy_ref: str,
    fix_ref: str,
    test_patterns: list[str],
    inline_test_ranges: InlineTestRanges | None = None,
    binary: bool = True,
) -> SplitDiff:
    """
    buggy_ref → fix_ref の差分をコミットから作り、テスト部分とソース部分に分ける。

    - test_patterns に一致するファイルは丸ごとテスト。
    - それ以外のファイルは、inline_test_ranges で修正後のファイル内のテスト範囲（Rust の #[cfg(test)] 等）を
      求め、変更行がすべてテスト範囲に入る hunk をテスト、すべて外の hunk をソースとする。両方を含む hunk は
      `git diff -U0` で取り直して行単位に分け、それでも分けられなければファイルごとソース扱いにして notes に残す。
    - binary=True なら `--binary --full-index` で作る（逆パッチでバイナリも戻せる）。
    """
    opts = ["--binary", "--full-index"] if binary else []
    diff = _git_out(repo_path, "diff", *opts, buggy_ref, fix_ref)
    if diff is None:
        raise RuntimeError(f"git diff {buggy_ref[:12]} {fix_ref[:12]} failed")
    result = SplitDiff()
    source_parts: list[str] = []
    test_parts: list[str] = []
    for sec in _parse_sections(diff):
        if is_test_file(sec.path, test_patterns):
            test_parts.append(sec.text)
            continue
        ranges: list[tuple[int, int]] = []
        if inline_test_ranges is not None and sec.hunks and not sec.adds_or_deletes_file:
            content = _git_out(repo_path, "show", f"{fix_ref}:{sec.path}")
            if content is not None:
                ranges = inline_test_ranges(sec.path, content)
        if not ranges:
            source_parts.append(sec.text)
            continue
        kinds = [_classify(h, ranges) for h in sec.hunks]
        zero = False
        hunks = sec.hunks
        header = sec
        if "mixed" in kinds:
            d0 = _git_out(repo_path, "diff", "-U0", *opts, buggy_ref, fix_ref, "--", sec.path)
            secs0 = _parse_sections(d0 or "")
            if len(secs0) == 1:
                header, hunks = secs0[0], secs0[0].hunks
                kinds = [_classify(h, ranges) for h in hunks]
                zero = True
                if "mixed" in kinds:
                    # git の差分は、追加したブロックの末尾と直前の行が同じ（`}` 等）だと境界をずらして
                    # ソースの変更とつなげることがある。difflib で取り直すと手前に揃うことが多い
                    alt = _difflib_hunks(repo_path, buggy_ref, fix_ref, sec)
                    if alt is not None:
                        hunks = alt
                        kinds = [_classify(h, ranges) for h in hunks]
            if "mixed" in kinds or len(secs0) != 1:
                result.notes.append(f"inline test change could not be separated: {sec.path}")
                source_parts.append(sec.text)
                continue
        src = [h for h, k in zip(hunks, kinds) if k == "source"]
        tst = [h for h, k in zip(hunks, kinds) if k == "test"]
        if src:
            source_parts.append(header.with_hunks(src))
        if tst:
            test_parts.append(header.with_hunks(tst))
        result.unidiff_zero = result.unidiff_zero or zero
    result.source_patch = "".join(source_parts)
    result.test_patch = "".join(test_parts)
    return result
