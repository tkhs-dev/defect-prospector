"""
確認済みの生成テストの質を、LLVM のソースベースカバレッジで評価する（bp coverage、doc/coverage.md）。

buggy:FAIL / fix:PASS を確認できた生成テストでも、修正した箇所を実際に通っているとは限らない（入口の
エラー経路だけで落ちている、等）。fix コミットに生成テストを戻し、生成テストのケースだけを
`-C instrument-coverage` 付きでビルド・実行して、llvm-profdata / llvm-cov で次を求める。

  - 修正行カバレッジ: 修正（ソース差分）で追加・変更した行のうち、計装された行の何割を実行したか
  - 変更関数カバレッジ: 修正で変更した関数（core/changed_functions.py）の行のうち何割を実行したか、
    変更した関数のうちいくつに入ったか
  - 修正したファイル全体の行カバレッジ
  - ワークスペースのソース全体（テストを除く）の行・関数カバレッジ

比較用に、修正に同梱されたテストのうちバグを検出したケース（validation で fix:PASS / バグ状態:FAIL）も
同じ方法で計測できる（compare_existing）。現状は Rust のみ。
"""
from __future__ import annotations

import json
import logging
import math
import os
import random
import re
import shlex
import shutil
import statistics
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from ..config import CoverageConfig, LanguageConfig
from .changed_functions import ChangedFunction, find_changed_functions, source_diff
from .models.record import (
    COV_ERROR,
    COV_MEASURED,
    COV_SETUP_FAILED,
    VALID,
    BugRecord,
    CoverageInfo,
    CoverageMetrics,
    FunctionCoverage,
)
from .patch import _HUNK_HEADER, _parse_sections, is_test_file
from .process import run_command
from .validator import SetupError, Validator, _flipped, _tail

logger = logging.getLogger(__name__)

# llvm-cov の出力から最初に外すファイル（依存クレート・標準ライブラリ）。ワークスペース外のファイルは
# この後 Python 側でも除く
_IGNORE_FILENAME_REGEX = r"[\\/]\.cargo[\\/]|[\\/]\.rustup[\\/]|^[\\/]rustc[\\/]"


class CoverageError(Exception):
    """1レコードの計測を続けられない（CoverageInfo.status=error、メッセージは detail）。"""


# ---------------------------------------------------------------------------
# レコードの選択（全件 / ランダムサンプリング）
# ---------------------------------------------------------------------------

def is_coverage_candidate(record: BugRecord) -> bool:
    """計測の対象: 確認済みの生成テストがあり、そのケース名と buggy/fix コミットが分かるレコード。"""
    g = record.reproduction.generated_test
    return (
        g is not None and g.confirmed and bool(g.case_names)
        and bool(record.repository.buggy_commit) and bool(record.repository.fix_commit)
    )


def needs_measurement(record: BugRecord, remeasure: bool = False) -> bool:
    """計測済み（今の生成テストを今の方法で計測して成功している）でなければ計測する。"""
    c = record.coverage
    if remeasure or c is None or c.status != COV_MEASURED or c.is_outdated:
        return True
    return c.is_stale(record.reproduction.generated_test)


def parse_sample_size(text: str, population: int) -> int:
    """'20'（件数）または '10%'（割合。切り上げ）を件数にする。母集団より大きければ母集団の数。"""
    s = text.strip()
    try:
        if s.endswith("%"):
            pct = float(s[:-1])
            if not 0 < pct <= 100:
                raise ValueError
            n = math.ceil(population * pct / 100)
        else:
            n = int(s)
            if n <= 0:
                raise ValueError
    except ValueError:
        raise ValueError(f"sample size must be a positive count or a percentage in (0, 100]: {text!r}") from None
    return min(n, population)


def select_records(records: list[BugRecord], sample: str | None, seed: int) -> list[BugRecord]:
    """
    sample が None なら全件、そうでなければ seed で決まる無作為抽出（非復元）。結果は ID 順。
    母集団を ID 順に並べてから抽出するので、データベースの並び順に関わらず同じ seed なら同じ標本になる
    （後で中断・再開しても同じレコードを計測し続けられる）。
    """
    ordered = sorted(records, key=lambda r: r.id)
    if sample is None:
        return ordered
    n = parse_sample_size(sample, len(ordered))
    chosen = random.Random(seed).sample(ordered, n)
    return sorted(chosen, key=lambda r: r.id)


# ---------------------------------------------------------------------------
# 差分・lcov の解析（純粋な関数）
# ---------------------------------------------------------------------------

def changed_lines(patch: str) -> dict[str, list[int]]:
    """
    buggy → fix の unified diff で追加・変更した行の、fix 側での行番号（空行を除く）。削除だけの変更は
    fix 側に行が無いので含めない。削除されたファイル・バイナリは含めない。
    """
    result: dict[str, list[int]] = {}
    for sec in _parse_sections(patch):
        lines: list[int] = []
        for hunk in sec.hunks:
            m = _HUNK_HEADER.match(hunk[0])
            if not m:
                continue
            pos = int(m.group(1))
            for line in hunk[1:]:
                if line.startswith("+"):
                    if line[1:].strip():
                        lines.append(pos)
                    pos += 1
                elif line.startswith(" "):
                    pos += 1
        if lines:
            result.setdefault(sec.path, []).extend(lines)
    return {p: sorted(set(ls)) for p, ls in result.items()}


@dataclass
class FileCoverage:
    """lcov の1ファイル分。lines: 行番号 → 実行回数（計装された行だけ）、functions: 名前 → (開始行, 実行回数)。"""
    lines: dict[int, int] = field(default_factory=dict)
    functions: dict[str, tuple[int, int]] = field(default_factory=dict)


_FN = re.compile(r"^(\d+)(?:,\d+)?,(.+)$")


def parse_lcov(text: str) -> dict[str, FileCoverage]:
    """llvm-cov export -format=lcov の出力を、ファイルパス（SF の値そのまま）ごとにまとめる。"""
    files: dict[str, FileCoverage] = {}
    current: FileCoverage | None = None
    fn_counts: dict[str, int] = {}
    fn_lines: dict[str, int] = {}

    def flush() -> None:
        if current is None:
            return
        for name, line in fn_lines.items():
            prev = current.functions.get(name)
            count = fn_counts.get(name, 0) + (prev[1] if prev else 0)
            current.functions[name] = (line, count)

    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("SF:"):
            current = files.setdefault(line[3:], FileCoverage())
            fn_counts, fn_lines = {}, {}
        elif current is None:
            continue
        elif line.startswith("DA:"):
            parts = line[3:].split(",")
            try:
                n, count = int(parts[0]), int(parts[1])
            except (IndexError, ValueError):
                continue
            current.lines[n] = current.lines.get(n, 0) + count
        elif line.startswith("FN:"):
            m = _FN.match(line[3:])
            if m:
                fn_lines[m.group(2)] = int(m.group(1))
        elif line.startswith("FNDA:"):
            count, _, name = line[5:].partition(",")
            try:
                fn_counts[name] = fn_counts.get(name, 0) + int(count)
            except ValueError:
                continue
        elif line == "end_of_record":
            flush()
            current = None
    flush()
    return files


def to_lcov(files: dict[str, FileCoverage]) -> str:
    """parse_lcov の結果を lcov 形式に戻す（保存用。パスは渡したキーのまま）。"""
    out: list[str] = []
    for path in sorted(files):
        fc = files[path]
        out.append(f"SF:{path}")
        for name, (line, _count) in sorted(fc.functions.items(), key=lambda kv: kv[1][0]):
            out.append(f"FN:{line},{name}")
        for name, (_line, count) in sorted(fc.functions.items(), key=lambda kv: kv[1][0]):
            out.append(f"FNDA:{count},{name}")
        out.append(f"FNF:{len(fc.functions)}")
        out.append(f"FNH:{sum(1 for _l, c in fc.functions.values() if c > 0)}")
        for n in sorted(fc.lines):
            out.append(f"DA:{n},{fc.lines[n]}")
        out.append(f"LF:{len(fc.lines)}")
        out.append(f"LH:{sum(1 for c in fc.lines.values() if c > 0)}")
        out.append("end_of_record")
    return "\n".join(out) + ("\n" if out else "")


def workspace_files(
    files: dict[str, FileCoverage],
    worktree: Path,
    test_patterns: list[str],
    exclude_dirs: list[str],
    inline_test_ranges=None,
    read_file=None,
) -> dict[str, FileCoverage]:
    """
    計測結果を、ワークスペースのソースだけに絞り、パスを worktree からの相対（/ 区切り）にする。
    ワークスペース外（依存・標準ライブラリ）、exclude_dirs（ビルド出力）、test_patterns に一致するファイルを除き、
    inline_test_ranges(path, content) があれば、ソースファイル内のテスト（#[cfg(test)] 等）の行と関数も除く。
    """
    root = worktree.resolve()
    read_file = read_file or (lambda rel: (root / rel).read_text(encoding="utf-8", errors="replace"))
    result: dict[str, FileCoverage] = {}
    for path, fc in files.items():
        p = Path(path)
        try:
            rel = (p if p.is_absolute() else root / p).resolve().relative_to(root).as_posix()
        except (ValueError, OSError):
            continue
        if any(rel == d or rel.startswith(d.rstrip("/") + "/") for d in exclude_dirs):
            continue
        if is_test_file(rel, test_patterns):
            continue
        ranges: list[tuple[int, int]] = []
        if inline_test_ranges is not None:
            try:
                ranges = inline_test_ranges(rel, read_file(rel))
            except OSError:
                ranges = []

        def outside(n: int) -> bool:
            return not any(a <= n <= b for a, b in ranges)

        kept = FileCoverage(
            lines={n: c for n, c in fc.lines.items() if outside(n)},
            functions={k: v for k, v in fc.functions.items() if outside(v[0])},
        )
        if rel in result:   # 同じファイルが別の表記で現れた
            prev = result[rel]
            for n, c in kept.lines.items():
                prev.lines[n] = prev.lines.get(n, 0) + c
            for k, (line, c) in kept.functions.items():
                prev.functions[k] = (line, prev.functions.get(k, (line, 0))[1] + c)
        else:
            result[rel] = kept
    return result


def compute_metrics(
    files: dict[str, FileCoverage],
    changed: dict[str, list[int]],
    cases: list[str],
    cases_run: list[str],
    cases_failed: list[str],
    functions: dict[str, list[ChangedFunction]] | None = None,
) -> CoverageMetrics:
    """workspace_files で絞った計測結果と、修正行・変更した関数（functions）から CoverageMetrics を作る。"""
    changed_total = sum(len(v) for v in changed.values())
    instrumented = covered = 0
    uncovered: dict[str, list[int]] = {}
    unmeasured: list[str] = []
    file_lines = file_covered = 0
    for path, lines in sorted(changed.items()):
        fc = files.get(path)
        if fc is None:
            unmeasured.append(path)
            continue
        file_lines += len(fc.lines)
        file_covered += sum(1 for c in fc.lines.values() if c > 0)
        for n in lines:
            if n not in fc.lines:
                continue   # 計装されない行（宣言・コメント・閉じ括弧だけの行等）
            instrumented += 1
            if fc.lines[n] > 0:
                covered += 1
            else:
                uncovered.setdefault(path, []).append(n)
    # 関数は開始行で数える。同じ関数が、ライブラリの単体テスト用ビルドと統合テストにリンクされたビルドとで
    # 別のシンボル（クレートのハッシュ違い）として現れ、ジェネリクスはインスタンスごとに現れるため
    fn_lines = [_function_lines(fc) for fc in files.values()]
    return CoverageMetrics(
        cases=list(cases),
        cases_run=list(cases_run),
        cases_failed=list(cases_failed),
        changed_lines=instrumented,
        changed_lines_covered=covered,
        changed_lines_total=changed_total,
        changed_lines_uncovered=uncovered,
        changed_files_unmeasured=unmeasured,
        changed_files_lines=file_lines,
        changed_files_lines_covered=file_covered,
        total_lines=sum(len(fc.lines) for fc in files.values()),
        total_lines_covered=sum(1 for fc in files.values() for c in fc.lines.values() if c > 0),
        total_functions=sum(len(f) for f in fn_lines),
        total_functions_covered=sum(1 for f in fn_lines for hit in f.values() if hit),
        changed_functions=function_coverage(files, functions or {}),
    )


def function_coverage(
    files: dict[str, FileCoverage], functions: dict[str, list[ChangedFunction]],
) -> list[FunctionCoverage]:
    """変更した関数ごとに、関数の行のうち計装された行と実行された行を数える。"""
    result: list[FunctionCoverage] = []
    for path, fns in sorted(functions.items()):
        fc = files.get(path)
        for f in fns:
            lines = [n for n in sorted(f.lines) if fc is not None and n in fc.lines]
            result.append(FunctionCoverage(
                file=path, name=f.name, start=f.start, end=f.end,
                lines=len(lines), covered=sum(1 for n in lines if fc.lines[n] > 0),
            ))
    return result


def _function_lines(fc: FileCoverage) -> dict[int, bool]:
    """関数の開始行 → そこで始まる関数（のどれか）が実行されたか。"""
    result: dict[int, bool] = {}
    for line, count in fc.functions.values():
        result[line] = result.get(line, False) or count > 0
    return result


# ---------------------------------------------------------------------------
# コマンドの組み立て（純粋な関数）
# ---------------------------------------------------------------------------

_CASE_KEY = re.compile(r"^(.*\([^()]*\))::(.+)$")


def split_case_key(key: str) -> tuple[str, str]:
    """TestCaseResult.key（'<テスト対象>::<名前>' または '<名前>'）を (テスト対象, 名前) に分ける。"""
    m = _CASE_KEY.match(key)
    return (m.group(1), m.group(2)) if m else ("", key)


# シェルの変数代入 RUSTFLAGS=...（コマンドの先頭等に書かれたもの）
_INLINE_RUSTFLAGS = re.compile(r"""(?<![\w$])RUSTFLAGS=("(?:[^"\\]|\\.)*"|'[^']*'|[^\s;&|]*)\s*""")

INSTRUMENT_FLAG = "-C instrument-coverage"


def instrumented_command(command: str, inherited_rustflags: str = "") -> tuple[str, str]:
    """
    テストコマンドに書かれた `RUSTFLAGS=...` を取り除き、(残りのコマンド, 計装用の RUSTFLAGS) を返す。
    コマンド中の代入は環境変数より優先されるので、そのままでは計装のフラグを環境変数で渡せない。
    元の値（コマンドに書かれていればそれ、無ければ inherited_rustflags）に -C instrument-coverage を足す。
    """
    base = inherited_rustflags
    matches = list(_INLINE_RUSTFLAGS.finditer(command))
    if matches:
        value = matches[-1].group(1)
        try:
            parts = shlex.split(value)
            base = parts[0] if parts else ""
        except ValueError:
            base = value.strip("'\"")
        command = _INLINE_RUSTFLAGS.sub("", command)
    flags = " ".join(x for x in (base.strip(), INSTRUMENT_FLAG) if x)
    return command.strip(), flags


# libtest が #[should_panic] のテストの名前の後ろに付けて表示する印（フィルタの名前には含まれない）
_SHOULD_PANIC = " - should panic"


def filtered_test_command(command: str, names: list[str]) -> str:
    """
    テストコマンドに、names のテストだけを完全一致で実行させる引数（libtest のフィルタ）を足す。
    names はテスト出力の名前（"<name> - should panic" を含む）でもよい。
    """
    names = [n[: -len(_SHOULD_PANIC)] if n.endswith(_SHOULD_PANIC) else n for n in names]
    filters = " ".join(shlex.quote(n) for n in dict.fromkeys(names))
    if " -- " in command or command.endswith(" --"):
        return f"{command} {filters} --exact"
    return f"{command} -- {filters} --exact"


def executables_from_cargo_messages(output: str) -> list[str]:
    """`cargo ... --message-format=json*` の出力から、ビルドした実行ファイル（テスト・バイナリ）を取り出す。"""
    paths: list[str] = []
    for line in output.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if msg.get("reason") != "compiler-artifact" or not msg.get("executable"):
            continue
        if "custom-build" in (msg.get("target") or {}).get("kind", []):
            continue
        if msg["executable"] not in paths:
            paths.append(msg["executable"])
    return paths


def existing_cases(record: BugRecord) -> list[str]:
    """
    修正に同梱されたテストのうち、バグを検出したケース（validation で fix:PASS / バグ状態:FAIL、揺れたものを除く）。
    valid でないレコードや、ケース単位の結果が無いレコードでは空。
    """
    v = record.validation
    if v is None or v.status != VALID or v.fix_result is None or v.buggy_result is None:
        return []
    flaky = set(v.flaky_tests)
    return [k for k in _flipped(v.fix_result, v.buggy_result) if k not in flaky]


# ---------------------------------------------------------------------------
# 計測
# ---------------------------------------------------------------------------

@dataclass
class LlvmTools:
    profdata: Path
    cov: Path


class CoverageMeasurer:
    """1レコード分の生成テスト（と比較用の同梱テスト）のカバレッジを計測する。"""

    def __init__(
        self,
        validator: Validator,
        lang_config: LanguageConfig,
        cov_config: CoverageConfig,
        report_dir: Path | None = None,
    ) -> None:
        self._validator = validator
        self._lang = lang_config
        self._cfg = cov_config
        self._report_dir = report_dir   # <dataset-dir>/coverage/<project_id>（save_lcov のとき）
        self._tools_cache: dict[str, LlvmTools] = {}

    def measure(self, repo_path: Path, record: BugRecord, compare_existing: bool = False) -> CoverageInfo:
        """record の確認済み生成テストを fix コミットに戻して計測する（保存はしない）。"""
        g = record.reproduction.generated_test
        now = datetime.now(timezone.utc)
        if self._lang.type.lower() != "rust":
            return CoverageInfo(
                status=COV_ERROR, measured_at=now, test_generated_at=g.generated_at if g else None,
                detail=f"LLVM coverage is only supported for Rust (language.type={self._lang.type})",
            )
        try:
            info = self._validator.run_in_fix_worktree(
                repo_path, record.fix.commit, lambda wt: self._measure_in(wt, record, compare_existing),
            )
        except SetupError as e:
            info = CoverageInfo(status=COV_SETUP_FAILED, measured_at=now, detail=str(e))
        except CoverageError as e:
            logger.warning(f"  [{record.id}] coverage: {str(e).splitlines()[0]}")
            info = CoverageInfo(status=COV_ERROR, measured_at=now, detail=str(e))
        except Exception as e:
            logger.exception(f"  [{record.id}] coverage measurement error: {e}")
            info = CoverageInfo(status=COV_ERROR, measured_at=now, detail=str(e))
        info.test_generated_at = g.generated_at if g else None
        info.toolchain = info.toolchain or (self._validator.last_environment.get("language_version") or "")
        return info

    def _measure_in(self, worktree: Path, record: BugRecord, compare_existing: bool) -> CoverageInfo:
        g = record.reproduction.generated_test
        assert g is not None
        tools = self._tools(worktree)
        adapter = self._validator.language_adapter

        # 生成テストを fix コミットに戻す（作成・変更したファイルの全文。旧データは主ファイルだけ）
        contents = {f.path: f.content for f in g.files} or {g.file_path: g.source_code}
        added: list[str] = []
        for rel, content in contents.items():
            path = worktree / rel
            if not path.exists():
                added.append(rel)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        if adapter is not None and added:
            adapter.invalidate_build_for(worktree, added)

        command, rustflags = instrumented_command(
            self._validator.test_command(worktree), os.environ.get("RUSTFLAGS", ""),
        )
        target_dir = (worktree / self._cfg.target_dir).resolve()
        profile_root = target_dir / "bp-profiles"
        env = {"RUSTFLAGS": rustflags, "CARGO_TARGET_DIR": str(target_dir)}

        objects = self._build(worktree, command, env, profile_root)

        patch = self._validator.source_patch(worktree, record.repository.buggy_commit, record.repository.fix_commit)
        changed = changed_lines(patch.source_patch)
        if not changed:
            logger.info(f"  [{record.id}] the fix adds or changes no source line; only overall coverage is measured")
        try:
            # 変更した関数は空白の違いを無視した差分で求める（字下げだけ変えた関数を数えない）
            functions = find_changed_functions(worktree, source_diff(
                worktree, record.repository.buggy_commit, record.repository.fix_commit, patch.source_files,
            ), adapter)
        except RuntimeError as e:
            raise CoverageError(str(e)) from None

        generated = self._measure_cases(
            worktree, tools, command, env, objects, profile_root, g.case_names, "generated", changed, functions,
            record.id,
        )
        existing = None
        notes: list[str] = []
        if compare_existing:
            cases = existing_cases(record)
            if cases:
                existing = self._measure_cases(
                    worktree, tools, command, env, objects, profile_root, cases, "existing", changed, functions,
                    record.id,
                )
            else:
                notes.append("no existing test case detected the bug; existing coverage not measured")
        if generated.cases_failed:
            notes.append(f"generated case(s) failed in the instrumented run: {', '.join(generated.cases_failed)}")
        return CoverageInfo(
            status=COV_MEASURED, measured_at=datetime.now(timezone.utc), detail="\n".join(notes),
            generated=generated, existing=existing,
        )

    def _build(self, worktree: Path, command: str, env: dict[str, str], profile_root: Path) -> list[str]:
        """計装ビルド（cargo test --no-run）を行い、ビルドした実行ファイルを返す。"""
        adapter = self._validator.language_adapter
        build = adapter.build_command(command) if adapter is not None else None
        if build is None:
            raise CoverageError(f"cannot derive a build command from the test command: {command}")
        build = f"{build} --message-format=json-render-diagnostics"
        # ビルドスクリプトも計装されて実行時にプロファイルを書くので、worktree を汚さないよう出力先を決める
        scratch = profile_root / "build"
        shutil.rmtree(scratch, ignore_errors=True)
        scratch.mkdir(parents=True, exist_ok=True)
        logger.info(f"  instrumented build: {build}")
        try:
            r = run_command(
                build, shell=True, cwd=worktree, timeout=self._lang.build_timeout,
                env={**env, "LLVM_PROFILE_FILE": str(scratch / "%p-%m.profraw")},
            )
        except subprocess.TimeoutExpired:
            raise CoverageError(f"instrumented build timed out after {self._lang.build_timeout}s: {build}") from None
        logger.debug(f"instrumented build exit={r.returncode}\n{r.stderr}")
        if r.returncode != 0:
            self._validator.check_disk_full(worktree, r.stdout, r.stderr)
            raise CoverageError(f"instrumented build failed: {build}\n{_tail(r.stderr or r.stdout)}")
        objects = [p for p in executables_from_cargo_messages(r.stdout) if Path(p).is_file()]
        if not objects:
            raise CoverageError(f"the instrumented build produced no executable: {build}")
        return objects

    def _measure_cases(
        self,
        worktree: Path,
        tools: LlvmTools,
        command: str,
        env: dict[str, str],
        objects: list[str],
        profile_root: Path,
        cases: list[str],
        label: str,
        changed: dict[str, list[int]],
        functions: dict[str, list[ChangedFunction]],
        bug_id: str,
    ) -> CoverageMetrics:
        """cases だけを計装付きで実行し、プロファイルを集めて CoverageMetrics にする。"""
        adapter = self._validator.language_adapter
        profdir = profile_root / label
        shutil.rmtree(profdir, ignore_errors=True)
        profdir.mkdir(parents=True, exist_ok=True)

        test_command = filtered_test_command(command, [split_case_key(c)[1] for c in cases])
        logger.info(f"  [{bug_id}] instrumented run of {len(cases)} {label} case(s)")
        logger.debug(f"  command: {test_command}")
        try:
            r = run_command(
                test_command, shell=True, cwd=worktree, merge_stderr=True, timeout=self._lang.test_timeout,
                env={**env, "LLVM_PROFILE_FILE": str(profdir / "%p-%m.profraw")},
            )
        except subprocess.TimeoutExpired:
            raise CoverageError(
                f"instrumented run of the {label} test timed out after {self._lang.test_timeout}s"
            ) from None
        logger.debug(f"instrumented {label} run exit={r.returncode}\n{r.stdout}")
        if r.returncode != 0:
            self._validator.check_disk_full(worktree, r.stdout)

        results = adapter.parse_test_output(r.stdout, "") if adapter is not None else []
        by_key: dict[str, bool] = {}
        for tc in results:
            by_key[tc.key] = by_key.get(tc.key, True) and tc.passed
        cases_run = [c for c in cases if c in by_key]
        cases_failed = [c for c in cases_run if not by_key[c]]
        if not cases_run:
            raise CoverageError(
                f"none of the {label} test case(s) ran in the instrumented run "
                f"({', '.join(cases[:5])})\n{_tail(r.stdout)}"
            )

        profraws = sorted(profdir.glob("*.profraw"))
        if not profraws:
            raise CoverageError(f"the instrumented {label} run wrote no profile (LLVM_PROFILE_FILE)")
        merged = profdir / "merged.profdata"
        inputs = profdir / "inputs.txt"
        inputs.write_text("\n".join(str(p) for p in profraws) + "\n", encoding="utf-8")
        self._tool(
            [str(tools.profdata), "merge", "-sparse", f"--input-files={inputs}", "-o", str(merged)],
            worktree, "llvm-profdata merge",
        )
        export = [
            str(tools.cov), "export", "-format=lcov", f"-instr-profile={merged}",
            f"-ignore-filename-regex={_IGNORE_FILENAME_REGEX}", objects[0],
        ]
        for obj in objects[1:]:
            export += ["-object", obj]
        lcov = self._tool(export, worktree, "llvm-cov export")

        target_rel = self._cfg.target_dir.replace("\\", "/").strip("/")
        exclude = list(dict.fromkeys([target_rel, *(adapter.build_artifact_dirs() if adapter else [])]))
        files = workspace_files(
            parse_lcov(lcov), worktree, self._lang.test_patterns, exclude,
            inline_test_ranges=adapter.inline_test_ranges if adapter is not None else None,
        )
        if self._cfg.save_lcov and self._report_dir is not None:
            out = self._report_dir / bug_id / f"{label}.lcov"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(to_lcov(files), encoding="utf-8")
        metrics = compute_metrics(files, changed, cases, cases_run, cases_failed, functions)
        ratio, fn_ratio = metrics.changed_line_ratio, metrics.changed_function_line_ratio
        logger.info(
            f"  [{bug_id}] {label}: changed lines {metrics.changed_lines_covered}/{metrics.changed_lines}"
            + (f" ({ratio:.0%})" if ratio is not None else "")
            + f", changed functions {metrics.changed_functions_entered}/{metrics.changed_functions_measured} entered"
            + f" (lines {metrics.changed_function_lines_covered}/{metrics.changed_function_lines}"
            + (f", {fn_ratio:.0%}" if fn_ratio is not None else "") + ")"
            + f", workspace lines {metrics.total_lines_covered}/{metrics.total_lines}"
        )
        return metrics

    def _tool(self, cmd: list[str], cwd: Path, label: str) -> str:
        try:
            r = run_command(cmd, cwd=cwd, timeout=max(600, self._lang.test_timeout))
        except subprocess.TimeoutExpired:
            raise CoverageError(f"{label} timed out") from None
        if r.returncode != 0:
            self._validator.check_disk_full(cwd, r.stderr)
            raise CoverageError(f"{label} failed (exit {r.returncode})\n{_tail(r.stderr or r.stdout)}")
        if r.stderr.strip():
            logger.debug(f"{label}: {r.stderr.strip()[:2000]}")
        return r.stdout

    def _tools(self, worktree: Path) -> LlvmTools:
        """llvm-profdata / llvm-cov を探す（coverage.llvm_tools_dir、無ければ worktree のツールチェインの sysroot）。"""
        if self._cfg.llvm_tools_dir:
            tools = _tools_in(Path(self._cfg.llvm_tools_dir).expanduser())
            if tools is None:
                raise CoverageError(f"llvm-profdata / llvm-cov not found in coverage.llvm_tools_dir={self._cfg.llvm_tools_dir}")
            return tools
        sysroot, host = _rustc_sysroot_and_host(worktree)
        key = f"{sysroot}|{host}"
        if key in self._tools_cache:
            return self._tools_cache[key]
        bindir = Path(sysroot) / "lib" / "rustlib" / host / "bin"
        tools = _tools_in(bindir)
        if tools is None and self._cfg.install_llvm_tools:
            logger.info(f"  llvm-tools not found in {bindir}; running rustup component add llvm-tools-preview")
            try:
                r = run_command(["rustup", "component", "add", "llvm-tools-preview"], cwd=worktree, timeout=600)
                if r.returncode != 0:
                    logger.warning(f"  rustup component add failed: {_tail(r.stderr or r.stdout, 500)}")
            except (OSError, subprocess.TimeoutExpired) as e:
                logger.warning(f"  rustup component add failed: {e}")
            tools = _tools_in(bindir)
        if tools is None:
            raise CoverageError(
                f"llvm-profdata / llvm-cov not found in {bindir}. Install them with "
                "`rustup component add llvm-tools-preview` for the toolchain used by the repository, "
                "or set coverage.llvm_tools_dir"
            )
        self._tools_cache[key] = tools
        return tools


def _tools_in(directory: Path) -> LlvmTools | None:
    suffix = ".exe" if os.name == "nt" else ""
    profdata, cov = directory / f"llvm-profdata{suffix}", directory / f"llvm-cov{suffix}"
    return LlvmTools(profdata=profdata, cov=cov) if profdata.is_file() and cov.is_file() else None


def _rustc_sysroot_and_host(worktree: Path) -> tuple[str, str]:
    """worktree で使われる rustc（rust-toolchain.toml があればその版）の sysroot とホストの target triple。"""
    try:
        sysroot = run_command(["rustc", "--print", "sysroot"], cwd=worktree, timeout=300)
        version = run_command(["rustc", "-vV"], cwd=worktree, timeout=300)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise CoverageError(f"could not run rustc: {e}") from None
    if sysroot.returncode != 0 or version.returncode != 0:
        raise CoverageError(f"rustc failed: {_tail(sysroot.stderr or version.stderr, 500)}")
    host = next((l.split(":", 1)[1].strip() for l in version.stdout.splitlines() if l.startswith("host:")), "")
    if not host:
        raise CoverageError("could not determine the host target from `rustc -vV`")
    return sysroot.stdout.strip(), host


# ---------------------------------------------------------------------------
# 集計（bp coverage の終わりと bp stats で使う）
# ---------------------------------------------------------------------------

def _dist(ratios: list[float | None]) -> dict[str, int]:
    d = {"0%": 0, "1-49%": 0, "50-99%": 0, "100%": 0, "n/a": 0}
    for r in ratios:
        if r is None:
            d["n/a"] += 1
        elif r == 0:
            d["0%"] += 1
        elif r < 0.5:
            d["1-49%"] += 1
        elif r < 1:
            d["50-99%"] += 1
        else:
            d["100%"] += 1
    return {k: v for k, v in d.items() if v}


def _ratio_summary(ratios: list[float | None], hit: int, total: int) -> dict:
    known = [r for r in ratios if r is not None]
    return {
        "mean": round(statistics.mean(known), 4) if known else None,
        "median": round(statistics.median(known), 4) if known else None,
        "pooled": round(hit / total, 4) if total else None,   # レコードをまたいで合算した割合
        "distribution": _dist(ratios),
    }


def _summary_of(metrics: list[CoverageMetrics]) -> dict:
    line_ratios = [m.line_ratio for m in metrics if m.line_ratio is not None]
    return {
        "records": len(metrics),
        "changed_line_coverage": _ratio_summary(
            [m.changed_line_ratio for m in metrics],
            sum(m.changed_lines_covered for m in metrics), sum(m.changed_lines for m in metrics),
        ),
        # 変更関数の行のうち実行された割合
        "changed_function_line_coverage": _ratio_summary(
            [m.changed_function_line_ratio for m in metrics],
            sum(m.changed_function_lines_covered for m in metrics), sum(m.changed_function_lines for m in metrics),
        ),
        # 計装された変更関数のうち、1行でも実行されたものの割合
        "changed_function_entry": _ratio_summary(
            [m.changed_function_entry_ratio for m in metrics],
            sum(m.changed_functions_entered for m in metrics), sum(m.changed_functions_measured for m in metrics),
        ),
        "workspace_line_coverage_mean": round(statistics.mean(line_ratios), 4) if line_ratios else None,
    }


def _compare(paired: list[BugRecord], ratio) -> dict[str, int]:
    """同じレコードの生成テストと同梱テストの割合（ratio(metrics)）を比べた件数。"""
    cmp = {"generated_higher": 0, "equal": 0, "existing_higher": 0, "n/a": 0}
    for r in paired:
        a, b = ratio(r.coverage.generated), ratio(r.coverage.existing)
        if a is None or b is None:
            cmp["n/a"] += 1
        elif abs(a - b) < 1e-9:
            cmp["equal"] += 1
        elif a > b:
            cmp["generated_higher"] += 1
        else:
            cmp["existing_higher"] += 1
    return cmp


def summarize(records: list[BugRecord]) -> dict:
    """
    records のカバレッジの集計。今の生成テストを今の方法で計測できたものだけを数える（古い計測・エラーは件数のみ）。
    existing（同梱テスト）を計測したレコードでは、同じレコードどうしの比較も出す。
    """
    measured: list[BugRecord] = []
    status_counts: dict[str, int] = {}
    stale = outdated = 0
    for r in records:
        c = r.coverage
        if c is None:
            continue
        if c.is_outdated:
            outdated += 1
            continue
        if c.status == COV_MEASURED and c.is_stale(r.reproduction.generated_test):
            stale += 1
            continue
        status_counts[c.status] = status_counts.get(c.status, 0) + 1
        if c.status == COV_MEASURED and c.generated is not None:
            measured.append(r)
    result = {
        "status": status_counts,
        "stale": stale,
        "outdated": outdated,      # 古い方法（COVERAGE_METHOD_VERSION より前）の結果。数えない
        "generated": _summary_of([r.coverage.generated for r in measured]),
    }
    paired = [r for r in measured if r.coverage.existing is not None]
    if paired:
        result["existing"] = _summary_of([r.coverage.existing for r in paired])
        result["paired_changed_line_coverage"] = _compare(paired, lambda m: m.changed_line_ratio)
        result["paired_changed_function_line_coverage"] = _compare(paired, lambda m: m.changed_function_line_ratio)
    return result
