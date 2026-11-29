#!/usr/bin/env bash
# 命令行聊天入口：bash scripts/chat.sh [--rule]
# 自动切到项目目录、加载 .env、进入 REPL。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

if [ -f .env ]; then
    set -a
    # shellcheck disable=SC1091
    source .env
    set +a
fi

exec python3 -m app.cli "$@"
