"""工具注册表 —— 一份 schema 同时喂给 LLM 和执行器，避免两处定义漂移。"""
from __future__ import annotations

import asyncio
import json
import re
import time
import urllib.parse
from pathlib import Path
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

import httpx
from bs4 import BeautifulSoup

from ..config import settings
from .price_parse import extract_offers, extract_price, extract_specs
from .web_fetch import FetchError, web_fetch
from .web_search import web_search


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    handler: Callable[..., Awaitable[Any]]

    def schema(self) -> dict:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


async def _tool_web_search(query: str, top_k: int = 6) -> dict:
    return await web_search(query, top_k=top_k)


async def _tool_web_fetch(url: str, max_chars: int = 6000) -> dict:
    return await web_fetch(url, max_chars=max_chars)


ZOL_SEARCH = "https://search.zol.com.cn/s/all.php"
# 搜索子域容易被限流（503），但详情域很少封；列表页就是这个「不封」的备用入口
ZOL_LIST = "https://detail.zol.com.cn/cell_phone_index/subcate57_list_{page}.html"
# 首页不分类目、不限流，里面混着各品类的热门机型，可以当「通用发现页」
ZOL_HOME = "https://detail.zol.com.cn/"
ZOL_DETAIL_RE = "detail.zol.com.cn"
# 详情页路径不只 cell_phone：平板是 /tablepc/，笔记本是 /notebook/，耳机和相机各有一套。
# 早期版本只认 /cell_phone/index，导致 iPad 这类商品一条链接都匹配不上。
_ZOL_PATH_RE = re.compile(r"/[a-z0-9_]+/index\d+\.shtml$")

DATA_DIR = Path(__file__).resolve().parents[2] / "data"
SEED_FILE = DATA_DIR / "seeds.json"
CACHE_FILE = DATA_DIR / "cache.json"
_PC_TTL = 600


def _load_seeds() -> dict[str, list[str]]:
    if not SEED_FILE.exists():
        return {}
    try:
        raw = json.loads(SEED_FILE.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    return {k: v for k, v in raw.items() if not k.startswith("_") and isinstance(v, list)}


_SEEDS = _load_seeds()


def _seed_cands(product: str) -> list[dict]:
    """种子表匹配：按 key 长度倒序，避免「iPhone 16」抢走「iPhone 16 Pro Max」的链接。"""
    import re

    toks = [t for t in _tokens(product) if not re.fullmatch(r"\d+(?:g|gb|t|tb)", t)]
    for key in sorted(_SEEDS, key=len, reverse=True):
        kt = _tokens(key)
        if kt and all(t in toks for t in kt):
            return [{"name": key, "url": u, "score": len(kt)} for u in _SEEDS[key]]
    return []


def _load_cache() -> dict[str, tuple[float, dict]]:
    """缓存落盘，重启后仍能命中——课上把服务重启一下，预热过的数据还在。"""
    if not CACHE_FILE.exists():
        return {}
    try:
        raw = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    return {k: (float(v["ts"]), v["data"]) for k, v in raw.items() if "data" in v}


def _save_cache() -> None:
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        payload = {k: {"ts": ts, "data": d} for k, (ts, d) in _PC_CACHE.items()}
        CACHE_FILE.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    except (OSError, TypeError):
        pass


_PC_CACHE: dict[str, tuple[float, dict]] = _load_cache()

_PAGE_HEADERS = {
    "User-Agent": settings.user_agent,
    "Accept-Language": "zh-CN,zh;q=0.9",
}


async def _http_get(url: str, params: dict | None = None, retries: int = 2) -> str:
    """带退避重试的 GET。遇到 503 这类临时限流，等一下再试比直接失败划算。"""
    last: Exception | None = None
    for attempt in range(retries):
        try:
            async with httpx.AsyncClient(
                timeout=settings.http_timeout, follow_redirects=True, headers=_PAGE_HEADERS
            ) as c:
                resp = await c.get(url, params=params)
            if resp.status_code in (429, 503):
                last = httpx.HTTPStatusError(f"HTTP {resp.status_code}", request=resp.request, response=resp)
                await asyncio.sleep(1.5 * (attempt + 1))
                continue
            resp.raise_for_status()
            return resp.text
        except httpx.HTTPError as exc:
            last = exc
            if attempt < retries - 1:
                await asyncio.sleep(1.0 * (attempt + 1))
    raise last or httpx.HTTPError("请求失败")


def _tokens(text: str) -> list[str]:
    """把「iPhone 16 128G」拆成可匹配的词元，中文按整段、英文数字按块。"""
    import re

    return [t for t in re.split(r"[\s\-_,，/]+", text.lower()) if t]


# 中文品牌名在 ZOL 标题里常写成英文，做一层别名归一
_ALIAS = {
    "华为": "huawei", "苹果": "apple", "小米": "xiaomi", "红米": "redmi",
    "三星": "samsung", "联想": "lenovo", "荣耀": "honor", "中兴": "zte",
    "魅族": "meizu", "一加": "oneplus", "真我": "realme", "努比亚": "nubia",
}


def _score(name: str, tokens: list[str]) -> int:
    low = name.lower()
    hit = 0
    for t in tokens:
        if t in low:
            hit += 1
            continue
        alias = _ALIAS.get(t)
        if alias and (alias in low or low.startswith(alias)):
            hit += 1
    return hit


def _size_token(tokens: list[str]) -> str | None:
    """从查询里找容量/规格词元（128g / 256gb / 1t），用于过滤不同容量的机型。"""
    import re

    for t in tokens:
        if re.fullmatch(r"\d+(?:g|gb|t|tb)", t):
            return t
    return None


def _abs_zol(href: str) -> str:
    """ZOL 详情链接常写成相对路径（/cell_phone/index123.shtml），统一补成绝对 URL。

    早期版本只认绝对链接，导致从系列页里一条都解析不出来——同一个页面，
    绝对/相对两种写法混着出现，必须都覆盖。
    """
    href = (href or "").strip()
    if href.startswith("//"):
        return "https:" + href
    if href.startswith("/"):
        return "https://detail.zol.com.cn" + href
    if href.startswith("http"):
        return href
    return ""


def _parse_zol_search(html: str, product: str, limit: int = 3) -> list[dict]:
    """解析 ZOL 搜索结果，返回按匹配度排序的候选商品。

    只命中一个词元是不够的：搜「iPhone 16 128G」时 ZOL 会把「海康威视 128G 存储卡」
    排在前面，只看命中数就会被它骗走。所以要求命中数接近词元总数。
    """
    soup = BeautifulSoup(html, "lxml")
    tokens = _tokens(product)
    min_hit = min(len(tokens), max(2, len(tokens) - 1))
    size = _size_token(tokens)
    cands, seen = [], set()

    for a in soup.select("a[href]"):
        url = _abs_zol(a.get("href", ""))
        if not _ZOL_PATH_RE.search(url):
            continue
        if url in seen:
            continue
        name = a.get_text(" ", strip=True)
        if len(name) < 4:
            continue
        seen.add(url)
        low = name.lower()
        # 用户点名了容量就只留对应容量，否则 128G 会和 256G 混着比价
        if size and size not in low:
            continue
        score = _score(name, tokens)
        if score >= min_hit:
            cands.append({"name": name, "url": url, "score": score})

    cands.sort(key=lambda c: (-c["score"], len(c["name"])))
    return cands[:limit]


async def _probe_offers(url: str) -> dict:
    try:
        html = await _http_get(url)
    except httpx.HTTPError as exc:
        return {"ok": False, "url": url, "error": str(exc)[:80]}
    offers = extract_offers(html)
    specs = extract_specs(html)
    single = None
    if not offers:
        single = extract_price(html, BeautifulSoup(html, "lxml").get_text(" ", strip=True)[:5000])
    return {
        "ok": bool(offers or single),
        "url": url,
        "name": specs["name"][:60],
        "offers": offers,
        "single_price": single.to_dict() if single else None,
    }


async def _zol_list_fallback(product: str, limit: int = 3, max_pages: int = 3) -> list[dict]:
    """搜索子域 503 时的备用入口：翻手机分类列表页再本地匹配。

    列表页在 detail.zol.com.cn 域下，很少被封，这就是「同一份数据、换条路进去」。
    """
    tokens = _tokens(product)
    min_hit = min(len(tokens), max(2, len(tokens) - 1))
    size = _size_token(tokens)
    found: list[dict] = []
    seen: set[str] = set()

    for page in range(1, max_pages + 1):
        try:
            html = await _http_get(ZOL_LIST.format(page=page))
        except httpx.HTTPError:
            break
        soup = BeautifulSoup(html, "lxml")
        for a in soup.select("a[href]"):
            url = _abs_zol(a.get("href", ""))
            if not _ZOL_PATH_RE.search(url):
                continue
            if url in seen:
                continue
            name = a.get_text(" ", strip=True)
            if len(name) < 4:
                continue
            low = name.lower()
            if size and size not in low:
                continue
            if _score(name, tokens) < min_hit:
                continue
            seen.add(url)
            found.append({"name": name, "url": url, "score": _score(name, tokens)})
        if len(found) >= limit:
            break

    found.sort(key=lambda c: (-c["score"], len(c["name"])))
    return found[:limit]


async def _discover_via_zol_site(product: str, limit: int = 3) -> list[dict]:
    """用通用搜索 + site: 语法找 ZOL 页面，再从系列页里捞出机型详情链接。

    为什么加这条：ZOL 站内搜索接口长期 502/503，而 bing 对 ZOL 的收录很全，
    搜「小米15 site:detail.zol.com.cn」能直接拿到系列页，系列页里就有各机型的详情链接。
    这样「未写进种子表的新机型」也有机会被覆盖到。
    """
    import re

    tokens = _tokens(product)
    min_hit = min(len(tokens), max(2, len(tokens) - 1))
    size = _size_token(tokens)
    try:
        found = await web_search(f"{product} site:detail.zol.com.cn", top_k=6)
    except Exception:  # noqa: BLE001 - 搜索失败不该让比价整个挂掉
        return []

    cands: list[dict] = []
    seen: set[str] = set()
    for hit in found.get("results", []):
        if "detail.zol.com.cn" not in hit.get("domain", ""):
            continue
        url = _abs_zol(hit["url"])
        # 命中就是详情页，直接用
        if re.search(r"/index\d+\.shtml$", url):
            if url not in seen:
                seen.add(url)
                cands.append({"name": product, "url": url, "score": 99})
            continue
        # 命中系列页：翻页找机型详情链接
        try:
            html = await _http_get(url)
        except httpx.HTTPError:
            continue
        soup = BeautifulSoup(html, "lxml")
        for a in soup.select("a[href]"):
            u = _abs_zol(a.get("href", ""))
            if not _ZOL_PATH_RE.search(u) or u in seen:
                continue
            name = a.get_text(" ", strip=True)
            if len(name) < 5 or (size and size not in name.lower()):
                continue
            if _score(name, tokens) < min_hit:
                continue
            seen.add(u)
            cands.append({"name": name, "url": u, "score": _score(name, tokens)})
        if len(cands) >= limit:
            break

    cands.sort(key=lambda c: -c["score"])
    return cands[:limit]


async def _discover_from_zol_home(product: str, limit: int = 3) -> list[dict]:
    """在 ZOL 首页里找机型链接。

    为什么需要这条：bing 对「iPad Air」这类词压根不给 ZOL 的页面（试过 site: 语法也不行），
    但 ZOL 首页是不限流的，而且上面混着手机 / 平板 / 耳机各品类的热门机型，
    当作「通用发现页」比维护一堆类目 URL 靠谱。
    """
    tokens = _tokens(product)
    min_hit = min(len(tokens), max(2, len(tokens) - 1))
    size = _size_token(tokens)
    try:
        html = await _http_get(ZOL_HOME)
    except httpx.HTTPError:
        return []

    soup = BeautifulSoup(html, "lxml")
    cands: list[dict] = []
    seen: set[str] = set()
    for a in soup.select("a[href]"):
        u = _abs_zol(a.get("href", ""))
        if not _ZOL_PATH_RE.search(u) or u in seen:
            continue
        name = a.get_text(" ", strip=True)
        if len(name) < 5 or (size and size not in name.lower()):
            continue
        score = _score(name, tokens)
        if score < min_hit:
            continue
        seen.add(u)
        cands.append({"name": name, "url": u, "score": score})

    cands.sort(key=lambda c: (-c["score"], len(c["name"])))
    return cands[:limit]


SPEC_RE = r"[（(]([^）)]+)[）)]"


def _spec_of(product_name: str) -> str:
    """从商品名括号里取规格：苹果 iPhone 16（128GB）→ 128GB。"""
    import re

    m = re.search(SPEC_RE, product_name or "")
    return m.group(1).strip() if m else "标准版"


def _model_of(product_name: str) -> str:
    """取括号前的型号名：小米15 Ultra(12GB/256GB) → 小米15 Ultra。

    只按括号里的规格分组是不够的：小米15 和 小米15 Ultra 都是「12GB/256GB」，
    会被并成一组，得出「Ultra 比 小米15 还便宜」这种荒唐结论。
    """
    import re

    return re.split(SPEC_RE, product_name or "")[0].strip().lower() or "未知型号"


_CAP_RE = re.compile(r"(\d+)\s*(gb|tb|g|t)(?![a-z])", re.I)
_SIZE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:英寸|寸)")


def _query_specs(product: str) -> list[str]:
    """从用户的提问里拎出硬性规格：容量（128GB/256G）和屏幕尺寸（11英寸/13寸）。

    注意不能先去掉空格：「iPhone 16 128G」去掉空格会变成 16128G，
    正则里的空白匹配已经能跨过空格。
    """
    text = (product or "").lower()
    specs: list[str] = []
    for num, unit in _CAP_RE.findall(text):
        specs.append(f"{num}tb" if unit.lower().startswith("t") else f"{num}gb")
    for num in _SIZE_RE.findall(text):
        specs.append(f"{num}英寸")
    return specs


def _model_tokens(product: str) -> list[str]:
    """提问里的型号词，用来挡住「问 iPad Air 却返回 iPad mini」这种情况。"""
    toks = _tokens(product)
    return [t for t in toks if not re.fullmatch(r"\d+(?:gb|tb|g|t)?", t)]


def _norm_spec_text(text: str) -> str:
    """把页面里的规格写法归一：128G→128gb、13寸→13英寸。"""
    t = (text or "").lower().replace(" ", "").replace("英寸", "寸").replace("寸", "英寸")
    t = re.sub(r"(\d+)g(?![b])", r"\1gb", t)
    t = re.sub(r"(\d+)t(?![b])", r"\1tb", t)
    return t


def _spec_match(offer: dict, wanted: list[str]) -> bool:
    hay = _norm_spec_text(str(offer.get("product", "")) + str(offer.get("name", "")))
    return all(w in hay for w in wanted)


def _offer_matches(offer: dict, wanted: list[str], model_toks: list[str]) -> bool:
    """同时校验型号词和规格：问 iPad Air 256GB，就得是 Air 且 256GB。"""
    hay = _norm_spec_text(str(offer.get("product", "")) + str(offer.get("name", "")))
    if not all(t in hay for t in model_toks):
        return False
    return all(w in hay for w in wanted)


def _group_by_spec(matrix: list[dict]) -> list[dict]:
    """比价的最小可比较单位是「同型号 + 同规格」，两个维度都要分组。"""
    import re

    groups: dict[tuple[str, str], list[dict]] = {}
    for row in matrix:
        name = row.get("product", "")
        groups.setdefault((_model_of(name), _spec_of(name)), []).append(row)

    out = []
    for (model_key, spec), rows in groups.items():
        rows.sort(key=lambda x: x["price"])
        # 分组 key 用小写归一（iPhone 16 / iphone 16 算同一款），但展示要保留页面原始写法
        display_model = re.split(SPEC_RE, rows[0].get("product", ""))[0].strip() or model_key
        out.append({
            "model": display_model,
            "spec": spec,
            "count": len(rows),
            "lowest": rows[0],
            "highest": rows[-1],
            "spread": rows[-1]["price"] - rows[0]["price"],
            "offers": rows,
        })
    # 规格内价差大的排前面，方便一眼看到最值得买的
    out.sort(key=lambda g: -g["spread"])
    return out


async def _tool_price_compare(product: str, top_k: int = 3) -> dict:
    """一步到位：搜商品 → 抓详情页 → 抽「平台-价格」→ 按规格分组 → 汇总最低价。

    五条链路，可靠性从高到低：
      S   种子表 data/seeds.json（已知机型的详情页地址，直接打理，最稳）
      A   ZOL 搜索子域（能覆盖新机型，但容易被限流 503）
      A2  通用搜索 + site: 语法找 ZOL 系列页
      A3  ZOL 首页发现（首页不限流，上面混着各品类的热门机型）
      A'  ZOL 分类列表页（搜索挂了时的备用入口）
      B   通用搜索引擎兜底（前者都没拿到报价才走）

    设计取舍：演示时可靠性 > 覆盖率，所以把「已知机型」固化下来，
    新机型再靠 A/A2/A3 去发现，并把发现结果顺手写回缓存。
    """
    cache_key = f"{product}|{top_k}"
    hit = _PC_CACHE.get(cache_key)
    if hit and time.time() - hit[0] < _PC_TTL:
        # 缓存也得过一遍型号/规格校验：老版本的缓存是「iPad Air 256GB → 华为 MatePad Air」这种
        # 张冠李戴的结果，直接吐出去等于把错误又播一遍。对不上就当没命中，重新抓。
        want = _query_specs(product)
        toks = _model_tokens(product)
        cached_offers = hit[1].get("offers") or []
        if not (want or toks) or any(_offer_matches(o, want, toks) for o in cached_offers):
            return {**hit[1], "cached": True}

    traced: list[dict] = []
    matrix: list[dict] = []
    pages: list[dict] = []

    toks = _tokens(product)
    size = _size_token(toks)

    async def run_probes(cands: list[dict], source: str) -> list[dict]:
        """并发抓详情页，抽报价。按用户指定的容量做一次过滤。"""
        if not cands:
            return []
        probes = await asyncio.gather(*(_probe_offers(c["url"]) for c in cands))
        rows: list[dict] = []
        for cand, p in zip(cands, probes):
            name = p.get("name") or cand["name"]
            pages.append({"url": p["url"], "name": name, "ok": p["ok"]})
            if size and size not in name.lower():
                continue  # 用户点名 128G，就不拿 256G 的价格来凑数
            for o in p.get("offers") or []:
                rows.append({"platform": o["platform"], "price": o["price"],
                             "source": source, "url": p["url"], "product": name})
        return rows

    # ---- 链路 S：种子表 ----
    seed = _seed_cands(product)
    if seed:
        traced.append({"step": "seed_table", "found": len(seed)})
        matrix = await run_probes(seed, "zol.com.cn")

    # ---- 链路 A：ZOL 搜索 ----
    if not matrix:
        zol_cands: list[dict] = []
        try:
            # 依次尝试：全名 → 品牌+型号（空格）→ 品牌+型号（紧凑，中文站更吃这套）
            tried = [product]
            if len(toks) > 1:
                tried.append(" ".join(toks[:2]))
                tried.append("".join(toks[:2]))
            for q in tried:
                zol_html = await _http_get(ZOL_SEARCH, params={"kword": q})
                zol_cands = _parse_zol_search(zol_html, product, limit=top_k)
                traced.append({"step": "zol_search", "query": q, "found": len(zol_cands)})
                if zol_cands:
                    break
        except httpx.HTTPError as exc:
            traced.append({"step": "zol_search", "error": str(exc)[:60]})

        if zol_cands:
            matrix = await run_probes(zol_cands, "zol.com.cn")

    # ---- 链路 A2：通用搜索 + site: 语法找 ZOL 系列页（站内搜索 503 时的主路）----
    if not matrix:
        try:
            site_cands = await _discover_via_zol_site(product, limit=top_k)
            traced.append({"step": "zol_site_search", "found": len(site_cands)})
            matrix = await run_probes(site_cands, "zol.com.cn")
        except Exception as exc:  # noqa: BLE001
            traced.append({"step": "zol_site_search", "error": str(exc)[:60]})

    # ---- 链路 A3：ZOL 首页发现（site: 搜索拿不到时的第三条路）----
    if not matrix:
        try:
            home_cands = await _discover_from_zol_home(product, limit=top_k)
            traced.append({"step": "zol_home", "found": len(home_cands)})
            matrix = await run_probes(home_cands, "zol.com.cn")
        except Exception as exc:  # noqa: BLE001
            traced.append({"step": "zol_home", "error": str(exc)[:60]})

    # ---- 链路 A'：列表页兜底（搜索被封时用）----
    if not matrix:
        try:
            zol_cands = await _zol_list_fallback(product, limit=top_k)
            traced.append({"step": "zol_list_fallback", "found": len(zol_cands)})
            matrix = await run_probes(zol_cands, "zol.com.cn")
        except Exception as exc:  # noqa: BLE001
            traced.append({"step": "zol_list_fallback", "error": str(exc)[:60]})

    # ---- 链路 B：通用搜索兜底 ----
    search = {"count": 0, "results": []}
    if not matrix:
        search = await web_search(f"{product} 报价 价格", top_k=top_k * 2)
        priority = ("jd.com", "tmall.com", "suning.com", "zol.com.cn", "pconline.com.cn")
        ranked = sorted(
            search["results"],
            key=lambda r: next((i for i, p in enumerate(priority) if p in r["domain"]), len(priority)),
        )
        for h in ranked[:top_k]:
            p = await _probe_offers(h["url"])
            pages.append({"url": p["url"], "name": p.get("name", ""), "ok": p["ok"]})
            for o in p.get("offers") or []:
                matrix.append({"platform": o["platform"], "price": o["price"],
                               "source": h["domain"], "url": p["url"], "product": p.get("name", "")})
            if p.get("single_price") and not p.get("offers"):
                matrix.append({"platform": h["domain"], "price": p["single_price"]["price"],
                               "source": h["domain"], "url": p["url"], "product": p.get("name", "")})

    matrix.sort(key=lambda x: x["price"])

    # 用户写了明确规格（256GB、13英寸）时，把明显不是同一款的报价剔掉。
    # 不剔的话「iPad Air 256GB」会拿 11英寸 128GB 的 3699 冒充，数字对不上型号。
    wanted = _query_specs(product)
    model_toks = _model_tokens(product)
    if (wanted or model_toks) and matrix:
        kept = [m for m in matrix if _offer_matches(m, wanted, model_toks)]
        if kept:
            matrix = kept
        elif matrix:
            traced.append({"step": "spec_filter", "wanted": wanted, "model": model_toks,
                           "dropped": len(matrix), "reason": "抓到的都不是这个型号/规格"})
            matrix = []

    groups = _group_by_spec(matrix)
    payload = {
        "product": product,
        "offer_count": len(matrix),
        "group_count": len(groups),
        "groups": groups,
        "best": matrix[0] if matrix else None,
        "spread": (matrix[-1]["price"] - matrix[0]["price"]) if len(matrix) >= 2 else 0,
        "offers": matrix[:20],
        "pages": pages,
        "search_count": search["count"],
        "trace": traced,
    }
    if matrix:  # 只缓存成功结果，失败的不占位，下次还能重试
        _PC_CACHE[cache_key] = (time.time(), payload)
        _save_cache()
    return payload


TOOLS: dict[str, Tool] = {
    t.name: t
    for t in (
        Tool(
            name="web_search",
            description=(
                "用搜索引擎检索网页，返回标题、链接、摘要。查找商品页、资讯、资料时先调用它。"
                "背后是多路并行 + 融合排序（官方搜索 API + 两个抓页引擎），无需关心具体来源。"
                "中文长句建议拆成 2-4 个关键词，太长会被搜索引擎错误分词。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "搜索关键词，越短越准"},
                    "top_k": {"type": "integer", "description": "返回条数，默认 8", "default": 8},
                },
                "required": ["query"],
            },
            handler=_tool_web_search,
        ),
        Tool(
            name="web_fetch",
            description=(
                "抓取指定 URL，返回正文纯文本，同时返回页面内链接列表 links（文档类排在前面）。"
                "读某个页面的具体内容时调用；当答案藏在正式文件里（年报、公告、白皮书、法规、榜单等）时，"
                "先抓发布方的列表页，再从 links 里挑原文直链继续抓。图片链接无法读取正文。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "完整 http/https 链接"},
                    "max_chars": {"type": "integer", "description": "正文最大字符数，默认 6000", "default": 6000},
                },
                "required": ["url"],
            },
            handler=_tool_web_fetch,
        ),
        Tool(
            name="price_compare",
            description="跨平台比价：输入商品名，自动搜索并抓取多个电商/聚合页面，抽取「平台-价格」并给出最低价。做比价任务优先用它。",
            parameters={
                "type": "object",
                "properties": {
                    "product": {"type": "string", "description": "商品名，例如 iPhone 16 128G"},
                    "top_k": {"type": "integer", "description": "抓取的候选页数量，默认 6", "default": 6},
                },
                "required": ["product"],
            },
            handler=_tool_price_compare,
        ),
    )
}


def schemas() -> list[dict]:
    return [t.schema() for t in TOOLS.values()]


async def dispatch(name: str, arguments: str | dict) -> tuple[Any, str | None]:
    """执行工具。返回 (结果, 错误信息)。异常一律转成错误文本回给模型，不让 agent 崩掉。"""
    tool = TOOLS.get(name)
    if tool is None:
        return None, f"未知工具：{name}"
    try:
        args = json.loads(arguments) if isinstance(arguments, str) else (arguments or {})
    except json.JSONDecodeError as exc:
        return None, f"参数不是合法 JSON：{exc}"
    try:
        return await tool.handler(**args), None
    except FetchError as exc:
        return None, f"抓取失败：{exc}"
    except TypeError as exc:
        return None, f"参数不匹配：{exc}"
    except Exception as exc:  # 兜底，保证 loop 不中断
        return None, f"{type(exc).__name__}: {str(exc)[:120]}"
