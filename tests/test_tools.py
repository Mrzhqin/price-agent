"""离线单测：只测纯函数，不联网、不打别人服务器。

这些点都是实际踩过的坑，改代码时能挡住回归。
"""
import base64
import urllib.parse

import pytest

from app.agent.core import extract_product
from app.tools.price_parse import extract_offers, extract_price
from app.tools.registry import _group_by_spec, _model_of, _spec_of
from app.tools.web_fetch import FetchError, _check_url, extract_main_text
from app.tools.web_search import _decode_bing_url


# ---------- 商品名抽取 ----------

@pytest.mark.parametrize("q,expect", [
    ("帮我比价 iPhone 16 128G 在哪个平台最便宜", "iPhone 16 128G"),
    ("华为 Mate 70 各平台报价对比", "华为 Mate 70"),
    ("小米15多少钱", "小米15"),
])
def test_extract_product(q, expect):
    assert extract_product(q) == expect


# ---------- 规格 / 型号分组 ----------

def test_spec_of():
    assert _spec_of("苹果iPhone 16（128GB）") == "128GB"
    assert _spec_of("小米15(12GB/256GB)") == "12GB/256GB"
    assert _spec_of("裸机无规格") == "标准版"


def test_model_of_strips_parentheses():
    assert _model_of("小米15(12GB/256GB)") == "小米15"
    assert _model_of("小米15 Ultra(12GB/256GB)") == "小米15 ultra"


def test_group_does_not_merge_different_models():
    """小米15 和 小米15 Ultra 规格相同，但绝不能并成一组。"""
    matrix = [
        {"platform": "京东", "price": 3599.0, "product": "小米15(12GB/256GB)", "source": "zol", "url": ""},
        {"platform": "天猫", "price": 3999.0, "product": "小米15(12GB/256GB)", "source": "zol", "url": ""},
        {"platform": "京东", "price": 5699.0, "product": "小米15 Ultra(12GB/256GB)", "source": "zol", "url": ""},
    ]
    groups = _group_by_spec(matrix)
    assert len(groups) == 2
    models = {g["model"] for g in groups}
    assert models == {"小米15", "小米15 Ultra"}
    for g in groups:
        assert g["lowest"]["price"] == g["offers"][0]["price"]


def test_group_keeps_specs_separate():
    matrix = [
        {"platform": "京东", "price": 5099.0, "product": "苹果iPhone 16（128GB）", "source": "zol", "url": ""},
        {"platform": "京东", "price": 6099.0, "product": "苹果iPhone 16（256GB）", "source": "zol", "url": ""},
    ]
    groups = _group_by_spec(matrix)
    assert len(groups) == 2
    assert {g["spec"] for g in groups} == {"128GB", "256GB"}


# ---------- 价格抽取 ----------

def test_thousands_separator_not_truncated():
    """¥5,099 必须解析成 5099，不能截成 5。"""
    html = '<div class="card"><span>京东</span><em>¥5,099</em></div>'
    offers = extract_offers(html)
    assert offers[0]["price"] == 5099.0


def test_offers_sorted_and_deduped():
    html = (
        '<div class="c1"><span>天猫</span><em>¥5,308</em></div>'
        '<div class="c2"><span>京东</span><em>¥5,099</em></div>'
        '<div class="c3"><span>京东</span><em>¥5,199</em></div>'
    )
    offers = extract_offers(html)
    assert [o["platform"] for o in offers] == ["京东", "天猫"]
    assert offers[0]["price"] == 5099.0  # 同平台保留更低的那条


def test_absurd_price_rejected():
    """页面角标里的 ¥1 不该被当成商品价。"""
    html = '<div class="tag"><span>京东</span><em>¥1</em></div>'
    assert extract_offers(html) == []


def test_extract_price_from_json_ld():
    html = ('<script type="application/ld+json">'
            '{"@type":"Product","offers":{"price":"5999","priceCurrency":"CNY"}}'
            '</script>')
    info = extract_price(html, "")
    assert info.price == 5999.0 and info.source == "json-ld"


# ---------- web_fetch 安全与正文 ----------

@pytest.mark.parametrize("url", [
    "http://127.0.0.1/admin",
    "http://192.168.1.1/",
    "http://169.254.169.254/latest/meta-data/",
    "file:///etc/passwd",
])
def test_ssrf_guard(url):
    with pytest.raises(FetchError):
        _check_url(url)


def test_extract_main_text_strips_nav_and_script():
    html = """
    <html><head><title>测试页</title></head>
    <body>
      <nav>导航 菜单 登录 注册</nav>
      <div class="content">
        <p>这是正文第一段，讲的是价格信息和商品参数。</p>
        <p>这是正文第二段，内容也是有效信息。</p>
        <script>var x = 1;</script>
      </div>
      <footer>版权所有</footer>
    </body></html>
    """
    title, text = extract_main_text(html)
    assert title == "测试页"
    assert "正文第一段" in text
    assert "导航" not in text and "版权所有" not in text
    assert "var x" not in text


# ---------- Bing 跳转链接还原 ----------

def test_decode_bing_redirect():
    real = "https://detail.zol.com.cn/cell_phone/index1950439.shtml"
    payload = "a1" + base64.urlsafe_b64encode(real.encode()).decode().rstrip("=")
    href = "https://www.bing.com/ck/a?u=" + urllib.parse.quote(payload)
    assert _decode_bing_url(href) == real


def test_decode_bing_plain_url_passthrough():
    url = "https://example.com/a"
    assert _decode_bing_url(url) == url
