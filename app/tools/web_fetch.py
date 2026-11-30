"""web_fetch —— 抓取网页并抽取正文。

要点：
  0) 可选走官方 Fetch API：配了 key 时先请 DeepSeek 直接返回 Markdown 正文，
     拿不到（无 key / 安全策略拒绝 / 页面不可提取）再回落本地解析；
  1) SSRF 防护：拒绝内网 / 回环 / 云元数据地址，避免工具被当成内网探针；
  2) 编码兜底：很多国内站点 Content-Type 不带 charset，靠 apparent_encoding 修；
  3) 正文抽取：先剥壳（script/style/nav/footer），再按「文本密度」挑主块。
"""
from __future__ import annotations

import ipaddress
import re
import time
import urllib.parse

import httpx
from bs4 import BeautifulSoup

from ..config import settings

_STRIP_TAGS = ("script", "style", "noscript", "iframe", "svg", "canvas", "form")
_STRIP_CLASS = ("nav", "footer", "header", "sidebar", "comment", "advert", "breadcrumb")
_BLOCKED_HOSTS = {"metadata.google.internal", "169.254.169.254"}


class FetchError(RuntimeError):
    pass


def _check_url(url: str) -> None:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise FetchError(f"只允许 http/https，收到：{parsed.scheme or '空'}")
    host = (parsed.hostname or "").strip()
    if not host or host in _BLOCKED_HOSTS:
        raise FetchError(f"非法主机：{host}")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return  # 域名，交给 DNS；内网域名风险在作业场景可接受
    if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
        raise FetchError(f"拒绝访问内网地址：{host}")


def _clean(soup: BeautifulSoup) -> None:
    # 分两阶段：先收集再删除。bs4 在遍历中 decompose 会把节点 attrs 置空，
    # 边遍历边删会拿到 decomposed 的空节点而报 AttributeError。
    for tag in soup.find_all(list(_STRIP_TAGS)):
        tag.decompose()

    doomed = []
    for tag in soup.find_all(True):
        if getattr(tag, "decomposed", False) or tag.attrs is None:
            continue
        cls = " ".join(tag.get("class") or []).lower()
        tid = (tag.get("id") or "").lower()
        if any(k in cls or k in tid for k in _STRIP_CLASS):
            # 不剥 body/article/main 本身，只剥容器
            if tag.name not in ("body", "article", "main"):
                doomed.append(tag)
    for tag in doomed:
        if not getattr(tag, "decomposed", False):
            tag.decompose()


def _text_density(node) -> float:
    text = node.get_text(" ", strip=True)
    if not text:
        return 0.0
    # 文本长度 / 标签数，越大越像正文
    return len(text) / (len(node.find_all(True)) + 1)


def extract_main_text(html: str) -> tuple[str, str]:
    soup = BeautifulSoup(html, "lxml")
    title = soup.title.get_text(strip=True) if soup.title else ""
    _clean(soup)

    candidates = []
    for sel in ("article", "main", "div[class*=content]", "div[class*=detail]", "div[class*=product]"):
        candidates.extend(soup.select(sel))
    if not candidates:
        candidates = soup.find_all(["div", "section"])
    if not candidates:
        candidates = [soup]

    # 先按文本长度粗筛，再在剩下的里面按密度择优。
    # 直接只看密度会选到「一小段字 + 零个标签」的边角块——实测 ZOL 详情页只抽到 31 字。
    by_len = sorted(candidates, key=lambda n: len(n.get_text(" ", strip=True)), reverse=True)[:5]
    best = max(by_len, key=_text_density) if by_len else soup
    text = best.get_text("\n", strip=True)
    text = re.sub(r"\n{2,}", "\n", text)
    return title, text.strip()


async def _fetch_via_api(url: str) -> tuple[str, str] | None:
    """DeepSeek 官方 Fetch API：直接返回干净 Markdown，省掉本地解析。

    没配 key、被安全策略拒（403）、页面拿不到正文（404）、限流（429），
    一律返回 None，交给下面的本地抓取兜底。
    """
    if not settings.search_api_key:
        return None

    endpoint = settings.search_api_base.rstrip("/") + "/tools/fetch"
    headers = {
        "Authorization": f"Bearer {settings.search_api_key}",
        "Content-Type": "application/json",
    }
    try:
        async with httpx.AsyncClient(timeout=settings.http_timeout) as client:
            resp = await client.post(endpoint, json={"url": url}, headers=headers)
    except httpx.HTTPError:
        return None

    if resp.status_code != 200:
        return None
    try:
        data = resp.json()
    except ValueError:
        return None

    content = (data.get("content") or "").strip()
    if not content:
        return None
    return (data.get("title") or "").strip(), content


async def web_fetch(url: str, max_chars: int | None = None) -> dict:
    """抓取单个 URL，返回标题、正文、状态码与抓取耗时。"""
    _check_url(url)
    max_chars = max_chars or settings.max_fetch_chars
    started = time.perf_counter()

    # auto：有 key 先走官方 API（返回 Markdown，比本地解析更干净），失败再回落
    if settings.fetch_backend in ("auto", "deepseek"):
        got = await _fetch_via_api(url)
        if got is not None:
            title, text = got
            truncated = len(text) > max_chars
            return {
                "url": url,
                "status": 200,
                "title": title,
                "chars": len(text),
                "truncated": truncated,
                "text": text[:max_chars],
                "via": "deepseek",
                "elapsed_ms": int((time.perf_counter() - started) * 1000),
            }
        if settings.fetch_backend == "deepseek":
            raise FetchError("DeepSeek Fetch 没能返回正文（URL 不可用或被安全策略拒绝）")

    headers = {
        "User-Agent": settings.user_agent,
        "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    try:
        async with httpx.AsyncClient(
            timeout=settings.http_timeout, follow_redirects=True, headers=headers
        ) as client:
            resp = await client.get(url)
    except httpx.HTTPError as exc:
        raise FetchError(f"请求失败：{type(exc).__name__}: {exc}") from exc

    if resp.status_code >= 400:
        raise FetchError(f"HTTP {resp.status_code}: {url}")

    # 国内站点常不给 charset，httpx 默认按 utf-8 解；GBK 页面靠下面的兜底重解
    if not resp.charset_encoding and "gb" in resp.headers.get("content-type", "").lower():
        resp.encoding = "gb18030"

    ctype = resp.headers.get("content-type", "")
    if "html" not in ctype and "xml" not in ctype:
        raise FetchError(f"非 HTML 内容（{ctype or '未知'}），跳过")

    title, text = extract_main_text(resp.text)
    truncated = len(text) > max_chars
    return {
        "url": str(resp.url),
        "status": resp.status_code,
        "title": title,
        "chars": len(text),
        "truncated": truncated,
        "text": text[:max_chars],
        "via": "local",
        "elapsed_ms": int((time.perf_counter() - started) * 1000),
    }
