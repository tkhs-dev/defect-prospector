# defect-prospector

GitHub上のバグ修正PRを収集し、再現可能なバグのデータセットを構築するツール。
Rust / Java / Python のプロジェクトを対象に、

1. バグ修正PRから buggy / fix コミットと修正差分を集め、
2. リバースパッチで「buggy状態でFAIL・fix状態でPASSするテスト」があるかを検証し、
3. 同じ流れの中でLLMに再現テストを合成させ、既存テストと同じテスト実行で検証する

ことで、テストで再現が確認されたバグ（`valid` / `llm_valid`）を蓄積する。

設計時点のドキュメントは `doc/` にあるが、実装とはズレている部分が多い
（`doc/cli-spec.md` の「11. 実装済みの拡張コマンド」参照）。**本READMEが
現在の実装の実態に即した一次情報**。

## セットアップ

### Ubuntu で一括導入する

`scripts/setup-ubuntu.sh` が、必要なソフトウェアをまとめて導入する（Ubuntu 24.04 で動作確認済み。何度実行しても安全）。
一般ユーザーで実行する（apt だけ `sudo` を使う）。

```bash
./scripts/setup-ubuntu.sh            # 標準
./scripts/setup-ubuntu.sh --nightly  # dependency_pinning を使うなら Rust nightly も入れる
```

| 導入するもの | 用途 |
|---|---|
| apt: `build-essential` `pkg-config` `cmake` `clang` `nasm` `libssl-dev` ほか | 対象プロジェクトのビルド（C依存のcrate、helixのtree-sitter文法、alacrittyのフォント/X11ライブラリ等） |
| Rust stable（rustup） | テスト検証の `cargo build` / `cargo test` |
| uv | Python と `bp` の依存管理（`uv sync --extra dev` まで実行する） |
| Claude Code CLI（2.1.290 以降を確認） | LLMによるバグ判定・テスト生成 |
| `.env`（無ければ作成） | `GITHUB_TOKEN` の置き場所 |

`--skip-apt`（sudo が使えない環境）、`--skip-claude`（LLM機能を使わない）、`--skip-pydeps` で一部を省ける。
終了後は新しいシェルを開き、`.env` に `GITHUB_TOKEN` を書き、Claude Code にログインする
（画面のないサーバーでは、ブラウザのある環境で `claude setup-token` を実行して得たトークンを
`CLAUDE_CODE_OAUTH_TOKEN` に設定するか、`ANTHROPIC_API_KEY` を設定する）。

### 手動で導入する

```bash
uv sync --extra dev
```

`.env` に GitHub Personal Access Token を置くと自動で読み込まれる（`bug_prospector/cli/main.py` が起動時に `load_dotenv()` を呼ぶ）。

```
GITHUB_TOKEN=ghp_xxxxxxxxxxxx
```

言語ごとに、実際にテスト検証を行うためのツールチェインが別途必要:

| 言語 | 必要なツール |
|---|---|
| Rust | `cargo` |
| Java | JDK、Maven または Gradle（プロジェクトにより異なる。`gradlew` があればラッパー経由で実行） |
| Python | `pip`（各プロジェクトの `setup_commands` で `pytest` 等をインストール） |

LLMによる再現テスト生成（`llm.enabled: true`）を使う場合は、[Claude Code CLI](https://docs.claude.com/claude-code)（`claude`）も必要。
アダプタが `--restricted` / `--permission-prompts` を使うため **2.1.290 以降** が必要（それより古いと
`unknown option '--permission-prompts'` で生成が毎回失敗する）。

## クイックスタート

```bash
# 1件も保存せずに、検索条件やラベルが正しいか確認する
bp collect --project clap.yaml --limit 3 --dry-run

# 実際に収集する（GitHub検索 → PR特定 → diff取得 → テスト生成・検証 → 保存）
bp collect --project clap.yaml --limit 20

# llm.generate_on_collect: false のとき、収集済みのバグに後から再現テストを生成する
bp generate-tests --project clap.yaml --limit 5

# 収集済みデータセットの統計を見る
bp stats
```

`--dataset-dir`（デフォルト `./dataset`）でデータの保存先を切り替えられる。実験用に
本番データと分けたいときは `bp --dataset-dir ./dataset-experiment collect ...` のように
サブコマンドの前に置く。

## やっていること（収集パイプライン）

`bp collect --project <project>.yaml` を実行すると、対象リポジトリの各Issueについて
次の処理を行う（`bug_prospector/core/collector.py` の `Collector._build_record`）。

1. **Issue検索**: `search.labels` 等の条件でGitHub Issue検索APIを叩く（完了として閉じた
   `is:closed reason:completed` の Issue。「対応しない」「重複」で閉じたものは除く）。
2. **PR特定**: Issueのタイムラインから、"Fixes #N" 等で修正を明言しているか、そのマージで Issue を閉じた
   マージ済みPRを取得する（言及しただけのPRは `search.accept_mentioned_prs: true` のときだけ採る）。
   マージ先がデフォルトブランチでないPRは除く。**fixコミット**はPRのマージコミット、**buggyコミット**は
   マージ方式（マージコミット / squash / rebase）に応じて決める（rebase ならPRの全コミットの手前）。
3. **diff取得**: buggy→fix の unified diff、変更ファイル一覧、追加/削除行数を取得。
   - `llm.classify_bugs: true` のときは、ここでLLMに「バグ報告とその修正か」を判定させ、
     そうでなければテスト検証をせず `not_bug` として保存する。ラベルでバグを管理していない
     プロジェクト（serde等）で `search.labels: []` と組み合わせて使う（[doc/bug-classification.md](doc/bug-classification.md)）。
4. **テスト検証**（`validation.enabled: true` のとき）:
   `reverse_patch_source` 戦略 — fixコミットのワークツリーでソースだけを逆パッチ適用し
   （**テストはfix版のまま残す**）、
   - 逆パッチはコミットから `git diff --binary` で作る（バイナリも戻し、空白は書き換えない）。テストファイル
     （`test_patterns`）に加えて、ソースファイル内のテスト（Rust の `#[cfg(test)]` / `#[test]`）の変更も
     hunk 単位でテストとして残す（[doc/collection-quality-fix.md](doc/collection-quality-fix.md) 4.5・4.7節）
   - テストの実行前に、テストだけをビルドする（Rust: `cargo test --no-run`。`build_timeout` で時間を別に数える）。
     ビルドに失敗したら、fix状態なら `build_failed`、バグ状態なら `buggy_build_failed`（既定では再現とみなさない）
   - Rust の `cargo test` には `--workspace` と `--no-fail-fast` を補う（ワークスペースの全クレートのテストを、
     途中で止めずに実行する）
   - **フレーキーなテストの除外**: fix で PASS・バグ状態で FAIL のテストが見つかったら、バグ状態・fix 状態を
     それぞれ合計 `validation.repeat` 回（既定 3）まで実行し、毎回同じ結果だったテストだけを再現に数える。
     結果が揺れたテストは `validation.flaky_tests` に残して判定から外す（生成テストも同じ。揺れた生成テストは
     確認済みにせず、非決定的な要素を除くようLLMにフィードバックする）。候補が無ければ繰り返さないので、
     増える実行は再現できそうなレコードの分だけ
   - fix状態でテスト実行 → 基本PASSのはず
   - 逆パッチ後（＝バグ状態）でテスト実行 → 差分が有効なら FAIL するはず
   - buggyでFAILしていたテストがfixでPASSに変わっていれば `valid`（＝そのテストが
     このバグを実際に検出する回帰テストとして機能している）、そうでなければ
     `invalid`（テストが差分に反応しない＝バグの再現・検証ができていない）。
   - `llm.enabled: true`（かつ既定の `llm.generate_on_collect: true`）なら、同じ worktree で
     LLMに再現テストを書かせ、上の fix/buggy のテスト実行を**既存テストと生成テストで共有**する。
     生成テストが buggy:FAIL / fix:PASS なら `reproduction.generated_test` に保存し `llm_valid`
     （既存テストで `valid` ならそのまま）。生成に失敗したら既存テストの検証結果だけを残し、
     `reproduction.generation.status` に `failed` / `error` / `not_testable` を記録する（後述）。
5. 上記すべてを `BugRecord` としてSQLite（`<dataset-dir>/dataset.db`）に保存する。
   実行環境（ツールチェインの版・OS・実際のテストコマンド）を `reproduction.environment` に記録する。
   同じIssueは再実行時にスキップされる（べき等）。

**注意**: 4は実際にビルド・テストスイートを実行するため、収集は低速かつ環境依存
（ツールチェインの有無、JDKバージョン、ネットワーク等）で失敗し得る。
`validation.enabled: false` にすると、テスト実行なしで Issue・PR・diff だけを
高速に収集できる（検証は `skipped` になり、テスト生成も行わない）。

修正に同梱されていたテストは、生成テストとは別に `reproduction.existing_test`（無ければ `null`）に保持される。
`llm.generate_on_collect: false` にすると、`bp collect` は既存テストの検証だけを行い、テスト生成は
後から `bp generate-tests` で行う（この場合、既存テストと生成テストの検証は別々のテスト実行になる）。

## プロジェクト設定ファイル（YAML）

`bp collect --project <file>.yaml` で読み込む。フィールドは `bug_prospector/config.py`
の `ProjectConfig` に対応する。リポジトリ直下の `clap.yaml` 等が実例。

```yaml
project_id: "clap-rs-clap"        # データ保存パスの一部として使われる識別子

repo:
  url: https://github.com/clap-rs/clap
  vcs_type: git

tracker:
  type: github
  url: https://github.com/clap-rs/clap
  auth:
    token: ${GITHUB_TOKEN}         # ${VAR} で環境変数を参照できる

search:
  labels: [C-bug]                 # プロジェクトごとにバグラベルの表記が違うので要確認。複数ならいずれか（OR）。[] なら絞らない
  state: closed
  limit: 500                      # GitHub検索で取得する最大件数
  since: "2011-01-01"
  require_pr: true                # true: マージ済みPRが紐付かないIssueはスキップ
  accept_mentioned_prs: false     # true: Issue に言及しただけのPRも修正として採る

language:
  type: rust                      # rust | java | python（言語アダプタ名）
  test_patterns:                  # テストファイル判定パターン（リバースパッチのソース/テスト分割用）
    - "tests/**"
  setup_commands: []              # テスト実行前に一度だけ実行する追加の環境構築コマンド（Rust はテストのビルドを別に行うので通常不要）
  test_command: "RUSTFLAGS=--cap-lints=warn cargo test --workspace --no-fail-fast"  # テスト実行コマンド
  normalize_test_command: true    # true: Rust の cargo test に --workspace / --no-fail-fast が無ければ補う
  optional_features: []           # テストで追加で有効にする feature（Rust。"pkg/feat" でメンバー指定）。そのコミットに存在するものだけ足す
  test_timeout: 120               # テスト実行タイムアウト（秒。ビルドは含まない）。超えると validation.status=timeout
  build_timeout: 1800             # テストのビルド（cargo test --no-run）のタイムアウト（秒）
  setup_timeout: 300              # setup_commands 1コマンドあたりのタイムアウト（秒）

validation:
  enabled: true                   # false にするとテスト実行なし（diff解析のみ）
  strategy: reverse_patch_source  # reverse_patch_source | reverse_patch_all
  save_test_output: true          # true で dataset/test-logs/{project_id}/ にログ保存
  show_failed_tests: true         # true で失敗テスト名をログ出力
  dependency_pinning:             # 依存を「そのコミットの時代」のバージョンに寄せる
    enabled: false                # 既定で無効
    commands: []                  # 空なら言語アダプタの既定（Rust: cargo -Z direct-minimal-versions update）
  accept_build_failure: false     # true: バグ状態でテストがビルドできない場合も再現とみなす（derive マクロのバグ等。同梱テスト・生成テスト共通）
  repeat: 3                       # フレーキーなテストを除くための実行回数（fix:PASS / バグ状態:FAIL が見つかったときだけ繰り返す。1 で無効）
  max_baseline_failure_ratio: 0.1 # 生成前の fix 状態の実行で既存テストのケースがこの割合を超えて落ちたら、環境が壊れているとみなし LLM を呼ばない（generation.status=error）。1.0 で無効
  max_build_artifacts_gb: 30      # 使い回す worktree のビルド成果物（Rust: target/）がこれを超えたら、コミット切り替え時に削除する。0 で無効
  min_free_disk_gb: 10            # 空きがこれを下回ったら、レコードを処理する前に実行全体を止める。0 で無効

llm:
  enabled: false                  # true でLLMによる再現テスト生成を行う
  generate_on_collect: true       # true: bp collect の中で生成し既存テストと同時に検証 / false: 後から bp generate-tests で生成
  provider: claude_code           # 現状はclaude_codeのみ（claude -p をサブプロセス起動）
  max_attempts: 3                 # 1レコードあたりの生成・検証リトライ上限
  max_context_chars: 20000        # プロンプトに埋め込むIssue本文/diffの文字数上限
  screening: false                # true で生成前にLLMへ「テストで再現可能か」を尋ね、不可能なものを除外する
  review_tests: false             # true で確認できた生成テストをLLMにレビューさせ、不自然なものは指摘をフィードバックして作り直させる
  classify_bugs: false            # true で bp collect 時にLLMへ「バグ報告とその修正か」を尋ね、違えば not_bug として記録
                                  # （PR起点・直接コミットを有効にするなら必須。無いと設定エラー）
  claude_code:
    command: "claude"             # PATH上のclaudeコマンド名、またはフルパス
    model: ""                     # classify_model/generate_modelが空のときのフォールバック。空ならclaudeの既定
    classify_model: ""            # バグ判定（llm.classify_bugs）に使うモデル。空ならmodelを使う
    generate_model: ""            # テスト生成・生成可否判定（llm.screening）に使うモデル。空ならmodelを使う
    review_model: ""              # 生成テストのレビュー（llm.review_tests）に使うモデル。空ならgenerate_modelを使う
    allowed_tools: "Read,Grep,Glob,Write,Edit"
    timeout: 600
    rust_bottom_up: true          # Rust向けのボトムアップ構築ガイダンスをプロンプトに付けるか
    prompt_style: single          # single: 再現テストを1つ書かせる / contrast: 修正した条件の反対側・境界を確かめる対照ケースも書かせる

coverage:                         # 生成テストの LLVM カバレッジ計測（bp coverage、doc/coverage.md。Rust のみ）
  llvm_tools_dir: ""              # llvm-profdata / llvm-cov の場所。空ならツールチェインの sysroot から探す
  install_llvm_tools: true        # 無ければ rustup component add llvm-tools-preview を試す
  target_dir: target/bp-coverage  # 計装ビルドの出力先（worktree からの相対。通常のビルドと分ける）
  save_lcov: true                 # <dataset-dir>/coverage/<project_id>/<bug_id>/*.lcov にも保存する

mutation:                         # 生成テストの修正行・変更関数のミューテーション解析（bp mutation、doc/mutation.md。Rust のみ）
  cargo_mutants: "cargo mutants"  # 変異の生成に使う cargo-mutants（cargo install --locked cargo-mutants）
  ignore_whitespace: true         # 修正行を git diff -w で求める（字下げだけの変更を除く）
  max_mutants: 60                 # 1レコードの修正行の変異の上限（0 で無制限。超えたらバグ ID を種に選ぶ）
  max_function_mutants: 60        # 変更関数の、修正行以外の行の変異の上限（0 で無制限）
  timeout_multiplier: 5.0         # 変異ごとの実行の時間制限 = 変異前の実行時間 × これ（最低 min_test_timeout 秒）
  min_test_timeout: 60
  save_report: true               # <dataset-dir>/mutation/<project_id>/<bug_id>/mutants.json にも保存する

fix_checks:                       # 修正の機械的な確認。off / record / exclude（doc/fix-checks.md）
  revert: record                  # 後でリバートされていないか
  follow_up_fix: record           # 追加した行が30日以内に書き換えられていないか（修正の修正の疑い）
  release: record                 # 修正を含むタグがあるか
  ci: record                      # CIが失敗していないか

sources:                          # 収集元のオンオフ（doc/pr-collection.md）
  issues: {enabled: true}
  pull_requests: {enabled: false} # Issueに紐付かないマージ済みPR（llm.classify_bugs: true が必要）
  commits: {enabled: false}       # PRを経由しない直接コミット（llm.classify_bugs: true が必要）
  # 各収集元に fix_checks: を書くと、上の既定値をキー単位で上書きできる
  # PR起点・直接コミットでバグ判定を外すには require_classification: false（機能追加等が混入する）
```

`--project` を使わない簡易実行もできる（`bp collect --tracker-url <url> --token <token>`）。
この場合 `validation`/`llm` は無効のまま、最小限の設定で収集する。

## CLIコマンド

### `bp collect`

```
bp collect --project clap.yaml [--limit 10] [--since 2020-01-01] [--labels bug,regression]
           [--source issues|pull_requests|commits]... [--dry-run]
```

- `--project/-p`: プロジェクトYAML（推奨）。CLIオプションはYAMLの値を上書きする。
- `--source`: 指定した収集元だけから収集する（YAMLの `sources.*.enabled` を上書き。複数指定可）。
  収集元は Issue起点 → PR起点 → 直接コミットの順に実行し、前の収集元で取り込んだ修正は後で重複しない。
  出自はレコードの `source.kind`（issue / pull_request / commit）に記録され、`bp stats` で区別して集計される。
  独立したバグ報告を持たない pull_request / commit は修正の正しさの根拠が弱い点に注意（[doc/fix-checks.md](doc/fix-checks.md)）。
- `--limit`: 収集元ごとに、走査する候補（Issue / PR / コミット）の数の上限。
- `--dry-run`: GitHub検索・PR特定までは実行するが、クローン/ビルド/テスト/LLM呼び出し/保存は一切行わない。
  ラベル名や検索条件が正しいかを安全に確認できる。
- 終了時に `validation status` と `test generation`（`generation.status` の内訳）、LLMの呼び出し回数・コストを表示する。

### `bp stats`

```
bp stats [--tracker <URLの前方一致>] [--json]
```

収集済みデータセット全体の統計を表示する: 言語・トラッカー別件数、fixのサイズ
（追加/削除行数、変更ファイル数）、Issueのクローズまでの日数、検証ステータスの内訳、
テスト生成の結果（`generation.status`）と確認済み生成テストのバグ状態での結果（失敗 / ビルドされず）、
検証ステータスごとのテスト生成の結果と成功率、LLM の費用（`<dataset-dir>/llm-usage/*.jsonl`）のレコードの
生成結果ごと・呼び出しの種類ごとの内訳、
計測できなかった理由（`setup_failed` / `build_failed` / `buggy_build_failed` / `baseline_broken` / `timeout` 等の
`validation.detail`）、
テストケース単位のFAIL→PASS集計。

### `bp delete`

```
bp delete --tracker <URLの前方一致> [--status <validationステータス>] [--bug-id <ID>]... [--dry-run] [--yes]
```

収集済みレコードを削除し、再収集できる状態に戻す。バグ修正後に古いデータを
やり直したい場合等に使う。事故防止のため `--tracker`/`--status`/`--bug-id` の
いずれか最低1つの絞り込みが必須（無指定でデータセット全体を消すことはできない）。
削除時は対象レコードの一覧を表示し、`--yes`が無ければ確認を求める。
`dataset/patches/`・`dataset/test-logs/`配下の対応するパッチ・ログファイルも
あわせて削除する。

```bash
# 何が消えるかだけ確認
bp delete --tracker https://github.com/BurntSushi/ripgrep --status error --dry-run

# 実際に削除して bp collect で再収集できる状態に戻す
bp delete --tracker https://github.com/BurntSushi/ripgrep --status error --yes
```

### `bp generate-tests`

収集済みのレコードに後から再現テストを生成する（`llm.generate_on_collect: false` で収集した場合や、
失敗したものの再挑戦用）。既存テストの検証は `bp collect` 時の結果をそのまま残し、生成テストだけを
別のテスト実行で検証する。

バグ修正と判定された全レコード（同梱テストの有無を問わない）に対し、LLM（既定では `claude -p`、[Claude Code
CLI](https://docs.claude.com/claude-code) の非対話モード）で再現テストを合成し、
fixコミットでPASS・buggyコミット（ソース差分のみ逆パッチ）でFAILすることを機械的に確認した
うえで `reproduction.generated_test` に保存し、`validation.status` を `llm_valid` にする
（同梱テストで既に `valid` のレコードは `valid` のまま）。設計・実装の詳細は
[doc/test-generation.md](doc/test-generation.md) を参照。

```
bp generate-tests --project <project>.yaml [--tracker <URLの前方一致>] [--status <validationステータス>]
                   [--bug-id <ID>]... [--kind <出自>]... [--limit N] [--max-attempts N] [--screen-only] [--rescreen]
                   [--retry-failed] [--include-buggy-build-failed] [--prompt-style single|contrast]
                   [--regenerate] [--dry-run]
```

- プロジェクトYAMLに `llm.enabled: true` が必要（既定は無効）。
- 対象は「buggy/fixコミットが両方解決済み」「validationが `not_bug` / `fix_rejected` でない
  （＝バグ修正と判定されている）」「生成テストが既にconfirmed済みでない」「生成可否の事前判定で
  除外されていない」「前回の生成が `failed`（試行上限到達）でない」をすべて満たすレコード。
  同梱テストの有無は問わない。`failed` のものは `--retry-failed` を付けたときだけ再挑戦する
  （判定失敗・セットアップ失敗等の `error` は毎回再挑戦する）。
- `--regenerate` を付けると、今の `prompt_style`（`--prompt-style` で上書きできる）とは別の形式で生成した
  レコード（確認済みのものと `failed` のもの）を、今の形式で生成し直す。確認済みのレコードは成功したら
  テストを置き換えてカバレッジ・ミューテーション解析の結果を捨て、失敗したら元のテストを残す。
- `validation.status=buggy_build_failed` のレコードは既定で対象にしない（`--include-buggy-build-failed` で対象にする）。
  修正に同梱されたテストがバグ状態でコンパイルできず、同じビルドに入る生成テストも実行されないため。
- 修正で変更したパッケージがすべてテストコマンドの対象外（`--exclude` で外した、`-p` で選んでいない等）の
  レコードは対象にしない。そこに再現テストを置いても実行されないため（`validation.detail` に
  `no changed package is covered by test command` と記録される）。
- 生成前の fix 状態の実行（ベースライン）で既存テストの大半が落ちる場合（`validation.max_baseline_failure_ratio`）は、
  環境が壊れているとみなして LLM を呼ばずに `error` とする（既存テストの検証は行う）。
- ディスクの空きが `validation.min_free_disk_gb` を下回った、またはビルド・テストがディスク不足で失敗した場合は、
  処理中のレコードを保存せずに実行全体を止める（終了コード 1）。空きを作ってから再実行する。
- テスト・ビルド・セットアップ・`claude -p` がタイムアウトしたときは、それが起動したプロセス（cargo やテストバイナリ）も
  プロセスグループごと止める。
- `llm.screening: true` のときは、生成の前にLLMへ「このバグはテストで再現可能か」を尋ねる
  （Issue本文とソース差分のみで判定し、ツールは使わせない）。プログラム起因でない
  （ドキュメント・CI・依存更新等）、環境依存でテストでは安定して再現できない、などの理由で
  「不可能」と答えたレコードは生成せず、判定結果を `BugRecord.reproduction.testability` に保存して
  以降も対象外とする。`--screen-only` で判定だけを先に実行でき、`--rescreen` で再判定できる。
  判定結果の内訳は `bp stats` に表示される（詳細は [doc/test-generation.md](doc/test-generation.md) 3.1節）。
- `--dry-run` で候補一覧のみ表示し、LLM呼び出しは行わない。
- `--kind issue|pull_request|commit`（複数指定可）で出自を絞って生成できる。独立したバグ報告の無い
  pull_request / commit では、生成テストが修正後の挙動を写しただけになり得るため、`llm_valid` の根拠が弱い。
- Rust（`language.type: rust`）のレコードでは、[RUG論文](doc/rug-paper-summary.md)の
  「型依存をノード単位に分解し、コンパイラ検証しながらボトムアップに積み上げる」という
  アイデアをプロンプトに取り込み、`cargo check` による自己検証を促す（詳細は
  [doc/test-generation.md](doc/test-generation.md) 6.1.2節、検討の経緯は
  [doc/rug-integration-note.md](doc/rug-integration-note.md)）。Python/Javaは対象外で挙動は変わらない。
- 生成を試みた結果は経路（collect / generate-tests）に関わらず `reproduction.generation` に記録される:
  `status`（`confirmed` / `failed` / `error` / `not_testable`）、`attempts`、`detail`（失敗時の最後の
  フィードバック）、`route`（`collect` / `generate-tests`）、`attempted_at`。
- **生成テストの判定**: 生成前に素の fix 状態で流した実行には無く、生成後の fix 状態の実行に**新しく現れた
  テストケース**を生成テストとみなし、そのケースの結果だけで判定する（名前は完全一致。スイート全体の成否では
  判定しない）。新しいケースが現れなければ確認済みにしない。バグ状態で生成テストのケースが1つ以上 FAIL すれば
  確認済み。バグ状態でビルドされず実行されなかった場合（修正で追加されたAPIを使った等）は、既定では再現と
  みなさない（`validation.accept_build_failure`）。詳細は [doc/generated-test-verification-fix.md](doc/generated-test-verification-fix.md)。
- 生成テストは `BugRecord.reproduction.generated_test` に保存される。作成・変更したテストファイルすべて
  （`files`。内容と fix コミットからの差分）、生成ケース名（`case_names`）、バグ状態で失敗したケース名
  （`reproducing_cases`）を持つ。ファイルとして確認したい場合は `bp export-tests` で書き出す。
- `claude -p` 1回ごとのトークン使用量・コスト・ターン数は
  `<dataset-dir>/llm-usage/<project_id>.jsonl` に追記され、実行終了時にレコード単位の集計表が表示される。

```bash
# 候補件数と対象レコードのみ確認（LLM呼び出しなし）
bp generate-tests --project clap.yaml --dry-run

# 生成可否の判定だけを先に行う（llm.screening: true が必要。テスト生成はしない）
bp generate-tests --project clap.yaml --screen-only

# 実際に生成・検証する（クローン済みリポジトリ・cargo等のツールチェインが必要）
bp generate-tests --project clap.yaml --limit 5
```

### `bp export-tests`

```
bp export-tests [--tracker <URLの前方一致>] [--bug-id <ID>]... [--out-dir <dir>]
```

`bp generate-tests` が `dataset.db` に保存した再現テストをファイルとして書き出す。
出力先（デフォルト `<dataset-dir>/generated-tests`）の下に、レコードごとに
`<bug_id>/<生成時のテストファイルパス>`（作成・変更したテストファイルすべて）、fix コミットに `git apply` で
当てられる `<bug_id>/generated.patch`、Issue URL・buggy/fixコミット・モデル・試行回数・生成ケース名等を
記録した `<bug_id>/meta.json` を作る。既存ファイルは上書きする。

```bash
bp export-tests --tracker https://github.com/clap-rs/clap
```

### `bp coverage`

```
bp coverage --project <project>.yaml [--tracker <URLの前方一致>] [--bug-id <ID>]... [--kind <出自>]...
            [--sample N|P%] [--seed S] [--compare-existing] [--remeasure] [--out <file>.json] [--dry-run]
```

確認済みの生成テストの質を評価するため、LLVM のソースベースカバレッジ（`-C instrument-coverage`）を計測する
（Rust のみ。詳細は [doc/coverage.md](doc/coverage.md)）。fix コミットに生成テストを戻し、生成テストのケースだけを
計装付きでビルド・実行して、**修正（ソース差分）で追加・変更した行のうち何割を実行したか（修正行カバレッジ）**、
**修正で変更した関数の行カバレッジと、変更関数に入ったか**、修正したファイル・ワークスペース全体の行・関数カバレッジを
求め、`BugRecord.coverage` に保存する。

- 対象は確認済みの生成テストを持つレコード。既定は**全件**、`--sample 20`（件数）/ `--sample 10%`（割合）で
  **ランダムサンプリング**。同じ `--seed` なら同じ標本になる（省くと乱数で決めて表示する）。
- 今の生成テストを計測済みのレコードは計測し直さない（`--remeasure` で計測し直す）。途中で止めても同じ
  `--sample` / `--seed` で再実行すれば続きから計測できる。終了時に標本全体の集計（修正行・変更関数の
  カバレッジの平均・中央値・合算・分布）を表示し、`--out` でレコードごとの結果と集計を JSON に書き出す。
- `--compare-existing` で、修正に同梱されたテストのうちバグを検出したケース（`valid`）も同じ方法で計測し、
  生成テストと比べる。
- llvm-profdata / llvm-cov は、リポジトリが使うツールチェインの `llvm-tools` コンポーネントを使う（無ければ
  `rustup component add llvm-tools-preview` を試す）。`coverage:` 設定で場所等を変えられる。
- 集計は `bp stats` にも表示される。

```bash
bp coverage --project clap.yaml --dry-run                      # 対象の確認
bp coverage --project clap.yaml --sample 30 --seed 1 --compare-existing --out clap-cov.json
```

### `bp mutation`

```
bp mutation --project <project>.yaml [--tracker <URLの前方一致>] [--bug-id <ID>]... [--kind <出自>]...
            [--sample N|P%] [--seed S] [--compare-existing] [--reanalyze] [--out <file>.json] [--dry-run]
```

確認済みの生成テストを、**修正行と変更関数に限ったミューテーション解析**で評価する（Rust のみ。詳細は
[doc/mutation.md](doc/mutation.md)）。修正で追加・変更した行（既定で字下げだけの変更を除く）と、修正で変更した関数の
残りの行に cargo-mutants が生成する変異を1つずつ当ててビルドし、生成テストのケースだけを実行して、**変異を検出した割合（ミューテーション
スコア）**を修正行（`changed_lines`）と変更関数（`changed_functions`）の範囲ごとに求め、`BugRecord.mutation` に保存する。カバレッジ（`bp coverage`）が「修正箇所を実行したか」しか
示さないのに対し、アサーションで誤りを捕まえられるかまで評価できる。

- 対象・サンプリング・再開の仕方は `bp coverage` と同じ。同じ `--sample` / `--seed` なら同じ標本になる。
- `--compare-existing` で、同梱テストのうちバグを検出したケースも同じ変異で調べ、変異ごとにどちらが検出したかを比べる。
- cargo-mutants が必要（`cargo install --locked cargo-mutants`）。集計は `bp stats` にも表示される。
- cargo-mutants がたどれないファイル（マクロの中で宣言したモジュール等）は単一ファイル指定で補い、テストのビルドで
  コンパイルされないファイルの変異は除く。修正行のうち変異が掛かる行の割合と、変異が0件のレコードの理由も記録する。
- 対象のプロジェクトのレコードだけをデータベースから読むので、プロジェクトごとに並べて実行できる（`bp coverage` も同じ）。

```bash
bp mutation --project clap.yaml --sample 10% --seed 1874538615 --compare-existing --out clap-mut.json
```

### `bp export-dataset`

```
bp export-dataset [--project <project>.yaml | --tracker <URLの前方一致>] [--out <dir>]
                  [--profile strict|default|lenient] [--include-status valid,llm_valid] [--exclude-check revert,...]
```

配布用に、品質の条件でレコードを選んで書き出す（[doc/collection-quality-fix.md](doc/collection-quality-fix.md) 4.9節）。

| プロファイル | 含める検証ステータス | バグ判定 | 除外する修正の確認 |
|---|---|---|---|
| `strict` | `valid` | 必須 | `revert` / `follow_up_fix` / `ci` の不合格 |
| `default` | `valid` / `llm_valid` | 必須（Issue 起点は判定が無くても含め、`quality_flags` で知らせる） | `revert` の不合格 |
| `lenient` | `valid` / `llm_valid` | 問わない（`not_bug` は除く） | なし |

出力先（既定 `<dataset-dir>/export`）に、`dataset.jsonl`（1行1レコード。テスト出力の全文は含めない）、
`excluded.jsonl`（除外したレコードと理由）、レコードごとの `<bug_id>/`（`fix.patch`、`existing_test.patch`、
確認済みの生成テスト、`meta.json`）を書く。含めたレコードには `quality_flags`（修正の修正の疑い、ビルド失敗による
再現、独立したバグ報告が無い、等）が付く。

## 出力されるメトリクスの意味

### Validation status（検証ステータス）

| ステータス | 意味 |
|---|---|
| `valid` | buggy状態でFAILし、fix状態でPASSしたテストが1件以上ある＝バグを検出する回帰テストが機能している（テストはテスト対象と名前の組で照合する） |
| `llm_valid` | 元のfixにはテストが無かったが、`bp generate-tests` がLLMで合成した再現テストでFAIL→PASSを確認できた（`valid`とは出自が異なるため区別している。[doc/test-generation.md](doc/test-generation.md)参照） |
| `invalid` | 逆パッチしても差分に反応するテストが無かった（両方PASS/両方FAIL）＝そのテストではこのバグを再現できない |
| `baseline_broken` | fix状態（無改変の upstream コミット）でテストが1件も実行できなかった。逆パッチ前から環境が壊れているので「再現できない」の証拠にならず、`invalid` と区別して記録する（下の「古いコミットの検証」参照） |
| `timeout` | fix状態のテスト実行が `test_timeout` を超えた（`baseline_broken` と同じく計測不能。`validation.detail` に理由） |
| `patch_failed` | 逆パッチの適用に失敗した |
| `setup_failed` | 環境構築コマンド（`setup_commands`）が失敗またはタイムアウトした（`validation.detail` に出力の末尾） |
| `build_failed` | fix状態でテストのビルド（`cargo test --no-run`）に失敗またはタイムアウトした（計測不能） |
| `buggy_build_failed` | fix状態ではビルドできたが、逆パッチしたバグ状態でテストがビルドできなかった（修正で追加されたAPIをテストが使っている等）。動作の再現ではないので既定では `valid` にしない。`validation.accept_build_failure: true` なら `valid`（`validation.buggy_outcome = "not_built"`） |
| `error` | 検証処理自体で例外が発生した |
| `skipped` | `validation.enabled: false` のため検証を行わなかった |
| `fix_rejected` | `fix_checks` で `exclude` にした確認（リバート・修正の修正・未リリース・CI失敗）に落ちた（テスト検証せず。[doc/fix-checks.md](doc/fix-checks.md)） |
| `not_bug` | `llm.classify_bugs: true` で、収集時のLLM判定によりバグ修正ではないとされた（テスト検証せず。[doc/bug-classification.md](doc/bug-classification.md)） |

## 古いコミットの検証

数年前のコミットをそのままチェックアウトしても、現在のツールチェインではビルドが通らないことが多い。
原因が**バグとは無関係**なので、放置すると「このテストではバグを再現できない（`invalid`）」と
誤って記録されてしまう。実装はこれに3段階で対処している。

**1. lintのエラー化** — 古いコードは `#![deny(warnings)]` 等でlintをエラーに昇格させている。
当時存在しなかったlintが今のrustcで検出されるとビルドが落ちるので、Rustプロジェクトでは
`RUSTFLAGS=--cap-lints=warn` を付けて全lintをwarn以下に抑える（本物の型エラー等は抑制されない）。

**2. 依存の時代ずれ** — `Cargo.lock` をコミットしないプロジェクトでは、古いコミットでも依存が
最新版に解決される。古いコードが最新の依存と噛み合わず壊れることがある
（serde はルートの `[patch.crates-io]` により `trybuild` / `serde_json` といったサードパーティ依存まで
作業中の serde でビルドされるため特に起きやすい）。
`validation.dependency_pinning.enabled: true` にすると、`setup_commands` の前に
依存を当時のバージョンへ寄せるコマンドを実行する（Rustの既定は
`cargo -Z direct-minimal-versions update` で **nightly が必要**）。
**既定は無効**。ピン留めコマンドが失敗した場合は警告を出して通常の依存解決で続行するので、
nightly 未導入で全件が `setup_failed` になることはない。

**3. ベースライン検査** — それでも環境が成立しないことはある。fix状態（無改変の upstream コミット）で
テストが**1件も実行できなかった**場合は、逆パッチまで進まず `baseline_broken` として記録する。
`invalid`（テストは走ったが差分に反応しなかった）と区別されるので、
「再現できないバグ」と「計測できなかったバグ」を取り違えずに集計できる。
テスト生成を併用している場合も、生成前にこの検査を行って無駄なLLM呼び出しを避ける。

失敗の原因は `<dataset-dir>/logs/<command>-<timestamp>.log` にセットアップ・テスト実行の
**全出力**が残るので、そこで確認できる（コンソールには要約のみ）。

## 対応言語アダプタと制約

| 言語 | テスト出力パーサ | 既知の制約 |
|---|---|---|
| Rust | `cargo test` の verbose/quiet両対応、テスト対象（`Running ...` / `Doc-tests ...`）つき（`adapters/language/rust.py`） | `cargo test` には `--workspace` / `--no-fail-fast` を補い、テストのビルドは `cargo test --no-run` で分けて行う。ソースファイル内のテスト（`#[cfg(test)]` / `#[test]`）は簡易な字句解析で範囲を求めるため、マクロで生成されるテストモジュールは検出できない（その場合はソース扱い）。テストとソースの変更が同じ行や連続した行にあって分けられない場合も、ソース扱いにして `validation.detail` に残す。古いコミットは `#![deny(warnings)]` 等でlintをエラー化しているため、当時存在しなかったlintが今のrustcで検出されるとバグと無関係にビルドが落ちる（→ `test_command` に `RUSTFLAGS=--cap-lints=warn` を付ける） |
| Java | Maven Surefire / Gradle test（`adapters/language/java.py`） | マルチモジュールプロジェクトは `language.test_command` を対象モジュールに明示的に絞り込む必要がある（`mvn test -pl <module> -am` 等）。Surefire / Gradle の標準出力からは失敗したテスト名しか取れないため、ケース単位の判定は全体の終了コードへのフォールバックに頼る場面が多い |
| Python | pytest（verbose/quiet両対応、`adapters/language/python.py`） | ラベル表記（`bug` / `Bug` 等）やテスト依存関係のインストール方法（extras名 or requirements ファイル）がプロジェクトごとに違うため、`setup_commands` を個別に確認する必要がある |

## データの保存場所

`<dataset-dir>` 配下（デフォルト `./dataset`）:

```
dataset.db                            # BugRecord本体（SQLite）
repos/<repo-slug>/                    # リポジトリのローカルクローン
worktrees/<repo-slug>/                # 検証用の永続ワークツリー（validation.enabled時）
                                      # バグごとに reset --hard + clean -fd で使い回す。gitignore
                                      # された依存ロックファイル（Rust の Cargo.lock 等）は前のコミットの
                                      # 依存解決が持ち越されないよう、コミット切り替え時に削除する
                                      # （LanguageAdapter.stale_paths_on_reset）。ビルドキャッシュ
                                      # （target/ 等）はコミットをまたいで再利用する
patches/<project_id>/<bug_id>.patch   # 適用した逆パッチ（save_test_output等と同様に検証時のみ）
test-logs/<project_id>/<bug_id>-{fix,buggy}.log   # テスト出力（save_test_output: true時）
logs/<command>-<timestamp>.log        # 実行ログ。セットアップ・テスト実行の全出力を含む
                                      # （--log-file で変更、--no-log-file で無効化）
llm-usage/<project_id>.jsonl          # bp generate-tests の claude -p 呼び出しごとのトークン使用量・コスト
generated-tests/<bug_id>/             # bp export-tests の出力（テストファイル + meta.json）
coverage/<project_id>/<bug_id>/       # bp coverage の lcov（generated.lcov / existing.lcov。coverage.save_lcov 時）
mutation/<project_id>/<bug_id>/       # bp mutation の変異ごとの判定と差分（mutants.json。mutation.save_report 時）
```

`bp generate-tests` が合成した再現テストのソースの正本は `dataset.db` 内の
`BugRecord.reproduction.generated_test.source_code` で、`generated-tests/` は
`bp export-tests` で書き出したコピー。

## 設定済みプロジェクト

リポジトリ直下に、次の13プロジェクト（すべてRust）のYAML設定を用意している。いずれも収集元は
**マージ済みPR（PR起点）のみ**で、2022年以降（`search.since: "2022-01-01"`）にマージされたものを対象にし、
LLM でバグ修正かを判定する（`llm.classify_bugs: true`。PR に付いたラベルも判定の入力になる）。
Issue 起点と PR 起点を併用すると同じ修正を重複して集め得るため、PR 起点に統一している。

| 分野 | プロジェクト | YAML |
|---|---|---|
| CLI引数パーサ | clap-rs/clap | `clap.yaml` |
| シリアライズ | serde-rs/serde | `serde.yaml` |
| 検索ツール | BurntSushi/ripgrep | `ripgrep.yaml` |
| 非同期ランタイム | tokio-rs/tokio | `tokio.yaml` |
| HTTPライブラリ | hyperium/hyper | `hyper.yaml` |
| ロギング・計装 | tokio-rs/tracing | `tracing.yaml` |
| テキストエディタ | helix-editor/helix | `helix.yaml` |
| シェル | nushell/nushell | `nushell.yaml` |
| シェルプロンプト | starship/starship | `starship.yaml` |
| 端末エミュレータ | alacritty/alacritty | `alacritty.yaml` |
| CLIツール | sharkdp/bat | `bat.yaml` |
| 画像処理 | image-rs/image | `image.yaml` |
| 設定ファイルパーサ | toml-rs/toml | `toml.yaml` |

- Issue 起点を使う場合、`search.labels` に複数書くと、いずれかのラベルが付いた Issue（OR）を探す。
- helix・nushell は `rust-toolchain.toml` で Rust の版を固定しているため、初回の検証時に rustup がその版を
  ダウンロードする（ネットワークが必要）。
- typst は対象から外した（回帰テストの大半が独自ハーネスの `.typ` テストで、成功したテスト名を `--verbose` 時しか
  出力しないため、テストケース単位で判定できない）。

## 開発

```bash
uv run --extra dev pytest -q
```

より詳しい設計・データモデルは `doc/` を参照（`doc/README.md` が索引）。ただし
`doc/architecture.md`・`doc/cli-spec.md`・`doc/requirements.md` は設計初期の
ドキュメントで、実際のパッケージ構成やCLIコマンドとは差異がある
（`doc/cli-spec.md` 末尾に差分の注記あり）。実装の実態は本READMEおよび
`bug_prospector/` 配下のコードを正とする。
