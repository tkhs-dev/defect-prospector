# 収集・検証の品質問題の修正設計書 — defect-prospector

作成: 2026-12-03　対象ブランチ: `implement`　状態: **実装済み**（実装時の変更点と確認結果は9節）

収集ツール全体のセルフレビューで見つかった問題（Q1〜Q12）の原因と修正方針、既存データの扱いをまとめる。
生成テストの判定まわりの修正は [generated-test-verification-fix.md](generated-test-verification-fix.md)（実装済み）を参照。
本書の数値は 2026-11-25〜30 に収集した 396 件（すべて Rust、すべて PR 起点）によるもの。

**既存データの扱い**: 修正後、既存のデータセット（`dataset/`）は破棄して収集し直す。そのため本書では既存データの移行・
再検証・後方互換は考えない。前の設計書で旧データ向けに入れた機能も削除する（4.12節）。

---

## 1. 問題の一覧

| # | 問題 | 実データでの規模 | 重要度 |
|---|---|---|---|
| Q1 | PR 起点の収集にバグかどうかの絞り込みがなく、機能追加などが混入している | serde 以外の 331 件が無判定。再現成功 149 件のうちタイトルに fix/bug を含むのは 32 件 | 致命的 |
| Q2 | ripgrep の `test_command` に `--workspace` がなく、内部クレートのテストが実行されていない | 202 件中 168 件が `crates/*` を変更 | 重大 |
| Q3 | `cargo test` が最初に失敗したテスト対象で止まり、残りが実行されない | バグ状態で途中終了 39 件（中央値 109 ケース欠落）、修正後で途中終了 16 件 | 重大 |
| Q4 | ソースファイル内のテスト（`#[cfg(test)]`）がソース扱いで、逆パッチで消える | `tests/` 以外に `#[test]` を追加した修正 51 件（うち `invalid` 17 件） | 重大 |
| Q5 | 同梱テストの判定では、バグ状態のビルド失敗が `valid` になる（生成テストと基準が違う） | 18 件（serde 10 件） | 中 |
| Q6 | テストバイナリのコンパイルが `test_timeout` の中で行われる | `baseline_broken` 30 件がすべてタイムアウト（typst・tokio・nushell） | 中 |
| Q7 | 実行環境（OS・ツールチェイン）が記録されない | 全件。macOS 固有の既存失敗が 16 件（ripgrep `binary::*`） | 中 |
| Q8 | 品質フィルタつきの配布用書き出しがない | `follow_up_fix` 不合格 68 件なども区別なく残る | 中 |
| Q9 | Issue 起点の収集の不備（rebase の差分欠落、言及だけのPRの採用、「対応しない」Issue） | 現在は全プロジェクトで無効のため 0 件 | 低（潜在） |
| Q10 | 別のテストバイナリにある同名テストを区別できない | 重複名を含む実行 32 件（判定が変わった例はなし） | 低 |
| Q11 | 逆パッチの `--whitespace=fix` がバグ状態を書き換え得る／バイナリ差分を当てられない／`print()` が残っている | バイナリを含む差分 11 件 | 低 |
| Q12 | 言語の判定が最新コミットを見ており、Python を先に判定する | メタデータのみ | 低 |

---

## 2. ゴール / 非ゴール

### ゴール
- 配布するデータセットの各レコードが「バグの修正」であり、「その修正に反応するテストがある」ことを、根拠つきで主張できるようにする。
- 検証で「測れなかった」ものを「再現しなかった（`invalid`）」と混同しない。
- 同梱テストと生成テストで、再現とみなす基準を揃える。

### 非ゴール
- 古いコミットのビルド環境の完全な再現（当時のツールチェインの自動選択）。7.2節で記録するところまでとする。
- flaky なテストへの対策（複数回実行）。→ 後から 10節で追加した。
- Rust 以外の言語アダプタの実装（インターフェースは言語非依存にする）。
- 既存データの移行・再検証、旧形式のレコードや旧い設定項目との互換。

---

## 3. 修正方針の概要

| # | 修正 | 対応 |
|---|---|---|
| F1 | PR 起点・直接コミット起点では LLM によるバグ判定を必須にし、判定の基準を明確にする | Q1 |
| F2 | Rust の `cargo test` に `--workspace` と `--no-fail-fast` を必ず付ける。変更したパッケージがテスト対象に入っているか確認する | Q2, Q3 |
| F3 | テストの事前ビルドを時間制限の外で行い、ビルド失敗とテスト失敗を分けて記録する | Q6, Q5 の前提 |
| F4 | バグ状態のビルド失敗を、同梱テストでも `buggy_build_failed` として区別し、生成テストと同じ設定で扱う | Q5 |
| F5 | ソースファイル内のテストを、差分のまとまり（hunk）単位でテストとして扱う | Q4 |
| F6 | テストケースを（テスト対象, 名前）の組で識別する | Q10 |
| F7 | 逆パッチを、保存済みの差分テキストではなくコミットから作る（バイナリ対応、空白を書き換えない） | Q11 |
| F8 | 実行環境を記録する | Q7 |
| F9 | 品質フィルタつきの書き出し `bp export-dataset` を追加する | Q8 |
| F10 | Issue 起点の収集を PR 起点と同じ厳しさにする | Q9 |
| F11 | 言語の判定は設定を正とする | Q12 |
| F12 | 旧データ向けの機能（`bp reverify-tests`、旧判定の互換処理）を削除する | 前の設計書の後片付け |

---

## 4. 詳細設計

### 4.1 F1: バグ判定の必須化と後付けの判定（Q1）

#### 原因
各プロジェクトYAMLの `search.labels`（`bug` など）は Issue 検索にしか効かない。PR 起点（`sources.pull_requests`）には
`title_keywords: null`・`labels: null`・`classify_bugs` 未設定のプロジェクトがあり、ソースを変更したマージ済みPRがすべて候補になる。
生成前の「テストで再現できるか」の判定（`llm.screening`）は、機能追加でも「動作が変わる」ので通す。

#### 修正
1. **PR 起点・直接コミット起点ではバグ判定を必須にする。** `sources.pull_requests.enabled` または `sources.commits.enabled` が
   true で `llm.classify_bugs` が false の場合、設定の読み込み時にエラーにする。明示的に外したい場合だけ
   `sources.pull_requests.require_classification: false` で無効にできる（その場合は警告を出す）。
2. **PR のラベルも使う。** `sources.pull_requests.labels` が未設定なら、プロジェクトの `search.labels` を既定値として引き継ぐ
   **案は採らない**（多くのプロジェクトでPRにはバグラベルが付かないため取りこぼしが大きい）。代わりに、PR にバグラベルが
   付いている場合はバグ判定の入力に含める（`TestGenerationTask` にラベルを追加）。
3. **バグ判定のプロンプト**（`claude_code.py`、PR 起点用）に、機能追加・ファイル種別の追加・新しいオプション・
   リファクタリング・性能改善は `feature_request` / `maintenance` とする具体例を加える。判定の観点は「修正前の動作が
   誤りだったと言えるか（仕様・ドキュメント・報告に反していたか）」とする。
4. 各プロジェクトYAMLで `llm.classify_bugs: true` にする。判定は収集時に行われ、バグではないものはテストを実行せず
   `not_bug` として記録される（既存の仕組み）。費用は Haiku で 1 件あたり約 $0.001。

#### 受け入れ基準
- 1.節の例（ripgrep の `Add yang file type`、`impl Deserialize for GlobSet`、`Add --in/--in0 options`）を収集し直したとき `not_bug` になる。
- PR 起点で収集した全レコードに `bug_classification` が付く。
- 判定結果のうち 30 件を人手で確認し、明らかな誤り（バグ修正を `not_bug` にしたもの）が 3 件以下。

### 4.2 F2: テスト対象の網羅（Q2, Q3）

#### 原因
- ripgrep の `test_command` は `cargo test`（`--workspace` なし）で、ルートのパッケージのテストしか実行しない。
- `cargo test` は、あるテスト対象が失敗すると後続のテスト対象を実行せずに終了する。バグ状態では修正に反応するテストが
  落ちるので、それより後ろのテスト対象（生成テストを含み得る）が実行されない。

#### 修正
1. **`RustAdapter.prepare_test_command(command)`** を追加し、Validator はテスト実行前にこれを通す。
   - コマンドに `cargo test` が含まれ、`--no-fail-fast` が無ければ付ける。
   - `--workspace` / `--all` / `-p` / `--package` が無く、リポジトリが Cargo のワークスペースなら `--workspace` を付ける。
   - 付ける位置は `--` より前（`cargo test --workspace --no-fail-fast -- --test-threads=1` のように）。
   - `language.normalize_test_command: false` で無効にできる（独自のテストランナーを使うプロジェクト向け）。
2. **変更したパッケージがテスト対象に入っているかの確認。** セットアップ後に `cargo metadata --no-deps --format-version 1`
   でワークスペースのパッケージとそのディレクトリを取得し、修正で変更したソースファイルを含むパッケージが、
   テストコマンドの対象（`--workspace` なら全て、`-p` なら指定分）に入っているかを調べる。入っていなければ
   `validation.detail` に `changed package not covered by test command: <pkg>` を残し、`bp stats` で件数を出す。
3. 各プロジェクトYAMLの `test_command` を、上の正規化後と同じ形に書き換える（設定を読んだ人に実際の動きが分かるように）。

#### 補足
- `--workspace` によりテスト時間は増える。ripgrep は内部クレートのテストを含めても数十秒の見込み。
- `--no-fail-fast` は**テストの失敗**で止まらなくなるだけで、**コンパイルエラー**ではテストを実行せずに終わる（4.3・4.4節で扱う）。
  cargo 1.99.1 で確認済み（1つのテスト対象がコンパイルできないと、他のテスト対象も実行されない）。

#### 受け入れ基準
- ripgrep のテスト結果に、内部クレートのテスト（`ignore`、`globset` 等のモジュール名）が現れる。
- 収集し直したデータで、バグ状態の実行が途中で終わり、修正後の実行と比べてケースが欠落するものがなくなる（旧データでは 39 件）。

### 4.3 F3: 事前ビルドとビルド失敗の区別（Q6, Q5 の前提）

#### 原因
セットアップの `cargo build` はテストバイナリを作らないため、テストバイナリのコンパイルが `cargo test` の制限時間内で
行われる。逆パッチ後のバグ状態でも再コンパイルが制限時間内で起きる。また、ビルド失敗とテスト失敗が同じ「失敗」として
扱われ、後から区別できない。

#### 修正
1. **`LanguageAdapter.build_command(test_command)`** を追加する。Rust では正規化後のテストコマンドに `--no-run` を付けたもの
   （例：`cargo test --workspace --no-fail-fast --no-run`）。
2. Validator は**各テスト実行の直前**（ベースライン・生成後の修正後・バグ状態のそれぞれ）にビルドコマンドを実行する。
   タイムアウトは `language.build_timeout`（既定 1800 秒）。`test_timeout` は純粋なテスト実行時間だけに使う。
3. ビルドの結果を `TestRunResult.build` に記録する。

```python
@dataclass
class BuildResult:
    succeeded: bool
    timed_out: bool = False
    duration_seconds: float = 0.0
    failed_targets: list[str] = field(default_factory=list)   # 例: ["serde_test_suite (test \"regression\")"]
    detail: str = ""                                          # 出力の末尾

@dataclass
class TestRunResult:
    ...
    build: BuildResult | None = None
```

- `failed_targets` は cargo の `error: could not compile \`X\` (test "Y")` 等から取る。
- 修正後の状態でビルドに失敗した場合は、新しいステータス `build_failed`（計測不能。`baseline_broken` の一種だが原因が明確なので分ける）。
  ビルドがタイムアウトした場合も `build_failed`（`detail` にタイムアウトと明記）。
- セットアップの `setup_commands` から、テストのビルドと重複する `cargo build` を外せるようにする（YAML の見直しは 4.2節 3 と同時に行う）。

#### 受け入れ基準
- typst・tokio・nushell の `timeout` / `baseline_broken` 30 件のうち、テスト実行自体が制限時間内に終わるものは `timeout` でなくなる。
- 結果の `build.duration_seconds` と `duration_seconds`（テスト実行）が別々に記録される。

### 4.4 F4: バグ状態のビルド失敗の扱いを揃える（Q5）

#### 原因
同梱テストの判定（`_is_valid`）は、バグ状態でケースが1件も取れないとスイート全体の成否で判定するため、
バグ状態のビルド失敗が `valid` になる。生成テストでは同じ状況（`not_built`）を既定で再現とみなさない。

#### 修正
1. バグ状態のビルドが失敗した場合（4.3節で区別できる）、同梱テストの検証結果を新しいステータス **`buggy_build_failed`** にする。
   `failed_targets` に、修正で追加・変更したテストのテスト対象が含まれるかを `validation.detail` に残す。
2. 生成テスト用に入れた `llm.accept_build_failure` を **`validation.accept_build_failure`** に移し、同梱テスト・生成テストの両方に効かせる
   （`llm.accept_build_failure` は削除する。読み替えは行わない）。
   - false（既定）: `buggy_build_failed` は再現とみなさない（`valid` / `llm_valid` にしない）。
   - true: `buggy_build_failed` を再現とみなし、`valid` にしたうえで `validation.buggy_outcome = "not_built"` を残す。
3. ケース単位の結果がまったく無いときの「全体成否へのフォールバック」（`_is_valid` の後半）は、テスト出力を解析できない
   言語・ハーネスのためだけに残し、Rust ではビルドの成否が分かるので使わない。

#### 受け入れ基準
- バグ状態のビルドが失敗するレコード（旧データでは 18 件、うち serde 10 件）が、既定の設定では `buggy_build_failed` になる。
- `accept_build_failure: true` にした serde では、これらと生成テストの `not_built`（#2592 等）が揃って再現扱いになる。

### 4.5 F5: ソースファイル内のテスト（Q4）

#### 原因
`split_diff()` はファイル単位でテスト／ソースを分けるため、`src/*.rs` 内の `#[cfg(test)] mod tests { ... }` の変更はソース扱いになり、
逆パッチでテストごと消える。消えたテストはバグ状態の実行に現れないので「失敗」として数えられない。

#### 修正
1. **hunk 単位の分割** `split_diff_hunks(diff, test_patterns, inline_test_ranges)` を追加する。
   - `test_patterns` に一致するファイルは従来どおりファイルごとテスト扱い。
   - それ以外のファイルは、修正後のファイル内容から**テスト範囲**（行番号の区間）を求め、修正後側の変更行がすべて
     テスト範囲に入る hunk をテスト扱い、すべて外に出る hunk をソース扱いにする。
   - 1つの hunk にテストとソースの変更が混ざる場合は、`git diff -U0` で取り直して行単位の hunk にしてから分ける。
     それでも分けられなければ（同じ行の範囲がまたがる等）、そのファイルはソース扱いのままとし、
     `validation.detail` に `inline test change could not be separated: <path>` を残す。
2. **テスト範囲の検出**は `LanguageAdapter.inline_test_ranges(path, content)`（既定は空）。Rust では
   `#[cfg(test)]` の直後の `mod 名前 {` から対応する `}` まで（文字列リテラル・コメント・文字リテラル内の波括弧を除いて数える簡易な字句解析）。
   `#[test]` 単独の関数（`mod tests` の外）も、その関数の範囲をテスト範囲にする。
3. 逆パッチは「ソース扱いの hunk」だけで作る（4.7節）。`existing_test` には「テスト扱いの hunk」も含める。
4. 生成テストの出力先は従来どおり `test_patterns` のみ（LLM にソースファイルを書き換えさせない）。

#### 受け入れ基準
- `#[cfg(test)]` 内にテストを追加した修正（旧データでは 51 件）で、そのテストがバグ状態の実行にも現れる。
- 分けられなかったファイルの件数が `bp stats` に出る。

### 4.6 F6: テストケースの識別（Q10）

#### 原因
cargo の出力の `test a::b ... ok` にはテストバイナリ名が無い。テスト対象名は `Running tests/x.rs (target/...)` として
**標準エラー**に出るが、現在は標準出力と標準エラーを別々に受け取っているため、どの行がどの対象の結果か分からない。

#### 修正
1. `_run_tests()` は標準エラーを標準出力にまとめて受け取る（`stderr=subprocess.STDOUT`）。cargo とテストバイナリは
   同じパイプに順に書くので、行の順序が保たれる。`TestRunResult.stderr` は空になり、`stdout` に全出力が入る。
2. `TestCaseResult` に `target: str = ""` を追加する。Rust アダプタは `Running <path> (...)` / `Doc-tests <crate>` の行で
   現在のテスト対象を更新し、各ケースに付ける。
3. 判定で使うケースの識別子を `(target, name)` の組にする（`_is_valid`、新しいケースの検出、生成ケース名の保存）。
   保存形式は `case_names` に `"<target>::<name>"`（target が空なら name のみ）。

#### 受け入れ基準
- serde・tokio で重複していたテスト名（32 件）が、対象ごとに別のケースとして数えられる。

### 4.7 F7: 逆パッチの作り方（Q11）

#### 原因
- 逆パッチは保存済みの `fix.diff`（`git diff` の出力。バイナリは `Binary files differ` だけ）から作るため、バイナリを戻せない。
- `git apply --whitespace=fix` は、適用する側の行末空白などを書き換える。
- `apply_reverse_patch()` に `print()` が残っており、標準出力に git の出力が出る。

#### 修正
1. 逆パッチを**コミットから作る**: `git diff --binary --full-index <buggy> <fix> -- <ソース扱いのファイル>`。
   hunk 単位で分けるファイル（4.5節）は、選んだ hunk だけを組み立てる。
   - そのため Validator の入口（`validate()` / `validate_with_generated_test()`）に `buggy_ref` を渡す。
     レコードには `repository.buggy_commit` があるので呼び出し側の変更は小さい。
   - `fix.diff`（保存用の差分テキスト）は従来どおり残し、バグ判定や統計に使う。
2. `--whitespace=fix` をやめ、`git apply --reverse` をそのまま使う。失敗時は `--3way` を試さない（バグ状態が曖昧になるため）。
3. `print()` を削除し、出力は `logger.debug` に残す。
4. 保存するパッチ（`dataset/patches/`）も新しい作り方のものにする。

#### 受け入れ基準
- バイナリを含む 11 件で、バイナリのソース側変更（あれば）が戻る。
- 逆パッチ後のバグ状態のソースファイルが、`buggy_commit` の同じファイルとバイト単位で一致する（ソース扱いのファイルについて）。

### 4.8 F8: 実行環境の記録（Q7）

#### 修正
1. `LanguageAdapter.toolchain_info(cwd) -> dict[str, str]` を追加する。Rust では worktree で `rustc -V`・`cargo -V` を実行する
   （`rust-toolchain.toml` があればその版が使われるため、worktree で実行する）。
2. 検証のたびに `reproduction.environment` を埋める。
   - `language_version`: `rustc -V` の出力
   - `os_hint`: `platform.platform()`（例：`Linux-6.8.0-x86_64-with-glibc2.39`）
   - `test_commands`: 正規化後のテストコマンド、`build_commands`: ビルドコマンド
3. `bp stats` に OS・ツールチェインの内訳を出す。`bp export-dataset`（4.9節）の各レコードにも含める。

#### 受け入れ基準
- 収集し直した全レコードで `language_version` と `os_hint` が空でない。

### 4.9 F9: 品質フィルタつきの書き出し（Q8）

```
bp export-dataset --project <project>.yaml | --tracker <URL> [--out <dir>] [--profile strict|default|lenient]
                  [--include-status valid,llm_valid] [--exclude-check follow_up_fix,revert] [--format jsonl]
```

既定（`default`）で含めるレコード:
| 条件 | 内容 |
|---|---|
| 検証 | `validation.status` が `valid` または `llm_valid`（`accept_build_failure` で再現とみなしたものは `buggy_outcome` を付けて含める） |
| バグ判定 | `bug_classification.is_bug = true`（判定の無いレコードは含めない） |
| 修正の確認 | `revert` が不合格のものを除く。`follow_up_fix` が不合格のものは含めるが `quality_flags` に記録する |

- `strict` は `follow_up_fix`・`ci` の不合格も除き、`llm_valid` を含めない。`lenient` はバグ判定の無いレコードも含める。
- 出力は `<out>/dataset.jsonl`（1行1レコード。テスト出力の全文は含めない）と、レコードごとの `<bug_id>/`（逆パッチ、
  同梱テストの差分、生成テストのファイル、`meta.json`）。除外したレコードは理由つきで `<out>/excluded.jsonl` に出す。

### 4.10 F10: Issue 起点の収集（Q9）

現在は全プロジェクトで無効だが、有効にしたときに同じ問題が出ないようにする。

1. Issue に紐付く PR の buggy/fix は、PR 起点と同じ `resolve_fix_commit()` と `resolve_pr_fix_range()` で決める（rebase の差分欠落を解消）。
2. 紐付く PR の候補は、本文・タイトルで修正を明言しているもの（`_mentions_fix`）か、GitHub がそのPRによって Issue を
   閉じたと記録しているもの（timeline の `closed` イベントの `source` / `commit_id` がPRのコミット）に限る。
   言及しただけのPRは既定で採らない（`search.accept_mentioned_prs: true` で従来の挙動）。
3. Issue の検索に `reason:completed` を加え、「対応しない」「重複」で閉じた Issue を除く。
4. PR のマージ先がデフォルトブランチでなければ除く（PR 起点と同じ）。

### 4.11 F11: 言語の判定（Q12）

`environment.language` はプロジェクト設定の `language.type` を正とする。`GitAdapter.detect_language()` は設定が無い場合だけ、
**修正コミット**のファイル一覧（`git ls-tree`）で判定する。判定順は拡張子の多数決を優先し、`pyproject.toml` などの
補助的なファイルだけでは決めない。

### 4.12 F12: 旧データ向け機能の削除

既存データを破棄して収集し直すため、前の設計書（[generated-test-verification-fix.md](generated-test-verification-fix.md)）で
旧データのために入れた次の機能を削除する。

| 削除するもの | 場所 |
|---|---|
| `bp reverify-tests` コマンド | `cli/main.py` |
| `TestGenerator.reverify()` / `reverify_record()` / `revalidate_existing()`、`needs_reverify()` / `needs_existing_revalidation()`、`ROUTE_REVERIFY`・`REVERIFY_*` | `core/test_generator.py` |
| `Validator.reverify_generated_test()`（`_run_with_baseline()` は生成で使うので残す） | `core/validator.py` |
| `GeneratedTestInfo.judged_by` と `JUDGED_BY_*`（すべて新しい判定になるため）、`bp stats` の判定方法の内訳 | `core/models/record.py`, `cli/main.py` |
| 各 `from_dict()` の旧データ向けの既定値のうち、新しく追加した項目の互換処理（`judged_by` の `legacy` 既定など） | `core/models/record.py` |
| 上記のテスト、README の `bp reverify-tests` の節 | `tests/`, `README.md` |

`schema_version` は本書の変更（`BuildResult`、`TestCaseResult.target` 等）を入れた時点で `2.0` とし、旧データとの互換は持たない。

---

## 5. 変更対象ファイル

| ファイル | 変更内容 |
|---|---|
| `bug_prospector/config.py` | 必須のバグ判定（F1）、`normalize_test_command` / `build_timeout`（F2/F3）、`validation.accept_build_failure`（F4）、Issue 起点の設定（F10） |
| `bug_prospector/adapters/language/base.py`, `rust.py` | `prepare_test_command` / `build_command` / `inline_test_ranges` / `toolchain_info`、テスト対象つきの出力解析、ビルド失敗対象の抽出 |
| `bug_prospector/core/patch.py` | hunk 単位の分割、コミットからの逆パッチ作成、`--whitespace=fix` と `print()` の削除 |
| `bug_prospector/core/validator.py` | 事前ビルド、`build_failed` / `buggy_build_failed`、(target, name) での判定、`buggy_ref` の受け取り、環境の記録 |
| `bug_prospector/core/models/record.py` | `BuildResult`、`TestCaseResult.target`、新ステータス（`build_failed` / `buggy_build_failed`）、`validation.buggy_outcome`、旧データ向け互換の削除、`schema_version` 2.0 |
| `bug_prospector/core/collector.py`, `adapters/tracker/github.py` | Issue 起点の修正（F10）、言語の判定（F11） |
| `bug_prospector/adapters/llm/claude_code.py` | バグ判定プロンプトの具体例、PR ラベルの入力 |
| `bug_prospector/core/test_generator.py` | 旧データ向け機能の削除（F12） |
| `bug_prospector/cli/main.py` | `bp export-dataset`、`bp stats` の内訳追加、`bp reverify-tests` の削除 |
| 各プロジェクトYAML | `classify_bugs: true`、`test_command` の正規化、`setup_commands` の見直し |
| `README.md`, `doc/test-generation.md`, `doc/generated-test-verification-fix.md`, `doc/data-schema.md` | 仕様の更新 |

### 5.1 追加するテスト

| 対象 | テスト |
|---|---|
| F1 | PR 起点・直接コミット起点で `classify_bugs` が無いと設定エラー／`require_classification: false` で無効化できる |
| F2 | `cargo test` に `--workspace --no-fail-fast` が `--` の前に付く／既に指定があれば重複しない／無効化できる／変更パッケージがテスト対象外なら `detail` に残る |
| F3 | ビルドとテスト実行の時間制限が別々に効く／修正後のビルド失敗が `build_failed` になる／`failed_targets` を cargo の出力から取れる |
| F4 | バグ状態のビルド失敗が既定で `buggy_build_failed`、設定で `valid`（`buggy_outcome=not_built`）／生成テストにも同じ設定が効く |
| F5 | `#[cfg(test)] mod tests` 内の追加がテスト hunk になる／混在 hunk を `-U0` で分けられる／文字列中の `}` に惑わされない／分けられない場合の記録 |
| F6 | 別対象の同名テストを別ケースとして扱う／`Doc-tests` の対象名 |
| F7 | バイナリファイルを含む差分を戻せる／行末空白を書き換えない／逆パッチ後のソースが buggy コミットと一致する |
| F8 | 環境情報がレコードに入る |
| F9 | 各プロファイルの包含・除外と、除外理由の出力 |
| F10 | 言及だけのPRを採らない／rebase の PR で全コミットの差分を取る |
| F12 | 削除した機能のテストを消し、残りのテストがすべて通る |

---

## 6. 段階的実装計画

各段階のあとでテストが通ることを確認する。

1. **F12**（旧データ向け機能の削除）。以降の変更で触るコードを先に減らす。
2. **F1**（バグ判定の必須化・プロンプトの改善）。
3. **F2・F3**（テスト対象の網羅・事前ビルド）。ripgrep・typst の数件で、内部クレートのテストが出ること、タイムアウトが減ることを確認する。
4. **F4・F7**（ビルド失敗の扱い・逆パッチの作り方）。
5. **F6**（テストケースの識別）。判定の識別子が変わるので、F5 より先に入れる。
6. **F5**（ソースファイル内のテスト）。
7. **F8**（実行環境の記録）。
8. **F9**（`bp export-dataset`）。
9. **F10・F11**（Issue 起点・言語の判定）。
10. 各プロジェクトYAMLの更新（`classify_bugs: true`、`test_command` / `setup_commands` の見直し、必要なら `validation.accept_build_failure`）。

---

## 7. 収集し直しの手順

1. 既存の `dataset/`（`dataset.db`、`patches/`、`test-logs/`、`llm-usage/`、`worktrees/`）を退避または削除する。
   クローン（`dataset/repos/`）は残してよい。
2. Ubuntu の環境を `scripts/setup-ubuntu.sh` で用意する。収集は1つの環境でまとめて行い、OS の違う結果を混ぜない
   （混ざっていないことは `os_hint` で確認できる）。
3. 各プロジェクトで、まず数件の `bp collect --limit 5` で、バグ判定・テスト対象・ビルド時間を確認してから本収集する。
4. `bp stats` で集計し、`bp export-dataset` で配布用に書き出す。

所要時間の目安: ビルドを伴うため、ripgrep で 1 件 1〜2 分、typst・tokio は 1 件 10 分以上かかり得る。
同じ Issue / PR は再実行時にスキップされるので、途中で止めても続きから再開できる。

---

## 8. リスク・オープン課題

- **バグ判定の誤り**: LLM がバグ修正を機能追加と判定すると、正しいデータを失う。4.1節の人手確認で誤り率を見積もり、
  境界的なカテゴリ（例：エラーメッセージの改善）の扱いをプロンプトで明示する。判定は `bug_classification.reason` に残るので後から見直せる。
- **`--workspace` による時間の増加**: typst・nushell は既に `--workspace` だが、ripgrep 等で増える。変更したパッケージだけを
  `-p` でテストする最適化は、ワークスペース内の依存関係（他のパッケージのテストが修正に反応する場合）を取りこぼすので採らない。
- **hunk 単位の分割の誤り**: 簡易な字句解析のため、マクロで生成されるテストモジュール等は検出できない。検出できなかった場合は
  従来どおりソース扱いになる（悪化はしない）。
- **cargo の挙動の版依存**: `--no-fail-fast` とコンパイルエラー、`Running` 行の書式は cargo の版で変わり得る。
  実行環境の記録（F8）と、出力解析のテストで検知する。
- **前回の集計との違い**: 収集し直した結果は、旧データの集計（`valid` 50 件・`llm_valid` 120 件など）とは大きく変わる見込み。
  特に F1 で、PR 起点の多くが `not_bug` になると考えられる。

---

## 9. 実装結果（2026-12-03）

### 設計からの変更・追加
- **F5（hunk 単位の分割）**:
  - 空白だけの変更行（テストモジュールの前の空行等）はテスト・ソースのどちらにも数えない。
  - テスト範囲には、テスト以外のコードと同じ行に無い行だけを入れる。同じ行にある変更はソース扱いにし、バグ状態の
    ソースを確実に戻すことを優先する。
  - 追加したテストブロックの末尾と直前の行が同じ（`}` 等）だと、git の差分はどのアルゴリズムでも境界をずらして
    ソースの変更とつなげる。`-U0` でも分けられないときは、`difflib` で行単位の差分を取り直す（テキストで末尾が改行の
    ファイルのみ）。それでも分けられなければソース扱いにして記録する。
- **F9（書き出し）**: `default` プロファイルでは、Issue 起点（バグラベル等で選んだ独立したバグ報告がある）のレコードは
  バグ判定が無くても含め、`quality_flags` に `unclassified_issue` を付ける。設計どおりにすると、Issue 起点で
  `classify_bugs` を使わないプロジェクト（clap 等）が既定で1件も書き出されないため。`strict` は判定を必須にする。
- **F2**: 変更したパッケージがテスト対象外のときの記録は `validation.detail` に残し、書き出しでは
  `quality_flags` に `changed_package_not_tested` を付ける。
- **F12**: 前の設計書の `bp reverify-tests` と旧判定の互換（`judged_by`）を削除した。

### 実データでの確認（ripgrep #3515、旧データでは `invalid`）
Validator を直接呼んで確認した（データセットは変更していない）。
- 結果は **`valid`**。`crates/ignore` のソースファイル内に追加されたテスト
  `unittests src/lib.rs (ignore)::gitignore::tests::trailing_spaces_after_escaped_space` がバグ状態で FAIL・修正後に PASS。
- 実行されたテストケースは 1,287 件（旧データでは同じ ripgrep で 256 件。内部クレートのテストが実行されていなかった）。
- ビルド 8 秒・テスト 8 秒が別々に記録され、ツールチェイン（rustc / cargo の版）・OS・実際のテストコマンドが残った。

### プロジェクトYAMLの変更
- PR 起点の5プロジェクト（ripgrep・typst・helix・tokio・nushell）に `classify_bugs: true`。
- Rust の全プロジェクトで `setup_commands` の `cargo build` を外し、`test_command` に `--workspace --no-fail-fast` を明記。

---

## 10. 追加: フレーキーなテストの除外（`validation.repeat`）

一度の実行で「fix で PASS・バグ状態で FAIL」になったテストが、タイミング・スレッドの順序・乱数等で偶然そうなった
可能性を除く。

- **繰り返す条件**: 上の候補が1件以上あるときだけ（候補が無いレコードは追加の実行をしない）。全件を毎回繰り返すと、
  1回の実行に数分かかるプロジェクト（typst・tokio）で収集時間が数倍になるため。
- **手順**（`Validator._confirm_by_repeating`）: バグ状態のまま残り `repeat - 1` 回実行 → ソース差分を順方向に当て直して
  fix 状態に戻し（生成テストの未追跡ファイルを残すため reset はしない）、残り `repeat - 1` 回実行。各回で、候補が
  バグ状態では FAIL・fix 状態では PASS であり続けたかを見る。候補がすべて揺れた時点で打ち切る。
- **判定**: 毎回同じ結果だった候補だけを再現に数える。揺れたものは `validation.flaky_tests` に残し、`detail` にも書く。
  `validation.repeats` に各状態での実行回数を残す。
- **生成テスト**: 生成テストの再現ケースと、同じ実行での既存テストの FAIL→PASS をまとめて1回の繰り返しで確かめる。
  再現ケースがすべて揺れた試行は確認済みにせず（理由 `flaky`）、非決定的な要素を除くようLLMにフィードバックする。
  一部だけ揺れた場合は、安定したケースで確認済みにし、揺れたものを `generated_test.flaky_cases` に残す。
- **既定値**: `repeat: 3`（各状態で計3回）。`1` で無効。
- **書き出し**: 揺れたテストを除いたレコードには `quality_flags` に `flaky_tests_excluded` を付け、`fixed_tests` から除く。
