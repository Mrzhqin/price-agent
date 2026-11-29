"""命令行聊天客户端。

老师的检查要求里写的是「命令行聊天形式」，网页界面只是附加展示。
这里给出一个纯终端 REPL：同一个 agent 循环，只在输出层换成文本。

用法：
    python -m app.cli           # 按 .env 配置自动决定规则版 / 模型版
    python -m app.cli --rule    # 强制规则版，不花 token、断网也能演示
    python -m app.cli --tools   # 只列出注册在案的工具就退出

交互命令：
    /tools   看工具清单
    /mode    看当前是规则版还是模型版
    /clear   清空上下文
    /help    帮助
    /quit    退出（Ctrl+C / Ctrl+D 也行）
"""
from __future__ import annotations

import argparse
import asyncio
import sys
import time

from .agent.core import run_agent
from .config import settings
from .tools.registry import schemas

_TTY = sys.stdout.isatty()


def _c(text: str, code: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _TTY else text


def dim(t):  return _c(t, "2")
def cyan(t): return _c(t, "36")
def green(t): return _c(t, "32")
def yellow(t): return _c(t, "33")
def red(t):  return _c(t, "31")
def bold(t): return _c(t, "1")


BANNER = r"""
  电子产品价格对比 · 命令行版
  web_search  ·  web_fetch  ·  price_compare
"""


def _print_tools() -> None:
    print(bold("\n已注册工具："))
    for s in schemas():
        fn = s["function"]
        desc = fn.get("description", "").split("\n")[0]
        print(f"  {cyan(fn['name']):<16} {desc}")


def _print_mode(force_rule: bool) -> None:
    if force_rule:
        print(dim("  当前：规则版（不调用模型，按关键词走固定链路）"))
    elif settings.llm_api_key:
        print(dim(f"  当前：模型版（{settings.llm_model} @ {settings.llm_base_url}）"))
    else:
        print(dim("  当前：规则版（未配置 LLM_API_KEY，自动降级）"))


def _render(ev: dict) -> None:
    """把一个事件渲染成一行终端输出。"""
    kind = ev.get("type")
    if kind == "start":
        return
    if kind == "thought":
        print(f"{yellow('[思考]')} {ev.get('text', '')}")
    elif kind == "tool_call":
        args = ev.get("args") or {}
        arg_text = ", ".join(f"{k}={v!r}" for k, v in args.items())
        print(f"{cyan('[工具]')} {bold(ev.get('name', ''))}({arg_text})")
    elif kind == "tool_result":
        if not ev.get("ok"):
            print(f"{red('[失败]')} {ev.get('name')} · {ev.get('preview', '')}")
        elif ev.get("empty"):
            print(f"{yellow('[无报价]')} {ev.get('name')} · {ev.get('preview', '')}")
        else:
            print(f"{green('[结果]')} {ev.get('name')} · {ev.get('preview', '')}")
    elif kind == "final":
        print(f"\n{bold(green('[回答]'))}\n{ev.get('text', '')}\n")
    elif kind == "error":
        print(f"{red('[错误]')} {ev.get('text', '')}")


async def _ask(prompt: str) -> str:
    """在事件循环里读一行输入，不阻塞别的协程。Python 3.8 也兼容。"""
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, lambda: input(prompt))


async def repl(force_rule: bool) -> None:
    print(cyan(BANNER))
    _print_mode(force_rule)
    print(dim("  输入商品名开聊，/help 看命令。\n"))

    history: list[dict] = []

    while True:
        try:
            line = (await _ask(bold("你 > "))).strip()
        except (EOFError, KeyboardInterrupt):
            print(dim("\n再见。"))
            return

        if not line:
            continue

        low = line.lower()
        if low in ("/quit", "/exit", "quit", "exit"):
            print(dim("再见。"))
            return
        if low == "/help":
            print(dim("  直接输入问题即可，例如：iPad Air 各平台多少钱"))
            print(dim("  /tools 工具清单   /mode 当前模式   /clear 清空上下文   /quit 退出"))
            continue
        if low == "/tools":
            _print_tools()
            continue
        if low == "/mode":
            _print_mode(force_rule)
            continue
        if low == "/clear":
            history.clear()
            print(dim("  上下文已清空。"))
            continue

        started = time.perf_counter()
        answer = ""
        try:
            async for ev in run_agent(line, history, force_mock=force_rule):
                _render(ev)
                if ev.get("type") == "final":
                    answer = ev.get("text", "")
        except KeyboardInterrupt:
            print(dim("\n  （已中断）"))
            continue
        except Exception as exc:  # noqa: BLE001
            print(red(f"[错误] {type(exc).__name__}: {exc}"))
            continue

        elapsed = time.perf_counter() - started
        print(dim(f"  · {elapsed:.1f}s"))

        # 只把问答正文入栈，工具调用由 agent 内部维护，避免上下文膨胀
        if answer:
            history.append({"role": "user", "content": line})
            history.append({"role": "assistant", "content": answer})
            max_turns = 6
            if len(history) > max_turns * 2:
                history[:] = history[-max_turns * 2:]


def main() -> None:
    parser = argparse.ArgumentParser(description="命令行聊天版电子产品比价 agent")
    parser.add_argument("--rule", action="store_true", help="强制规则版，不调用模型")
    parser.add_argument("--tools", action="store_true", help="列出工具后退出")
    args = parser.parse_args()

    if args.tools:
        _print_tools()
        return

    try:
        asyncio.run(repl(args.rule))
    except KeyboardInterrupt:
        print(dim("\n再见。"))


if __name__ == "__main__":
    main()
