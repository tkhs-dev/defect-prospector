from __future__ import annotations

from bug_prospector.core.models.record import FILE_ADDED, FILE_MODIFIED, GeneratedTestFile
from bug_prospector.core.test_lint import ForbiddenConstruct, changed_existing_lines, lint_generated_test


def _modified(diff: str, path: str = "tests/misc.rs") -> GeneratedTestFile:
    return GeneratedTestFile(path=path, change=FILE_MODIFIED, content="", diff=diff)


_APPEND_ONLY = """\
diff --git a/tests/misc.rs b/tests/misc.rs
--- a/tests/misc.rs
+++ b/tests/misc.rs
@@ -10,3 +10,8 @@
 fn existing() {
     assert!(true);
 }
+
+#[test]
+fn new_case() {
+    assert!(true);
+}
"""

# ripgrep #3224: 新しいテストを差し込むついでに既存の行の空白を書き換えた
_REWRITES_EXISTING = """\
--- a/tests/misc.rs
+++ b/tests/misc.rs
@@ -1,2 +1,6 @@
-rgtest!(compressed_gzip_by_magic, |dir: Dir, mut cmd: TestCommand| {
+rgtest!(new_case, |dir: Dir, mut cmd: TestCommand| {
+    eqnice!("x", cmd.stdout());
+});
+
+rgtest!(compressed_gzip_by_magic,|dir: Dir, mut cmd: TestCommand| {
"""

# git diff が閉じ括弧の位置をずらして "-" と "+" に分けた（実質は追記だけ）
_SHIFTED_BRACE = """\
--- a/tests/a.rs
+++ b/tests/a.rs
@@ -1,3 +1,7 @@
 fn a() {
-}
+}
+
+fn b() {
+}
\\ No newline at end of file
"""


class TestChangedExistingLines:
    def test_pure_addition(self):
        assert changed_existing_lines(_APPEND_ONLY) == []

    def test_whitespace_rewrite_of_existing_line(self):
        assert changed_existing_lines(_REWRITES_EXISTING) == [
            "rgtest!(compressed_gzip_by_magic, |dir: Dir, mut cmd: TestCommand| {",
        ]

    def test_lines_moved_by_diff_alignment_are_not_changes(self):
        assert changed_existing_lines(_SHIFTED_BRACE) == []

    def test_deleting_blank_lines_is_ignored(self):
        assert changed_existing_lines("--- a/x\n+++ b/x\n@@ -1,2 +1,1 @@\n-\n x\n") == []


class TestLintGeneratedTest:
    def test_clean_addition_passes(self):
        assert lint_generated_test([_modified(_APPEND_ONLY)]) == []

    def test_rejects_modified_existing_lines(self):
        [problem] = lint_generated_test([_modified(_REWRITES_EXISTING)])
        assert "tests/misc.rs" in problem and "compressed_gzip_by_magic" in problem

    def test_rejects_non_test_and_deleted_files(self):
        problems = lint_generated_test([], non_test_paths=["src/lib.rs"], deleted_paths=["tests/old.rs"])
        assert len(problems) == 2
        assert any("src/lib.rs" in p for p in problems) and any("tests/old.rs" in p for p in problems)

    def test_rejects_stray_files(self):
        # toml #1097: テストパターン内に "x" だけのファイルが残っていた
        stray = GeneratedTestFile(path="tests/parse_value.rs.new", change=FILE_ADDED, content="x\n",
                                  diff="+++ b/tests/parse_value.rs.new\n+x\n")
        [problem] = lint_generated_test([stray])
        assert "parse_value.rs.new" in problem

    def test_forbidden_construct_on_added_lines_only(self):
        rule = ForbiddenConstruct(r"include_str!", "reads source")
        added = _modified("+++ b/tests/a.rs\n+    let s = include_str!(\"../src/a.rs\");\n")
        context = _modified("+++ b/tests/a.rs\n     let s = include_str!(\"../src/a.rs\");\n+fn x() {}\n")
        [problem] = lint_generated_test([added], forbidden=[rule])
        assert "reads source" in problem and "include_str!" in problem
        assert lint_generated_test([context], forbidden=[rule]) == []
