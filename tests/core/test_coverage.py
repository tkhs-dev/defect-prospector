from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from bug_prospector.adapters.language.rust import RustAdapter
from bug_prospector.config import ProjectConfig
from bug_prospector.core.coverage import (
    FileCoverage,
    changed_lines,
    compute_metrics,
    executables_from_cargo_messages,
    existing_cases,
    filtered_test_command,
    instrumented_command,
    is_coverage_candidate,
    needs_measurement,
    parse_lcov,
    parse_sample_size,
    select_records,
    split_case_key,
    summarize,
    to_lcov,
    workspace_files,
)
from bug_prospector.core.models.record import (
    COV_ERROR,
    COV_MEASURED,
    CoverageInfo,
    CoverageMetrics,
    FunctionCoverage,
    GeneratedTestInfo,
    TestCaseResult,
    TestRunResult,
    ValidationResult,
)
from tests.core.test_storage import _record

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)


def _generated(case_names=("tests/x.rs (x)::repro",), generated_at=NOW) -> GeneratedTestInfo:
    return GeneratedTestInfo(
        file_path="tests/x.rs", function_name="repro", source_code="#[test] fn repro() {}\n",
        framework="rust", provider="p", model="m", attempts=1, confirmed=True,
        generated_at=generated_at, case_names=list(case_names),
    )


def _metrics(covered: int, lines: int, total_covered: int = 5, total: int = 10) -> CoverageMetrics:
    return CoverageMetrics(
        cases=["c"], cases_run=["c"], cases_failed=[], changed_lines=lines, changed_lines_covered=covered,
        changed_lines_total=lines, total_lines=total, total_lines_covered=total_covered,
    )


class TestChangedLines:
    def test_added_lines_on_the_fix_side(self):
        patch = (
            "diff --git a/src/lib.rs b/src/lib.rs\n"
            "--- a/src/lib.rs\n+++ b/src/lib.rs\n"
            "@@ -10,3 +10,4 @@ fn f() {\n"
            "     let a = 1;\n"
            "-    let b = 2;\n"
            "+    let b = 3;\n"
            "+\n"
            "+    check(b);\n"
            "     a\n"
            "@@ -40,2 +41,1 @@\n"
            "-    removed();\n"
            "     kept();\n"
        )
        assert changed_lines(patch) == {"src/lib.rs": [11, 13]}

    def test_new_file_and_deleted_file(self):
        patch = (
            "diff --git a/src/new.rs b/src/new.rs\nnew file mode 100644\n--- /dev/null\n+++ b/src/new.rs\n"
            "@@ -0,0 +1,2 @@\n+fn a() {}\n+fn b() {}\n"
            "diff --git a/src/old.rs b/src/old.rs\ndeleted file mode 100644\n--- a/src/old.rs\n+++ /dev/null\n"
            "@@ -1,1 +0,0 @@\n-fn c() {}\n"
        )
        assert changed_lines(patch) == {"src/new.rs": [1, 2]}


LCOV = """\
SF:/w/src/lib.rs
FN:3,_RNvCs_f
FN:10,_RNvCs_g
FNDA:2,_RNvCs_f
FNDA:0,_RNvCs_g
FNF:2
FNH:1
DA:3,2
DA:4,2
DA:10,0
DA:11,0
LF:4
LH:2
end_of_record
SF:/home/u/.cargo/registry/src/dep/lib.rs
DA:1,1
end_of_record
"""


class TestLcov:
    def test_parse(self):
        files = parse_lcov(LCOV)
        lib = files["/w/src/lib.rs"]
        assert lib.lines == {3: 2, 4: 2, 10: 0, 11: 0}
        assert lib.functions == {"_RNvCs_f": (3, 2), "_RNvCs_g": (10, 0)}

    def test_function_with_end_line(self):
        files = parse_lcov("SF:a.rs\nFN:3,9,f\nFNDA:1,f\nend_of_record\n")
        assert files["a.rs"].functions == {"f": (3, 1)}

    def test_round_trip(self):
        files = parse_lcov(LCOV)
        assert parse_lcov(to_lcov(files)) == files


class TestWorkspaceFiles:
    def test_keeps_workspace_sources_only(self, tmp_path):
        src = tmp_path / "src"
        src.mkdir()
        (src / "lib.rs").write_text(
            "pub fn f() -> i32 {\n    1\n}\n\n#[cfg(test)]\nmod tests {\n    #[test]\n    fn t() {}\n}\n",
            encoding="utf-8",
        )
        files = {
            str(src / "lib.rs"): FileCoverage(lines={1: 1, 2: 1, 7: 1, 8: 1}, functions={"f": (1, 1), "t": (8, 1)}),
            str(tmp_path / "tests" / "it.rs"): FileCoverage(lines={1: 1}),
            str(tmp_path / "target" / "debug" / "build" / "out.rs"): FileCoverage(lines={1: 1}),
            "/elsewhere/dep.rs": FileCoverage(lines={1: 1}),
        }
        result = workspace_files(
            files, tmp_path, ["tests/**"], ["target"], inline_test_ranges=RustAdapter().inline_test_ranges,
        )
        assert list(result) == ["src/lib.rs"]
        assert result["src/lib.rs"].lines == {1: 1, 2: 1}
        assert result["src/lib.rs"].functions == {"f": (1, 1)}


class TestComputeMetrics:
    def test_changed_line_coverage(self):
        files = {
            "src/a.rs": FileCoverage(lines={1: 1, 2: 0, 3: 4, 9: 0}, functions={"f": (1, 1), "g": (9, 0)}),
            "src/b.rs": FileCoverage(lines={1: 0}),
        }
        changed = {"src/a.rs": [2, 3, 5], "src/c.rs": [1]}   # 5 は計装されない行、c.rs は計測結果に無い
        m = compute_metrics(files, changed, ["k1", "k2"], ["k1"], [])
        assert (m.changed_lines, m.changed_lines_covered, m.changed_lines_total) == (2, 1, 4)
        assert m.changed_lines_uncovered == {"src/a.rs": [2]}
        assert m.changed_files_unmeasured == ["src/c.rs"]
        assert (m.changed_files_lines, m.changed_files_lines_covered) == (4, 2)
        assert (m.total_lines, m.total_lines_covered) == (5, 2)
        assert (m.total_functions, m.total_functions_covered) == (2, 1)
        assert m.changed_line_ratio == 0.5

    def test_functions_are_counted_by_start_line(self):
        # 同じ関数が単体テスト用ビルドと統合テストのビルドとで別シンボルとして現れる
        fc = FileCoverage(lines={1: 1, 11: 0}, functions={
            "_RNvCsA_4demo1f": (1, 0), "_RNvCsB_4demo1f": (1, 1),
            "_RNvCsA_4demo1g": (11, 0), "_RNvCsB_4demo1g": (11, 0),
        })
        m = compute_metrics({"src/lib.rs": fc}, {}, [], [], [])
        assert (m.total_functions, m.total_functions_covered) == (2, 1)

    def test_changed_function_coverage(self):
        from bug_prospector.core.changed_functions import ChangedFunction

        files = {"src/a.rs": FileCoverage(lines={1: 1, 2: 1, 3: 0, 5: 0, 6: 0, 7: 0})}
        functions = {
            "src/a.rs": [
                ChangedFunction("src/a.rs", "f", 1, 3, frozenset({1, 2, 3, 4})),   # 4 は計装されない行
                ChangedFunction("src/a.rs", "g", 5, 7, frozenset({5, 6, 7})),
            ],
            "src/gone.rs": [ChangedFunction("src/gone.rs", "h", 1, 2, frozenset({1, 2}))],   # 計測結果に無い
        }
        m = compute_metrics(files, {"src/a.rs": [2]}, [], [], [], functions)
        assert m.changed_functions == [
            FunctionCoverage("src/a.rs", "f", 1, 3, lines=3, covered=2),
            FunctionCoverage("src/a.rs", "g", 5, 7, lines=3, covered=0),
            FunctionCoverage("src/gone.rs", "h", 1, 2, lines=0, covered=0),
        ]
        assert (m.changed_function_lines, m.changed_function_lines_covered) == (6, 2)
        assert m.changed_function_line_ratio == pytest.approx(1 / 3)
        assert (m.changed_functions_measured, m.changed_functions_entered) == (2, 1)
        assert m.changed_function_entry_ratio == 0.5
        assert compute_metrics(files, {}, [], [], []).changed_function_line_ratio is None

    def test_no_instrumented_changed_line(self):
        m = compute_metrics({}, {}, [], [], [])
        assert m.changed_line_ratio is None and m.line_ratio is None


class TestCommands:
    def test_inline_rustflags_are_moved_to_the_environment(self):
        cmd = "__CARGO_X=1 RUSTFLAGS=--cap-lints=warn cargo test --workspace --no-fail-fast"
        rest, flags = instrumented_command(cmd, "-C opt-level=1")
        assert rest == "__CARGO_X=1 cargo test --workspace --no-fail-fast"
        assert flags == "--cap-lints=warn -C instrument-coverage"

    def test_quoted_inline_rustflags(self):
        rest, flags = instrumented_command("RUSTFLAGS='--cap-lints=warn -Dfoo' cargo test")
        assert rest == "cargo test"
        assert flags == "--cap-lints=warn -Dfoo -C instrument-coverage"

    def test_inherited_rustflags_without_inline(self):
        assert instrumented_command("cargo test", "-Cdebuginfo=0") == (
            "cargo test", "-Cdebuginfo=0 -C instrument-coverage",
        )

    def test_filters(self):
        assert filtered_test_command("cargo test --workspace", ["a::b", "c", "a::b"]) == \
            "cargo test --workspace -- a::b c --exact"
        assert filtered_test_command("cargo test -- --test-threads=1", ["x y"]) == \
            "cargo test -- --test-threads=1 'x y' --exact"
        # #[should_panic] のテストは出力の名前に " - should panic" が付くが、フィルタには付けない
        assert filtered_test_command("cargo test", ["m::p - should panic", "m::q"]) == \
            "cargo test -- m::p m::q --exact"

    @pytest.mark.parametrize("key,expected", [
        ("tests/x.rs (x)::mod_a::repro", ("tests/x.rs (x)", "mod_a::repro")),
        ("unittests src/lib.rs (clap)::parser::t", ("unittests src/lib.rs (clap)", "parser::t")),
        ("doctests (clap)::src/lib.rs - f (line 3)", ("doctests (clap)", "src/lib.rs - f (line 3)")),
        ("plain::name", ("", "plain::name")),
    ])
    def test_split_case_key(self, key, expected):
        assert split_case_key(key) == expected

    def test_executables_from_cargo_messages(self):
        lines = [
            json.dumps({"reason": "compiler-artifact", "target": {"kind": ["lib"]}, "executable": None}),
            json.dumps({"reason": "compiler-artifact", "target": {"kind": ["test"]}, "executable": "/t/deps/x-1"}),
            json.dumps({"reason": "compiler-artifact", "target": {"kind": ["custom-build"]}, "executable": "/t/b"}),
            json.dumps({"reason": "compiler-artifact", "target": {"kind": ["bin"]}, "executable": "/t/rg"}),
            json.dumps({"reason": "build-finished", "success": True}),
            "   Compiling foo v0.1.0",
        ]
        assert executables_from_cargo_messages("\n".join(lines)) == ["/t/deps/x-1", "/t/rg"]


class TestSelection:
    def _records(self, n: int):
        records = []
        for i in range(n):
            r = _record(f"bug-{i:02d}")
            r.reproduction.generated_test = _generated()
            records.append(r)
        return records

    def test_all_records_sorted_by_id(self):
        records = self._records(5)
        assert [r.id for r in select_records(list(reversed(records)), None, 0)] == [r.id for r in records]

    def test_sample_is_reproducible_regardless_of_order(self):
        records = self._records(30)
        a = select_records(records, "7", 42)
        b = select_records(list(reversed(records)), "7", 42)
        assert [r.id for r in a] == [r.id for r in b]
        assert len(a) == 7 and len({r.id for r in a}) == 7

    @pytest.mark.parametrize("text,population,expected", [
        ("5", 10, 5), ("50", 10, 10), ("10%", 25, 3), ("100%", 4, 4),
    ])
    def test_parse_sample_size(self, text, population, expected):
        assert parse_sample_size(text, population) == expected

    @pytest.mark.parametrize("text", ["0", "-1", "0%", "150%", "abc"])
    def test_invalid_sample_size(self, text):
        with pytest.raises(ValueError):
            parse_sample_size(text, 10)

    def test_candidates_and_remeasurement(self):
        r = _record("bug-1")
        assert not is_coverage_candidate(r)
        r.reproduction.generated_test = _generated()
        assert is_coverage_candidate(r)
        assert needs_measurement(r)

        r.coverage = CoverageInfo(status=COV_MEASURED, measured_at=NOW, test_generated_at=NOW, generated=_metrics(1, 2))
        assert not needs_measurement(r)
        assert needs_measurement(r, remeasure=True)
        # 生成テストを作り直したら計測し直す
        r.reproduction.generated_test = _generated(generated_at=NOW + timedelta(days=1))
        assert needs_measurement(r)
        # エラーは毎回やり直す
        r.coverage = CoverageInfo(status=COV_ERROR, measured_at=NOW, test_generated_at=NOW + timedelta(days=1))
        assert needs_measurement(r)


def test_existing_cases_are_the_flipped_stable_cases():
    r = _record("bug-1")
    fix = TestRunResult(passed=True, exit_code=0, test_cases=[
        TestCaseResult("a", True, target="t (x)"), TestCaseResult("b", True, target="t (x)"),
        TestCaseResult("c", True, target="t (x)"),
    ])
    buggy = TestRunResult(passed=False, exit_code=1, test_cases=[
        TestCaseResult("a", False, target="t (x)"), TestCaseResult("b", True, target="t (x)"),
        TestCaseResult("c", False, target="t (x)"),
    ])
    r.validation = ValidationResult(status="valid", fix_result=fix, buggy_result=buggy, flaky_tests=["t (x)::c"])
    assert existing_cases(r) == ["t (x)::a"]
    r.validation = replace(r.validation, status="llm_valid")
    assert existing_cases(r) == []


def test_summarize():
    records = []
    for i, (cov, lines, existing) in enumerate([(0, 4, None), (2, 4, (4, 4)), (3, 3, (1, 3)), (0, 0, None)]):
        r = _record(f"bug-{i}")
        r.reproduction.generated_test = _generated()
        r.coverage = CoverageInfo(
            status=COV_MEASURED, measured_at=NOW, test_generated_at=NOW, generated=_metrics(cov, lines),
            existing=_metrics(*existing) if existing else None,
        )
        records.append(r)
    stale = _record("bug-stale")
    stale.reproduction.generated_test = _generated(generated_at=NOW + timedelta(days=1))
    stale.coverage = CoverageInfo(status=COV_MEASURED, measured_at=NOW, test_generated_at=NOW, generated=_metrics(1, 1))
    error = _record("bug-error")
    error.coverage = CoverageInfo(status=COV_ERROR, measured_at=NOW, detail="no tools")
    records += [stale, error, _record("bug-none")]

    s = summarize(records)
    assert s["status"] == {"measured": 4, "error": 1}
    assert s["stale"] == 1
    g = s["generated"]["changed_line_coverage"]
    assert s["generated"]["records"] == 4
    assert g["distribution"] == {"0%": 1, "50-99%": 1, "100%": 1, "n/a": 1}
    assert g["pooled"] == round(5 / 11, 4)
    assert g["median"] == 0.5
    assert s["existing"]["records"] == 2
    assert s["paired_changed_line_coverage"] == {"generated_higher": 1, "equal": 0, "existing_higher": 1, "n/a": 0}
    # 変更関数の情報が無いレコードは n/a
    assert s["generated"]["changed_function_line_coverage"]["distribution"] == {"n/a": 4}
    assert s["paired_changed_function_line_coverage"]["n/a"] == 2


def test_summarize_changed_functions_and_outdated():
    def metrics(*fns):
        m = _metrics(1, 1)
        m.changed_functions = [FunctionCoverage("src/a.rs", f"f{i}", i, i, lines=n, covered=c) for i, (c, n) in enumerate(fns)]
        return m

    records = []
    for i, gen in enumerate([metrics((2, 4), (0, 2)), metrics((3, 3)), metrics((0, 0))]):
        r = _record(f"bug-{i}")
        r.reproduction.generated_test = _generated()
        r.coverage = CoverageInfo(status=COV_MEASURED, measured_at=NOW, test_generated_at=NOW, generated=gen)
        records.append(r)
    old = _record("bug-old")
    old.reproduction.generated_test = _generated()
    old.coverage = CoverageInfo(
        status=COV_MEASURED, measured_at=NOW, test_generated_at=NOW, generated=_metrics(1, 1), method_version=1,
    )
    records.append(old)
    s = summarize(records)
    assert s["outdated"] == 1 and s["status"] == {"measured": 3}
    fl, fe = s["generated"]["changed_function_line_coverage"], s["generated"]["changed_function_entry"]
    assert fl["pooled"] == round(5 / 9, 4) and fl["distribution"] == {"1-49%": 1, "100%": 1, "n/a": 1}
    assert fe["pooled"] == round(2 / 3, 4) and fe["distribution"] == {"50-99%": 1, "100%": 1, "n/a": 1}


def test_outdated_coverage_is_remeasured():
    r = _record("bug-1")
    r.reproduction.generated_test = _generated()
    r.coverage = CoverageInfo(status=COV_MEASURED, measured_at=NOW, test_generated_at=NOW, generated=_metrics(1, 1))
    assert not needs_measurement(r)
    r.coverage.method_version = 1
    assert r.coverage.is_outdated and needs_measurement(r)
    # 版の無い保存データは版 1
    assert CoverageInfo.from_dict({"status": COV_MEASURED, "measured_at": NOW.isoformat()}).method_version == 1


def test_coverage_survives_storage_round_trip(tmp_path):
    from bug_prospector.core.storage import Storage

    storage = Storage(tmp_path / "dataset")
    r = _record("bug-1")
    r.reproduction.generated_test = _generated()
    m = _metrics(1, 2)
    m.changed_lines_uncovered = {"src/a.rs": [3]}
    m.changed_functions = [FunctionCoverage("src/a.rs", "f", 1, 9, lines=5, covered=2)]
    r.coverage = CoverageInfo(
        status=COV_MEASURED, measured_at=NOW, toolchain="rustc 1.90.0", test_generated_at=NOW, generated=m,
    )
    storage.save(r)
    loaded = storage.get("bug-1").coverage
    assert loaded == r.coverage
    assert not loaded.is_stale(storage.get("bug-1").reproduction.generated_test)


def test_coverage_config(tmp_path):
    path = tmp_path / "p.yaml"
    path.write_text(
        "project_id: p\nrepo: {url: https://github.com/a/b}\ntracker: {url: https://github.com/a/b}\n"
        "coverage: {llvm_tools_dir: /opt/llvm/bin, save_lcov: false}\n",
        encoding="utf-8",
    )
    cfg = ProjectConfig.from_file(path).coverage
    assert cfg.llvm_tools_dir == "/opt/llvm/bin" and cfg.save_lcov is False
    assert cfg.target_dir == "target/bp-coverage" and cfg.install_llvm_tools is True

    path.write_text(path.read_text(encoding="utf-8").replace("save_lcov", "save_lcvo"), encoding="utf-8")
    with pytest.raises(ValueError, match="save_lcvo"):
        ProjectConfig.from_file(path)
