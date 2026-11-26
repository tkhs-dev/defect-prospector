# データベースエントリ収集フロー（現状）

`Collector.run_project`（`bug_prospector/core/collector.py`）が実行する、収集元ごとの処理から
`dataset.db`（SQLite, `bug_records` テーブル）への保存までの流れ。各ステップの詳細は
doc/pr-collection.md・doc/fix-checks.md・doc/bug-classification.md を参照。

```mermaid
flowchart TD
    Start([bp collect]) --> Init[プロジェクトごとに初期化<br/>GitHubAdapter / GitAdapter / Validator<br/>既存レコードから known_fix_commits・known_prs を収集]
    Init --> Order{収集元を順に実行<br/>issues → pull_requests → commits<br/>sources.*.enabled のもの}

    %% Issue起点
    Order --> Issues[Issue起点: GitHub検索<br/>search.labels / since / until]
    Issues --> IssueLoop{Issue ごと}
    IssueLoop -->|既に収集済み| SkipI[skipped]
    IssueLoop -->|未収集| LinkedPR[紐付くマージ済みPRを取得<br/>get_linked_pr]
    LinkedPR -->|PRなし & require_pr| SkipI
    LinkedPR -->|PRなし & 続行可| NoPRRecord[fix commit無しの最小レコード<br/>validation=skipped]
    LinkedPR -->|PRあり| FinishCommon

    %% PR起点
    Order --> PRs[PR起点: マージ済みPR検索<br/>sources.pull_requests]
    PRs --> PRPrecheck{事前除外<br/>収集済み/Issue起点で収集済み/<br/>キーワード/bot/Fixes #N既収集}
    PRPrecheck -->|該当| SkipPR[skipped]
    PRPrecheck -->|非該当| PRDetail[PR詳細取得<br/>base・head・merge SHA・コミット件名]
    PRDetail -->|base不一致/未マージ/<br/>fix済| SkipPR
    PRDetail -->|続行| ResolveRange[buggy/fixコミット特定<br/>merge方式: マージコミット/rebase/squash]
    ResolveRange --> PRDiff[diff取得]
    PRDiff --> PRFilter{ソース変更の事前フィルタ<br/>テスト以外の変更なし/<br/>ignore_paths/行数超過}
    PRFilter -->|該当| SkipPR
    PRFilter -->|非該当| FinishCommon

    %% 直接コミット
    Order --> Commits[直接コミット: git log --first-parent --no-merges<br/>sources.commits]
    Commits --> CommitLoop{コミットごと}
    CommitLoop -->|収集済み/キーワード不一致/bot| SkipC[skipped]
    CommitLoop -->|通過| CommitDiff[buggy=parent, diff取得]
    CommitDiff --> CommitFilter{ソース変更の事前フィルタ}
    CommitFilter -->|該当| SkipC
    CommitFilter -->|非該当| PRBelong{exclude_pr_commits:<br/>GitHub APIでPR所属確認}
    PRBelong -->|PRに属する| SkipC
    PRBelong -->|属さない| FinishCommon

    %% 共通後段処理
    FinishCommon[共通後段処理: _finish_record] --> CommitInfo[コミット情報・言語検出<br/>FixInfo / RepoInfo / EnvironmentInfo 組み立て]
    CommitInfo --> FixChecks{fix_checks 実行<br/>revert / follow_up_fix / release / ci}
    FixChecks -->|exclude設定でNG| Rejected[validation.status = fix_rejected<br/>判定・検証はスキップ]
    FixChecks -->|OK or record止まり| Classify{llm.classify_bugs?}
    Classify -->|有効| LLM[LLMAdapter.classify_bug<br/>Issue/PR本文・コミットメッセージ・ソース差分を渡す]
    LLM -->|バグでない| NotBug[validation.status = not_bug<br/>テスト検証はスキップ]
    LLM -->|バグ| Validate
    Classify -->|無効| Validate[Validator.validate<br/>リバースパッチでFAIL→PASSを確認]

    Rejected --> BuildRecord[BugRecord 組み立て]
    NotBug --> BuildRecord
    Validate --> BuildRecord
    NoPRRecord --> BuildRecord

    BuildRecord --> DryRun{dry-run?}
    DryRun -->|はい| NoSave[保存しない<br/>カウントのみ]
    DryRun -->|いいえ| Save[Storage.save<br/>dataset.db の bug_records に INSERT OR REPLACE<br/>record_json列へBugRecord全体をJSON化]
    Save --> UpdateKnown[known_fix_commits / known_prs を更新<br/>以降の収集元の重複除外に反映]
    UpdateKnown --> Tally[source_counts 更新<br/>new / skipped / failed / validation_counts]
    NoSave --> Tally
    SkipI --> Tally
    SkipPR --> Tally
    SkipC --> Tally

    Tally --> End([bp stats などで確認])
```

## 補足

- **重複除外**: 実行開始時に同一トラッカーの既存レコードから `fix_commit` と PR番号を集め、
  収集中に保存したものも `known_fix_commits` / `known_prs` に追加する。issues → pull_requests →
  commits の順で実行するため、後の収集元は前段が収集済みの修正を自動的に除外する。
- **dry-run**: diff取得・fix_checks・LLM判定・テスト検証は行わず、`validation.status = skipped`
  の最小レコードを組み立てるのみで `Storage.save` は呼ばない。
- **保存先**: `dataset.db`（SQLite）の `bug_records` テーブルに `id` を主キーとして
  `INSERT OR REPLACE`。`record_json` 列に `BugRecord` 全体をJSON化して保持し、
  `tracker_type` / `language` / `severity` / `collected_at` は検索用に列として複製する。
