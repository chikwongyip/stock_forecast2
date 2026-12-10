"""B 类因子：资金面（个股主力/超大单净流入，东财口径）。

坑 #3：北向资金个股持股明细自 2024-08 起已停止披露，本模块**不接**北向，
不要因为网上老教程还在写就把它加进来 —— 那只会得到一堆 NaN。
"""

from __future__ import annotations

import logging

import pandas as pd

from app.config import settings
from app.factors import source
from app.factors.base import cached, error_payload, find_col, jsonable, r, yi

log = logging.getLogger("factors.flow")


def get_fund_flow(code: str, market: str) -> dict:
    if source.is_tencent():
        # 腾讯的 ff_ 资金流接口已下线（返回 v_pv_none_match），无替代源
        return source.gap_error("fund_flow", "fund_flow")
    return _em_fund_flow(code, market)


@cached(ttl=settings.ttl_flow, src="ak.stock_individual_fund_flow")
def _em_fund_flow(code: str, market: str) -> dict:
    """东财个股资金流。market 必须是 sh/sz/bj，AKShare 这个接口靠它拼 URL。"""
    import akshare as ak

    df = ak.stock_individual_fund_flow(stock=code, market=market)
    if df is None or df.empty:
        return error_payload("fund_flow", "东财资金流返回空表")

    date_c = find_col(df, "日期", "date")
    main_c = find_col(df, "主力净流入-净额", "主力净流入净额", "主力净额")
    main_p = find_col(df, "主力净流入-净占比", "主力净流入净占比", "主力净占比")
    big_c = find_col(df, "超大单净流入-净额", "超大单净额")
    large_c = find_col(df, "大单净流入-净额", "大单净额")
    mid_c = find_col(df, "中单净流入-净额", "中单净额")
    small_c = find_col(df, "小单净流入-净额", "小单净额")

    if not date_c or not main_c:
        return error_payload("fund_flow", f"资金流列名异常，实际列: {list(df.columns)}")

    df = df.copy()
    df[date_c] = pd.to_datetime(df[date_c]).dt.strftime("%Y-%m-%d")
    df = df.sort_values(date_c).reset_index(drop=True)
    for c in (main_c, main_p, big_c, large_c, mid_c, small_c):
        if c:
            df[c] = pd.to_numeric(df[c], errors="coerce")

    def win_sum(col: str | None, n: int) -> float | None:
        if not col:
            return None
        s = df[col].tail(n)
        return yi(float(s.sum())) if s.notna().any() else None

    def win_avg(col: str | None, n: int) -> float | None:
        if not col:
            return None
        s = df[col].tail(n)
        return r(float(s.mean()), 2) if s.notna().any() else None

    last = df.iloc[-1]
    inflow_days = int((df[main_c].tail(5) > 0).sum()) if main_c else None

    trend = [
        {
            "date": str(row[date_c]),
            "main_net_yi": yi(row[main_c]),
            "main_pct": r(row[main_p], 2) if main_p else None,
        }
        for _, row in df.tail(5).iterrows()
    ]

    return jsonable(
        {
            "as_of": str(last[date_c]),
            "unit": "亿元",
            "main_net_1d_yi": yi(last[main_c]),
            "main_net_5d_yi": win_sum(main_c, 5),
            "main_net_10d_yi": win_sum(main_c, 10),
            "main_pct_1d": r(last[main_p], 2) if main_p else None,
            "main_pct_5d_avg": win_avg(main_p, 5),
            "main_inflow_days_of_last5": inflow_days,
            "super_large_1d_yi": yi(last[big_c]) if big_c else None,
            "large_1d_yi": yi(last[large_c]) if large_c else None,
            "medium_1d_yi": yi(last[mid_c]) if mid_c else None,
            "small_1d_yi": yi(last[small_c]) if small_c else None,
            "trend_5d": trend,
            "note": "东财口径主力=超大单+大单；噪音较大，单日数据参考价值有限，看 5 日累计更稳",
        }
    )
