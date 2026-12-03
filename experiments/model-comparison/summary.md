# モデル間比較: LLMによる再現テスト生成

対象: clap-rs/clap の 10 バグ / 各モデル最大 2 試行

## モデル別サマリ

| model | confirmed | 試行回数計 | claude呼び出し | turns計 | 所要時間(s) | in | out | cache_r | cost(USD) |
|---|---|---|---|---|---|---|---|---|---|
| opus | 7/10 | 17 | 17 | 126 | 2698 | 208 | 39442 | 2331533 | 5.5235 |
| sonnet | 6/10 | 17 | 17 | 144 | 2417 | 238 | 33085 | 2792462 | 2.7029 |
| haiku | 5/10 | 18 | 18 | 190 | 2680 | 320 | 93174 | 4666397 | 0.2242 |

## バグ別の結果

| bug | opus | sonnet | haiku |
|---|---|---|---|
| [1889] `print_help()` and `--help` differ when using the derive mac | OK (1試行, 107s) | OK (1試行, 111s) | OK (1試行, 129s) |
| [2130] AppSettings::ColoredHelp does not color Usage heading. | OK (1試行, 163s) | OK (1試行, 118s) | OK (1試行, 120s) |
| [2499] [v3 Bug] `flag_subcommands` doesn't work well with list of a | OK (2試行, 350s) | NG (2試行, 327s) | OK (2試行, 330s) |
| [2624] `min_values(0)` still complains about no value when combinin | OK (2試行, 321s) | OK (1試行, 184s) | OK (2試行, 324s) |
| [2792] Support unicode for ignore_case on possible_values | OK (2試行, 460s) | OK (2試行, 445s) | NG (2試行, 352s) |
| [3022] clap_generate: zsh broken with two multi length arguments | NG (2試行, 371s) | NG (2試行, 428s) | NG (2試行, 410s) |
| [3215] long_help() output includes output from long_version() inste | OK (1試行, 151s) | OK (2試行, 245s) | OK (2試行, 255s) |
| [2712] Warning for unnecessary braces with multilayer subcommand | OK (2試行, 398s) | OK (2試行, 368s) | NG (2試行, 384s) |
| [3245] unused_braces warning for default_value_t | NG (2試行, 238s) | NG (2試行, 57s) | NG (2試行, 267s) |
| [3358] `clap_man` doesn't render optional values with `[=<VALUE>]` | NG (2試行, 138s) | NG (2試行, 134s) | NG (2試行, 109s) |
