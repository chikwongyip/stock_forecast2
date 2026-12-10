"""D 类因子：公司事件（公告）+ 交易状态硬门槛。

方案里明确：公告比新闻更权威，业绩预告/快报本身就藏在公告流里。
交易状态（停牌/ST/涨跌停/次新）是**风控硬门槛** —— 命中时 LLM 必须降为"震荡 + 低置信"。
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

import pandas as pd

from app.config import settings
from app.factors import source
from app.factors.base import cached, error_payload, find_col, jsonable
from app.normalize import Symbol, limit_pct

log = logging.getLogger("factors.event")


def get_notices(code: str, days: int = 30, limit: int = 25) -> dict:
    if source.is_tencent():
        return source.gap_error("events", "events")
    return _em_notices(code, days, limit)


@cached(ttl=settings.ttl_notice, src="ak.stock_notice_report")
def _em_notices(code: str, days: int, limit: int) -> dict:
    """近 days 天公告：标题 + 类型 + 日期。"""
    import akshare as ak

    df = ak.stock_notice_report(symbol=code)
    if df is None or df.empty:
        return error_payload("events", f"{code} 近期无公告记录")

    c_title = find_col(df, "公告标题", "标题")
    c_type = find_col(df, "公告类型", "类型")
    c_date = find_col(df, "公告日期", "日期")
    c_url = find_col(df, "网址", "链接")
    if not c_title or not c_date:
        return error_payload("events", f"公告列名异常: {list(df.columns)}")

    now = datetime.now()
    cutoff = now - timedelta(days=days)

    df = df.copy()
    df["_d"] = pd.to_datetime(df[c_date], errors="coerce")
    df = df.dropna(subset=["_d"])
    df = df[(df["_d"] >= cutoff) & (df["_d"] <= now)]  # 未来函数过滤
    df = df.sort_values("_d", ascending=False)

    items = [
        {
            "date": row["_d"].strftime("%Y-%m-%d"),
            "type": str(row[c_type]) if c_type else None,
            "title": str(row[c_title])[:120],
            "url": str(row[c_url])[:200] if c_url else None,
        }
        for _, row in df.head(limit).iterrows()
    ]

    type_counts: dict[str, int] = {}
    for it in items:
        if it["type"]:
            type_counts[it["type"]] = type_counts.get(it["type"], 0) + 1

    # 关键词粗筛：让 LLM 一眼看到有没有业绩预告/减持/立案这类硬事件
    hot_kw = ("业绩预告", "业绩快报", "年度报告", "季度报告", "半年度报告", "减持", "增持",
              "回购", "立案", "处罚", "警示", "停牌", "复牌", "退市", "中标", "重组",
              "并购", "定增", "可转债", "股权激励", "分红", "股份变动")
    hot = [it for it in items if any(k in (it["title"] or "") for k in hot_kw)]

    return jsonable(
        {
            "as_of": now.strftime("%Y-%m-%d"),
            "window_days": days,
            "count": len(items),
            "type_counts": type_counts,
            "highlight": [{"date": h["date"], "type": h["type"], "title": h["title"]}
                          for h in hot[:8]],
            "items": items,
        }
    )


def trading_status(
    sym: Symbol,
    *,
    name: str | None,
    spot: dict | None,
    tech: dict | None,
    listing_date: str | None = None,
    market_as_of: str | None = None,
) -> dict:
    """合成交易状态与风控警告。纯计算，不联网。

    停牌判定用两条独立证据：
      1) 快照最新价缺失（盘中东财对停牌股不返回价格）
      2) 个股 K 线最后交易日 **早于大盘指数的最后交易日**

    第 2 条必须拿指数当基准，不能用"距今 N 个自然日"：
    春节/国庆长假能让全市场 K 线滞后 8~9 天，固定阈值会把所有股票误判成停牌。
    指数和个股同时滞后 = 放假；只有个股滞后 = 真停牌。
    """
    warnings: list[str] = []
    name = name or ""
    is_st = ("ST" in name.upper()) or ("退" in name)
    is_delisting_risk = "退" in name

    spot_ok = isinstance(spot, dict) and "__error__" not in spot
    tech_ok = isinstance(tech, dict) and "__error__" not in tech

    price = spot.get("price") if spot_ok else None
    suspended = spot_ok and price is None

    as_of = tech.get("as_of") if tech_ok else None
    stale_days = None
    lag_vs_market = None
    if as_of:
        try:
            stale_days = (datetime.now().date() - datetime.strptime(as_of, "%Y-%m-%d").date()).days
        except ValueError:
            stale_days = None
        if market_as_of:
            try:
                lag_vs_market = (
                    datetime.strptime(str(market_as_of), "%Y-%m-%d").date()
                    - datetime.strptime(as_of, "%Y-%m-%d").date()
                ).days
                if lag_vs_market >= 1:
                    suspended = True
            except ValueError:
                lag_vs_market = None
        elif stale_days is not None and stale_days > 20:
            # 没有指数基准可对照时的兜底：阈值放到 20 天，避开所有法定长假
            suspended = True

    new_listing = False
    if listing_date:
        try:
            ld = datetime.strptime(str(listing_date)[:10], "%Y-%m-%d").date()
            new_listing = (datetime.now().date() - ld).days <= 90
        except ValueError:
            pass

    # 涨跌停判定。腾讯源直接给当日涨跌停价，用价格比对最准（ST/新股/异常时段都对）；
    # 东财源不给，只能按板块幅度反推（次新股无涨跌幅限制，跳过）。
    pct = spot.get("pct_chg") if spot_ok else (tech.get("ret_1d_pct") if tech_ok else None)
    lim = limit_pct(sym, is_st=is_st, is_new_listing=new_listing)
    lim_pct = lim * 100
    limit_up = limit_down = False
    lu_price = spot.get("limit_up_price") if spot_ok else None
    ld_price = spot.get("limit_down_price") if spot_ok else None

    if lu_price and ld_price and price is not None:
        limit_up = price >= lu_price - 1e-6
        limit_down = price <= ld_price + 1e-6
    elif pct is not None and not new_listing:
        limit_up = pct >= lim_pct - 0.15
        limit_down = pct <= -lim_pct + 0.15

    if suspended:
        if lag_vs_market is not None and lag_vs_market >= 1:
            warnings.append(
                f"个股 K 线停在 {as_of}，比大盘最后交易日 {market_as_of} 落后 {lag_vs_market} 天，"
                f"疑似停牌；期间无法交易，任何方向判断都不成立"
            )
        elif spot_ok and price is None:
            warnings.append("实时快照无成交价，疑似停牌或数据源断更，任何方向判断都不成立")
        else:
            warnings.append(
                f"K 线已 {stale_days} 天未更新且无大盘基准可对照，疑似长期停牌或数据源异常"
            )
    if is_delisting_risk:
        warnings.append("名称含『退』，存在退市风险")
    elif is_st:
        warnings.append("ST/*ST 标的，涨跌停幅度 5%，流动性与退市风险显著高于普通股")
    if new_listing:
        warnings.append("上市不足 90 日的次新股，无足够历史，技术指标不具参考价值")
    if limit_up:
        warnings.append(f"今日疑似涨停（涨幅 {pct}%，涨停板 {lim_pct:.0f}%），次日大概率高开但封板强度未知")
    if limit_down:
        warnings.append(f"今日疑似跌停（跌幅 {pct}%），流动性可能枯竭")

    return jsonable(
        {
            "name": name or None,
            "is_st": bool(is_st),
            "is_delisting_risk": bool(is_delisting_risk),
            "is_suspended": bool(suspended),
            "is_new_listing": bool(new_listing),
            "limit_up_today": bool(limit_up),
            "limit_down_today": bool(limit_down),
            "limit_pct": lim,
            "limit_up_price": lu_price,
            "limit_down_price": ld_price,
            "kline_as_of": as_of,
            "kline_stale_days": stale_days,
            "market_as_of": market_as_of,
            "lag_vs_market_days": lag_vs_market,
            "tradable": not (suspended or new_listing or is_delisting_risk),
            "warnings": warnings,
        }
    )
