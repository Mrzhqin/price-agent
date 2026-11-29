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

import json
import re
from typing import AsyncIterator

from ..config import settings
from ..tools.registry import dispatch, schemas
from .llm import LLMClient, LLMError, parse_arguments

SYSTEM_PROMPT = """你是「比价助手 DSH」，一个只做一件事的搜索型 agent：帮用户查清某个商品在各平台的真实价格。

工作方式：
1. 拿到商品名后，优先调用 price_compare，它内部会搜索并抓取电商聚合页，返回「平台-价格」矩阵。
2. 如果 price_compare 没抽到报价，再用 web_search 找候选页面，然后 web_fetch 读页面正文，自己从正文里找价格。
3. 中文搜索关键词越短越准，长句会被搜索引擎错误分词。
4. 回答必须只基于工具返回的数据。不要编造价格。数据缺失就直说没抓到。
5. 最终回答用中文，简洁：先给结论（哪个平台最便宜、省多少），再列各家价格。"""


# ---------- 规则版规划器（无 Key 时的兜底） ----------

_PLATFORM_WORDS = r"京东|天猫|淘宝|苏宁|拼多多|抖音|唯品会|国美|官网|旗舰店"
_URL_RE = re.compile(r"https?://[^\s，。；、）)\"'<>]+")
_SEARCH_VERB_RE = re.compile(r"搜索|搜一下|搜搜|检索|找一下|查资料|搜下|搜")
# 只要问题里带着「比价/谁便宜」这类词，就算顺便说了「搜」，也应该走比价链路
_COMPARE_RE = re.compile(r"比价|哪家|哪个平台|最便宜|划算|对比|价差|多少钱")
_FILLER = r"帮我|请|麻烦|查一下|查查|查询|看看|搜索|比较一下|比价|对比|价格|报价|多少钱|售价|哪个|平台|最便宜|便宜|最低|划算|各个|各种|各|多少|钱|在|和|与|的|吗|呢|啊|都|一下"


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

    # 意图 1：明确说「搜索/检索」，且不是在问比价 → 走 web_search（+ 抓第一条正文）
    if _SEARCH_VERB_RE.search(question) and not _COMPARE_RE.search(question):
        keyword = extract_product(question)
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

    product = extract_product(question)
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
    messages: list[dict] = [{"role": "system", "content": SYSTEM_PROMPT}]
    for turn in history or []:
        if turn.get("role") in ("user", "assistant") and turn.get("content"):
            messages.append({"role": turn["role"], "content": turn["content"]})
    messages.append({"role": "user", "content": question})

    tools = schemas()
    last_compare: dict | None = None

    for step in range(1, settings.max_steps + 1):
        try:
            reply = await client.chat(messages, tools)
        except LLMError as exc:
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

        if not calls:  # 不再调工具 = 收敛，给出最终回答
            yield {"type": "final", "text": content or "（模型返回为空）",
                   "data": last_compare}
            return

        # 把模型的「我要调工具」原样记进对话，否则下一轮会报协议错误
        messages.append({"role": "assistant", "content": content, "tool_calls": calls})

        for call in calls:
            name = call["function"]["name"]
            args = parse_arguments(call["function"].get("arguments"))
            yield {"type": "tool_call", "name": name, "args": args, "step": step}

            result, err = await dispatch(name, args)
            if name == "price_compare" and isinstance(result, dict):
                last_compare = {"offers": result.get("offers") or []}
            ok = err is None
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

    yield {"type": "final", "text": "已达最大步数限制，先给出目前抓到的信息。"}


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
