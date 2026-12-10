"""E 类因子：新闻舆情（东财个股新闻）。

纪律：
- **只给标题 + 时间 + 来源**，不给正文 —— 控 token、避版权（坑 #8）。
- 情感判断交给 LLM 直接读标题，不额外挂一个情感模型。
- **时间过滤**：晚于 as_of 的新闻一律丢弃（坑 #2 未来函数）。
  实时抓取时理论上不会出现，但接口偶尔返回带未来时间戳的置顶/预告内容。
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

import pandas as pd

from app.config import settings
from app.factors import source
from app.factors.base import cached, error_payload, find_col, jsonable

log = logging.getLogger("factors.news")


def get_news(code: str, limit: int = 15, window_days: int = 7) -> dict:
    if source.is_tencent():
        # 腾讯 proxy.finance 的 secNewsGet 接口已下线（undefined method），无替代源
        return source.gap_error("news", "news")
    return _em_news(code, limit, window_days)


@cached(ttl=settings.ttl_news, src="ak.stock_news_em")
def _em_news(code: str, limit: int, window_days: int) -> dict:
    """近 window_days 天个股新闻，按时间倒序取 limit 条。"""
    import akshare as ak

    df = ak.stock_news_em(symbol=code)
    if df is None or df.empty:
        return error_payload("news", f"{code} 近期无新闻记录")

    c_title = find_col(df, "新闻标题", "标题")
    c_time = find_col(df, "发布时间", "时间")
    c_src = find_col(df, "文章来源", "来源")
    c_url = find_col(df, "新闻链接", "链接")
    if not c_title or not c_time:
        return error_payload("news", f"新闻列名异常: {list(df.columns)}")

    now = datetime.now()
    cutoff = now - timedelta(days=window_days)
    day_ago = now - timedelta(hours=24)

    df = df.copy()
    df["_ts"] = pd.to_datetime(df[c_time], errors="coerce")
    df = df.dropna(subset=["_ts"])
    # 未来函数过滤
    df = df[df["_ts"] <= now]
    df = df.sort_values("_ts", ascending=False)

    recent = df[df["_ts"] >= cutoff]

    items = [
        {
            "title": str(row[c_title])[:120],
            "time": row["_ts"].strftime("%Y-%m-%d %H:%M"),
            "source": str(row[c_src])[:30] if c_src else None,
            "url": str(row[c_url])[:200] if c_url else None,
            "within_24h": bool(row["_ts"] >= day_ago),
        }
        for _, row in recent.head(limit).iterrows()
    ]

    return jsonable(
        {
            "as_of": now.strftime("%Y-%m-%d %H:%M"),
            "window_days": window_days,
            "count_in_window": int(len(recent)),
            "count_24h": int((recent["_ts"] >= day_ago).sum()),
            "items": items,
            "note": "仅标题，未含正文；情感倾向由模型自行判读，条数多≠利好",
        }
    )
