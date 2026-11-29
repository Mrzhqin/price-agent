"""全局配置。所有可调参数集中在这里，方便 2C2G 小机器上做限流。"""
from __future__ import annotations

import os

from dotenv import load_dotenv

# 固定读项目根目录的 .env，避免「在哪个目录启动就读不到」这种坑
load_dotenv(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"))


class Settings:
    # ---- 服务 ----
    host: str = os.getenv("HOST", "0.0.0.0")
    port: int = int(os.getenv("PORT", "8000"))

    # ---- LLM（OpenAI 兼容协议，DeepSeek / 通义 / OpenAI 都能直接换）----
    llm_base_url: str = os.getenv("LLM_BASE_URL", "https://api.deepseek.com/v1")
    llm_api_key: str = os.getenv("LLM_API_KEY", "")
    llm_model: str = os.getenv("LLM_MODEL", "deepseek-chat")
    # auto 会按 base_url 里的关键字判断；Claude Code 那类网关请显式写 anthropic
    llm_protocol: str = os.getenv("LLM_PROTOCOL", "auto")
    llm_max_tokens: int = int(os.getenv("LLM_MAX_TOKENS", "2048"))
    # 没有 API Key 时自动切到内置规则版 agent，保证课堂演示不翻车
    force_mock: bool = os.getenv("FORCE_MOCK", "0") == "1"

    # ---- 抓取限流（小内存机器的保命参数）----
    http_timeout: float = float(os.getenv("HTTP_TIMEOUT", "15"))
    max_concurrency: int = int(os.getenv("MAX_CONCURRENCY", "4"))
    max_fetch_chars: int = int(os.getenv("MAX_FETCH_CHARS", "6000"))
    search_top_k: int = int(os.getenv("SEARCH_TOP_K", "10"))

    # ---- Agent ----
    max_steps: int = int(os.getenv("AGENT_MAX_STEPS", "8"))

    user_agent: str = os.getenv(
        "USER_AGENT",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    )


settings = Settings()
