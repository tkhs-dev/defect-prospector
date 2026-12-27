from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Sub-configs
# ---------------------------------------------------------------------------

@dataclass
class TrackerAuth:
    token: str = ""


@dataclass
class SearchConfig:
    """課題管理システムでの検索条件。"""
    labels: list[str] = field(default_factory=lambda: ["bug"])
    state: str = "closed"
    limit: int | None = None
    since: str | None = None
    until: str | None = None
    # True の場合、マージ済みPRが紐付いていないIssueはスキップする
    require_pr: bool = True
    # True: Issue に言及しただけのPR（"Fixes #N" 等で修正を明言せず、Issue を閉じたコミットでもない）も
    # 修正として採る。既定は False（doc/collection-quality-fix.md 4.10節）
    accept_mentioned_prs: bool = False


@dataclass
class LanguageConfig:
    """言語・テスト実行設定。"""
    type: str = "python"
    # テストファイルと判定するパターン（split_diff で使用）
    test_patterns: list[str] = field(default_factory=lambda: [
        "tests/**", "test/**", "test_*.py", "*_test.py",
    ])
    # テスト実行前に一度だけ走らせる環境セットアップコマンド
    setup_commands: list[str] = field(default_factory=list)
    # テスト実行コマンド
    test_command: str = "pytest --tb=short -q"
    # テスト実行タイムアウト（秒）
    test_timeout: int = 120
    # setup_commands（と依存のピン留め）の1コマンドあたりのタイムアウト（秒）
    setup_timeout: int = 300
    # true: 言語アダプタがテストコマンドを補う（Rust: cargo test に --workspace / --no-fail-fast）
    normalize_test_command: bool = True
    # テスト実行前のビルド（Rust: cargo test --no-run）のタイムアウト（秒）。test_timeout とは別に数える
    build_timeout: int = 1800
    # テスト実行で有効にする追加の feature（Rust: cargo の feature。"pkg/feat" でメンバーを指定）。
    # そのコミットに存在するものだけ有効にする（存在しないものは黙って外す）。既定の feature では
    # コンパイルされないコードのバグを、生成テストが回り道（入れ子の cargo 起動等）せずに検証できるようにする
    optional_features: list[str] = field(default_factory=list)


@dataclass
class DependencyPinningConfig:
    """
    依存ライブラリを「そのコミットの時代」のバージョンに寄せる設定（既定で無効）。

    Cargo.lock 等をコミットしないプロジェクトでは、古いコミットでも依存が最新版に解決される。
    古いコードが最新の依存とは噛み合わず、バグとは無関係にビルドが壊れることがある
    （例: serde はルートの [patch.crates-io] でサードパーティ依存まで作業中の serde でビルドするため、
    2024年のコミットに2026年の trybuild / serde_json が解決されて型が食い違う）。

    有効にすると setup_commands の前に commands を実行する。commands が空なら言語アダプタの
    既定コマンド（LanguageAdapter.default_pinning_commands）を使う。Rust の既定は
    `cargo -Z direct-minimal-versions update`（nightly が必要）で、各依存を Cargo.toml が要求する
    最小バージョン＝そのコミットを書いた当時のバージョンに寄せる。

    ピン留めコマンドが失敗しても検証は続行する（通常の依存解決にフォールバックし、警告を出す）。
    nightly 未導入などで全件が setup_failed になるのを避けるため。
    """
    enabled: bool = False
    commands: list[str] = field(default_factory=list)


@dataclass
class ValidationConfig:
    """テストによるバグ検証設定。"""
    enabled: bool = False
    # "reverse_patch_source" : ソースファイルのみ逆パッチ（テストは保持）
    # "reverse_patch_all"    : 全ファイルを逆パッチ
    strategy: str = "reverse_patch_source"
    # True にするとテスト実行の全出力を dataset/test-logs/ に保存する
    save_test_output: bool = False
    # True にすると失敗したテストケース名をログに出力する
    show_failed_tests: bool = False
    # 依存を当時のバージョンに寄せる（既定で無効）
    dependency_pinning: DependencyPinningConfig = field(default_factory=DependencyPinningConfig)
    # true: バグ状態でテストがビルドできず実行されなかった場合も再現とみなす（同梱テスト・生成テストの両方）。
    # serde の derive マクロのように、コンパイルの成否そのものがバグであるプロジェクト向け。
    # false（既定）: 修正で追加されたAPIを使ったテスト等を再現とみなさない（buggy_build_failed / not_built）
    accept_build_failure: bool = False
    # フレーキーなテストを除くための実行回数。fix:PASS / バグ状態:FAIL のテストが見つかったときだけ、各状態で
    # 合計この回数まで実行し、毎回同じ結果だったテストだけを再現に数える。1 なら繰り返さない
    repeat: int = 3
    # 生成テストの前に流す fix 状態の実行（ベースライン）で、既存テストのケースのうち失敗した割合がこれを
    # 超えたら、環境が壊れているとみなして LLM を呼ばずに打ち切る（generation.status=error）。
    # 例: ツールチェーンの変化でテストの前提（テストバイナリの置き場所等）が崩れ、統合テストが全滅している。
    # 1.0 以上なら確認しない
    max_baseline_failure_ratio: float = 0.1
    # 使い回す worktree のビルド成果物（Rust: target/）がこの大きさ（GB）を超えたら、コミットを切り替える
    # ときに削除する。0 以下なら削除しない
    max_build_artifacts_gb: float = 30.0
    # データセットのあるファイルシステムの空きがこれ（GB）を下回ったら、レコードを処理する前に実行全体を
    # 止める。0 以下なら確認しない
    min_free_disk_gb: float = 10.0


@dataclass
class ClaudeCodeConfig:
    """provider: claude_code のときのみ参照する設定。"""
    command: str = "claude"  # PATH上のclaudeコマンド名、またはフルパス
    # claude -p に渡す --model の既定値。classify_model / generate_model が未設定のときに使う
    # フォールバック。全て空ならclaude側の既定モデル（モデル間比較実験用）
    model: str = ""
    # バグ判定（llm.classify_bugs）に使うモデル。空なら model を使う
    classify_model: str = ""
    # テスト生成・生成可否判定（llm.screening）に使うモデル。空なら model を使う
    generate_model: str = ""
    # 生成テストのレビュー（llm.review_tests）に使うモデル。空なら generate_model（それも空なら model）を使う
    review_model: str = ""
    # claude -p に渡す --allowedTools のうち、Bash(test_command) を除く固定部分
    allowed_tools: str = "Read,Grep,Glob,Write,Edit"
    timeout: int = 600
    # Rust向けのボトムアップ構築ガイダンス（RUG由来、doc/rug-integration-note.md）をプロンプトに付けるか。
    # false にすると「全コンテキストを渡して一発で書かせる」ワンショット形式になる（比較実験用）
    rust_bottom_up: bool = True
    # テスト生成プロンプトの「何を書くか」の部分（claude_code.PROMPT_STYLES）。
    # single: 再現テストを1つ書かせる。contrast: 再現ケースに加え、修正した条件の反対側・境界を確かめる
    # 対照ケースも書かせ、出力を厳密に比べさせる（experiments/prompt-comparison/）
    prompt_style: str = "single"


@dataclass
class LLMConfig:
    """LLMによる再現テスト生成設定（doc/test-generation.md 参照）。"""
    enabled: bool = False
    provider: str = "claude_code"
    max_attempts: int = 3
    # プロンプトに埋め込むコンテキスト（Issue本文・diff等）1ブロックあたりの文字数上限
    max_context_chars: int = 20000
    # true（既定）: llm.enabled なら bp collect の中で、クローン→既存テスト検証と同じ流れで再現テストを
    # 生成し、既存テストと生成テストを同じテスト実行で検証する（validation.enabled も必要）。
    # false: bp collect は既存テストの検証だけ行い、テスト生成は後から bp generate-tests で別途行う
    # （この場合、既存テストと生成テストの検証は別々のテスト実行になる）
    generate_on_collect: bool = True
    # true: 生成前にLLMへ「テストで再現可能か」を尋ね、不可能と答えたレコードを生成対象から外す
    screening: bool = False
    # true: bp collect 時にLLMへ「バグ報告とその修正か」を尋ね、そうでないものは not_bug として
    # テスト検証せずに記録する（ラベルでバグを管理していないプロジェクト向け。llm.enabled とは独立）
    classify_bugs: bool = False
    # true: buggy:FAIL / fix:PASS を確認できた生成テストを、LLMに「バグの再現テストとして自然か」レビューさせ、
    # 不自然と判定されたものは採用せず、指摘をフィードバックして作り直させる（doc/test-generation.md 6.3.4節）
    review_tests: bool = False
    claude_code: ClaudeCodeConfig = field(default_factory=ClaudeCodeConfig)


@dataclass
class CoverageConfig:
    """生成テストの LLVM カバレッジ計測（bp coverage、doc/coverage.md）。現状は Rust のみ。"""
    # llvm-profdata / llvm-cov のあるディレクトリ。空なら worktree で使われるツールチェインの
    # sysroot（rustup の llvm-tools コンポーネント）から探す。プロファイルの形式はツールチェインの LLVM の
    # 版に合わせる必要があるため、PATH 上の llvm-cov は使わない
    llvm_tools_dir: str = ""
    # true: ツールチェインに llvm-tools が無ければ `rustup component add llvm-tools-preview` で入れる
    install_llvm_tools: bool = True
    # 計装ビルドの出力先（worktree からの相対）。通常のテストのビルドキャッシュと分け、互いに作り直させない。
    # target/ の下に置くと validation.max_build_artifacts_gb の削除対象にも入る
    target_dir: str = "target/bp-coverage"
    # true: 計測結果を <dataset-dir>/coverage/<project_id>/<bug_id>/*.lcov にも保存する（ワークスペースのソースのみ）
    save_lcov: bool = True


@dataclass
class MutationConfig:
    """生成テストの、修正行と変更関数に限ったミューテーション解析（bp mutation、doc/mutation.md）。現状は Rust のみ。"""
    # 変異の生成に使う cargo-mutants の起動方法（`cargo install --locked cargo-mutants`）
    cargo_mutants: str = "cargo mutants"
    # true: 修正行を空白の違いを無視した差分（git diff -w）で求める。字下げだけ変わった行の変異を数えない
    ignore_whitespace: bool = True
    # 1レコードで調べる、修正行に掛かる変異の上限（0 で無制限）。超えたら、バグ ID を種にした乱数で max_mutants 件を選ぶ
    # （同じレコードなら毎回同じ変異になる）
    max_mutants: int = 60
    # 修正で変更した関数の、修正行以外の行の変異の上限（0 で無制限）。修正行の変異とは別に抽出する
    max_function_mutants: int = 60
    # 変異ごとのテスト実行の時間制限: 変異前の実行時間 × timeout_multiplier（最低 min_test_timeout 秒、
    # 最大 language.test_timeout）。超えたら timeout（検出とみなす）
    timeout_multiplier: float = 5.0
    min_test_timeout: int = 60
    # true: 結果（変異ごとの判定）を <dataset-dir>/mutation/<project_id>/<bug_id>/mutants.json にも保存する
    save_report: bool = True


# ---------------------------------------------------------------------------
# 修正の機械的な確認（doc/fix-checks.md）
# ---------------------------------------------------------------------------

# 各確認のモード
CHECK_OFF = "off"          # 実行しない
CHECK_RECORD = "record"    # 実行して結果を BugRecord.fix_checks に記録するだけ
CHECK_EXCLUDE = "exclude"  # 記録したうえで、確認に落ちたレコードを fix_rejected として検証対象から外す
CHECK_MODES = (CHECK_OFF, CHECK_RECORD, CHECK_EXCLUDE)

FIX_CHECK_NAMES = ("revert", "follow_up_fix", "release", "ci")


@dataclass
class FixCheckConfig:
    """修正の機械的な確認の設定。各値は off / record / exclude。"""
    revert: str = CHECK_OFF          # 後続のコミットでリバートされていないか
    follow_up_fix: str = CHECK_OFF   # 修正で追加した行が短期間のうちに書き換えられていないか
    follow_up_window_days: int = 30
    release: str = CHECK_OFF         # 修正コミットを含むタグ（リリース）があるか
    ci: str = CHECK_OFF              # 修正コミット（PRならPRのhead）のCIが失敗していないか

    def mode(self, name: str) -> str:
        return getattr(self, name)

    def any_enabled(self) -> bool:
        return any(self.mode(n) != CHECK_OFF for n in FIX_CHECK_NAMES)

    @classmethod
    def from_dict(cls, d: dict | None, base: FixCheckConfig | None = None) -> FixCheckConfig:
        """d のキーを base（省略時は既定値）に上書きして作る。収集元ごとの上書きに使う。"""
        cfg = FixCheckConfig(**vars(base)) if base else FixCheckConfig()
        for key, value in (d or {}).items():
            if key not in cls.__dataclass_fields__:
                raise ValueError(f"Unknown fix_checks key: {key!r}")
            if key in FIX_CHECK_NAMES:
                if value is True:
                    value = CHECK_RECORD
                elif value is False:
                    value = CHECK_OFF
                if value not in CHECK_MODES:
                    raise ValueError(f"fix_checks.{key} must be one of {CHECK_MODES}, got {value!r}")
            setattr(cfg, key, value)
        return cfg


# ---------------------------------------------------------------------------
# 収集元（doc/pr-collection.md）
# ---------------------------------------------------------------------------

# PR・直接コミット収集で「ソースの変更ではない」とみなすパス（これだけを変更する修正は除外）
DEFAULT_IGNORE_PATHS = [
    "*.md", "*.txt", "*.rst", "LICENSE*", "docs/**", "doc/**",
    ".github/**", ".gitignore", "*.yml", "*.yaml", "*.toml", "*.lock",
]


@dataclass
class IssueSourceConfig:
    """Issue起点の収集（検索条件は search: を使う）。"""
    enabled: bool = True
    fix_checks: FixCheckConfig = field(default_factory=FixCheckConfig)


@dataclass
class PullRequestSourceConfig:
    """PR起点の収集: Issueに紐付かないマージ済みPRを修正として扱う。"""
    enabled: bool = False
    labels: list[str] = field(default_factory=list)      # 空ならラベルで絞らない
    # タイトルがこれらの語（大文字小文字無視、単語単位）を含むものだけ候補にする。None なら絞らない
    title_keywords: list[str] | None = None
    # タイトルがこれらの語を含むものは除外する（title_keywords の後に適用）。None/空なら除外しない
    title_exclude_keywords: list[str] | None = None
    exclude_bots: bool = True
    # ソース差分（テスト以外）の行数（追加+削除）がこれを超えるものは除外。None なら上限なし
    max_source_lines: int | None = 2000
    ignore_paths: list[str] = field(default_factory=lambda: list(DEFAULT_IGNORE_PATHS))
    limit: int | None = None
    fix_checks: FixCheckConfig = field(default_factory=FixCheckConfig)
    # true（既定）: 独立したバグ報告が無いので、llm.classify_bugs によるバグ判定を必須にする
    # （doc/collection-quality-fix.md 4.1節）。false で外せるが、機能追加等が混入する
    require_classification: bool = True


@dataclass
class CommitSourceConfig:
    """直接コミットの収集: デフォルトブランチの first-parent 上の非マージコミットのうち、PRに属さないもの。"""
    enabled: bool = False
    title_keywords: list[str] | None = None
    # タイトル（コミット件名）がこれらの語を含むものは除外する（title_keywords の後に適用）。None/空なら除外しない
    title_exclude_keywords: list[str] | None = None
    exclude_bots: bool = True
    max_source_lines: int | None = 2000
    ignore_paths: list[str] = field(default_factory=lambda: list(DEFAULT_IGNORE_PATHS))
    # true: GitHub API でPRに属すると分かったコミットを除外する（squash/rebase で取り込まれたPR）
    exclude_pr_commits: bool = True
    limit: int | None = None
    fix_checks: FixCheckConfig = field(default_factory=FixCheckConfig)
    # PullRequestSourceConfig.require_classification と同じ
    require_classification: bool = True


@dataclass
class SourcesConfig:
    issues: IssueSourceConfig = field(default_factory=IssueSourceConfig)
    pull_requests: PullRequestSourceConfig = field(default_factory=PullRequestSourceConfig)
    commits: CommitSourceConfig = field(default_factory=CommitSourceConfig)


SOURCE_NAMES = ("issues", "pull_requests", "commits")


def _parse_sources(d: dict, default_checks: FixCheckConfig) -> SourcesConfig:
    def checks(sd: dict) -> FixCheckConfig:
        return FixCheckConfig.from_dict(sd.get("fix_checks"), base=default_checks)

    issues_d = d.get("issues", {}) or {}
    prs_d = d.get("pull_requests", {}) or {}
    commits_d = d.get("commits", {}) or {}
    prs_default = PullRequestSourceConfig()
    commits_default = CommitSourceConfig()
    return SourcesConfig(
        issues=IssueSourceConfig(
            enabled=issues_d.get("enabled", True),
            fix_checks=checks(issues_d),
        ),
        pull_requests=PullRequestSourceConfig(
            enabled=prs_d.get("enabled", False),
            labels=prs_d.get("labels", []) or [],
            title_keywords=prs_d.get("title_keywords"),
            title_exclude_keywords=prs_d.get("title_exclude_keywords"),
            exclude_bots=prs_d.get("exclude_bots", True),
            max_source_lines=prs_d.get("max_source_lines", prs_default.max_source_lines),
            ignore_paths=prs_d.get("ignore_paths", prs_default.ignore_paths),
            limit=prs_d.get("limit"),
            fix_checks=checks(prs_d),
            require_classification=prs_d.get("require_classification", True),
        ),
        commits=CommitSourceConfig(
            enabled=commits_d.get("enabled", False),
            title_keywords=commits_d.get("title_keywords"),
            title_exclude_keywords=commits_d.get("title_exclude_keywords"),
            exclude_bots=commits_d.get("exclude_bots", True),
            max_source_lines=commits_d.get("max_source_lines", commits_default.max_source_lines),
            ignore_paths=commits_d.get("ignore_paths", commits_default.ignore_paths),
            exclude_pr_commits=commits_d.get("exclude_pr_commits", True),
            limit=commits_d.get("limit"),
            fix_checks=checks(commits_d),
            require_classification=commits_d.get("require_classification", True),
        ),
    )


# ---------------------------------------------------------------------------
# Top-level project config
# ---------------------------------------------------------------------------

@dataclass
class ProjectConfig:
    """1プロジェクト分の収集設定。"""
    project_id: str
    repo_url: str
    tracker_url: str
    tracker_type: str = "github"
    vcs_type: str = "git"
    tracker_auth: TrackerAuth = field(default_factory=TrackerAuth)
    search: SearchConfig = field(default_factory=SearchConfig)
    language: LanguageConfig = field(default_factory=LanguageConfig)
    validation: ValidationConfig = field(default_factory=ValidationConfig)
    llm: LLMConfig = field(default_factory=LLMConfig)
    coverage: CoverageConfig = field(default_factory=CoverageConfig)
    mutation: MutationConfig = field(default_factory=MutationConfig)
    # 修正の機械的な確認の既定値（sources.<source>.fix_checks で収集元ごとに上書き済みの値が sources に入る）
    fix_checks: FixCheckConfig = field(default_factory=FixCheckConfig)
    sources: SourcesConfig = field(default_factory=SourcesConfig)

    @classmethod
    def from_file(cls, path: Path) -> ProjectConfig:
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        return cls._from_dict(data)

    @classmethod
    def _from_dict(cls, d: dict) -> ProjectConfig:
        tracker_auth = TrackerAuth(
            token=_env(d.get("tracker", {}).get("auth", {}).get("token", ""))
        )
        search_d = d.get("search", {})
        lang_d = d.get("language", {})
        val_d = d.get("validation", {})
        llm_d = d.get("llm", {})

        search = SearchConfig(
            labels=search_d.get("labels", ["bug"]),
            state=search_d.get("state", "closed"),
            limit=search_d.get("limit"),
            since=search_d.get("since"),
            until=search_d.get("until"),
            require_pr=search_d.get("require_pr", True),
            accept_mentioned_prs=search_d.get("accept_mentioned_prs", False),
        )
        language = LanguageConfig(
            type=lang_d.get("type", "python"),
            test_patterns=lang_d.get("test_patterns", LanguageConfig.__dataclass_fields__["test_patterns"].default_factory()),  # type: ignore[misc]
            setup_commands=lang_d.get("setup_commands", []),
            test_command=lang_d.get("test_command", "pytest --tb=short -q"),
            test_timeout=lang_d.get("test_timeout", 120),
            setup_timeout=lang_d.get("setup_timeout", 300),
            normalize_test_command=lang_d.get("normalize_test_command", True),
            build_timeout=lang_d.get("build_timeout", 1800),
            optional_features=lang_d.get("optional_features") or [],
        )
        pin_d = val_d.get("dependency_pinning", {}) or {}
        validation = ValidationConfig(
            enabled=val_d.get("enabled", False),
            strategy=val_d.get("strategy", "reverse_patch_source"),
            save_test_output=val_d.get("save_test_output", False),
            show_failed_tests=val_d.get("show_failed_tests", False),
            dependency_pinning=DependencyPinningConfig(
                enabled=pin_d.get("enabled", False),
                commands=pin_d.get("commands", []),
            ),
            accept_build_failure=val_d.get("accept_build_failure", False),
            repeat=val_d.get("repeat", 3),
            max_baseline_failure_ratio=val_d.get("max_baseline_failure_ratio", 0.1),
            max_build_artifacts_gb=val_d.get("max_build_artifacts_gb", 30.0),
            min_free_disk_gb=val_d.get("min_free_disk_gb", 10.0),
        )
        claude_code_d = llm_d.get("claude_code", {})
        llm = LLMConfig(
            enabled=llm_d.get("enabled", False),
            provider=llm_d.get("provider", "claude_code"),
            max_attempts=llm_d.get("max_attempts", 3),
            max_context_chars=llm_d.get("max_context_chars", 20000),
            generate_on_collect=llm_d.get("generate_on_collect", True),
            screening=llm_d.get("screening", False),
            classify_bugs=llm_d.get("classify_bugs", False),
            review_tests=llm_d.get("review_tests", False),
            claude_code=ClaudeCodeConfig(
                command=claude_code_d.get("command", "claude"),
                model=claude_code_d.get("model", ""),
                classify_model=claude_code_d.get("classify_model", ""),
                generate_model=claude_code_d.get("generate_model", ""),
                review_model=claude_code_d.get("review_model", ""),
                allowed_tools=claude_code_d.get("allowed_tools", "Read,Grep,Glob,Write,Edit"),
                timeout=claude_code_d.get("timeout", 600),
                rust_bottom_up=claude_code_d.get("rust_bottom_up", True),
                prompt_style=claude_code_d.get("prompt_style", "single"),
            ),
        )

        if llm.claude_code.prompt_style not in ("single", "contrast"):
            raise ValueError(
                f"llm.claude_code.prompt_style must be 'single' or 'contrast': {llm.claude_code.prompt_style!r}"
            )

        cov_d = d.get("coverage", {}) or {}
        unknown = set(cov_d) - set(CoverageConfig.__dataclass_fields__)
        if unknown:
            raise ValueError(f"Unknown coverage key(s): {', '.join(sorted(unknown))}")
        coverage = CoverageConfig(**cov_d)

        mut_d = d.get("mutation", {}) or {}
        unknown = set(mut_d) - set(MutationConfig.__dataclass_fields__)
        if unknown:
            raise ValueError(f"Unknown mutation key(s): {', '.join(sorted(unknown))}")
        mutation = MutationConfig(**mut_d)

        fix_checks = FixCheckConfig.from_dict(d.get("fix_checks"))
        sources = _parse_sources(d.get("sources", {}) or {}, fix_checks)

        tracker_d = d.get("tracker", {})
        project = cls(
            project_id=d.get("project_id", ""),
            repo_url=d.get("repo", {}).get("url", "") or d.get("repo_url", ""),
            tracker_url=tracker_d.get("url", "") or d.get("tracker_url", ""),
            tracker_type=tracker_d.get("type", "github"),
            vcs_type=d.get("repo", {}).get("vcs_type", "git"),
            tracker_auth=tracker_auth,
            search=search,
            language=language,
            validation=validation,
            llm=llm,
            coverage=coverage,
            mutation=mutation,
            fix_checks=fix_checks,
            sources=sources,
        )
        project.check()
        return project

    def check(self) -> None:
        """
        設定の組み合わせを検査する。独立したバグ報告を持たない収集元（PR起点・直接コミット）を
        バグ判定なしで有効にしていればエラーにする（doc/collection-quality-fix.md 4.1節）。
        """
        for name in ("pull_requests", "commits"):
            src = getattr(self.sources, name)
            if not src.enabled or self.llm.classify_bugs:
                continue
            if src.require_classification:
                raise ValueError(
                    f"sources.{name} is enabled without llm.classify_bugs: true. Merged changes without an "
                    "independent bug report include features and refactorings, so each one must be classified. "
                    f"Set llm.classify_bugs: true (or sources.{name}.require_classification: false to opt out)."
                )
            logger.warning(
                f"sources.{name} is enabled without bug classification; non-bug changes will be collected"
            )


def _env(value: str) -> str:
    if isinstance(value, str) and value.startswith("${") and value.endswith("}"):
        return os.environ.get(value[2:-1], "")
    return value or ""
