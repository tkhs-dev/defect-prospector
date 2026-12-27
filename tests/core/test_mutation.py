from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone

import pytest

from bug_prospector.config import ProjectConfig
from bug_prospector.core.models.record import (
    COV_ERROR,
    COV_MEASURED,
    MUT_CAUGHT,
    MUT_ERROR,
    MUT_MISSED,
    MUT_TIMEOUT,
    MUT_UNVIABLE,
    MutantResult,
    MutationInfo,
    MutationMetrics,
    SCOPE_FUNCTION,
    SCOPES,
)
from bug_prospector.core.mutation import (
    Mutant,
    MutationError,
    _Listing,
    affected_lines,
    applicable_patch,
    choose_mutants,
    classify,
    fallback_target,
    in_scope,
    mutated_functions,
    needs_analysis,
    on_changed_lines,
    parse_mutant_list,
    reach,
    relocate,
    significant_lines,
    summarize,
)
from tests.core.test_coverage import _generated
from tests.core.test_storage import _record

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)

# cargo mutants --list --json --diff の1件（実際の出力を短くしたもの）
_DIFF = (
    "--- src/lib.rs\n"
    "+++ replace && with || in f\n"
    "@@ -1,3 +1,3 @@\n"
    " pub fn f(a: bool, b: bool) -> bool {\n"
    "-    a && b\n"
    "+    a || /* ~ changed by cargo-mutants ~ */ b\n"
    " }\n"
)
_LISTING = [
    {
        "diff": _DIFF,
        "file": "src/lib.rs",
        "function": {"function_name": "f", "return_type": "-> bool"},
        "genre": "BinaryOperator",
        "name": "src/lib.rs:2:7: replace && with || in f",
        "package": "p",
        "replacement": "||",
        "span": {"start": {"line": 2, "column": 7}, "end": {"line": 2, "column": 9}},
    },
    {
        "diff": "--- src/lib.rs\n+++ x\n@@ -1 +1 @@\n-a\n+b\n",
        "file": "src/lib.rs",
        "genre": "FnValue",
        "name": "src/lib.rs:2:5: replace f -> bool with true",
        "span": {"start": {"line": 2, "column": 5}, "end": {"line": 2, "column": 11}},
    },
]


def test_parse_mutant_list_sorted_by_name():
    mutants = parse_mutant_list(json.dumps(_LISTING))
    assert [m.name for m in mutants] == [
        "src/lib.rs:2:5: replace f -> bool with true",
        "src/lib.rs:2:7: replace && with || in f",
    ]
    assert mutants[1].line == 2 and mutants[1].genre == "BinaryOperator" and mutants[1].diff == _DIFF


def test_parse_mutant_list_empty_output_means_no_mutant():
    # cargo-mutants は対象の変異が無いと何も出力しない
    assert parse_mutant_list("") == []
    assert parse_mutant_list("\n") == []
    assert parse_mutant_list("[]") == []


def test_parse_mutant_list_rejects_non_json():
    with pytest.raises(MutationError):
        parse_mutant_list("error: something")


def test_applicable_patch_applies_with_git(tmp_path):
    repo = tmp_path / "r"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "lib.rs").write_text("pub fn f(a: bool, b: bool) -> bool {\n    a && b\n}\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    mutant = parse_mutant_list(json.dumps(_LISTING[:1]))[0]
    patch = applicable_patch(mutant)
    assert patch.startswith("--- a/src/lib.rs\n+++ b/src/lib.rs\n@@ ")
    (tmp_path / "m.diff").write_text(patch, encoding="utf-8")
    subprocess.run(["git", "apply", str(tmp_path / "m.diff")], cwd=repo, check=True)
    assert "a || /* ~ changed by cargo-mutants ~ */ b" in (repo / "src" / "lib.rs").read_text(encoding="utf-8")


def test_applicable_patch_rejects_unexpected_diff():
    with pytest.raises(MutationError):
        applicable_patch(Mutant(name="m", file="a.rs", line=1, genre="", diff="garbage"))


def test_choose_mutants_is_deterministic_per_bug():
    mutants = [Mutant(name=f"m{i:02}", file="a.rs", line=i, genre="", diff="") for i in range(30)]
    assert choose_mutants(mutants, 0, "bug") == mutants
    assert choose_mutants(mutants, 40, "bug") == mutants
    a = choose_mutants(mutants, 10, "bug-1")
    assert len(a) == 10 and a == sorted(a, key=lambda m: m.name)
    assert choose_mutants(mutants, 10, "bug-1") == a   # 同じバグ ID なら同じ変異


@pytest.mark.parametrize("results, returncode, timed_out, expected", [
    ({"t::a": True, "t::b": True}, 0, False, MUT_MISSED),
    ({"t::a": True, "t::b": False}, 101, False, MUT_CAUGHT),
    ({"t::a": True}, 101, False, MUT_CAUGHT),        # t::b の結果が出ずに異常終了
    ({}, 0, False, MUT_ERROR),                       # 1件も実行されなかった
    ({}, 101, False, MUT_CAUGHT),
    ({}, 0, True, MUT_TIMEOUT),
])
def test_classify(results, returncode, timed_out, expected):
    assert classify(["t::a", "t::b"], results, returncode, timed_out) == expected


def _metrics(*outcomes: str, genre: str = "BinaryOperator") -> MutationMetrics:
    return MutationMetrics(
        cases=["c"],
        mutants=[MutantResult(name=f"m{i}", file="a.rs", line=i, genre=genre, outcome=o) for i, o in enumerate(outcomes)],
    )


def test_scores_by_kind():
    m = MutationMetrics(cases=["c"], mutants=[
        MutantResult(name="op1", file="a.rs", line=1, genre="BinaryOperator", outcome=MUT_MISSED),
        MutantResult(name="op2", file="a.rs", line=1, genre="UnaryOperator", outcome=MUT_CAUGHT),
        MutantResult(name="fn1", file="a.rs", line=1, genre="FnValue", outcome=MUT_CAUGHT),
        MutantResult(name="fn2", file="a.rs", line=1, genre="FnValue", outcome=MUT_UNVIABLE),
    ])
    assert m.score == pytest.approx(2 / 3)
    assert m.operator_score == 0.5
    assert m.function_score == 1.0
    assert [x.name for x in m.subset("function").mutants] == ["fn1", "fn2"]
    assert m.subset("all") is m
    # 関数全体の置き換えしか無いレコードでは、演算子レベルのスコアは n/a
    assert _metrics(MUT_CAUGHT, genre="FnValue").operator_score is None


def test_score_counts_timeouts_as_killed_and_skips_unviable():
    m = _metrics(MUT_CAUGHT, MUT_MISSED, MUT_TIMEOUT, MUT_UNVIABLE, MUT_ERROR)
    assert m.viable == 3
    assert m.score == pytest.approx(2 / 3)
    assert _metrics(MUT_UNVIABLE).score is None
    assert _metrics().score is None


def test_summarize():
    records = []
    for i, (gen, ex) in enumerate([
        ((MUT_CAUGHT, MUT_MISSED), (MUT_CAUGHT, MUT_CAUGHT)),
        ((MUT_CAUGHT, MUT_CAUGHT, MUT_UNVIABLE), (MUT_MISSED, MUT_CAUGHT, MUT_UNVIABLE)),
        ((MUT_MISSED,), None),
        ((), ()),
    ]):
        r = _record(f"bug-{i}")
        r.reproduction.generated_test = _generated()
        r.mutation = MutationInfo(
            status=COV_MEASURED, measured_at=NOW, test_generated_at=NOW, generated=_metrics(*gen),
            existing=_metrics(*ex) if ex is not None else None,
        )
        records.append(r)
    stale = _record("bug-stale")
    stale.reproduction.generated_test = _generated(generated_at=NOW + timedelta(days=1))
    stale.mutation = MutationInfo(status=COV_MEASURED, measured_at=NOW, test_generated_at=NOW, generated=_metrics())
    error = _record("bug-error")
    error.mutation = MutationInfo(status=COV_ERROR, measured_at=NOW, detail="no cargo-mutants")
    records += [stale, error, _record("bug-none")]

    s = summarize(records)
    assert s["status"] == {"measured": 4, "error": 1}
    assert s["stale"] == 1
    assert s["generated"]["records"] == 4
    # 修正行の変異だけなので、どちらの範囲でも同じ
    assert s["generated"]["changed_lines"] == s["generated"]["changed_functions"]
    g = s["generated"]["changed_functions"]
    assert g["mutants"]["all"] == {"caught": 3, "missed": 2, "timeout": 0, "unviable": 1, "error": 0}
    assert g["mutants"]["operator"] == g["mutants"]["all"]
    assert g["mutants"]["function"] == {"caught": 0, "missed": 0, "timeout": 0, "unviable": 0, "error": 0}
    assert g["mutation_score"]["all"]["pooled"] == round(3 / 5, 4)
    assert g["mutation_score"]["all"]["distribution"] == {"0%": 1, "50-99%": 1, "100%": 1, "n/a": 1}
    assert g["mutation_score"]["function"]["distribution"] == {"n/a": 4}
    assert s["existing"]["records"] == 3
    for scope in SCOPES:
        assert s["paired_mutation_score"][scope]["all"] == {
            "generated_higher": 1, "equal": 0, "existing_higher": 1, "n/a": 1,
        }
        assert s["paired_mutants"][scope]["all"] == {"generated_only": 1, "existing_only": 1, "both": 2, "neither": 0}
        assert s["paired_mutation_score"][scope]["function"] == {
            "generated_higher": 0, "equal": 0, "existing_higher": 0, "n/a": 3,
        }


def test_needs_analysis():
    r = _record("bug-1")
    r.reproduction.generated_test = _generated()
    assert needs_analysis(r)
    r.mutation = MutationInfo(status=COV_MEASURED, measured_at=NOW, test_generated_at=NOW, generated=_metrics())
    assert not needs_analysis(r)
    assert needs_analysis(r, reanalyze=True)
    r.reproduction.generated_test = _generated(generated_at=NOW + timedelta(days=1))
    assert needs_analysis(r)
    r.mutation = MutationInfo(status=COV_ERROR, measured_at=NOW)
    assert needs_analysis(r)


def test_mutation_survives_storage_round_trip(tmp_path):
    from bug_prospector.core.storage import Storage

    storage = Storage(tmp_path / "dataset")
    r = _record("bug-1")
    r.reproduction.generated_test = _generated()
    r.mutation = MutationInfo(
        status=COV_MEASURED, measured_at=NOW, tool="cargo-mutants 27.1.0", toolchain="rustc 1.90.0",
        test_generated_at=NOW, mutants_listed=3,
        generated=_metrics(MUT_CAUGHT, MUT_MISSED), existing=_metrics(MUT_CAUGHT, MUT_CAUGHT),
    )
    storage.save(r)
    loaded = storage.get("bug-1").mutation
    assert loaded == r.mutation
    assert not loaded.is_stale(storage.get("bug-1").reproduction.generated_test)


def test_mutation_config(tmp_path):
    path = tmp_path / "p.yaml"
    path.write_text(
        "project_id: p\nrepo: {url: https://github.com/a/b}\ntracker: {url: https://github.com/a/b}\n"
        "mutation: {max_mutants: 10, ignore_whitespace: false}\n",
        encoding="utf-8",
    )
    cfg = ProjectConfig.from_file(path).mutation
    assert cfg.max_mutants == 10 and cfg.ignore_whitespace is False
    assert cfg.cargo_mutants == "cargo mutants" and cfg.save_report is True

    path.write_text(path.read_text(encoding="utf-8").replace("max_mutants", "max_mutant"), encoding="utf-8")
    with pytest.raises(ValueError, match="max_mutant"):
        ProjectConfig.from_file(path)


class _FakeAdapter:
    def invalidate_build_for(self, worktree, added):
        pass

    def function_ranges(self, path, content):
        from bug_prospector.adapters.language.rust import RustAdapter
        return RustAdapter().function_ranges(path, content)

    def inline_test_ranges(self, path, content):
        from bug_prospector.adapters.language.rust import RustAdapter
        return RustAdapter().inline_test_ranges(path, content)

    def build_command(self, command):
        return command + " --no-run"


class _FakeValidator:
    language_adapter = _FakeAdapter()
    last_environment: dict = {}

    def test_command(self, worktree):
        return "cargo test"


def _analyzer(
    monkeypatch, baseline: dict[str, str], mutants=None, compiled=None, changed=None, skipped=(), functions=None,
    config=None,
):
    """
    変異前の実行結果を baseline（ケースの集合 → 判定）で決め、変異ごとの実行は generated=caught / existing=missed。
    mutants の既定は src/a.rs の1件、compiled（コンパイルされるファイル）の既定はすべて。
    """
    from bug_prospector.config import LanguageConfig, MutationConfig
    from bug_prospector.core import mutation as mod

    analyzer = mod.MutationAnalyzer(
        _FakeValidator(), LanguageConfig(type="rust"), config or MutationConfig(save_report=False),
    )
    if mutants is None:
        mutants = [Mutant(name="src/a.rs:1:1: replace && with ||", file="src/a.rs", line=1, genre="BinaryOperator", diff="")]
    listing = _Listing(
        mutants=mutants, changed=changed if changed is not None else {"src/a.rs": [1, 2]},
        fallback_files=[], skipped_files=list(skipped), functions=functions or {},
    )
    monkeypatch.setattr(analyzer, "_version", lambda wt: "cargo-mutants 0")
    monkeypatch.setattr(analyzer, "_list_mutants", lambda wt, r: listing)
    monkeypatch.setattr(
        analyzer, "_compiled_files", lambda wt, build, files: set(files) if compiled is None else set(compiled),
    )
    monkeypatch.setattr(analyzer, "_build", lambda wt, build: True)
    monkeypatch.setattr(analyzer, "_run", lambda wt, s, timeout: (1.0, baseline[s.label]))
    monkeypatch.setattr(
        analyzer, "_try_mutant",
        lambda wt, build, m, sets: {s.label: MUT_CAUGHT if s.label == "generated" else MUT_MISSED for s in sets},
    )
    monkeypatch.setattr(mod, "existing_cases", lambda r: ["t::existing"])
    return analyzer


def test_existing_cases_failing_before_mutation_are_dropped(monkeypatch, tmp_path):
    analyzer = _analyzer(monkeypatch, {"generated": MUT_MISSED, "existing": MUT_CAUGHT})
    r = _record("bug-1")
    r.reproduction.generated_test = _generated()
    info = analyzer._analyze_in(tmp_path, r, compare_existing=True)
    assert info.status == COV_MEASURED
    assert info.existing is None
    assert info.generated.score == 1.0
    assert "existing case(s) do not pass" in info.detail


def test_generated_cases_failing_before_mutation_is_an_error(monkeypatch, tmp_path):
    analyzer = _analyzer(monkeypatch, {"generated": MUT_CAUGHT, "existing": MUT_MISSED})
    r = _record("bug-1")
    r.reproduction.generated_test = _generated()
    with pytest.raises(MutationError, match="generated case"):
        analyzer._analyze_in(tmp_path, r, compare_existing=True)


def test_both_sets_are_analyzed_when_they_pass(monkeypatch, tmp_path):
    analyzer = _analyzer(monkeypatch, {"generated": MUT_MISSED, "existing": MUT_MISSED})
    r = _record("bug-1")
    r.reproduction.generated_test = _generated()
    info = analyzer._analyze_in(tmp_path, r, compare_existing=True)
    assert info.generated.score == 1.0 and info.existing.score == 0.0


def test_reach_is_recorded(monkeypatch, tmp_path):
    analyzer = _analyzer(monkeypatch, {"generated": MUT_MISSED, "existing": MUT_MISSED})
    r = _record("bug-1")
    r.reproduction.generated_test = _generated()
    info = analyzer._analyze_in(tmp_path, r, compare_existing=False)
    assert (info.changed_lines, info.mutated_lines, info.operator_mutated_lines) == (2, 1, 1)
    assert info.mutants_listed == 1 and info.uncompiled_mutants == 0 and info.fallback_mutants == 0


def test_mutants_in_files_not_compiled_are_dropped(monkeypatch, tmp_path):
    mutants = [
        Mutant(name="src/a.rs:1:1: x", file="src/a.rs", line=1, genre="BinaryOperator", diff=""),
        Mutant(name="src/b.rs:1:1: y", file="src/b.rs", line=1, genre="BinaryOperator", diff=""),
    ]
    analyzer = _analyzer(
        monkeypatch, {"generated": MUT_MISSED}, mutants=mutants, compiled={"src/a.rs"},
        changed={"src/a.rs": [1], "src/b.rs": [1]},
    )
    r = _record("bug-1")
    r.reproduction.generated_test = _generated()
    info = analyzer._analyze_in(tmp_path, r, compare_existing=False)
    assert [m.file for m in info.generated.mutants] == ["src/a.rs"]
    assert info.mutants_listed == 2 and info.uncompiled_mutants == 1
    assert (info.changed_lines, info.mutated_lines) == (2, 1)
    assert "not compiled by the test build (src/b.rs)" in info.detail


@pytest.mark.parametrize(
    "mutants, changed, compiled, reason",
    [
        ([], {}, None, "no changed line"),
        ([], {"src/a.rs": [3]}, None, "no mutant on the 1 changed line"),
        (None, {"src/a.rs": [1]}, set(), "all 1 mutant(s) are in file(s) not compiled"),
        ([], {"examples/e.rs": [1, 2]}, None, "only in file(s) that are not mutated (examples/e.rs)"),
    ],
)
def test_reason_for_no_mutant_is_recorded(monkeypatch, tmp_path, mutants, changed, compiled, reason):
    skipped = [f for f in changed if f.startswith("examples/")]
    analyzer = _analyzer(
        monkeypatch, {"generated": MUT_MISSED}, mutants=mutants, compiled=compiled, changed=changed, skipped=skipped,
    )
    r = _record("bug-1")
    r.reproduction.generated_test = _generated()
    info = analyzer._analyze_in(tmp_path, r, compare_existing=False)
    assert info.status == COV_MEASURED and info.generated.mutants == []
    assert reason in info.detail
    s = summarize([_with_mutation(r, info)])
    without = s["reach"]["records_without_mutants"]
    assert sum(without.values()) == 1
    if skipped:
        assert without["only_unmutated_files"] == 1 and info.unmutated_file_lines == 2


def _with_mutation(r, info):
    info.test_generated_at = r.reproduction.generated_test.generated_at
    r.mutation = info
    return r


def _git_diff(tmp_path, files_old: dict[str, str], files_new: dict[str, str]) -> str:
    """2つの状態のファイル群の git diff（a/ b/ 付き）を作る。"""
    repo = tmp_path / "repo"
    repo.mkdir()
    git = lambda *a: subprocess.run(["git", *a], cwd=repo, check=True, capture_output=True, text=True).stdout
    git("init", "-q")
    for files in (files_old, files_new):
        for rel in list((repo).rglob("*.rs")):
            rel.unlink()
        for rel, text in files.items():
            (repo / rel).parent.mkdir(parents=True, exist_ok=True)
            (repo / rel).write_text(text, encoding="utf-8")
        git("add", "-A")
        git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "--allow-empty", "-m", "c")
    return git("diff", "HEAD~1", "HEAD")


def test_affected_lines_follow_cargo_mutants(tmp_path):
    old = "a\nb\nc\nd\ne\n"
    diff = _git_diff(
        tmp_path,
        {"src/x.rs": old, "src/y.rs": old, "src/gone.rs": old, "README.md": "x\n"},
        {
            "src/x.rs": "a\nb\nNEW\nc\nd\ne\n",     # 挿入: 追加した行だけ
            "src/y.rs": "a\nb\nd\ne\n",              # 削除: 削除箇所の前後の行
            "src/new.rs": "1\n2\n",                    # 新しいファイル: 全行
            "README.md": "y\n",                        # .rs 以外は数えない
        },
    )
    assert affected_lines(diff) == {"src/x.rs": [3], "src/y.rs": [2, 3], "src/new.rs": [1, 2]}


def _difflib_diff(old: list[str], new: list[str]) -> str:
    import difflib

    return "".join(difflib.unified_diff(old, new, "a/src/x.rs", "b/src/x.rs"))


_ORIG4 = [f"line {i}\n" for i in range(1, 5)]
_ORIG5 = [f"line {i}\n" for i in range(1, 6)]


# cargo-mutants 27.1.0 の in_diff.rs のテスト（affected_lines_from_*）と同じ例・同じ期待値
@pytest.mark.parametrize("i", range(1, 6))
def test_affected_lines_single_insertion(i):
    new = _ORIG4[: i - 1] + ["new line\n"] + _ORIG4[i - 1:]
    assert affected_lines(_difflib_diff(_ORIG4, new)) == {"src/x.rs": [i]}


@pytest.mark.parametrize("i", range(1, 6))
def test_affected_lines_single_deletion(i):
    new = _ORIG5[: i - 1] + _ORIG5[i:]
    expected = {1: [1], 5: [4]}.get(i, [i - 1, i])
    assert affected_lines(_difflib_diff(_ORIG5, new)) == {"src/x.rs": expected}


@pytest.mark.parametrize("i", range(1, 5))
def test_affected_lines_double_deletion(i):
    new = _ORIG5[: i - 1] + _ORIG5[i + 1:]
    expected = {1: [1], 4: [3]}.get(i, [i - 1, i])
    assert affected_lines(_difflib_diff(_ORIG5, new)) == {"src/x.rs": expected}


@pytest.mark.parametrize("i", range(1, 6))
def test_affected_lines_replacement(i):
    new = _ORIG5[: i - 1] + ["new 1\n", "new 2\n"] + _ORIG5[i:]
    expected = [i - 1, i, i + 1] if i > 1 else [i, i + 1]
    assert affected_lines(_difflib_diff(_ORIG5, new)) == {"src/x.rs": expected}


def test_affected_lines_of_empty_diff():
    assert affected_lines("") == {}


def test_parse_mutant_list_reads_span_end():
    data = [dict(_LISTING[0], span={"start": {"line": 3}, "end": {"line": 7}})]
    m = parse_mutant_list(json.dumps(data))[0]
    assert (m.line, m.end_line) == (3, 7) and list(m.lines()) == [3, 4, 5, 6, 7]


def test_on_changed_lines_uses_the_whole_span():
    ms = [
        Mutant(name="a", file="src/a.rs", line=1, end_line=5, genre="FnValue", diff=""),
        Mutant(name="b", file="src/a.rs", line=1, genre="BinaryOperator", diff=""),
        Mutant(name="c", file="src/b.rs", line=4, genre="BinaryOperator", diff=""),
    ]
    assert [m.name for m in on_changed_lines(ms, {"src/a.rs": [4]})] == ["a"]


@pytest.mark.parametrize(
    "path, expected",
    [
        ("tokio/src/runtime/builder.rs", True),
        ("src/lib.rs", True),
        ("tokio/examples/echo.rs", False),
        ("benches/src/x.rs", False),
        ("tokio/tests/src/x.rs", False),
        ("build.rs", False),
        ("tokio/src/build.rs", False),
        ("tokio/Cargo.toml", False),
        ("tools/gen.rs", False),
    ],
)
def test_fallback_target(path, expected):
    assert fallback_target(path) is expected


def test_relocate_rewrites_single_file_names():
    m = Mutant(name="compat.rs:308:9: replace x", file="compat.rs", line=308, genre="FnValue", diff="d", end_line=309)
    (r,) = relocate([m], "tokio-util/src/compat.rs")
    assert r.name == "tokio-util/src/compat.rs:308:9: replace x"
    assert r.file == "tokio-util/src/compat.rs" and (r.line, r.end_line, r.diff) == (308, 309, "d")
    assert applicable_patch(Mutant(name=r.name, file=r.file, line=1, genre="", diff="--- compat.rs\n+++ x\n@@ -1 +1 @@\n-a\n+b\n")) \
        .startswith("--- a/tokio-util/src/compat.rs\n+++ b/tokio-util/src/compat.rs\n")


def test_reach_counts_lines_once():
    ms = [
        Mutant(name="f", file="src/a.rs", line=1, end_line=3, genre="FnValue", diff=""),
        Mutant(name="o1", file="src/a.rs", line=2, genre="BinaryOperator", diff=""),
        Mutant(name="o2", file="src/a.rs", line=2, genre="UnaryOperator", diff=""),
    ]
    assert reach({"src/a.rs": [2, 3, 9]}, ms) == (3, 2, 1)


def test_list_mutants_falls_back_to_single_file_listing(tmp_path, monkeypatch):
    from bug_prospector.config import LanguageConfig, MutationConfig
    from bug_prospector.core import mutation as mod
    from bug_prospector.core.patch import SplitDiff

    repo = tmp_path / "repo"
    repo.mkdir()
    git = lambda *a: subprocess.run(["git", *a], cwd=repo, check=True, capture_output=True, text=True).stdout
    git("init", "-q")
    files = {
        "src/lib.rs": "pub fn a() {}\n",
        "src/hidden/m.rs": "fn f() {\n    x\n}\nfn g() {\n    z\n}\n",
        "examples/e.rs": "fn main() {}\n",
    }
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text, encoding="utf-8")
    git("add", "-A")
    git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "buggy")
    (repo / "src/hidden/m.rs").write_text("fn f() {\n    x && y\n}\nfn g() {\n    z\n}\n", encoding="utf-8")
    (repo / "examples/e.rs").write_text("fn main() { 1; }\n", encoding="utf-8")
    git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-am", "fix")
    buggy, fix = git("rev-parse", "HEAD~1").strip(), git("rev-parse", "HEAD").strip()
    source = git("diff", buggy, fix)

    class V(_FakeValidator):
        def source_patch(self, worktree, b, f):
            return SplitDiff(source_patch=source)

    single = [
        {"name": "m.rs:2:7: replace && with ||", "file": "m.rs", "genre": "BinaryOperator", "diff": "",
         "span": {"start": {"line": 2}, "end": {"line": 2}}},
        {"name": "m.rs:5:5: replace g with ()", "file": "m.rs", "genre": "FnValue", "diff": "",
         "span": {"start": {"line": 5}, "end": {"line": 5}}},
    ]
    def fake(worktree, args):
        if "--list-files" in args:
            return json.dumps([{"package": "p", "path": "src/lib.rs"}])
        if "--Zmutate-file" in args:
            assert args[-1] == "src/hidden/m.rs"
            return json.dumps(single)
        return ""   # --in-diff: 見落としたファイルの変異は出ない

    analyzer = mod.MutationAnalyzer(V(), LanguageConfig(type="rust"), MutationConfig(save_report=False))
    monkeypatch.setattr(analyzer, "_cargo_mutants", fake)
    r = _record("bug-1")
    r.repository.buggy_commit, r.repository.fix_commit = buggy, fix
    listing = analyzer._list_mutants(repo, r)
    assert [m.name for m in listing.mutants] == ["src/hidden/m.rs:2:7: replace && with ||"]
    assert listing.mutants[0].file == "src/hidden/m.rs"
    assert listing.changed == {"src/hidden/m.rs": [1, 2], "examples/e.rs": [1]}
    assert listing.fallback_files == ["src/hidden/m.rs"] and listing.skipped_files == ["examples/e.rs"]
    assert listing.fallback_mutants == 1


def test_compiled_files_probe(tmp_path):
    from bug_prospector.config import LanguageConfig, MutationConfig
    from bug_prospector.core import mutation as mod

    (tmp_path / "src").mkdir()
    for name in ("used.rs", "unused.rs"):
        (tmp_path / "src" / name).write_text("fn f() {}\n", encoding="utf-8")
    # used.rs だけをコンパイルする「ビルド」: 印があればコンパイルエラーの形で出す
    build = f"if grep -q {mod._PROBE_MARK} src/used.rs; then echo 'error: {mod._PROBE_MARK}' >&2; exit 101; fi"
    analyzer = mod.MutationAnalyzer(_FakeValidator(), LanguageConfig(type="rust"), MutationConfig(save_report=False))
    assert analyzer._compiled_files(tmp_path, build, ["src/unused.rs", "src/used.rs"]) == {"src/used.rs"}
    for name in ("used.rs", "unused.rs"):
        assert (tmp_path / "src" / name).read_text(encoding="utf-8") == "fn f() {}\n"


def test_list_by_tracker(tmp_path):
    from bug_prospector.core.storage import Storage

    storage = Storage(tmp_path / "dataset")
    storage.save(_record("a-1", "https://github.com/a/x"))
    storage.save(_record("a-2", "https://github.com/a/x"))
    storage.save(_record("b-1", "https://github.com/a/x_y"))
    storage.save(_record("c-1", "https://github.com/b/x"))
    assert sorted(r.id for r in storage.list_by_tracker("https://github.com/a/x")) == ["a-1", "a-2", "b-1"]
    assert sorted(r.id for r in storage.list_by_tracker("https://github.com/a/x_")) == ["b-1"]
    assert storage.list_by_tracker("https://github.com/z") == []


def test_outdated_results_are_reanalyzed_and_not_counted():
    from bug_prospector.core.models.record import MUTATION_METHOD_VERSION

    r = _record("bug-1")
    r.reproduction.generated_test = _generated()
    data = {"status": COV_MEASURED, "measured_at": NOW.isoformat(), "test_generated_at": NOW.isoformat(),
            "generated": {"cases": ["c"], "mutants": []}}
    old = MutationInfo.from_dict(data)      # 版の無い保存データ = 最初の版
    assert old.method_version == 1 and old.is_outdated
    r.mutation = old
    assert needs_analysis(r)
    s = summarize([r])
    assert s["outdated"] == 1 and s["status"] == {} and s["generated"]["records"] == 0

    current = MutationInfo.from_dict(dict(data, method_version=MUTATION_METHOD_VERSION))
    assert not current.is_outdated
    r.mutation = current
    assert not needs_analysis(r)
    assert MutationInfo(status=COV_MEASURED, measured_at=NOW).method_version == MUTATION_METHOD_VERSION


def test_affected_lines_read_bodies_of_other_files():
    # .md の本文の "++ x.rs"（出力では "+++ x.rs"）をファイルの見出しと取り違えない
    diff = (
        "diff --git a/README.md b/README.md\n--- a/README.md\n+++ b/README.md\n@@ -1,1 +1,2 @@\n a\n+++ x.rs\n"
        "diff --git a/src/y.rs b/src/y.rs\n--- a/src/y.rs\n+++ b/src/y.rs\n@@ -1,1 +1,2 @@\n a\n+b\n"
    )
    assert affected_lines(diff) == {"src/y.rs": [2]}


def test_significant_lines_skip_blank_and_comment_lines(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src/a.rs").write_text(
        "/// doc\n#[track_caller]\n\n    // note\nfn f() {\n    //! inner\n    x / 2 // half\n}\n", encoding="utf-8",
    )
    changed = {"src/a.rs": [1, 2, 3, 4, 5, 6, 7], "src/gone.rs": [1], "src/c.rs": [1]}
    (tmp_path / "src/c.rs").write_text("// only a comment\n", encoding="utf-8")
    assert significant_lines(changed, tmp_path) == {"src/a.rs": [2, 5, 7], "src/gone.rs": [1]}


def test_list_mutants_drops_duplicates(tmp_path, monkeypatch):
    """--list-files とパスの基準がずれて、見つかっていたファイルまで補っても、同じ変異は1つにする。"""
    from bug_prospector.config import LanguageConfig, MutationConfig
    from bug_prospector.core import mutation as mod
    from bug_prospector.core.patch import SplitDiff

    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    git = lambda *a: subprocess.run(["git", *a], cwd=repo, check=True, capture_output=True, text=True).stdout
    git("init", "-q")
    (repo / "src/m.rs").write_text("fn f() {\n    x\n}\n", encoding="utf-8")
    git("add", "-A")
    git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "buggy")
    (repo / "src/m.rs").write_text("fn f() {\n    x && y\n}\n", encoding="utf-8")
    git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-am", "fix")
    buggy, fix = git("rev-parse", "HEAD~1").strip(), git("rev-parse", "HEAD").strip()
    source = git("diff", buggy, fix)

    class V(_FakeValidator):
        def source_patch(self, worktree, b, f):
            return SplitDiff(source_patch=source)

    item = {"genre": "BinaryOperator", "diff": "", "span": {"start": {"line": 2}, "end": {"line": 2}}}

    def fake(worktree, args):
        if "--list-files" in args:
            return json.dumps([{"package": "p", "path": "crate/src/m.rs"}])   # 基準のずれたパス
        if "--Zmutate-file" in args:
            return json.dumps([dict(item, name="m.rs:2:7: replace && with ||", file="m.rs")])
        return json.dumps([dict(item, name="src/m.rs:2:7: replace && with ||", file="src/m.rs")])

    analyzer = mod.MutationAnalyzer(V(), LanguageConfig(type="rust"), MutationConfig(save_report=False))
    monkeypatch.setattr(analyzer, "_cargo_mutants", fake)
    r = _record("bug-1")
    r.repository.buggy_commit, r.repository.fix_commit = buggy, fix
    assert [m.name for m in analyzer._list_mutants(repo, r).mutants] == ["src/m.rs:2:7: replace && with ||"]


def _fn(file, name, start, end):
    from bug_prospector.core.changed_functions import ChangedFunction
    return ChangedFunction(file, name, start, end, frozenset(range(start, end + 1)))


def test_in_scope_marks_changed_line_and_function_mutants():
    ms = [
        Mutant(name="a", file="src/a.rs", line=2, genre="BinaryOperator", diff=""),     # 修正行
        Mutant(name="b", file="src/a.rs", line=4, genre="BinaryOperator", diff=""),     # 変更関数の残りの行
        Mutant(name="c", file="src/a.rs", line=9, genre="BinaryOperator", diff=""),     # 変更していない関数
        Mutant(name="d", file="src/a.rs", line=1, end_line=5, genre="FnValue", diff=""),   # span が修正行に掛かる
    ]
    out = in_scope(ms, {"src/a.rs": [2]}, {"src/a.rs": [_fn("src/a.rs", "f", 1, 5)]})
    assert [(m.name, m.scope) for m in out] == [("a", "line"), ("b", "function"), ("d", "line")]
    assert mutated_functions({"src/a.rs": [_fn("src/a.rs", "f", 1, 5), _fn("src/a.rs", "g", 8, 10)]}, out) == 1


def test_subset_by_scope():
    m = MutationMetrics(cases=["c"], mutants=[
        MutantResult(name="l", file="a.rs", line=1, genre="BinaryOperator", outcome=MUT_CAUGHT),
        MutantResult(name="f", file="a.rs", line=2, genre="BinaryOperator", outcome=MUT_MISSED, scope=SCOPE_FUNCTION),
    ])
    assert m.subset("all", "changed_lines").score == 1.0
    assert m.subset("operator", "changed_functions").score == 0.5
    assert m.subset("all") is m
    # 版 2 までの保存データの変異は修正行のもの
    assert MutantResult.from_dict({"name": "x", "outcome": MUT_CAUGHT}).scope == "line"


def test_function_mutants_are_sampled_separately(monkeypatch, tmp_path):
    from bug_prospector.config import MutationConfig

    line = [Mutant(name=f"src/a.rs:2:{i}: l", file="src/a.rs", line=2, genre="BinaryOperator", diff="")
            for i in range(3)]
    rest = [Mutant(name=f"src/a.rs:4:{i}: f", file="src/a.rs", line=4, genre="BinaryOperator", diff="",
                   scope=SCOPE_FUNCTION) for i in range(5)]
    analyzer = _analyzer(
        monkeypatch, {"generated": MUT_MISSED}, mutants=line + rest, changed={"src/a.rs": [2]},
        functions={"src/a.rs": [_fn("src/a.rs", "f", 1, 5), _fn("src/a.rs", "g", 7, 9)]},
        config=MutationConfig(save_report=False, max_mutants=2, max_function_mutants=3),
    )
    r = _record("bug-1")
    r.reproduction.generated_test = _generated()
    info = analyzer._analyze_in(tmp_path, r, compare_existing=False)
    scopes = [m.scope for m in info.generated.mutants]
    assert scopes.count("line") == 2 and scopes.count("function") == 3
    assert info.mutants_listed == 3 and info.function_mutants_listed == 5
    assert (info.changed_functions, info.mutated_functions) == (2, 1)
    assert "2 of 3 changed-line mutant(s) sampled" in info.detail
    assert "3 of 5 other mutant(s) in the changed functions sampled" in info.detail
    assert info.method_version == 3


def test_only_function_mutants_are_still_analyzed(monkeypatch, tmp_path):
    rest = [Mutant(name="src/a.rs:4:1: f", file="src/a.rs", line=4, genre="BinaryOperator", diff="",
                   scope=SCOPE_FUNCTION)]
    analyzer = _analyzer(
        monkeypatch, {"generated": MUT_MISSED}, mutants=rest, changed={"src/a.rs": [3]},
        functions={"src/a.rs": [_fn("src/a.rs", "f", 1, 5)]},
    )
    r = _record("bug-1")
    r.reproduction.generated_test = _generated()
    info = analyzer._analyze_in(tmp_path, r, compare_existing=False)
    assert info.generated.subset("all", "changed_lines").score is None
    assert info.generated.subset("all", "changed_functions").score == 1.0
    assert "no mutant on the 1 changed line" in info.detail


def test_list_mutants_lists_changed_files_and_keeps_changed_functions(tmp_path, monkeypatch):
    from bug_prospector.config import LanguageConfig, MutationConfig
    from bug_prospector.core import mutation as mod
    from bug_prospector.core.patch import SplitDiff

    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    git = lambda *a: subprocess.run(["git", *a], cwd=repo, check=True, capture_output=True, text=True).stdout
    git("init", "-q")
    body = "fn f(a: bool) -> bool {{\n    {x}\n    !a\n}}\n\nfn g() -> u8 {{\n    1 + 1\n}}\n"
    (repo / "src/m.rs").write_text(body.format(x="a"), encoding="utf-8")
    git("add", "-A")
    git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "buggy")
    (repo / "src/m.rs").write_text(body.format(x="a && a"), encoding="utf-8")
    git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-am", "fix")
    buggy, fix = git("rev-parse", "HEAD~1").strip(), git("rev-parse", "HEAD").strip()

    class V(_FakeValidator):
        def source_patch(self, worktree, b, f):
            return SplitDiff(source_patch=git("diff", b, f))

    def item(name, line, genre="BinaryOperator"):
        return {"name": f"src/m.rs:{line}:5: {name}", "file": "src/m.rs", "genre": genre, "diff": "",
                "function": {"function_name": "f" if line < 5 else "g"},
                "span": {"start": {"line": line}, "end": {"line": line}}}

    calls = []

    def fake(worktree, args):
        calls.append(args)
        if "--list-files" in args:
            return json.dumps([{"package": "p", "path": "src/m.rs"}])
        return json.dumps([item("replace && with ||", 2), item("delete !", 3, "UnaryOperator"),
                           item("replace + with -", 7)])

    analyzer = mod.MutationAnalyzer(V(), LanguageConfig(type="rust"), MutationConfig(save_report=False))
    monkeypatch.setattr(analyzer, "_cargo_mutants", fake)
    r = _record("bug-1")
    r.repository.buggy_commit, r.repository.fix_commit = buggy, fix
    listing = analyzer._list_mutants(repo, r)
    assert [(m.line, m.scope, m.function) for m in listing.mutants] == [(2, "line", "f"), (3, "function", "f")]
    assert [f.name for f in listing.functions["src/m.rs"]] == ["f"]
    assert calls[-1][-2:] == ["--file", "src/m.rs"] and "--in-diff" not in calls[-1]


def test_try_mutant_creates_its_scratch_dir_and_restores_the_file(tmp_path, monkeypatch):
    from bug_prospector.config import LanguageConfig, MutationConfig
    from bug_prospector.core import mutation as mod

    git = lambda *a: subprocess.run(["git", *a], cwd=tmp_path, check=True, capture_output=True, text=True)
    git("init", "-q")
    (tmp_path / "src").mkdir()
    (tmp_path / "src/lib.rs").write_text("pub fn f(a: bool, b: bool) -> bool {\n    a && b\n}\n")
    original = (tmp_path / "src/lib.rs").read_text()
    m = parse_mutant_list(json.dumps(_LISTING[:1]))[0]
    analyzer = mod.MutationAnalyzer(_FakeValidator(), LanguageConfig(type="rust"), MutationConfig(save_report=False))
    seen = []
    monkeypatch.setattr(analyzer, "_build", lambda wt, build: seen.append((wt / "src/lib.rs").read_text()) or False)
    assert analyzer._try_mutant(tmp_path, "build", m, [mod._CaseSet("generated", ["c"])]) == {"generated": "unviable"}
    assert "changed by cargo-mutants" in seen[0]
    assert (tmp_path / "src/lib.rs").read_text() == original
