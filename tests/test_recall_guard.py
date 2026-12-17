"""召回质量守卫与域名熔断的单测。

这两个机制是「搜索跑偏」和「反复撞墙」的兜底，判定逻辑容易被后续改动悄悄弄坏，
所以把关键行为固定下来：正常召回不能误伤，跑偏召回必须识别，熔断必须真的拦住。
"""
import app.tools.web_fetch as _wf_module  # noqa: F401  (占位，实际用下面的函数)
from app.tools.web_fetch import (
    _clear_host_fail,
    _host_cooldown_left,
    _mark_host_fail,
)
from app.tools.web_search import (
    SearchHit,
    _assess,
    _degrade_variant,
    _strip_dictionary,
)


def _hit(title: str, url: str = "https://example.com/a", snippet: str = "") -> SearchHit:
    return SearchHit(title=title, url=url, snippet=snippet,
                     domain=url.split("/")[2], engine="bing")


def test_dictionary_hits_are_degraded():
    """专名被切成单字、结果全是字典释义 → 必须判定为 degraded。"""
    hits = [
        _hit("赵（汉语汉字）_百度百科", "https://baike.baidu.com/item/a"),
        _hit("赵 zhào - 汉典", "https://www.zdic.net/hans/a"),
        _hit("赵（zhào）- 赵的意思与解释 | 汉语国学", "https://www.hanyuguoxue.com/zidian"),
        _hit("赵姓_百度百科", "https://baike.baidu.com/item/b"),
        _hit("赵姓概况和115位古今名人 - 知乎", "https://zhuanlan.zhihu.com/p/1"),
    ]
    verdict = _assess("赵泠 知乎 回答数", hits)
    assert verdict["verdict"] == "degraded"
    assert verdict["reason"]


def test_normal_hits_are_not_flagged():
    """正常命中不能被误判——误判会触发无谓的重搜，白烧时间预算。"""
    hits = [
        _hit("喝大水、睡大觉、练薄肌？“极简养生”刷屏", "https://news.qq.com/a"),
        _hit("“喝大水、睡大觉、练薄肌”刷屏，疾控部门提醒", "https://health.people.com.cn/b"),
    ]
    assert _assess("喝大水 练薄肌 睡大觉", hits)["verdict"] == "ok"


def test_english_query_not_rewritten():
    """英文按空格分词，不会被拆字；硬加引号只会收窄召回，所以不换打法。"""
    assert _degrade_variant("Beijing Central Axis UNESCO 1714") == ""


def test_chinese_query_gets_quoted_and_excluded():
    """中文跑偏时，换打法要带上整体匹配和字典站排除。"""
    alt = _degrade_variant("赵泠 知乎 回答数")
    assert '"赵泠"' in alt
    assert "-site:zdic.net" in alt


def test_strip_dictionary_keeps_normal_baike():
    """百科的正常词条是有用的，只有「汉语汉字」这类标题才该被剔除。"""
    hits = [
        _hit("赵（汉语汉字）_百度百科", "https://baike.baidu.com/item/a"),
        _hit("北京中轴线_百度百科", "https://baike.baidu.com/item/b"),
        _hit("赵 zhào - 汉典", "https://www.zdic.net/hans/a"),
        _hit("北京中轴线 - 世界遗产中心", "https://whc.unesco.org/en/list/1714/"),
    ]
    kept = _strip_dictionary(hits)
    titles = [h.title for h in kept]
    assert "北京中轴线_百度百科" in titles
    assert "北京中轴线 - 世界遗产中心" in titles
    assert not any("汉语汉字" in t or "汉典" in t for t in titles)


def test_host_circuit_breaker():
    """同一域名连续失败两次后必须进入冷却，期间拦住后续请求。"""
    # 用独有域名，避免和别的用例共用全局计数
    url = "https://breaker-probe.example.com/x"

    _mark_host_fail(url)
    assert _host_cooldown_left(url) == 0  # 第一次失败还不熔断

    _mark_host_fail(url)
    assert _host_cooldown_left(url) > 0  # 第二次失败开始冷却

    _clear_host_fail(url)
    assert _host_cooldown_left(url) == 0  # 成功后清零，恢复正常