# LLMによる再現テスト生成 設計書 — defect-prospector

## 1. 背景・課題

`bp collect` の検証フロー（`Validator.validate`, `reverse_patch_source` 戦略）は、修正コミットの diff を
`split_diff()` でソース差分とテスト差分に分割し、ソース側のみを fix コミットのスナップショットへ逆パッチ適用して
テストを実行する。これにより、

- fix の diff に **新規/修正されたテストが含まれる場合**は、そのテスト単体が
  `buggy: FAIL → fix: PASS` に転じたかを `_is_valid()` がケース単位で判定でき、
  バグ混入とは無関係な既存の失敗（flaky・環境依存）を正しく除外できる。

しかし、fix の diff に **テストファイルの変更が一切含まれない場合**（`split_diff()` の `test_diff` が空）、
そのバグを狙い撃ちするテストがそもそも存在しない。この場合 `_is_valid()` は
「テストスイート全体の結果が FAIL→PASS に転じたか」という弱いフォールバックに頼るしかないが、
元々どのテストもその回帰を踏んでいない以上これはまず起こらない。結果として、

- 実際には実在し修正もされている（Issue + マージ済みPRが存在する）バグが
  `validation.status = "invalid"` として記録され、「バグとして確認できなかったもの」に分類されてしまう
- そのレコードには**バグを再現する手段（落ちるテスト）が一切残らない**

`bp stats` の `[Test cases] fallback (overall)` / `[Validation status] invalid` の件数が、
このテスト非同梱ケースのおおよその規模を示す。

## 2. ゴール / 非ゴール

### ゴール

テストが同梱されていない bug record を対象に、LLM を用いて

1. **buggy コミットでは FAIL**（バグを再現する）
2. **fix コミットでは PASS**（修正により解消されることを確認する）

という性質を満たす再現テストを合成し、既存の worktree・テスト実行基盤（`Validator`）で機械的に
検証したうえでデータセットに追加する。これにより、現状 `invalid` / フォールバック止まりで
再現手段を持たないバグ record に、実行可能な再現テストを与える。

### 非ゴール（本設計のスコープ外）

- 正常系（バグではない）レコードへのテスト追加
- 生成したテストを元プロジェクトへ PR として送り返す機能
- ファジングや大規模な複数ファイルにまたがる再現スクリプトの生成

## 3. 対象レコードの選定

次の条件をすべて満たす `BugRecord` を候補とする。

- `repository.buggy_commit` / `fix_commit` が両方とも空でない
  （`require_pr=false` 時の `_build_record_no_pr()` によるスケルトンレコードは対象外）
- `validation.status` が `not_bug` / `fix_rejected` でない（バグ修正と判定されている）。
  修正に同梱テストがあるか（`split_diff` の `test_diff` が空か）、同梱テストで `valid` か否かは問わない。
  同梱テストは `reproduction.existing_test`（`diff` と `files`。無ければ `null`）に別途保持し、
  `bp collect` 時に設定する（既存レコードは `bp generate-tests` 実行時に補完する）。
  生成テストが confirmed になっても、`valid` のレコードは `valid` のまま（それ以外は `llm_valid`）
- まだ `reproduction.generated_test` が `confirmed=True` の状態で存在しない（冪等性。`Storage.exists()` による
  `bp collect` の二重収集スキップと同じ考え方）
- `reproduction.testability` が `testable=False` でない（3.1節の生成可否判定で除外されていない）
- `reproduction.generation.status` が `failed`（試行上限到達）でない（`--retry-failed` で対象に含める）

この選定は `bp generate-tests`（後から生成する経路）のもの。`bp collect` 内で生成する経路（4節）では、
fix_checks で除外されず `not_bug` でもない新規レコードはすべて生成対象になる。

### 3.1 生成可否の事前判定（`llm.screening`）

バグラベル付きIssueであっても、原因がプログラムに無いもの（ドキュメント・CI・ビルド設定・依存更新、
上流クレートやコンパイラ側の問題等）や、特定OS・端末・タイミング等に依存してテストでは安定して
再現できないものが混ざる。こうしたレコードにテスト生成を試みるとコストがかかるうえ、データセットに
収録するのにも適さない。

`llm.screening: true` のとき、`TestGenerator.run` は各候補について生成の前に
`LLMAdapter.assess_testability(task)` を呼び、Issue本文とソース差分だけから「テストで再現可能か」を
判定させる。

- Claude Code 実装は `claude -p --tools "" --json-schema ...` で起動する。ツールは与えず、
  `{testable: bool, category, reason}` の構造化出力を受け取る。
  `category` は `program_bug` / `not_program_bug` / `environment_dependent` / `insufficient_information`。
- 判定結果は `reproduction.testability`（`TestabilityInfo`）として即座に保存する。
  `testable=False` のレコードは `is_candidate()` で除外され、以降の実行でも対象外のまま
  （`bp generate-tests --rescreen` で再判定できる）。
- 判定自体が失敗した場合（タイムアウト・応答の解釈不能等）は `testability` を保存せず、そのレコードの
  生成も行わない（`reproduction.generation.status=error` を記録し、次回実行で再判定される）。
- `--screen-only` で判定だけを先に一括実行できる。結果の内訳は `bp stats` の
  `[LLM testability screening]` に表示される。

## 4. 全体フロー

実行経路は `llm.generate_on_collect` で切り替える（どちらも `llm.enabled: true` が前提）。

| | collect（既定、`generate_on_collect: true`） | generate-tests（`generate_on_collect: false`） |
|---|---|---|
| いつ生成するか | `bp collect` の中で、クローン→diff取得→（バグ判定）の直後に | 収集後に `bp generate-tests` で |
| 既存テストの検証 | 生成テストと**同じテスト実行**で行う（6.3.1節） | `bp collect` 時に単独で行う |
| 生成テストの検証 | 同上 | `bp generate-tests` で別のテスト実行 |
| 呼ぶもの | `TestGenerator.process(with_existing=True, route="collect")` | `TestGenerator.run()` → `process(with_existing=False, route="generate-tests")` |

collect 経路では、生成に失敗したレコードも既存テストの検証結果（`validation.status`）を持って保存され、
`reproduction.generation.status` に `failed` / `error` / `not_testable` が記録される。`validation.enabled: false`
のときは生成テストを確認できないため、collect 経路でも生成しない（警告を出す）。

各レコードの処理（`TestGenerator.process`）:

```
  for each candidate BugRecord:
    1. fix コミットの worktree を用意（Validator の既存機構を再利用）
    2. 検証ループ（最大 max_attempts 回）
         a. LLMAdapter.generate_test(worktree, task, feedback) を呼ぶ
              → 実装によって手段は異なるが、結果として worktree 内に
                「新規テストファイル」または「既存テストファイルへの追記」が書き込まれる
                （詳細は 6.1 節。Claude Code のようなエージェント型は自分で直接ファイルを書き、
                チャット補完APIのような非エージェント型はdiffを生成してこのメソッド内で git apply する）
         b. そのままテスト実行 → 生成したテストケースが PASS であること（fix状態の確認）
         c. 同じ worktree にソース差分のみ逆パッチ適用（既存の reverse_patch_source と同じ）→ テスト実行
            → 生成したテストケースが FAIL であること（buggy状態の確認）
         d. b/c 両方を満たせば confirmed。
            満たさなければ worktree を fix_ref に reset --hard + clean -fd して生成物を消し、
            直前の実行結果（stdout/stderr の該当部分）をフィードバックとして次の試行へ渡す
    3. confirmed:
         - worktree 内に残っている生成テストファイルの内容・パスを読み取り、
           BugRecord.reproduction.generated_test（source_code含む）を設定
           ※実装注記: 当初案ではファイルとしても dataset/generated-tests/ に保存する想定だったが、
           実装では dataset.db の BugRecord JSON に source_code を含めて保存するのみで、
           別ファイルへの書き出しは行っていない。
         - validation.status を "llm_valid" に更新（既存テストで "valid" ならそのまま）
         - worktree を reset --hard + clean -fd（次のバグのために元に戻す）
       未confirmed（試行上限到達）:
         - 生成テストは保存せず、reproduction.generation に status=failed・試行回数・最後のフィードバックを記録
           （bp generate-tests は failed のレコードを --retry-failed なしでは再挑戦しない）
    4. いずれの場合も reproduction.generation（GenerationInfo）を設定する。collect 経路では
       既存テストの検証結果で validation を上書きする
```

生成したテストファイルは `test_patterns` にマッチするパス（例: `tests/test_xxx.py`）に書かせることで、
`split_diff()` ベースの逆パッチ適用（c）がこのファイルを巻き込まない（＝ソースだけが逆パッチされ、
生成テストはそのまま残る）という既存の仕組みをそのまま利用できる。worktree の作成・リセット・
クリーンアップ、ソース差分のみの逆パッチ適用、テスト実行、`LanguageAdapter.parse_test_output()`
によるケース単位の結果抽出は、すべて `Validator` / `core/patch.py` の既存実装をそのまま再利用する。
新規に実装するのは「LLMAdapterの呼び出しと試行ループ」と「生成ファイルの検出・保存」だけでよい。

## 5. データモデル拡張（`core/models/record.py`）

```python
@dataclass
class GeneratedTestInfo:
    file_path: str            # テストファイルパス（リポジトリルートからの相対パス）
    function_name: str | None # 生成されたテスト関数/メソッド名
    source_code: str          # 生成されたテストの全文（または追記ブロック）
    framework: str            # "pytest" / "cargo-test" / "junit" ...
    provider: str             # LLMAdapter の実装名（"claude_code" / "anthropic_api" / "openai_api" ...）
    model: str                # 使用したモデル名（providerの応答から取得できる範囲で記録）
    attempts: int             # confirmed に至るまでに要した試行回数
    confirmed: bool           # buggy:FAIL / fix:PASS を機械的に確認できたか
    generated_at: datetime

    @classmethod
    def from_dict(cls, d: dict) -> GeneratedTestInfo: ...
```

- `ReproInfo` に `generated_test: GeneratedTestInfo | None = None` を追加する。
- `ValidationResult.status` に新定数 `LLM_VALID = "llm_valid"` を追加する。
  既存の `VALID`（プロジェクト自身のテストで確認）とは区別し、`bp stats` / `bp delete --status` /
  データセット利用側が「ネイティブな再現テストか、合成されたものか」を区別できるようにする。
  既存の `_is_valid()` ロジックは変更しない（あくまで今回のフローは並行して走る別経路）。

## 6. コンポーネント設計

### 6.1 `adapters/llm/` — LLMAdapter

**テスト生成には Claude Code CLI の `-p`（print / 非対話）モードを第一の実装として使う。**
一方で、特定のベンダー・特定の呼び出し方式にロックインしないよう、`adapters/{vcs,tracker,language}`
と同じ ABC パターンに合わせて差し替え可能にする。

Claude Code は Read / Write / Edit / Bash などのツールを自分で持つ**エージェント型**のCLIであり、
「プロンプト文字列を渡したら diff テキストが返ってくる」という単純なチャット補完の往復には馴染まない
（実行ディレクトリを自分で探索し、ファイルを直接書き換える方が自然で、かつコンテキスト構築の手間も省ける）。
一方、素の Anthropic Messages API や OpenAI API のような**非エージェント型**の実装はファイルシステムに
触れられないため、こちらはプロンプトに埋め込んだ情報だけから diff テキストを生成し、呼び出し側が
`git apply` で適用する必要がある。

この違いを吸収するため、`LLMAdapter` は「結果としてworktree内に変更が存在する状態になる」ことだけを
契約とする（返り値の型でdiffテキストを強制しない）。

```python
# bug_prospector/adapters/llm/base.py
@dataclass
class TestGenerationTask:
    """LLMAdapter に渡すコンテキスト。全フィールドをプロンプトに使うかはAdapter実装次第
    （エージェント型は worktree を自分で探索できるため一部を使わなくてもよい）。"""
    issue_title: str
    issue_body: str
    source_diff: str              # fix.diff のうちソース差分部分（split_diff の source_diff）
    test_patterns: list[str]      # 生成するテストファイルが満たすべきパスパターン
    language: str
    test_command: str
    sample_test_files: dict[str, str] | None = None  # 既存テストのサンプル（path -> 内容）


class LLMAdapter(ABC):
    @abstractmethod
    def generate_test(
        self,
        worktree: Path,
        task: TestGenerationTask,
        feedback: str | None = None,
    ) -> None:
        """
        worktree 内に再現テストを書き込む（新規ファイル作成、または既存テストファイルへの追記）。
        書き込み先は task.test_patterns にマッチするパスにすること
        （split_diff による逆パッチ適用時に巻き込まれないようにするため）。

        実装方式は問わない:
          - エージェント型（Claude Code 等）: worktree をカレントディレクトリとして起動し、
            自身の Read/Write/Edit ツールで直接ファイルを書き換える。
          - チャット補完API型（素の Anthropic/OpenAI API 等）: プロンプトから diff テキストを
            生成し、このメソッド内で git apply して worktree に適用する。

        呼び出し後、TestGenerator / Validator 側は worktree の `git status --porcelain` /
        ファイル内容を見て「何が追加・変更されたか」を判定する。生成に失敗した場合
        （API エラー・空応答・パース不能な出力等）は例外を送出する。
        """
```

#### 6.1.1 既定実装: `ClaudeCodeAdapter`（`adapters/llm/claude_code.py`）

`claude` CLI（v2.1系で動作確認済み）をサブプロセスとして呼び出す。

```python
subprocess.run(
    [
        "claude", "-p", prompt,
        "--output-format", "json",
        "--permission-prompts", "none",   # 非対話実行なので、プロンプトが必要な呼び出しは自動拒否させる
        "--restricted",                   # Bash等のコード実行系ツールを一旦すべて外し、
                                           # 残るファイル系ツール(Write/Edit/Read等)をcwd配下に閉じ込める
        "--tools", "Read,Grep,Glob,Write,Edit,Bash",  # 利用可能ツールの完全なリスト。Bash だけを渡すと
                                           # Read/Write/Edit まで消える（2.1.317で確認）
        "--allowedTools", f"Read,Grep,Glob,Write,Edit,Bash({test_command_prefix} *)",
    ],
    cwd=worktree,
    timeout=...,
    capture_output=True,
    text=True,
)
```

- `--restricted` と `--tools` / `--allowedTools` の役割分担を取り違えないこと。
  `--tools` は「モデルに見せるツールの顔ぶれ」、`--allowedTools` は「確認なしで自動承認する呼び出し」。
  両方を指定して初めて、worktree 内での Read/Write/Edit と、指定コマンドのみの Bash 実行が
  プロンプト待ちにならず動く。**`--restricted` を使うと、`Write`/`Edit` はcwd（worktree）配下にしか
  書き込めなくなることを実機（claude-code 2.1.290）で確認済み**（`--allowedTools` だけで
  `--restricted` を付けない場合、Writeツール自体はcwd外にも書き込めてしまうため、
  このコンボ無しに単に`--allowedTools`を絞るだけでは worktree 外への書き込みを防げない。10.1節参照）。
- `Bash` の許可パターンは `test_command` の先頭トークンから単純に作る
  （例: `test_command="pytest --tb=short -q"` → `Bash(pytest *)`）。`uv run pytest` のように
  ラッパー経由のコマンドだと先頭トークンが広すぎる許可になりうる点は既知の限界とする。
- プロンプトには `TestGenerationTask` の内容（Issue・ソース差分・テストコマンド・既存テストサンプル）を
  埋め込みつつ、「worktree 内のソースを読んで良い／テストファイルは `test_patterns` に沿った場所に
  書くこと／buggy状態を再現するテストを1本書くこと」を指示する。
  Claude Code 自身が Read/Grep/Glob でリポジトリを探索できるため、`sample_test_files` や
  buggy時点のソース内容は厳密には埋め込まなくても自力で見つけられるが、往復（ツール呼び出し）の
  回数とコストを抑えるため、少なくとも Issue 本文とソース差分は最初からプロンプトに含める。
- `--output-format json` の応答には `result`（テキスト）・`is_error`・`modelUsage`
  （モデル名をキーとする使用量辞書）・`permission_denials`・`total_cost_usd` 等が含まれる
  （実機で確認したスキーマ）。成功判定は**プロセスの終了コードではなく `is_error` フィールドで行う**
  （意図的に権限を絞っているため、スコープ外操作が `permission_denials` に載って終了コードが
  非ゼロになることがあるが、それ自体は想定内の拒否であり失敗ではない）。モデル名は
  `modelUsage` のキーから取得し `GeneratedTestInfo.model` に記録する。
- `.env` の `ANTHROPIC_API_KEY` 等、`claude` CLI 自身の認証はユーザー側の既存セットアップ
  （`claude login` 済み、またはAPIキー環境変数）にそのまま乗る。本ツールが別途キー管理を持つ必要はない。

#### 6.1.2 Rust向け: RUGのボトムアップ構築アイデアの統合

Rustはトレイト境界・ジェネリクス・所有権の制約が厳しく、LLMに「一発でテストを書いて」と頼むと
コンパイルエラーが連鎖しやすい。[RUG](rug-paper-summary.md)（Cheng et al., "Turbo LLM for Rust Unit
Test Generation"）はこの問題に対し、型依存グラフをノード単位に分解し、**葉から根へ順に、各ステップを
コンパイラで検証してから積み上げる**（論文のAlgorithm 1 / BUILD_CONTEXT）ことで、一発生成より
コンパイル成功率を大きく改善している（論文報告値: ボトムアップ構築だけでカバレッジ+12.90%(GPT-3.5)
/+4.94%(GPT-4)相当の寄与）。

defect-prospectorでは、RUGの価値の核心である「ボトムアップ・逐次コンパイラ検証」という**方法論だけ**を
移植する（[rug-integration-note.md](rug-integration-note.md) で検討した3案のうち「核心アイデアのみ統合」
を採用）。専用の型依存グラフ構築（RUGのMIRコンパイラプラグイン、`nightly-2022-12-10`固定）や
ファジングハーネス変換・コーパス選択（Algorithm 2）は実装しない。理由:

- MIRベースの静的解析はrustc内部APIに依存しツールチェーンの陳腐化・対象プロジェクトとの
  ツールチェーン不一致リスクが大きい。bolero+libFuzzerはWindows環境での実行も不安定。
- RUGは「クレート内のできるだけ多くの関数のカバレッジを最大化する」問題を解いているが、
  defect-prospectorは「特定の1バグを再現するテストを1本作る」という、Issue本文とfix diffという
  オラクル・手がかりが既にある、はるかに狭い問題を解いている。ファジングによる分岐探索の価値は
  この設定では相対的に小さい。

代わりに、`ClaudeCodeAdapter`（エージェント型で自身のRead/Grep/Globによりリポジトリを探索できる）の
プロンプトに、RUGのAlgorithm 1と同じ方法論を**指示として**与える。`TestGenerationTask.language == "rust"`
のとき、`_TASK_PROMPT` に次の内容を追記する:

1. バグ再現に必要な型・値を特定する
2. 依存関係の低いものから順に、単体で `cargo check` して通ることを確認してから次に進む
   （検証済みの断片は書き直さず再利用する）
3. `impl<T> Trait for T where T: ...` のようなブランケット実装しかない型は、境界を満たす
   具体型をクレート内から探す（推測しない）
4. 各断片が通ることを確認してから最終的なテストファイルを組み立てる
5. 数回試しても通らない断片は、より単純な構築方法にフォールバックする

これはRUGの「ノードごとにLLM生成→コンパイラ検証→キャッシュ」という手順を、専用グラフの代わりに
Claude Code自身の探索・判断で代替するものである。あわせて、Rust向けの`--allowedTools`には
`test_command`由来のパターンに加えて常に `Bash(cargo *)` を追加し、`test_command`が
`cargo test`以外（`cargo nextest run`やラッパー経由コマンド等）でも、ボトムアップ構築中の
`cargo check`による自己検証が必ず使えるようにする。

この変更は `generate_test()` 内のプロンプト組み立てとBash許可パターンにのみ影響し、
`Validator.validate_with_generated_test()` 側（fix:PASS / buggy:FAIL の最終確認ループ）は変更しない。
Rust以外の言語（Python/Java）は本節の対象外で、挙動は変わらない。

#### 6.1.3 差し替え可能な他実装（将来・任意）

- `AnthropicAPIAdapter`（`adapters/llm/anthropic_api.py`）: 素の Anthropic Messages API を直接叩く。
  `TestGenerationTask` の全フィールドをプロンプトに文字列化して埋め込み、応答から diff を抽出して
  `git apply` する非エージェント型。
- `OpenAIAdapter`（`adapters/llm/openai.py`）: 同様の構造で OpenAI Chat Completions / Responses API を使う。
- いずれも `config.yaml` の `llm.provider` で選択する（7節）。`TestGenerator` / `Validator` 側のコードは
  `LLMAdapter` インターフェースのみに依存するため、provider を増やしても呼び出し側の変更は不要。

### 6.2 コンテキスト組み立て（`core/test_generator.py` 内）

`TestGenerationTask` を組み立てる処理は provider に依存せず共通化する。

- Issueタイトル・本文、`fix.diff` のソース側差分は既に `BugRecord` に保持済みのものをそのまま使う。
- 既存テストのサンプルは `LanguageConfig.test_patterns` でマッチしたファイルを worktree 内から
  1〜2本選んでそのまま埋め込み、フレームワーク・インポート・命名規約を模倣させる
  （エージェント型実装では省略可能な補助情報、非エージェント型実装では必須の情報）。
- 大きなリポジトリ（flask/ripgrep/clap/serde 等サイズの異なるプロジェクトが混在する）を想定し、
  埋め込むファイル単位・プロンプト全体の両方に文字数上限を設け、超過分は切り詰めてその旨を明記する。

### 6.3 検証ループ（`Validator` の拡張）

> **注記（2026-12-03）**: 実装は当初、生成テストのケースをソースから抜いた関数名の部分一致で探し、見つからなければ
> スイート全体の成否で判定していたため、本節の方針から外れていた。現在の判定（ベースラインに無く新しく現れた
> テストケースだけで判定する）と既存データの再検証は [generated-test-verification-fix.md](generated-test-verification-fix.md) を参照。

`Validator` に新規メソッドを追加する。

```python
def validate_with_generated_test(
    self,
    repo_path: Path,
    fix_ref: str,
    source_diff: str,
    llm: LLMAdapter,
    task: TestGenerationTask,
    bug_id: str,
    max_attempts: int,
) -> GenerationAttemptResult:
    """
    LLMAdapter を使って再現テストを生成し、fix:PASS / buggy:FAIL を機械的に確認する。
    確認できたら生成テストのファイル内容・パスを含めて返す。
    """
```

処理内容（1レコードにつき最大 `max_attempts` 回のループを内包する）:
1. 既存の worktree 確保ロジック（永続/一時、`git reset --hard` + `git clean -fd` によるリセット）を再利用し、
   `fix_ref` のスナップショットを用意する。
2. `llm.generate_test(worktree, task, feedback)` を呼ぶ（6.1節の契約どおり、worktree 内に
   テストファイルが書き込まれる）。
3. そのままテスト実行 → `lang_adapter.parse_test_output()` で生成テストケースを名前で引き当て、
   PASS であることを確認する。ここでの失敗（ビルドエラー・テストが見つからない等）は
   record 全体の `setup_failed` にはせず、次の試行へのフィードバックとして扱う。
4. 続けて `source_diff` のみを逆パッチ適用（既存の `reverse_patch_source` と同一戦略。
   生成テストファイルは `test_patterns` に沿ったパスにあるため巻き込まれない）→ テスト実行。
   生成テストが FAIL になっているかを同様に確認する。
5. 3・4 の両方を満たせば confirmed。worktree 内の生成ファイルを読み取って
   `GeneratedTestInfo` を組み立て、呼び出し元に返す。
   満たさなければ、worktree を `fix_ref` に `reset --hard` + `clean -fd` して生成物を消し、
   直前の実行結果（stdout/stderr の該当部分）をフィードバックとして次の試行へ進む。
6. `finally` で worktree を `fix_ref` に `reset --hard` + `clean -fd`
   （既存の `Validator.validate()` の後片付けと同じ）し、永続 worktree に生成テストの痕跡を残さない。

**既存テスト全体への影響は見ない**（他のテストの flaky な挙動は無視し、生成テスト単体の FAIL/PASS だけを見る）。
これが、今回の問題の根本原因である「スイート全体のフォールバック判定に頼らざるを得ない」状況を回避する核心。

### 6.3.1 既存テストの同時検証（`existing_diff`）

`validate_with_generated_test(..., existing_diff=fix.diff)` を渡すと、既存テストの検証
（`Validator.validate()` 相当）も同じ worktree・同じテスト実行で行い、結果を
`GenerationAttemptResult.existing_validation` に入れる。3・4 のテスト実行はテストスイート全体を
走らせるので、既存テストの結果はすでに含まれている。そこから生成テストのケース（抽出したテスト名に
一致するもの）を除いて `_is_valid()` で判定する（`_combined_existing_validation()`）。

- 同時判定に使えるのは、生成テストが fix 状態で**ケース単位の結果の中に見つかって**PASSした試行だけ。
  生成テストがビルドエラー等で全体を壊した試行では既存テストの結果も信用できないため使わない。
- buggy 側でケースが取れない（逆パッチでビルドが壊れた等）ときは、`validate()` と同じく全体結果へ
  フォールバックする。逆パッチ自体が失敗した試行は `patch_failed` とする。
- `validation.strategy` が `reverse_patch_all` 等で逆パッチ対象がソース差分と異なる場合は同時判定しない。
- 同時判定できる試行が1つも無かった場合だけ、最後に worktree を `fix_ref` に戻し、生成テスト抜きで
  `validate()` と同じ検証を別途行う（セットアップは再実行しない）。

これにより、生成が1回目で成功する典型的なケースでは、テスト実行が既存テスト2回＋生成テスト2回の
計4回から2回に減り、環境セットアップも1回で済む。

`existing_diff` を渡すのは collect 経路（`TestGenerator.process(with_existing=True)`）だけ。
生成可否の判定で除外された（`not_testable`）・判定に失敗した（`error`）レコードは生成しないが、
既存テストの検証だけは `validate()` で行う。generate-tests 経路では既存テストは検証し直さない
（`bp collect` 時の結果を残す）。

### 6.3.2 生成テストの差分の検査（`core/test_lint.py`）

buggy:FAIL / fix:PASS を満たしていても再現テストとして不適切な生成物がある。2026-12-07 に confirmed の
生成テスト 259 件を読んで調べたところ、既存テストの削除・書き換え、ソースファイルを `include_str!` で読んで
文字列を検査するもの、テストの中から `cargo test` / `cargo run --example` / `compile_example` を起動する
ものが見つかった。実行結果では区別できないので、`_judge_attempt` はテストを流す前に差分を検査し
（`lint_generated_test`）、違反があれば `reason=lint` で棄却して、違反の内容をフィードバックとして次の試行に渡す。

| 検査 | 内容 |
|---|---|
| 既存行の削除・書き換え | 変更したテストファイルの差分で、"-" の行と同じ内容の "+" の行が無いもの（空白だけの書き換えも含む。空行と、git diff の行の対応づけでずれただけの行は除く） |
| ファイルの削除 | `git status` で削除になっているファイル |
| テスト以外のファイルの変更 | `test_patterns` に一致しないファイルの作成・変更。ビルドツールが書き換える生成物（`LanguageAdapter.generated_artifact_paths`。Rust は `Cargo.lock`）は除く |
| 作業の残骸 | `*.orig` / `*.rej` / `*.bak` / `*.new` / `*.old` / `*.tmp` / `*.swp` / `*~` の追加 |
| 言語ごとの禁止構文 | 追加行に対する正規表現（`LanguageAdapter.forbidden_test_constructs`）。Rust: `src/**.rs` を `include_str!` / `read_to_string` 等で読む、`env!("CARGO")` / `Command::new("cargo")` / `compile_example` / `escargot` でテストの中から cargo を起動する |

生成プロンプトにも同じ禁止事項を書いてある（既存行は一切変えず追加だけにする、ソースを読んで文字列を検査しない、
ビルドツールを起動しない、修正の付随的な細部ではなくバグそのものを検査する）。既存テストの関数を分割して
間に差し込む（追加行だけで構造を変える）ような変更は検出できない。

### 6.3.3 追加の feature（`language.optional_features`）

上記の入れ子の cargo 起動・ソースの文字列検査の多くは、修正したコードが既定では無効な Cargo feature の裏に
あった（clap_complete の `unstable-dynamic`、clap の `wrap_help`、toml_edit の `easy` 等）。テストコマンドが
その feature を有効にしないので、LLM は feature つきのビルドをテストの中から起動して回避していた。

`language.optional_features` に feature を並べると、Rust アダプタ（`apply_optional_features`）が
`cargo metadata --no-deps` でそのコミットのワークスペースを調べ、**存在する feature だけ** `--features` に足す。
feature は時期によって増減・改名されるため、存在しないものを渡して cargo がエラーで止まるのを避ける。
"pkg/feat" はメンバー pkg の feature、"feat" はルートのパッケージの feature（ルートが仮想マニフェストなら
feat を持つ全メンバー）。テストの実行ごとに求めるので、修正で feature が増減しても fix 状態・バグ状態
それぞれで正しいコマンドになる。LLM にはこの補ったコマンドを伝える。

### 6.3.4 生成テストのレビュー（`llm.review_tests`）

6.3.2節の検査は差分の形しか見ないため、テストの「意味」がおかしいものは通ってしまう。2026-12-07 のレビューでは、
次のようなテストが buggy:FAIL / fix:PASS を満たしたまま残っていた。
- 内部表現を見ているもの（Debug 出力に内部の型名が含まれるか、等）
- バグではなく付随的な変更を検査しているもの
- 期待メッセージの無い `#[should_panic]`
- 修正がそもそも仕様変更・機能追加で、新しい振る舞いを固定しているだけのもの

`llm.review_tests: true` のとき、`_generation_loop` は機械的に確認できた（`_judge_attempt` が confirmed を返した）
生成テストを `LLMAdapter.review_test(task, TestReviewRequest)` でレビューさせる。

- **入力:** Issue/PR、ソース差分、生成テストの差分、バグ状態で失敗したケース名、その失敗出力の抜粋
  （`_failure_excerpt`。cargo test の `---- <name> stdout ----` ブロック）。
- **出力:** `{acceptable, problems, explanation, feedback}`。`problems` は `REVIEW_PROBLEMS` から選ぶ。

| problems | 意味 |
|---|---|
| `not_the_bug` | 報告された欠陥ではなく、同じ差分にある別の・付随的な変更や別の経路を検査している |
| `implementation_detail` | 観測できる振る舞いではなく内部（Debug 出力・内部名・ソースの文字列・修正の仕組み）を見ている。見えない違い（コンパイル時の違い等）を実行時に見せるためだけの作為的な構成も含む |
| `weak_assertion` | 期待メッセージの無い should_panic / `is_err()` 等、無関係な理由でも成否が変わる。修正後のコードが panic することを確かめているだけのもの |
| `nondeterministic` | 実時間・乱数・ハッシュ順・スケジューリング・実行環境に依存する |
| `not_a_defect` | 修正がそもそも欠陥の修正ではない（機能追加・意図的な仕様変更・文言変更・リファクタ・性能改善） |
| `other` | その他 |

- **採用:** `GeneratedTestInfo.review` に結果を残して confirmed にする。
- **不採用:** その試行を `reason=review` として扱い、worktree をリセットして、レビューの指摘（problems・explanation・feedback）を
  フィードバックに次の試行へ進む。不採用にしたレビューは `GenerationInfo.rejected_reviews` に残す
  （試行上限に達して failed になっても残る）。
- **`not_a_defect` のとき:** テストを書き直しても解決しないので、残りの試行を使わずに打ち切る（generation=failed）。
- **レビュー自体が失敗したとき**（タイムアウト・応答の解釈不能）: 確認済みのテストを捨てずに採用する（`review=None`、警告を出す）。

レビューはツールを与えない `claude -p --json-schema` で行う（生成可否の判定・バグ判定と同じ）。モデルは
`claude_code.review_model`、空なら `generate_model`。`bp stats` の `[Generated test review]` に、レビューを経て
採用・断念したレコード数と、不採用にした指摘の内訳が出る。

### 6.4 `TestGenerator`（オーケストレーター）

`core/test_generator.py` の `TestGenerator`。試行ループ自体は 6.3 の
`Validator.validate_with_generated_test()` に内包されるため、`TestGenerator` は1レコード分の
判定・生成・結果の書き込み（`process`）と、bp generate-tests 用の一括処理（`run`）に専念する薄い層になる。

```
TestGenerator.process(repo_path, record, with_existing, route) -> generation.status
    task = build_task(record)  # 6.2節
    screening（llm.screening かつ未判定なら）
        失敗       → (with_existing なら validate()) ; generation=error
        再現不可能 → (with_existing なら validate()) ; generation=not_testable
    result = validator.validate_with_generated_test(
        ..., existing_diff=record.fix.diff if with_existing else None,
    )
    if with_existing: record.validation = result.existing_validation
    if result.confirmed:
        record.reproduction.generated_test = result.generated_test
        record.validation.status = LLM_VALID（既存テストで VALID ならそのまま）
    record.reproduction.generation = GenerationInfo(status, attempts, detail, provider, attempted_at, route)
    # 保存はしない（collect 経路では Collector が、generate-tests 経路では run が保存する）

TestGenerator.run(repo_path, records, screen_only, retry_failed)   # bp generate-tests
  for each record:
    attach_existing_test(record)              # 既存レコードへの existing_test 補完
    if not is_candidate(record, retry_failed): continue
    process(repo_path, record, with_existing=False, route="generate-tests")
    storage.save(record)
```

`Collector._finish_record` は、fix_checks で除外されず、バグ判定で `not_bug` にもならなかった
レコードについて、`generates_on_collect(project)`（`llm.enabled` かつ `llm.generate_on_collect` かつ
`validation.enabled`）なら `process(with_existing=True, route="collect")` を、そうでなければ従来どおり
`validator.validate()` を呼ぶ。LLMアダプタはバグ判定（`llm.classify_bugs`）と共有する。

## 7. 設定ファイル拡張

プロジェクトYAML（例: `clap.yaml`）に対応する新ブロック（既存の `validation:` と同じ階層）。

```yaml
llm:
  enabled: false
  generate_on_collect: true     # true: bp collect 内で生成（既存テストと同時に検証）/ false: 後から bp generate-tests
  provider: claude_code         # LLMAdapter の実装選択。既定は claude_code
  max_attempts: 3
  max_context_chars: 20000      # プロンプトに埋め込むコンテキストの文字数上限

  # provider: claude_code のときのみ参照
  claude_code:
    command: "claude"           # PATH上のclaudeコマンド名、またはフルパス
    allowed_tools: "Read,Grep,Glob,Write,Edit"  # Bash(test_command) は実行時に動的に追加
    timeout: 600

  # provider: anthropic_api / openai_api のときのみ参照（将来実装）
  # model: "claude-sonnet-5"
  # api_key_env: "ANTHROPIC_API_KEY"
```

`provider` を切り替えるだけで `AnthropicAPIAdapter` / `OpenAIAdapter`（6.1.3節、将来実装）にも
差し替えられるようにする。`ProjectConfig` に `LLMConfig` dataclass を追加し、`ValidationConfig` と
同様 `_from_dict` でパースする。`provider` ごとの固有設定（`claude_code:` ブロック等）は
`LLMConfig` 内にネストしたサブdataclassとして持たせ、未対応providerの設定は無視する。

## 8. CLI仕様: `bp generate-tests`

既存の `collect` / `stats` と同じ `click` グループ配下のサブコマンドとして追加する。

```
bp generate-tests [options]
```

| オプション | 説明 |
|---|---|
| `--project PATH` / `-p` | プロジェクトYAML（`llm:` ブロックを含む。**必須**） |
| `--tracker PREFIX` | トラッカーURLの前方一致で絞り込み（省略時はプロジェクトの`tracker_url`） |
| `--status STATUS` | 対象とする現在の `validation.status` でさらに絞り込む（省略時は絞り込まない。候補の母集合自体は`is_candidate()`が`invalid`/`skipped`/`setup_failed`/`patch_failed`/`timeout`/`error`に自動で限定する） |
| `--bug-id ID` | 対象を特定のバグIDに限定（複数指定可） |
| `--limit N` | 処理する候補レコード数の上限 |
| `--max-attempts N` | `llm.max_attempts` を上書き |
| `--screen-only` | 生成可否の事前判定（3.1節）だけを行い、テスト生成はしない（`llm.screening: true` が必要） |
| `--rescreen` | 選択したレコードの既存の判定結果を無視して、LLMに再判定させる（`llm.screening: true` が必要） |
| `--retry-failed` | 前回の生成が試行上限に達して `generation.status=failed` になったレコードも対象にする |
| `--prompt-style STYLE` | `llm.claude_code.prompt_style`（`single` / `contrast`）を上書き |
| `--regenerate` | 今の `prompt_style` とは別の形式で生成したレコードを、今の形式で生成し直す（下記） |
| `--dry-run` | 候補の一覧のみ表示し、LLM呼び出し（`claude` CLI 起動）は行わない |

生成を試みた結果は `reproduction.generation` に永続化される。`failed` は既定では再挑戦せず
（`--retry-failed` で再挑戦）、`error`（判定失敗・セットアップ失敗等）は毎回再挑戦する。

生成に使ったプロンプトの形式は `generated_test.prompt_style` と `generation.prompt_style` に記録する
（記録の無い旧データは `single`）。`--regenerate` を付けると、対象は次のレコードに変わる。

- 確認済みの生成テストを別の形式で作ったもの、と別の形式で試して `failed` になったもの。まだ生成していない
  レコードと、別の形式での `error` は含めない
- 今の形式で試して `failed` になったものは `--retry-failed` を付けたときだけ、`error` になったものは毎回対象にする
- 確認済みのレコードは、生成し直しに成功したら新しいテストで置き換え、元のテストで測った `coverage` /
  `mutation` を捨てる（`bp coverage` / `bp mutation` で測り直す）。失敗したら元のテストと測定結果を残し、
  `generation` にだけ失敗を記録する。途中で止めても同じコマンドで続きから再開できる

```bash
bp generate-tests --project clap.yaml --prompt-style contrast --regenerate --dry-run
```

`claude -p` がログインの期限切れ・認証失敗（`Failed to authenticate`、`Invalid API key`、`Please run /login` 等）を
返したら、LLM をまったく使えないので、レコードごとの失敗として記録せずに `bp generate-tests` / `bp collect` の実行全体を
止める（`LLMUnavailableError`）。処理中のレコードは保存しないので、ログインし直して同じコマンドを実行すれば続きから再開できる。

### 出力例

実際の出力（`bug_prospector/cli/main.py` の `generate_tests` / `TestGenerator.run`）:

```
5 candidate record(s) found (fix has no accompanying test, not yet confirmed).
  github-clap-rs-clap-707  (validation=setup_failed)
  github-clap-rs-clap-901  (validation=invalid)
  ...

Generating reproduction tests for 5 candidate record(s)...
  [github-clap-rs-clap-901] generated test confirmed (2 attempt(s))
  [github-clap-rs-clap-707] failed after 3 attempt(s), skipping

Generated: 1 confirmed  |  1 failed
```

`collect` の `Collected: N new | N skipped | N failed` に寄せた要約スタイルだが、`skipped`
（候補にすらならなかった件数）は要約行には出さず、冒頭の候補一覧でのみ分かる。

## 9. `bp stats` への反映

`[Validation status]` の内訳表示に `llm_valid` が自然に乗る（`val_counts` は `r.validation.status` を
そのまま集計しているため、ステータス定数を追加するだけで追加改修なく表示される）。
加えて、「確認済みバグのうちどれだけがプロジェクト自身のテストによるものか／LLM合成によるものか」を
一目で見られるよう、`[Test cases]` セクションに次の行を追加する。

```
[Validation status]
  valid                                   120  ( 45.0%)  #########
  llm_valid                                38  ( 14.3%)  ###
  invalid                                   ...
```

## 10. 安全性・コスト制御

### 10.1 Claude Code（`-p`）の権限スコープ

Claude Code は `-p`（非対話）モードでも Read/Write/Edit/Bash 等のツールを使う。対話モードと違い
その場で人間が承認できないため、ヘッドレス実行では事前にツール許可を与える必要がある。
本設計では `--dangerously-skip-permissions` のような全面許可オプションは使わない方針とする。

**`--allowedTools` だけでは worktree 外への書き込みを防げないことを実機（claude-code 2.1.290）で
確認した。** `--allowedTools "Write"` のようにツール名を許可するだけだと、Writeツール自体は
cwd外の任意パスにも書き込めてしまう（実際に `cwd` の親ディレクトリへの書き込みに成功することを
確認した）。worktree への閉じ込めには `--restricted` フラグが必須で、これを付けると
Read/Write/Edit 等のファイル系ツールが cwd（と `--add-dir` で追加したディレクトリ）配下に
確認済みで制限される。`--restricted` は同時に Bash 等のコード実行系ツールを一旦すべて取り除くため、
テスト実行に使う分だけ `--tools` で明示的に戻す。

本設計では次の組み合わせを採用する（6.1.1節）:

- `cwd` は常に使い捨ての worktree とし、本体リポジトリやホームディレクトリには
  Claude Code のカレントディレクトリを向けない。
- `--restricted` を付け、ファイル系ツールを worktree 配下に閉じ込める。
- `--tools "Read,Grep,Glob,Write,Edit,Bash"` でツール一覧を明示し（`--tools` は追加ではなく
  「利用可能なツールの完全なリスト」の指定なので、`--tools "Bash"` だけだとファイル系ツールが
  使えなくなりテストファイルを書けない。claude-code 2.1.317 で確認）、`--allowedTools` で
  `Read,Grep,Glob,Write,Edit,Bash(<test_commandの先頭トークン> *)` のみを自動承認する。
  任意コマンド実行・ネットワークアクセス・git操作（push/commit等）は許可しない。
- `--permission-prompts none` を付け、スコープ外の呼び出しは（人間の承認を待たず）自動拒否させる。

これにより、万一 LLM が意図しない／悪意に近い出力をしても、影響範囲は使い捨て worktree 内の
ファイルシステム操作とテストコマンド実行に限定される。

### 10.2 一般

- **実行環境**: 生成されたテストコードは信頼できない入力として扱う。実行は常に使い捨ての worktree
  （既存の `Validator` の一時/永続 worktree 機構）の中で行い、開発者の作業コピーには一切触れない。
  `LanguageConfig.test_timeout` を上限として機能させる（既存の仕組みをそのまま適用）。
- **将来課題**: 現状の `subprocess.run(..., shell=True)` ベースのテスト実行自体（Claude Code 経由でない、
  通常の `Validator._run_tests`）はネットワーク／ファイルシステムへのアクセスを制限しない。
  利用規模が拡大する場合はコンテナ等でのサンドボックス実行を追加検討する
  （v1ではスコープ外とし、ドキュメントで明示するに留める）。
- **生成物の扱い**: 生成テストのソースは `BugRecord.reproduction.generated_test.source_code` として
  `dataset.db` にのみ保存し、元リポジトリへの自動コミット・push は行わない
  （実装注記: 別ファイルへの書き出しは行っていない）。
- **コスト**: `bp collect` から独立したオプトインコマンドとし、`--dry-run` で事前に候補件数を
  確認できるようにする。`--limit` / `--status` / `--tracker` / `--bug-id` による絞り込みで
  実験規模を制御する（`bp delete` の既存フィルタ設計と一貫させる）。
- **冪等性**: 既に `confirmed=True` のレコードは再実行時に自動スキップする。試行上限に達した
  （`generation.status=failed`）レコードも既定ではスキップし、`--retry-failed` で再挑戦する（8節参照）。
  `bp collect` 内で生成する経路では、同じレコードは再収集されないため生成も1回だけになる
  （失敗したものは `bp generate-tests --retry-failed` で再挑戦できる）。

## 11. リスク・オープン課題

- **偽陽性**: 生成テストが「本当にそのバグを捉えている」のではなく、たまたま環境差・実行順序依存・
  flaky な挙動で buggy:FAIL / fix:PASS になっているだけの可能性がある。対策として、
  fix/buggy 双方の状態で生成テストを複数回（例: 3回）実行し、結果が安定していることを
  confirmed の条件に加えることを検討する。また `llm_valid` を `valid` と統合せず区別し続けることで、
  データセット利用者が信頼度の違いを踏まえて扱えるようにする。
- **コスト**: 1レコードあたり「LLM呼び出し × 試行回数 × (fix/buggy 各1回のビルド＋テスト実行)」が発生する。
  特に Rust/Java はビルドコストが高く、`setup_commands`（`cargo build` 等）の再実行コストが支配的になりうる。
  永続 worktree の再利用（既存機構）やインクリメンタルビルドの活用で緩和する。
- **出自の透明性**: 生成テストは元プロジェクトの成果物ではなく合成物である。`GeneratedTestInfo.model` /
  `.confirmed` と `validation.status == "llm_valid"` によって、データセットのどのレコードが
  合成テストに依存しているかを常に判別可能にしておく。

## 12. 段階的実装計画

1. `GeneratedTestInfo` モデル（`provider` フィールド含む）と `llm_valid` ステータス定数を追加する
   （挙動はまだ変えない）。
2. `LLMAdapter` ABC / `TestGenerationTask` と、既定実装 `ClaudeCodeAdapter`（`claude -p` 呼び出し、
   10.1節の権限スコープ）、コンテキスト組み立てを実装する
   （検証ループなし。生成結果をログ出力して目視確認できる段階に留める）。
3. `Validator.validate_with_generated_test()` と再試行・フィードバックループを実装する
   （`ClaudeCodeAdapter` で動作確認）。
4. `bp generate-tests` CLIコマンドと `bp stats` の内訳表示更新を実装する。
5. （フォローアップ、任意）`AnthropicAPIAdapter` / `OpenAIAdapter`（6.1.3節）を追加し、
   `llm.provider` 切り替えで他のLLM/APIも使えることを確認する。
6. （フォローアップ）利用規模の拡大に応じたサンドボックス実行の強化を検討する。
