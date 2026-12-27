from __future__ import annotations

import subprocess

import pytest

from bug_prospector.adapters.language.base import FunctionSpan
from bug_prospector.adapters.language.rust import RustAdapter
from bug_prospector.core.changed_functions import (
    DiffChanges,
    changed_functions_in,
    diff_changes,
    find_changed_functions,
    function_owner,
    source_diff,
)


def _spans(src: str) -> list[tuple[str, int, int]]:
    return [(s.name, s.start, s.end) for s in RustAdapter().function_ranges("src/lib.rs", src)]


class TestRustFunctionRanges:
    def test_free_functions_methods_and_nested(self):
        src = (
            "pub fn a(x: u32) -> u32 {\n"      # 1
            "    fn inner() {}\n"               # 2
            "    x\n"                           # 3
            "}\n"                               # 4
            "impl S {\n"                        # 5
            "    pub(crate) async fn b(&self)\n"  # 6
            "    where Self: Sized\n"           # 7
            "    {\n"                           # 8
            "    }\n"                           # 9
            "}\n"                               # 10
        )
        assert _spans(src) == [("a", 1, 4), ("inner", 2, 2), ("b", 6, 9)]

    def test_declarations_pointer_types_and_macros_are_not_functions(self):
        src = (
            "trait T {\n"
            "    fn decl(&self) -> [u8; 4];\n"
            "    fn with_default(&self) {}\n"
            "}\n"
            "type F = fn(u8) -> u8;\n"
            "macro_rules! m { ($n:ident) => { fn $n() {} } }\n"
        )
        assert _spans(src) == [("with_default", 3, 3)]

    def test_semicolon_inside_brackets_and_braces_inside_strings(self):
        src = (
            "fn arr<const N: usize>(x: [u8; N]) -> usize {\n"
            "    let s = \"} fn fake() {\";\n"
            "    // fn commented() {\n"
            "    x.len()\n"
            "}\n"
        )
        assert _spans(src) == [("arr", 1, 5)]

    def test_raw_identifier(self):
        assert _spans("fn r#match() {}\n") == [("match", 1, 1)]

    def test_non_rust_file(self):
        assert RustAdapter().function_ranges("README.md", "fn a() {}\n") == []


class TestDiffChanges:
    def test_added_lines_and_deletion_points_skip_blank_and_comments(self):
        diff = (
            "diff --git a/src/a.rs b/src/a.rs\n"
            "--- a/src/a.rs\n"
            "+++ b/src/a.rs\n"
            "@@ -1,6 +1,6 @@\n"
            " fn f() {\n"
            "-    old();\n"
            "+    new();\n"
            "+\n"
            "+    // note\n"
            "     keep();\n"
            "-\n"
            "-    gone();\n"
            " }\n"
            "diff --git a/src/b.rs b/src/b.rs\n"
            "--- a/src/b.rs\n"
            "+++ b/src/b.rs\n"
            "@@ -1,2 +1,2 @@\n"
            "-// old comment\n"
            "+// new comment\n"
            " fn g() {}\n"
        )
        assert diff_changes(diff) == {"src/a.rs": DiffChanges(added=[2], deleted_before=[2, 6])}

    def test_deleted_file_is_ignored(self):
        diff = "--- a/src/a.rs\n+++ /dev/null\n@@ -1 +0,0 @@\n-fn f() {}\n"
        assert diff_changes(diff) == {}


SPANS = [FunctionSpan("outer", 1, 8), FunctionSpan("inner", 3, 5), FunctionSpan("other", 10, 12)]


class TestChangedFunctionsIn:
    def test_line_belongs_to_the_innermost_function(self):
        fns = changed_functions_in("a.rs", DiffChanges(added=[4]), SPANS)
        assert [(f.name, sorted(f.lines)) for f in fns] == [("inner", [3, 4, 5])]
        fns = changed_functions_in("a.rs", DiffChanges(added=[7]), SPANS)
        assert [(f.name, sorted(f.lines)) for f in fns] == [("outer", [1, 2, 6, 7, 8])]

    def test_deletion_counts_only_inside_one_function(self):
        # 11 行目の前（10 行目との間）の削除は other の内側、10 行目の前（9 行目は関数の外）の削除は数えない
        fns = changed_functions_in("a.rs", DiffChanges(deleted_before=[11, 10]), SPANS)
        assert [f.name for f in fns] == ["other"]

    def test_lines_outside_functions_and_inline_tests_are_ignored(self):
        assert changed_functions_in("a.rs", DiffChanges(added=[9]), SPANS) == []
        assert changed_functions_in("a.rs", DiffChanges(added=[11]), SPANS, test_ranges=[(9, 13)]) == []

    def test_function_owner(self):
        fns = {"a.rs": changed_functions_in("a.rs", DiffChanges(added=[2]), SPANS)}
        assert function_owner(fns, "a.rs", 6).name == "outer"
        assert function_owner(fns, "a.rs", 4) is None    # inner は変更していない
        assert function_owner(fns, "b.rs", 2) is None


def test_find_changed_functions_from_git(tmp_path):
    git = lambda *a: subprocess.run(["git", *a], cwd=tmp_path, check=True, capture_output=True, text=True).stdout
    git("init", "-q")
    (tmp_path / "src").mkdir()
    lib = tmp_path / "src/lib.rs"
    lib.write_text(
        "fn a() {\n    1\n}\n\nfn b() {\n    2\n}\n\n#[cfg(test)]\nmod tests {\n    fn t() { 3 }\n}\n",
        encoding="utf-8",
    )
    git("add", "-A")
    git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "buggy")
    lib.write_text(
        "fn a() {\n      1\n}\n\nfn b() {\n    2 + 1\n}\n\n#[cfg(test)]\nmod tests {\n    fn t() { 4 }\n}\n",
        encoding="utf-8",
    )
    git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-am", "fix")
    # a は字下げだけの変更（-w で消える）、tests::t はソースファイル内のテスト
    diff = source_diff(tmp_path, "HEAD~1", "HEAD", ["src/lib.rs"])
    fns = find_changed_functions(tmp_path, diff, RustAdapter())
    assert [(f.name, f.start, f.end) for f in fns["src/lib.rs"]] == [("b", 5, 7)]
    diff = source_diff(tmp_path, "HEAD~1", "HEAD", ["src/lib.rs"], ignore_whitespace=False)
    assert [f.name for f in find_changed_functions(tmp_path, diff, RustAdapter())["src/lib.rs"]] == ["a", "b"]
    assert source_diff(tmp_path, "HEAD~1", "HEAD", []) == ""
    with pytest.raises(RuntimeError):
        source_diff(tmp_path, "nope", "HEAD", ["src/lib.rs"])
