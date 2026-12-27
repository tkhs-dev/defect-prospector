# 生成テストのカバレッジ計測（`bp coverage`）

確認済みの生成テスト（buggy:FAIL / fix:PASS を機械的に確認し、`reproduction.generated_test.confirmed` のもの）の
質を評価するために、LLVM のソースベースカバレッジ（`-C instrument-coverage`）を計測する。実装は
`bug_prospector/core/coverage.py`、CLI は `bp coverage`（`bug_prospector/cli/main.py`）。現状は Rust のみ。

> 以前あった「プロジェクト全体のカバレッジ計測」（言語間比較用。f83daa6 で削除）とは目的が異なる。
> こちらは**生成テスト1本ごと**に、修正した箇所をどれだけ実行しているかを見る。

## 1. 何を測るか

buggy:FAIL / fix:PASS を満たしても、テストが修正した箇所を実際に通っているとは限らない（修正の手前の
入口で別の理由により結果が変わる、等）。そこで生成テストのケース**だけ**を計装付きで実行し、次を求める。

| 指標 | 意味 |
|---|---|
| 修正行カバレッジ（`changed_lines_covered / changed_lines`） | 修正（ソース差分）で追加・変更した行のうち、計装された行の何割を実行したか。**主指標** |
| 変更関数の行カバレッジ（`changed_function_line_ratio`） | 修正で変更した関数（下記）の行のうち、計装された行の何割を実行したか |
| 変更関数への到達（`changed_function_entry_ratio`） | 計装された変更関数のうち、1行でも実行したものの割合 |
| `changed_functions` | 変更関数ごとの `file` / `name` / `start` / `end` / `lines`（計装された行の数）/ `covered`（実行された行の数）。`lines` が 0 の関数は計測できていない（どのテストバイナリにもリンクされない等）ので割合から除く |
| `changed_lines_total` | 修正で追加・変更した行の総数（空行を除く。計装されない宣言・コメント・閉じ括弧だけの行等も含む） |
| `changed_lines_uncovered` | 実行されなかった修正行（ファイル → fix コミットでの行番号）。テストを読んで確認するとき用 |
| `changed_files_unmeasured` | 修正したソースファイルのうち計測結果に現れなかったもの（どのテストバイナリにもリンクされない等） |
| 修正ファイルの行カバレッジ（`changed_files_lines*`） | 修正したソースファイル全体の行 |
| ワークスペースの行・関数カバレッジ（`total_*`） | ワークスペースのソース全体（テストファイル・`#[cfg(test)]` 等のソースファイル内のテストを除く） |

- 修正行は、検証で逆パッチするのと同じソース差分（`split_commit_diff`。テストファイルと
  ソースファイル内のテストの hunk を除く）の、fix 側の追加行。**削除だけの変更は fix 側に行が無いので数えない**
  （削除だけの修正では計装された修正行が 0 になり、修正行カバレッジは `n/a`）。
- 行は llvm-cov が計装した（実行可能な）行だけを数える。関数は**開始行で数える**（同じ関数が、ライブラリの
  単体テスト用ビルドと統合テストにリンクされたビルドとで別シンボルとして現れ、ジェネリクスはインスタンスごとに
  現れるため）。
- 変更関数の行も llvm-cov が計装した行だけを数える。

## 変更関数の定義

修正行だけでは範囲が狭く（1行の修正では 0% か 100% にしかならない）、ワークスペース全体では広すぎる
（共通の初期化処理を通るだけで値が上がり、大きなテストほど高くなる）。その中間として、**修正で変更した関数**の
全体も評価の範囲にする（`bug_prospector/core/changed_functions.py`。カバレッジとミューテーション解析で同じ定義）。

- 関数の範囲は言語アダプタ（`LanguageAdapter.function_ranges`）が fix 側のソースから求める。Rust では本体のある
  `fn` 項目（自由関数・メソッド・入れ子の関数）の、`fn` のある行から本体の閉じ括弧の行まで（属性・doc コメントは
  含めない）。トレイトの本体の無い宣言・クロージャ・マクロで生成される関数（`fn $name`）は含めない。
  clap_builder と regex-syntax で、cargo-mutants が変異ごとに出す関数の範囲と終わりの行がすべて一致することを確かめた。
- 差分は buggy → fix の、検証で逆パッチするソースファイルに限った `git diff -w`（字下げだけの変更を除く。
  ミューテーション解析では `mutation.ignore_whitespace` に従う）。
- **変更した関数** = 意味のある行（空行・コメントだけの行以外）を追加した関数と、関数の内側で意味のある行を
  削除した関数（削除箇所の前後の行が同じ関数のもの）。行は、それを含む**最も内側の関数**のものとし、
  関数の行には内側の入れ子の関数の行を含めない。
- ソースファイル内のテスト（`#[cfg(test)]` 等）の関数は含めない。関数ごと削除した修正は fix 側に関数が無いので数えない。

- 比較用に `--compare-existing` で、修正に同梱されたテストのうちバグを検出したケース（`validation.status=valid`
  で fix:PASS / バグ状態:FAIL、揺れたものを除く）も同じ方法で計測し、`coverage.existing` に入れる。

## 2. 計測の流れ（1レコード）

1. 検証と同じ永続 worktree を fix コミットにし、`setup_commands` を実行する（`Validator.run_in_fix_worktree`）。
2. 生成テストのファイル（`generated_test.files` の全文。旧データは主ファイルだけ）を書き戻す。
3. llvm-profdata / llvm-cov を探す: `coverage.llvm_tools_dir`、空なら worktree で使われる rustc
   （`rust-toolchain.toml` があればその版）の sysroot の `lib/rustlib/<host>/bin`。無ければ
   `rustup component add llvm-tools-preview` を試す（`coverage.install_llvm_tools`）。プロファイルの形式は
   ツールチェインの LLVM の版に合わせる必要があるので、PATH 上の llvm-cov は使わない。
4. 計装ビルド: 実際のテストコマンド（`--workspace` / `--no-fail-fast` / `optional_features` を補ったもの）から
   `cargo test --no-run --message-format=json-render-diagnostics` を作り、`RUSTFLAGS` に
   `-C instrument-coverage` を足して、`CARGO_TARGET_DIR=<coverage.target_dir>` でビルドする。
   - テストコマンドに `RUSTFLAGS=--cap-lints=warn cargo test ...` のように書かれた代入は環境変数より優先されるため、
     コマンドから取り除き、その値に計装のフラグを足して環境変数で渡す。
   - 出力先を通常のビルド（`target/`）と分け、計装の有無で互いに作り直させない。
   - ビルドした実行ファイル（テスト・バイナリ）を cargo の JSON メッセージから集め、llvm-cov に渡す。
     テストから起動されたバイナリ（`CARGO_BIN_EXE_*`）も `LLVM_PROFILE_FILE` を受け継いでプロファイルを書くので、
     ripgrep のような「バイナリを起動する統合テスト」でもソースの実行が数えられる。
5. 生成テストのケースだけを実行: テストコマンドに `-- <ケース名>... --exact`（libtest のフィルタ）を足し、
   `LLVM_PROFILE_FILE=<dir>/%p-%m.profraw` で実行する。出力から、ケースが実際に実行されたかを確かめる
   （1件も実行されなければ `error`）。
6. `llvm-profdata merge -sparse` → `llvm-cov export -format=lcov` で行・関数の実行回数を得て、ワークスペースの
   ソースに絞り、1節の指標を求める。`coverage.save_lcov` なら
   `<dataset-dir>/coverage/<project_id>/<bug_id>/{generated,existing}.lcov` にも保存する（パスは worktree からの相対）。
7. worktree を fix コミットに戻す（生成テストのファイルも消える）。

結果は `BugRecord.coverage`（`CoverageInfo`）に保存する。

```
coverage:
  status: measured | error | setup_failed
  detail: 失敗の理由・注記（計装実行で生成テストが失敗した等）
  toolchain: "rustc 1.90.0 (...); cargo 1.90.0 (...)"
  measured_at, test_generated_at          # 計測した生成テストの generated_at
  method_version: 2                       # 計測の方法の版（COVERAGE_METHOD_VERSION）
  generated: CoverageMetrics              # 1節の指標 + cases / cases_run / cases_failed
  existing:  CoverageMetrics | null       # --compare-existing のとき
```

`test_generated_at` が今の `generated_test.generated_at` と違えば（生成テストを作り直した）古い計測として扱い、
次の `bp coverage` で計測し直す。`bp stats` でも件数だけ数えて集計から外す。

`method_version` が今の版（`COVERAGE_METHOD_VERSION`）より古い結果も同じく計測し直し、集計から外す（`outdated`
として件数だけ数える）。版 1 は最初の版、版 2 で変更関数のカバレッジを加えた。

## 3. 対象の選び方（全件 / ランダムサンプリング）

母集団は、フィルタ（`--tracker`、`--bug-id`、`--kind`）に合い、確認済みの生成テスト（ケース名と buggy/fix
コミットが分かるもの）を持つレコード。

- 既定は**全件**。
- `--sample N`（件数）/ `--sample P%`（割合。切り上げ）で**非復元の無作為抽出**。母集団を ID 順に並べてから
  `random.Random(seed).sample` で選ぶので、データベースの並び順に関わらず**同じ `--seed` なら同じ標本**になる。
  `--seed` を省くと乱数で決めて表示する（再現するにはその値を使う）。
- 標本のうち、今の生成テストを計測済みのものは計測し直さない（`--remeasure` で計測し直す）。エラーだったものは
  毎回やり直す。そのため、途中で止めても同じ `--sample` / `--seed` で再実行すれば続きから計測できる。
- 最後に、**標本全体**（計測済みだったものを含む）の集計を表示する。`--out <file>` で標本のレコードごとの結果と
  集計を JSON に書き出す（seed も記録される）。

集計: 修正行カバレッジ・変更関数の行カバレッジ・変更関数への到達のそれぞれの平均・中央値・合算（レコードをまたいで
合算した割合）・分布（`0%` / `1-49%` / `50-99%` / `100%` / `n/a`＝対象の計装された行・関数が無い）、ワークスペースの
行カバレッジの平均。`--compare-existing` で計測したレコードでは、同じレコードでの生成テストと同梱テストの修正行
カバレッジ・変更関数の行カバレッジの比較（`generated_higher` / `equal` / `existing_higher`）も出す。

## 4. 制約・注意

- **Rust のみ**（`language.type: rust`）。
- 実行はケース名のフィルタで絞るので、別のテスト対象に同名のテストがあればそれも実行される
  （`cases_run` は対象のケースだけを数えるが、カバレッジには混ざる）。
- 計装ビルドは通常のビルドとは別に行うので、レコードごとにビルド時間がかかる（`build_timeout` /
  `test_timeout` を使う）。`coverage.target_dir`（既定 `target/bp-coverage`）は `target/` の下にあるので、
  `validation.max_build_artifacts_gb` を超えれば通常の成果物と一緒に削除される。
- ドキュメントテスト（`RUSTDOCFLAGS`）は計装しない。生成テストはドキュメントテストにならない。
- 計装すると実行時間・挙動（タイミング）が変わることがある。計装実行で生成テストが失敗した場合も
  カバレッジは数え、`detail` と `cases_failed` に残す。
- `bp delete` は `<dataset-dir>/coverage/*/<bug_id>/` も削除する。
