from __future__ import annotations

import logging
from pathlib import Path

import pytest
import yaml

from bug_prospector.config import ProjectConfig


def _write(tmp_path: Path, sources: dict, classify: bool) -> Path:
    p = tmp_path / "p.yaml"
    p.write_text(yaml.safe_dump({
        "project_id": "x", "repo": {"url": "https://github.com/o/r"},
        "tracker": {"url": "https://github.com/o/r"},
        "llm": {"classify_bugs": classify},
        "sources": sources,
    }))
    return p


class TestRequireClassification:
    @pytest.mark.parametrize("source", ["pull_requests", "commits"])
    def test_sources_without_bug_report_need_classification(self, tmp_path, source):
        path = _write(tmp_path, {source: {"enabled": True}}, classify=False)
        with pytest.raises(ValueError, match="classify_bugs"):
            ProjectConfig.from_file(path)

    def test_ok_with_classification(self, tmp_path):
        path = _write(tmp_path, {"pull_requests": {"enabled": True}}, classify=True)
        assert ProjectConfig.from_file(path).sources.pull_requests.enabled

    def test_issues_only_does_not_require_classification(self, tmp_path):
        path = _write(tmp_path, {"issues": {"enabled": True}}, classify=False)
        ProjectConfig.from_file(path)

    def test_opt_out_warns(self, tmp_path, caplog):
        path = _write(tmp_path, {"pull_requests": {"enabled": True, "require_classification": False}}, classify=False)
        with caplog.at_level(logging.WARNING):
            ProjectConfig.from_file(path)
        assert "without bug classification" in caplog.text

    def test_repository_project_files_are_valid(self):
        root = Path(__file__).resolve().parent.parent
        for path in sorted(root.glob("*.yaml")):
            ProjectConfig.from_file(path)


class TestOptionalFeatures:
    def test_default_empty(self, tmp_path):
        cfg = ProjectConfig.from_file(_write(tmp_path, {"issues": {"enabled": True}}, classify=False))
        assert cfg.language.optional_features == []

    def test_parsed(self, tmp_path):
        p = tmp_path / "p.yaml"
        p.write_text(yaml.safe_dump({
            "project_id": "x", "repo": {"url": "https://github.com/o/r"},
            "tracker": {"url": "https://github.com/o/r"},
            "language": {"type": "rust", "optional_features": ["wrap_help", "clap_complete/unstable-dynamic"]},
        }))
        assert ProjectConfig.from_file(p).language.optional_features == ["wrap_help", "clap_complete/unstable-dynamic"]


class TestReviewSettings:
    def test_parsed(self, tmp_path):
        p = tmp_path / "p.yaml"
        p.write_text(yaml.safe_dump({
            "project_id": "x", "repo": {"url": "https://github.com/o/r"},
            "tracker": {"url": "https://github.com/o/r"},
            "llm": {"review_tests": True, "claude_code": {"review_model": "opus"}},
        }))
        cfg = ProjectConfig.from_file(p)
        assert cfg.llm.review_tests is True
        assert cfg.llm.claude_code.review_model == "opus"

    def test_default_off(self, tmp_path):
        cfg = ProjectConfig.from_file(_write(tmp_path, {"issues": {"enabled": True}}, classify=False))
        assert cfg.llm.review_tests is False
