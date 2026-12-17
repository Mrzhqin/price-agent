#!/usr/bin/env bash
# DSH 比价 agent · 一键部署
#
#   bash scripts/deploy.sh              # 正常部署并启动
#   bash scripts/deploy.sh --check      # 只体检，不启动（第一次跑建议先看这个）
#   bash scripts/deploy.sh --systemd    # 装成开机自启的服务（需要 sudo）
#
# 幂等：重复跑不会重复装依赖、不会覆盖已有 .env。
set -uo pipefail

cd "$(dirname "$0")/.."

PORT=${PORT:-8000}
MODE="deploy"
for arg in "$@"; do
  case "$arg" in
    --check)   MODE="check" ;;
    --systemd) MODE="systemd" ;;
    --port=*)  PORT="${arg#*=}" ;;
    *) echo "未知参数：$arg"; exit 1 ;;
  esac
done

ok()   { echo "  ✓ $1"; }
bad()  { echo "  ✗ $1"; FAIL=$((FAIL+1)); }
info() { echo "[i] $1"; }
FAIL=0

echo "==============================================="
echo " DSH 比价 agent · 部署（模式：$MODE）"
echo "==============================================="

# ---------- 1. 环境体检 ----------
echo
echo "[1/6] 环境体检"

PY=${PYTHON:-python3}
if command -v "$PY" >/dev/null 2>&1; then
  VER=$("$PY" -c 'import sys;print(f"{sys.version_info.major}.{sys.version_info.minor}")')
  if "$PY" -c 'import sys;sys.exit(0 if sys.version_info>=(3,10) else 1)'; then
    ok "Python $VER"
  else
    bad "Python $VER 版本过低，需要 >= 3.10"
    echo "     不用升级系统 Python，用 conda 建一个新环境（你机器上有 conda）："
    echo "       conda create -y -n dsh python=3.11"
    echo "       conda activate dsh"
    echo "       bash scripts/deploy.sh"
    NEED_PY=1
  fi
else
  bad "找不到 python3，先装：sudo apt install -y python3 python3-venv python3-pip"; NEED_PY=1
fi

MEM_MB=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo 2>/dev/null || echo 0)
if [ "$MEM_MB" -ge 1500 ]; then
  ok "内存 ${MEM_MB}MB（本服务实测常驻约 65MB，够用）"
else
  bad "内存只有 ${MEM_MB}MB，可能不够，建议至少 1GB"
fi

if command -v ss >/dev/null 2>&1; then
  if ss -ltn 2>/dev/null | grep -q ":$PORT "; then
    bad "端口 $PORT 已被占用（换个端口：bash scripts/deploy.sh --port=8080）"
  else
    ok "端口 $PORT 空闲"
  fi
else
  ok "端口检查跳过（没有 ss 命令）"
fi

# ---------- 2. 依赖 ----------
echo
echo "[2/6] Python 依赖"
if [ "${NEED_PY:-0}" = "1" ]; then
  echo "  → 先把 Python 装好再回来。"
else
  if "$PY" -c 'import fastapi, uvicorn, httpx, bs4, lxml' >/dev/null 2>&1; then
    ok "依赖已就绪，跳过安装"
  else
    info "安装依赖（优先清华镜像，失败自动换阿里）…"
    if "$PY" -m pip install -q -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple 2>/dev/null; then
      ok "依赖安装完成（清华镜像）"
    elif "$PY" -m pip install -q -r requirements.txt -i https://mirrors.aliyun.com/pypi/simple/ 2>/dev/null; then
      ok "依赖安装完成（阿里镜像）"
    else
      bad "依赖安装失败，手动执行：python3 -m pip install -r requirements.txt"
    fi
  fi
fi

# ---------- 3. 配置文件 ----------
echo
echo "[3/6] 配置文件"
if [ -f .env ]; then
  ok ".env 已存在，保留不动"
else
  cp .env.example .env
  ok "已生成 .env（没填 Key 就是规则版，一样能演示）"
fi

# ---------- 4. 自检 ----------
echo
echo "[4/6] 核心模块自检（不联网）"
if "$PY" -c '
import sys
sys.path.insert(0, ".")
from app.tools.registry import schemas
from app.tools.price_parse import extract_offers
from app.agent.core import extract_product
from app.agent.llm import LLMClient
assert len(schemas()) == 3, "工具数量不对"
assert extract_offers("<div><span>京东</span><em>¥5,099</em></div>")[0]["price"] == 5099
assert extract_product("帮我比价 iPhone 16 128G 哪个平台便宜") == "iPhone 16 128G"
print("模块加载正常")
' 2>&1 | tail -3; then
  ok "三个工具 + 协议层加载正常"
else
  bad "自检失败，看上面报错"
fi

# ---------- 5. 启动 ----------
if [ "$MODE" = "check" ]; then
  echo
  echo "[5/6] 跳过启动（--check 模式）"
  echo "[6/6] 跳过验证（--check 模式）"
  echo
  [ $FAIL -eq 0 ] && echo "体检通过，可以正式部署：bash scripts/deploy.sh" || echo "有 $FAIL 项问题，先修掉"
  exit $([ $FAIL -eq 0 ] && echo 0 || echo 1)
fi

echo
echo "[5/6] 启动服务"

if [ "$MODE" = "systemd" ]; then
  if ! command -v systemctl >/dev/null 2>&1; then
    bad "没有 systemctl，用普通模式：bash scripts/deploy.sh"; exit 1
  fi
  SVC=/etc/systemd/system/dsh-price-agent.service
  # 必须写绝对路径：systemd 不读你的 conda 环境，写 python3 会跑回系统那个 3.8
  PY_ABS=$(command -v "$PY")
  sudo tee "$SVC" >/dev/null <<EOF
[Unit]
Description=DSH 比价 agent
After=network.target

[Service]
Type=simple
User=$USER
WorkingDirectory=$(pwd)
ExecStart=$PY_ABS -m uvicorn app.main:app --host 0.0.0.0 --port $PORT
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
  sudo systemctl daemon-reload
  sudo systemctl enable --now dsh-price-agent
  ok "已注册为系统服务（开机自启）：sudo systemctl status dsh-price-agent"
else
  # 已有实例先停掉，避免端口冲突 —— 这是最容易踩的坑
  OLD=$(ss -ltnp 2>/dev/null | grep ":$PORT " | grep -o 'pid=[0-9]*' | head -1 | cut -d= -f2)
  if [ -n "${OLD:-}" ]; then
    info "端口 $PORT 上是旧进程 PID=$OLD，先停掉"
    kill "$OLD" 2>/dev/null
    sleep 2
  fi
  mkdir -p logs
  nohup "$PY" -m uvicorn app.main:app --host 0.0.0.0 --port "$PORT" > logs/server.log 2>&1 &
  info "等待启动…"
  sleep 6
  if tail -5 logs/server.log | grep -q "Application startup complete"; then
    ok "服务已启动（日志：logs/server.log）"
  else
    bad "启动失败，日志最后几行："; tail -15 logs/server.log
  fi
fi

# ---------- 6. 验证 ----------
echo
echo "[6/6] 端到端验证"
CODE=$(curl -s -o /dev/null -w "%{http_code}" --max-time 10 "http://127.0.0.1:$PORT/health")
[ "$CODE" = "200" ] && ok "健康检查 200" || bad "/health 返回 $CODE"
MODE_NOW=$(curl -s --max-time 10 "http://127.0.0.1:$PORT/health" | "$PY" -c "import sys,json;print(json.load(sys.stdin).get('mode',''))" 2>/dev/null)
info "当前模式：$MODE_NOW（rule=规则版，不需要 API Key；llm=已接上模型）"

echo
IP=$(hostname -I 2>/dev/null | tr ' ' '\n' \
  | grep -E '^([0-9]{1,3}\.){3}[0-9]{1,3}$' \
  | grep -vE '^(127\.|169\.254\.|172\.1[7-9]\.|172\.2[0-9]\.|172\.3[01]\.)' \
  | head -1)
echo "  本机访问： http://127.0.0.1:$PORT"
echo "  局域网访问：http://${IP:-<本机IP>}:$PORT"
echo "  直接看结果：http://${IP:-127.0.0.1}:$PORT/?q=iPhone%2016%20128G"
echo
[ $FAIL -eq 0 ] && echo "部署完成 ✓" || { echo "有 $FAIL 项问题 ✗"; exit 1; }
