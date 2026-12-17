"""全局配置。所有可调参数集中在这里，方便 2C2G 小机器上做限流。

读取优先级：真实环境变量 > ~/.dsh/config.json > 项目 .env > 代码默认值。

中间那一层是为了兼容老师那套 deepseek-harness 的习惯：
它的用户配置放在 ~/.dsh/config.json（里面有 connection.apiKey、webSearch.apiKey 等）。
我们只做「读得到就用」的宽松兼容，不强制用户改文件位置。
"""
from __future__ import annotations

import json
import os

from dotenv import load_dotenv

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# load_dotenv 会把 .env 的内容写进 os.environ，之后就分不清来源了。
# 所以在只有 shell 环境变量的时候先拍个快照，用来实现「环境变量优先」。
_ENV_SHELL: dict[str, str] = dict(os.environ)

load_dotenv(os.path.join(_ROOT, ".env"))

DEFAULT_USER_CONFIG = os.path.expanduser("~/.dsh/config.json")

# ~/.dsh/config.json 里可能出现的位置（老师那套的字段名，外加几种常见写法）
_BASE_URL_KEYS = ("baseUrl", "base_url", "connection.baseUrl", "llm.baseUrl", "model.baseUrl")
_API_KEY_KEYS = (
    "apiKey",
    "api_key",
    "connection.apiKey",
    "model.apiKey",
    "llm.apiKey",
    "webSearch.apiKey",
    "search.apiKey",
)
_MODEL_KEYS = ("model", "model.name", "connection.model", "llm.model")
_PROTOCOL_KEYS = ("protocol", "connection.protocol")


def _dig(obj: object, path: str):
    """按 a.b.c 取值；中途遇到不是 dict 的节点就返回 None。"""
    cur = obj
    for part in path.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
        if cur is None:
            return None
    return cur


def read_user_config(path: str | None = None) -> dict:
    """读 ~/.dsh/config.json。文件不存在、格式不对都只当没配过。"""
    p = path or os.getenv("DSH_CONFIG") or DEFAULT_USER_CONFIG
    if not p or not os.path.exists(p):
        return {}
    try:
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


# 启动时就尝试读一次用户配置；没有也不影响，后面回落到 .env
_UC: dict = read_user_config()


def _val(env_key: str, *cfg_paths: str, default: str = "") -> str:
    """三级取值：shell 环境变量 > ~/.dsh/config.json > .env > 默认值。"""
    v = _ENV_SHELL.get(env_key, "")
    if v != "":
        return v
    for p in cfg_paths:
        jv = _dig(_UC, p)
        if jv is not None and not isinstance(jv, (dict, list)) and str(jv) != "":
            return str(jv)
    v = os.environ.get(env_key, "")
    return v if v != "" else default


class Settings:
    # ---- 服务 ----
    host: str = os.getenv("HOST", "0.0.0.0")
    port: int = int(os.getenv("PORT", "8000"))

    # ---- LLM（OpenAI 兼容协议，DeepSeek / 通义 / OpenAI 都能直接换）----
    llm_base_url: str = _val(
        "LLM_BASE_URL", *_BASE_URL_KEYS, default="https://api.deepseek.com/v1"
    )
    llm_api_key: str = _val("LLM_API_KEY", *_API_KEY_KEYS, default="")
    llm_model: str = _val("LLM_MODEL", *_MODEL_KEYS, default="deepseek-chat")
    # auto 会按 base_url 里的关键字判断；Claude Code 那类网关请显式写 anthropic
    llm_protocol: str = _val("LLM_PROTOCOL", *_PROTOCOL_KEYS, default="auto")
    llm_max_tokens: int = int(os.getenv("LLM_MAX_TOKENS", "3072"))
    # 没有 API Key 时自动切到内置规则版 agent，保证课堂演示不翻车
    force_mock: bool = os.getenv("FORCE_MOCK", "0") == "1"

    # ---- 搜索 / 抓取的官方 API（可选）----
    # 配了 key 时 web_search 会额外接一路 DeepSeek 官方搜索（不受反爬影响），
    # web_fetch 会先走官方 Fetch 再回落本地解析。key 默认复用模型的 key。
    search_api_base: str = _val(
        "SEARCH_API_BASE", "searchApiBase", "search.baseUrl", default=llm_base_url
    )
    search_api_key: str = _val("SEARCH_API_KEY", *_API_KEY_KEYS, default=llm_api_key)
    # auto = 有 key 先走 API、失败回落本地；local = 只用本地抓取；deepseek = 只用 API
    fetch_backend: str = os.getenv("FETCH_BACKEND", "auto")

    # ---- 第三方抓取出口（可选）----
    # 本质是一个「换出口」能力：本机直连被 403 / 超时挡住时，借别人的出口再抓一次。
    # 只在前面几级出口都失败后才调用，避免烧额度。
    firecrawl_api_key: str = os.getenv("FIRECRAWL_API_KEY", "").strip()
    firecrawl_base: str = os.getenv("FIRECRAWL_BASE", "https://api.firecrawl.dev").rstrip("/")

    # ---- 抓取限流（小内存机器的保命参数）----
    http_timeout: float = float(os.getenv("HTTP_TIMEOUT", "15"))
    max_concurrency: int = int(os.getenv("MAX_CONCURRENCY", "4"))
    max_fetch_chars: int = int(os.getenv("MAX_FETCH_CHARS", "6000"))
    search_top_k: int = int(os.getenv("SEARCH_TOP_K", "5"))

    # ---- Agent ----
    max_steps: int = int(os.getenv("AGENT_MAX_STEPS", "10"))

    # ---- 配置来源（/mode 里显示用）----
    config_file: str = os.getenv("DSH_CONFIG") or (DEFAULT_USER_CONFIG if _UC else "")

    user_agent: str = os.getenv(
        "USER_AGENT",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    )


settings = Settings()


def apply_user_config(path: str) -> int:
    """命令行 --config 用：把指定 json 读进来并覆盖到 settings。

    返回读到的顶层键数量；0 表示文件不存在或解析失败。
    """
    global _UC
    data = read_user_config(path)
    if not data:
        return 0
    _UC = data
    settings.llm_base_url = _val("LLM_BASE_URL", *_BASE_URL_KEYS, default=settings.llm_base_url)
    settings.llm_api_key = _val("LLM_API_KEY", *_API_KEY_KEYS, default=settings.llm_api_key)
    settings.llm_model = _val("LLM_MODEL", *_MODEL_KEYS, default=settings.llm_model)
    settings.llm_protocol = _val("LLM_PROTOCOL", *_PROTOCOL_KEYS, default=settings.llm_protocol)
    settings.search_api_base = _val(
        "SEARCH_API_BASE", "searchApiBase", "search.baseUrl", default=settings.llm_base_url
    )
    settings.search_api_key = _val(
        "SEARCH_API_KEY", *_API_KEY_KEYS, default=settings.llm_api_key
    )
    settings.config_file = path
    return len(data)
