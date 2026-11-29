#!/usr/bin/env bash
# 冒烟测试：部署完先跑这个，三个接口任一不通就直接报出来。
set -uo pipefail

BASE=${BASE:-http://127.0.0.1:8000}
FAIL=0

check() { # $1=名称 $2=期望 $3=实际
  if [ "$3" = "$2" ]; then
    echo "  ✓ $1"
  else
    echo "  ✗ $1（期望 $2，实际 $3）"; FAIL=1
  fi
}

echo "[1/3] 健康检查"
CODE=$(curl -s -o /dev/null -w "%{http_code}" --max-time 10 "$BASE/health")
check "GET /health" "200" "$CODE"
MODE=$(curl -s --max-time 10 "$BASE/health" | python3 -c "import sys,json;print(json.load(sys.stdin).get('mode',''))" 2>/dev/null)
echo "        当前模式：$MODE"

echo "[2/3] 工具清单"
COUNT=$(curl -s --max-time 10 "$BASE/api/tools" | python3 -c "import sys,json;print(json.load(sys.stdin).get('count',0))" 2>/dev/null)
check "GET /api/tools 返回 3 个工具" "3" "$COUNT"

echo "[3/3] 直连比价（真实抓取，约 5-20 秒）"
OFFERS=$(curl -s --max-time 90 -X POST "$BASE/api/compare" \
  -H 'Content-Type: application/json' \
  -d '{"product":"iPhone 16 128G","top_k":2}' \
  | python3 -c "import sys,json;print(json.load(sys.stdin).get('offer_count',0))" 2>/dev/null)
if [ "${OFFERS:-0}" -ge 1 ]; then
  echo "  ✓ 抓到 $OFFERS 条平台报价"
else
  echo "  ✗ 没抓到报价（可能被限流，稍后重试或检查网络）"; FAIL=1
fi

echo
[ $FAIL -eq 0 ] && echo "全部通过 ✓" || { echo "有失败项 ✗"; exit 1; }
