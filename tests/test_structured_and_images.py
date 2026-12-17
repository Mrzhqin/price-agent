"""结构化正文压缩 + 图片证据地址的单测。

对应两个真实踩过的坑：
  1. 数据接口返回的 JSON 没有句号，按句压缩退化成「截前 1200 字」，
     模型的头部字段（id / created_at）被留下，正文 text 和图片字段全被扔掉；
  2. 榜单、图表只存在于页面图片里，正文里拿不到，需要把图片地址带出来让模型去 OCR。
"""
import importlib
import json

wf = importlib.import_module("app.tools.web_fetch")
core = importlib.import_module("app.agent.core")


def test_condense_json_keeps_body_and_image_url():
    sample = json.dumps({
        "visible": {"type": 0},
        "created_at": "Fri Sep 04 11:00:00 +0800 2026",
        "id": 5339379767445197,
        "text": "滴滴8月互动互动榜单新鲜出炉！本月互动榜前五名在这里，获奖名单见图",
        "pic_infos": {"001": {"large": {"url": "https://wx1.sinaimg.cn/large/abc.jpg"}}},
        "padding": "x" * 30000,
    }, ensure_ascii=False)

    out = core._condense(sample, "BILE比乐宠食 2026年9月 粉丝互动榜 排名第一 昵称", budget=1200)

    assert len(out) <= 1200
    assert "互动榜前五名" in out          # 正文没被头部元数据挤掉
    assert "sinaimg" in out               # 图片地址保底保留


def test_condense_json_falls_back_when_truncated():
    """被 max_chars 截断、解析不了的 JSON：正则捞字段，不裸截头。"""
    broken = '{"id":1,"created_at":"2026-09-04","text":"' + "互动榜单前五名" * 50 + '","tail":"cut'
    out = core._condense(broken, "互动榜单 前五名 昵称", budget=200)
    assert "互动榜单" in out


def test_plain_text_still_uses_sentence_condense():
    key = "问到的关键数字是 21477，这个数字来自一手统计口径，可以和前文的计数相互印证。"
    text = "第一句无关内容。" * 100 + key + "其他内容。" * 100
    out = core._condense(text, "关键数字", budget=200)
    assert "21477" in out


def test_extract_image_urls_markdown_and_raw():
    md = "正文 ![榜单截图](https://a.cn/board.jpg) 还有 https://b.cn/chart.png?x=1"
    assert wf._extract_image_urls(md) == ["https://a.cn/board.jpg", "https://b.cn/chart.png?x=1"]


def test_extract_html_images_skips_spacer():
    html = ('<html><body><img src="https://x.cn/spacer.gif">'
            '<img data-src="/pic/board.jpg"><img src="/pic/logo.png"></body></html>')
    got = wf._extract_html_images(html, "https://m.weibo.cn/status/1")
    assert "https://m.weibo.cn/pic/board.jpg" in got
    assert all("spacer" not in u for u in got)

def test_tool_markup_detected():
    """模型把工具调用写成正文标记文本时要能认出来，不能当最终答案交上去。"""
    leak = '<｜DSML｜ calls><｜DSML｜ invoke name="web_fetch"><｜DSML｜ parameter name="url">https://x.cn'
    assert core._TOOL_MARKUP_RE.search(leak)
    assert core._TOOL_MARKUP_RE.search('<|tool▁calls▁begin|>')
    assert not core._TOOL_MARKUP_RE.search("这是正常的中文答案，包含 <b>加粗</b> 和 <div> 标签")


import asyncio


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _json_client(payload: str):
    class _R:
        status_code = 200
        headers = {"content-type": "application/json; charset=utf-8"}
        charset_encoding = "utf-8"
        encoding = "utf-8"
        url = "https://m.weibo.cn/api/statuses/show?id=1"
        text = payload

    class _C:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, *a, **kw):
            return _R()

    return _C()


def test_json_passthrough_keeps_body_beyond_6000(monkeypatch):
    """微博接口 3 万字的 JSON：text / pic_infos 排在 6000 字之后，不能再被硬截丢。"""
    pad = "x" * 8000
    payload = ('{"visible":{"type":0},"created_at":"2026-09-04","junk":"' + pad +
               '","text":"8月互动榜单前五名在这里，获奖名单见图",'
               '"pic_infos":{"001":{"large":{"url":"https:\\/\\/wx1.sinaimg.cn\\/large\\/abc.jpg"}}}}')
    monkeypatch.setattr(wf.httpx, "AsyncClient", lambda **kw: _json_client(payload))
    monkeypatch.setattr(wf.settings, "fetch_backend", "local")
    out = _run(wf.web_fetch("https://m.weibo.cn/api/statuses/show?id=1", max_chars=6000))
    assert out["via"] == "local-json"
    assert "互动榜单前五名" in out["text"]          # 正文没有被 6000 字截掉
    assert out.get("images") == ["https://wx1.sinaimg.cn/large/abc.jpg"]  # 转义斜杠也认

    short = core._condense(out["text"], "微博 互动榜 排名第一 粉丝昵称", budget=1200)
    assert "互动榜单前五名" in short and "sinaimg" in short


def test_short_api_text_prefers_richer_local(monkeypatch):
    """DeepSeek reader 只抽到页脚（<600 字、没有日期）时，换本地解析再比信息量。"""
    async def fake_api(url):
        return "华南理工大学计算机学院", "地址：广州市天河区五山路 电话：020-8711xxxx " + "学院简介" * 30

    class _Html:
        status_code = 200
        headers = {"content-type": "text/html; charset=utf-8"}
        charset_encoding = "utf-8"
        encoding = "utf-8"
        url = "http://www2.scut.edu.cn/cs/22291/list.htm"
        text = ("<html><body><ul>" + "".join(
            f'<li><a href="/2024/09{i}/c1.htm">关于2024年9月{i}日教学安排的通知</a><span>2024-09-0{i}</span></li>'
            for i in range(1, 7)) + "</ul></body></html>")

    class _HtmlClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, *a, **kw):
            return _Html()

    monkeypatch.setattr(wf.settings, "fetch_backend", "auto")
    monkeypatch.setattr(wf, "_fetch_via_api", fake_api)
    monkeypatch.setattr(wf.httpx, "AsyncClient", lambda **kw: _HtmlClient())
    out = _run(wf.web_fetch("http://www2.scut.edu.cn/cs/22291/list.htm", max_chars=3000))
    assert out["via"] == "local"
    assert "2024-09-01" in out["text"]              # 日期清清楚楚，能逐条清点
