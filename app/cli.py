"""命令行聊天客户端。

老师的检查要求里写的是「命令行聊天形式」，网页界面只是附加展示。
这里给出一个纯终端 REPL：同一个 agent 循环，只在输出层换成文本。

用法（根目录的 ./dsh 与 python -m app.cli 等价）：
    ./dsh                               # 进入交互式聊天，连续多轮对话
    ./dsh prompt "任务内容"              # 执行一次任务，输出答案后退出
    ./dsh prompt "任务内容" > out.md     # 把最终答案写进文件
    ./dsh tools                         # 列出已注册的工具
    ./dsh --config /path/config.json    # 指定配置文件（默认 ~/.dsh/config.json）
    ./dsh --rule                        # 强制规则版，不花 token、断网也能演示
    ./dsh --help                        # 查看命令说明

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
from .config import apply_user_config, settings
from .tools.registry import schemas

_TTY = sys.stdout.isatty()

# argparse 的 help 里用的用法说明，尽量对齐老师演示里 dsh 的分区写法
USAGE_TEXT = """用法说明：
  dsh                              进入交互式聊天，连续多轮对话
  dsh prompt "任务内容"             执行一次任务，输出答案后退出
  dsh prompt "任务内容" > out.md    把答案重定向到文件
  dsh tools                        列出已注册的工具
  dsh --config /path/config.json   指定用户配置文件（默认 ~/.dsh/config.json）
  dsh --rule                       强制规则版（不调用模型）
  dsh --help                       查看本说明

交互命令：
  /tools 工具清单   /mode 当前模式   /clear 清空上下文   /quit 退出"""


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
    if settings.config_file:
        print(dim(f"  配置：{settings.config_file}"))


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


async def once(task: str, force_rule: bool) -> str:
    """单次执行：跑一轮 agent，打印答案后退出（对应 dsh prompt "任务"）。

    终端里带颜色逐条渲染；被重定向到文件时只输出最终答案，方便 > report.md。
    """
    answer = ""
    async for ev in run_agent(task, [], force_mock=force_rule):
        if _TTY:
            _render(ev)
        if ev.get("type") == "final":
            answer = ev.get("text", "")
    if not _TTY:
        print(answer)
    elif not answer:
        print(red("[错误] 没有得到回答"))
    return answer


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dsh",
        usage="dsh [命令] [选项]",
        description="电子产品比价 agent · 命令行版（web_search / web_fetch / price_compare）",
        epilog=USAGE_TEXT,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        add_help=False,
    )
    # 让 help 的分区标题也是中文，和老师演示里的写法一致
    parser._positionals.title = "命令"
    parser._optionals.title = "选项"

    parser.add_argument(
        "command", nargs="?", metavar="命令",
        help="留空=交互式聊天；prompt=单次执行；tools=列出工具",
    )
    parser.add_argument(
        "task", nargs="?", metavar="任务",
        help="单次执行时的任务内容，配合 prompt 使用",
    )
    parser.add_argument("-h", "--help", action="help", help="查看本说明")
    parser.add_argument("--rule", action="store_true", help="强制规则版，不调用模型")
    parser.add_argument("--tools", action="store_true", help="列出工具后退出")
    parser.add_argument("--config", metavar="PATH", help="指定配置文件（默认 ~/.dsh/config.json）")
    return parser


def main() -> None:
    parser = _build_parser()
    args = parser.parse_args()

    # --config 要在任何 agent 调用之前生效
    if args.config:
        loaded = apply_user_config(args.config)
        if loaded == 0:
            print(red(f"[错误] 读不到配置文件：{args.config}"), file=sys.stderr)
            sys.exit(1)

    if args.tools or args.command == "tools":
        _print_tools()
        return

    if args.command == "prompt":
        if not args.task:
            print(red('[错误] 用法：dsh prompt "任务内容"'), file=sys.stderr)
            sys.exit(2)
        try:
            asyncio.run(once(args.task, args.rule))
        except KeyboardInterrupt:
            print(dim("\n（已中断）"), file=sys.stderr)
        return

    if args.command is not None:
        parser.error(f"未知命令：{args.command}（可用命令：prompt、tools）")

    try:
        asyncio.run(repl(args.rule))
    except KeyboardInterrupt:
        print(dim("\n再见。"))


if __name__ == "__main__":
    main()
