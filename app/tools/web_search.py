"""web_search —— 多后端检索 + RRF 融合 + 内存缓存。

三路后端：

  deepseek : DeepSeek 官方 Search API（配了 key 才启用）。自研搜索引擎，覆盖全网，
             不受反爬影响，返回结构化摘要；任何品类都能搜到，质量最高。
  bing     : 抓搜索页解析。最稳定，10 条/页；中文长查询偶尔被错误分词。
  so360    : 抓移动版搜索页解析。中文商品类命中率高，但频率高会返回反爬页。

默认 auto：三路并行（没有 key 时自动变两路），结果用 RRF 融合——同一页面被
多路命中时得分累加，天然把「大家都排前面」的结果顶上来。

对外只暴露 web_search(query, top_k, engine)，返回统一结构，上层 agent 不用关心引擎差异。
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import random
import time
import urllib.parse
from dataclasses import asdict, dataclass

import httpx
from bs4 import BeautifulSoup

from ..config import settings

_BASE_HEADERS = {
    "User-Agent": settings.user_agent,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
}

# 360 的移动版才给完整结果，桌面 UA 只回反爬壳子
_UA_MOBILE = ("Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) "
              "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.0 Mobile/15E148 Safari/604.1")

# 2C2G 机器上别开太多并发，容易被判定成爬虫
_SEM = asyncio.Semaphore(settings.max_concurrency)

# 极简 TTL 缓存：同一查询 5 分钟内不重复打引擎，演示时反复点击也不会被封
_CACHE: dict[str, tuple[float, dict]] = {}
_CACHE_TTL = 300


@dataclass
class SearchHit:
    title: str
    url: str
    snippet: str
    domain: str
    engine: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def _decode_bing_url(href: str) -> str:
    """Bing 把结果链接包成 /ck/a?...&u=a1<base64>，这里还原成真实 URL。"""
    if not href:
        return ""
    if href.startswith("/"):
        href = "https://www.bing.com" + href
    if "bing.com/ck/a" not in href:
        return href
    raw = urllib.parse.parse_qs(urllib.parse.urlparse(href).query).get("u", [""])[0]
    if raw.startswith("a1"):
        raw = raw[2:]
    raw = raw.replace("-", "+").replace("_", "/")
    raw += "=" * (-len(raw) % 4)
    try:
        decoded = base64.b64decode(raw).decode("utf-8", "ignore")
    except Exception:
        return href
    return decoded if decoded.startswith("http") else href


def _parse_bing(html: str, top_k: int) -> list[SearchHit]:
    soup = BeautifulSoup(html, "lxml")
    hits, seen = [], {}
    max_per_host = 2  # 同一站点最多留 2 条，避免 bing 用官方站子域把结果位全占满
    for block in soup.select("li.b_algo"):
        link = block.select_one("h2 a[href]")
        if link is None:
            continue
        url = _decode_bing_url(link.get("href", ""))
        title = link.get_text(" ", strip=True)
        if not title or not url.startswith("http"):
            continue
        domain = urllib.parse.urlparse(url).netloc.lower()
        if "bing.com" in domain or seen.get(domain, 0) >= max_per_host:
            continue
        snippet = ""
        for sel in ("div.b_caption p", "p.b_lineclamp", "div.b_snippet p"):
            node = block.select_one(sel)
            if node and len(node.get_text(strip=True)) > 20:
                snippet = node.get_text(" ", strip=True)
                break
        seen[domain] = seen.get(domain, 0) + 1
        hits.append(SearchHit(title, url, snippet, domain, "bing"))
        if len(hits) >= top_k:
            break
    return hits


def _parse_360(html: str, top_k: int) -> list[SearchHit]:
    soup = BeautifulSoup(html, "lxml")
    hits, seen = [], {}
    max_per_host = 2
    for block in soup.select("li.res-list"):
        link = block.select_one("h3 a[href]") or block.select_one("a[href]")
        if link is None:
            continue
        url = link.get("href", "")
        if url.startswith("/"):
            url = "https://www.so.com" + url
        title = link.get_text(" ", strip=True)
        if not title or not url.startswith("http"):
            continue
        domain = urllib.parse.urlparse(url).netloc.lower()
        if seen.get(domain, 0) >= max_per_host:
            continue
        snippet = ""
        node = block.select_one("p.res-desc, div.res-comm-con")
        if node:
            snippet = node.get_text(" ", strip=True)[:300]
        seen[domain] = seen.get(domain, 0) + 1
        hits.append(SearchHit(title, url, snippet, domain, "so360"))
        if len(hits) >= top_k:
            break
    return hits


def _parse_360_mobile(html: str, top_k: int) -> list[SearchHit]:
    """360 移动版结果页。

    桌面版 www.so.com 现在只回一个 6KB 的反爬壳子（"安全验证"），抓不到内容；
    移动版 m.so.com 是完整页面，且每条结果带 data-mdurl 属性直接给了真实地址，
    不用再去解 so.com/jump 的跳转参数。
    """
    soup = BeautifulSoup(html, "lxml")
    hits: list[SearchHit] = []
    seen: dict[str, int] = {}
    max_per_host = 2

    for block in soup.select("div.res-list"):
        # 视频卡片、文库卡片不是网页结果，混进来会拉低融合质量
        mtype = block.get("data-mohe-type") or ""
        if "video" in mtype or "wenku" in mtype:
            continue

        title = ""
        node = block.select_one("h3.res-title")
        if node:
            title = node.get_text(" ", strip=True)
        if not title or "其他人还搜" in title or "猜您关注" in title:
            continue

        # 网页块的真实地址直接挂在 data-pcurl 上，最省事
        url = (block.get("data-pcurl") or "").strip()
        if not url:
            link = block.select_one("a.alink[href]") or block.select_one("a[data-mdurl]")
            if link is None:
                continue
            url = (link.get("data-mdurl") or link.get("href") or "").strip()
            if url.startswith("//"):
                url = "https:" + url
            if "m.so.com/jump" in url:  # 兜底，解出跳转参数里的真实地址
                real = urllib.parse.parse_qs(urllib.parse.urlparse(url).query).get("u", [""])[0]
                if real:
                    url = real
        if not url.startswith("http"):
            continue

        domain = urllib.parse.urlparse(url).netloc.lower()
        if not domain or seen.get(domain, 0) >= max_per_host:
            continue

        snippet = ""
        snode = block.select_one("div.summary, div.res-con, p.g-ellipsis2")
        if snode:
            snippet = snode.get_text(" ", strip=True)[:300]

        seen[domain] = seen.get(domain, 0) + 1
        hits.append(SearchHit(title, url, snippet, domain, "so360"))
        if len(hits) >= top_k:
            break
    return hits


async def _fetch_engine(engine: str, query: str) -> tuple[str, list[SearchHit]]:
    """打一个引擎，返回 (引擎名, 结果)。失败不抛，交给上层融合。"""
    spec = {
        "bing": ("https://www.bing.com/search", {"q": query, "count": "20"}, _parse_bing, None),
        # 360 只对移动 UA 给完整结果，桌面 UA 一律反爬壳子
        "so360": ("https://m.so.com/s", {"q": query}, _parse_360_mobile, {"User-Agent": _UA_MOBILE}),
    }[engine]
    url, params, parser, extra_headers = spec

    headers = {**_BASE_HEADERS, **extra_headers} if extra_headers else _BASE_HEADERS

    async with _SEM:
        await asyncio.sleep(random.uniform(0.1, 0.4))  # 轻微抖动，避免整齐的请求节奏
        try:
            async with httpx.AsyncClient(
                timeout=settings.http_timeout, follow_redirects=True, headers=headers
            ) as client:
                resp = await client.get(url, params=params)
        except httpx.HTTPError:
            return engine, []

    if resp.status_code >= 400 or len(resp.text) < 8000:
        return engine, []
    if "访问异常" in resp.text or "安全验证" in resp.text or "验证码" in resp.text:
        return engine, []
    return engine, parser(resp.text, settings.search_top_k)


def _url_key(url: str) -> str:
    """去重用的归一化 key：域名 + 路径，忽略协议和查询串。"""
    p = urllib.parse.urlparse(url)
    return (p.netloc + p.path).lower()


# 官方 API 的结果经过自研引擎排序，比抓页解析更可信，融合时给一点权重
_ENGINE_WEIGHT = {"deepseek": 1.6, "bing": 1.0, "so360": 1.0}


async def _search_deepseek(query: str, top_k: int) -> list[SearchHit]:
    """DeepSeek 官方 Search API。

    没配 key、余额不足、被限流、返回结构和预期不符，一律静默返回空，
    交给别的引擎兜底——它只是「质量更高的一路」，不能变成单点故障。
    """
    if not settings.search_api_key:
        return []

    endpoint = settings.search_api_base.rstrip("/") + "/tools/search"
    headers = {
        "Authorization": f"Bearer {settings.search_api_key}",
        "Content-Type": "application/json",
    }
    body = {"query": query, "count": max(1, min(top_k, 50)), "need_content": False}

    async with _SEM:
        try:
            async with httpx.AsyncClient(timeout=settings.http_timeout) as client:
                resp = await client.post(endpoint, json=body, headers=headers)
        except httpx.HTTPError:
            return []

    # 401 没 key、402 没余额、429 限流、5xx 下游超时：都不该打断主流程
    if resp.status_code != 200:
        return []
    try:
        data = resp.json()
    except ValueError:
        return []

    hits: list[SearchHit] = []
    for item in (data.get("results") or [])[:top_k]:
        url = (item.get("url") or "").strip()
        if not url:
            continue
        hits.append(
            SearchHit(
                title=(item.get("title") or "").strip(),
                url=url,
                snippet=(item.get("summary") or item.get("snippet") or "").strip(),
                domain=urllib.parse.urlparse(url).netloc,
                engine="deepseek",
            )
        )
    return hits


def _fuse(
    pairs: list[tuple[str, list[SearchHit]]],
    top_k: int,
    k: int = 60,
    weights: dict[str, float] | None = None,
) -> list[SearchHit]:
    """多个引擎的结果融合（Reciprocal Rank Fusion）。

    思路很简单：同一篇网页如果在两个引擎里都排前面，它就该比只在
    一个引擎里排第一的更可信。每个引擎的条目按名次给 1/(k+rank) 的分数，
    同 URL 的分数累加，最后按总分排序。k 取 60 是 RRF 里的常用经验值，
    作用是压住「第一名的权重过大」。
    """
    w_map = weights or _ENGINE_WEIGHT
    score: dict[str, float] = {}
    store: dict[str, SearchHit] = {}

    for eng, hits in pairs:
        w = w_map.get(eng, 1.0)
        for rank, h in enumerate(hits, start=1):
            key = _url_key(h.url)
            if not key:
                continue
            score[key] = score.get(key, 0.0) + w / (k + rank)
            if key not in store:
                h.engine = eng
                store[key] = h
            else:
                prev = store[key]
                if eng not in prev.engine.split(","):
                    prev.engine = f"{prev.engine},{eng}" if prev.engine else eng
                # 摘要取更长的那份，信息量更足
                if len(h.snippet) > len(prev.snippet):
                    prev.snippet = h.snippet

    ranked = sorted(store.items(), key=lambda kv: -score[kv[0]])
    return [h for _, h in ranked[:top_k]]


async def web_search(query: str, top_k: int | None = None, engine: str = "auto") -> dict:
    """检索网页，返回结构化结果列表。

    engine: auto（默认，多后端并行 + RRF 融合）/ bing / so360 / deepseek
    """
    query = (query or "").strip()
    if not query:
        raise ValueError("query 不能为空")
    top_k = top_k or settings.search_top_k

    cache_key = hashlib.md5(f"{engine}|{query}|{top_k}".encode()).hexdigest()
    if cache_key in _CACHE:
        ts, payload = _CACHE[cache_key]
        if time.time() - ts < _CACHE_TTL:
            return {**payload, "cached": True}

    started = time.perf_counter()

    async def fetch_one(eng: str) -> tuple[str, list[SearchHit]]:
        # 偶发的 0 条大多是被瞬时限流，等一下再试一次比直接放弃划算
        for attempt in range(2):
            if eng == "deepseek":
                got = await _search_deepseek(query, settings.search_top_k)
            else:
                _, got = await _fetch_engine(eng, query)
            if got:
                return eng, got
            if attempt == 0:
                await asyncio.sleep(0.9)
        return eng, []

    if engine == "auto":
        # 真融合：几路并行发请求，再合并排序。
        # 早期的写法是「bing 够了就不查 360」，那只是兜底，不是融合——
        # 同一个页面在几家里都靠前，说明它更可能是你要的，这个信息只有并行才拿得到。
        branches = [fetch_one("bing"), fetch_one("so360")]
        if settings.search_api_key:
            branches.append(fetch_one("deepseek"))
        pairs = await asyncio.gather(*branches)
    elif engine in ("so360", "deepseek"):
        pairs = [await fetch_one(engine)]
    else:
        pairs = [await fetch_one(engine)]

    used = [eng for eng, hits in pairs if hits]
    merged = _fuse(pairs, top_k)
    # 引擎摘要里常带 HTML 实体（&#x4E2D;、&amp;、&nbsp;），不还原会原样出现在回答里
    for h in merged:
        h.title = html.unescape(h.title)
        h.snippet = html.unescape(h.snippet)

    payload = {
        "query": query,
        "engines_used": used,
        "fusion": "rrf" if engine == "auto" else "single",
        "count": len(merged),
        "elapsed_ms": int((time.perf_counter() - started) * 1000),
        "results": [h.to_dict() for h in merged],
    }
    _CACHE[cache_key] = (time.time(), payload)
    return payload
