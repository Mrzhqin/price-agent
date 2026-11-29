"""价格抽取 —— 四级兜底，越靠前越可信。"""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass

import httpx
from bs4 import BeautifulSoup

from ..config import settings

# 注意：千分位写法与纯数字必须分成两个互斥分支。
# 写成 \d{1,3}(?:,\d{3})* 这种「可有可无」的形式时，4699 会被截成 469（贪婪匹配前三位就收工）。
_NUM_CORE = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?"
_PRICE_RE = re.compile(rf"(?:¥|￥|RMB\s*|价格[:：]?\s*)({_NUM_CORE})")
_NUM_RE = re.compile(_NUM_CORE)


@dataclass
class PriceInfo:
    price: float
    currency: str
    source: str  # json-ld / meta / selector / regex
    raw: str

    def to_dict(self) -> dict:
        return asdict(self)


# 价格合理区间。低于 10 元的"价格"基本都是页面上的角标/件数，不是商品价
MIN_PRICE, MAX_PRICE = 10.0, 1_000_000.0


def _valid(value: float | None) -> bool:
    return value is not None and MIN_PRICE <= value < MAX_PRICE


def _to_float(s: str) -> float | None:
    try:
        return float(s.replace(",", "").strip())
    except (ValueError, AttributeError):
        return None


def _from_json_ld(soup: BeautifulSoup) -> PriceInfo | None:
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(tag.string or "{}")
        except json.JSONDecodeError:
            continue
        for node in data if isinstance(data, list) else [data]:
            if not isinstance(node, dict):
                continue
            offers = node.get("offers")
            if isinstance(offers, list):
                offers = offers[0] if offers else None
            if isinstance(offers, dict):
                price = offers.get("price") or offers.get("lowPrice")
                value = _to_float(str(price)) if price is not None else None
                if _valid(value):
                    return PriceInfo(value, offers.get("priceCurrency", "CNY"), "json-ld", str(price))
    return None


def _from_meta(soup: BeautifulSoup) -> PriceInfo | None:
    for sel in ('meta[property="product:price:amount"]', 'meta[itemprop="price"]',
                'meta[property="og:price:amount"]'):
        tag = soup.select_one(sel)
        if tag and tag.get("content"):
            value = _to_float(tag["content"])
            if _valid(value):
                return PriceInfo(value, "CNY", "meta", tag["content"])
    return None


def _from_selector(soup: BeautifulSoup) -> PriceInfo | None:
    """常见电商站点的价格节点。"""
    selectors = (
        "span.p-price span.price",      # 京东
        ".price.J-p-", ".tm-price",      # 天猫
        "span#priceblock_ourprice",      # 亚马逊
        ".product-price", ".price-current",
        "[class*=price] [class*=num]",
    )
    for sel in selectors:
        try:
            nodes = soup.select(sel)
        except Exception:
            continue
        for node in nodes[:3]:
            m = _NUM_RE.search(node.get_text(strip=True))
            if m:
                value = _to_float(m.group())
                if _valid(value):
                    return PriceInfo(value, "CNY", "selector", m.group())
    return None


def _from_regex(text: str) -> PriceInfo | None:
    if not text:
        return None
    hits = [_to_float(m) for m in _PRICE_RE.findall(text)]
    hits = [h for h in hits if _valid(h)]
    if not hits:
        return None
    # 取出现最多的价格，减少「划线价/优惠券」干扰
    counts = {h: hits.count(h) for h in hits}
    best = max(counts, key=counts.get)
    return PriceInfo(best, "CNY", "regex", f"{best}")


PLATFORM_KEYS = (
    "京东", "天猫", "淘宝", "苏宁", "拼多多", "国美", "抖音", "唯品会",
    "当当", "亚马逊", "易购", "Apple", "官网", "旗舰店",
)


def extract_offers(html: str) -> list[dict]:
    """抽取「平台 → 价格」对，用于跨平台比价。

    中关村在线这类聚合页会把「京东 ¥6999 / 天猫 ¥4859」写在同一卡片里，
    所以策略是：定位价格节点，再往上翻两层找平台名，比维护一堆站点选择器更通用。
    """
    soup = BeautifulSoup(html, "lxml")
    offers: dict[str, dict] = {}

    for node in soup.find_all(string=re.compile(r"[¥￥]\s?\d")):
        raw = node.strip()
        m = _NUM_RE.search(raw)
        if not m:
            continue
        value = _to_float(m.group())
        if not _valid(value):
            continue

        # 向上找两层，拿「平台名 + 价格」所在的小卡片
        ctx = ""
        cur = node.parent
        for _ in range(3):
            if cur is None:
                break
            ctx = cur.get_text(" ", strip=True)
            if any(k in ctx for k in PLATFORM_KEYS):
                break
            cur = cur.parent

        platform = next((k for k in PLATFORM_KEYS if k in ctx), None)
        if not platform or len(ctx) > 120:  # 上下文太长说明翻过头了，不是卡片
            continue

        platform = {"淘宝": "天猫", "苹果官网": "Apple"}.get(platform, platform)
        if platform not in offers or value < offers[platform]["price"]:
            offers[platform] = {"platform": platform, "price": value, "raw": raw[:20]}

    return sorted(offers.values(), key=lambda x: x["price"])


def extract_specs(html: str) -> dict:
    """从商品页抠出标题里的关键规格（品牌/型号/容量），用于构造比价查询词。"""
    soup = BeautifulSoup(html, "lxml")
    title = soup.title.get_text(strip=True) if soup.title else ""
    h1 = soup.find("h1")
    name = h1.get_text(" ", strip=True) if h1 else title
    name = re.split(r"【|报价|参数|图片|论坛", name)[0].strip()
    return {"title": title, "name": name}


def extract_price(html: str, text: str) -> PriceInfo | None:
    soup = BeautifulSoup(html, "lxml")
    return (
        _from_json_ld(soup)
        or _from_meta(soup)
        or _from_selector(soup)
        or _from_regex(text)
    )


async def fetch_price(url: str) -> dict:
    """抓一个商品页并抽价格。供 agent 的 price_probe 工具调用。"""
    headers = {
        "User-Agent": settings.user_agent,
        "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9",
    }
    async with httpx.AsyncClient(timeout=settings.http_timeout, follow_redirects=True, headers=headers) as c:
        resp = await c.get(url)
    if resp.status_code >= 400:
        return {"url": url, "ok": False, "error": f"HTTP {resp.status_code}"}

    if not resp.charset_encoding:
        resp.encoding = "utf-8"
    html = resp.text
    soup = BeautifulSoup(html, "lxml")
    title = soup.title.get_text(strip=True) if soup.title else ""
    text = soup.get_text(" ", strip=True)[: settings.max_fetch_chars]

    info = extract_price(html, text)
    return {
        "url": url,
        "ok": info is not None,
        "title": title,
        "price": info.price if info else None,
        "currency": info.currency if info else None,
        "source": info.source if info else None,
        "raw": info.raw if info else None,
    }
