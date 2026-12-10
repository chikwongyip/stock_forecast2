"""环境变量集中管理。

所有可调参数都在这里读一次，业务代码只 `from app.config import settings`，
不要在各处散落 os.getenv，否则容器里排查配置会非常痛苦。
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


def _b(name: str, default: str = "false") -> bool:
    return os.getenv(name, default).strip().lower() in ("1", "true", "yes", "on")


def _i(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "").strip() or default)
    except ValueError:
        return default


def _f(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "").strip() or default)
    except ValueError:
        return default


@dataclass
class Settings:
    # ---- LLM ----
    llm_api_key: str = os.getenv("LLM_API_KEY", "")
    llm_base_url: str = os.getenv(
        "LLM_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1"
    )
    llm_model: str = os.getenv("LLM_MODEL", "qwen-plus")
    llm_json_mode: bool = _b("LLM_JSON_MODE", "true")
    llm_temperature: float = _f("LLM_TEMPERATURE", 0.2)
    llm_timeout: int = _i("LLM_TIMEOUT", 90)

    # ---- 预测 ----
    horizon_days: int = _i("HORIZON_DAYS", 5)

    # ---- 数据源 ----
    # auto: 探测东财连通性，境外网络自动降级到腾讯（详见 factors/source.py）
    # akshare / tencent: 强制指定
    data_source: str = os.getenv("DATA_SOURCE", "auto").strip().lower()

    # ---- 缓存 TTL ----
    ttl_kline: int = _i("CACHE_TTL_KLINE", 21600)
    ttl_spot: int = _i("CACHE_TTL_SPOT", 300)
    ttl_flow: int = _i("CACHE_TTL_FLOW", 1800)
    ttl_financial: int = _i("CACHE_TTL_FINANCIAL", 86400)
    ttl_notice: int = _i("CACHE_TTL_NOTICE", 3600)
    ttl_news: int = _i("CACHE_TTL_NEWS", 900)
    ttl_industry: int = _i("CACHE_TTL_INDUSTRY", 86400)
    ttl_market: int = _i("CACHE_TTL_MARKET", 1800)

    # ---- 存储 ----
    db_path: str = os.getenv("DB_PATH", "/data/app.db")

    # ---- 调度 ----
    evaluate_hour: int = _i("EVALUATE_HOUR", 15)
    evaluate_minute: int = _i("EVALUATE_MINUTE", 45)
    timezone: str = os.getenv("TZ", "Asia/Shanghai")

    log_level: str = os.getenv("LOG_LEVEL", "INFO")

    warnings: list[str] = field(default_factory=list)

    @property
    def llm_ready(self) -> bool:
        return bool(self.llm_api_key) and not self.llm_api_key.startswith("sk-xxx")


settings = Settings()


def resolve_db_path() -> Path:
    """把 DB_PATH 落到一个真正可写的目录。

    容器里是 /data/app.db（compose 挂载 ./data）。
    本机直接 `uvicorn app.main:app` 时 /data 往往不可写，自动退到 ./data/app.db，
    免得开发者第一次跑就撞权限墙。
    """
    p = Path(settings.db_path).expanduser()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        probe = p.parent / ".write_probe"
        probe.write_text("ok")
        probe.unlink(missing_ok=True)
        return p
    except OSError:
        fallback = Path.cwd() / "data" / "app.db"
        fallback.parent.mkdir(parents=True, exist_ok=True)
        settings.warnings.append(
            f"DB_PATH={p} 不可写，已回退到 {fallback}"
        )
        return fallback


def setup_logging() -> None:
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    )
    # akshare / urllib3 在 DEBUG 下会刷屏
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("apscheduler").setLevel(logging.WARNING)
