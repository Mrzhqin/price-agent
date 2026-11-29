"""协议转换的单测：OpenAI 风格 ←→ Anthropic 风格。

这两组函数最容易在改动中悄悄坏掉，而一旦坏了，真实网关会直接 400，
现场演示就是白屏。所以固定住。
"""
from app.agent.llm import from_anthropic_response, to_anthropic_messages


def test_system_goes_top_level():
    msgs = [
        {"role": "system", "content": "你是比价助手"},
        {"role": "user", "content": "iPhone 16 多少钱"},
    ]
    system, converted = to_anthropic_messages(msgs)
    assert system == "你是比价助手"
    assert [m["role"] for m in converted] == ["user"]
    assert all(m["role"] != "system" for m in converted)


def test_assistant_tool_calls_become_tool_use_blocks():
    msgs = [
        {"role": "user", "content": "比价"},
        {"role": "assistant", "content": "我查一下", "tool_calls": [{
            "id": "call_1", "type": "function",
            "function": {"name": "price_compare", "arguments": '{"product": "iPhone 16"}'},
        }]},
    ]
    _, converted = to_anthropic_messages(msgs)
    blocks = converted[-1]["content"]
    text = [b for b in blocks if b["type"] == "text"]
    tool_use = [b for b in blocks if b["type"] == "tool_use"]
    assert text and text[0]["text"] == "我查一下"
    assert tool_use[0]["id"] == "call_1"
    assert tool_use[0]["name"] == "price_compare"
    # 参数是对象，不是 JSON 字符串
    assert tool_use[0]["input"] == {"product": "iPhone 16"}


def test_consecutive_tool_results_are_merged():
    """Anthropic 要求 user/assistant 交替，两条工具结果必须并成一条 user 消息。"""
    msgs = [
        {"role": "user", "content": "比价"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "web_search", "arguments": '{"query":"x"}'}},
            {"id": "c2", "type": "function", "function": {"name": "web_fetch", "arguments": '{"url":"y"}'}},
        ]},
        {"role": "tool", "tool_call_id": "c1", "content": "搜索结果"},
        {"role": "tool", "tool_call_id": "c2", "content": "正文"},
    ]
    _, converted = to_anthropic_messages(msgs)
    roles = [m["role"] for m in converted]
    assert roles == ["user", "assistant", "user"]  # 两条 tool 合成一条
    results = converted[-1]["content"]
    assert [b["tool_use_id"] for b in results] == ["c1", "c2"]
    assert results[0]["type"] == "tool_result"


def test_from_anthropic_response_flattens_blocks():
    data = {"content": [
        {"type": "text", "text": "先查价。"},
        {"type": "tool_use", "id": "toolu_01", "name": "price_compare", "input": {"product": "Mate 70"}},
    ]}
    out = from_anthropic_response(data)
    assert out["content"] == "先查价。"
    assert out["tool_calls"][0]["id"] == "toolu_01"
    assert out["tool_calls"][0]["function"]["name"] == "price_compare"
    # 转回 OpenAI 风格后，arguments 必须是 JSON 字符串
    assert out["tool_calls"][0]["function"]["arguments"] == '{"product": "Mate 70"}'


def test_from_anthropic_response_text_only():
    out = from_anthropic_response({"content": [{"type": "text", "text": "结论：京东最便宜"}]})
    assert out["content"] == "结论：京东最便宜"
    assert out["tool_calls"] == []
