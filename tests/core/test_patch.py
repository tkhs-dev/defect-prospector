"""コミットからの差分の分割と逆パッチ（doc/collection-quality-fix.md 4.5・4.7節）。"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from bug_prospector.adapters.language.rust import RustAdapter
from bug_prospector.core.patch import apply_reverse_patch, split_commit_diff


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


def _repo(tmp_path: Path, buggy: dict[str, bytes | str], fix: dict[str, bytes | str]) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "user.email", "t@example.com")
    for files, msg in ((buggy, "buggy"), (fix, "fix")):
        for rel, content in files.items():
            p = repo / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(content if isinstance(content, bytes) else content.encode())
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", msg)
    return repo


_BUGGY_LIB = """pub fn add(a: i32, b: i32) -> i32 {
    a - b
}

pub fn other() -> i32 {
    1
}
"""

# ソースの修正と、離れた位置への #[cfg(test)] モジュールの追加
_FIX_LIB = """pub fn add(a: i32, b: i32) -> i32 {
    a + b
}

pub fn other() -> i32 {
    1
}

#[cfg(test)]
mod tests {
    #[test]
    fn adds() {
        assert_eq!(super::add(1, 2), 3);
    }
}
"""

RANGES = RustAdapter().inline_test_ranges


def _reverse(repo: Path, patch) -> None:
    ok, err = apply_reverse_patch(repo, patch.source_patch, unidiff_zero=patch.unidiff_zero)
    assert ok, err


class TestInlineTests:
    def test_test_module_is_kept_and_source_is_reverted(self, tmp_path):
        repo = _repo(tmp_path, {"src/lib.rs": _BUGGY_LIB}, {"src/lib.rs": _FIX_LIB})
        patch = split_commit_diff(repo, "HEAD~1", "HEAD", ["tests/**"], RANGES)

        assert "a + b" in patch.source_patch and "mod tests" not in patch.source_patch
        assert "mod tests" in patch.test_patch
        _reverse(repo, patch)
        text = (repo / "src/lib.rs").read_text()
        assert "a - b" in text            # ソースはバグ状態に戻る
        assert "fn adds()" in text        # 修正で追加されたテストは残る

    def test_mixed_hunk_is_separated_line_by_line(self, tmp_path):
        # ソースの変更とテストの追加が3行以内で、通常の差分では1つの hunk になる
        buggy = "pub fn f() -> i32 {\n    1\n}\n"
        fix = "pub fn f() -> i32 {\n    2\n}\n#[cfg(test)]\nmod tests {\n    #[test]\n    fn t() { assert_eq!(super::f(), 2); }\n}\n"
        repo = _repo(tmp_path, {"src/lib.rs": buggy}, {"src/lib.rs": fix})
        patch = split_commit_diff(repo, "HEAD~1", "HEAD", ["tests/**"], RANGES)

        assert patch.unidiff_zero and not patch.notes
        _reverse(repo, patch)
        text = (repo / "src/lib.rs").read_text()
        assert "    1\n" in text and "fn t()" in text

    def test_unseparable_change_is_source_with_a_note(self, tmp_path):
        # ソースの最終行の変更とテストの追加が連続していて、行単位でも1つの hunk になる
        buggy = "pub fn f() -> i32 {\n    1\n}\n"
        fix = "pub fn f() -> i32 {\n    1\n} // done\n#[cfg(test)]\nmod t {\n    #[test] fn x() {}\n}\n"
        repo = _repo(tmp_path, {"src/lib.rs": buggy}, {"src/lib.rs": fix})
        patch = split_commit_diff(repo, "HEAD~1", "HEAD", ["tests/**"], RANGES)

        assert patch.notes == ["inline test change could not be separated: src/lib.rs"]
        assert "src/lib.rs" in patch.source_files
        _reverse(repo, patch)
        assert (repo / "src/lib.rs").read_text() == buggy   # ソース扱い＝ファイルごとバグ状態に戻る

    def test_code_sharing_a_line_with_a_test_is_source(self, tmp_path):
        # 1行にソースとテストが同居する行の変更はソース扱い（ソースを確実にバグ状態へ戻す）
        buggy = "pub fn f() -> i32 { 1 }\n"
        fix = "pub fn f() -> i32 { 2 } #[cfg(test)] mod t { #[test] fn x() {} }\n"
        repo = _repo(tmp_path, {"src/lib.rs": buggy}, {"src/lib.rs": fix})
        patch = split_commit_diff(repo, "HEAD~1", "HEAD", ["tests/**"], RANGES)
        _reverse(repo, patch)
        assert (repo / "src/lib.rs").read_text() == buggy

    def test_test_files_are_test(self, tmp_path):
        repo = _repo(tmp_path, {"src/lib.rs": _BUGGY_LIB}, {"src/lib.rs": _FIX_LIB, "tests/it.rs": "#[test] fn x() {}\n"})
        patch = split_commit_diff(repo, "HEAD~1", "HEAD", ["tests/**"], RANGES)
        assert "tests/it.rs" not in patch.source_files
        assert "tests/it.rs" in patch.test_patch


class TestReversePatchFidelity:
    def test_binary_source_file_is_restored(self, tmp_path):
        repo = _repo(tmp_path, {"assets/data.bin": bytes(range(256))}, {"assets/data.bin": bytes(reversed(range(256)))})
        patch = split_commit_diff(repo, "HEAD~1", "HEAD", ["tests/**"])
        _reverse(repo, patch)
        assert (repo / "assets/data.bin").read_bytes() == bytes(range(256))

    def test_whitespace_is_not_rewritten(self, tmp_path):
        # 旧実装の --whitespace=fix は、戻した行の行末空白を消していた
        buggy = "let s = \"a\";   \nlet t = 1;\n"
        fix = "let s = \"a\";   \nlet t = 2;\n"
        repo = _repo(tmp_path, {"src/a.rs": buggy}, {"src/a.rs": "let s = \"b\";   \nlet t = 2;\n"})
        patch = split_commit_diff(repo, "HEAD~1", "HEAD", ["tests/**"])
        _reverse(repo, patch)
        assert (repo / "src/a.rs").read_text() == buggy

    def test_reverted_source_matches_the_buggy_commit(self, tmp_path):
        repo = _repo(tmp_path, {"src/lib.rs": _BUGGY_LIB, "src/b.rs": "x\n"}, {"src/lib.rs": _FIX_LIB, "src/b.rs": "y\n"})
        patch = split_commit_diff(repo, "HEAD~1", "HEAD", ["tests/**"])
        _reverse(repo, patch)
        assert (repo / "src/b.rs").read_text() == _git(repo, "show", "HEAD~1:src/b.rs")
        assert (repo / "src/lib.rs").read_text() == _git(repo, "show", "HEAD~1:src/lib.rs")


class TestInlineTestRanges:
    def test_ignores_braces_in_strings_and_comments(self):
        src = (
            'pub fn f() { let _ = "}{"; let _ = \'}\'; }\n'
            "#[cfg(test)]\n"
            "mod tests {\n"
            "    // }\n"
            '    #[test] fn t() { let _ = r#"}"#; }\n'
            "}\n"
            "fn after<'a>(x: &'a str) -> &'a str { x }\n"
        )
        assert RustAdapter().inline_test_ranges("src/lib.rs", src) == [(2, 6)]

    def test_test_attribute_variants(self):
        src = "#[tokio::test(flavor = \"multi_thread\")]\nasync fn a() {\n}\n\n#[test]\n#[should_panic]\nfn b() {}\n"
        assert RustAdapter().inline_test_ranges("src/lib.rs", src) == [(1, 3), (5, 7)]

    def test_non_rust_file(self):
        assert RustAdapter().inline_test_ranges("README.md", "#[test]\nfn a() {}\n") == []
