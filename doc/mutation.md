# 生成テストの、修正行と変更関数に限ったミューテーション解析（`bp mutation`）

確認済みの生成テスト（buggy:FAIL / fix:PASS を機械的に確認したもの）の質を、修正行と、修正で変更した関数に
入れた変異を検出できるかで評価する。実装は `bug_prospector/core/mutation.py`、CLI は `bp mutation`
（`bug_prospector/cli/main.py`）。現状は Rust のみで、変異の生成に
[cargo-mutants](https://mutants.rs/) を使う（`cargo install --locked cargo-mutants`）。

## 1. なぜカバレッジに加えて測るか

`bp coverage`（[coverage.md](coverage.md)）の修正行カバレッジが示すのは、テストが修正箇所を
**実行したか**だけである（RIPR モデルの Reachability）。実行しても誤りを確かめていなければ欠陥は見つからない。
また、修正行カバレッジは修正の書き方に強く左右される。

- 既存のブロックを `if` で囲むと、字下げだけ変わった行がすべて修正行に数えられる（clap PR 4567 では22行中21行）
- 「このブロックに入らないこと」が正しい動作のバグでは、良いテストほど修正行を通らない

ミューテーション解析は、修正行に小さな変異を入れて、テストが**失敗するか**を見る。到達・感染・伝播・
アサーションでの観測（Reachability / Infection / Propagation / Revealability）がすべてそろったときだけ検出になるので、
アサーションの強さまで含めた評価になる。例えば clap PR 4567 の修正 `if !(A && B)` で、`&&` を `||` に変えた変異は
生成テストでも同梱テストでも検出されない（どちらも A と B が両方真の場合しか試していない）。カバレッジでは見えない弱点である。

## 2. 何を測るか

| 指標 | 意味 |
|---|---|
| ミューテーションスコア | 修正行の変異のうち、テストが検出した割合。`(caught + timeout) / (caught + missed + timeout)`。変異の範囲ごとに出す（下記） |
| `caught` | 対象のケースのどれかが失敗した（検出した） |
| `missed` | 対象のケースがすべて通った（見逃した） |
| `timeout` | テストが時間切れ（無限ループ等）。慣例どおり検出とみなす |
| `unviable` | 変異させるとビルドできない。スコアから除く |
| `error` | 対象のケースが1件も実行されなかった等。スコアから除く |
| `mutants_listed` | 修正行に掛かる変異の総数（コンパイルの確認と `max_mutants` で絞る前。単一ファイル指定で補った分を含む） |
| `changed_lines` | 修正行の数（下記の基準）。ただし**空行とコメントだけの行（`//`・`///`・`//!` で始まる行）は数えない** |
| `unmutated_file_lines` | そのうち、変異させないファイル（`examples/`・`build.rs` 等。下記）の行の数 |
| `mutated_lines` / `operator_mutated_lines` | そのうち、解析する変異（コンパイルされるファイルのもの）が掛かる行 / 演算子レベルの変異が掛かる行の数 |
| `fallback_mutants` | cargo-mutants がたどれなかったファイルから、単一ファイル指定で補った変異の数 |
| `uncompiled_mutants` | テストのビルドでコンパイルされないファイルにあるため除いた変異の数 |
| `changed_functions` / `mutated_functions` | 修正で変更した関数（[coverage.md](coverage.md) の「変更関数の定義」）の数 / そのうち解析する変異がある関数の数 |
| `function_mutants_listed` / `uncompiled_function_mutants` | 変更関数の中の、修正行に掛からない変異の数（コンパイルの確認と `max_function_mutants` で絞る前）/ そのうちコンパイルされないファイルにあり除いた数 |

`mutated_lines / changed_lines` は「修正行のうち、ミューテーション解析で測れている割合」を表す。集計（`reach`）では
これをプロジェクトで合算し、変異が0件のレコードを理由別に数える（`no_changed_line`: Rust ソースのコードの修正行が無い、
`only_unmutated_files`: 修正行が変異させないファイルにしかない、`nothing_to_mutate`: 修正行に cargo-mutants が変異を
作らない、`not_compiled`: 変異のあるファイルがすべてコンパイルされない）。これは修正行の変異についての分類で、
修正行に変異が無くても変更関数の変異があれば、そのレコードは `changed_functions` の範囲では解析される。

`changed_lines` から空行とコメント行を除くのは割合の分母のためだけで、変異の選び方は `--in-diff` と同じ基準のまま。
関数全体の置き換えの変異は関数の本体全体に掛かるので、`mutated_lines` は演算子レベルの変異が無くても高くなる
（tokio PR 7094 では 27/27 行で、演算子レベルは 0 行）。プロジェクトの比較には `operator_mutated_lines` の割合を使う。

### 解析の方法の版

`MutationInfo.method_version` に解析の方法の版（`MUTATION_METHOD_VERSION`）を記録する。今より古い版の結果は
解析済みとみなさず（`--reanalyze` なしでも解析し直す）、集計にも入れない（`outdated` として件数だけ数える）。
版 1 は最初の版、版 2 で見落としたファイルの補完・コンパイルの確認・修正行の範囲の記録を加えた。
版 3 で変更関数の、修正行以外の行の変異（`scope=function`）を加えた。

### 修正行と変更関数（scope）

変異ごとに位置（`MutantResult.scope`）を記録し、スコアを範囲ごとに出す（`MutationMetrics.subset(kind, scope)`）。

| scope | 変異 |
|---|---|
| `line` | 修正行に掛かる変異（版 2 までと同じ基準） |
| `function` | 変更関数の行に始まり、修正行に掛からない変異 |

集計の範囲は `changed_lines`（`line` の変異だけ。版 2 と比べられる）と `changed_functions`（`line` と `function` の
すべて）。修正行のスコアは、修正した条件・演算そのものの誤りを区別できるかを表し、変更関数のスコアは、修正の
周りの処理（同じ関数の中の、修正と組み合わさって結果を決める部分）まで確かめているかを表す。データ依存の
バグのように、修正行は既存のテストも実行していて入力だけが違う場合でも、変更関数の変異で差が出うる。

### 変異の範囲ごとのスコア

スコアは変異の範囲ごとに分けて出す（`MutationMetrics.subset`）。

| 範囲 | 変異 | 何が分かるか |
|---|---|---|
| `operator`（`operator_score`） | 関数全体の置き換え以外（演算子の置き換え、`!` の削除、match の腕の削除等） | 条件・演算の一部の誤りを区別できるか。**主指標** |
| `function`（`function_score`） | 関数全体の置き換え（genre が `FnValue`: 本体を `()` / `Ok(())` / `true` / `String::new()` / `Default::default()` 等にする） | 出力をどれだけ厳しく確かめているか |
| `all`（`score`） | すべて | 参考 |

分ける理由: cargo-mutants は関数のどこか1行でも修正行に掛かれば、その関数全体を置き換える変異を作る。これは
関数を呼んで出力を確かめるテストならほぼ必ず検出されるので、これだけでスコアを出すと到達の確認（カバレッジ）と
大差なくなる。clap の標本（14件）では、変異が関数全体の置き換えだけで 100% になったレコードが4件あった
（文字列リテラルだけの修正 PR 3409 等）。一方で、関数全体の置き換えが差を示すこともある: PR 6414 の生成テストは
「補完候補に `[ARG]` が含まれないこと」だけを確かめていたため、関数が空文字列を返す変異を見逃し、スナップショットを
比べる同梱テストは検出した。そのため外さずに範囲を分けて報告する。演算子レベルの変異が無いレコードでは
`operator_score` は `n/a`。

`--compare-existing` では、同じ変異を、修正に同梱されたテストのうちバグを検出したケース（[coverage.md](coverage.md)
と同じ選び方）でも調べる。集計には、範囲ごとに、レコードごとのスコアの比較（`paired_mutation_score`）と、変異ごとにどちらが
検出したか（`paired_mutants`: `generated_only` / `existing_only` / `both` / `neither`）を出す。

### 修正行と変異の選び方

- 修正行は、検証で逆パッチするのと同じソースファイル（`Validator.source_patch` のファイル。テストファイルを除く）の
  buggy → fix の差分。`mutation.ignore_whitespace`（既定 true）なら `git diff -w` で、**字下げだけの変更を除く**。
- 修正行の基準は cargo-mutants の `--in-diff` と同じ（`affected_lines`）: fix 側の、**追加した行**と、**削除した箇所の
  前後の行**（削除した行は fix 側に無いので隣の行で代表させる）。`.rs` ファイルだけを数える。
- 変異は `cargo mutants --list --json --diff --workspace --no-config --file <修正したファイル>...` が出すもの
  （修正したファイルの全変異）から選ぶ。変異で置き換える範囲（span）が修正行に1行でも掛かる変異は `scope=line`
  （`--in-diff` と同じ基準）、それ以外で、変異の開始行が変更関数の行にある変異は `scope=function`、どちらでもない変異は除く。関数全体を置き換える変異（`replace f -> T with Default::default()` 等）の
  範囲は関数の本体なので、本体のどこかが修正行に掛かれば含まれる。`.cargo/mutants.toml` はレコード間で条件を
  そろえるため読まない。
- **cargo-mutants が見落としたファイルの補完**: cargo-mutants はクレートのルートから `mod` 宣言をたどってファイルを集めるので、
  マクロの中の宣言（tokio の `cfg_rt! { pub mod runtime; }`、tokio-util の `cfg_compat! { pub mod compat; }` 等）の先の
  ファイルを見落とす（tokio では `tokio/src` の 380 ファイル中 49 しか見つからない）。修正したファイルが
  `cargo mutants --list-files` に無ければ、`cargo mutants --list --json --diff --Zmutate-file <ファイル>` で変異を作り、
  上と同じ基準で修正行と変更関数に掛かるものを選ぶ（単一ファイル指定の出力はファイル名だけなので、パスを書き直す）。
  補う対象は `src/` の下の `.rs` だけで、`examples/`・`benches/`・`tests/`・`build.rs` は補わない（テストから実行されず、
  見逃しと誤判定されるため。`detail` に記録する）。
- **コンパイルの確認**: 変異のあるファイルごとに、末尾に `compile_error!` を一時的に足してテストのビルドをし、そのエラーが
  出るかで、テストのビルドで実際にコンパイルされるファイルかを確かめる。feature や `#[cfg]` で無効なモジュールの
  ファイルは読まれないのでエラーにならず、その変異は除く（入れてもテストが必ず通り、見逃しと誤判定されるため。
  `uncompiled_mutants`）。印の無いエラーでビルドが失敗したときは判定できないので、コンパイルされるものとして扱う。
- cargo-mutants はマクロの中（`macro_rules!` の本体、`cfg_xxx! { ... }` のようなマクロ呼び出しで囲んだ関数、`format!` 等の引数）、
  文字列リテラル、`#[cfg(test)]` のコードを変異させない。そこだけの修正では変異が0件になり、スコアは `n/a`
  （このとき cargo-mutants は何も出力しないので、空の一覧として扱う。`detail` に理由を記録する）。
- 修正行の変異が `mutation.max_mutants`（既定 60）件を超えたら、バグ ID を種にした乱数でその件数を選ぶ
  （同じレコードなら毎回同じ変異。`detail` に記録）。変更関数の残りの変異は別に `mutation.max_function_mutants`
  （既定 60）件まで選ぶ（修正行の変異の選ばれ方を版 2 と同じに保つため）。どちらかで抽出したレコードでは、
  `changed_functions` のスコアは2つの層を抽出した件数のまま合算したもの（層ごとの母数で重み付けしない）。

## 3. 解析の流れ（1レコード）

1. 検証と同じ永続 worktree を fix コミットにし、`setup_commands` を実行する。
2. 生成テストのファイルを書き戻す。
3. 修正行の差分と変更関数を求め、cargo-mutants で修正したファイルの変異を列挙して選ぶ（見落としたファイルは単一ファイル指定で補う）。
4. テストコマンドの `cargo test --no-run` でビルドし、変異のあるファイルがコンパイルされるかを確かめる（1ファイルにつき
   ビルド1回）。コンパイルされないファイルの変異を除いてから `max_mutants` / `max_function_mutants` で絞る。
5. 変異前の確認: もう一度ビルドし（確認で変えたファイルを戻した状態）、生成テスト（と同梱テスト）のケースだけを実行する。
   生成テストが通らなければ `error`。同梱テストだけが通らなければ、同梱テストを比較から外して `detail` に記録し、
   生成テストの解析は続ける。このときの実行時間 × `timeout_multiplier`（最低 `min_test_timeout` 秒、最大
   `language.test_timeout`）を、変異ごとの実行の時間制限にする。
6. 変異ごとに: 変異の差分を `git apply` で当て → ビルド（失敗なら `unviable`）→ 生成テストのケースを実行 →
   同梱テストのケースを実行 → ファイルを元の内容に戻す。**ビルドは変異1つにつき1回**で、両方のケースの集合に使う。
7. worktree を fix コミットに戻す。

変異の適用・ビルド・実行に cargo-mutants の実行部分を使わないのは、cargo-mutants がビルドを変異させたパッケージ
（`--package`）に絞るため、`optional_features` の `clap_complete/unstable-dynamic` のようなワークスペースの
feature の指定と両立しないことがあるからである。検証と同じテストコマンド（`optional_features` 等を補ったもの）を
使うので、検証・カバレッジと同じ条件でテストが動く。

ケースの判定（`classify`）:
- 時間切れ → `timeout`
- 対象のケースのどれかが失敗 → `caught`
- 対象のケースがすべて通った → `missed`
- 結果の出なかったケースがあり、終了コードが 0 でない → `caught`（テストバイナリの異常終了等）
- 1件も実行されず、終了コードが 0 → `error`

結果は `BugRecord.mutation`（`MutationInfo`）に保存する。`mutation.save_report` なら、変異ごとの判定と変異の差分を
`<dataset-dir>/mutation/<project_id>/<bug_id>/mutants.json` にも保存する。

## 4. 対象の選び方

`bp coverage` と同じ（[coverage.md](coverage.md) 3節）。母集団を ID 順に並べて `random.Random(seed).sample` で
選ぶので、**同じ `--sample` / `--seed` ならカバレッジと同じ標本になり、レコードごとに両者を比べられる**。
解析済みのものは飛ばす（`--reanalyze` で解析し直す）。

```bash
bp mutation --project clap.yaml --dry-run
bp mutation --project clap.yaml --sample 10% --seed 1874538615 --compare-existing --out clap-mut.json
```

## 5. 設定

```yaml
mutation:
  cargo_mutants: "cargo mutants"   # 起動方法
  ignore_whitespace: true          # 修正行を git diff -w で求める
  max_mutants: 60                  # 1レコードの修正行の変異の上限（0 で無制限）
  max_function_mutants: 60         # 変更関数の、修正行以外の行の変異の上限（0 で無制限）
  timeout_multiplier: 5.0          # 変異ごとの実行の時間制限 = 変異前の実行時間 × これ
  min_test_timeout: 60             # その最低値（秒）
  save_report: true                # mutants.json を保存する
```

## 6. 制約・注意

- **Rust のみ**。変異の種類は cargo-mutants のもの（二項演算子・比較演算子の置き換え、`!` や `-` の削除、
  関数の戻り値の置き換え、match の腕の削除等）。
- 費用は「(変異の数 + 変異のあるファイルの数) × 増分ビルド」。clap では1変異あたり十数秒〜数十秒。
- コンパイルの確認はファイル単位。ファイルの中の `#[cfg(windows)]` の関数のように、コンパイルされるファイルの中の
  無効な部分にある変異は除けず、見逃しとして数えられる（修正行がそこに掛かる場合だけ問題になる）。
- 変異はテストに意味のない等価変異（動作が変わらない変異）を含みうる。スコアが 100% に届かなくても、
  見逃した変異（`mutants.json`）を読んで確かめること。
- 実行はケース名のフィルタで絞るので、別のテスト対象に同名のテストがあればそれも実行される（判定は対象のケースだけで行う）。
- ワークスペースのルート（`Cargo.toml`）がリポジトリのルートにあることを前提にしている（cargo-mutants が返す
  パスをそのまま `git apply` に使う）。
- 1レコードの時間の上限は無い。最悪で (`max_mutants` + `max_function_mutants`) × `build_timeout` かかる。
  変更関数まで広げたことで、1レコードの変異は版 2 の最大2倍になる。
- 実行中に止めると、変異させたファイルが worktree に残ることがあるが、次に worktree を使うときに fix コミットへ戻される。
- `bp delete` は `<dataset-dir>/mutation/*/<bug_id>/` も削除する。
