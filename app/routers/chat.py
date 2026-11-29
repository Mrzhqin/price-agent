"""HTTP 接口层：SSE 流式对话 + 工具清单 + 比价直连接口。"""
from __future__ import annotations

import json
from typing import Literal

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from ..agent.core import run_agent
from ..tools.registry import dispatch, schemas

router = APIRouter(prefix="/api", tags=["agent"])


class ChatRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=500, description="用户问题")
    history: list[dict] | None = Field(None, description="历史消息 [{role, content}]")
    mode: Literal["auto", "rule", "llm"] = Field("auto", description="auto=有 Key 用模型，否则用规则")


class CompareRequest(BaseModel):
    product: str = Field(..., min_length=1, max_length=100)
    top_k: int = Field(3, ge=1, le=5)


def _sse(event: dict) -> str:
    return f"data: {json.dumps(event, ensure_ascii=False)}\n\n"


@router.get("/tools")
async def list_tools() -> dict:
    """给前端/老师看的工具清单，schema 和喂给模型的是同一份。"""
    return {"count": len(schemas()), "tools": [s["function"] for s in schemas()]}


@router.post("/chat")
async def chat_once(req: ChatRequest) -> dict:
    """非流式版本：一次性跑完，返回完整事件序列。curl 就能测。"""
    events = []
    async for ev in run_agent(req.question, req.history, force_mock=(req.mode == "rule")):
        events.append(ev)
    final = next((e["text"] for e in events if e["type"] == "final"), "")
    steps = sum(1 for e in events if e["type"] == "tool_call")
    return {"answer": final, "tool_steps": steps, "events": events}


@router.post("/chat/stream")
async def chat_stream(req: ChatRequest) -> StreamingResponse:
    """SSE 流式版本：前端能实时看到 agent 每一步在想什么、调了什么工具。"""

    async def gen():
        try:
            async for ev in run_agent(req.question, req.history, force_mock=(req.mode == "rule")):
                yield _sse(ev)
        except Exception as exc:  # noqa: BLE001 - 流里出错也要给前端一个明确事件
            yield _sse({"type": "error", "text": f"{type(exc).__name__}: {exc}"})
        yield "data: [DONE]\n\n"

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/compare")
async def compare(req: CompareRequest) -> dict:
    """跳过 agent，直接跑一次比价工具。方便单独验证抓取链路。"""
    result, err = await dispatch("price_compare", {"product": req.product, "top_k": req.top_k})
    if err:
        raise HTTPException(status_code=502, detail=err)
    return result
