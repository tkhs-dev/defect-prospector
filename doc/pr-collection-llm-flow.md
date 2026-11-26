# PR起点収集フロー（LLM利用箇所に絞った説明用）

`bp collect` の PR起点収集（`Collector._collect_pull_requests` → `_build_pr_record` →
`_finish_record` → `_classify`）のうち、LLMを呼び出す処理がどこにあるかを説明するための簡略図。
全収集元（Issue/PR/直接コミット）を含む詳細な図は doc/collection-flow.md を参照。

```mermaid
flowchart TD
    A[マージ済みPRを検索] --> B[事前フィルタ<br/>収集済み・bot・キーワード等を除外]
    B --> C[buggy / fix コミットを特定<br/>diff取得]
    C --> D[修正の機械的な確認<br/>revert / follow_up_fix / release / ci]
    D -->|除外設定でNG| Z1[fix_rejected として保存<br/>LLM・テスト検証は行わない]

    D -->|OK| E

    subgraph LLM["LLMを使用する処理"]
        direction TB
        E[LLMAdapter.classify_bug を呼ぶ<br/>入力: PRタイトル・本文 / ソース差分<br/>独立したバグ報告が無いことを明示する専用プロンプト]
        E --> F[出力: is_bug / category / reason]
    end

    F -->|is_bug = false| Z2[not_bug として保存<br/>テスト検証は行わない]
    F -->|is_bug = true| G[テスト検証 Validator.validate<br/>修正に同梱された既存テストで<br/>リバースパッチ FAIL→PASS を確認]

    G -->|確認できた| V1[既存テストをそのまま使用<br/>validation.status = valid<br/>LLMによるテスト生成は行わない]
    G -->|確認できない<br/>同梱テスト無し / invalid 等| W{bp generate-tests の候補<br/>＝既存テストで条件を満たさないレコードのみ}

    subgraph LLM2["LLMを使用する処理（別コマンド・オプトイン）"]
        direction TB
        W --> X[LLMAdapter.generate_test を呼ぶ<br/>Issue/PR情報・ソース差分を渡して再現テストを合成]
        X --> Y[生成テストで fix:PASS / buggy:FAIL を確認<br/>満たさなければフィードバックして再試行]
    end

    Y -->|confirmed| V2[生成テストを採用<br/>validation.status = llm_valid]
    Y -->|試行上限まで未確認| V3[変更なし<br/>次回 bp generate-tests で再挑戦]

    V1 --> H[BugRecord を組み立てて<br/>dataset.db に保存]
    V2 --> H
    V3 --> H
    Z1 --> H
    Z2 --> H

    classDef llm fill:#fde68a,stroke:#b45309,stroke-width:2px;
    class E,F,X,Y llm
```

## ポイント

- LLMを呼ぶのは **(1) `_finish_record` → `_classify`**（バグ判定、`llm.classify_bugs: true`）と
  **(2) `bp generate-tests`**（再現テスト生成、別コマンド・別オプトイン）の2箇所。
  修正を機械的に確認する `fix_checks` で既に除外されたレコードは、どちらにも進まない。
- PR起点はIssueのような独立したバグ報告を持たないため、`_classify` は専用プロンプト
  （`_FIX_ONLY_CLASSIFICATION_PROMPT`）を使い、「修正者自身の説明（PRタイトル・本文）しかない」
  ことを明示してから判定させる（doc/bug-classification.md参照）。
- LLMが `is_bug = false` と判定した場合、`validation.status = not_bug` として保存し、
  コストのかかるテスト検証（ビルド・テスト実行）は行わない。
- **既存テストが優先される**: `bp collect` のテスト検証（`Validator.validate`）は、まず修正コミットに
  同梱されている既存テストでFAIL→PASSを確認する。これで確認できれば `validation.status = valid` として
  確定し、LLMによるテスト生成には一切進まない。
- `bp generate-tests` が対象にするのは、既存テストでは条件を満たせなかったレコード（同梱テストが無い、
  または `invalid`/`skipped` 等で確認できなかったもの）に限られる（候補選定の詳細は doc/test-generation.md
  3節）。つまりLLMによるテスト生成は「既存テストで足りない場合のフォールバック」であり、`bp collect` の
  主経路ではない。
