# 設計書一覧 — defect-prospector

実際の使い方（インストール・CLI・設定ファイル・パイプラインの挙動）は
[../README.md](../README.md) を一次情報として参照すること。以下は設計時点の
ドキュメント群で、一部は実装と差異がある（各ファイルの注記を参照）。

| ドキュメント | 概要 |
|---|---|
| [requirements.md](requirements.md) | 機能要求・非機能要求の定義（設計初期のもの） |
| [architecture.md](architecture.md) | システム全体構成・レイヤー設計・データフロー（設計初期のもの。パッケージ構成は実装と一部異なる） |
| [data-schema.md](data-schema.md) | BugRecordのデータモデル定義・ストレージ形式 |
| [adapter-interface.md](adapter-interface.md) | VCS / IssueTracker / Language アダプタのABCと拡張方法 |
| [cli-spec.md](cli-spec.md) | CLIコマンド仕様（設計初期のもの。末尾に実装との差分注記あり） |
| [bug-classification.md](bug-classification.md) | ラベルで絞らずに収集し、LLMでバグか判定する `llm.classify_bugs` |
| [pr-collection.md](pr-collection.md) | Issueを経由しない修正（マージ済みPR・直接コミット）の収集と収集元のオンオフ `sources:` |
| [fix-checks.md](fix-checks.md) | 修正の機械的な確認（リバート・修正の修正・リリース・CI）`fix_checks:` |
| [test-generation.md](test-generation.md) | テスト非同梱バグに対するLLMベース再現テスト生成の設計・`bp generate-tests`コマンド |
| [generated-test-verification-fix.md](generated-test-verification-fix.md) | 生成テストの判定（ケースの特定・既存テストへの混入・保存形式）と検証結果の記録の修正設計、既存データの再検証 `bp reverify-tests` |
| [collection-quality-fix.md](collection-quality-fix.md) | 収集・検証の品質問題（バグでない変更の混入、テスト対象の取りこぼし、ビルド失敗の扱い等）の修正設計と既存データの移行 |
| [mutation.md](mutation.md) | 確認済み生成テストの、修正行と変更関数に限ったミューテーション解析（cargo-mutants で変異を生成）`bp mutation` |
| [coverage.md](coverage.md) | 確認済み生成テストの LLVM カバレッジ計測（修正行・変更関数のカバレッジ等）と、全件 / ランダムサンプリングでの評価 `bp coverage` |
| [model-comparison.md](model-comparison.md) | 再現テスト生成の opus / sonnet / haiku 比較実験（`experiments/model_comparison.py`）の結果 |
| [rug-paper-summary.md](rug-paper-summary.md) | RUG論文（Rust向けLLMテスト生成＋ファジング）の要約 |
| [rug-integration-note.md](rug-integration-note.md) | RUGのdefect-prospector統合スコープ決定の記録 |
| [rug-implementation.md](rug-implementation.md) | RUGのどのアイデアを・どう実装したか（技術詳細） |
