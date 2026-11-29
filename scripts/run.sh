#!/usr/bin/env bash
# 一键启动。在 2C2G 机器上就是这么跑起来的。
set -euo pipefail

cd "$(dirname "$0")/.."

PY=${PYTHON:-python3}

if [ ! -f .env ]; then
  cp .env.example .env
  echo "[i] 已从 .env.example 生成 .env（不填 LLM_API_KEY 也能跑，走规则版）"
fi

if ! "$PY" -c "import fastapi, uvicorn, httpx, bs4, lxml" >/dev/null 2>&1; then
  echo "[i] 缺少依赖，开始安装（用清华镜像）…"
  "$PY" -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
fi

# 让局域网里的老师/同学能访问
HOST=${HOST:-0.0.0.0}
PORT=${PORT:-8000}

echo "[i] 启动：http://$HOST:$PORT"
exec "$PY" -m uvicorn app.main:app --host "$HOST" --port "$PORT"
