"""出口阶梯与内容类型路由的单测。

这两条都是「机制」而非「某道题」：
  - 出口阶梯：本机被 403 挡住时，换一个出口（第三方抓取服务）仍可能拿到正文；
  - 内容类型路由：数据接口返回的 JSON 本身就是正文，不能当成「非 HTML」丢掉。

测试全程不联网：把 httpx 换成假的，只验证分支走向。
"""
import asyncio
import json

import pytest

import importlib

wf = importlib.import_module("app.tools.web_fetch")


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


# ---------- 围栏清理 ----------

@pytest.mark.parametrize("raw,expect", [
    ('```json\n{"answer_count": 21477}\n```', '{"answer_count": 21477}'),
    ("```\n纯文本\n```", "纯文本"),
    ("普通正文", "普通正文"),
])
def test_strip_code_fence(raw, expect):
    assert wf._strip_code_fence(raw) == expect


# ---------- 没有 key 时不进这一级出口 ----------

def test_firecrawl_requires_key(monkeypatch):
    monkeypatch.setattr(wf.settings, "firecrawl_api_key", "")
    assert _run(wf._fetch_via_firecrawl("https://example.com")) is None


# ---------- 抓取服务返回什么才算出正文 ----------

class _Resp:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class _Client:
    def __init__(self, resp):
        self._resp = resp

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, *a, **kw):
        return self._resp


def _fake_httpx(monkeypatch, resp):
    monkeypatch.setattr(wf.httpx, "AsyncClient", lambda **kw: _Client(resp))


def _with_key(monkeypatch):
    monkeypatch.setattr(wf.settings, "firecrawl_api_key", "fc-test")


def test_firecrawl_returns_markdown(monkeypatch):
    _with_key(monkeypatch)
    _fake_httpx(monkeypatch, _Resp(200, {
        "success": True,
        "data": {
            "markdown": '```json\n{"answer_count": 21477}\n```',
            "metadata": {"title": "赵泠"},
        },
    }))
    title, text = _run(wf._fetch_via_firecrawl("https://www.zhihu.com/api/v4/members/MarryMea"))
    assert title == "赵泠"
    assert json.loads(text)["answer_count"] == 21477


@pytest.mark.parametrize("resp", [
    _Resp(401, {"success": False, "error": "Unauthorized: Invalid token"}),
    _Resp(200, {"success": False, "error": "quota"}),
    _Resp(200, {"success": True, "data": {"markdown": ""}}),
    _Resp(200, ValueError("not json")),
])
def test_firecrawl_failures_degrade_to_none(monkeypatch, resp):
    """鉴权失败、额度用尽、空正文、非 JSON 都只返回 None，不抛异常。"""
    _with_key(monkeypatch)
    _fake_httpx(monkeypatch, resp)
    assert _run(wf._fetch_via_firecrawl("https://example.com")) is None


# ---------- 内容类型路由：JSON 直通 ----------

def test_json_passthrough(monkeypatch):
    """数据接口返回的 JSON 要原样交给模型，而不是报「非 HTML 内容」。"""
    _with_key(monkeypatch)  # 有 key 也不该走出口阶梯，本地 200 就直接返回

    class _JsonResp:
        status_code = 200
        headers = {"content-type": "application/json; charset=utf-8"}
        charset_encoding = "utf-8"
        encoding = "utf-8"
        url = "https://example.com/api"
        text = '{"answer_count": 21477, "name": "赵泠"}'

    class _JsonClient(_Client):
        async def get(self, *a, **kw):
            return _JsonResp()

    monkeypatch.setattr(wf.httpx, "AsyncClient", lambda **kw: _JsonClient(None))
    monkeypatch.setattr(wf.settings, "fetch_backend", "local")
    out = _run(wf.web_fetch("https://example.com/api", max_chars=200))
    assert out["via"] == "local-json"
    assert json.loads(out["text"])["answer_count"] == 21477
