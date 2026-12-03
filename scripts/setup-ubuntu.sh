#!/usr/bin/env bash
# defect-prospector の実行に必要なソフトウェアを Ubuntu に一括で導入する。
#
#   ./scripts/setup-ubuntu.sh            # 標準（apt パッケージ / Rust stable / uv / Claude Code / Python依存）
#   ./scripts/setup-ubuntu.sh --nightly  # 依存のピン留め（validation.dependency_pinning）用に nightly も入れる
#
# 何度実行しても安全（導入済みのものは更新または確認だけ行う）。
# 一般ユーザーで実行する（apt だけ sudo を使う）。Rust・uv・claude はそのユーザーのホームに入る。
set -euo pipefail

CLAUDE_MIN_VERSION="2.1.290"   # --restricted / --permission-prompts に必要（README参照）

WITH_NIGHTLY=0
WITH_APT=1
WITH_CLAUDE=1
WITH_PYDEPS=1

usage() {
  cat <<'EOF'
Usage: scripts/setup-ubuntu.sh [options]

  --nightly      Rust nightly も入れる（dependency_pinning の既定コマンド
                 cargo -Z direct-minimal-versions update に必要）
  --skip-apt     apt パッケージの導入を省く（sudo が使えない環境向け）
  --skip-claude  Claude Code CLI の導入を省く（LLM機能を使わない場合）
  --skip-pydeps  uv sync（Python依存の導入）を省く
  -h, --help     このヘルプを表示
EOF
}

for arg in "$@"; do
  case "$arg" in
    --nightly) WITH_NIGHTLY=1 ;;
    --skip-apt) WITH_APT=0 ;;
    --skip-claude) WITH_CLAUDE=0 ;;
    --skip-pydeps) WITH_PYDEPS=0 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown option: $arg" >&2; usage >&2; exit 2 ;;
  esac
done

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
step() { printf '\n\033[1;34m==> %s\033[0m\n' "$*"; }
warn() { printf '\033[1;33mwarning:\033[0m %s\n' "$*" >&2; }

if [ "$(id -u)" -eq 0 ]; then
  SUDO=""
  warn "root で実行しています。Rust・uv・claude は root のホームに入ります（通常は一般ユーザーで実行してください）"
else
  SUDO="sudo"
fi

if [ -r /etc/os-release ]; then
  . /etc/os-release
  [ "${ID:-}" = "ubuntu" ] || warn "Ubuntu 以外（${PRETTY_NAME:-unknown}）です。apt 系なら動く可能性があります"
fi

# ---------------------------------------------------------------------------
# 1. apt パッケージ
# ---------------------------------------------------------------------------
if [ "$WITH_APT" -eq 1 ]; then
  step "apt パッケージを導入"
  APT_PACKAGES=(
    # 基本ツール
    ca-certificates curl git unzip xz-utils jq
    # C/C++ ツールチェイン（cc crate・tree-sitter 文法（helix）等のビルド）
    build-essential pkg-config cmake clang nasm
    # よく使われる -sys crate のシステムライブラリ
    libssl-dev zlib1g-dev
    # alacritty（フォント・X11/Wayland 周り）
    libfreetype-dev libfontconfig1-dev libxcb-xfixes0-dev libxkbcommon-dev
    # python3（alacritty 等の build script が使う場合がある。bp 自体は uv が Python を用意する）
    python3
  )
  $SUDO apt-get update
  DEBIAN_FRONTEND=noninteractive $SUDO apt-get install -y --no-install-recommends "${APT_PACKAGES[@]}"
fi

for cmd in curl git cc; do
  command -v "$cmd" >/dev/null || { echo "error: $cmd が見つかりません（--skip-apt の場合は手動で導入してください）" >&2; exit 1; }
done

# ---------------------------------------------------------------------------
# 2. Rust（rustup）
# ---------------------------------------------------------------------------
step "Rust ツールチェインを導入（rustup）"
export PATH="$HOME/.cargo/bin:$PATH"
if ! command -v rustup >/dev/null; then
  curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs \
    | sh -s -- -y --profile minimal --default-toolchain stable --no-modify-path
  # 次回ログイン以降も PATH が通るように（rustup 標準の env ファイルを読み込む）
  for rc in "$HOME/.bashrc" "$HOME/.profile"; do
    [ -f "$rc" ] && grep -q '.cargo/env' "$rc" || echo '. "$HOME/.cargo/env"' >> "$rc"
  done
else
  rustup self update || warn "rustup self update に失敗（パッケージマネージャ経由の rustup かもしれません）"
  rustup toolchain install stable --profile minimal
fi
rustup default stable
if [ "$WITH_NIGHTLY" -eq 1 ]; then
  rustup toolchain install nightly --profile minimal
fi

# ---------------------------------------------------------------------------
# 3. uv（Python のパッケージ・バージョン管理）
# ---------------------------------------------------------------------------
step "uv を導入"
export PATH="$HOME/.local/bin:$PATH"
if command -v uv >/dev/null; then
  uv self update || warn "uv self update に失敗（pip / apt 経由で入れた uv かもしれません）"
else
  curl -LsSf https://astral.sh/uv/install.sh | sh
fi

# ---------------------------------------------------------------------------
# 4. Claude Code CLI
# ---------------------------------------------------------------------------
if [ "$WITH_CLAUDE" -eq 1 ]; then
  step "Claude Code CLI を導入"
  if command -v claude >/dev/null; then
    claude update || warn "claude update に失敗"
  else
    curl -fsSL https://claude.ai/install.sh | bash
  fi
  hash -r
  CLAUDE_VERSION="$(claude --version 2>/dev/null | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -1 || true)"
  if [ -z "$CLAUDE_VERSION" ]; then
    warn "claude のバージョンを取得できませんでした"
  elif [ "$(printf '%s\n%s\n' "$CLAUDE_MIN_VERSION" "$CLAUDE_VERSION" | sort -V | head -1)" != "$CLAUDE_MIN_VERSION" ]; then
    warn "claude $CLAUDE_VERSION は古すぎます（$CLAUDE_MIN_VERSION 以降が必要）。'claude update' を実行してください"
  fi
fi

# ---------------------------------------------------------------------------
# 5. Python 依存（bp コマンド）と .env
# ---------------------------------------------------------------------------
if [ "$WITH_PYDEPS" -eq 1 ]; then
  step "Python 依存を導入（uv sync --extra dev）"
  (cd "$REPO_ROOT" && uv sync --extra dev)
fi

if [ ! -f "$REPO_ROOT/.env" ]; then
  step ".env を作成"
  printf 'GITHUB_TOKEN=\n' > "$REPO_ROOT/.env"
  chmod 600 "$REPO_ROOT/.env"
  echo "  $REPO_ROOT/.env を作成しました。GITHUB_TOKEN に Personal Access Token を書いてください"
fi

# ---------------------------------------------------------------------------
# 6. 確認
# ---------------------------------------------------------------------------
step "導入結果"
show() { printf '  %-8s %s\n' "$1" "$2"; }
show rustc  "$(rustc --version)"
show cargo  "$(cargo --version)"
[ "$WITH_NIGHTLY" -eq 1 ] && show nightly "$(rustup run nightly rustc --version)"
show uv     "$(uv --version)"
[ "$WITH_CLAUDE" -eq 1 ] && show claude "$(claude --version 2>/dev/null || echo 'not found')"
[ "$WITH_PYDEPS" -eq 1 ] && show bp "$(cd "$REPO_ROOT" && uv run bp --help >/dev/null 2>&1 && echo ok || echo 'failed')"

cat <<EOF

次の作業:
  1. 新しいシェルを開くか、次を実行して PATH を反映する:
       source "\$HOME/.cargo/env"; export PATH="\$HOME/.local/bin:\$PATH"
  2. .env の GITHUB_TOKEN を設定する
EOF
if [ "$WITH_CLAUDE" -eq 1 ]; then
  cat <<EOF
  3. Claude Code にログインする（どれか1つ）:
       - claude を起動してブラウザでログイン
       - 画面のないサーバーでは、ブラウザのある環境で 'claude setup-token' を実行し、
         表示されたトークンを CLAUDE_CODE_OAUTH_TOKEN 環境変数に設定
       - API キーを使う場合は ANTHROPIC_API_KEY 環境変数を設定
  4. 動作確認: uv run bp collect --project clap.yaml --limit 3 --dry-run
EOF
else
  echo "  3. 動作確認: uv run bp collect --project clap.yaml --limit 3 --dry-run"
fi
