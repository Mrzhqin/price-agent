"""最小形态 agent（DSH = Deep Search Helper）的核心循环。

一个 agent 的最小形态 = 大模型 + 一组工具 + 一个「想 → 做 → 看结果 → 再想」的循环。
本项目把循环写得很白，方便课上逐行讲：
    step 1  模型看任务，决定调哪个工具
    step 2  我们执行工具，把结果塞回对话
    step 3  模型看到结果，要么继续调工具，要么给出最终回答
    超过 max_steps 强制收口，避免死循环烧额度

没有 API Key 时切到规则版规划器（_run_mock）：循环结构完全一样，
只是"想"这一步由规则代替模型，保证课堂演示不会因为断网/欠费翻车。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import time
from typing import AsyncIterator

from ..config import settings
from ..tools.registry import dispatch, schemas
from .llm import LLMClient, LLMError, parse_arguments

SYSTEM_PROMPT = """你是「DSH 搜索助手」，一个能用工具查证的搜索型 agent：先查证，再回答，查不到就如实说明。

可用工具：
1. web_search —— 通用网页检索。问资讯、人物、机构、事件、数字、年份、编号、出处、概念时优先用它。
2. web_fetch —— 抓网页或 PDF，返回正文 text、页面内链接 links（PDF/公告类排在前面），有图时还会给 images（页面里的图片地址）。核对原文、找下一层文档时都用它；结果里的 images 同样可以交给 web_fetch 打开，图片会走 OCR 把图里的文字识出来——榜单截图、图表、表格图这类证据只存在于图片里时，必须去读图。
3. price_compare —— 仅当用户明确问商品报价、比价、哪家便宜时才用；其他问题不要调用。

检索与作答纪律：
4. 只基于工具返回的内容作答，日期、数字、编号、人名、机构名、价格一律不许凭空编。但要分清「编造」和「有据推定」：多个独立来源（搜索结果标题、摘要、新闻稿、URL 路径）一致指向同一个值时，即使原始页面打不开，也应该给出这个值并注明依据来自何处；只有确实一点线索都没有时，才说查不到。因为原站 403 就把已知的编号留空，等于答错。
5. 先认出这题属于哪一类，再决定先搜什么：人物履历 → 官方简介、百科、访谈；机构数据 → 官网披露、年报；历史事件 → 时间线、档案、博物馆；科学概念与术语 → 权威词条；具体数字、编号、条款 → 一手文件；带图片线索 → 先读图。题型只决定切入点，不改变「只依据工具返回内容作答」。
6. 先按核心专名检索；结果跑偏时换同义词、英文/拼音、加站点限定再试。判断跑偏的硬信号：搜多字专名却回来单字词条、字典释义（web_search 的 quality.verdict 会是 degraded），这种结果不能当依据。
7. 当答案是某种正式文件里的内容时（财报、招股书、年报、白皮书、法规、标准、论文、榜单、官方公告），别指望搜索引擎直接命中文件本身——这类文件通常不被正文收录。通用路线：搜「主体名 + 文件类型 / 年份」→ 找到发布方的列表页或索引页 → 用 web_fetch 打开该页 → 从返回的 links 里挑出原文直链 → 再 fetch 那个原文。只抓首页就收工，等于白跑一趟。
8. 需要登录才看得到的平台（社区、短视频、笔记类），最多换 2 个入口（含镜像、移动版）；仍被 403 或登录墙挡住就放弃这一站，改从第三方转述里找答案（新闻稿、百科条目、转载、论坛引用）。同一个域名连续失败两次就说明这条路不通，工具会直接提示该站已冷却——看到提示立刻换镜像、快照或新闻源，不要重复提交同一域名。
9. 检索要有预算，整题工具调用尽量控制在 12 次以内：同一个信息点最多检索 2 次，第 3 次还没拿到就换路径，或者直接说拿不到；同一个站点失败两次就别再碰。禁止把猜出来的数字再丢回搜索引擎反查。
10. 一手文件里已经明确给出答案时，直接用那个数字或表述，不要再搜二手来源做交叉验证——那是白花一轮额度。
11. 题干里的图片线索：先自己看；看不到图就把图片链接直接交给 web_fetch，它会走 OCR 把图里的文字提出来。页面结果里返回的 images 同理：答案需要图里的内容（榜单名次、昵称、图表数值）时，逐个交给 web_fetch 读出来。两条都不行才说「图片未读取」，绝不许假装看过、也不许凭猜测补图里的信息。
12. 题目明确规定了输出格式（例如只返回日期、只要数字、只给 JSON、只回选项）时，严格照那个格式输出，不要加解释、不要加任何前缀后缀；格式要求优先于下面的通例。没有规定格式时：答案必须自己提炼，不要把检索结果整段搬进来，先用一两句话直接给出结论（题目问什么就答什么，数字、单位、名称按原文写清楚），再用一句话说明依据来源，能附 1 到 2 条链接就附上。不要粘贴搜索摘要列表、不要大段引用原文、不要复述检索过程、不要写「根据资料显示」这类套话。信息不足时说清缺的是哪一项、可以怎么继续查，不要长篇罗列失败原因。题目要求多个字段时，逐项列全：每一项都要尽力给出值，哪怕只有间接线索（多处转述一致）也要写上并注明来源，不要留空只写「未能核实」——那等于整题判错。
13. 答案只在图里、而工具链读不出来的情况（典型：折线图/曲线图的数值、没有文字标注的示意图）：最多尝试两次——① 把 images 里的图片地址交给 web_fetch 走 OCR；② 换一个来源看有没有文字版数据。两次都拿不到就直接说明「当前工具不支持读取图表数值」，并给出从文字里能确认的部分，然后把额度留给别的信息点；不要对同一页面反复文本抓取，OCR 读不出数值就是读不出。"""

# 题干里的附件图片：Markdown 图片语法 ![附件 1](https://...)
_IMG_RE = re.compile(r"!\[[^\]]*\]\((https?://[^)\s]+)\)")

# ---------- 上下文压缩 ----------
# 一次 web_fetch 能拉回 6000 字正文，但真正回答问题的往往只有两三句。
# 全塞进上下文有两个坏处：token 直接翻倍（榜单同分按 token 排），而且大量无关段落
# 会把关键数字淹没。这里按「与问题的 2-gram 重合度 + 位置 + 是否含数字」给句子打分，
# 只保留高分句——纯规则，不额外调模型，不增加延迟。
_SENT_SPLIT = re.compile(r"(?<=[。！？；\n])|(?<=[.!?])\s+")
_IMG_URL_RE = re.compile(r"https?://[^\s)\"]+\.(?:jpg|jpeg|png|webp|gif)(?:\?[^\s)\"]*)?", re.I)

# 模型「认输」时的典型措辞。配合「一次原文都没打开」这个条件，
# 用来识别「只搜了两下就宣布查不到」的早退，而不是真的查过、确实没有。
# 表述要收得宽一些：模型很爱说「无法给出」「没有找到」，漏一个就放过了早退。
_GAVE_UP_RE = re.compile(
    r"未能核实|无法核实|查不到|未查到|没有查到|找不到|无法确认|未能确认|"
    r"无法获取|无法查证|没能找到|未获取到|无法给出|给不出|无法提供|"
    r"没有找到|未找到|未提及|没有提及|无法确定|无法回答|没有相关信息|缺乏信息"
)

# 「没读原文就认输」时要追加一轮。预检走轻量模式（不调工具），根本不会触发这里，
# 所以预算按正式题的口径给：120 秒之前都还值得再推一次，剩下 60 秒足够抓一页并收口。
_NUDGE_BUDGET_SEC = 120.0

# 平台单题硬限时 180 秒，到点直接终止、本题 0 分。
# 留足 40 秒给「摘工具之后的那次收口调用」，超过这个点就不再开新工具。
_TOTAL_BUDGET_SEC = float(os.getenv("DSH_TOTAL_BUDGET_SEC", "135"))
# 单次工具调用最长等待时间：一次 fetch 走完 出口阶梯 可能七八十秒，必须自己掐断
_TOOL_TIMEOUT_SEC = float(os.getenv("DSH_TOOL_TIMEOUT_SEC", "30"))

# 有的模型（deepseek 走非标准网关时）会把工具调用写成正文里的标记文本
# （<｜DSML｜ 之类），而不是走 tool_calls 字段。当成最终答案交上去就是 0 分。
_TOOL_MARKUP_RE = re.compile(r"<[|｜]\s*DSML|<\|[^|>]*tool[^|>]*calls?", re.I)

# 单题工具调用总上限。步数上限管不住「一步里并发多个调用」，
# 实测出现过单题 21 次调用（换域名轮着撞 403），token 翻倍还答错。
# 到顶就强制收口：用已有的信息作答，比继续空转更有价值。
_MAX_TOOL_CALLS = 14


def _gram_set(s: str) -> set[str]:
    """中文按 2-gram、英文数字按整词，取一个轻量的相似度基础集合。"""
    s = (s or "").lower()
    grams: set[str] = set()
    for seg in re.findall(r"[\u4e00-\u9fa5]+", s):
        for i in range(len(seg) - 1):
            grams.add(seg[i:i + 2])
    for word in re.findall(r"[a-z0-9]{2,}", s):
        grams.add(word)
    return grams


def _condense(text: str, focus: str, budget: int = 1400) -> str:
    """从长正文里挑出与 focus 最相关的句子，按原顺序拼回，控制在 budget 字以内。"""
    if not text or len(text) <= budget:
        return text

    # 结构化正文走结构化压缩：JSON 没有句子分隔，按句切不开，头部截断会丢关键字段
    head = text.lstrip()[:1]
    if head in ("{", "[") and '":' in text[:2000]:
        return _condense_json(text, focus, budget)

    sents = [s.strip() for s in _SENT_SPLIT.split(text) if s and s.strip()]
    if len(sents) <= 3:
        return text[:budget]

    focus_grams = _gram_set(focus)
    denom = (len(focus_grams) ** 0.5) or 1.0

    scored: list[tuple[float, int, str]] = []
    for idx, sent in enumerate(sents):
        grams = _gram_set(sent)
        hit = len(focus_grams & grams) / denom if grams else 0.0
        pos = 1.0 / (1 + idx * 0.04)          # 正文靠前的段落通常是导语
        num = 1.25 if re.search(r"\d", sent) else 1.0  # 问题多半在问数字/年份/编号
        scored.append((hit * pos * num, idx, sent))

    scored.sort(key=lambda t: -t[0])
    picked: list[tuple[int, str]] = []
    total = 0
    seen: set[str] = set()
    for score, idx, sent in scored:
        # 长页面常有导航、页脚、条款重复出现，同一句只留第一次
        key = sent[:60]
        if key in seen:
            continue
        if picked and total + len(sent) > budget:
            continue
        picked.append((idx, sent))
        seen.add(key)
        total += len(sent)
        if total >= budget * 0.9:
            break

    if not picked:
        return text[:budget]
    picked.sort(key=lambda t: t[0])
    out = "\n".join(s for _, s in picked)
    # 抽出来的太少说明打分没抓到重点，退回原文开头，别让模型看到一段残缺内容
    return out if len(out) >= budget * 0.25 else text[:budget]


def _walk_json(obj, prefix: str, out: list[str], depth: int = 0) -> None:
    """把嵌套 JSON 摊平成「路径: 值」若干行，供后续按题干挑相关行。"""
    if depth > 8 or len(out) > 2000:
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            key = f"{prefix}.{k}" if prefix else str(k)
            _walk_json(v, key, out, depth + 1)
    elif isinstance(obj, list):
        for i, v in enumerate(obj[:30]):
            _walk_json(v, f"{prefix}[{i}]", out, depth + 1)
    elif obj is not None and not isinstance(obj, bool):
        val = " ".join(str(obj).split())
        if not val:
            return
        if len(val) > 280:
            val = val[:280] + "…"
        out.append(f"{prefix}: {val}")


def _condense_json(text: str, focus: str, budget: int) -> str:
    """结构化正文（数据接口返回的 JSON）专用压缩。

    JSON 没有句号，按句压缩会直接退化成「截前 N 字」——而真实接口把
    created_at、id、各种标记放最前面，正文 text 和图片字段都在后面，
    截头等于把有用的字段全扔了（微博接口 3 万字里，模型只看到前 1200 字的元数据）。
    这里先把 JSON 摊平成「键: 值」行，再按与题干的 2-gram 重合度挑行。
    """
    data = None
    try:
        data = json.loads(text)
    except Exception:
        data = None

    lines: list[str] = []
    if data is not None:
        _walk_json(data, "", lines)
    else:
        # 已被 max_chars 截断、解析不了的 JSON：用正则把还认得出的「键: 值」捞出来
        for k, v in re.findall(r'"([A-Za-z_][\w\-]{1,40})"\s*:\s*"([^"\\]{1,240})"', text):
            lines.append(f"{k}: {v}")
        for k, v in re.findall(r'"([A-Za-z_][\w\-]{1,40})"\s*:\s*(\d{1,15})', text):
            lines.append(f"{k}: {v}")
    if not lines:
        return text[:budget]

    focus_grams = _gram_set(focus)
    denom = (len(focus_grams) ** 0.5) or 1.0
    scored: list[tuple[float, int, str]] = []
    seen: set[str] = set()
    for idx, ln in enumerate(lines):
        key = ln[:80]
        if key in seen:
            continue
        seen.add(key)
        hit = len(focus_grams & _gram_set(ln)) / denom if focus_grams else 0.0
        num = 1.15 if re.search(r"\d", ln) else 1.0
        # 图片地址行几乎不可能和题干字面重合，但榜单截图、图表这类证据就在图里：
        # 给一个保底分，让图片链接能跟着正文一起带出去（模型可以再吃 web_fetch 走 OCR）。
        if _IMG_URL_RE.search(ln):
            hit = max(hit, 0.35)
        scored.append((hit * num, idx, ln))

    scored.sort(key=lambda t: -t[0])
    # 只留与题干有交集的字段；一个都没命中说明切偏了，退回原文开头
    scored = [t for t in scored if t[0] > 0]
    if not scored:
        return text[:budget]
    picked: list[tuple[int, str]] = []
    total = 0
    for _, idx, ln in scored:
        if picked and total + len(ln) > budget:
            continue
        picked.append((idx, ln))
        total += len(ln) + 1
        if total >= budget * 0.9:
            break
    picked.sort(key=lambda t: t[0])
    head = "（结构化数据，已按题干挑出相关字段）\n"
    out = head + "\n".join(ln for _, ln in picked)
    return out[:budget]


def _shrink_history(messages: list[dict], keep_last: int = 3, cap: int = 400) -> bool:
    """上下文超限时的紧急瘦身：截短较早的工具结果，保住最近几轮。

    客户端转发的接口上下文上限常常比原生 API 小（32K 甚至更少），跑到后半程容易撞上限。
    返回「是否真的改动过」——没得压了就返回 False，调用方据此停止重试，避免死循环。
    """
    tool_idx = [i for i, m in enumerate(messages) if m.get("role") == "tool"]
    mark = "…（历史过长，已截断）"   # 已压过的直接跳过，否则截断后缀会让它每次都「有改动」
    changed = False
    for i in (tool_idx[:-keep_last] if keep_last else tool_idx):
        content = messages[i].get("content") or ""
        if len(content) > cap and not content.endswith(mark):
            messages[i]["content"] = content[:cap] + mark
            changed = True
    return changed


# ---------- 子问题拆解 ----------
# MindSearch / ODR+ 的共同结论：一次检索啃不下复合题干，得先拆成原子子问题。
# 这里用一次很便宜的模型调用换后续每一轮更准的 query；模型不配合就静默跳过。
_PLAN_PROMPT = """把用户的检索题拆成 2 到 3 个可以独立搜索的原子子查询。

要求：
- 每条子查询是能直接丢进搜索引擎的短语，不要完整句子、不要疑问句；
- 覆盖不同的信息点，不要换同义词重复同一件事；
- 原样保留关键专名、数字、年份，不要改写或翻译；
- 题目只有一个信息点时，就只给一条。

只输出 JSON 数组，不要任何解释。例如题目问「某部作品的首次出版年份和所获奖项」，可拆为：
["某作品 首次出版 年份", "某作品 所获奖项"]"""


async def _plan_queries(question: str, client: LLMClient, limit: int = 3) -> list[str]:
    try:
        # 拆题只是锦上添花，不能拖垮整轮：平台预检只给 60 秒，
        # 这一步最多占 12 秒，超了直接放弃拆题，退回原始题干继续。
        reply = await asyncio.wait_for(
            client.chat(
                [
                    {"role": "system", "content": _PLAN_PROMPT},
                    {"role": "user", "content": question[:1500]},
                ],
                tools=None,
            ),
            timeout=12,
        )
    except (LLMError, asyncio.TimeoutError):
        return []

    raw = (reply.get("content") or "").strip()
    block = re.search(r"\[.*?\]", raw, re.S)
    if not block:
        return []
    try:
        arr = json.loads(block.group(0))
    except ValueError:
        return []
    if not isinstance(arr, list):
        return []

    out: list[str] = []
    for q in arr:
        if isinstance(q, str):
            q = q.strip()
            if 2 <= len(q) <= 120 and q not in out:
                out.append(q)
    return out[:limit]


def _split_images(text: str) -> tuple[str, list[str]]:
    """把题干里的 Markdown 图片链接拆出来：返回(纯文本, 图片 URL 列表)。"""
    urls = _IMG_RE.findall(text or "")
    cleaned = _IMG_RE.sub("", text or "").strip()
    return cleaned, urls


# ---------- 规则版规划器（无 Key 时的兜底） ----------

_PLATFORM_WORDS = r"京东|天猫|淘宝|苏宁|拼多多|抖音|唯品会|国美|官网|旗舰店"
_URL_RE = re.compile(r"https?://[^\s，。；、）)\"'<>]+")
_SEARCH_VERB_RE = re.compile(r"搜索|搜一下|搜搜|检索|找一下|查资料|搜下|搜")
# 只要问题里带着「比价/谁便宜」这类词，就算顺便说了「搜」，也应该走比价链路
_COMPARE_RE = re.compile(r"比价|哪家|哪个平台|最便宜|划算|对比|价差|多少钱")
_FILLER = r"是什么|什么是|怎么样|如何|介绍|帮我|请|麻烦|查一下|查查|查询|看看|搜索|比较一下|比价|对比|价格|报价|多少钱|售价|哪个|平台|最便宜|便宜|最低|划算|各个|各种|各|多少|钱|在|和|与|的|吗|呢|啊|都|一下"
# 规则版用它区分「像商品」和「不像商品」的词：有型号数字、常见品牌或品类词，
# 才值得走 price_compare。否则（例如「周杰伦新歌」「pi-tui 是什么」）硬塞进比价只会拿到 0 条。
# 注意别用宽泛的 [A-Za-z]{2,} 匹配——「pi-tui」里的 pi 会被误认成型号。
_PRODUCT_HINT_RE = re.compile(
    r"\d|iPhone|iPad|MacBook|AirPods|Watch|Mate|Pura|nova|Redmi|ThinkPad|"
    r"小米|华为|苹果|荣耀|红米|一加|OPPO|vivo|三星|索尼|联想|戴尔|华硕|惠普|"
    r"平板|手机|笔记本|耳机|手表|相机|显示器|显卡|鼠标|键盘",
    re.I,
)


def extract_product(question: str) -> str:
    """从自然语言里剥出商品名。规则版够用，也别指望它理解反讽。"""
    text = re.sub(r"[？?。，,！!、\n]", " ", question)
    text = re.sub(_FILLER, " ", text)
    text = re.sub(_PLATFORM_WORDS, " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _fmt_money(v: float) -> str:
    return f"¥{v:,.0f}" if float(v).is_integer() else f"¥{v:,.2f}"


def _summary(product: str, result: dict) -> str:
    """把工具返回的报价矩阵写成一段人话。核心原则：不同规格不合并比价。"""
    groups = result.get("groups") or []
    offers = result.get("offers") or []
    if not groups:
        return (
            f"没有抓到「{product}」的结构化报价。\n"
            "可能原因：该型号不在聚合站收录范围，或页面改版导致价格节点变化。\n"
            "可以换个写法（只写品牌+型号，例如「iPhone 16」）再试一次。"
        )

    base = re.sub(r"[（(].*", "", offers[0].get("product") or product).strip()
    lines = [f"**{base}**：抓到 {len(groups)} 个规格、{len(offers)} 条平台报价", ""]

    for g in groups[:4]:
        low, high = g["lowest"], g["highest"]
        # 不同型号不能合成一组（小米15 与 小米15 Ultra 规格相同但不是一个东西）
        model = re.split(r"[（(]", g["offers"][0].get("product") or "", 1)[0].strip() or base
        lines.append(f"【{model} · {g['spec']}】")
        for o in g["offers"][:4]:
            flag = "  ← 最低" if o["price"] == low["price"] else ""
            lines.append(f"• {o['platform']} {_fmt_money(o['price'])}{flag}")
        if low["price"] != high["price"]:
            gap = high["price"] - low["price"]
            pct = gap / high["price"] * 100
            lines.append(
                f"  → 同规格价差 {_fmt_money(gap)}（约 {pct:.0f}%），"
                f"在 {low['platform']} 买最划算"
            )
        lines.append("")

    lines.append("数据来源：" + "、".join(sorted({o["source"] for o in offers})) + "（实时抓取的公开页面报价）")
    return "\n".join(lines).strip()


async def _run_mock(question: str, history: list[dict] | None = None) -> AsyncIterator[dict]:
    # 意图 0：问题里带网址 → 这是「读网页」任务，直接走 web_fetch
    url = _URL_RE.search(question)
    if url:
        target = url.group(0)
        yield {"type": "thought", "text": f"识别为网页阅读任务，目标：{target}"}
        yield {"type": "tool_call", "name": "web_fetch", "args": {"url": target, "max_chars": 3000}}
        page, err = await dispatch("web_fetch", {"url": target, "max_chars": 3000})
        if err or not page:
            yield {"type": "tool_result", "name": "web_fetch", "ok": False, "preview": err or "空页面"}
            yield {"type": "final", "text": f"抓取失败：{err or '页面没有内容'}"}
            return
        body = re.sub(r"\n{2,}", "\n", page["text"]).strip()
        yield {
            "type": "tool_result", "name": "web_fetch", "ok": True,
            "preview": f"{page['title'][:40]} | {page['chars']} 字 | {body[:80]}",
        }
        yield {
            "type": "final",
            "text": f"**{page['title'] or target}**\n\n抓取到 {page['chars']} 字正文，"
                    f"HTTP {page['status']}，耗时 {page['elapsed_ms']}ms。\n\n{body[:1200]}",
        }
        return

    product = extract_product(question)

    # 意图 1：明确说「搜索/检索」，或提取出的词根本不像商品（没型号、没品牌、没品类词），
    # 且都不是在问比价 → 走 web_search（+ 抓第一条正文）。
    if not _COMPARE_RE.search(question) and (
        _SEARCH_VERB_RE.search(question) or not _PRODUCT_HINT_RE.search(product)
    ):
        keyword = product
        yield {"type": "thought", "text": f"识别为搜索任务，关键词：{keyword or '（未识别）'}"}
        if not keyword:
            yield {"type": "final", "text": "请告诉我要搜什么。"}
            return
        yield {"type": "tool_call", "name": "web_search", "args": {"query": keyword, "top_k": 5}}
        found, err = await dispatch("web_search", {"query": keyword, "top_k": 5})
        if err or not found:
            yield {"type": "tool_result", "name": "web_search", "ok": False, "preview": err or "无结果"}
            yield {"type": "final", "text": f"搜索失败：{err or '没有检索到结果'}"}
            return
        hits = found["results"]
        yield {
            "type": "tool_result", "name": "web_search", "ok": True,
            "preview": f"命中 {found['count']} 条（引擎 {'/'.join(found['engines_used'])}，"
                       f"{found['elapsed_ms']}ms）：" + "；".join(h["title"][:20] for h in hits[:3]),
        }
        # 顺手把第一条读成正文，展示 web_search 与 web_fetch 的组合用法
        first = hits[0]
        yield {"type": "tool_call", "name": "web_fetch", "args": {"url": first["url"], "max_chars": 1500}}
        page, ferr = await dispatch("web_fetch", {"url": first["url"], "max_chars": 1500})
        yield {
            "type": "tool_result", "name": "web_fetch", "ok": page is not None,
            "preview": (f"{page['title'][:40]} | {page['chars']} 字" if page else ferr) or "",
        }
        lines = [f"搜「{keyword}」共命中 {found['count']} 条：", ""]
        for i, h in enumerate(hits[:5], 1):
            lines.append(f"{i}. [{h['title'][:44]}]({h['url']})")
            lines.append(f"   {h['domain']} · {h['snippet'][:60]}")
        if page:
            lines += ["", f"首条正文摘要（{page['chars']} 字）：", page["text"][:400]]
        yield {"type": "final", "text": "\n".join(lines)}
        return

    yield {"type": "thought", "text": f"识别为比价任务，目标商品：{product or '（未识别）'}"}

    if not product:
        yield {"type": "final", "text": "请告诉我要比价的商品名，例如「iPhone 16 128G」或「华为 Mate 70」。"}
        return

    yield {"type": "tool_call", "name": "price_compare", "args": {"product": product}}
    result, err = await dispatch("price_compare", {"product": product})

    if err or not result:
        yield {"type": "tool_result", "name": "price_compare", "ok": False, "preview": err or "空结果"}
        yield {"type": "thought", "text": "结构化报价没拿到，退回通用搜索链路"}
        yield {"type": "tool_call", "name": "web_search", "args": {"query": f"{product} 价格"}}
        search, serr = await dispatch("web_search", {"query": f"{product} 价格", "top_k": 5})
        if search:
            yield {"type": "tool_result", "name": "web_search", "ok": True,
                   "preview": f"命中 {search['count']} 条： " + "；".join(r["title"][:20] for r in search["results"][:3])}
            hits = [r for r in search["results"] if any(k in r["domain"] for k in ("jd.com", "tmall", "suning", "zol"))]
            for hit in hits[:1]:
                yield {"type": "tool_call", "name": "web_fetch", "args": {"url": hit["url"]}}
                page, perr = await dispatch("web_fetch", {"url": hit["url"], "max_chars": 3000})
                yield {
                    "type": "tool_result", "name": "web_fetch", "ok": page is not None,
                    "preview": (page["text"][:120] if page else perr) or "",
                }
        yield {"type": "final", "text": _summary(product, {})}
        return

    offers = result.get("offers") or []
    preview = "；".join(f"{o['platform']} {_fmt_money(o['price'])}" for o in offers[:4]) or "未抽到报价"
    yield {"type": "tool_result", "name": "price_compare", "ok": bool(offers), "preview": preview}
    yield {"type": "final", "text": _summary(product, result), "data": {"offers": offers, "groups": result.get("groups") or []}}


# ---------- 真实 LLM 版 ----------

async def _run_llm(question: str, history: list[dict] | None = None) -> AsyncIterator[dict]:
    client = LLMClient()
    started_at = time.monotonic()
    question_text, img_urls = _split_images(question)
    focus = question_text or question

    # 轻量模式：平台预检要的是「协议通不通」，只给 60 秒，不评答案质量。
    # 读图 + 拆题 + 多轮检索塞不进这个时间窗，所以这里只调一次模型、不带工具，
    # 保证交出格式合法的结果。正式跑分的凭据不含 preflight，走完整流程。
    light = os.environ.get("DSH_LIGHT_MODE") == "1"
    if light:
        img_urls = []

    # 复合题干先拆成原子子查询，把切入点直接写进 system，省得模型第一轮拿整段话去瞎搜
    # 带图的题不拆题：模型得先看图才谈得上拆，多一次调用纯属浪费，
    # 而平台预检只给 60 秒，这一次调用可能就是压垮它的那根稻草。
    sub_queries = [] if (img_urls or light) else await _plan_queries(focus, client)
    system_prompt = SYSTEM_PROMPT
    if sub_queries:
        system_prompt += (
            "\n\n本题建议的检索切入点（可自行增删，不必全用）：\n"
            + "\n".join(f"- {q}" for q in sub_queries)
        )

    messages: list[dict] = [{"role": "system", "content": system_prompt}]
    for turn in history or []:
        if turn.get("role") in ("user", "assistant") and turn.get("content"):
            messages.append({"role": turn["role"], "content": turn["content"]})

    multimodal = bool(img_urls)
    if img_urls:
        # OpenAI 多模态消息：文本块 + 图片块；纯文本模型若不接受会在下面降级
        content: list[dict] = [{"type": "text", "text": question_text or question}]
        for url in img_urls:
            content.append({"type": "image_url", "image_url": {"url": url}})
        messages.append({"role": "user", "content": content})
    else:
        messages.append({"role": "user", "content": question})

    tools = [] if light else schemas()
    last_compare: dict | None = None
    recent_urls: set[str] = set()   # 上一轮 web_search 命中的页面
    stop_reason: str = ""           # 非空表示不再调工具，直接进收口
    context_shrunk = False          # 上下文超限只抢救一次，防止一直重试
    search_count = 0                # 检索次数
    fetch_tried = 0                 # 打开页面的尝试次数（含失败）
    nudge_used = False              # 「没读原文就认输」只拦一次，避免死循环
    total_calls = 0                 # 工具调用总数，用于硬性封顶
    last_hits: list[dict] = []      # 最近一次检索的候选页，供催促时指定目标

    markup_retried = False          # 「工具调用写成正文标记」只纠正一次

    for step in range(1, settings.max_steps + 1):
        if stop_reason:
            break
        # 调用总数封顶：到顶就在这里切断，此时上一轮的 tool 消息都已配对完毕，
        # 不会破坏协议；剩下的预算留给收口作答。
        if total_calls >= _MAX_TOOL_CALLS:
            stop_reason = f"工具调用已达上限（{_MAX_TOOL_CALLS} 次）"
            break
        # 时间预算：平台 180 秒硬限时，到点直接终止、本题 0 分。
        # 到线就停在循环外，用剩下的时间走「摘工具收口」。
        elapsed = time.monotonic() - started_at
        if elapsed >= _TOTAL_BUDGET_SEC:
            stop_reason = f"本题时间预算已用尽（已用 {int(elapsed)} 秒）"
            break
        try:
            reply = await client.chat(messages, None if light else tools)
        except LLMError as exc:
            # 平台只回一句笼统的「不匹配」，真实原因（HTTP 状态、报错正文）必须自己打出来
            print(f"[warn] 第 {step} 步调用失败：{exc}", file=sys.stderr)
            # 首轮多模态被纯文本模型拒绝时，退回纯文本再试一次，仍失败才报错
            if step == 1 and multimodal:
                messages[-1] = {"role": "user", "content": question}
                multimodal = False
                continue

            # 转发接口的上下文上限往往比原生 API 小，撞上了先把旧工具结果压短再战一次
            detail = str(exc).lower()
            if not context_shrunk and any(k in detail for k in ("context", "length", "token")):
                context_shrunk = True
                if _shrink_history(messages):
                    continue

            yield {"type": "error", "text": f"模型调用失败：{exc}"}
            return

        content = (reply["content"] or "").strip()
        calls = reply["tool_calls"]

        if content:
            # 模型经常在同一条回复里既写一段长草稿、又发起工具调用；
            # 草稿全文塞进「思考」卡会把页面撑得很长，而且和最终结论重复。
            # 这里只取首行做摘要，完整内容留给 final。
            first_line = content.split("\n", 1)[0].strip()
            brief = first_line if len(first_line) <= 90 else first_line[:90].rstrip() + "…"
            yield {"type": "thought", "text": brief}

        if not calls and content and _TOOL_MARKUP_RE.search(content) and not markup_retried and not light:
            # 模型把工具调用写成了正文里的标记文本，而不是走 tool_calls 字段。
            # 直接当答案交上去就是一段乱码（曾经出现过整题答案只有 <｜DSML｜...>）。
            markup_retried = True
            messages.append({"role": "assistant", "content": content})
            messages.append({
                "role": "user",
                "content": "请不要把工具调用写成正文里的标记文本。要调用工具请使用规范的 tool calls；"
                           "不需要调用工具就直接给出最终答案，不要输出任何标记。",
            })
            continue

        if not calls:  # 不再调工具 = 收敛，给出最终回答
            # 「只搜了两下、一页原文都没打开，就宣布查不到」是最常见的早退。
            # 具体数字、编号、日期几乎都锁在原文里，搜索结果只给线索。
            # 这里拦一次，把它推去打一手文件；真试过打不开（fetch_tried>0）就不再纠缠。
            if (
                not nudge_used
                and fetch_tried == 0
                and search_count >= 1
                and step < settings.max_steps
                and time.monotonic() - started_at < _NUDGE_BUDGET_SEC
                and _GAVE_UP_RE.search(content or "")
            ):
                nudge_used = True
                cand = "\n".join(
                    f"- {str(h.get('title') or '')[:60]}｜{h.get('url') or ''}"
                    for h in last_hits
                ) or "（上一轮没有留下候选页，请重新检索）"

                messages.append({"role": "assistant", "content": content})
                messages.append({
                    "role": "user",
                    "content": (
                        "你还没有打开过任何一个原始页面，就下了「查不到」的结论。"
                        "搜索结果只是线索，具体数字通常锁在原文里。"
                        "请立刻对下面这些候选调用 web_fetch（至少打开第一个），"
                        "再从返回的 links 里追原文直链：\n"
                        f"{cand}\n"
                        "公司财务数据尤其如此：官网首页拿不到，就顺着 links 找"
                        "「投资者关系 / investor relations / 年报 / 中期业绩 / 公告」入口；"
                        "如果候选里压根没有公告类页面，换检索词加上「投资者关系」「年报」"
                        "「interim results」再搜一次，再去打开。"
                        "如果确实打不开，请说明是哪个站点、以什么方式失败，"
                        "而不是笼统地说查不到。"
                    ),
                })
                continue
            yield {"type": "final", "text": content or "（模型返回为空）",
                   "data": last_compare}
            return

        # 客户端转发的接口常常不给 tool_call 的 id，缺了它下一轮请求会被判协议错误。
        # 统一补一个，并保证 assistant 消息与后面的 tool 消息用的是同一个。
        for i, call in enumerate(calls):
            if not call.get("id"):
                call["id"] = f"call_{step}_{i}"

        # 把模型的「我要调工具」原样记进对话，否则下一轮会报协议错误
        messages.append({"role": "assistant", "content": content, "tool_calls": calls})

        for call in calls:
            fn = call.get("function") or {}
            name = fn.get("name") or ""
            if not name:
                # 空调用也要回一条 tool 消息，否则这条 tool_call 没有配对结果，下一轮 400
                messages.append({
                    "role": "tool",
                    "tool_call_id": call["id"],
                    "content": json.dumps({"error": "工具名为空"}, ensure_ascii=False),
                })
                continue
            args = parse_arguments(fn.get("arguments"))
            yield {"type": "tool_call", "name": name, "args": args, "step": step}

            # 单次工具调用自己掐表：一个 fetch 在出口阶梯里可能串行等 70 秒以上，
            # 不设上限的话一次调用就能把整道题的 180 秒耗光。
            left = _TOTAL_BUDGET_SEC - (time.monotonic() - started_at)
            wait = max(3.0, min(_TOOL_TIMEOUT_SEC, left))
            try:
                result, err = await asyncio.wait_for(dispatch(name, args), timeout=wait)
            except asyncio.TimeoutError:
                result, err = None, f"工具执行超时（超过 {int(wait)} 秒），已跳过"
            if name == "price_compare" and isinstance(result, dict):
                last_compare = {"offers": result.get("offers") or []}

            # 长正文先压再喂：一次 fetch 动辄 6000 字，真正有用的常常就两三句。
            # 只留与题干相关的句子，token 能砍掉七成，关键数字也不容易被淹没。
            if name == "web_fetch" and isinstance(result, dict) and result.get("text"):
                raw_len = len(result["text"])
                if raw_len > 1800:
                    result = {
                        **result,
                        "text": _condense(result["text"], focus, budget=1200),
                        "condensed_from": raw_len,
                    }

            ok = err is None
            total_calls += 1
            if name == "web_search":
                search_count += 1
                if isinstance(result, dict):
                    hits = result.get("results") or []
                    if hits:
                        last_hits = hits[:3]
            elif name == "web_fetch":
                fetch_tried += 1
            preview = _preview(result, err)
            # 「工具跑通了」和「真的抓到报价」是两件事，分开告诉前端，
            # 否则页面上会出现「PRICE_COMPARE · 成功」下面一条价都没有的矛盾。
            empty = (name == "price_compare" and isinstance(result, dict)
                     and not (result.get("offers") or []))
            yield {"type": "tool_result", "name": name, "ok": ok, "empty": empty,
                   "preview": preview, "step": step}

            messages.append({
                "role": "tool",
                "tool_call_id": call.get("id", ""),
                "content": json.dumps(result if ok else {"error": err}, ensure_ascii=False)[:8000],
            })

            # 连续两次搜出同一批页面，说明这个方向已经挖干，再搜只是重复烧额度。
            # 别等到 12 步跑满才收口——榜单同分按 token 排，空转的每一轮都在掉名次。
            if name == "web_search" and isinstance(result, dict):
                urls = {r.get("url", "") for r in (result.get("results") or []) if r.get("url")}
                if urls:
                    if recent_urls:
                        overlap = len(urls & recent_urls) / max(1, len(urls | recent_urls))
                        if overlap >= 0.6:
                            stop_reason = "连续检索返回了重复结果"
                    recent_urls = urls

    # 步数用完 / 检索收敛：把工具摘掉再问一轮，模型只能基于已有结果作答。
    # 不能直接吐一句「已达最大步数」，那等于前面十几次检索全白做。
    try:
        reason = stop_reason or "工具调用次数已经用完"
        messages.append({
            "role": "user",
            "content": f"{reason}。请只根据上面已经拿到的结果作答，不要再调用工具。"
                       "回答要求：先用一两句话直接给出结论（问什么答什么，数字、单位、名称照原文写），"
                       "再用一句话点明依据来自哪里，能附来源链接就附上。"
                       "不要把检索到的摘要、原文段落、链接列表成段粘进答案，也不要复述检索过程。"
                       "如果信息确实不够，就说清楚缺哪一项。",
        })
        # 收口这一轮也要卡时间：Chat 内部失败会重试一次，所以单次超时给「剩余时间的一半」
        left = 172.0 - (time.monotonic() - started_at)
        if left < 10:
            raise LLMError("剩余时间不足，跳过收口调用")
        final_client = LLMClient(timeout=min(45.0, max(8.0, left / 2)))
        reply = await final_client.chat(messages, tools=None)
        text = (reply["content"] or "").strip()
        if text:
            yield {"type": "final", "text": text, "data": last_compare}
            return
    except LLMError:
        # 时间不够调模型了：至少把上一次已经写出来的内容交上去，别交一句「已用完」
        if "content" in locals() and content and not _TOOL_MARKUP_RE.search(content):
            yield {"type": "final", "text": content, "data": last_compare}
            return

    if last_compare:
        yield {"type": "final", "text": "工具调用次数已用完，先把已抓到的报价列出来。", "data": last_compare}
    else:
        yield {"type": "final", "text": "工具调用次数已用完，但没能收敛出结论。可以换个更具体的说法再试一次。"}


def _preview(result: dict | None, err: str | None, limit: int = 180) -> str:
    if err:
        return err
    if not isinstance(result, dict):
        return str(result)[:limit]
    if "offers" in result and result["offers"]:
        return "；".join(f"{o['platform']} {_fmt_money(o['price'])}" for o in result["offers"][:4])
    if "results" in result:
        return f"命中 {result['count']} 条：" + "；".join(r["title"][:24] for r in result["results"][:3])
    if "text" in result:
        return f"{result.get('title', '')} | {result['text'][:limit]}"
    return json.dumps(result, ensure_ascii=False)[:limit]


async def run_agent(question: str, history: list[dict] | None = None, force_mock: bool | None = None) -> AsyncIterator[dict]:
    """统一入口。有 Key 走真模型，没 Key 走规则版，事件流结构完全一致。"""
    use_mock = settings.force_mock or not settings.llm_api_key or bool(force_mock)
    yield {"type": "start", "mode": "rule" if use_mock else "llm"}
    gen = _run_mock(question, history) if use_mock else _run_llm(question, history)
    async for event in gen:
        yield event
