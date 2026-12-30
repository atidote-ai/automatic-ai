"""配置加载与基础校验模块。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MODEL = "gemini-3.8-flash"
DEFAULT_THINKING_LEVEL = "medium"
ALLOWED_THINKING_LEVELS = ("low", "medium", "high")


class ConfigError(ValueError):
    """配置缺失或非法时抛出的清晰异常。"""


@dataclass(frozen=True)
class Settings:
    """运行配置（从 .env 及环境变量加载）。"""

    gemini_api_key: str
    gemini_model: str = DEFAULT_MODEL
    gemini_thinking_level: str = DEFAULT_THINKING_LEVEL


def load_settings(env_path: Path | str | None = None) -> Settings:
    """加载 .env 配置并做严格校验。"""
    target_env = Path(env_path) if env_path is not None else PROJECT_ROOT / ".env"
    if target_env.is_file():
        load_dotenv(dotenv_path=target_env, override=False)
    else:
        load_dotenv(override=False)

    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise ConfigError(
            "未检测到 GEMINI_API_KEY。请先将 .env.example 复制为 .env，"
            "并填入你在 Google AI Studio 获取的有效 API Key。"
        )

    model = os.getenv("GEMINI_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL
    thinking_level = (
        os.getenv("GEMINI_THINKING_LEVEL", DEFAULT_THINKING_LEVEL).strip().lower()
        or DEFAULT_THINKING_LEVEL
    )

    if thinking_level == "minimal":
        raise ConfigError(
            "配置错误：GEMINI_THINKING_LEVEL 禁止使用 'minimal'。"
            "本项目第 1 轮提取与第 2 轮复审全程统一使用 'medium'（且 gemini-3.8-flash 不支持 minimal）。"
        )

    if thinking_level not in ALLOWED_THINKING_LEVELS:
        allowed = ", ".join(ALLOWED_THINKING_LEVELS)
        raise ConfigError(
            f"配置错误：GEMINI_THINKING_LEVEL='{thinking_level}' 无效，"
            f"仅支持: {allowed}（推荐保持 medium）。"
        )

    return Settings(
        gemini_api_key=api_key,
        gemini_model=model,
        gemini_thinking_level=thinking_level,
    )
