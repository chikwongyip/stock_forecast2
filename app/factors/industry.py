"""F 类因子：公司身份 + 行业/板块。

行业是「个股 ↔ 大环境」之间唯一的桥梁：
剥离板块效应后的超额收益，比原始涨跌幅信息量大得多
（一只股票跌 3% 但行业跌 5%，其实是强势，不是弱势）。
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

import pandas as pd

from app.config import settings
from app.factors import source, tencent
from app.factors.base import cached, error_payload, find_col, jsonable, r, yi

log = logging.getLogger("factors.industry")


def get_info(code: str) -> dict:
    return _tx_info(code) if source.is_tencent() else _em_info(code)


def _tx_info(code: str) -> dict:
    """腾讯源：能拿到简称和市值，但**没有行业分类和上市日期**。

    行业缺失会连带废掉 F 类全部因子（板块行情、个股超额收益），
    这是腾讯源相对东财源最大的信息损失，必须在 meta.unavailable 里对 LLM 讲清楚。
    """
    q = tencent.get_stock_quote(code)
    return jsonable(
        {
            "code": code,
            "name": q.get("name"),
            "industry": None,
            "total_mv_yi": q.get("total_mv_yi"),
            "float_mv_yi": q.get("float_mv_yi"),
            "total_share_yi": None,
            "float_share_yi": None,
            "listing_date": None,
            "note": source.TENCENT_GAPS["industry_perf"],
        }
    )


@cached(ttl=settings.ttl_industry, src="ak.stock_individual_info_em")
def _em_info(code: str) -> dict:
    """东财：股票简称 / 所属行业 / 总市值 / 流通市值 / 上市时间。"""
    import akshare as ak

    df = ak.stock_individual_info_em(symbol=code)
    if df is None or df.empty:
        return error_payload("identity", f"{code} 无个股信息")

    d = dict(zip(df["item"].astype(str), df["value"]))

    def mv(*keys):
        for k in keys:
            if k in d:
                v = pd.to_numeric(pd.Series([d[k]]), errors="coerce").iloc[0]
                return None if pd.isna(v) else yi(float(v), 2)
        return None

    listing = d.get("上市时间")
    listing_iso = None
    if listing is not None:
        s = str(listing).strip()
        if len(s) == 8 and s.isdigit():
            listing_iso = f"{s[:4]}-{s[4:6]}-{s[6:]}"
        else:
            listing_iso = s

    return jsonable(
        {
            "code": str(d.get("股票代码", code)),
            "name": d.get("股票简称"),
            "industry": d.get("行业"),
            "total_mv_yi": mv("总市值"),
            "float_mv_yi": mv("流通市值"),
            "total_share_yi": mv("总股本"),
            "float_share_yi": mv("流通股"),
            "listing_date": listing_iso,
        }
    )


@cached(ttl=settings.ttl_market, src="ak.stock_board_industry_name_em")
def _board_table() -> list[dict]:
    """东财行业板块实时表（全量，一次抓完缓存）。"""
    import akshare as ak

    df = ak.stock_board_industry_name_em()
    if df is None or df.empty:
        raise RuntimeError("行业板块表返回空")

    c_name = find_col(df, "板块名称", "名称")
    if not c_name:
        raise RuntimeError(f"行业板块列名异常: {list(df.columns)}")

    # 列名解析放在循环外：find_col 是 O(列数) 扫描，别在 86 个板块里重复做
    c_pct = find_col(df, "涨跌幅")
    c_amt = find_col(df, "总成交额", "成交额")
    c_leader = find_col(df, "领涨股票")
    c_leader_pct = find_col(df, "领涨股票-涨跌幅")
    c_up = find_col(df, "上涨家数")
    c_down = find_col(df, "下跌家数")

    out = []
    for _, row in df.iterrows():
        out.append(
            jsonable(
                {
                    "name": str(row[c_name]),
                    "pct_chg": r(row[c_pct], 2) if c_pct else None,
                    "turnover_yi": yi(row[c_amt], 2) if c_amt else None,
                    "leader": str(row[c_leader]) if c_leader else None,
                    "leader_pct": r(row[c_leader_pct], 2) if c_leader_pct else None,
                    "up_count": int(row[c_up]) if c_up and pd.notna(row[c_up]) else None,
                    "down_count": int(row[c_down]) if c_down and pd.notna(row[c_down]) else None,
                }
            )
        )
    return out


def _match_board(industry: str | None) -> dict | None:
    """把个股的"行业"名对上东财板块名。精确 > 包含 > 被包含。"""
    if not industry:
        return None
    boards = _board_table()
    ind = str(industry).strip()
    for b in boards:
        if b["name"] == ind:
            return b
    for b in boards:
        if ind in b["name"] or b["name"] in ind:
            return b
    return None


@cached(ttl=settings.ttl_market, src="ak.stock_board_industry_hist_em")
def _board_hist(board_name: str, days: int = 40) -> list[dict]:
    import akshare as ak

    end = datetime.now().strftime("%Y%m%d")
    start = (datetime.now() - timedelta(days=days * 2 + 30)).strftime("%Y%m%d")
    df = ak.stock_board_industry_hist_em(
        symbol=board_name, start_date=start, end_date=end, period="日k", adjust=""
    )
    if df is None or df.empty:
        return []
    df = df.rename(columns={k: v for k, v in {"日期": "date", "收盘": "close"}.items()
                            if k in df.columns})
    if "date" not in df.columns or "close" not in df.columns:
        return []
    df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
    df["close"] = pd.to_numeric(df["close"], errors="coerce")
    return jsonable(df.sort_values("date").tail(days)[["date", "close"]].to_dict("records"))


def get_industry_perf(industry: str | None) -> dict:
    """行业板块 1/5/20 日表现。"""
    if source.is_tencent():
        return source.gap_error("industry_perf", "industry_perf")
    if not industry:
        return error_payload("industry_perf", "个股行业信息缺失，无法取板块行情")

    try:
        board = _match_board(industry)
    except Exception as e:  # noqa: BLE001
        return error_payload("industry_perf", f"板块表抓取失败 {type(e).__name__}: {e}")

    if board is None:
        return error_payload("industry_perf", f"未在东财行业板块中匹配到「{industry}」")

    out = {
        "industry": industry,
        "board_name": board["name"],
        "board_pct_1d": board.get("pct_chg"),
        "board_turnover_yi": board.get("turnover_yi"),
        "board_leader": board.get("leader"),
        "board_leader_pct": board.get("leader_pct"),
        "board_up_count": board.get("up_count"),
        "board_down_count": board.get("down_count"),
        "board_pct_5d": None,
        "board_pct_20d": None,
    }

    try:
        hist = _board_hist(board["name"])
        if len(hist) > 20:
            c = [float(h["close"]) for h in hist]
            out["as_of"] = hist[-1]["date"]
            out["board_pct_5d"] = r((c[-1] / c[-6] - 1) * 100, 2) if len(c) > 5 else None
            out["board_pct_20d"] = r((c[-1] / c[-21] - 1) * 100, 2) if len(c) > 20 else None
    except Exception as e:  # noqa: BLE001
        # 板块历史挂了不影响当日涨跌幅，降级而非整体失败
        log.warning("板块历史行情失败(%s): %s", board["name"], e)
        out["hist_error"] = f"{type(e).__name__}: {e}"

    return jsonable(out)


def relative_strength(tech: dict, industry_perf: dict, market: dict) -> dict:
    """个股相对行业/大盘的超额收益。纯计算。

    这是最有信息量的派生因子之一：
    A 股个股日收益里很大一部分是板块 beta，剥掉之后剩下的才是 alpha 信号。
    """
    def get(d, *path):
        cur = d
        for p in path:
            if not isinstance(cur, dict):
                return None
            cur = cur.get(p)
        return cur

    def excess(stock_ret, bench_ret):
        if stock_ret is None or bench_ret is None:
            return None
        return r(stock_ret - bench_ret, 2)

    out = {}
    for tag, n in (("1d", 1), ("5d", 5), ("20d", 20)):
        sr = get(tech, f"ret_{n}d_pct")
        out[f"stock_ret_{tag}_pct"] = sr
        out[f"excess_vs_industry_{tag}_pct"] = excess(sr, get(industry_perf, f"board_pct_{n}d"))
        out[f"excess_vs_hs300_{tag}_pct"] = excess(sr, get(market, "hs300", f"ret_{n}d_pct"))
    out["note"] = "excess_* 为个股收益减去基准收益；正值=跑赢，负值=跑输"
    return jsonable(out)
