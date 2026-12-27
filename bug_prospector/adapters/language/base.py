from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path

from ...core.models.record import TestCaseResult
from ...core.test_lint import ForbiddenConstruct


@dataclass(frozen=True)
class FunctionSpan:
    """ソースファイル内の関数の範囲（1始まりの行番号の閉区間。名前のある行から本体の閉じ括弧の行まで）。"""
    name: str
    start: int
    end: int


class LanguageAdapter(ABC):

    @property
    @abstractmethod
    def language_name(self) -> str: ...

    @abstractmethod
    def detect(self, repo_path: Path) -> bool:
        """このリポジトリが対象言語で書かれているか判定する。"""

    @abstractmethod
    def default_test_patterns(self) -> list[str]:
        """テストファイルと判定するデフォルトパターン一覧を返す。"""

    @abstractmethod
    def default_test_command(self, repo_path: Path) -> str:
        """デフォルトのテスト実行コマンドを返す。"""

    @abstractmethod
    def default_setup_commands(self, repo_path: Path) -> list[str]:
        """デフォルトの環境セットアップコマンドを返す。"""

    @abstractmethod
    def parse_test_output(self, stdout: str, stderr: str) -> list[TestCaseResult]:
        """
        テスト実行の stdout/stderr を解析し、テストケース単体の結果一覧を返す。

        テストコマンドが非 verbose モードの場合、失敗ケースのみ返すことがある。
        解析不能な出力では空リストを返す。
        """

    def default_pinning_commands(self) -> list[str]:
        """
        依存を「そのコミットの時代」のバージョンに寄せるコマンド
        （validation.dependency_pinning.enabled かつ commands 未指定のときに使う）。

        既定の無効化手段を持たない言語は空リストを返す。
        """
        return []

    def stale_paths_on_reset(self) -> list[str]:
        """
        worktree を別コミットに切り替えるときに削除すべき成果物のパス（repo ルートからの相対）。

        gitignore されたファイルは `git reset --hard` でも `git clean -fd` でも消えないため、
        前のコミットのセットアップが残した依存ロックファイル等がそのまま持ち越される。
        それが次のコミット本来の依存解決と食い違うと、バグ修正と無関係な理由でビルドやテストが
        壊れるので、そうしたファイルは明示的に消す。ビルドキャッシュ（target/ 等）は
        コミットをまたいで再利用しても問題ないので対象にしない。
        """
        return []

    def build_artifact_dirs(self) -> list[str]:
        """
        ビルドキャッシュのディレクトリ（repo ルートからの相対）。使い回す worktree では大きくなり続けるので、
        validation.max_build_artifacts_gb を超えたら削除する。
        """
        return []

    def invalidate_build_for(self, worktree: Path, added_paths: list[str]) -> None:
        """
        新しく追加したテストファイルが、次のテスト実行で確実にビルドされるようにする。

        ディレクトリを読み込んでモジュールを生成するマクロ（Rust の automod::dir! 等）は、ファイルの
        追加をビルドツールに依存として伝えないため、インクリメンタルビルドでは新しいファイルが
        無視され、生成テストが実行されない（serde の test_suite/tests/regression/ で確認）。
        既定では何もしない。
        """
        return None

    def prepare_test_command(self, command: str, worktree: Path) -> str:
        """
        テスト実行前にテストコマンドを補う（language.normalize_test_command）。
        既定では何もしない。Rust ではワークスペース全体を対象にし、失敗で止めない（doc/collection-quality-fix.md 4.2節）。
        """
        return command

    def uncovered_packages(self, worktree: Path, command: str, changed_files: list[str]) -> list[str]:
        """
        changed_files（ソースとして変更したファイル）を含むパッケージのうち、command のテスト対象に
        入っていないものを返す。判定できない言語・状況では空リスト。
        """
        return []

    def changed_packages(self, worktree: Path, changed_files: list[str]) -> list[str]:
        """
        changed_files を含むパッケージ（uncovered_packages と同じ単位）。判定できない言語・状況では空リスト。
        """
        return []

    def build_command(self, test_command: str) -> str | None:
        """
        テストを実行せずにビルドだけ行うコマンド（language.build_timeout で別に時間を数える）。
        None ならビルドを分けない。doc/collection-quality-fix.md 4.3節。
        """
        return None

    def failed_build_targets(self, output: str) -> list[str]:
        """ビルドの出力から、ビルドに失敗したターゲットを取り出す。"""
        return []

    def inline_test_ranges(self, path: str, content: str) -> list[tuple[int, int]]:
        """
        ソースファイル内に書かれたテストの範囲（1始まりの行番号の閉区間）。Rust の `#[cfg(test)] mod tests` 等。
        ここに入る変更はテストとして扱い、逆パッチしない（doc/collection-quality-fix.md 4.5節）。既定は空。
        """
        return []

    def function_ranges(self, path: str, content: str) -> list[FunctionSpan]:
        """
        ソースファイル内の、本体のある関数の範囲（入れ子の関数も含む。開始行の順）。修正した関数の特定に使う
        （bp coverage / bp mutation、core/changed_functions.py）。既定は空（関数単位の評価をしない）。
        """
        return []

    def toolchain_version(self, worktree: Path) -> str | None:
        """worktree で使われるツールチェインの版（例: rustc の -V）。取れなければ None。"""
        return None

    def forbidden_test_constructs(self) -> list[ForbiddenConstruct]:
        """
        生成テストの追加行に現れてはならない構文（doc/test-generation.md 6.3.2節）。ソースファイルを読んで
        文字列を検査する、テストの中からビルドツールを起動する等、buggy:FAIL / fix:PASS は満たしても
        再現テストとして不適切なもの。既定は空。
        """
        return []

    def generated_artifact_paths(self) -> list[str]:
        """
        テスト実行やビルドで書き換わることがあり、生成テストが「テスト以外のファイルを変更した」とは
        みなさないファイル（repo ルートからの相対パス。Rust の Cargo.lock 等）。既定は空。
        """
        return []

    def apply_optional_features(self, command: str, worktree: Path, features: list[str]) -> str:
        """
        テストコマンドに、そのコミットに存在するものだけ optional_features を有効にする指定を足す
        （language.optional_features）。既定では何もしない。
        """
        return command
