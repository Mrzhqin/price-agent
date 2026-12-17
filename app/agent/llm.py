"""LLM 客户端 —— 只依赖 httpx，同时说两种协议。

为什么要支持两种协议：
  OpenAI 协议（/chat/completions）：DeepSeek、通义、Moonshot、本地 Ollama 大多走这个。
  Anthropic 协议（/v1/messages）：Claude Code 那一套，以及很多做「Claude 兼容层」的中转网关。

对外只暴露一种形态（OpenAI 风格的 content + tool_calls），
所以 agent 循环不用关心后面是哪家协议 —— 这个转换全部收在这一层。

为什么不用官方 SDK：
  1) 少两个依赖，2C2G 装包更快；
  2) 换模型只改 .env，不用动代码。
"""
from __future__ import annotations

import asyncio
import base64
import json

import httpx

from ..config import settings


class LLMError(RuntimeError):
    pass


def _loads(raw: str | None) -> dict:
    if not raw:
        return {}
    try:
        value = json.loads(raw)
        return value if isinstance(value, dict) else {}
    except json.JSONDecodeError:
        return {}


def _platform_model(api_key: str) -> str:
    """平台凭据里带着它指定的模型名，请求必须用这个名义发出去，否则网关按 key 路由时对不上。

    凭据是 pf_ + base64，解开形如 preflight:<run>:<bench>:<n>:<ts>:<模型名>。
    解不出可读内容就返回空串，退回本地配置——不做任何猜测。
    """
    if not api_key:
        return ""
    body = api_key[3:] if api_key.startswith("pf_") else api_key
    for decoder in (base64.urlsafe_b64decode, base64.b64decode):
        try:
            raw = decoder(body + "=" * (-len(body) % 4)).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            continue
        if ":" not in raw:
            continue
        candidate = raw.split(":")[-1].strip()
        if candidate and all(31 < ord(ch) < 127 for ch in candidate):
            return candidate
    return ""


class LLMClient:
    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        timeout: float = 45.0,   # 平台预检整轮只有 60 秒，单次请求不能独吞掉
        protocol: str | None = None,
    ) -> None:
        self.base_url = (base_url or settings.llm_base_url).rstrip("/")
        self.api_key = api_key if api_key is not None else settings.llm_api_key
        self.model = model or settings.llm_model
        self.timeout = timeout
        self.protocol = (protocol or settings.llm_protocol or "auto").lower()

    @property
    def resolved_protocol(self) -> str:
        """auto 的判定：网关地址里带 anthropic/claude 关键字才当 Anthropic，其余按 OpenAI。

        不做运行时探测（多发一个请求、多等一轮超时），因为 .env 里写一行更可控。
        """
        if self.protocol in ("openai", "anthropic"):
            return self.protocol
        lowered = self.base_url.lower()
        return "anthropic" if ("anthropic" in lowered or "claude" in lowered) else "openai"

    @property
    def available(self) -> bool:
        # key 必须是纯 ASCII：中文占位符、全角字符塞进来会让 httpx 在编码请求头时直接崩
        return bool(self.api_key) and self.api_key.isascii()

    async def chat(self, messages: list[dict], tools: list[dict] | None = None) -> dict:
        """单轮补全，统一返回 {"content": str, "tool_calls": list(OpenAI 风格)}。"""
        if not self.available:
            raise LLMError("未配置 LLM_API_KEY")

        call = self._chat_anthropic if self.resolved_protocol == "anthropic" else self._chat_openai

        # 小机器 + 免费额度场景，第一次失败重试一次就够，别把请求堆起来
        last_err: Exception | None = None
        for attempt in range(2):
            try:
                return await call(messages, tools)
            except (httpx.TimeoutException, httpx.HTTPError, LLMError) as exc:
                last_err = exc
                if attempt == 0:
                    await asyncio.sleep(1.5)
        raise LLMError(f"模型调用失败：{last_err}")

# ---------- OpenAI 协议 ----------

    async def _chat_openai(self, messages: list[dict], tools: list[dict] | None) -> dict:
        # 平台下发的凭据里指定了模型名，优先用它；本地跑则用配置里的
        payload: dict = {
            "model": _platform_model(self.api_key) or self.model,
            "messages": messages,
            "temperature": 0.2,
            "stream": False,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        url = f"{self.base_url}/chat/completions"
        async with httpx.AsyncClient(timeout=self.timeout) as c:
            resp = await c.post(url, json=payload, headers=headers)

        # 客户端转发的接口经常不认标准里的可选字段，被 400 打回来。
        # 这里不直接失败，先摘掉 temperature / tool_choice 再试一次——这两个都不是必需的。
        if resp.status_code == 400:
            detail = resp.text[:300].lower()
            if "temperature" in detail or "tool_choice" in detail or "unsupported" in detail:
                payload.pop("temperature", None)
                payload.pop("tool_choice", None)
                async with httpx.AsyncClient(timeout=self.timeout) as c:
                    resp = await c.post(url, json=payload, headers=headers)

        if resp.status_code >= 400:
            raise LLMError(f"HTTP {resp.status_code}: {resp.text[:200]}")

        msg = resp.json()["choices"][0]["message"]
        return {"content": msg.get("content") or "", "tool_calls": msg.get("tool_calls") or []}

    # ---------- Anthropic 协议 ----------

    async def _chat_anthropic(self, messages: list[dict], tools: list[dict] | None) -> dict:
        system, converted = to_anthropic_messages(messages)
        payload: dict = {
            "model": _platform_model(self.api_key) or self.model,
            "max_tokens": settings.llm_max_tokens,  # Anthropic 协议里这个字段必填
            "messages": converted,
        }
        if system:
            payload["system"] = system
        if tools:
            payload["tools"] = [
                {
                    "name": t["function"]["name"],
                    "description": t["function"]["description"],
                    "input_schema": t["function"]["parameters"],
                }
                for t in tools
            ]

        url = f"{self.base_url}/v1/messages"
        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        }
        async with httpx.AsyncClient(timeout=self.timeout) as c:
            resp = await c.post(url, json=payload, headers=headers)
        if resp.status_code >= 400:
            raise LLMError(f"HTTP {resp.status_code}: {resp.text[:200]}")

        return from_anthropic_response(resp.json())


# ---------- 协议转换 ----------

def to_anthropic_messages(messages: list[dict]) -> tuple[str, list[dict]]:
    """把 OpenAI 风格的消息列表转成 Anthropic 的 system + messages。

    三处必须转，否则 Anthropic 直接 400：
      1) system 是顶层字段，不能放在 messages 里；
      2) assistant 的工具调用写成 tool_use block，参数是对象不是 JSON 字符串；
      3) 工具结果是 user 消息里的 tool_result block，且相邻的必须合并成一条
         （Anthropic 要求 user/assistant 严格交替）。
    """
    system_parts: list[str] = []
    out: list[dict] = []

    for m in messages:
        role = m.get("role")
        if role == "system":
            system_parts.append(m.get("content") or "")
            continue

        if role == "assistant":
            blocks: list[dict] = []
            if m.get("content"):
                blocks.append({"type": "text", "text": m["content"]})
            for tc in m.get("tool_calls") or []:
                fn = tc.get("function") or {}
                blocks.append({
                    "type": "tool_use",
                    "id": tc.get("id") or f"call_{len(blocks)}",
                    "name": fn.get("name"),
                    "input": _loads(fn.get("arguments")),
                })
            out.append({"role": "assistant", "content": blocks or [{"type": "text", "text": ""}]})
            continue

        if role == "tool":
            block = {
                "type": "tool_result",
                "tool_use_id": m.get("tool_call_id") or "",
                "content": m.get("content") or "",
            }
            # 连续的工具结果并进同一条 user 消息
            if out and out[-1]["role"] == "user" and isinstance(out[-1]["content"], list) \
                    and all(b.get("type") == "tool_result" for b in out[-1]["content"]):
                out[-1]["content"].append(block)
            else:
                out.append({"role": "user", "content": [block]})
            continue

        out.append({"role": "user", "content": m.get("content") or ""})

    return "\n\n".join(p for p in system_parts if p), out


def from_anthropic_response(data: dict) -> dict:
    """把 Anthropic 的 content blocks 还原成 OpenAI 风格，供上层循环统一处理。"""
    text_parts: list[str] = []
    tool_calls: list[dict] = []

    for block in data.get("content") or []:
        btype = block.get("type")
        if btype == "text":
            text_parts.append(block.get("text") or "")
        elif btype == "tool_use":
            tool_calls.append({
                "id": block.get("id") or f"call_{len(tool_calls)}",
                "type": "function",
                "function": {
                    "name": block.get("name"),
                    "arguments": json.dumps(block.get("input") or {}, ensure_ascii=False),
                },
            })

    return {"content": "".join(text_parts), "tool_calls": tool_calls}


def parse_arguments(raw: str | None) -> dict:
    """模型给的工具参数做容错。

    客户端转发的接口不总是守 OpenAI 规范，实测会遇到三种脏数据：
      1) 参数直接给成 dict（规范里应该是 JSON 字符串）；
      2) 包一层 ```json 代码块；
      3) JSON 前后带一句客套话（"好的，我来查一下 {...}"）。
    三种都兜住；实在解析不出来就返回空 dict，让工具自己报参数缺失。
    """
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    text = str(raw).strip()

    if text.startswith("```"):
        text = text.strip("`")
        if text.startswith("json"):
            text = text[4:]
        text = text.strip()

    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        pass

    # 兜底：从一段话里抠出第一个完整的 {...}
    start, end = text.find("{"), text.rfind("}")
    if 0 <= start < end:
        try:
            parsed = json.loads(text[start:end + 1])
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            pass
    return {}
