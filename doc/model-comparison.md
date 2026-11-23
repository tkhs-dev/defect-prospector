# LLMによる再現テスト生成のモデル間比較（opus / sonnet / haiku）

`bp generate-tests` の再現テスト生成を、同一のバグ集合に対して Claude の
**opus / sonnet / haiku** の3モデルで実行し、確認率（fix状態でPASS・バグ状態でFAIL
を機械的に確認できた割合）・試行回数・所要時間・トークン使用量を比較した記録。

実験スクリプトは `experiments/model_comparison.py`、生成されたテストと
各試行のログは `experiments/model-comparison/<model>/` 以下にある。

## 1. 実験設定

| 項目 | 値 |
|---|---|
| 対象プロジェクト | clap-rs/clap（Rust、`clap.yaml`） |
| 対象バグ | 10件（下表）。いずれも事前の screening で `testable=true` と判定済み |
| モデル | `claude -p --model opus / sonnet / haiku`（実体は `claude-opus-5-5` / `claude-sonnet-5-5` / `claude-haiku-5-5`） |
| 1レコードあたり最大試行回数 | 2（本番既定は3。実験時間を抑えるため） |
| プロンプト | 本番と同一（`_TASK_PROMPT` + Rust向けボトムアップ指示、`rust_bottom_up: true`） |
| 検証 | 本番と同一（生成テストが fix でPASS → ソース差分を逆パッチした状態でFAIL） |
| claude CLI | 2.1.323 |
| rustc | 1.99.1 |

モデル指定は `llm.claude_code.model`（今回追加した設定）で行う。空文字なら
`claude` 側の既定モデルが使われ、従来どおりの挙動になる。

### 対象バグの選定

`reproduction.testability.testable = true` のレコードから、難易度に幅を持たせるため
次の2群を混ぜて10件を選んだ。

- **A群（7件）**: 以前 opus で生成テストが確認できた（`llm_valid`）もの。
  「テストで再現可能であることが実証済み」の問題で、モデルを変えても解けるかを見る。
- **B群（3件）**: screening では testable だが、まだ確認できていない（`invalid`）もの。
  難しめの問題でモデル差が出るかを見る。

A群は opus が解けた問題なので、**opus にやや有利な偏りがある**点に注意
（haiku/sonnet の成否は「opus が解けた問題を解けるか」という読み方になる）。

### 本番の `bp generate-tests` との違い

実験スクリプトは比較のために次の点だけを変えている。

- `dataset.db` に書き込まない（`llm_valid` へ昇格させないので、同じレコードを
  何度でも・どのモデルでも対象にできる）。
- 確認できなかった試行のテストも含め、全試行の生成物をファイルに保存する。
- screening は行わない（対象は screening 済みのものだけを選んでいるため）。

## 2. 結果

集計表は `experiments/model-comparison/summary.md` / `summary.json`
（`uv run python experiments/model_comparison.py --summarize` で再生成できる）。

### 2.1 モデル別

| model | 実体 | confirmed | 1試行で成功 | 試行回数計 | turns計 | 所要時間(s) | 出力tok | cache読み込みtok | cost(USD) |
|---|---|---|---|---|---|---|---|---|---|
| opus   | claude-opus-5-5   | **7/10** | 3 | 17 | 126 | 2698 | 39,442 | 2,331,533 | 5.52 |
| sonnet | claude-sonnet-5-5 | **6/10** | 3 | 17 | 144 | 2417 | 33,085 | 2,792,462 | 2.70 |
| haiku  | claude-haiku-5-5  | **5/10** | 2 | 18 | 190 | 2680 | 93,174 | 4,666,397 | 0.22 |

所要時間は3モデルを並列実行した際の実測なので、相互に影響している（CPU/ビルドの競合）点に注意。
確認率は opus > sonnet > haiku だが、10件・最大2試行での差は1〜2件であり、この規模では
**順位は読み取れても有意差とまでは言えない**。

### 2.2 バグ別

| bug | opus | sonnet | haiku |
|---|---|---|---|
| 1889 print_help() と --help の差異 | OK (1試行) | OK (1試行) | OK (1試行) |
| 2130 ColoredHelp が Usage 見出しを色付けしない | OK (1試行) | OK (1試行) | OK (1試行) |
| 2499 flag_subcommands と引数リスト | OK (2試行) | NG | OK (2試行) |
| 2624 min_values(0) と短縮形の結合 | OK (2試行) | OK (1試行) | OK (2試行) |
| 2792 ignore_case の unicode 対応 | OK (2試行) | OK (2試行) | NG |
| 3022 clap_generate: zsh の複数値引数 | NG | NG | NG |
| 3215 long_help() に long_version() が混入 | OK (1試行) | OK (2試行) | OK (2試行) |
| 2712 多層サブコマンドの unnecessary braces 警告 | OK (2試行) | OK (2試行) | NG |
| 3245 default_value_t の unused_braces 警告 | NG | NG | NG |
| 3358 clap_man が `[=<VALUE>]` を描画しない | NG | NG | NG |

- 3モデル全てが成功した「易しい」問題が5件、全てが失敗した問題が3件。
  **成否はモデルよりバグ側の性質で決まる部分が大きい**。
- 全滅した3件（3022 / 3245 / 3358）は、シェル補完スクリプトの生成結果・`unused_braces`
  警告の有無・man ページの描画結果と、いずれも `cargo test` の枠組みでは観測が間接的になる
  種類のバグ（screening が testable と判定していても、実際には再現テストにしづらい）。
- B群（これまで確認できていなかった3件）のうち 2712 だけが opus / sonnet で新たに確認できた。

### 2.3 失敗の内訳

各試行の失敗理由（次の試行に渡したフィードバック）を分類した件数。

| 分類 | opus | sonnet | haiku |
|---|---|---|---|
| fix状態で生成テストが失敗（アサーション不一致等） | 6 | 5 | 11 |
| fix状態でコンパイルエラー | 1 | 1 | 0 |
| buggy状態でもPASS（バグを再現できていない） | 3 | 4 | 2 |
| テストファイルを作らなかった | 0 | 1 | 0 |

haiku は「fix状態でまずテストが通らない」失敗が突出して多い（11件）。期待する出力や
APIの挙動を取り違えたまま書き切ってしまい、試行を1回消費する傾向が強い。
opus / sonnet は「fix状態では通るがバグ状態でも通ってしまう（＝バグを突けていない）」
という、より踏み込んだ失敗の比率が高い。

### 2.4 生成されたテストの性質

- 確認できたテストの行数の中央値は opus 28行 / sonnet 37行 / haiku 26行で、**差は小さい**。
  3モデルとも成功した 2130 では、opus と haiku がほぼ同等の内容
  （`{usage-heading}` テンプレートタグを使った `compare_output`）を書いている。
- **ファイルの作り方に差がある**。opus / haiku は確認できた全件で新規テストファイルを作ったのに対し、
  sonnet は6件中2件（2624 → `tests/opts.rs`、3215 → `tests/builder/version.rs`）で
  既存のテストファイルに追記した。
  追記は `validator._extract_test_names` がファイル内の**既存テスト名も候補に含めてしまう**ため、
  「候補のいずれかがバグ状態でFAILすれば確認成立」という判定が、生成したテストではなく
  既存テストの失敗で成立しうる（`GeneratedTestInfo.function_name` も既存テスト名
  `require_equals_fail` が記録されていた）。今回の2件は追記されたテスト自体はバグに
  対応した妥当な内容だったが、**確認の根拠としては弱い**。
  既存の制約であり本比較で導入したものではないが、モデルによって踏みやすさが違う点は
  データセットの品質に直結する（対処案: 生成対象を新規ファイルに限定する、または
  候補名を「生成後に増えたテスト名」に絞る）。

### 2.5 コスト

出力トークンは haiku が最多（93k、opus の2.4倍）で、turns も最多（190 vs 126）。
試行錯誤の回数が多い。それでも単価差が大きく、**費用は opus の約1/25（$0.22 vs $5.52）**。
10件あたりの確認数で割ると、確認1件あたり opus $0.79 / sonnet $0.45 / haiku $0.045 となる。

### 2.6 まとめ

- 確認率は opus 7 > sonnet 6 > haiku 5。差は小さく、本実験の規模では傾向どまり。
- 一方でコスト差は25倍あり、**確認1件あたりのコストでは haiku が圧倒的に安い**。
  データセットを量で広げたい局面では haiku、確認率を少しでも上げたい局面では opus、
  という使い分けが合理的。
- 成否を左右する最大の要因はモデルではなくバグの性質（`cargo test` で観測可能か）。
  screening を通っていても実際には書けない種類のバグが3件あり、
  screening の判定基準の方に改善余地がある。
- A群（過去に opus で確認済みの7件）に対し、今回 opus は6件、sonnet・haiku も5件ずつ再現できた
  （sonnet はさらに B群の 2712 を確認して計6件）。
  **既に解けると分かっている問題なら、小さいモデルでもかなり追従できる**。

## 3. 再現手順

```bash
export PATH="$HOME/.cargo/bin:$PATH"   # asdf の rust shim を避ける
uv run python experiments/model_comparison.py --model opus   --max-attempts 2
uv run python experiments/model_comparison.py --model sonnet --max-attempts 2
uv run python experiments/model_comparison.py --model haiku  --max-attempts 2
uv run python experiments/model_comparison.py --summarize
```

各モデルの出力:

```
experiments/model-comparison/<model>/
  run.log                      # 実行ログ（DEBUG）
  results.json                 # 全レコードの結果
  llm-usage.jsonl              # claude -p 1回ごとの使用量
  <bug_id>/
    result.json                # 確認可否・試行ごとの失敗理由・使用量
    attempt-<n>/<test path>    # その試行で生成されたテスト（失敗した試行も保存）
```
