# 全プロジェクトの修正行ミューテーション解析（bp mutation）

確認済みの生成テストを持つレコードから、プロジェクトごとに無作為抽出して `bp mutation --compare-existing` を
実行する（手法は [doc/mutation.md](../../doc/mutation.md)）。

## 標本の大きさ

プロジェクトごとのミューテーションスコア（0〜1 の値の平均）を **95% 信頼度・誤差 ±10 ポイント**で推定できる件数。
分散が最大（p = 0.5）の保守的な仮定で n0 = 1.96² × 0.25 / 0.1² ≈ 96、有限母集団の補正
n = n0 / (1 + (n0 − 1) / N) を切り上げた。seed はすべて 20261219。

| プロジェクト | 母集団 N | 標本 n | 割合 |
|---|---|---|---|
| alacritty | 75 | 43 | 57% |
| bat | 57 | 37 | 65% |
| clap | 132 | 56 | 42% |
| helix | 17 | 15 | 88% |
| hyper | 54 | 35 | 65% |
| image | 106 | 51 | 48% |
| nushell | 278 | 72 | 26% |
| ripgrep | 35 | 26 | 74% |
| serde | 8 | 8 | 100% |
| starship | 70 | 41 | 59% |
| tokio | 86 | 46 | 53% |
| toml | 57 | 37 | 65% |
| tracing | 16 | 14 | 88% |
| 計 | 991 | 481 | 49% |

母集団は 2026-12-19 時点の、確認済みの生成テストを持つレコード（`is_coverage_candidate`）。

## 実行

プロジェクトごとに screen のセッション `mut-<project>` を作り、13プロジェクトを並行に実行する。

```bash
D=experiments/mutation
for spec in alacritty:43 bat:37 clap:56 helix:15 hyper:35 image:51 nushell:72 ripgrep:26 serde:8 \
            starship:41 tokio:46 toml:37 tracing:14; do
  screen -dmS mut-${spec%%:*} bash -c "$PWD/$D/run_project.sh ${spec%%:*} ${spec##*:}; exec bash"
done
screen -ls | grep mut-          # 一覧
screen -r mut-clap              # 見る（Ctrl-a d で離れる）
```

解析済みのレコードは飛ばすので、止めても同じコマンドで続きから再開できる。13本を8コアで同時に動かすため、
変異ごとのテストの時間制限は、同じ負荷のもとで測った変異前の実行時間の5倍（最低60秒）にしている。

## 出力

- `<project>.json`: レコードごとの結果と集計（`bp mutation --out`）
- `<project>.log`: 画面の出力（gitignore 対象）
- 変異ごとの判定と差分: `dataset/mutation/<project_id>/<bug_id>/mutants.json`
