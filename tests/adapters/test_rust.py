from __future__ import annotations

import re
from pathlib import Path

import pytest

from bug_prospector.adapters.language.rust import RustAdapter

FIXTURES = Path(__file__).parent.parent / "fixtures"


@pytest.fixture
def adapter() -> RustAdapter:
    return RustAdapter()


class TestVerboseOutput:
    def test_simple_pass(self, adapter):
        results = adapter.parse_test_output("test foo::bar ... ok\n", "")
        assert len(results) == 1
        assert results[0].name == "foo::bar"
        assert results[0].passed is True

    def test_simple_fail(self, adapter):
        results = adapter.parse_test_output("test foo::bar ... FAILED\n", "")
        assert len(results) == 1
        assert results[0].name == "foo::bar"
        assert results[0].passed is False

    def test_should_panic_pass(self, adapter):
        results = adapter.parse_test_output(
            "test foo::bar - should panic ... ok\n", ""
        )
        assert len(results) == 1
        assert results[0].name == "foo::bar - should panic"
        assert results[0].passed is True

    def test_should_panic_fail(self, adapter):
        results = adapter.parse_test_output(
            "test foo::bar - should panic ... FAILED\n", ""
        )
        assert results[0].name == "foo::bar - should panic"
        assert results[0].passed is False

    def test_doctest_pass(self, adapter):
        results = adapter.parse_test_output(
            "test src/lib.rs - (line 47) ... ok\n", ""
        )
        assert len(results) == 1
        assert results[0].name == "src/lib.rs - (line 47)"
        assert results[0].passed is True

    def test_ignored_excluded(self, adapter):
        results = adapter.parse_test_output("test foo::bar ... ignored\n", "")
        assert results == []

    def test_duration_seconds(self, adapter):
        results = adapter.parse_test_output("test foo::bar ... ok (1.23s)\n", "")
        assert results[0].duration_seconds == pytest.approx(1.23)

    def test_duration_milliseconds(self, adapter):
        results = adapter.parse_test_output("test foo::bar ... ok (450ms)\n", "")
        assert results[0].duration_seconds == pytest.approx(0.45)

    def test_summary_line_not_parsed(self, adapter):
        line = (
            "test result: ok. 5 passed; 0 failed; 0 ignored; "
            "0 measured; 0 filtered out; finished in 0.01s\n"
        )
        assert adapter.parse_test_output(line, "") == []

    def test_running_line_not_parsed(self, adapter):
        assert adapter.parse_test_output("running 5 tests\n", "") == []

    def test_stderr_also_parsed(self, adapter):
        results = adapter.parse_test_output("", "test foo::bar ... ok\n")
        assert len(results) == 1
        assert results[0].passed is True

    def test_mixed_pass_fail(self, adapter):
        out = (
            "test foo::pass1 ... ok\n"
            "test foo::fail1 ... FAILED\n"
            "test foo::pass2 ... ok\n"
            "test foo::fail2 ... FAILED\n"
        )
        results = adapter.parse_test_output(out, "")
        assert len(results) == 4
        assert sum(1 for r in results if r.passed) == 2
        assert sum(1 for r in results if not r.passed) == 2

    def test_empty_output(self, adapter):
        assert adapter.parse_test_output("", "") == []


class TestExampleOutput:
    """Testing <path> ... ok/failed 形式（cargo test の example/UI テスト）。"""

    def test_example_pass(self, adapter):
        results = adapter.parse_test_output(
            "Testing examples/foo.md:6 ... ok 8ms 467us 700ns\n", ""
        )
        assert len(results) == 1
        assert results[0].name == "example::examples/foo.md:6"
        assert results[0].passed is True

    def test_example_fail_lowercase(self, adapter):
        """'Testing' 行の失敗ステータスは小文字 'failed'。"""
        results = adapter.parse_test_output(
            "Testing tests/ui/foo.toml ... failed 9ms 723us 800ns\n", ""
        )
        assert len(results) == 1
        assert results[0].name == "example::tests/ui/foo.toml"
        assert results[0].passed is False

    def test_example_ignored_excluded(self, adapter):
        results = adapter.parse_test_output(
            "Testing examples/README.md ... ignored\n", ""
        )
        assert results == []

    def test_example_duration_not_stored(self, adapter):
        """'Testing' 行のタイミングは括弧なし形式のため duration は None。"""
        results = adapter.parse_test_output(
            "Testing examples/foo.md:6 ... ok 8ms 467us 700ns\n", ""
        )
        assert results[0].duration_seconds is None

    def test_example_without_timing(self, adapter):
        results = adapter.parse_test_output(
            "Testing examples/foo.md:6 ... ok\n", ""
        )
        assert results[0].passed is True

    def test_mixed_pass_fail_examples(self, adapter):
        out = (
            "Testing examples/a.md:1 ... ok 5ms\n"
            "Testing tests/ui/b.toml ... failed 9ms\n"
            "Testing tests/ui/c.toml ... failed 10ms\n"
            "Testing examples/d.md:2 ... ignored\n"
        )
        results = adapter.parse_test_output(out, "")
        assert len(results) == 3  # ignored は除外
        assert sum(1 for r in results if r.passed) == 1
        assert sum(1 for r in results if not r.passed) == 2


class TestQuietOutput:
    """cargo test --quiet 形式（進捗ドットのみで個別テスト行なし）。"""

    def test_failures_section(self, adapter):
        out = (
            ".F..F\n"
            "failures:\n"
            "\n"
            "---- foo::bar stdout ----\n"
            "thread 'foo::bar' panicked at ...\n"
            "\n"
            "\n"
            "failures:\n"
            "    foo::bar\n"
            "    baz::qux\n"
            "\n"
            "test result: FAILED. 3 passed; 2 failed; 0 ignored; "
            "0 measured; finished in 0.01s\n"
        )
        results = adapter.parse_test_output(out, "")
        assert len(results) == 2
        assert {r.name for r in results} == {"foo::bar", "baz::qux"}
        assert all(not r.passed for r in results)

    def test_failures_section_single(self, adapter):
        out = (
            "F\n"
            "failures:\n"
            "\n"
            "---- only_fail stdout ----\n"
            "some output\n"
            "\n"
            "\n"
            "failures:\n"
            "    only_fail\n"
            "\n"
            "test result: FAILED. 0 passed; 1 failed; finished in 0.01s\n"
        )
        results = adapter.parse_test_output(out, "")
        assert len(results) == 1
        assert results[0].name == "only_fail"
        assert results[0].passed is False

    def test_no_failures_section_empty(self, adapter):
        out = ".\n\ntest result: ok. 1 passed; 0 failed; finished in 0.01s\n"
        results = adapter.parse_test_output(out, "")
        assert results == []


class TestIntegration:
    def test_full_output_with_failures(self, adapter):
        """output.txt 全体を使った統合テスト（失敗ケースを含む実際の cargo test 出力）。"""
        content = (FIXTURES / "rust_cargo_test_failed.txt").read_text(encoding="utf-8")
        results = adapter.parse_test_output(content, "")

        passed = [r for r in results if r.passed]
        failed = [r for r in results if not r.passed]
        names = {r.name for r in results}

        # 多数の通過と複数の失敗が記録される
        assert len(passed) > 800
        assert len(failed) >= 6  # ui_tests + 5 UI サブテスト

        # ui_tests は FAILED として記録される
        assert "ui_tests" in names
        assert not next(r for r in results if r.name == "ui_tests").passed

        # Testing ... failed のサブテストが FAILED として記録される
        failed_examples = [r for r in failed if r.name.startswith("example::")]
        assert len(failed_examples) >= 5

        # "should panic" テストが正しく取得される
        panic_tests = [r for r in results if "should panic" in r.name]
        assert len(panic_tests) > 0
        assert all(r.passed for r in panic_tests)

        # doctest が記録される
        doctest = next((r for r in results if "line 47" in r.name), None)
        assert doctest is None  # このフィクスチャには doctest がない

class TestInvalidateBuildFor:
    def test_touches_module_entry_points_of_ancestor_dirs(self, adapter, tmp_path):
        import os
        (tmp_path / "test_suite" / "tests" / "regression").mkdir(parents=True)
        harness = tmp_path / "test_suite" / "tests" / "regression.rs"
        harness.write_text("mod regression { automod::dir!(\"tests/regression\"); }\n")
        unrelated = tmp_path / "test_suite" / "tests" / "test_de.rs"
        unrelated.write_text("")
        os.utime(harness, (0, 0))
        os.utime(unrelated, (0, 0))
        (tmp_path / "test_suite" / "tests" / "regression" / "issue1.rs").write_text("#[test] fn t() {}\n")

        adapter.invalidate_build_for(tmp_path, ["test_suite/tests/regression/issue1.rs"])

        assert harness.stat().st_mtime > 0
        assert unrelated.stat().st_mtime == 0

    def test_never_touches_outside_the_worktree(self, adapter, tmp_path):
        import os
        outside = tmp_path / "wt.rs"  # worktree ディレクトリ自身の <dir>.rs に当たるファイル
        outside.write_text("")
        os.utime(outside, (0, 0))
        (tmp_path / "wt" / "tests").mkdir(parents=True)

        adapter.invalidate_build_for(tmp_path / "wt", ["tests/new.rs"])

        assert outside.stat().st_mtime == 0


# ---------------------------------------------------------------------------
# テストコマンドの補完・ビルド・テスト対象（doc/collection-quality-fix.md 4.2〜4.6節）
# ---------------------------------------------------------------------------

import shutil  # noqa: E402
import subprocess  # noqa: E402


def _workspace(tmp_path, members=("crates/a", "crates/b"), root_package=True):
    root = tmp_path / "ws"
    root.mkdir()
    # asdf でツールチェインを管理している環境では、一時ディレクトリでも cargo の版を決められるようにする
    tool_versions = Path(__file__).resolve().parents[2] / ".tool-versions"
    if tool_versions.exists():
        shutil.copy(tool_versions, root / ".tool-versions")
    toml = ""
    if root_package:
        toml += '[package]\nname = "root"\nversion = "0.1.0"\nedition = "2021"\n\n'
        (root / "src").mkdir()
        (root / "src" / "lib.rs").write_text("")
    toml += "[workspace]\nmembers = [" + ", ".join(f'"{m}"' for m in members) + "]\n"
    (root / "Cargo.toml").write_text(toml)
    for m in members:
        d = root / m
        (d / "src").mkdir(parents=True)
        (d / "src" / "lib.rs").write_text("")
        (d / "Cargo.toml").write_text(f'[package]\nname = "{d.name}"\nversion = "0.1.0"\nedition = "2021"\n')
    return root


class TestPrepareTestCommand:
    @pytest.mark.parametrize("command, expected", [
        ("cargo test", "cargo test --workspace --no-fail-fast"),
        ("RUSTFLAGS=--cap-lints=warn cargo test --features full",
         "RUSTFLAGS=--cap-lints=warn cargo test --workspace --no-fail-fast --features full"),
        ("cargo test --workspace -- --test-threads=1", "cargo test --no-fail-fast --workspace -- --test-threads=1"),
        ("cargo test -p foo", "cargo test --no-fail-fast -p foo"),
        ("cargo test --all --no-fail-fast", "cargo test --all --no-fail-fast"),
        ("pytest -q", "pytest -q"),
    ])
    def test_adds_flags_in_a_workspace(self, adapter, tmp_path, command, expected):
        (tmp_path / "Cargo.toml").write_text("[workspace]\nmembers = []\n")
        assert adapter.prepare_test_command(command, tmp_path) == expected

    def test_no_workspace_flag_for_single_package(self, adapter, tmp_path):
        (tmp_path / "Cargo.toml").write_text('[package]\nname = "x"\n')
        assert adapter.prepare_test_command("cargo test", tmp_path) == "cargo test --no-fail-fast"

    def test_build_command(self, adapter):
        assert adapter.build_command("cargo test --workspace --no-fail-fast -- --nocapture") == \
            "cargo test --no-run --workspace --no-fail-fast"
        assert adapter.build_command("pytest") is None


@pytest.mark.skipif(shutil.which("cargo") is None, reason="cargo is required")
class TestUncoveredPackages:
    def test_root_only_command_misses_member_crates(self, adapter, tmp_path):
        # ripgrep: `cargo test`（--workspace なし）はルートのパッケージしかテストしない
        root = _workspace(tmp_path)
        assert adapter.uncovered_packages(root, "cargo test", ["crates/a/src/lib.rs", "src/lib.rs"]) == ["a"]

    def test_workspace_command_covers_all(self, adapter, tmp_path):
        root = _workspace(tmp_path)
        assert adapter.uncovered_packages(root, "cargo test --workspace", ["crates/b/src/lib.rs"]) == []

    def test_package_selection(self, adapter, tmp_path):
        root = _workspace(tmp_path)
        assert adapter.uncovered_packages(root, "cargo test -p a", ["crates/a/src/lib.rs", "crates/b/src/lib.rs"]) == ["b"]

    @pytest.mark.parametrize("command", [
        "cargo test --workspace --no-fail-fast --exclude b",
        "cargo test --workspace --exclude=b",
        "cargo test --all --exclude b",
    ])
    def test_excluded_package_is_uncovered(self, adapter, tmp_path, command):
        # nushell: --workspace --exclude nu_plugin_polars
        root = _workspace(tmp_path)
        assert adapter.uncovered_packages(root, command, ["crates/a/src/lib.rs", "crates/b/src/lib.rs"]) == ["b"]

    def test_changed_packages(self, adapter, tmp_path):
        root = _workspace(tmp_path)
        files = ["crates/b/src/lib.rs", "src/lib.rs", "crates/b/src/x.rs", "README.md"]
        assert adapter.changed_packages(root, files) == ["b", "root"]


class TestFailedBuildTargets:
    def test_extracts_targets(self, adapter):
        out = (
            "error[E0425]: cannot find function `bar`\n"
            'error: could not compile `serde_test_suite` (test "regression") due to 1 previous error\n'
            "error: could not compile `foo` (lib test) due to 2 previous errors\n"
            "error: could not compile `bar`\n"
        )
        assert adapter.failed_build_targets(out) == [
            'serde_test_suite (test "regression")', "foo (lib test)", "bar",
        ]


class TestTargetsInOutput:
    def test_same_name_in_different_targets_is_distinguished(self, adapter):
        out = (
            "     Running unittests src/lib.rs (target/debug/deps/serde-0123456789abcdef)\n"
            "test tests::basic ... ok\n"
            "     Running tests/test_de.rs (target/debug/deps/test_de-fedcba9876543210)\n"
            "test tests::basic ... FAILED\n"
            "\nfailures:\n\n---- tests::basic stdout ----\npanic\n\nfailures:\n    tests::basic\n\n"
            "test result: FAILED. 0 passed; 1 failed\n"
            "   Doc-tests serde\n"
            "test src/lib.rs - (line 3) ... ok\n"
        )
        cases = adapter.parse_test_output(out, "")
        assert [(c.key, c.passed) for c in cases] == [
            ("unittests src/lib.rs (serde)::tests::basic", True),
            ("tests/test_de.rs (test_de)::tests::basic", False),
            ("doctests (serde)::src/lib.rs - (line 3)", True),
        ]

    def test_failures_summary_is_read_per_target(self, adapter):
        # 異常終了で verbose 行が出なかった失敗は、テスト対象ごとの failures: 一覧から補う
        out = (
            "     Running tests/a.rs (target/debug/deps/a-0123456789abcdef)\n"
            "\nfailures:\n    crashed_a\n\ntest result: FAILED.\n"
            "     Running tests/b.rs (target/debug/deps/b-0123456789abcdef)\n"
            "\nfailures:\n    crashed_b\n\ntest result: FAILED.\n"
        )
        assert [c.key for c in adapter.parse_test_output(out, "")] == [
            "tests/a.rs (a)::crashed_a", "tests/b.rs (b)::crashed_b",
        ]


@pytest.mark.skipif(shutil.which("cargo") is None, reason="cargo is required")
def test_toolchain_version(adapter):
    version = adapter.toolchain_version(Path(__file__).resolve().parents[2])
    assert version.startswith("rustc ") and "; cargo " in version


# ---------------------------------------------------------------------------
# language.optional_features（doc/test-generation.md 6.3.3節）
# ---------------------------------------------------------------------------

def _add_features(manifest: Path, features: list[str]) -> None:
    text = manifest.read_text()
    block = "[features]\n" + "".join(f"{f} = []\n" for f in features)
    # [workspace] より前（[package] の直後）に置く
    if "[workspace]" in text:
        head, _, tail = text.partition("[workspace]")
        manifest.write_text(head + block + "\n[workspace]" + tail)
    else:
        manifest.write_text(text + "\n" + block)


@pytest.mark.skipif(shutil.which("cargo") is None, reason="cargo is required")
class TestApplyOptionalFeatures:
    def test_enables_only_features_that_exist(self, adapter, tmp_path):
        root = _workspace(tmp_path)
        _add_features(root / "Cargo.toml", ["wrap_help"])
        _add_features(root / "crates" / "a" / "Cargo.toml", ["unstable-dynamic"])
        cmd = adapter.apply_optional_features(
            "RUSTFLAGS=x cargo test --workspace -- --nocapture", root,
            ["wrap_help", "env", "a/unstable-dynamic", "a/gone", "missing/x"],
        )
        assert cmd == "RUSTFLAGS=x cargo test --features wrap_help,a/unstable-dynamic --workspace -- --nocapture"

    def test_unqualified_feature_in_virtual_workspace_targets_members(self, adapter, tmp_path):
        root = _workspace(tmp_path, root_package=False)
        _add_features(root / "crates" / "b" / "Cargo.toml", ["serde"])
        assert adapter.apply_optional_features("cargo test --workspace", root, ["serde"]) == \
            "cargo test --features b/serde --workspace"

    def test_unchanged_when_nothing_applies(self, adapter, tmp_path):
        root = _workspace(tmp_path)
        assert adapter.apply_optional_features("cargo test", root, ["nope"]) == "cargo test"
        assert adapter.apply_optional_features("cargo test", root, []) == "cargo test"
        assert adapter.apply_optional_features("pytest", root, ["x"]) == "pytest"

    def test_build_command_keeps_features(self, adapter, tmp_path):
        root = _workspace(tmp_path)
        _add_features(root / "Cargo.toml", ["full"])
        cmd = adapter.apply_optional_features("cargo test --workspace", root, ["full"])
        assert adapter.build_command(cmd) == "cargo test --no-run --features full --workspace"


class TestForbiddenTestConstructs:
    @pytest.mark.parametrize("line", [
        '    let src = include_str!("../../src/env/shells.rs");',
        '    let s = std::fs::read_to_string("src/lib.rs").unwrap();',
        '    let p = Path::new(env!("CARGO_MANIFEST_DIR")).join("src/env/shells.rs");',
        '    let cargo = env!("CARGO");',
        '    let cargo = std::env::var_os("CARGO").unwrap();',
        '    let out = Command::new("cargo").args(["test"]).output();',
        '    let bin = snapbox::cmd::compile_example("dynamic", []).unwrap();',
    ])
    def test_detects(self, adapter, line):
        assert any(re.search(c.pattern, line) for c in adapter.forbidden_test_constructs())

    @pytest.mark.parametrize("line", [
        '    dir.create("src/main.rs", "fn main() {}");',
        '    let cmd = snapbox::cmd::Command::new(snapbox::cmd::cargo_bin!("stdio-fixture"));',
        '    let data = include_str!("fixtures/input.toml");',
        '    assert_eq!(cmd.render_usage().to_string(), "Usage: prog");',
    ])
    def test_allows(self, adapter, line):
        assert not any(re.search(c.pattern, line) for c in adapter.forbidden_test_constructs())
