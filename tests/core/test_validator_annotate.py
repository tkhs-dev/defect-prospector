"""Validator._annotate: 変更したパッケージがテストコマンドの対象外であることの注記。"""
from __future__ import annotations

import pytest

from bug_prospector.config import LanguageConfig, ValidationConfig
from bug_prospector.core.models.record import ValidationResult
from bug_prospector.core.patch import SplitDiff
from bug_prospector.core.validator import NO_CHANGED_PACKAGE_TESTED, Validator

_SOURCE_PATCH = """\
diff --git a/crates/a/src/lib.rs b/crates/a/src/lib.rs
--- a/crates/a/src/lib.rs
+++ b/crates/a/src/lib.rs
@@ -1 +1 @@
-a
+b
"""


class _Adapter:
    """パッケージ判定だけを差し替えた言語アダプタ。"""

    def __init__(self, uncovered: list[str], changed: list[str]):
        self._uncovered, self._changed = uncovered, changed

    def prepare_test_command(self, command, worktree):
        return command

    def uncovered_packages(self, worktree, command, changed_files):
        return self._uncovered

    def changed_packages(self, worktree, changed_files):
        return self._changed


def _annotate(tmp_path, uncovered, changed, status="invalid") -> str:
    v = Validator(
        LanguageConfig(type="python", test_patterns=["tests/**"], test_command="pytest"),
        ValidationConfig(enabled=True), worktree_path=tmp_path / "wt",
    )
    v._lang_adapter = _Adapter(uncovered, changed)
    try:
        result = v._annotate(ValidationResult(status=status, detail="d"), tmp_path, SplitDiff(source_patch=_SOURCE_PATCH))
    finally:
        v.close()
    return result.detail


def test_all_changed_packages_untested(tmp_path):
    detail = _annotate(tmp_path, uncovered=["polars"], changed=["polars"])
    assert "changed package not covered by test command: polars" in detail
    assert NO_CHANGED_PACKAGE_TESTED in detail


def test_some_changed_packages_tested(tmp_path):
    detail = _annotate(tmp_path, uncovered=["polars"], changed=["polars", "nu-command"])
    assert "changed package not covered by test command: polars" in detail
    assert NO_CHANGED_PACKAGE_TESTED not in detail


@pytest.mark.parametrize("status", ["invalid", "valid"])
def test_no_note_when_all_tested(tmp_path, status):
    assert _annotate(tmp_path, uncovered=[], changed=["a"], status=status) == "d"
