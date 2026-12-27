from __future__ import annotations

import json
import logging
import re
import shlex
import subprocess
from pathlib import Path

from .base import FunctionSpan, LanguageAdapter
from ...core.process import run_command
from ...core.test_lint import ForbiddenConstruct
from ...core.models.record import TestCaseResult


logger = logging.getLogger(__name__)

# `cargo test` / `cargo +nightly test`（引数の前の部分）
_CARGO_TEST = re.compile(r"\bcargo(?:\s+\+\S+)?\s+test\b")
_PACKAGE_SELECTION = {"--workspace", "--all", "-p", "--package"}


class RustAdapter(LanguageAdapter):

    @property
    def language_name(self) -> str:
        return "rust"

    def detect(self, repo_path: Path) -> bool:
        return (repo_path / "Cargo.toml").exists()

    def default_test_patterns(self) -> list[str]:
        return ["tests/**", "**/tests/*.rs"]

    def default_test_command(self, repo_path: Path) -> str:
        return "cargo test"

    def default_setup_commands(self, repo_path: Path) -> list[str]:
        return ["cargo build --quiet"]

    def default_pinning_commands(self) -> list[str]:
        # 各依存を Cargo.toml が要求する最小バージョン＝そのコミットを書いた当時に存在した
        # バージョンに寄せる。direct-minimal-versions は直接依存だけを対象にするので、
        # 推移的依存が古くなりすぎて壊れる minimal-versions より安定する。nightly が必要。
        return ["cargo -Z direct-minimal-versions update"]

    def stale_paths_on_reset(self) -> list[str]:
        # ライブラリの Cargo.lock は gitignore されていることが多く、前のコミットの cargo build が
        # 作ったものが残ると、そのコミットには無い依存バージョンで解決されてビルドが壊れうる
        return ["Cargo.lock"]

    def build_artifact_dirs(self) -> list[str]:
        return ["target"]

    def invalidate_build_for(self, worktree: Path, added_paths: list[str]) -> None:
        """
        追加したファイルの祖先ディレクトリにあるモジュールの入口（`<dir>.rs` / `<dir>/mod.rs` /
        `<dir>/lib.rs` / `<dir>/main.rs`）の更新時刻を進め、cargo にそのテストターゲットを再ビルドさせる。
        例: tests/regression/issue1.rs を追加 → tests/regression.rs（automod::dir! の呼び出し元）に触れる。
        worktree は使い捨てなので、更新時刻を変えても副作用はない。
        """
        root = worktree.resolve()
        touched: set[Path] = set()
        for rel in added_paths:
            d = (root / rel).parent
            while d != root and root in d.parents:
                for entry in (d.with_suffix(".rs"), d / "mod.rs", d / "lib.rs", d / "main.rs"):
                    if entry.is_file() and entry not in touched:
                        entry.touch()
                        touched.add(entry)
                d = d.parent

    def prepare_test_command(self, command: str, worktree: Path) -> str:
        """
        `cargo test` に次を補う（指定済みなら何もしない）。`--` 以降（テストバイナリへの引数）には足さない。
          --no-fail-fast: 失敗したテスト対象で止まらず、残りのテスト対象も実行する
          --workspace:    リポジトリが Cargo ワークスペースで、パッケージの選択（--workspace / --all /
                          -p / --package）が無ければ、全メンバーをテスト対象にする
        """
        m = _CARGO_TEST.search(command)
        if m is None:
            return command
        head, rest = command[:m.end()], command[m.end():]
        args_part, sep, tail = rest.partition(" -- ")
        tokens = set(args_part.split())
        extra = []
        if not tokens & _PACKAGE_SELECTION and not any(t.startswith(("--package=", "-p")) and t != "-p" for t in tokens) \
                and _is_workspace(worktree):
            extra.append("--workspace")
        if "--no-fail-fast" not in tokens:
            extra.append("--no-fail-fast")
        if not extra:
            return command
        return f"{head} {' '.join(extra)}{args_part}{sep}{tail}"

    def inline_test_ranges(self, path: str, content: str) -> list[tuple[int, int]]:
        """
        `#[cfg(test)]` の付いた項目（`mod tests { ... }`、関数、`use` 等）と、`#[test]` / `#[tokio::test]` 等の
        付いた関数の範囲。文字列・コメント内の波括弧に惑わされないよう、それらを空白に置き換えてから数える。
        範囲には、テスト以外のコードと同じ行に無い行だけを入れる（同居する行の変更はソース扱いにして、
        バグ状態のソースを正しく戻すことを優先する）。マクロで生成されるテストモジュール等は検出しない。
        """
        if not path.endswith(".rs"):
            return []
        code = _mask_rust(content)
        ranges: list[tuple[int, int]] = []
        for pattern in (_CFG_TEST_ATTR, _TEST_ATTR):
            for m in pattern.finditer(code):
                end = _item_end(code, m.end())
                if end is None:
                    continue
                start_line, end_line = _line_of(content, m.start()), _line_of(content, end)
                if code[code.rfind("\n", 0, m.start()) + 1:m.start()].strip():
                    start_line += 1   # 属性の前に別のコードがある
                line_end = code.find("\n", end)
                if code[end + 1:len(code) if line_end < 0 else line_end].strip():
                    end_line -= 1     # 閉じ括弧の後に別のコードがある
                if start_line <= end_line:
                    ranges.append((start_line, end_line))
        return _merge_ranges(ranges)

    def function_ranges(self, path: str, content: str) -> list[FunctionSpan]:
        """
        `fn` 項目（自由関数・メソッド・入れ子の関数）のうち本体のあるものの範囲。`fn` のある行から本体の
        閉じ括弧の行まで（その上の属性・doc コメントは含めない）。トレイトの本体の無い宣言、関数ポインタ型、
        クロージャ、マクロで生成される関数（`fn $name` 等）は含めない。文字列・コメントは空白にしてから数える。
        """
        if not path.endswith(".rs"):
            return []
        code = _mask_rust(content)
        spans: list[FunctionSpan] = []
        for m in _FN_ITEM.finditer(code):
            body = _fn_body_start(code, m.end())
            if body is None:
                continue
            close = _matching(code, body, "{", "}")
            if close is None:
                continue
            spans.append(FunctionSpan(name=m.group(1), start=_line_of(content, m.start()), end=_line_of(content, close)))
        return spans

    def toolchain_version(self, worktree: Path) -> str | None:
        """`rustc -V` と `cargo -V`（worktree で実行。rust-toolchain.toml があればその版になる）。"""
        out = []
        for cmd in (["rustc", "-V"], ["cargo", "-V"]):
            try:
                r = run_command(cmd, cwd=worktree, timeout=60)
            except (OSError, subprocess.TimeoutExpired):
                return None
            if r.returncode != 0:
                return None
            out.append(r.stdout.strip())
        return "; ".join(out)

    def forbidden_test_constructs(self) -> list[ForbiddenConstruct]:
        read_source = (
            "the test reads the crate's source code and inspects its text instead of running it. "
            "Exercise the behaviour through the code's API or binary and check the observable result."
        )
        run_cargo = (
            "the test runs cargo (or builds examples/other targets) from inside the test. Do not build "
            "or run another cargo invocation in a test: call the code directly, or use a binary the test "
            "harness already builds (e.g. CARGO_BIN_EXE_<name>). If the buggy code is only compiled "
            "under a Cargo feature the test command does not enable, write the test so that it does not "
            "depend on that feature."
        )
        return [
            ForbiddenConstruct(r'include_(?:str|bytes)!.*["/]src/[^"]*\.rs"', read_source),
            ForbiddenConstruct(
                r'(?:read_to_string|fs::read|File::open)\b.*["/]src/[^"]*\.rs"', read_source,
            ),
            ForbiddenConstruct(r'\.join\(\s*"(?:\./)?src/[^"]*\.rs"', read_source),
            ForbiddenConstruct(r'env!\(\s*"CARGO"\s*\)', run_cargo),
            ForbiddenConstruct(r'var(?:_os)?\(\s*"CARGO"\s*\)', run_cargo),
            ForbiddenConstruct(r'Command::new\(\s*"cargo"', run_cargo),
            ForbiddenConstruct(r'\bcompile_examples?\s*\(', run_cargo),
            ForbiddenConstruct(r'\bescargot::|\bCargoBuild\b', run_cargo),
        ]

    def generated_artifact_paths(self) -> list[str]:
        # cargo がテスト実行・ビルドのたびに書き換えることがある（ロックファイルをコミットしている
        # リポジトリでも、ツールチェインの版によって形式や解決結果が変わる）
        return ["Cargo.lock"]

    def apply_optional_features(self, command: str, worktree: Path, features: list[str]) -> str:
        """
        `cargo test` に `--features a,b` を足す。足すのは worktree のコミットに存在する feature だけ
        （`cargo metadata --no-deps` で調べる）。feature 名は時期によって増減・改名されるので、存在しない
        ものを渡して cargo がエラーで止まり、テストが1件も走らなくなるのを避ける。

        "pkg/feat" はワークスペースのメンバー pkg の feature、"feat" はルートのパッケージの feature
        （ルートが仮想マニフェストなら、feat を持つメンバーすべての "pkg/feat" として足す）。
        """
        if not features:
            return command
        m = _CARGO_TEST.search(command)
        if m is None:
            return command
        meta = _cargo_metadata(worktree)
        if not meta:
            logger.warning("  cargo metadata failed; optional_features are not applied")
            return command
        available = _workspace_features(meta, worktree)
        root_pkg = available.pop("", None)
        enabled: list[str] = []
        for feat in features:
            pkg, sep, name = feat.rpartition("/")
            if sep:
                if name in available.get(pkg, set()):
                    enabled.append(feat)
            elif root_pkg is not None:
                if feat in root_pkg:
                    enabled.append(feat)
            else:
                enabled.extend(f"{p}/{feat}" for p, fs in sorted(available.items()) if feat in fs)
        enabled = list(dict.fromkeys(enabled))
        if not enabled:
            return command
        head, rest = command[:m.end()], command[m.end():]
        args_part, sep, tail = rest.partition(" -- ")
        return f"{head} --features {','.join(enabled)}{args_part}{sep}{tail}"

    def build_command(self, test_command: str) -> str | None:
        """`cargo test ...` に --no-run を付けたもの（`--` 以降のテストバイナリへの引数は落とす）。"""
        m = _CARGO_TEST.search(test_command)
        if m is None:
            return None
        head, rest = test_command[:m.end()], test_command[m.end():]
        args_part = rest.partition(" -- ")[0]
        if "--no-run" in args_part.split():
            return head + args_part
        return f"{head} --no-run{args_part}"

    def failed_build_targets(self, output: str) -> list[str]:
        """`error: could not compile `pkg` (test "name") due to ...` 等から 'pkg (test "name")' を取り出す。"""
        targets: list[str] = []
        for m in re.finditer(r"error: could not compile `([^`]+)`(?: \(([^)]*)\))?", output):
            t = f"{m.group(1)} ({m.group(2)})" if m.group(2) else m.group(1)
            if t not in targets:
                targets.append(t)
        return targets

    def uncovered_packages(self, worktree: Path, command: str, changed_files: list[str]) -> list[str]:
        """
        `cargo metadata --no-deps` でワークスペースのパッケージとディレクトリを取り、変更したファイルを含む
        パッケージ（ディレクトリの最長一致）が `cargo test` の対象に入っているかを調べる。
        """
        if not changed_files or _CARGO_TEST.search(command) is None:
            return []
        members = _workspace_member_dirs(worktree)
        if members is None:
            return []
        dirs, root = members
        tested = _tested_packages(command, dirs, root, worktree)
        uncovered: list[str] = []
        for name in _owning_packages(changed_files, dirs):
            if name not in tested and name not in uncovered:
                uncovered.append(name)
        return uncovered

    def changed_packages(self, worktree: Path, changed_files: list[str]) -> list[str]:
        """changed_files を含むワークスペースのパッケージ（ディレクトリの最長一致）。"""
        if not changed_files:
            return []
        members = _workspace_member_dirs(worktree)
        if members is None:
            return []
        return list(dict.fromkeys(_owning_packages(changed_files, members[0])))

    def parse_test_output(self, stdout: str, stderr: str) -> list[TestCaseResult]:
        """cargo test の出力からテストケース単体の結果を抽出する。

        verbose:  "test path::name ... ok"  /  "test path::name ... FAILED"
                  "test path::name - should panic ... ok"  (パニックテスト)
                  "test src/lib.rs - (line N) ... ok"  (doctest)
        example:  "Testing examples/foo.md:N ... ok 8ms 467us 700ns"
        quiet:    失敗名のみ failures: セクションに列挙される

        各ケースには、直前の "Running <path> (target/.../<bin>-<hash>)" / "Doc-tests <crate>" から求めた
        テスト対象を付ける（別の対象にある同名テストを区別するため。doc/collection-quality-fix.md 4.6節）。
        この見出しは cargo の標準エラーに出るので、Validator は標準出力と標準エラーをまとめて受け取る。

        パニック等でスレッドが異常終了した場合、verbose の "... FAILED" 行が出力されず
        テスト対象ごとの末尾の failures: サマリーにのみ名前が現れることがある。サマリーに存在するが
        verbose で捕捉できなかった失敗を補完する。
        """
        results: list[TestCaseResult] = []
        seen: set[tuple[str, str]] = set()
        lines = (stdout + "\n" + stderr).splitlines()
        target = ""

        def add(name: str, passed: bool, duration: float | None = None) -> None:
            seen.add((target, name))
            results.append(TestCaseResult(name=name, passed=passed, duration_seconds=duration, target=target))

        i = 0
        while i < len(lines):
            line = lines[i]
            i += 1
            m = re.match(r"^\s*Running (.+?) \((?:.*[/\\])?([^/\\()]+?)(?:-[0-9a-f]{8,})?(?:\.exe)?\)\s*$", line)
            if m:
                target = f"{m.group(1)} ({m.group(2)})"
                continue
            m = re.match(r"^\s*Doc-tests (\S+)\s*$", line)
            if m:
                target = f"doctests ({m.group(1)})"
                continue

            # verbose 出力: "test <name> ... ok/FAILED/ignored [(duration)]"
            m = re.match(r'^test (.+?) \.\.\. (ok|FAILED|ignored)(?:\s+\((.+?)\))?', line)
            if m:
                status, dur_str = m.group(2), m.group(3)
                if status != "ignored":
                    add(m.group(1), status == "ok", _parse_duration(dur_str) if dur_str else None)
                continue

            # example/doc-test 出力: "Testing <path> ... ok/failed/ignored [timing]"
            m = re.match(r'^Testing (\S+) \.\.\. (ok|failed|ignored)', line)
            if m:
                if m.group(2) != "ignored":
                    add(f"example::{m.group(1)}", m.group(2) == "ok")
                continue

            # quiet 失敗割込み: "name --- FAILED" (progress dots 途中に挿入される)
            m = re.match(r'^(\S+) --- FAILED$', line)
            if m:
                add(m.group(1), False)
                continue

            # failures: サマリー（名前の一覧）。"---- name stdout ----" が続くのは出力ダンプのブロックなので読み飛ばす
            if line.strip() == "failures:":
                j = i
                while j < len(lines) and not lines[j].strip():
                    j += 1
                if j < len(lines) and lines[j].strip().startswith("----"):
                    continue
                while j < len(lines):
                    name = lines[j].strip()
                    if not name or name.startswith("----") or name.startswith("test result:"):
                        break
                    if (target, name) not in seen:
                        add(name, False)
                    j += 1
                i = j
        return results


def _parse_duration(s: str) -> float | None:
    """'1.23s' や '450ms' を秒数に変換する。"""
    m = re.match(r'^([\d.]+)(ms|s)$', s)
    if not m:
        return None
    value = float(m.group(1))
    return value / 1000.0 if m.group(2) == "ms" else value


def _cargo_metadata(worktree: Path) -> dict | None:
    """`cargo metadata --no-deps`（依存を解決しないのでネットワークに出ない）。失敗したら None。"""
    try:
        r = run_command(["cargo", "metadata", "--no-deps", "--format-version", "1"], cwd=worktree, timeout=120)
        return json.loads(r.stdout) if r.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None


def _workspace_features(meta: dict, worktree: Path) -> dict[str, set[str]]:
    """
    ワークスペースのメンバーごとの feature 名の集合（パッケージ名 -> feature の集合）。
    worktree のルートにあるパッケージは、キー "" にも同じものを入れる。
    """
    member_ids = set(meta.get("workspace_members") or [])
    root = Path(worktree).resolve()
    result: dict[str, set[str]] = {}
    for pkg in meta.get("packages") or []:
        if pkg.get("id") not in member_ids:
            continue
        entry = set((pkg.get("features") or {}).keys())
        result[pkg["name"]] = entry
        try:
            if Path(pkg["manifest_path"]).resolve().parent == root:
                result[""] = entry
        except (KeyError, OSError):
            continue
    return result


def _is_workspace(worktree: Path) -> bool:
    try:
        text = (worktree / "Cargo.toml").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return re.search(r"^\s*\[workspace\]", text, re.MULTILINE) is not None


def _workspace_member_dirs(worktree: Path) -> tuple[dict[str, str], Path] | None:
    """ワークスペースのメンバーのディレクトリ（ワークスペースルートからの相対。ルートは ""）→ パッケージ名と、
    ワークスペースルート。cargo metadata が失敗したら None。"""
    meta = _cargo_metadata(worktree)
    if not meta:
        return None
    root = Path(meta.get("workspace_root") or worktree).resolve()
    member_ids = set(meta.get("workspace_members") or [])
    dirs: dict[str, str] = {}
    for pkg in meta.get("packages") or []:
        if pkg.get("id") not in member_ids:
            continue
        try:
            rel = Path(pkg["manifest_path"]).resolve().parent.relative_to(root).as_posix()
        except ValueError:
            continue
        dirs["" if rel == "." else rel] = pkg["name"]
    return dirs, root


def _owning_packages(changed_files: list[str], dirs: dict[str, str]) -> list[str]:
    """各ファイルを含むパッケージ名（ディレクトリの最長一致。どのメンバーにも入らないファイルは飛ばす）。"""
    owners: list[str] = []
    for f in changed_files:
        owner = max(
            (d for d in dirs if d == "" or f == d or f.startswith(d + "/")),
            key=len, default=None,
        )
        if owner is not None:
            owners.append(dirs[owner])
    return owners


def _tested_packages(command: str, dirs: dict[str, str], root: Path, worktree: Path) -> set[str]:
    """cargo test のパッケージ選択から、テスト対象になるパッケージ名の集合を求める。"""
    m = _CARGO_TEST.search(command)
    args_part = command[m.end():].partition(" -- ")[0] if m else ""
    try:
        tokens = shlex.split(args_part)
    except ValueError:
        tokens = args_part.split()
    if "--workspace" in tokens or "--all" in tokens:
        # --exclude（--workspace と併用したときだけ有効）で外したパッケージは対象外
        excluded: set[str] = set()
        for i, t in enumerate(tokens):
            if t == "--exclude" and i + 1 < len(tokens):
                excluded.add(tokens[i + 1])
            elif t.startswith("--exclude="):
                excluded.add(t.split("=", 1)[1])
        return set(dirs.values()) - excluded
    selected: set[str] = set()
    for i, t in enumerate(tokens):
        if t in ("-p", "--package") and i + 1 < len(tokens):
            selected.add(tokens[i + 1])
        elif t.startswith("--package="):
            selected.add(t.split("=", 1)[1])
        elif t.startswith("-p") and len(t) > 2:
            selected.add(t[2:])
    if selected:
        return selected
    # 選択なし: ルートがパッケージならそれだけ、仮想マニフェストなら全メンバー（default-members は考慮しない）
    rel = Path(worktree).resolve()
    try:
        rel_dir = rel.relative_to(root).as_posix()
    except ValueError:
        rel_dir = ""
    key = "" if rel_dir in ("", ".") else rel_dir
    if key in dirs:
        return {dirs[key]}
    return set(dirs.values())


_CFG_TEST_ATTR = re.compile(r"#\s*\[\s*cfg\s*\(\s*test\s*\)\s*\]")
# #[test] / #[tokio::test] / #[tokio::test(flavor = "multi_thread")] / #[rstest] 等は含めない（test で終わるパス）
_TEST_ATTR = re.compile(r"#\s*\[\s*(?:[A-Za-z_][\w]*\s*::\s*)*test\s*(?:\([^\]]*\))?\s*\]")
_ATTR = re.compile(r"\s*#\s*!?\s*\[")
# 名前のある関数の `fn`（関数ポインタ型 `fn(u8)` やマクロの `fn $name` は名前が続かないので一致しない）
_FN_ITEM = re.compile(r"\bfn\s+(?:r#)?([A-Za-z_][A-Za-z0-9_]*)")


def _fn_body_start(code: str, pos: int) -> int | None:
    """
    関数名の直後から、本体の開き括弧の位置を探す。丸括弧・角括弧の中（引数、`[u8; N]` 等）は読み飛ばし、
    その外で `;` が先に来れば本体の無い宣言（None）。
    """
    depth = 0
    for k in range(pos, len(code)):
        c = code[k]
        if c in "([":
            depth += 1
        elif c in ")]":
            depth -= 1
        elif depth == 0 and c == "{":
            return k
        elif depth == 0 and c == ";":
            return None
    return None


def _mask_rust(text: str) -> str:
    """文字列・文字・コメントの中身を空白に置き換える（改行は残し、長さを変えない）。"""
    out = list(text)
    n = len(text)
    i = 0

    def blank(a: int, b: int) -> None:
        for k in range(a, min(b, n)):
            if out[k] != "\n":
                out[k] = " "

    while i < n:
        c = text[i]
        if text.startswith("//", i):
            j = text.find("\n", i)
            j = n if j < 0 else j
            blank(i, j)
            i = j
        elif text.startswith("/*", i):
            depth, j = 1, i + 2
            while j < n and depth:
                if text.startswith("/*", j):
                    depth, j = depth + 1, j + 2
                elif text.startswith("*/", j):
                    depth, j = depth - 1, j + 2
                else:
                    j += 1
            blank(i, j)
            i = j
        elif (m := re.compile(r'b?r(#*)"').match(text, i)) and (i == 0 or not (text[i - 1].isalnum() or text[i - 1] == "_")):
            close = '"' + m.group(1)
            j = text.find(close, m.end())
            j = n if j < 0 else j + len(close)
            blank(i, j)
            i = j
        elif c == '"' or (c == "b" and text.startswith('b"', i) and (i == 0 or not text[i - 1].isalnum())):
            j = i + (2 if c == "b" else 1)
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            blank(i, j + 1)
            i = j + 1
        elif c == "'":
            # 文字リテラル（'x' / '\n' / '\u{..}'）とライフタイム（'a）を区別する
            if i + 1 < n and text[i + 1] == "\\":
                j = text.find("'", i + 2)
                j = n if j < 0 else j
                blank(i, j + 1)
                i = j + 1
            elif i + 2 < n and text[i + 2] == "'":
                blank(i, i + 3)
                i += 3
            else:
                i += 1
        else:
            i += 1
    return "".join(out)


def _item_end(code: str, pos: int) -> int | None:
    """属性の直後に続く項目の終わり（`{...}` の閉じ括弧、または `;`）の位置。"""
    while True:   # 続く属性を読み飛ばす
        m = _ATTR.match(code, pos)
        if not m:
            break
        close = _matching(code, m.end() - 1, "[", "]")
        if close is None:
            return None
        pos = close + 1
    brace, semi = code.find("{", pos), code.find(";", pos)
    if brace < 0 and semi < 0:
        return None
    if brace < 0 or (0 <= semi < brace):
        return semi
    return _matching(code, brace, "{", "}")


def _matching(code: str, open_pos: int, open_ch: str, close_ch: str) -> int | None:
    depth = 0
    for k in range(open_pos, len(code)):
        if code[k] == open_ch:
            depth += 1
        elif code[k] == close_ch:
            depth -= 1
            if depth == 0:
                return k
    return None


def _line_of(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def _merge_ranges(ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    merged: list[tuple[int, int]] = []
    for a, b in sorted(ranges):
        if merged and a <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return merged
