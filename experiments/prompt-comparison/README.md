# テスト生成プロンプトの比較（prompt_style: single / contrast）

修正行ミューテーション解析（[../mutation/REPORT.md](../mutation/REPORT.md)）で、生成テストは既存テストより
変異を見逃していた（対にした演算子レベルの変異で 37.2% 対 54.2%）。見逃しの多くは条件の片側しか試していない
（`==`↔`!=`、`!` の削除、`&&`↔`||`、match の腕の削除）ことによる。生成テストのケース数は平均 1.06
（既存テストは 2.23）で、従来のプロンプトが「再現テストをちょうど1つ」書かせていることが原因と考えられる。

## 手法

`llm.claude_code.prompt_style`（`bug_prospector/adapters/llm/claude_code.py` の `PROMPT_STYLES`）:

- `single`（従来・既定）: 再現テストを1つ書かせる
- `contrast`: 再現ケースに加え、修正した条件の反対側・境界を確かめる対照ケース（修正前後とも通る）を
  2〜4ケース程度で書かせ、修正差分の条件・腕・比較・算術を先に洗い出させ、出力を厳密に比べさせる

確認の条件は変えない（生成したケースのうち1つ以上が FAIL→PASS になれば確認済み。対照ケースは修正前も通ってよい）。
`bp mutation` は生成したケースすべてで変異を検出する。

`experiments/prompt_comparison.py` は ../mutation/ の標本のうち、元の生成テストと既存テストの両方を解析できた
レコード（clap 45件、bat 30件）を対象に、指定した style でテストを生成し直し（dataset.db には書き込まない）、
確認できたものを同じ設定でミューテーション解析する。dataset.db に記録済みの結果（元の生成テスト・既存テスト）と、
3者とも判定の出た同じ変異の上で比べる。

## 実行

```bash
D=experiments/prompt-comparison
for p in clap bat; do
  screen -dmS prompt-$p bash -c "$PWD/$D/run.sh $p contrast; exec bash"
done
uv run python experiments/prompt_comparison.py --summarize
```

途中で止めても同じコマンドで続きから再開できる（結果のあるレコードは飛ばす）。

## 出力

- `<project>-<style>.jsonl`: レコードごとの生成結果（状態・試行回数・レビュー却下数・費用・ケース名・生成したファイル）と、
  変異ごとの判定（新しい生成テスト・元の生成テスト・既存テスト）
- `<project>-<style>.log`: 画面の出力（gitignore 対象）
- LLM の使用量: `dataset/prompt-comparison/llm-usage/`、変異ごとの判定と差分: `dataset/prompt-comparison/mutation/`

## 注意

元の生成テストは本番の生成（clap・bat とも 2026-12 に claude-sonnet-5-5 で生成。今回も同じ generate_model: sonnet）。モデルは同じだが LLM の出力のばらつきは残る。
差が小さいときや判断に迷うときは、`--style single` でも同じレコードを生成し直して対照にする。
