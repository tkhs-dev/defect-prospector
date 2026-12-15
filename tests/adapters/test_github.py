from __future__ import annotations

import pytest

import re
from datetime import date, datetime, timedelta, timezone

from bug_prospector.adapters.tracker.github import GitHubAdapter, _mentions_fix, _quote_label
from bug_prospector.core.models.query import IssueQuery


class _FakeResults(list):
    """PyGithub の PaginatedList を模倣する。totalCount は最初のページを取得するまで1000で頭打ち
    （最終ページ番号から求めるため）で、get_page() で応答の total_count に置き換わる。"""

    def __init__(self, items, total):
        super().__init__(items)
        self._total = total
        self.totalCount = min(total, 1000)

    def get_page(self, page):
        self.totalCount = self._total
        return list(self[page * 100:(page + 1) * 100])


class _FakeGithub:
    """1日1件の Issue が days 日分ある想定で、検索API(最大1000件)を模倣する。"""

    def __init__(self, start: date, days: int) -> None:
        self.issues = [start + timedelta(days=i) for i in range(days)]
        self.queries: list[str] = []

    def search_issues(self, q, sort=None, order=None):
        self.queries.append(q)
        lo, hi = re.search(r"created:(\S+)\.\.(\S+)", q).groups()
        hits = sorted((d for d in self.issues if date.fromisoformat(lo) <= d <= date.fromisoformat(hi)), reverse=True)
        return _FakeResults(hits[:1000], len(hits))


def _adapter(fake: _FakeGithub) -> GitHubAdapter:
    adapter = GitHubAdapter(token="")
    adapter._gh = fake  # type: ignore[assignment]
    adapter._to_issue_info = lambda issue, slug: issue  # type: ignore[method-assign]
    return adapter


class TestSearchBugs:
    def test_splits_by_date_beyond_search_cap(self):
        fake = _FakeGithub(date(2016, 1, 1), 2500)
        query = IssueQuery(
            repo_url="https://github.com/o/r", labels=[],
            since=datetime(2016, 1, 1, tzinfo=timezone.utc),
            until=datetime(2016, 1, 1, tzinfo=timezone.utc) + timedelta(days=2499),
        )
        results = _adapter(fake).search_bugs(query)

        assert len(results) == 2500
        assert len(set(results)) == 2500
        assert results == sorted(results, reverse=True)  # 新しい順

    def test_no_label_terms_when_labels_empty(self):
        fake = _FakeGithub(date(2020, 1, 1), 3)
        _adapter(fake).search_bugs(IssueQuery(repo_url="https://github.com/o/r", labels=[]))
        assert "label:" not in fake.queries[0]

    def test_label_terms_when_labels_given(self):
        fake = _FakeGithub(date(2020, 1, 1), 3)
        _adapter(fake).search_bugs(IssueQuery(repo_url="https://github.com/o/r", labels=["C-bug"]))
        assert "label:C-bug" in fake.queries[0]

    def test_multiple_labels_are_or(self):
        # `label:a label:b` は AND になる。カンマ区切りでいずれかのラベル（OR）
        fake = _FakeGithub(date(2020, 1, 1), 3)
        _adapter(fake).search_bugs(IssueQuery(repo_url="https://github.com/o/r", labels=["B - bug", "B - crash"]))
        assert 'label:"B - bug","B - crash"' in fake.queries[0]
        assert fake.queries[0].count("label:") == 1

    def test_limit_stops_early_without_splitting(self):
        fake = _FakeGithub(date(2016, 1, 1), 2500)
        query = IssueQuery(
            repo_url="https://github.com/o/r", labels=[], limit=10,
            since=datetime(2016, 1, 1, tzinfo=timezone.utc),
            until=datetime(2016, 1, 1, tzinfo=timezone.utc) + timedelta(days=2499),
        )
        results = _adapter(fake).search_bugs(query)
        assert len(results) == 10
        assert len(fake.queries) == 1


class TestMentionsFix:
    @pytest.mark.parametrize("title, body", [
        ("Fix panic deserializing flattened any", "Fixes #1379."),
        ("Fixed #1379, flattened struct fields", ""),
        ("Bug fix", "Bug fix for #1379\n\nModified serialize_struct_as_struct."),
        ("bump quote", "Fixes: https://github.com/serde-rs/serde/issues/1379"),
        ("x", "closes #1379"),
    ])
    def test_detects_fix_keyword(self, title, body):
        assert _mentions_fix({"title": title, "body": body}, 1379) is True

    @pytest.mark.parametrize("title, body", [
        ("Produce error message for flatten", "Related to #1379."),
        ("Fix something else", "See #1379 for context"),
        ("x", "Fixes #13790"),
        ("x", None),
    ])
    def test_ignores_mere_mentions(self, title, body):
        assert _mentions_fix({"title": title, "body": body}, 1379) is False


class TestQuoteLabel:
    def test_no_space_unquoted(self):
        assert _quote_label("C-bug") == "C-bug"

    def test_space_quoted(self):
        assert _quote_label("type: bug :bug:") == '"type: bug :bug:"'

    def test_embedded_quote_escaped(self):
        assert _quote_label('foo "bar" baz') == '"foo \\"bar\\" baz"'


class TestParseSlug:
    def test_basic(self):
        assert GitHubAdapter.parse_slug("https://github.com/owner/repo") == "owner/repo"

    def test_trailing_slash(self):
        assert GitHubAdapter.parse_slug("https://github.com/owner/repo/") == "owner/repo"

    def test_dot_git_suffix(self):
        assert GitHubAdapter.parse_slug("https://github.com/owner/repo.git") == "owner/repo"

    def test_invalid_url_raises(self):
        with pytest.raises(ValueError):
            GitHubAdapter.parse_slug("not-a-url")


class TestIssueSearchQuery:
    def test_excludes_issues_not_closed_as_completed(self):
        fake = _FakeGithub(date(2020, 1, 1), 3)
        _adapter(fake).search_bugs(IssueQuery(repo_url="https://github.com/o/r", labels=[]))
        assert "reason:completed" in fake.queries[0]


class _Resp:
    def __init__(self, items):
        self.status_code = 200
        self._items = items

    def json(self):
        return self._items


def _xref(number: int, body: str) -> dict:
    return {"event": "cross-referenced", "source": {"type": "issue", "issue": {
        "number": number, "title": "Some PR", "body": body,
        "pull_request": {"merged_at": "2024-01-01T00:00:00Z"}, "repository": {"full_name": "o/r"},
    }}}


class _Repo:
    def get_pull(self, n):
        from types import SimpleNamespace
        return SimpleNamespace(number=n, merged=True, merge_commit_sha=f"m{n}", html_url=f"u{n}", title="t",
                               head=SimpleNamespace(sha=f"h{n}"))


class TestLinkedPrSelection:
    """Issue に言及しただけのPRを修正として採らない（doc/collection-quality-fix.md 4.10節）。"""

    def _find(self, monkeypatch, items, accept_mentioned=False):
        from types import SimpleNamespace
        import bug_prospector.adapters.tracker.github as gh_module
        monkeypatch.setattr(gh_module._requests, "get", lambda *a, **k: _Resp(items))
        adapter = GitHubAdapter(token="")
        adapter._gh = SimpleNamespace(get_repo=lambda slug: _Repo())  # type: ignore[assignment]
        return adapter._find_pr_via_timeline(7, "o/r", accept_mentioned)

    def test_mention_only_pr_is_not_taken(self, monkeypatch):
        assert self._find(monkeypatch, [_xref(10, "Related to #7")]) is None

    def test_pr_that_states_the_fix_is_taken(self, monkeypatch):
        pr = self._find(monkeypatch, [_xref(10, "Related to #7"), _xref(11, "Fixes #7")])
        assert pr.pr_number == 11

    def test_pr_whose_merge_closed_the_issue_is_taken(self, monkeypatch):
        items = [_xref(10, "Related to #7"), {"event": "closed", "commit_id": "m10"}]
        assert self._find(monkeypatch, items).pr_number == 10

    def test_mentioned_pr_is_taken_when_allowed(self, monkeypatch):
        assert self._find(monkeypatch, [_xref(10, "Related to #7")], accept_mentioned=True).pr_number == 10
