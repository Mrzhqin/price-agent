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
import unicodedata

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


def _cu(text: str, n: int) -> str:
    """256 色前景。比基础 8 色柔和，暗色终端上不刺眼；不支持时也只是一串颜色码，不影响阅读。"""
    return f"\033[38;5;{n}m{text}\033[0m" if _TTY else text


def dim(t):    return _c(t, "2")
def bold(t):   return _c(t, "1")
def cyan(t):   return _cu(t, 81)    # 天蓝
def green(t):  return _cu(t, 114)   # 薄荷绿
def yellow(t): return _cu(t, 215)   # 琥珀
def red(t):    return _cu(t, 203)   # 珊瑚红
def accent(t): return _cu(t, 105)   # 淡紫，品牌色
def white(t):  return _cu(t, 253)


def _w(s: str) -> int:
    """终端显示宽度：全角字符占两列，不按这个算框线一定会错位。"""
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in s)


def _pad(s: str, width: int) -> str:
    return s + " " * max(0, width - _w(s))


_BRUSH = {
    "accent": accent, "dim": dim, "bold": bold, "green": green,
    "amber": yellow, "sky": cyan, "white": white, "red": red,
}


def _paint(text: str, brush: str) -> str:
    return _BRUSH.get(brush, lambda t: t)(text)


_FRAME_W = 56


def _frame(rows: list[list[tuple[str, str]]]) -> str:
    """把若干行包进圆角框；每行按显示列补齐，中文也不会顶破右边界。"""
    bar = "─" * (_FRAME_W + 2)
    out = [accent(f"╭{bar}╮")]
    for parts in rows:
        plain = "".join(t for t, _b in parts)
        body = "".join(_paint(t, b) for t, b in parts)
        out.append(accent("│") + " " + body + " " * (_FRAME_W + 1 - _w(plain)) + accent("│"))
    out.append(accent(f"╰{bar}╯"))
    return "\n".join(out)


def _lead(ch: str, width: int = 3) -> str:
    """图标补齐到固定列宽。⚡ 是宽字符、✦ 是窄字符，不补正文会错位。"""
    return ch + " " * max(1, width - _w(ch))


def _entry(icon: str, name: str, desc: str) -> list[tuple[str, str]]:
    return [
        (_lead(icon) + "  ", "accent"),
        (_pad(name, 16), "sky"),
        ("  " + desc, "dim"),
    ]


_CREEPER_W = 16


def _creeper() -> list[str]:
    """像素苦力怕：绿色方块头 + 两只方眼 + 倒 T 形嘴。

    黑色部分用「黑底空格」画而不是留空，这样即使终端是白底，
    也不会把脸变成白色的洞。
    """
    def G(n: int) -> str:
        return _cu("█" * (2 * n), 70)

    def K(n: int) -> str:
        body = " " * (2 * n)
        return f"\033[48;5;16m{body}\033[0m" if _TTY else body

    rows = [
        G(8),
        G(8),
        G(1) + K(2) + G(2) + K(2) + G(1),
        G(1) + K(2) + G(2) + K(2) + G(1),
        G(3) + K(2) + G(3),
        G(3) + K(2) + G(3),
        G(3) + K(2) + G(3),
        G(8),
    ]
    pad = " " * ((_FRAME_W + 2 - _CREEPER_W) // 2)
    return [pad + r for r in rows]


def _banner() -> str:
    return _frame([
        [],
        [(_lead("✦") + "  ", "accent"), ("DSH", "bold"), ("  ·  ", "dim"), ("搜索问答助手", "white")],
        [("   先查证，再作答", "dim")],
        [],
        _entry("⚡", "price_compare", "各平台真实报价"),
        _entry("◈", "web_search", "多路检索 + RRF 融合"),
        _entry("▤", "web_fetch", "读网页正文"),
        [],
    ])


def _print_tools() -> None:
    items = []
    for s in schemas():
        fn = s["function"]
        desc = fn.get("description", "").split("\n")[0].split("。")[0]
        if _w(desc) > 46:
            desc = desc[:22] + "…"
        items.append((fn["name"], desc))
    print()
    print(f"  {bold('工具清单')}  {dim(f'{len(items)} 个')}")
    for i, (name, desc) in enumerate(items):
        branch = "└─" if i == len(items) - 1 else "├─"
        print(f"  {dim(branch)} {cyan(_pad(name, 15))} {dim(desc)}")
    print()


def _print_mode(force_rule: bool) -> None:
    if force_rule:
        state, note = "规则版", "不调用模型，按关键词走固定链路"
    elif settings.llm_api_key:
        state, note = "模型版", f"{settings.llm_model} @ {settings.llm_base_url}"
    else:
        state, note = "规则版", "未配置 LLM_API_KEY，自动降级"
    print(f"  {dim('模式')}  {green('●')} {bold(state)}  {dim(note)}")
    if settings.config_file:
        print(f"  {dim('配置')}  {dim(str(settings.config_file))}")


_ICON = {
    "thought": ("◐", "amber"),
    "call":    ("⚡", "sky"),
    "ok":      ("✓", "green"),
    "empty":   ("○", "amber"),
    "fail":    ("✗", "red"),
    "error":   ("✗", "red"),
}


def _clip(s: str, width: int = 76) -> str:
    """按显示宽度截断，避免一条工具预览把整行撑爆。"""
    acc, out = 0, []
    for ch in s:
        w = _w(ch)
        if acc + w > width:
            return "".join(out) + "…"
        out.append(ch)
        acc += w
    return s


def _row(key: str, label: str, text: str) -> None:
    icon, brush = _ICON[key]
    print(f"  {_paint(icon, brush)} {_paint(_pad(label, 4), 'dim')} {text}")


def _render(ev: dict) -> None:
    """把一个事件渲染成终端上的一行。"""
    kind = ev.get("type")
    if kind == "start":
        return
    if kind == "thought":
        _row("thought", "思考", white(_clip(ev.get("text", ""))))
    elif kind == "tool_call":
        args = ev.get("args") or {}
        arg_text = ", ".join(f"{k}={v!r}" for k, v in args.items())
        _row("call", "调用", f"{bold(ev.get('name', ''))}  {dim(_clip(arg_text))}")
    elif kind == "tool_result":
        name = ev.get("name") or ""
        preview = dim(_clip(ev.get("preview", "")))
        if not ev.get("ok"):
            _row("fail", "失败", f"{red(name)}  {preview}")
        elif ev.get("empty"):
            _row("empty", "空结果", f"{name}  {preview}")
        else:
            _row("ok", "结果", f"{green(name)}  {preview}")
    elif kind == "final":
        print()
        print(dim("  " + "─" * 46))
        print(f"  {accent('✦')} {bold('回答')}")
        print()
        print(ev.get("text", ""))
        print()
    elif kind == "error":
        _row("error", "错误", red(_clip(ev.get("text", ""))))


async def _ask(prompt: str) -> str:
    """在事件循环里读一行输入，不阻塞别的协程。Python 3.8 也兼容。"""
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, lambda: input(prompt))


async def repl(force_rule: bool) -> None:
    # 清掉敲 ./dsh 之前那几行命令，让横幅从干净的一屏开始
    if _TTY:
        print("\033[H\033[2J", end="", flush=True)
    print()
    for line in _creeper():
        print(line)
    print()
    print(_banner())
    print()
    _print_mode(force_rule)
    print(f"  {dim('直接输入问题，')} {dim('/help')} {dim('看命令')}")
    print()

    history: list[dict] = []

    while True:
        try:
            line = (await _ask(f"  {accent('❯')} ")).strip()
        except (EOFError, KeyboardInterrupt):
            print(dim("\n  再见。"))
            return

        if not line:
            continue

        low = line.lower()
        if low in ("/quit", "/exit", "quit", "exit"):
            print(dim("  再见。"))
            return
        if low == "/help":
            print()
            print(f"  {bold('怎么用')}")
            print(f"  {dim('直接输入问题即可，例如')}  {white('iPhone 16 多少钱')}   {white('周杰伦新歌')}")
            print(f"  {dim('命令')}  {cyan('/tools')} {dim('工具')}   {cyan('/mode')} {dim('模式')}   "
                  f"{cyan('/clear')} {dim('清空上下文')}   {cyan('/quit')} {dim('退出')}")
            print()
            continue
        if low == "/tools":
            _print_tools()
            continue
        if low == "/mode":
            _print_mode(force_rule)
            continue
        if low == "/clear":
            history.clear()
            if _TTY:
                print("\033[H\033[2J", end="", flush=True)
                print(_banner())
                print()
            print(dim("  上下文已清空。"))
            continue

        started = time.perf_counter()
        answer = ""
        tools = 0
        try:
            async for ev in run_agent(line, history, force_mock=force_rule):
                if ev.get("type") == "tool_call":
                    tools += 1
                _render(ev)
                if ev.get("type") == "final":
                    answer = ev.get("text", "")
        except KeyboardInterrupt:
            print(dim("\n  （已中断）"))
            continue
        except Exception as exc:  # noqa: BLE001
            print(f"  {red('✗')} {red(type(exc).__name__)}: {exc}")
            continue

        elapsed = time.perf_counter() - started
        ticks = f"{elapsed:.1f}s"
        if tools:
            ticks += f" · {tools} 次工具调用"
        print(f"  {dim('· ' + ticks)}")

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
        description="搜索问答 agent · 命令行版（price_compare / web_search / web_fetch）",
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
