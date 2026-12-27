from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from .environment import EnvironmentInfo
from .issue import IssueInfo


# ---------------------------------------------------------------------------
# テストケース単体の結果
# ---------------------------------------------------------------------------

@dataclass
class TestCaseResult:
    name: str
    passed: bool
    duration_seconds: float | None = None
    message: str | None = None  # 失敗メッセージ
    # テスト対象（テストバイナリ等）。別の対象にある同名テストを区別する（doc/collection-quality-fix.md 4.6節）
    target: str = ""

    @property
    def key(self) -> str:
        """判定に使う識別子。テスト対象が分かれば "<target>::<name>"。"""
        return f"{self.target}::{self.name}" if self.target else self.name

    @classmethod
    def from_dict(cls, d: dict) -> TestCaseResult:
        return cls(
            name=d["name"],
            passed=d["passed"],
            duration_seconds=d.get("duration_seconds"),
            message=d.get("message"),
            target=d.get("target", ""),
        )


# ---------------------------------------------------------------------------
# PR情報
# ---------------------------------------------------------------------------

@dataclass
class PRInfo:
    pr_number: int
    pr_url: str
    title: str
    merge_commit: str   # merge commit SHA (= fix_commit)
    head_sha: str = ""  # PRブランチ先頭のSHA（CI結果の確認に使う。不明なら空）
    # PR起点の収集で判定したマージ方式（merge / squash / rebase）。Issue起点では空
    merge_method: str = ""

    @classmethod
    def from_dict(cls, d: dict) -> PRInfo:
        return cls(
            pr_number=d["pr_number"],
            pr_url=d["pr_url"],
            title=d["title"],
            merge_commit=d["merge_commit"],
            head_sha=d.get("head_sha", ""),
            merge_method=d.get("merge_method", ""),
        )


# ---------------------------------------------------------------------------
# テスト実行結果
# ---------------------------------------------------------------------------

@dataclass
class BuildResult:
    """テスト実行前のビルド（language.build_timeout の範囲。doc/collection-quality-fix.md 4.3節）。"""
    succeeded: bool
    timed_out: bool = False
    duration_seconds: float = 0.0
    # ビルドに失敗したターゲット（例: 'serde_test_suite (test "regression")'）
    failed_targets: list[str] = field(default_factory=list)
    detail: str = ""          # 失敗時の出力の末尾

    @classmethod
    def from_dict(cls, d: dict) -> BuildResult:
        return cls(
            succeeded=d["succeeded"], timed_out=d.get("timed_out", False),
            duration_seconds=d.get("duration_seconds", 0.0),
            failed_targets=d.get("failed_targets", []), detail=d.get("detail", ""),
        )


@dataclass
class TestRunResult:
    passed: bool
    exit_code: int
    # 標準出力と標準エラーをまとめた出力（テスト対象の見出しと結果の行の順序を保つため。stderr は通常空）
    stdout: str = ""
    stderr: str = ""
    duration_seconds: float = 0.0           # テスト実行（ビルドを除く）の時間
    test_cases: list[TestCaseResult] = field(default_factory=list)
    timed_out: bool = False   # test_timeout を超えて打ち切られた（出力は残らない）
    command: str = ""         # 実際に実行したテストコマンド（言語アダプタが補ったもの）
    build: BuildResult | None = None   # 事前ビルドの結果（ビルドしない言語では None）

    @property
    def failed_tests(self) -> list[str]:
        return [tc.key for tc in self.test_cases if not tc.passed]

    @property
    def build_failed(self) -> bool:
        return self.build is not None and not self.build.succeeded

    @classmethod
    def from_dict(cls, d: dict) -> TestRunResult:
        return cls(
            passed=d["passed"],
            exit_code=d["exit_code"],
            stdout=d.get("stdout", ""),
            stderr=d.get("stderr", ""),
            duration_seconds=d.get("duration_seconds", 0.0),
            test_cases=[TestCaseResult.from_dict(tc) for tc in d.get("test_cases", [])],
            timed_out=d.get("timed_out", False),
            command=d.get("command", ""),
            build=BuildResult.from_dict(d["build"]) if d.get("build") else None,
        )


# ---------------------------------------------------------------------------
# LLMによる再現テスト生成結果
# ---------------------------------------------------------------------------

# GeneratedTestFile.change の値
FILE_ADDED = "added"
FILE_MODIFIED = "modified"


@dataclass
class GeneratedTestFile:
    """生成テストのために作成・変更したテストファイル1つ（doc/generated-test-verification-fix.md 4.3節）。"""
    path: str                 # リポジトリルートからの相対パス
    change: str               # FILE_ADDED / FILE_MODIFIED
    content: str              # 変更後のファイル全文
    diff: str = ""            # fix コミットからの差分（unified diff）。fix コミットに git apply で再適用できる

    @classmethod
    def from_dict(cls, d: dict) -> GeneratedTestFile:
        return cls(path=d["path"], change=d.get("change", FILE_ADDED), content=d["content"], diff=d.get("diff", ""))


# GeneratedTestInfo.buggy_outcome の値
BUGGY_FAILED = "failed"        # バグ状態で生成テストのケースが実行され、失敗した（動作の再現）
BUGGY_NOT_BUILT = "not_built"  # バグ状態で生成テストのケースが実行されなかった（ビルド失敗等）。validation.accept_build_failure 時のみ

# TestReviewInfo.problems の値（doc/test-generation.md 6.3.4節）
REVIEW_PROBLEMS = (
    "not_the_bug",            # 報告されたバグではなく、別の・付随的な変更を検査している
    "implementation_detail",  # 観測できる振る舞いではなく内部（Debug出力・内部の型名・ソースの文字列・修正の仕組み）を見ている
    "weak_assertion",         # 無関係な理由でも成否が変わる・振る舞いを縛らない検査（期待メッセージの無い should_panic 等）
    "nondeterministic",       # 時間・乱数・実行環境に依存する
    "not_a_defect",           # 修正がそもそも欠陥の修正ではない（機能追加・意図的な仕様変更・文言変更・リファクタ）
    "other",
)
# このどれかが挙がったら、テストを書き直しても解決しないので再試行しない
REVIEW_UNFIXABLE = ("not_a_defect",)


@dataclass
class TestReviewInfo:
    """
    機械的に確認できた生成テストを、LLMに「バグの再現テストとして自然か」レビューさせた結果
    （doc/test-generation.md 6.3.4節）。acceptable=False のテストは採用せず、指摘をフィードバックして作り直させる。
    """
    acceptable: bool
    problems: list[str]       # REVIEW_PROBLEMS のうち当てはまるもの（acceptable なら空）
    explanation: str          # 判定理由
    provider: str
    model: str
    reviewed_at: datetime

    @classmethod
    def from_dict(cls, d: dict) -> TestReviewInfo:
        return cls(
            acceptable=d["acceptable"],
            problems=list(d.get("problems", [])),
            explanation=d.get("explanation", ""),
            provider=d.get("provider", ""),
            model=d.get("model", ""),
            reviewed_at=datetime.fromisoformat(d["reviewed_at"]),
        )


# GeneratedTestInfo.prompt_style / GenerationInfo.prompt_style の値（llm.claude_code.prompt_style）
PROMPT_SINGLE = "single"      # 再現テストを1つ書かせる
PROMPT_CONTRAST = "contrast"  # 再現ケースに加え、修正した条件の反対側・境界を確かめる対照ケースも書かせる
PROMPT_STYLES = (PROMPT_SINGLE, PROMPT_CONTRAST)


@dataclass
class GeneratedTestInfo:
    """LLMが合成した再現テストの情報（doc/test-generation.md, doc/generated-test-verification-fix.md）。"""
    file_path: str            # 主ファイル（生成ケースを含むファイル）のパス（リポジトリルートからの相対パス）
    function_name: str | None  # 生成されたテスト関数名（case_names の先頭の末尾要素）
    source_code: str          # 主ファイルの内容
    framework: str            # 言語種別（"rust" / "python" / "java" 等）
    provider: str             # LLMAdapter の実装名（"claude_code" 等）
    model: str                # 使用したモデル名（取得できなければ空文字）
    attempts: int              # confirmed に至るまでに要した試行回数
    confirmed: bool            # buggy:FAIL / fix:PASS を機械的に確認できたか
    generated_at: datetime
    # 作成・変更したテストファイルすべて（主ファイル以外の登録用の変更、例: tests/tests.rs の mod 宣言も含む）
    files: list[GeneratedTestFile] = field(default_factory=list)
    # 生成前の fix 状態の実行には無く、生成後に新しく現れたテストケース名（＝生成テストのケース）
    case_names: list[str] = field(default_factory=list)
    # そのうちバグ状態で失敗したケース名
    reproducing_cases: list[str] = field(default_factory=list)
    buggy_outcome: str = BUGGY_FAILED   # BUGGY_*
    # 生成テストのケースのうち、繰り返し実行で結果が揺れたため再現に数えなかったもの
    flaky_cases: list[str] = field(default_factory=list)
    # LLMによるレビューで採用したときの結果（llm.review_tests。レビューしていない・レビューに失敗したら None）
    review: TestReviewInfo | None = None
    # 生成に使ったプロンプトの形式（llm.claude_code.prompt_style。記録の無い旧データは single）
    prompt_style: str = PROMPT_SINGLE

    @classmethod
    def from_dict(cls, d: dict) -> GeneratedTestInfo:
        return cls(
            file_path=d["file_path"],
            function_name=d.get("function_name"),
            source_code=d["source_code"],
            framework=d["framework"],
            provider=d["provider"],
            model=d.get("model", ""),
            attempts=d["attempts"],
            confirmed=d["confirmed"],
            generated_at=datetime.fromisoformat(d["generated_at"]),
            files=[GeneratedTestFile.from_dict(f) for f in d.get("files", [])],
            case_names=d.get("case_names", []),
            reproducing_cases=d.get("reproducing_cases", []),
            buggy_outcome=d.get("buggy_outcome", BUGGY_FAILED),
            flaky_cases=d.get("flaky_cases", []),
            review=TestReviewInfo.from_dict(d["review"]) if d.get("review") else None,
            prompt_style=d.get("prompt_style", PROMPT_SINGLE),
        )


# GenerationInfo.status の値
GEN_CONFIRMED = "confirmed"        # 生成テストで buggy:FAIL / fix:PASS を確認できた
GEN_FAILED = "failed"              # max_attempts 回試行したが確認できなかった（既存テストの検証のみ）
GEN_ERROR = "error"                # 生成可否の判定失敗・セットアップ失敗・例外等で試行できなかった
GEN_NOT_TESTABLE = "not_testable"  # 生成可否の判定で「テストで再現できない」とされ、生成しなかった


@dataclass
class GenerationInfo:
    """
    再現テスト生成を最後に試みた結果（doc/test-generation.md）。生成を試みていなければ
    ReproInfo.generation は None。confirmed のときのテスト本体は ReproInfo.generated_test。
    """
    status: str               # GEN_* のいずれか
    attempts: int             # LLMに生成させた回数
    detail: str               # 失敗理由（最後のフィードバック等。confirmed なら空）
    provider: str
    attempted_at: datetime
    route: str = ""           # "collect"（bp collect 内）/ "generate-tests"（後から別途）
    # 機械的には確認できたが、LLMのレビューで不自然と判定して採用しなかった試行のレビュー結果（llm.review_tests）
    rejected_reviews: list[TestReviewInfo] = field(default_factory=list)
    # 生成に使ったプロンプトの形式（llm.claude_code.prompt_style。記録の無い旧データは single）
    prompt_style: str = PROMPT_SINGLE

    @classmethod
    def from_dict(cls, d: dict) -> GenerationInfo:
        return cls(
            status=d["status"],
            attempts=d.get("attempts", 0),
            detail=d.get("detail", ""),
            provider=d.get("provider", ""),
            attempted_at=datetime.fromisoformat(d["attempted_at"]),
            route=d.get("route", ""),
            rejected_reviews=[TestReviewInfo.from_dict(x) for x in d.get("rejected_reviews") or []],
            prompt_style=d.get("prompt_style", PROMPT_SINGLE),
        )


@dataclass
class ExistingTestInfo:
    """
    修正に元から同梱されていたテスト変更（fix.diff のうちテストファイルの差分）。
    同梱テストが無い修正では ReproInfo.existing_test は None（doc/test-generation.md）。
    同梱テストでFAIL→PASSを確認できたかは validation.status（valid）で表される。
    """
    diff: str                 # テストファイルの差分（unified diff）
    files: list[str] = field(default_factory=list)  # 変更されたテストファイルのパス

    @classmethod
    def from_dict(cls, d: dict) -> ExistingTestInfo:
        return cls(diff=d["diff"], files=d.get("files", []))


@dataclass
class TestabilityInfo:
    """
    再現テスト生成前に、LLMに「このバグはテストで再現可能か」を判定させた結果
    （doc/test-generation.md 3.1節）。testable=False のレコードは生成対象から外す。
    """
    testable: bool
    category: str             # TESTABILITY_CATEGORIES のいずれか
    reason: str               # LLMによる判定理由
    provider: str
    model: str
    assessed_at: datetime

    @classmethod
    def from_dict(cls, d: dict) -> TestabilityInfo:
        return cls(
            testable=d["testable"],
            category=d.get("category", ""),
            reason=d.get("reason", ""),
            provider=d.get("provider", ""),
            model=d.get("model", ""),
            assessed_at=datetime.fromisoformat(d["assessed_at"]),
        )


# TestabilityInfo.category の値
TESTABILITY_CATEGORIES = (
    "program_bug",              # プログラムのロジック起因で、テストで再現できる
    "not_program_bug",          # ドキュメント・CI・ビルド設定・依存更新等、プログラム起因でない
    "environment_dependent",    # 特定OS/端末/ネットワーク/タイミング等に依存し、テストで安定して再現できない
    "insufficient_information", # Issue・diffから振る舞いの違いを特定できない
)


@dataclass
class BugClassificationInfo:
    """
    収集時に、LLMに「この Issue はバグ報告で、特定した変更はその修正か」を判定させた結果
    （doc/bug-classification.md）。is_bug=False のレコードはテスト検証せず validation.status=not_bug で保存する。
    """
    is_bug: bool
    category: str             # BUG_CATEGORIES のいずれか
    reason: str
    provider: str
    model: str
    assessed_at: datetime

    @classmethod
    def from_dict(cls, d: dict) -> BugClassificationInfo:
        return cls(
            is_bug=d["is_bug"],
            category=d.get("category", ""),
            reason=d.get("reason", ""),
            provider=d.get("provider", ""),
            model=d.get("model", ""),
            assessed_at=datetime.fromisoformat(d["assessed_at"]),
        )


@dataclass
class FixCheckResult:
    """修正の機械的な確認1件の結果（doc/fix-checks.md）。"""
    passed: bool | None   # None は判定不能（CI結果が無い等）。exclude モードでも除外しない
    detail: str           # 人が読む要約
    data: dict = field(default_factory=dict)  # 確認ごとの詳細（リバートしたコミット、タグ名等）

    @classmethod
    def from_dict(cls, d: dict) -> FixCheckResult:
        return cls(passed=d.get("passed"), detail=d.get("detail", ""), data=d.get("data", {}) or {})


# BugClassificationInfo.category の値
BUG_CATEGORIES = (
    "bug",
    "feature_request",
    "question",
    "documentation",
    "maintenance",
    "unrelated_fix",   # Issueはバグだが、特定した変更がその修正ではない
    "other",
)


# ---------------------------------------------------------------------------
# 生成テストのカバレッジ（bp coverage、doc/coverage.md）
# ---------------------------------------------------------------------------

# CoverageInfo.status の値
COV_MEASURED = "measured"          # 計測できた（generated に結果がある）
COV_ERROR = "error"                # 計測できなかった（ツールが無い・ビルド失敗・ケースが実行されない等。detail に理由）
COV_SETUP_FAILED = "setup_failed"  # setup_commands が失敗した


@dataclass
class FunctionCoverage:
    """
    修正で変更した関数1つのカバレッジ（core/changed_functions.py）。lines: 関数の行（入れ子の関数を除く）のうち
    計装された行の数、covered: そのうち実行された行の数。lines が 0 なら計測できていない（どのテストバイナリにも
    リンクされない等）。
    """
    file: str
    name: str
    start: int
    end: int
    lines: int = 0
    covered: int = 0

    @classmethod
    def from_dict(cls, d: dict) -> FunctionCoverage:
        return cls(file=d.get("file", ""), name=d.get("name", ""), start=d.get("start", 0), end=d.get("end", 0),
                   lines=d.get("lines", 0), covered=d.get("covered", 0))


@dataclass
class CoverageMetrics:
    """
    あるテストケースの集合だけを LLVM のソースベースカバレッジ付きで fix 状態で実行した結果
    （doc/coverage.md）。行・関数の数は計装された（実行可能な）ものだけを数える。
    """
    cases: list[str]                  # 計測に使ったテストケース（TestCaseResult.key）
    cases_run: list[str]              # そのうち実際に実行されたもの
    cases_failed: list[str]           # そのうち失敗したもの（計装による挙動の違い等。カバレッジは数える）
    # 修正（ソース差分）で追加・変更した行のうち、計装された行と、そのうち実行された行
    changed_lines: int
    changed_lines_covered: int
    # 修正で追加・変更した行の総数（空行を除く。計装されない宣言・コメント等も含む）
    changed_lines_total: int
    # 実行されなかった修正行（ファイル → 行番号。fix コミットでの位置）
    changed_lines_uncovered: dict[str, list[int]] = field(default_factory=dict)
    # 修正で変更したソースファイルのうち、計測結果に現れなかったもの（どのテストバイナリにもリンクされない等）
    changed_files_unmeasured: list[str] = field(default_factory=list)
    # 修正で変更したソースファイル全体の行
    changed_files_lines: int = 0
    changed_files_lines_covered: int = 0
    # ワークスペースのソース全体（テストファイル・ソースファイル内のテストを除く）の行と関数
    total_lines: int = 0
    total_lines_covered: int = 0
    total_functions: int = 0
    total_functions_covered: int = 0
    # 修正で変更した関数ごとのカバレッジ（COVERAGE_METHOD_VERSION 2 から）
    changed_functions: list[FunctionCoverage] = field(default_factory=list)

    @property
    def changed_line_ratio(self) -> float | None:
        """修正行カバレッジ（計装された修正行が無ければ None）。"""
        return self.changed_lines_covered / self.changed_lines if self.changed_lines else None

    @property
    def changed_function_lines(self) -> int:
        """変更した関数の行のうち、計装された行の数。"""
        return sum(f.lines for f in self.changed_functions)

    @property
    def changed_function_lines_covered(self) -> int:
        return sum(f.covered for f in self.changed_functions)

    @property
    def changed_function_line_ratio(self) -> float | None:
        """変更関数の行カバレッジ（計装された行が無ければ None）。"""
        n = self.changed_function_lines
        return self.changed_function_lines_covered / n if n else None

    @property
    def changed_functions_measured(self) -> int:
        """計装された行のある変更関数の数。"""
        return sum(1 for f in self.changed_functions if f.lines)

    @property
    def changed_functions_entered(self) -> int:
        """1行でも実行された変更関数の数。"""
        return sum(1 for f in self.changed_functions if f.covered)

    @property
    def changed_function_entry_ratio(self) -> float | None:
        """計装された変更関数のうち、実行されたものの割合。"""
        n = self.changed_functions_measured
        return self.changed_functions_entered / n if n else None

    @property
    def line_ratio(self) -> float | None:
        return self.total_lines_covered / self.total_lines if self.total_lines else None

    @classmethod
    def from_dict(cls, d: dict) -> CoverageMetrics:
        return cls(
            cases=d.get("cases", []),
            cases_run=d.get("cases_run", []),
            cases_failed=d.get("cases_failed", []),
            changed_lines=d.get("changed_lines", 0),
            changed_lines_covered=d.get("changed_lines_covered", 0),
            changed_lines_total=d.get("changed_lines_total", 0),
            changed_lines_uncovered={k: list(v) for k, v in (d.get("changed_lines_uncovered") or {}).items()},
            changed_files_unmeasured=d.get("changed_files_unmeasured", []),
            changed_files_lines=d.get("changed_files_lines", 0),
            changed_files_lines_covered=d.get("changed_files_lines_covered", 0),
            total_lines=d.get("total_lines", 0),
            total_lines_covered=d.get("total_lines_covered", 0),
            total_functions=d.get("total_functions", 0),
            total_functions_covered=d.get("total_functions_covered", 0),
            changed_functions=[FunctionCoverage.from_dict(f) for f in d.get("changed_functions") or []],
        )


# カバレッジ計測の方法の版。これより古い版の結果は計測し直し（needs_measurement）、集計に入れない。
# 1: 最初の版（修正行・ファイル・ワークスペース）。2: 修正で変更した関数のカバレッジを加えた
COVERAGE_METHOD_VERSION = 2


@dataclass
class CoverageInfo:
    """
    確認済みの生成テストの LLVM カバレッジを計測した結果（bp coverage、doc/coverage.md）。
    生成テストの質の評価用。existing は比較用に、修正に同梱されたテストのうちバグを検出したケース
    （validation で fix:PASS / バグ状態:FAIL だったもの）を同じ方法で計測した結果（--compare-existing）。
    """
    status: str                        # COV_*
    measured_at: datetime
    detail: str = ""
    toolchain: str = ""                # rustc -V 等
    # 計測した生成テストの generated_at。生成テストを作り直すと食い違うので、古い計測と分かる
    test_generated_at: datetime | None = None
    method_version: int = COVERAGE_METHOD_VERSION   # 計測の方法の版（保存されていなければ 1）
    generated: CoverageMetrics | None = None
    existing: CoverageMetrics | None = None

    def is_stale(self, generated_test: GeneratedTestInfo | None) -> bool:
        """今の生成テストとは別の生成テストを計測した結果か。"""
        return generated_test is None or self.test_generated_at != generated_test.generated_at

    @property
    def is_outdated(self) -> bool:
        """今より古い方法で計測した結果か。"""
        return self.method_version < COVERAGE_METHOD_VERSION

    @classmethod
    def from_dict(cls, d: dict) -> CoverageInfo:
        return cls(
            status=d["status"],
            measured_at=datetime.fromisoformat(d["measured_at"]),
            detail=d.get("detail", ""),
            toolchain=d.get("toolchain", ""),
            test_generated_at=datetime.fromisoformat(d["test_generated_at"]) if d.get("test_generated_at") else None,
            method_version=d.get("method_version", 1),
            generated=CoverageMetrics.from_dict(d["generated"]) if d.get("generated") else None,
            existing=CoverageMetrics.from_dict(d["existing"]) if d.get("existing") else None,
        )


# ---------------------------------------------------------------------------
# 生成テストのミューテーション解析（bp mutation、doc/mutation.md）
# ---------------------------------------------------------------------------

# MutantResult.outcome の値
MUT_CAUGHT = "caught"        # 対象のケースのどれかが失敗した（変異を検出した）
MUT_MISSED = "missed"        # 対象のケースがすべて通った（変異を見逃した）
MUT_TIMEOUT = "timeout"      # テストの実行が時間切れ（無限ループ等。検出とみなす）
MUT_UNVIABLE = "unviable"    # 変異させるとビルドできない（スコアから除く）
MUT_ERROR = "error"          # 対象のケースが1件も実行されなかった等（スコアから除く）

# 関数全体を置き換える変異の種類（cargo-mutants の genre）。関数の本体を丸ごと `()` / `Ok(())` / `true` /
# `Default::default()` 等に置き換えるもので、関数のどこかが修正行に掛かれば生成される。出力をどれだけ厳しく
# 確かめているかは分かるが、呼びさえすれば検出されることが多いので、演算子レベルの変異（条件・演算の一部を
# 変えるもの）とスコアを分けて報告する（doc/mutation.md 2節）
FUNCTION_GENRES = frozenset({"FnValue"})

# MutantResult.scope の値（変異の位置）
SCOPE_LINE = "line"          # 修正行に掛かる変異
SCOPE_FUNCTION = "function"  # 修正で変更した関数の中の、修正行以外の行の変異（MUTATION_METHOD_VERSION 3 から）
# 集計の範囲: changed_lines（修正行の変異だけ）/ changed_functions（変更関数の変異すべて。修正行の変異を含む）
SCOPES = ("changed_lines", "changed_functions")


@dataclass
class MutantResult:
    """1つの変異（cargo-mutants が生成したもの）に対する、あるテストケースの集合の結果。"""
    name: str                 # cargo-mutants の名前（"src/x.rs:12:5: replace == with != in f"）
    file: str
    line: int
    genre: str                # cargo-mutants の種類（BinaryOperator / UnaryOperator / FnValue 等）
    outcome: str              # MUT_*
    scope: str = SCOPE_LINE   # SCOPE_*（版 2 までは修正行の変異だけ）
    function: str = ""        # 変異を入れた関数の名前（cargo-mutants の function_name）

    @classmethod
    def from_dict(cls, d: dict) -> MutantResult:
        return cls(name=d["name"], file=d.get("file", ""), line=d.get("line", 0),
                   genre=d.get("genre", ""), outcome=d["outcome"],
                   scope=d.get("scope", SCOPE_LINE), function=d.get("function", ""))


@dataclass
class MutationMetrics:
    """あるテストケースの集合で、修正行・変更関数の変異をどれだけ検出したか（doc/mutation.md）。"""
    cases: list[str]                       # 使ったテストケース（TestCaseResult.key）
    mutants: list[MutantResult] = field(default_factory=list)

    def subset(self, kind: str, scope: str = "changed_functions") -> MutationMetrics:
        """
        kind: "all" / "operator"（関数全体の置き換え以外）/ "function"（関数全体の置き換え）の変異だけ。
        scope: "changed_functions"（すべて）/ "changed_lines"（修正行に掛かる変異だけ）。
        """
        if kind == "all" and scope != "changed_lines":
            return self
        mutants = self.mutants
        if scope == "changed_lines":
            mutants = [m for m in mutants if m.scope == SCOPE_LINE]
        if kind != "all":
            want_function = kind == "function"
            mutants = [m for m in mutants if (m.genre in FUNCTION_GENRES) == want_function]
        return MutationMetrics(cases=self.cases, mutants=mutants)

    def count(self, outcome: str) -> int:
        return sum(1 for m in self.mutants if m.outcome == outcome)

    @property
    def killed(self) -> int:
        """検出した変異の数（時間切れを含む）。"""
        return self.count(MUT_CAUGHT) + self.count(MUT_TIMEOUT)

    @property
    def viable(self) -> int:
        """スコアの分母: 検出・見逃し・時間切れの数（ビルドできない変異とエラーは除く）。"""
        return self.count(MUT_CAUGHT) + self.count(MUT_MISSED) + self.count(MUT_TIMEOUT)

    @property
    def score(self) -> float | None:
        """ミューテーションスコア（時間切れは検出とみなす）。対象の変異が無ければ None。"""
        v = self.viable
        return self.killed / v if v else None

    @property
    def operator_score(self) -> float | None:
        """演算子レベルの変異だけのスコア（ビルドできる演算子レベルの変異が無ければ None）。"""
        return self.subset("operator").score

    @property
    def function_score(self) -> float | None:
        """関数全体を置き換える変異だけのスコア。"""
        return self.subset("function").score

    @classmethod
    def from_dict(cls, d: dict) -> MutationMetrics:
        return cls(cases=d.get("cases", []), mutants=[MutantResult.from_dict(m) for m in d.get("mutants", [])])


# ミューテーション解析の方法の版。これより古い版の結果は解析し直し（needs_analysis）、集計に入れない。
# 1: 最初の版。2: cargo-mutants が見落としたファイルの補完、コンパイルの確認、修正行の範囲の記録を加えた。
# 3: 修正で変更した関数の、修正行以外の行の変異（scope=function）を加えた
MUTATION_METHOD_VERSION = 3


@dataclass
class MutationInfo:
    """
    確認済みの生成テストで、修正行と修正で変更した関数に限ったミューテーション解析をした結果（bp mutation、doc/mutation.md）。
    existing は比較用に、修正に同梱されたテストのうちバグを検出したケースで同じ変異を調べた結果。
    status の値は CoverageInfo と同じ（COV_MEASURED / COV_ERROR / COV_SETUP_FAILED）。
    """
    status: str
    measured_at: datetime
    detail: str = ""
    tool: str = ""                      # cargo-mutants の版
    toolchain: str = ""
    test_generated_at: datetime | None = None
    ignore_whitespace: bool = True      # 修正行を空白の違いを無視した差分（git diff -w）で求めたか
    method_version: int = MUTATION_METHOD_VERSION   # 解析の方法の版（保存されていなければ 1）
    mutants_listed: int = 0             # 修正行に掛かる変異の数（コンパイル確認・max_mutants で絞る前。補った分を含む）
    # 変異を作れた範囲（変異が 0 件のレコードの理由を区別する。doc/mutation.md）
    # 修正行の数（ソースの .rs ファイルの追加行と削除箇所の隣の行。--in-diff と同じ基準）。ただし空行と
    # コメントだけの行は数えない（変異の選び方は --in-diff のまま。割合の分母を実際のコードの行にするため）
    changed_lines: int = 0
    unmutated_file_lines: int = 0       # そのうち、変異させないファイル（examples/・build.rs 等）の行の数
    mutated_lines: int = 0              # そのうち、解析できる変異（コンパイルされるファイルの変異）が掛かる行の数
    operator_mutated_lines: int = 0     # そのうち、演算子レベルの変異（FnValue 以外）が掛かる行の数
    fallback_mutants: int = 0           # cargo-mutants がたどれなかったファイルから単一ファイル指定で補った変異の数
    uncompiled_mutants: int = 0         # テストのビルドでコンパイルされないファイルにあり、除いた変異の数
    # 変更関数（版 3 から。core/changed_functions.py）
    changed_functions: int = 0          # 修正で変更した関数の数（変異させないファイルの関数を含む）
    mutated_functions: int = 0          # そのうち、解析できる変異（修正行の変異を含む）がある関数の数
    function_mutants_listed: int = 0    # 変更関数の中の、修正行以外の行の変異の数（コンパイル確認・抽出の前）
    uncompiled_function_mutants: int = 0   # そのうち、コンパイルされないファイルにあり、除いた変異の数
    generated: MutationMetrics | None = None
    existing: MutationMetrics | None = None

    def is_stale(self, generated_test: GeneratedTestInfo | None) -> bool:
        return generated_test is None or self.test_generated_at != generated_test.generated_at

    @property
    def is_outdated(self) -> bool:
        """今より古い方法で解析した結果か。"""
        return self.method_version < MUTATION_METHOD_VERSION

    @classmethod
    def from_dict(cls, d: dict) -> MutationInfo:
        return cls(
            status=d["status"],
            measured_at=datetime.fromisoformat(d["measured_at"]),
            detail=d.get("detail", ""),
            tool=d.get("tool", ""),
            toolchain=d.get("toolchain", ""),
            test_generated_at=datetime.fromisoformat(d["test_generated_at"]) if d.get("test_generated_at") else None,
            ignore_whitespace=d.get("ignore_whitespace", True),
            method_version=d.get("method_version", 1),
            mutants_listed=d.get("mutants_listed", 0),
            changed_lines=d.get("changed_lines", 0),
            unmutated_file_lines=d.get("unmutated_file_lines", 0),
            mutated_lines=d.get("mutated_lines", 0),
            operator_mutated_lines=d.get("operator_mutated_lines", 0),
            fallback_mutants=d.get("fallback_mutants", 0),
            uncompiled_mutants=d.get("uncompiled_mutants", 0),
            changed_functions=d.get("changed_functions", 0),
            mutated_functions=d.get("mutated_functions", 0),
            function_mutants_listed=d.get("function_mutants_listed", 0),
            uncompiled_function_mutants=d.get("uncompiled_function_mutants", 0),
            generated=MutationMetrics.from_dict(d["generated"]) if d.get("generated") else None,
            existing=MutationMetrics.from_dict(d["existing"]) if d.get("existing") else None,
        )


# ---------------------------------------------------------------------------
# 検証結果
# ---------------------------------------------------------------------------

# status 定数
VALID = "valid"           # FAIL→PASS を確認（バグ認定）
INVALID = "invalid"       # 両方PASSまたは両方FAIL（テストが差分に反応しない）
# fix 状態（無改変の upstream コミット）でテストが1件も実行できなかった。逆パッチ前から環境が
# 壊れているので「テストがバグを再現しない」ことの証拠にはならない。invalid と区別して記録する
BASELINE_BROKEN = "baseline_broken"
PATCH_FAILED = "patch_failed"
SETUP_FAILED = "setup_failed"
# fix 状態（無改変の upstream コミット）でテストのビルドに失敗した（計測不能）
BUILD_FAILED = "build_failed"
# fix 状態ではビルドできたが、ソース差分を逆パッチしたバグ状態でビルドに失敗した。修正で追加された API を
# テストが使っている場合など、動作の再現ではないので既定では valid にしない（validation.accept_build_failure）
BUGGY_BUILD_FAILED = "buggy_build_failed"
TIMEOUT = "timeout"
ERROR = "error"
SKIPPED = "skipped"
LLM_VALID = "llm_valid"   # LLMが合成した再現テストでFAIL→PASSを確認（バグ認定）
NOT_BUG = "not_bug"       # 収集時のLLM判定でバグ修正ではないとされた（テスト検証せず）
FIX_REJECTED = "fix_rejected"  # exclude モードの修正確認（fix_checks）に落ちた（テスト検証せず）


@dataclass
class ValidationResult:
    status: str
    fix_result: TestRunResult | None = None
    buggy_result: TestRunResult | None = None
    # setup_failed / baseline_broken / timeout / patch_failed / error の理由（出力の末尾等）
    detail: str = ""
    # バグ状態の結果。"failed"（テストが失敗した）/ "not_built"（ビルド失敗を再現とみなした）/ ""（valid 以外）
    buggy_outcome: str = ""
    # fix:PASS / バグ状態:FAIL の候補を確かめるために、各状態でテストを実行した回数（validation.repeat）
    repeats: int = 1
    # 繰り返し実行で結果が揺れたため、判定から外したテスト（TestCaseResult.key）
    flaky_tests: list[str] = field(default_factory=list)

    @property
    def is_confirmed_bug(self) -> bool:
        return self.status in (VALID, LLM_VALID)

    @classmethod
    def from_dict(cls, d: dict) -> ValidationResult:
        return cls(
            status=d["status"],
            fix_result=TestRunResult.from_dict(d["fix_result"]) if d.get("fix_result") else None,
            # 旧データに残っている "coverage" キー（削除した、プロジェクト全体のカバレッジ計測）は無視する。
            # 生成テストのカバレッジ（bp coverage）は BugRecord.coverage で、これとは別
            buggy_result=TestRunResult.from_dict(d["buggy_result"]) if d.get("buggy_result") else None,
            detail=d.get("detail", ""),
            buggy_outcome=d.get("buggy_outcome", ""),
            repeats=d.get("repeats", 1),
            flaky_tests=d.get("flaky_tests", []),
        )


# ---------------------------------------------------------------------------
# BugRecord を構成するサブモデル
# ---------------------------------------------------------------------------

@dataclass
class RepoInfo:
    vcs_type: str
    url: str
    buggy_commit: str
    fix_commit: str
    buggy_files: list[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, d: dict) -> RepoInfo:
        return cls(
            vcs_type=d["vcs_type"],
            url=d["url"],
            buggy_commit=d["buggy_commit"],
            fix_commit=d["fix_commit"],
            buggy_files=d.get("buggy_files", []),
        )


@dataclass
class ReproInfo:
    environment: EnvironmentInfo
    steps: list[str] = field(default_factory=list)
    expected_behavior: str | None = None
    actual_behavior: str | None = None
    generated_test: GeneratedTestInfo | None = None
    testability: TestabilityInfo | None = None
    # 修正に同梱されていたテスト（無ければ None）。生成テストとは独立に保持する
    existing_test: ExistingTestInfo | None = None
    # 再現テスト生成を試みた結果（試みていなければ None）
    generation: GenerationInfo | None = None

    @classmethod
    def from_dict(cls, d: dict) -> ReproInfo:
        return cls(
            environment=EnvironmentInfo.from_dict(d["environment"]),
            steps=d.get("steps", []),
            expected_behavior=d.get("expected_behavior"),
            actual_behavior=d.get("actual_behavior"),
            generated_test=GeneratedTestInfo.from_dict(d["generated_test"]) if d.get("generated_test") else None,
            testability=TestabilityInfo.from_dict(d["testability"]) if d.get("testability") else None,
            existing_test=ExistingTestInfo.from_dict(d["existing_test"]) if d.get("existing_test") else None,
            generation=GenerationInfo.from_dict(d["generation"]) if d.get("generation") else None,
        )


@dataclass
class FixInfo:
    commit: str
    message: str
    author_name: str
    committed_at: datetime
    diff: str
    changed_files: list[str] = field(default_factory=list)
    lines_added: int = 0
    lines_deleted: int = 0

    @classmethod
    def from_dict(cls, d: dict) -> FixInfo:
        return cls(
            commit=d["commit"],
            message=d["message"],
            author_name=d["author_name"],
            committed_at=datetime.fromisoformat(d["committed_at"]),
            diff=d["diff"],
            changed_files=d.get("changed_files", []),
            lines_added=d.get("lines_added", 0),
            lines_deleted=d.get("lines_deleted", 0),
        )


@dataclass
class MetaInfo:
    collected_at: datetime
    collector_version: str = "0.1.0"
    # 2.0: doc/collection-quality-fix.md の変更（ビルド結果・テスト対象・実行環境等）。旧データとの互換は持たない
    schema_version: str = "2.0"

    @classmethod
    def from_dict(cls, d: dict) -> MetaInfo:
        return cls(
            collected_at=datetime.fromisoformat(d["collected_at"]),
            collector_version=d.get("collector_version", "0.1.0"),
            schema_version=d.get("schema_version", "1.0"),
        )


# ---------------------------------------------------------------------------
# 中心モデル
# ---------------------------------------------------------------------------

@dataclass
class BugRecord:
    id: str
    source: IssueInfo
    repository: RepoInfo
    reproduction: ReproInfo
    fix: FixInfo
    metadata: MetaInfo
    pr: PRInfo | None = None
    validation: ValidationResult | None = None
    bug_classification: BugClassificationInfo | None = None
    # 修正の機械的な確認の結果（確認名 → 結果）。実行しなかった確認は含まれない
    fix_checks: dict[str, FixCheckResult] = field(default_factory=dict)
    # 生成テストのカバレッジ（bp coverage で計測していなければ None）
    coverage: CoverageInfo | None = None
    # 生成テストのミューテーション解析（bp mutation で調べていなければ None）
    mutation: MutationInfo | None = None

    @classmethod
    def from_dict(cls, d: dict) -> BugRecord:
        return cls(
            id=d["id"],
            source=IssueInfo.from_dict(d["source"]),
            repository=RepoInfo.from_dict(d["repository"]),
            reproduction=ReproInfo.from_dict(d["reproduction"]),
            fix=FixInfo.from_dict(d["fix"]),
            metadata=MetaInfo.from_dict(d["metadata"]),
            pr=PRInfo.from_dict(d["pr"]) if d.get("pr") else None,
            validation=ValidationResult.from_dict(d["validation"]) if d.get("validation") else None,
            bug_classification=(
                BugClassificationInfo.from_dict(d["bug_classification"]) if d.get("bug_classification") else None
            ),
            fix_checks={k: FixCheckResult.from_dict(v) for k, v in (d.get("fix_checks") or {}).items()},
            coverage=CoverageInfo.from_dict(d["coverage"]) if d.get("coverage") else None,
            mutation=MutationInfo.from_dict(d["mutation"]) if d.get("mutation") else None,
        )
