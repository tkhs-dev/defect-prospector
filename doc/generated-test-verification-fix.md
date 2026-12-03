# 生成テスト判定・検証まわりの修正設計書 — defect-prospector

作成: 2026-12-03　対象ブランチ: `implement`（`b690bce` 時点）　状態: **実装済み**（実装時の変更点と実データでの確認結果は10節）

> **注記**: 既存データは破棄して収集し直す方針になったため、本書 4.7節の旧データの再検証（`bp reverify-tests`、
> `judged_by` による旧判定の区別）は [collection-quality-fix.md](collection-quality-fix.md) 4.12節で削除する。
> `llm.accept_build_failure` も同書 4.4節で `validation.accept_build_failure` に移した（いずれも実装済み）。

収集データ（396件、2026-11-25〜30収集）の集計中に、LLM生成テストの判定と検証結果の記録に
複数の不具合が見つかった。本書はその原因と修正方針、既存データの再検証手順をまとめる。
生成テストまわりの元の設計は [test-generation.md](test-generation.md) を参照。

---

## 1. 背景：見つかった問題

### 1.1 一覧

| # | 問題 | 影響 | 重要度 |
|---|---|---|---|
| P1 | 生成テストの特定が不正確（全ファイルからの関数名抽出・部分一致・全体成否へのフォールバック） | 確認済み（confirmed）の判定根拠が不確か／本当は成功なのに失敗と判定 | 高 |
| P2 | 生成テストの結果が既存テストの検証に混入する | 同梱テストが無いのに `valid` になる | 高 |
| P3 | 生成テストのファイルが1つしか保存されない | 保存データからテストを取り出せない | 高 |
| P4 | バグ状態でのコンパイル失敗を「再現」とみなす | 動作の再現でない確認済みが混ざる | 中 |
| P5 | プロンプトの指示と実際の作業が矛盾し、シェルでの書き込みが拒否される | 試行の浪費 | 中 |
| P6 | `setup_failed` / `baseline_broken` の理由が記録されない、タイムアウトが区別されない | 原因の集計にログ調査が必要 | 低 |

### 1.2 根拠となったデータ

**確認済み161件の判定根拠**（保存データとリポジトリから推定。再実行はしていない）:

| 判定の根拠 | 件数 | valid | llm_valid |
|---|---|---|---|
| A：生成テストの名前で判定 | 40 | 18 | 22 |
| A'：生成テストの名前で判定したが、無関係な既存テストも巻き込んだ | 5 | 2 | 3 |
| B：名前が取れず、テストスイート全体の成否で判定 | 76 | 15 | 61 |
| C：保存された生成テストにテスト関数がない | 40 | 6 | 34 |

- ripgrep は確認済み107件中101件が B か C。helix・tokio は全件 A。
- C の内訳：ripgrep 25件は保存ファイルが `tests/tests.rs`（`mod` 宣言のみ）、typst 14件は `.typ` / `.txt` 形式のテスト、serde 1件はテスト関数を持たない（コンパイル失敗で判定）。

**本当は成功なのに失敗と判定された例**（ripgrep #3190, #3623）:
生成テストはバグ状態で FAIL・修正後に PASS していたのに、ログ上は「did not fail at buggy state」。
生成が「試行上限到達」になった33件のうち20件に同じ判定の試行がある。

**同梱テストが無いのに `valid`**（ripgrep #3190）: `existing_test` は null なのに、
既存テストの FAIL→PASS として生成テスト `r3178_stats_non_matching_file` が数えられている。

**理由が残っていない例**: `baseline_broken` 30件はすべてテスト実行のタイムアウト（typst 600秒・tokio/nushell 900秒）。
`setup_failed` 22件は serde の古いコミットのビルド失敗16件と、typst/helix のビルドのタイムアウト6件。
いずれもレコードには理由がなく、`dataset/logs/` から調べる必要があった。

### 1.3 根本原因

元の設計（test-generation.md 6.3節）は「生成テストケースを**名前で引き当て**、スイート全体の成否には頼らない」
ことを核心としていた。実装（`validator.py`）はそこから次の点で外れている。

1. **名前の抽出元が広すぎる**: `_new_test_files()` は変更されたファイルの**全文**を返し、
   `_extract_test_names()` はそこから `fn 名前(` をすべて拾う。既存ファイルに追記した場合、
   補助関数（`text`, `bytes`, `json_decode` など）が候補になる。
2. **名前の抽出方法が言語の一部にしか対応しない**: `rgtest!(名前, ...)` のようなマクロ定義、
   `.typ` のようなRust以外のテスト形式は拾えない。
3. **部分一致**: `_generated_test_outcome()` は `c in name` で照合するため、`text` が
   `binary::after_match1_implicit_text` に、`test` が `test_` で始まる全テストに一致する。
4. **全体成否へのフォールバック**: 候補がどのケースにも一致しないと `result.passed == want_passed`
   で判定する。バグ状態でどれか1つでもテストが落ちれば「再現」になる。
5. **既存テストからの除外も同じ候補を使う**: `_without_cases()` は同じ候補で生成テストを除くので、
   1〜3 が外れると生成テストが既存テスト側に残る（P2）。
6. **保存は最初の1ファイルだけ**: `next(iter(new_files.items()))`（P3）。

---

## 2. ゴール / 非ゴール

### ゴール
- 生成テストの成否を、**生成テストのケースそのものの結果だけ**で判定する。特定できなければ確認済みにしない。
- 既存テストの検証から、生成テストのケースを確実に除く。
- 生成テストを、保存データだけで再現できる形で保存する（変更した全ファイル）。
- 確認済みの根拠（どのケースが、どう落ちたか）をレコードに残す。
- 既存データを、LLMを呼ばずに新しい判定で再検証できるようにする。

### 非ゴール
- flaky なテストへの対策（複数回実行による安定性確認）。test-generation.md 11節の課題のまま残す（8節）。
- 古いコミットのビルド環境の再現（serde 2016〜17年分の `setup_failed`）。
- Rust以外の言語アダプタの改修（設計は言語非依存にするが、動作確認は Rust のみ）。

---

## 3. 修正方針の概要

| # | 修正 | 対応する問題 |
|---|---|---|
| F1 | 生成テストのケースを「修正後の実行で**新しく現れたケース名**」として特定し、完全一致で判定する。フォールバックは廃止 | P1, P2 |
| F2 | バグ状態の結果を「失敗」「ビルドされず」「見つからない」に分け、既定では「失敗」だけを再現とする | P4 |
| F3 | 生成テストとして、変更した全テストファイルを差分つきで保存する | P3 |
| F4 | プロンプトを実態に合わせる（既存ファイルへの追記・登録の許可、ファイル編集ツールの使用） | P5 |
| F5 | 検証結果に理由（`detail`）を残し、タイムアウトを `timeout` ステータスで区別する | P6 |
| F6 | 既存データの再検証コマンドを追加する | 全体 |

---

## 4. 詳細設計

### 4.1 F1: 新しく現れたケース名による生成テストの特定

#### 考え方
`validate_with_generated_test()` は生成前に素の修正後の状態でテストを1回流している（`baseline`、
`_baseline_broken()` の確認用）。この実行のケース名の集合を「既存ケース」とし、生成後の修正後の
実行で**新たに現れたケース名**を生成テストのケースとみなす。ソースコードの解析は不要になり、
マクロや独自のテスト形式でも、ケース単位の出力があれば特定できる。

```
baseline_names  = {tc.name for tc in baseline.test_cases}
fix_names       = {tc.name for tc in fix_result.test_cases}
generated_cases = fix_names - baseline_names        # 完全一致
```

#### 判定（`_generation_loop` の修正後の状態）
| 状況 | 扱い | LLMへのフィードバック |
|---|---|---|
| `generated_cases` が空 | 試行失敗（理由 `case_not_found`） | 「新しいテストケースが実行されなかった。テストが登録・ビルドされているか確認すること（例：`autotests = false` のプロジェクトは `tests/tests.rs` に `mod` 宣言が必要）」 |
| `generated_cases` の一部が失敗 | 試行失敗（`fix_failed`） | 現行と同じ（修正後の出力を渡す） |
| すべて成功 | バグ状態の確認へ進む | — |

#### バグ状態の判定
逆パッチ後の実行で、`generated_cases` の各ケースを**完全一致**で探す。

| 状況 | 結果の分類 |
|---|---|
| どれか1つ以上が失敗 | `failed`（再現） |
| すべて成功 | `passed`（再現せず） |
| ケースが出力に現れない（テストバイナリがビルドできなかった等） | `not_built`（4.2節） |

ケースの一部だけが失敗した場合は、失敗したケースを再現ケースとして記録する（4.3節 `reproducing_cases`）。

#### ケース単位の出力がないテスト形式
typst の `.typ` テストのように、独自のテストハーネスが合計件数しか出さない形式では、新しいケース名を
特定できない。この場合は**確認済みにしない**（`case_not_found`）。現行のような全体成否への
フォールバックは行わない。

将来の拡張として、プロジェクトYAMLに生成テストだけを実行するコマンドを書けるようにする案がある（8節）。

#### ディレクトリを読み込むマクロとインクリメンタルビルド（実装時に追加）
serde の `test_suite/tests/regression.rs` は `automod::dir!("tests/regression")` でディレクトリ内のファイルを
モジュールにする。このようなマクロはファイルの追加を cargo に依存として伝えないため、インクリメンタルビルドでは
新しいファイルが無視され、生成テストが**実行されない**（serde #2592 で確認。旧判定ではスイート全体の成否で
確認済みになっていた）。

対策として `LanguageAdapter.invalidate_build_for()` を追加し、Rust では追加したファイルの祖先ディレクトリにある
モジュールの入口（`<dir>.rs` / `<dir>/mod.rs` / `lib.rs` / `main.rs`）の更新時刻を進めてから実行する。

#### 名前の衝突
cargo の出力はテストバイナリ名を含まないため、別のバイナリに同名のテストがあると、新しいケースとして
現れない。`case_not_found` のフィードバックに「既存のテストと重複しない名前にすること」を加える。

#### 廃止するもの
- `_TEST_NAME_PATTERNS`, `_extract_test_names()`: 判定には使わなくなる。
  `GeneratedTestInfo.function_name` は `generated_cases` の先頭から取る。
- `_generated_test_outcome()` の部分一致と全体成否へのフォールバック。
- `_is_generated_case()` の部分一致（完全一致の集合演算に置き換える）。

### 4.2 F2: バグ状態で「ビルドされず」の扱い

生成テストが修正で追加されたAPIを使っていると、バグ状態ではコンパイルエラーになり、テストは実行されない。
これは動作の再現ではないため、**既定では確認済みにしない**。

- 試行失敗（理由 `not_built`）として、LLMに「修正前のコードにも存在するAPIだけを使うこと」とフィードバックする。
- serde の derive マクロのように、コンパイルの成否そのものがバグである場合もある。設定で許可できるようにする。

```yaml
llm:
  accept_build_failure: false   # true: バグ状態でのビルド失敗も再現とみなす（buggy_outcome=not_built として記録）
```

### 4.3 F3: 生成テストの保存形式

`GeneratedTestInfo` を拡張する。既存フィールドは互換のため残す。

```python
@dataclass
class GeneratedTestFile:
    path: str                 # リポジトリルートからの相対パス
    change: str               # "added" | "modified"
    content: str              # 変更後のファイル全文
    diff: str                 # 修正コミットからの差分（unified diff）。再適用に使う

@dataclass
class GeneratedTestInfo:
    file_path: str            # 主ファイル（生成ケースを含むファイル）。互換のため残す
    function_name: str | None # generated_cases の先頭
    source_code: str          # 主ファイルの全文。互換のため残す
    ...
    # 追加
    files: list[GeneratedTestFile]       # 変更したテストファイルすべて（tests/tests.rs への mod 追加なども含む）
    case_names: list[str]                # F1 で特定した生成ケース名
    reproducing_cases: list[str]         # バグ状態で失敗したケース名
    buggy_outcome: str                   # "failed" | "not_built"（accept_build_failure 時のみ）
    judged_by: str                       # "case"（F1 の判定）| "legacy"（修正前の判定。既存データ）
```

- 主ファイルは、生成ケースの名前をファイル内で見つけられたものを優先し、見つからなければ `added` のファイル、
  それもなければ最初のファイルとする。
- `bp export-tests` は `files` があればすべて書き出し、`diff` を `generated.patch` として添える。
- `schema_version` を `1.1` に上げる。`from_dict()` は `files` がない旧データを `judged_by="legacy"` として読む。

### 4.4 F1 に伴う既存テストの同時検証の修正

`_combined_existing_validation()` は、生成ケースの集合 `generated_cases` を**完全一致**で取り除いた結果で
`_is_valid()` を判定する。

- `generated_cases` が空の試行（`case_not_found`）は、既存テストの結果も信用できないとして同時判定に使わない（現行の `_separable()` と同じ扱い）。
- バグ状態でテストバイナリがビルドされなかった場合（`not_built`）は、同じバイナリの既存テストも結果が出ない。
  この試行も同時判定には使わず、最後に生成テスト抜きで既存テストを検証し直す（現行の別途検証の経路）。

これにより、生成テストの FAIL→PASS が既存テストの `valid` に数えられる問題（P2）は起きなくなる。

### 4.5 F4: プロンプトの修正（`adapters/llm/claude_code.py`）

現在のプロンプトは「新しいテストを1つ書く」「作ったファイル以外は変更しない」と指示している。
一方、ripgrep のように `autotests = false` のプロジェクトでは、新しいファイルを作ると `tests/tests.rs` への
登録が必要になり、LLMは指示に反して既存ファイルを変更している。また、既存ファイルへの追記にシェル
（heredoc）を使おうとして権限で拒否される試行が繰り返されている。

修正後の指示:
- 新しいテストは、既存のテストファイルへの追記でも、新しいファイルでもよい。
  新しいファイルを登録するための最小限の変更（`mod` 宣言など）も許可する。
- テスト以外のファイル（`test_patterns` に一致しないファイル）は変更しない。
- ファイルの作成・変更には Write / Edit ツールを使い、シェルのリダイレクトや heredoc は使わない（許可されていない）。
- テスト名は既存のテストと重複しない名前にする。
- 修正前のコードにも存在するAPIだけを使う（4.2節）。

`_new_test_files()` が `test_patterns` に一致しないファイルの変更を無視している点は変えない。
ただし、一致しないファイルが変更されていた場合はログに警告を出す。

### 4.6 F5: 検証結果の理由とタイムアウト

```python
@dataclass
class ValidationResult:
    status: str
    fix_result: TestRunResult | None = None
    buggy_result: TestRunResult | None = None
    detail: str = ""          # 追加：setup_failed / baseline_broken / timeout / error の理由（末尾2000文字）

@dataclass
class TestRunResult:
    ...
    timed_out: bool = False   # 追加
```

- 定義済みで未使用の `TIMEOUT` ステータスを使う。修正後の状態でのテスト実行がタイムアウトした場合、
  `baseline_broken` ではなく `timeout` にする。
- セットアップのタイムアウトは `setup_failed` のまま、`detail` に `setup command timed out: <cmd>` を残す。
- セットアップのタイムアウト（現在 300秒で固定）を `language.setup_timeout` で設定できるようにする（既定 300）。
- `bp stats` は `setup_failed` / `baseline_broken` / `timeout` の理由の内訳を表示する。

### 4.7 F6: 既存データの再検証（`bp reverify-tests`）

LLMを呼ばずに、保存済みの生成テストを当て直して新しい判定で検証し直す。

```
bp reverify-tests --project <project>.yaml [--bug-id <ID>]... [--limit N] [--dry-run]
```

対象と処理:
| 対象 | 処理 |
|---|---|
| `generation.status = confirmed` かつ `judged_by` が `legacy` | 保存ファイルを修正コミットに書き戻し、修正後・バグ状態で実行して F1/F2 の判定をやり直す |
| うち保存ファイルにテストケースがない（ripgrep の `tests/tests.rs` のみ等） | 書き戻しても新しいケースが現れないので、通常の判定で `case_not_found` として確認できなかった扱いになる |
| 旧データ（`schema_version` 1.0）の collect 経路で、生成が `failed` なのに `validation.status = valid` | 生成テストが保存されていないため、生成テスト抜きで既存テストの検証だけをやり直す（実装時に追加。#3190 はここに当たる） |

再検証の結果:
- 確認できた: `judged_by = "case"` にし、`case_names` / `reproducing_cases` を埋める。
- 確認できなかった: `generated_test.confirmed = false`（テストは記録として残す）、`generation.status = failed`、
  `generation.detail` は `reverify: ` で始まる理由。`validation.status` は既存テストの結果（`invalid` か `valid`）に戻る。
- 既存テストの検証もやり直す（生成テストの混入（P2）を正すため）。
- いずれも `generation.route = "reverify"`、`metadata.schema_version = "1.1"` にする。
- セットアップ失敗・ベースライン崩壊・タイムアウトで計測できなかったレコードは変更しない。

あわせて、生成が「試行上限到達」になったレコードのうち、修正前の判定で失敗したもの（`judged_by` なし）は
`bp generate-tests --retry-failed` で生成からやり直す。

---

## 5. 変更対象ファイル

| ファイル | 変更内容 |
|---|---|
| `bug_prospector/core/validator.py` | F1/F2/F4（同時検証）/F5。`_generation_loop` の判定、`_combined_existing_validation`、`_run_tests` のタイムアウト記録、`_run_setup` の理由と設定化。名前抽出関連の削除 |
| `bug_prospector/core/models/record.py` | `GeneratedTestFile` 追加、`GeneratedTestInfo` / `ValidationResult` / `TestRunResult` の拡張、`schema_version` 1.1 |
| `bug_prospector/core/test_generator.py` | `GeneratedTestInfo` の新フィールドの受け渡し、`export_generated_tests` の全ファイル出力、再検証処理 |
| `bug_prospector/adapters/llm/claude_code.py` | F4 のプロンプト修正 |
| `bug_prospector/config.py` | `llm.accept_build_failure`、`language.setup_timeout` |
| `bug_prospector/cli/main.py` | `bp reverify-tests`、`bp stats` の内訳追加 |
| `tests/` | 5.1節のテスト |
| `doc/test-generation.md`, `README.md`, `doc/data-schema.md` | 仕様の更新 |

### 5.1 追加するテスト

今回の不具合をそのまま再現するテストを先に書き、修正で通ることを確認する。

| テスト | 内容 |
|---|---|
| マクロ定義のテスト | `rgtest!(name, ...)` で追加されたケースを、新しいケース名として特定できる |
| 補助関数との衝突 | 既存ファイルに `fn text()` などがあっても、無関係な既存テストの結果で判定しない（#3190 の再現） |
| 登録ファイルの保存 | 新しいファイル＋`tests/tests.rs` の変更の両方が `files` に保存され、主ファイルはテスト本体になる |
| ケースが現れない | 新しいケースが出力に現れなければ `case_not_found` で確認済みにならない（全体成否で判定しない） |
| バグ状態でビルドされない | `not_built` は既定で確認済みにならず、`accept_build_failure: true` では確認済みになる |
| 既存テストへの混入 | 同梱テストのないレコードで、生成テストの FAIL→PASS が `valid` に数えられない |
| タイムアウト | 修正後の実行がタイムアウトすると `timeout` になり、`detail` が残る |
| 旧データの読み込み | `files` のない旧レコードを `judged_by="legacy"` として読める |

---

## 6. 段階的実装計画

1. **テストの追加**（5.1節）。現行コードで失敗することを確認する。
2. **F1・F2・4.4**（判定の修正）。ここまでで新規収集分の判定は正しくなる。
3. **F3**（保存形式）と `bp export-tests` の対応。
4. **F4**（プロンプト）。clap / ripgrep の数件で、`case_not_found` や権限の拒否が減ることを確認する。
5. **F5**（理由とタイムアウト）と `bp stats` の内訳。
6. **F6**（`bp reverify-tests`）。まず ripgrep #3190・#3623、serde #2592 で期待どおりになるか確認してから全件に流す。
7. 確認済み161件の再検証、「試行上限到達」33件の再生成、`bp stats` での集計し直し。

2 と 3 は、レコードの形式が変わるため同じリリースに含める。

---

## 7. 受け入れ基準

- ripgrep #3190: 再検証で `valid` → `invalid`（同梱テストが無いため）。その後 `bp generate-tests --retry-failed` で
  生成テストが確認済みになれば `llm_valid`。
- ripgrep #3623: 再検証で `validation.status = valid` のまま（同梱テスト `r1983_multiline_adjacent_matches` 等）。
- serde #2592: 候補名 `test` による巻き込みがなく、生成ケース単体で判定される。
- 再検証後、確認済みの全レコードが `judged_by = "case"` で、`case_names` が空でない。
- 既存テスト221件と、5.1節で追加したテストがすべて通る。

---

## 8. リスク・オープン課題

- **確認済みの件数は減る見込み**: 現在の `llm_valid` 120件のうち、生成ケース単体で判定されたのは22件だけ。
  残りは再検証で確認できるものも多いと見込むが、ripgrep の25件は生成からやり直しになり、typst の14件は
  ケース単位の出力がないため確認済みにならない。
- **typst のテスト形式**: 独自ハーネスは合計件数しか出さない。生成テストだけを実行するコマンドを
  プロジェクトYAMLで指定できるようにする（例：`language.generated_test_command: "cargo test --workspace --test tests -- {name}"`）か、
  ハーネスの出力を解析する言語アダプタの拡張が必要。本修正では「確認済みにしない」までとする。
- **flaky なテスト**: 新しい判定でも、生成テストが不安定なら誤って確認済みになり得る。
  修正後・バグ状態をそれぞれ複数回実行する案は、テスト実行時間（typst 300秒、tokio 900秒）との兼ね合いで別途検討する。
- **ケース名の衝突**: テストバイナリ名を含まない cargo の出力では、別バイナリの同名テストと区別できない（4.1節）。
- **タイムアウトの見直し**: `timeout` を区別しても、typst・tokio の計測不能はタイムアウトを延ばすかテストを絞らない限り減らない。
  プロジェクトYAMLの `test_timeout` / `test_command` の調整は本修正とは別に行う。

---

## 10. 実装結果（2026-12-03）

### 設計からの変更・追加
- **ディレクトリを読み込むマクロへの対策**（4.1節に追記）: `LanguageAdapter.invalidate_build_for()`。
- **既存テストだけの再検証**（4.7節に追記）: 生成テストを保存していない旧データの、混入した `valid` を正す。
- **バグ状態のタイムアウト**: 生成テストのケースの結果が見えないため `buggy_timeout` として確認済みにしない
  （無限ループのバグなどを再現している可能性はあるが、判定できない）。
- 再検証で確認できなかった生成テストは、レコードから外さずに `confirmed = false` で残す。

### 実データでの確認（データセットのコピーで実行。本番の `dataset.db` は変更していない）

| レコード | 旧判定 | 再検証の結果 |
|---|---|---|
| ripgrep #3605（スイート全体の成否で判定されていた） | 確認済み / `llm_valid` | 確認済み（`regression::ignore_invalid_utf8_continues` がバグ状態で FAIL）/ `llm_valid` |
| ripgrep #3622（`tests/tests.rs` のみ保存） | 確認済み / `llm_valid` | `case_not_found` で確認できず / `invalid`（再生成の対象） |
| ripgrep #3190（既存テストへの混入） | 生成 failed / `valid` | 既存テストのみ再検証で `invalid`（再生成の対象） |
| ripgrep #3623 | 生成 failed / `valid` | 既存テストのみ再検証で `valid` のまま |
| serde #2592 | 確認済み / `valid` | 修正後は新しいケースとして実行されたが、バグ状態ではコンパイルできず `not_built` で確認できず / `valid` のまま |

serde #2592 は、derive マクロの出力がコンパイルできないこと自体がバグであり、`llm.accept_build_failure: true`
が想定している場合に当たる。serde でこの種のバグを確認済みに数えるかは、プロジェクトYAMLで選ぶ。

### 残作業
- 全件の再検証（`bp reverify-tests`）と、確認できなかったものの再生成（`bp generate-tests --retry-failed`）。
- 8節のオープン課題（typst のテスト形式、flaky なテスト、ケース名の衝突、タイムアウトの見直し）。
