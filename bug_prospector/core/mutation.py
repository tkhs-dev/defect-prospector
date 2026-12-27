"""
確認済みの生成テストの質を、修正行と修正で変更した関数に限ったミューテーション解析で評価する
（bp mutation、doc/mutation.md）。

カバレッジは「修正箇所を実行したか」しか分からない（RIPR モデルの Reachability だけ）。ここでは修正で
追加・変更した行に小さな変異（演算子の置き換え・否定の削除・関数の戻り値の置き換え等）を入れ、生成テストが
それを検出できるかを調べる。修正行の変異（scope=line）に加え、修正で変更した関数（core/changed_functions.py）
の残りの行の変異（scope=function）も調べ、範囲ごとにスコアを出す。変異の生成には cargo-mutants
（修正したファイルに絞った `--list --json --diff --file`）を使い、
変異の適用・ビルド・テストの実行は検証と同じテストコマンドで行う（cargo-mutants の実行部分は
`--package` で対象を絞るため、ワークスペースの feature の指定と両立しないことがある）。

1つの変異につきビルドは1回で、生成テストのケースと、比較用の同梱テストのうちバグを検出したケース
（compare_existing）を続けて実行する。現状は Rust のみ。

cargo-mutants はクレートのルートから `mod` 宣言をたどってファイルを集めるため、マクロの中の宣言
（tokio の `cfg_rt! { pub mod runtime; }` など）の先のファイルを見落とす。修正したファイルが見落とされて
いれば、単一ファイル指定（`--Zmutate-file`）で変異を作る。どちらも、--in-diff と同じ基準で修正行に掛かる
ものと、変更した関数の中にあるものを選ぶ。
変異を入れるファイルは、テストのビルドで実際にコンパイルされるかを事前に確かめる（されなければ変異を
入れてもテストは必ず通り、見逃しと誤判定されるため）。
"""
from __future__ import annotations

import json
import logging
import random
import re
import shlex
import statistics
import subprocess
import time
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

from ..config import LanguageConfig, MutationConfig
from .changed_functions import ChangedFunction, find_changed_functions, function_owner, source_diff
from .coverage import existing_cases, filtered_test_command, split_case_key
from .models.record import (
    COV_ERROR,
    COV_MEASURED,
    COV_SETUP_FAILED,
    FUNCTION_GENRES,
    MUT_CAUGHT,
    MUT_ERROR,
    MUT_MISSED,
    MUT_TIMEOUT,
    MUT_UNVIABLE,
    SCOPE_FUNCTION,
    SCOPE_LINE,
    SCOPES,
    BugRecord,
    MutantResult,
    MutationInfo,
    MutationMetrics,
)
from .process import run_command
from .validator import SetupError, Validator, _tail

logger = logging.getLogger(__name__)


class MutationError(Exception):
    """1レコードの解析を続けられない（MutationInfo.status=error、メッセージは detail）。"""


def needs_analysis(record: BugRecord, reanalyze: bool = False) -> bool:
    """解析済み（今の生成テストを今の方法で解析して成功している）でなければ解析する。"""
    m = record.mutation
    if reanalyze or m is None or m.status != COV_MEASURED or m.is_outdated:
        return True
    return m.is_stale(record.reproduction.generated_test)


# ---------------------------------------------------------------------------
# 純粋な関数
# ---------------------------------------------------------------------------

@dataclass
class Mutant:
    """cargo-mutants --list --json --diff の1件。"""
    name: str
    file: str
    line: int
    genre: str
    diff: str          # "--- <file>\n+++ <説明>\n@@ ..." の形の unified diff
    end_line: int = 0  # 変異で置き換える範囲（span）の最後の行。0 なら line と同じ
    function: str = ""          # 変異を入れる関数の名前（cargo-mutants の function_name）
    scope: str = SCOPE_LINE     # 修正行に掛かるか（line）、変更関数の残りの行か（function）

    def result(self, outcome: str) -> MutantResult:
        return MutantResult(name=self.name, file=self.file, line=self.line, genre=self.genre, outcome=outcome,
                            scope=self.scope, function=self.function)

    def lines(self) -> range:
        return range(self.line, max(self.line, self.end_line) + 1)

    @property
    def is_operator(self) -> bool:
        return self.genre not in FUNCTION_GENRES


def parse_mutant_list(text: str) -> list[Mutant]:
    """
    `cargo mutants --list --json --diff` の出力（JSON の配列）を Mutant にする。名前順。
    対象の変異が無いとき、cargo-mutants は `[]` ではなく何も出力しない（標準エラーに "No mutants to filter"）。
    """
    if not text.strip():
        return []
    try:
        data = json.loads(text)
    except ValueError:
        raise MutationError(f"could not parse the cargo-mutants listing as JSON:\n{_tail(text, 1000)}") from None
    mutants = []
    for d in data:
        span = d.get("span") or {}
        line = int((span.get("start") or {}).get("line", 0))
        mutants.append(Mutant(
            name=d["name"],
            file=d["file"],
            line=line,
            genre=d.get("genre", ""),
            diff=d.get("diff", ""),
            end_line=int((span.get("end") or {}).get("line", line)),
            function=str((d.get("function") or {}).get("function_name", "")),
        ))
    return sorted(mutants, key=lambda m: m.name)


_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def affected_lines(diff_text: str) -> dict[str, list[int]]:
    """
    unified diff から、ファイル（新しい側のパス。.rs だけ）ごとの「修正行」を求める。cargo-mutants の
    --in-diff（in_diff.rs の affected_lines）と同じ基準: 追加した行と、削除した箇所の前後の行
    （削除した行は新しいファイルに無いので、隣の行で代表させる）。行番号は新しいファイルのもの。
    """
    result: dict[str, list[int]] = {}
    path: str | None = None
    lines: list[int] = []
    lineno = 0
    prev_removed = False
    in_hunk = False

    def add(n: int) -> None:
        if path is not None and n >= 1 and (not lines or lines[-1] < n):
            lines.append(n)

    for raw in diff_text.splitlines():
        if raw.startswith("diff --git ") or (raw.startswith("--- ") and not in_hunk):
            in_hunk = False
            continue
        if raw.startswith("+++ ") and not in_hunk:
            target = raw[4:].strip().split("\t")[0]
            path = None if target == "/dev/null" else (target[2:] if target.startswith("b/") else target)
            if path is not None and path.endswith(".rs"):
                lines = result.setdefault(path, [])
            else:
                path = None
            continue
        m = _HUNK.match(raw)
        if m:
            in_hunk = True      # .rs 以外のファイルでも本文は本文として読む（行は記録しない）
            lineno = int(m.group(1))
            prev_removed = False
            continue
        if not in_hunk:
            continue
        tag = raw[:1]
        if tag == "-":
            prev_removed = True
            add(lineno - 1)
        elif tag in ("+", " ", ""):
            if prev_removed:
                add(lineno)
                prev_removed = False
            if tag == "+":
                add(lineno)
            lineno += 1
        elif tag == "\\":
            continue        # "\ No newline at end of file"
        else:
            in_hunk = False   # 次のファイルの見出し等
    return {p: ls for p, ls in result.items() if ls}


def significant_lines(changed: dict[str, list[int]], root: Path) -> dict[str, list[int]]:
    """
    changed のうち、空行とコメントだけの行（`//`・`///`・`//!` で始まる行）を除いたもの。root は新しい側の
    ファイルがあるディレクトリ。修正行の割合（MutationInfo.changed_lines）の分母に使う。ファイルが読めなければそのまま。
    """
    result: dict[str, list[int]] = {}
    for rel, numbers in changed.items():
        try:
            text = (root / rel).read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            result[rel] = list(numbers)
            continue
        kept = [n for n in numbers if n <= len(text) and (t := text[n - 1].strip()) and not t.startswith("//")]
        if kept:
            result[rel] = kept
    return result


def on_changed_lines(mutants: list[Mutant], changed: dict[str, list[int]]) -> list[Mutant]:
    """変異の範囲（span）が修正行に1行でも掛かるものだけを残す（--in-diff と同じ基準）。"""
    sets = {p: set(ls) for p, ls in changed.items()}
    return [m for m in mutants if any(n in sets.get(m.file, ()) for n in m.lines())]


def in_scope(
    mutants: list[Mutant], changed: dict[str, list[int]], functions: dict[str, list[ChangedFunction]],
) -> list[Mutant]:
    """
    修正行に掛かる変異（scope=line）と、変更した関数の行に始まるその他の変異（scope=function）を残し、
    scope を付ける。どちらでもない変異は除く。
    """
    on_lines = {m.name for m in on_changed_lines(mutants, changed)}
    result = []
    for m in mutants:
        if m.name in on_lines:
            result.append(replace(m, scope=SCOPE_LINE))
        elif function_owner(functions, m.file, m.line) is not None:
            result.append(replace(m, scope=SCOPE_FUNCTION))
    return result


def fallback_target(path: str) -> bool:
    """
    cargo-mutants が見落としたときに単一ファイル指定で補うファイルか。クレートの src/ の下の .rs だけ
    （examples/・benches/・build.rs はテストから実行されないので、変異を入れても見逃しと誤判定される）。
    """
    parts = Path(path).parts
    return (
        path.endswith(".rs") and "src" in parts
        and not {"examples", "benches", "tests"} & set(parts) and parts[-1] != "build.rs"
    )


def relocate(mutants: list[Mutant], path: str) -> list[Mutant]:
    """
    単一ファイル指定（--Zmutate-file）の変異はファイル名だけで表されるので、リポジトリからのパスに
    書き直す（名前の先頭とファイル。差分の見出しは applicable_patch が file から作り直す）。
    """
    out = []
    for m in mutants:
        name = path + m.name[len(m.file):] if m.name.startswith(m.file + ":") else m.name
        out.append(replace(m, name=name, file=path))
    return out


def mutated_functions(functions: dict[str, list[ChangedFunction]], mutants: list[Mutant]) -> int:
    """変更した関数のうち、変異（範囲のどこか）が関数の行に掛かるものの数。"""
    hit: set[tuple[str, int]] = set()
    for m in mutants:
        for f in functions.get(m.file, ()):
            if any(n in f.lines for n in m.lines()):
                hit.add((f.file, f.start))
    return len(hit)


def reach(changed: dict[str, list[int]], mutants: list[Mutant]) -> tuple[int, int, int]:
    """(修正行の数, 変異が掛かる修正行の数, 演算子レベルの変異が掛かる修正行の数)。"""
    hit: set[tuple[str, int]] = set()
    op_hit: set[tuple[str, int]] = set()
    sets = {p: set(ls) for p, ls in changed.items()}
    for m in mutants:
        for n in m.lines():
            if n in sets.get(m.file, ()):
                hit.add((m.file, n))
                if m.is_operator:
                    op_hit.add((m.file, n))
    return sum(len(ls) for ls in changed.values()), len(hit), len(op_hit)


def choose_mutants(mutants: list[Mutant], limit: int, seed: str) -> list[Mutant]:
    """limit 件を超えれば、seed（バグ ID）で決まる乱数で limit 件を選ぶ（名前順で返す）。0 なら全件。"""
    if limit <= 0 or len(mutants) <= limit:
        return list(mutants)
    chosen = random.Random(seed).sample(mutants, limit)
    return sorted(chosen, key=lambda m: m.name)


def applicable_patch(mutant: Mutant) -> str:
    """
    cargo-mutants の diff（2行目が変異の説明）を `git apply` できる形にする（a/ b/ を付けた同じパス）。
    """
    lines = mutant.diff.splitlines(keepends=True)
    if len(lines) < 3 or not lines[0].startswith("--- ") or not lines[1].startswith("+++ "):
        raise MutationError(f"unexpected diff for mutant {mutant.name!r}")
    body = "".join(lines[2:])
    if not body.endswith("\n"):
        body += "\n"
    return f"--- a/{mutant.file}\n+++ b/{mutant.file}\n{body}"


def classify(
    cases: list[str], results: dict[str, bool], returncode: int, timed_out: bool,
) -> str:
    """
    ある変異のもとでの cases の実行結果を判定する。results: ケース（TestCaseResult.key）→ 通ったか。
    - 時間切れ → timeout（検出とみなす）
    - 対象のケースのどれかが失敗 → caught
    - 対象のケースがすべて通った → missed
    - 結果の出なかったケースがあり、終了コードが 0 でない → caught（テストバイナリの異常終了等）
    - 1件も実行されず、終了コードが 0 → error
    """
    if timed_out:
        return MUT_TIMEOUT
    ran = [c for c in cases if c in results]
    if any(not results[c] for c in ran):
        return MUT_CAUGHT
    if ran and len(ran) == len(cases):
        return MUT_MISSED
    return MUT_CAUGHT if returncode != 0 else MUT_ERROR


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------

@dataclass
class _Listing:
    """修正行と変更関数に掛かる変異の列挙結果。"""
    mutants: list[Mutant]                       # scope=line と scope=function の両方
    changed: dict[str, list[int]]               # ファイル → 修正行（affected_lines）
    fallback_files: list[str]                   # 単一ファイル指定で補ったファイル
    skipped_files: list[str]                    # cargo-mutants が見落とし、補う対象でもないファイル
    functions: dict[str, list[ChangedFunction]] = field(default_factory=dict)   # 変更した関数

    @property
    def fallback_mutants(self) -> int:
        """補ったファイルの、修正行に掛かる変異の数。"""
        files = set(self.fallback_files)
        return sum(1 for m in self.mutants if m.file in files and m.scope == SCOPE_LINE)


# 変異を入れるファイルがコンパイルされるかを確かめるために、末尾に一時的に足す行
_PROBE_MARK = "bp-mutation-compile-probe"
_PROBE = f'\ncompile_error!("{_PROBE_MARK}");\n'


@dataclass
class _CaseSet:
    label: str
    cases: list[str]
    command: str = ""       # 絞り込んだテストコマンド
    timeout: int = 0        # 変異ごとの実行の時間制限（秒）


class MutationAnalyzer:
    """1レコード分の生成テスト（と比較用の同梱テスト）を、修正行の変異で評価する。"""

    def __init__(
        self,
        validator: Validator,
        lang_config: LanguageConfig,
        mut_config: MutationConfig,
        report_dir: Path | None = None,
    ) -> None:
        self._validator = validator
        self._lang = lang_config
        self._cfg = mut_config
        self._report_dir = report_dir   # <dataset-dir>/mutation/<project_id>（save_report のとき）
        self._tool_version: str | None = None

    def analyze(self, repo_path: Path, record: BugRecord, compare_existing: bool = False) -> MutationInfo:
        """record の確認済み生成テストを fix コミットに戻して解析する（保存はしない）。"""
        g = record.reproduction.generated_test
        now = datetime.now(timezone.utc)
        if self._lang.type.lower() != "rust":
            return MutationInfo(
                status=COV_ERROR, measured_at=now, test_generated_at=g.generated_at if g else None,
                detail=f"mutation analysis is only supported for Rust (language.type={self._lang.type})",
            )
        try:
            info = self._validator.run_in_fix_worktree(
                repo_path, record.fix.commit, lambda wt: self._analyze_in(wt, record, compare_existing),
            )
        except SetupError as e:
            info = MutationInfo(status=COV_SETUP_FAILED, measured_at=now, detail=str(e))
        except MutationError as e:
            logger.warning(f"  [{record.id}] mutation: {str(e).splitlines()[0]}")
            info = MutationInfo(status=COV_ERROR, measured_at=now, detail=str(e))
        except Exception as e:
            logger.exception(f"  [{record.id}] mutation analysis error: {e}")
            info = MutationInfo(status=COV_ERROR, measured_at=now, detail=str(e))
        info.test_generated_at = g.generated_at if g else None
        info.toolchain = info.toolchain or (self._validator.last_environment.get("language_version") or "")
        info.tool = info.tool or (self._tool_version or "")
        info.ignore_whitespace = self._cfg.ignore_whitespace
        return info

    def _analyze_in(self, worktree: Path, record: BugRecord, compare_existing: bool) -> MutationInfo:
        g = record.reproduction.generated_test
        assert g is not None
        adapter = self._validator.language_adapter
        self._tool_version = self._tool_version or self._version(worktree)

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

        # 修正行と変更関数に掛かる変異を列挙する
        listing = self._list_mutants(worktree, record)
        everything = listing.mutants
        mutants_all = [m for m in everything if m.scope == SCOPE_LINE]
        notes: list[str] = []
        if listing.fallback_files:
            notes.append(
                f"{listing.fallback_mutants} mutant(s) listed with --Zmutate-file from file(s) cargo-mutants "
                f"did not discover: {', '.join(listing.fallback_files)}"
            )
        if listing.skipped_files:
            notes.append(
                "changed file(s) not discovered by cargo-mutants and not under src/ (not mutated): "
                + ", ".join(listing.skipped_files)
            )

        command = build = None
        uncompiled: list[str] = []
        if everything:
            command = self._validator.test_command(worktree)
            build = adapter.build_command(command) if adapter is not None else None
            if build is None:
                raise MutationError(f"cannot derive a build command from the test command: {command}")
            if not self._build(worktree, build):
                raise MutationError(f"the unmutated tree does not build: {build}")
            # テストのビルドでコンパイルされないファイルの変異は、入れてもテストが必ず通る（見逃しと誤判定される）
            files = sorted({m.file for m in everything})
            compiled = self._compiled_files(worktree, build, files)
            uncompiled = [f for f in files if f not in compiled]
            if uncompiled:
                notes.append(
                    f"{sum(1 for m in everything if m.file in uncompiled)} mutant(s) dropped: file(s) not "
                    f"compiled by the test build ({', '.join(uncompiled)})"
                )
        candidates = [m for m in mutants_all if m.file not in uncompiled]
        function_all = [m for m in everything if m.scope == SCOPE_FUNCTION]
        function_candidates = [m for m in function_all if m.file not in uncompiled]
        counted = significant_lines(listing.changed, worktree)
        changed_lines, mutated_lines, operator_lines = reach(counted, candidates)
        unmutated_file_lines = sum(len(counted.get(f, ())) for f in listing.skipped_files)
        if not candidates:
            if not changed_lines:
                notes.append(
                    "no changed line of code in a Rust source file (whitespace, comment or non-Rust changes only)"
                )
            elif not mutants_all and unmutated_file_lines == changed_lines:
                notes.append(
                    f"no mutant: the {changed_lines} changed line(s) are only in file(s) that are not mutated "
                    f"({', '.join(listing.skipped_files)})"
                )
            elif not mutants_all:
                notes.append(
                    f"no mutant on the {changed_lines} changed line(s) (cargo-mutants does not mutate macro "
                    "bodies, literals or attributes)"
                )
            else:
                notes.append(f"all {len(mutants_all)} mutant(s) are in file(s) not compiled by the test build")

        changed_functions = sum(len(fs) for fs in listing.functions.values())
        functions_mutated = mutated_functions(listing.functions, candidates + function_candidates)

        # 修正行の変異と、変更関数の残りの行の変異は、それぞれの上限で別々に抽出する
        line_mutants = choose_mutants(candidates, self._cfg.max_mutants, record.id)
        if len(line_mutants) < len(candidates):
            notes.append(
                f"{len(line_mutants)} of {len(candidates)} changed-line mutant(s) sampled (mutation.max_mutants)"
            )
        function_mutants = choose_mutants(
            function_candidates, self._cfg.max_function_mutants, f"{record.id}:function",
        )
        if len(function_mutants) < len(function_candidates):
            notes.append(
                f"{len(function_mutants)} of {len(function_candidates)} other mutant(s) in the changed functions "
                "sampled (mutation.max_function_mutants)"
            )
        mutants = sorted(line_mutants + function_mutants, key=lambda m: m.name)
        logger.info(
            f"  [{record.id}] {len(mutants_all)} mutant(s) on {mutated_lines}/{changed_lines} changed line(s)"
            + (f" ({listing.fallback_mutants} via --Zmutate-file)" if listing.fallback_mutants else "")
            + f", {len(function_all)} more in {changed_functions} changed function(s)"
            + (f"; {len(everything) - len(candidates) - len(function_candidates)} not compiled" if uncompiled else "")
            + (f"; testing {len(mutants)}" if len(mutants) < len(everything) else "")
        )

        sets = [_CaseSet("generated", list(g.case_names))]
        if compare_existing:
            cases = existing_cases(record)
            if cases:
                sets.append(_CaseSet("existing", cases))
            else:
                notes.append("no existing test case detected the bug; existing tests not analyzed")

        results: dict[str, list[MutantResult]] = {s.label: [] for s in sets}
        if mutants:
            assert command is not None and build is not None
            for s in sets:
                s.command = filtered_test_command(command, [split_case_key(c)[1] for c in s.cases])

            # 変異前: ビルドでき（コンパイル確認で変えたファイルを戻した状態で作り直す）、対象のケースが
            # 通ることを確かめ、実行時間から時間制限を決める
            if not self._build(worktree, build):
                raise MutationError(f"the unmutated tree does not build: {build}")
            # 生成テストが通らなければ解析できない。比較用の同梱テストが通らなければ、それだけを外して続ける
            for s in list(sets):
                elapsed, outcome = self._run(worktree, s, self._lang.test_timeout)
                if outcome != MUT_MISSED:
                    message = f"the {s.label} case(s) do not pass on the unmutated fix commit ({outcome})"
                    if s.label == "generated":
                        raise MutationError(message)
                    notes.append(f"{message}; existing tests not analyzed")
                    logger.warning(f"  [{record.id}] {message}; existing tests not analyzed")
                    sets.remove(s)
                    del results[s.label]
                    continue
                s.timeout = int(min(
                    self._lang.test_timeout,
                    max(self._cfg.min_test_timeout, elapsed * self._cfg.timeout_multiplier),
                ))

            for i, mutant in enumerate(mutants, 1):
                outcomes = self._try_mutant(worktree, build, mutant, sets)
                for s in sets:
                    results[s.label].append(mutant.result(outcomes[s.label]))
                logger.info(
                    f"  [{record.id}] ({i}/{len(mutants)}) {mutant.name}: "
                    + ", ".join(f"{s.label}={outcomes[s.label]}" for s in sets)
                )

        info = MutationInfo(
            status=COV_MEASURED, measured_at=datetime.now(timezone.utc), detail="\n".join(notes),
            mutants_listed=len(mutants_all),
            changed_lines=changed_lines,
            unmutated_file_lines=unmutated_file_lines,
            mutated_lines=mutated_lines,
            operator_mutated_lines=operator_lines,
            fallback_mutants=listing.fallback_mutants,
            uncompiled_mutants=len(mutants_all) - len(candidates),
            changed_functions=changed_functions,
            mutated_functions=functions_mutated,
            function_mutants_listed=len(function_all),
            uncompiled_function_mutants=len(function_all) - len(function_candidates),
            generated=MutationMetrics(cases=sets[0].cases, mutants=results["generated"]),
            existing=(
                MutationMetrics(cases=sets[1].cases, mutants=results["existing"]) if len(sets) > 1 else None
            ),
        )
        self._save_report(record.id, info, mutants)
        return info

    def _list_mutants(self, worktree: Path, record: BugRecord) -> _Listing:
        """
        修正（ソース差分）で追加・変更した行に掛かる変異と、変更した関数の中の変異を cargo-mutants で列挙する。
        修正したファイルを cargo-mutants が見落としていれば（マクロの中の mod 宣言の先など）、単一ファイル指定で補う。
        """
        empty = _Listing(mutants=[], changed={}, fallback_files=[], skipped_files=[])
        patch = self._validator.source_patch(worktree, record.repository.buggy_commit, record.repository.fix_commit)
        files = patch.source_files
        if not files:
            return empty
        try:
            diff = source_diff(
                worktree, record.repository.buggy_commit, record.repository.fix_commit, files,
                self._cfg.ignore_whitespace,
            )
        except RuntimeError as e:
            raise MutationError(str(e)) from None
        changed = affected_lines(diff)
        if not changed:
            return empty   # 空白の違いだけ、または Rust 以外のファイルだけの修正
        functions = find_changed_functions(worktree, diff, self._validator.language_adapter)

        # cargo-mutants がたどれるファイルは、修正したファイルに絞ってまとめて列挙する
        discovered = {d["path"] for d in json.loads(
            self._cargo_mutants(worktree, ["--list-files", "--json", "--workspace", "--no-config"]) or "[]"
        )}
        targets = sorted(p for p in changed if p in discovered)
        mutants: list[Mutant] = []
        if targets:
            args = ["--list", "--json", "--diff", "--workspace", "--no-config"]
            for path in targets:
                args += ["--file", path]
            mutants = in_scope(parse_mutant_list(self._cargo_mutants(worktree, args)), changed, functions)

        # cargo-mutants がたどれなかった修正ファイルを補う
        fallback_files: list[str] = []
        skipped_files: list[str] = []
        for path in sorted(changed):
            if path in discovered or not (worktree / path).is_file():
                continue
            if not fallback_target(path):
                skipped_files.append(path)
                continue
            listed = parse_mutant_list(self._cargo_mutants(
                worktree, ["--list", "--json", "--diff", "--no-config", "--Zmutate-file", path],
            ))
            fallback_files.append(path)
            mutants += in_scope(relocate(listed, path), {path: changed[path]}, functions)
        # 名前で重複を除く（--list-files とのパスの基準がずれて、見つかっていたファイルを補った場合）
        unique = {m.name: m for m in mutants}
        return _Listing(
            mutants=sorted(unique.values(), key=lambda m: m.name), changed=changed,
            fallback_files=fallback_files, skipped_files=skipped_files, functions=functions,
        )

    def _cargo_mutants(self, worktree: Path, args: list[str]) -> str:
        cmd = [*shlex.split(self._cfg.cargo_mutants), *args]
        try:
            r = run_command(cmd, cwd=worktree, timeout=600)
        except subprocess.TimeoutExpired:
            raise MutationError(f"cargo-mutants timed out: {shlex.join(args)}") from None
        if r.returncode != 0:
            raise MutationError(
                f"cargo-mutants failed (exit {r.returncode}): {shlex.join(args)}\n{_tail(r.stderr or r.stdout)}"
            )
        return r.stdout

    def _compiled_files(self, worktree: Path, build: str, files: list[str]) -> set[str]:
        """
        files のうち、テストのビルド（build）で実際にコンパイルされるものを返す。ファイルの末尾に
        compile_error! を一時的に足してビルドし、その印のエラーが出るかで判定する（cfg や feature で
        無効なモジュールのファイルは読まれないのでエラーにならない）。印の無いエラーで失敗したときは
        判定できないので、コンパイルされるものとして扱う。
        """
        compiled: set[str] = set()
        for rel in files:
            path = worktree / rel
            original = path.read_bytes()
            try:
                path.write_bytes(original + _PROBE.encode())
                try:
                    r = run_command(build, shell=True, cwd=worktree, merge_stderr=True,
                                    timeout=self._lang.build_timeout)
                except subprocess.TimeoutExpired:
                    logger.warning(f"  compile check of {rel} timed out; assuming it is compiled")
                    compiled.add(rel)
                    continue
            finally:
                path.write_bytes(original)
            if _PROBE_MARK in (r.stdout or ""):
                compiled.add(rel)
            elif r.returncode != 0:
                logger.warning(f"  compile check of {rel} failed without the probe error; assuming it is compiled")
                compiled.add(rel)
            else:
                logger.info(f"  {rel} is not compiled by the test build; its mutants are dropped")
        return compiled

    def _try_mutant(self, worktree: Path, build: str, mutant: Mutant, sets: list[_CaseSet]) -> dict[str, str]:
        """mutant を当ててビルドし、各ケースの集合を実行して判定する。最後に元に戻す。"""
        path = worktree / mutant.file
        original = path.read_bytes()
        patch_file = worktree / self._scratch_dir() / "mutant.diff"
        patch_file.parent.mkdir(parents=True, exist_ok=True)
        patch_file.write_text(applicable_patch(mutant), encoding="utf-8")
        try:
            r = run_command(["git", "apply", str(patch_file)], cwd=worktree, timeout=60)
            if r.returncode != 0:
                logger.warning(f"  could not apply mutant {mutant.name}: {_tail(r.stderr, 300)}")
                return {s.label: MUT_ERROR for s in sets}
            if not self._build(worktree, build):
                return {s.label: MUT_UNVIABLE for s in sets}
            return {s.label: self._run(worktree, s, s.timeout)[1] for s in sets}
        finally:
            path.write_bytes(original)

    def _build(self, worktree: Path, build: str) -> bool:
        try:
            r = run_command(build, shell=True, cwd=worktree, timeout=self._lang.build_timeout)
        except subprocess.TimeoutExpired:
            logger.warning(f"  build timed out after {self._lang.build_timeout}s")
            return False
        if r.returncode != 0:
            self._validator.check_disk_full(worktree, r.stdout, r.stderr)
            logger.debug(f"build failed:\n{_tail(r.stderr or r.stdout, 2000)}")
        return r.returncode == 0

    def _run(self, worktree: Path, s: _CaseSet, timeout: int) -> tuple[float, str]:
        """s のケースだけを実行し、(実行時間, 判定) を返す。"""
        adapter = self._validator.language_adapter
        start = time.monotonic()
        try:
            r = run_command(s.command, shell=True, cwd=worktree, merge_stderr=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return time.monotonic() - start, MUT_TIMEOUT
        elapsed = time.monotonic() - start
        if r.returncode != 0:
            self._validator.check_disk_full(worktree, r.stdout)
        parsed = adapter.parse_test_output(r.stdout, "") if adapter is not None else []
        by_key: dict[str, bool] = {}
        for tc in parsed:
            by_key[tc.key] = by_key.get(tc.key, True) and tc.passed
        return elapsed, classify(s.cases, by_key, r.returncode, False)

    def _scratch_dir(self) -> str:
        """変異の差分等の置き場（worktree からの相対。gitignore される target/ の下）。"""
        return "target/bp-mutation"

    def _version(self, worktree: Path) -> str:
        try:
            r = run_command([*shlex.split(self._cfg.cargo_mutants), "--version"], cwd=worktree, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise MutationError(f"could not run cargo-mutants ({self._cfg.cargo_mutants}): {e}") from None
        if r.returncode != 0:
            raise MutationError(
                f"cargo-mutants is not available ({self._cfg.cargo_mutants}). Install it with "
                f"`cargo install --locked cargo-mutants`, or set mutation.cargo_mutants\n{_tail(r.stderr or r.stdout, 500)}"
            )
        return r.stdout.strip()

    def _save_report(self, bug_id: str, info: MutationInfo, mutants: list[Mutant]) -> None:
        if not (self._cfg.save_report and self._report_dir is not None):
            return
        out = self._report_dir / bug_id / "mutants.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        diffs = {m.name: m.diff for m in mutants}
        payload = {
            "generated": [asdict(m) for m in info.generated.mutants] if info.generated else [],
            "existing": [asdict(m) for m in info.existing.mutants] if info.existing else None,
            "diffs": diffs,
        }
        out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# 集計（bp mutation の終わりと bp stats で使う）
# ---------------------------------------------------------------------------

def _dist(scores: list[float | None]) -> dict[str, int]:
    d = {"0%": 0, "1-49%": 0, "50-99%": 0, "100%": 0, "n/a": 0}
    for s in scores:
        if s is None:
            d["n/a"] += 1
        elif s == 0:
            d["0%"] += 1
        elif s < 0.5:
            d["1-49%"] += 1
        elif s < 1:
            d["50-99%"] += 1
        else:
            d["100%"] += 1
    return {k: v for k, v in d.items() if v}


# 集計で分ける変異の範囲（MutationMetrics.subset の kind）
KINDS = ("all", "operator", "function")


def _score_summary(metrics: list[MutationMetrics]) -> dict:
    scores = [m.score for m in metrics]
    known = [s for s in scores if s is not None]
    viable = sum(m.viable for m in metrics)
    return {
        "mean": round(statistics.mean(known), 4) if known else None,
        "median": round(statistics.median(known), 4) if known else None,
        "pooled": round(sum(m.killed for m in metrics) / viable, 4) if viable else None,   # 変異を合算した割合
        "distribution": _dist(scores),   # n/a: その範囲のビルドできる変異が無いレコード
    }


def _summary_of(metrics: list[MutationMetrics]) -> dict:
    """
    範囲（scope）ごと: changed_lines（修正行の変異）、changed_functions（変更関数の変異すべて）。
    その中で種類（kind）ごと: all（全変異）、operator（演算子レベルの変異。主指標）、function（関数全体の置き換え）。
    """
    return {
        "records": len(metrics),
        **{
            scope: {
                "mutants": {
                    kind: {
                        o: sum(m.subset(kind, scope).count(o) for m in metrics)
                        for o in (MUT_CAUGHT, MUT_MISSED, MUT_TIMEOUT, MUT_UNVIABLE, MUT_ERROR)
                    }
                    for kind in KINDS
                },
                "mutation_score": {kind: _score_summary([m.subset(kind, scope) for m in metrics]) for kind in KINDS},
            }
            for scope in SCOPES
        },
    }


def _reach_summary(infos: list[MutationInfo]) -> dict:
    """
    変異を作れた範囲。lines: 修正行のうち変異が掛かる行の割合（測れていない修正行がどれだけあるか）。
    records: 解析できる変異が 0 件のレコードを理由別に数える。
    """
    changed = sum(m.changed_lines for m in infos)
    mutated = sum(m.mutated_lines for m in infos)
    operator = sum(m.operator_mutated_lines for m in infos)
    no_mutants = [m for m in infos if m.mutants_listed - m.uncompiled_mutants == 0]
    nothing = [m for m in no_mutants if m.changed_lines and m.mutants_listed == 0]
    functions = sum(m.changed_functions for m in infos)
    mutated_fns = sum(m.mutated_functions for m in infos)
    return {
        "functions": {
            "changed": functions,
            "mutated": mutated_fns,
            "mutated_ratio": round(mutated_fns / functions, 4) if functions else None,
        },
        "lines": {
            "changed": changed,
            "mutated": mutated,
            "operator_mutated": operator,
            "mutated_ratio": round(mutated / changed, 4) if changed else None,
            "operator_mutated_ratio": round(operator / changed, 4) if changed else None,
        },
        "mutants": {
            "listed": sum(m.mutants_listed for m in infos),
            "fallback": sum(m.fallback_mutants for m in infos),
            "uncompiled": sum(m.uncompiled_mutants for m in infos),
            # 変更関数の、修正行以外の行の変異
            "function_listed": sum(m.function_mutants_listed for m in infos),
            "function_uncompiled": sum(m.uncompiled_function_mutants for m in infos),
        },
        "records_without_mutants": {
            "no_changed_line": sum(1 for m in no_mutants if m.changed_lines == 0),
            "only_unmutated_files": sum(1 for m in nothing if m.unmutated_file_lines == m.changed_lines),
            "nothing_to_mutate": sum(1 for m in nothing if m.unmutated_file_lines < m.changed_lines),
            "not_compiled": sum(1 for m in no_mutants if m.mutants_listed and m.uncompiled_mutants == m.mutants_listed),
        },
    }


def summarize(records: list[BugRecord]) -> dict:
    """
    records のミューテーション解析の集計。今の生成テストを解析できたものだけを数える（古い結果・エラーは件数のみ）。
    existing を解析したレコードでは、同じレコード・同じ変異での比較も出す。
    """
    measured: list[BugRecord] = []
    status_counts: dict[str, int] = {}
    stale = outdated = 0
    for r in records:
        m = r.mutation
        if m is None:
            continue
        if m.is_outdated:
            outdated += 1
            continue
        if m.status == COV_MEASURED and m.is_stale(r.reproduction.generated_test):
            stale += 1
            continue
        status_counts[m.status] = status_counts.get(m.status, 0) + 1
        if m.status == COV_MEASURED and m.generated is not None:
            measured.append(r)
    result = {
        "status": status_counts,
        "stale": stale,
        "outdated": outdated,      # 古い方法（MUTATION_METHOD_VERSION より前）の結果。数えない
        "reach": _reach_summary([r.mutation for r in measured]),
        "generated": _summary_of([r.mutation.generated for r in measured]),
    }
    paired = [r for r in measured if r.mutation.existing is not None]
    if paired:
        result["existing"] = _summary_of([r.mutation.existing for r in paired])
        result["paired_mutation_score"] = {scope: {} for scope in SCOPES}
        result["paired_mutants"] = {scope: {} for scope in SCOPES}
        for scope, kind in [(sc, k) for sc in SCOPES for k in KINDS]:
            cmp = {"generated_higher": 0, "equal": 0, "existing_higher": 0, "n/a": 0}
            # 変異ごと: どちらが検出したか
            only = {"generated_only": 0, "existing_only": 0, "both": 0, "neither": 0}
            for r in paired:
                gen, ex = r.mutation.generated.subset(kind, scope), r.mutation.existing.subset(kind, scope)
                a, b = gen.score, ex.score
                if a is None or b is None:
                    cmp["n/a"] += 1
                elif abs(a - b) < 1e-9:
                    cmp["equal"] += 1
                elif a > b:
                    cmp["generated_higher"] += 1
                else:
                    cmp["existing_higher"] += 1
                ex_outcome = {m.name: m.outcome for m in ex.mutants}
                for m in gen.mutants:
                    e = ex_outcome.get(m.name)
                    if m.outcome in (MUT_UNVIABLE, MUT_ERROR) or e in (None, MUT_UNVIABLE, MUT_ERROR):
                        continue
                    gk, ek = m.outcome != MUT_MISSED, e != MUT_MISSED
                    key = "both" if gk and ek else "generated_only" if gk else "existing_only" if ek else "neither"
                    only[key] += 1
            result["paired_mutation_score"][scope][kind] = cmp
            result["paired_mutants"][scope][kind] = only
    return result
