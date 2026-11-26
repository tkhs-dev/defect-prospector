from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path

from ...core.models.record import TestCaseResult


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
