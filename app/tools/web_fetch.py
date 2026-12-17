"""web_fetch —— 抓取网页并抽取正文。

要点：
  0) 出口阶梯（同一页最多四道出口，前一道失败才换下一道）：
     DeepSeek Fetch API → 本地桌面 UA → 本地移动 UA → 第三方抓取服务（firecrawl）；
     「本机被 403 挡住」和「页面拿不到」是两件事，换出口是通用解法，与站点内容无关；
  1) SSRF 防护：拒绝内网 / 回环 / 云元数据地址，避免工具被当成内网探针；
  2) 编码兜底：很多国内站点 Content-Type 不带 charset，靠 apparent_encoding 修；
  3) 正文抽取：先剥壳（script/style/nav/footer），再按「文本密度」挑主块。
"""
from __future__ import annotations

import ipaddress
import json
import re
import time
import urllib.parse
from io import BytesIO

import httpx
from bs4 import BeautifulSoup

from ..config import settings

_STRIP_TAGS = ("script", "style", "noscript", "iframe", "svg", "canvas", "form")
_STRIP_CLASS = ("nav", "footer", "header", "sidebar", "comment", "advert", "breadcrumb")
_BLOCKED_HOSTS = {"metadata.google.internal", "169.254.169.254"}

# 部分站点桌面 UA 直接 403，换移动 UA 往往能拿到完整页面
_UA_MOBILE = ("Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) "
               "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.0 Mobile/15E148 Safari/604.1")


class FetchError(RuntimeError):
    pass


# ---------- 域名熔断 ----------
# 有些站点对这台机器是整站封锁的（403、连接超时、TLS 握手失败）。
# 之前的表现是：同一个域名被抓 4 次、全部失败，时间预算全烧在撞同一堵墙上。
# 这里记一个失败计数，同一域名连续失败 2 次就冷却，期间直接把「别再来」告诉模型，
# 让它转向镜像站、网页快照或搜索摘要——而不是换个 URL 继续撞。
_HOST_FAIL: dict[str, tuple[int, float]] = {}
_HOST_FAIL_LIMIT = 2
_HOST_COOLDOWN = 180.0


def _host_of(url: str) -> str:
    return (urllib.parse.urlparse(url).netloc or "").lower()


def _mark_host_fail(url: str) -> None:
    host = _host_of(url)
    if not host:
        return
    cnt, _ = _HOST_FAIL.get(host, (0, 0.0))
    cnt += 1
    until = time.time() + _HOST_COOLDOWN if cnt >= _HOST_FAIL_LIMIT else 0.0
    _HOST_FAIL[host] = (cnt, until)


def _host_cooldown_left(url: str) -> float:
    _, until = _HOST_FAIL.get(_host_of(url), (0, 0.0))
    left = until - time.time()
    return left if left > 0 else 0.0


def _clear_host_fail(url: str) -> None:
    _HOST_FAIL.pop(_host_of(url), None)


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


def _extract_pdf(data: bytes) -> str:
    """提取 PDF 文本：pypdf → PyPDF2 → pdfminer 三路尝试。

    跑分机器上是 Python 3.8 + 老 pip，能装上哪个库不确定，所以不能只认 pypdf。
    三个都没有时抛出可复制的安装命令，而不是静默返回空串。
    """
    readers = []
    try:
        from pypdf import PdfReader as R1
        readers.append(("pypdf", R1))
    except ImportError:
        pass
    try:
        from PyPDF2 import PdfReader as R2
        readers.append(("PyPDF2", R2))
    except ImportError:
        pass

    for label, reader_cls in readers:
        try:
            reader = reader_cls(BytesIO(data))
            parts = [(page.extract_text() or "") for page in reader.pages]
            text = "\n".join(p for p in parts if p).strip()
            if text:
                return text
        except Exception:
            continue  # 加密/损坏/版本不兼容，换下一个库

    try:
        from pdfminer.high_level import extract_text as pm_extract
    except ImportError:
        pm_extract = None
    if pm_extract is not None:
        try:
            text = (pm_extract(BytesIO(data)) or "").strip()
            if text:
                return text
        except Exception:
            pass

    raise FetchError("PDF 无法提取文本：请安装任一解析库——pip install pypdf")


# ---------- 页面内链接抽取 ----------
# 财报、招股书、监管公告的具体数字几乎只存在于 PDF 里，而搜索引擎基本不索引这些 PDF。
# 唯一可行路线是：打开「公告列表页」→ 从页面里挑出 PDF 直链 → 再抓那个 PDF。
# 所以 web_fetch 必须把页面里的链接交给模型，只给正文等于把这条路堵死。
_DOC_EXT_RE = re.compile(r"\.(pdf|xlsx?|docx?|csv)(?:[?#]|$)", re.I)
_DOC_LABEL_HINT = (
    "公告", "财报", "年报", "中报", "季报", "报告", "招股", "章程", "通函",
    "下载", "announcement", "annual", "interim", "results", "prospectus", "filing",
)


def _extract_links(
    html: str, base_url: str, doc_limit: int = 40, plain_limit: int = 12
) -> list[str]:
    """抽取页面内链接，文档类（PDF/表格）和疑似公告的排前面。

    返回 "标题 | 绝对URL" 的扁平字符串列表——比嵌套对象省 token，
    模型也更容易直接拿去当下一轮 web_fetch 的参数。

    限额分两档：页面里真有文档链接时给足 40 条（列表页可能很长，PDF 藏在后面）；
    只是普通资讯页时只给 12 条，避免每轮都往上下文里灌一堆导航链接。
    """
    soup = BeautifulSoup(html, "lxml")
    seen: set[str] = set()
    docs: list[str] = []
    others: list[str] = []

    for a in soup.find_all("a", href=True):
        href = (a.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        url = urllib.parse.urljoin(base_url, href)
        if not url.lower().startswith(("http://", "https://")) or url in seen:
            continue
        seen.add(url)
        label = " ".join((a.get_text(" ", strip=True) or "").split())[:80]
        item = f"{label or '(无标题)'} | {url}"
        low = label.lower()
        if _DOC_EXT_RE.search(url) or any(k in low for k in _DOC_LABEL_HINT):
            docs.append(item)
        else:
            others.append(item)

    if docs:
        return (docs + others)[:doc_limit]
    return others[:plain_limit]


# ---------- 图片 OCR（纯 Python，不依赖系统 tesseract） ----------
# 跑分机器没有 sudo、装不了 tesseract，但 pip 装 rapidocr-onnxruntime 是可行的：
# 推理引擎和模型都打在 wheel 里，不需要任何系统级依赖。
# 这是「平台模型不支持视觉输入」时的唯一兜底，能救回线索全在索引图里的那几道题。
_OCR_ENGINE = None


def _get_ocr_engine():
    global _OCR_ENGINE
    if _OCR_ENGINE is None:
        from rapidocr_onnxruntime import RapidOCR

        _OCR_ENGINE = RapidOCR()
    return _OCR_ENGINE


def _ocr_image(data: bytes) -> str:
    """对图片字节做 OCR，返回识别文本；库缺失时给出可复制的安装命令。"""
    try:
        import numpy as np
        from PIL import Image
    except ImportError as exc:
        raise FetchError(f"图片 OCR 需要 numpy 与 Pillow：pip install numpy pillow（{exc}）")

    try:
        engine = _get_ocr_engine()
    except ImportError as exc:
        raise FetchError(
            f"图片 OCR 库不可用（{exc}）。本机装好 OCR 后可重试：pip install rapidocr-onnxruntime；"
            "若报 libGL.so.1 缺失（opencv-python 需要系统 OpenGL，无 sudo 装不了），"
            "改装无头版：pip uninstall -y opencv-python && pip install opencv-python-headless"
        )

    try:
        img = np.array(Image.open(BytesIO(data)).convert("RGB"))
        result, _ = engine(img)
    except Exception as exc:
        raise FetchError(f"图片 OCR 执行失败：{type(exc).__name__}: {exc}")

    lines = []
    for seg in result or []:
        # RapidOCR 每行返回 [检测框, 文本, 置信度]
        if len(seg) >= 2 and seg[1]:
            lines.append(str(seg[1]))
    text = "\n".join(lines).strip()
    if not text:
        raise FetchError("图片里没识别到文字（可能是纯照片或图表）。工具链不支持读图，不要重复抓同一张图")
    return text


_FENCE_PREFIX_RE = re.compile(r"^```(?:json|markdown|html|text)?\s*")
_FENCE_SUFFIX = "```"


def _strip_code_fence(text: str) -> str:
    """去掉 Markdown 代码围栏。

    第三方抓取服务把 JSON 接口的结果原样包进 ```json ... ``` 再返回，
    不去围栏的话 json.loads 会直接失败。
    """
    text = text.strip()
    if text.startswith("```"):
        text = _FENCE_PREFIX_RE.sub("", text, count=1)
    if text.endswith(_FENCE_SUFFIX):
        text = text[: -len(_FENCE_SUFFIX)]
    return text.strip()


_IMG_IN_TEXT_RE = re.compile(
    r"!\[[^\]]*\]\((https?://[^)\s]+)\)|(https?://[^\s)\"'<>]+\.(?:jpg|jpeg|png|webp|gif)(?:\?[^\s)\"'<>]*)?)",
    re.I,
)


def _extract_image_urls(text: str, limit: int = 6) -> list[str]:
    """从 Markdown 正文里挑出图片地址（`![alt](url)` 或裸图片链接）。"""
    out: list[str] = []
    for m in _IMG_IN_TEXT_RE.finditer(text or ""):
        u = (m.group(1) or m.group(2) or "").strip()
        if u and u not in out:
            out.append(u)
        if len(out) >= limit:
            break
    return out


def _extract_html_images(html: str, base_url: str, limit: int = 6) -> list[str]:
    """从 HTML 里挑出图片地址：很多榜单/名单/图表只存在于 <img> 里。"""
    try:
        soup = BeautifulSoup(html, "lxml")
    except Exception:
        return []
    out: list[str] = []
    for img in soup.find_all("img"):
        src = (img.get("src") or img.get("data-src") or img.get("data-original") or "").strip()
        if not src:
            continue
        u = urllib.parse.urljoin(base_url, src)
        if not u.lower().startswith(("http://", "https://")):
            continue
        # 1px 占位图、图标不算证据
        if re.search(r"(spacer|blank|pixel|1x1)\.(gif|png)", u, re.I):
            continue
        if u not in out:
            out.append(u)
        if len(out) >= limit:
            break
    return out


_DATE_RE = re.compile(r"(?:20\d{2})\s*[-/.年]\s*\d{1,2}\s*[-/.月]\s*\d{1,2}")


def _text_score(text: str) -> float:
    """粗评正文信息量：长度 + 日期出现次数。列表页（通知/榜单）的日期密度高，
    第三方 reader 只抽到页脚/导航时日期为 0，即使字数差不多也能区分开。"""
    return len(text) / 100.0 + 5.0 * len(_DATE_RE.findall(text))


def _pack(url: str, title: str, text: str, via: str, max_chars: int, started: float) -> dict:
    """把一次成功的抓取打包成统一返回结构（正文一律按 max_chars 截断）。"""
    truncated = len(text) > max_chars
    return {
        "url": url,
        "status": 200,
        "title": title,
        "chars": len(text),
        "truncated": truncated,
        "text": text[:max_chars],
        **({"images": imgs} if (imgs := _extract_image_urls(text)) else {}),
        "via": via,
        "elapsed_ms": int((time.perf_counter() - started) * 1000),
    }


async def _fetch_via_firecrawl(url: str) -> tuple[str, str] | None:
    """换出口：本地直连被挡住时，借第三方抓取服务再试一次。

    这是「出口阶梯」中的一级，不是某类站点的专用通道：
    触发条件是「上一级出口失败」，与网址内容无关。
    没配 key、额度用尽、鉴权失败、服务异常一律返回 None，交给上层报错。
    """
    if not settings.firecrawl_api_key:
        return None

    endpoint = settings.firecrawl_base + "/v2/scrape"
    headers = {
        "Authorization": f"Bearer {settings.firecrawl_api_key}",
        "Content-Type": "application/json",
    }
    # 抓取服务本身较慢，给它比本地更宽的超时；只有正文，不要整页壳子
    payload = {"url": url, "formats": ["markdown"], "onlyMainContent": True}
    try:
        async with httpx.AsyncClient(timeout=max(settings.http_timeout * 2, 30)) as client:
            resp = await client.post(endpoint, json=payload, headers=headers)
    except httpx.HTTPError:
        return None

    if resp.status_code != 200:
        return None
    try:
        data = resp.json()
    except ValueError:
        return None
    if not data.get("success"):
        return None

    body = data.get("data") or {}
    text = _strip_code_fence(str(body.get("markdown") or ""))
    if not text and body.get("json"):
        text = json.dumps(body["json"], ensure_ascii=False)
    if not text:
        return None

    meta = body.get("metadata") or {}
    return str(meta.get("title") or "").strip(), text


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

    left = _host_cooldown_left(url)
    if left > 0:
        host = _host_of(url)
        # 熔断记的是「本机这条网络栈打不开这个域名」，不等于页面拿不到。
        # 冷却期内先换出口（第三方抓取服务）试一次，成功就照常返回。
        got = await _fetch_via_firecrawl(url)
        if got is not None:
            _clear_host_fail(url)
            title, text = got
            return _pack(url, title, text, "firecrawl", max_chars, started)
        raise FetchError(
            f"「{host}」已连续抓取失败 {_HOST_FAIL_LIMIT} 次，判定该站点不可达，冷却 {int(left)} 秒。"
            "不要再用这个域名重试；改用镜像站、网页快照，或直接从搜索结果的摘要里取答案。"
        )

    max_chars = max_chars or settings.max_fetch_chars
    started = time.perf_counter()

    # auto：有 key 先走官方 API（返回 Markdown，比本地解析更干净），失败再回落
    api_fallback: dict | None = None
    if settings.fetch_backend in ("auto", "deepseek"):
        got = await _fetch_via_api(url)
        if got is not None:
            title, text = got
            _clear_host_fail(url)
            truncated = len(text) > max_chars
            res = {
                "url": url,
                "status": 200,
                "title": title,
                "chars": len(text),
                "truncated": truncated,
                "text": text[:max_chars],
                **({"images": imgs} if (imgs := _extract_image_urls(text)) else {}),
                "via": "deepseek",
                "elapsed_ms": int((time.perf_counter() - started) * 1000),
            }
            # 正文过短（<600 字）时怀疑 reader 只抽到了页脚/导航（如动态栏目页），
            # 先记下结果，再让本地解析试一次，谁的信息量分高用谁。
            if len(text.strip()) >= 600 or settings.fetch_backend == "deepseek":
                return res
            api_fallback = res
        elif settings.fetch_backend == "deepseek":
            raise FetchError("DeepSeek Fetch 没能返回正文（URL 不可用或被安全策略拒绝）")

    desktop_headers = {
        "User-Agent": settings.user_agent,
        "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    mobile_headers = {**desktop_headers, "User-Agent": _UA_MOBILE}

    resp = None
    last_err: Exception | None = None
    for headers in (desktop_headers, mobile_headers):
        try:
            async with httpx.AsyncClient(
                timeout=settings.http_timeout, follow_redirects=True, headers=headers
            ) as client:
                resp = await client.get(url)
        except httpx.HTTPError as exc:
            last_err = exc
            continue
        if resp.status_code < 400:
            break

    if resp is None or resp.status_code >= 400:
        if api_fallback is not None:
            return api_fallback
        detail = resp.status_code if resp is not None else f"{type(last_err).__name__}: {last_err}"
        # 换出口：本机这条网络栈被挡住了（403 / 超时 / 5xx），不代表页面本身拿不到。
        # 借第三方抓取服务的出口再试一次，成功就当普通正文返回，失败才认输。
        got = await _fetch_via_firecrawl(url)
        if got is not None:
            _clear_host_fail(url)
            title, text = got
            return _pack(url, title, text, "firecrawl", max_chars, started)
        _mark_host_fail(url)
        raise FetchError(f"抓取失败：{detail}（{url}）")

    _clear_host_fail(url)

    ctype = resp.headers.get("content-type", "").lower()

    # 图片要单独识别：之前落到「非 HTML 内容」那一支，模型只会看到一句模糊的跳过提示，
    # 既不知道这是图、也不知道该改用视觉能力，于是默认「读不到」草草收场。
    # 现在先试本地 OCR（能救回索引图上的文字），失败才报错说明两条解法。
    if ctype.startswith("image/") or url.lower().split("?")[0].endswith(
        (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")
    ):
        text = _ocr_image(resp.content)
        truncated = len(text) > max_chars
        return {
            "url": str(resp.url),
            "status": resp.status_code,
            "title": "",
            "chars": len(text),
            "truncated": truncated,
            "text": text[:max_chars],
            "via": "local-ocr",
            "elapsed_ms": int((time.perf_counter() - started) * 1000),
        }

    if "pdf" in ctype or url.lower().split("?")[0].endswith(".pdf"):
        text = _extract_pdf(resp.content)
        truncated = len(text) > max_chars
        return {
            "url": str(resp.url),
            "status": resp.status_code,
            "title": "",
            "chars": len(text),
            "truncated": truncated,
            "text": text[:max_chars],
            "via": "local-pdf",
            "elapsed_ms": int((time.perf_counter() - started) * 1000),
        }

    # 国内站点常不给 charset，httpx 默认按 utf-8 解；GBK 页面靠下面的兜底重解
    if not resp.charset_encoding and "gb" in ctype.lower():
        resp.encoding = "gb18030"

    # 按内容类型分流，而不是「不是 HTML 就当失败」。
    # 很多站点的数据接口（例如 /api/v4/xxx）返回的就是 JSON，那已经是正文本身，
    # 之前在这条分支直接抛错，等于把已经到手的数据扔掉了。
    route = "html" if ("html" in ctype or "xml" in ctype or not ctype) else ""
    if not route:
        head = resp.text.lstrip()[:1]
        if "json" in ctype or head in ("{", "["):
            route = "json"
        elif "text" in ctype:
            route = "text"

    if route in ("json", "text"):
        raw = _strip_code_fence(resp.text)
        if not raw:
            raise FetchError(f"内容为空（{ctype or '未知'}）")
        if route == "json":
            # 结构化数据不能按 max_chars 硬切：JSON 的正文 text 和图片 pic_infos
            # 往往排在 id / created_at 这些头部字段之后，截到 6000 字就把它们扔了，
            # 后面再怎么压缩都只剩时间戳。这里放宽上限，交给 core 的 _condense_json
            # 解析后按题干挑字段（最终回灌模型仍只有 1200 字）。
            cap = max(max_chars, 30000)
            imgs = _extract_image_urls(raw.replace("\\/", "/"))
            return {
                "url": str(resp.url),
                "status": resp.status_code,
                "title": "",
                "chars": len(raw),
                "truncated": len(raw) > cap,
                **({"images": imgs} if imgs else {}),
                "text": raw[:cap],
                "via": "local-json",
                "elapsed_ms": int((time.perf_counter() - started) * 1000),
            }
        truncated = len(raw) > max_chars
        return {
            "url": str(resp.url),
            "status": resp.status_code,
            "title": "",
            "chars": len(raw),
            "truncated": truncated,
            "text": raw[:max_chars],
            "via": "local-text",
            "elapsed_ms": int((time.perf_counter() - started) * 1000),
        }

    if route != "html":
        raise FetchError(f"非 HTML 内容（{ctype or '未知'}），跳过")

    title, text = extract_main_text(resp.text)
    links = _extract_links(resp.text, str(resp.url))
    images = _extract_html_images(resp.text, str(resp.url))
    if api_fallback is not None and _text_score(api_fallback["text"]) >= _text_score(text):
        return api_fallback
    truncated = len(text) > max_chars
    return {
        "url": str(resp.url),
        "status": resp.status_code,
        "title": title,
        "chars": len(text),
        "truncated": truncated,
        # links 放在 text 前面：工具结果回灌模型时会按 8000 字符截断，
        # 正文在前会把链接列表整段挤掉，而链接恰恰是「列表页 → PDF 直链」的关键。
        "links": links,
        **({"images": images} if images else {}),
        "text": text[:max_chars],
        "via": "local",
        "elapsed_ms": int((time.perf_counter() - started) * 1000),
    }
