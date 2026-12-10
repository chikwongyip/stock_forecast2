"""G + H 类因子：大盘/宏观环境 + 交易时段状态。

这一层决定"大环境"。A 股个股短期收益里，市场 beta 的占比经常超过行业 beta，
不给大盘因子，LLM 会把"今天全市场都在跌"误读成"这家公司出了问题"。
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pandas as pd

from app.config import settings
from app.factors import source, tencent
from app.factors.base import cached, error_payload, find_col, jsonable, r

log = logging.getLogger("factors.market")

# 指数代码 -> 输出键名。沪深300=大盘蓝筹，上证=全场情绪，深证成指/创业板=成长风格
_INDICES = {
    "hs300": ("000300", "沪深300"),
    "sse": ("000001", "上证指数"),
    "szse": ("399001", "深证成指"),
    "chinext": ("399006", "创业板指"),
}


@cached(ttl=settings.ttl_market, src="ak.index_zh_a_hist")
def _index_hist(symbol: str, days: int = 40) -> list[dict]:
    import akshare as ak

    end = datetime.now().strftime("%Y%m%d")
    start = (datetime.now() - timedelta(days=days * 2 + 40)).strftime("%Y%m%d")
    df = ak.index_zh_a_hist(symbol=symbol, period="daily", start_date=start, end_date=end)
    if df is None or df.empty:
        return []
    df = df.rename(columns={k: v for k, v in
                            {"日期": "date", "收盘": "close", "成交额": "amount"}.items()
                            if k in df.columns})
    if "date" not in df.columns or "close" not in df.columns:
        return []
    df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
    df["close"] = pd.to_numeric(df["close"], errors="coerce")
    keep = ["date", "close"] + (["amount"] if "amount" in df.columns else [])
    return jsonable(df.sort_values("date").tail(days)[keep].to_dict("records"))


def _ret(closes: list[float], n: int) -> float | None:
    if len(closes) <= n or not closes[-1 - n]:
        return None
    return r((closes[-1] / closes[-1 - n] - 1) * 100, 2)


def index_factors() -> dict:
    """四大指数 1/5/20 日涨跌。

    不加 @cached：底层已经缓存了，而这一层如果整体缓存，
    一次网络抖动产生的 __error__ 会被钉住 30 分钟（cached 只跳过顶层错误）。
    """
    return _tx_index_factors() if source.is_tencent() else _em_index_factors()


def _tx_index_kline(sym: str) -> list[float]:
    try:
        return [float(k["close"]) for k in tencent.get_kline(sym, count=40, adjust="")]
    except Exception as e:  # noqa: BLE001
        log.warning("腾讯指数K线 %s 失败: %s", sym, e)
        return []


def _tx_index_factors() -> dict:
    """腾讯：1 次批量行情 + 4 条指数 K 线（并发）。

    指数 K 线必须并发：单条约 2.4 秒，串行 4 条就是 10 秒，首屏不可接受。
    """
    try:
        quotes = tencent.get_index_quotes()
    except Exception as e:  # noqa: BLE001
        return {k: error_payload(f"index.{k}", f"{type(e).__name__}: {e}")
                for k in tencent.TX_INDICES}

    names = {"hs300": "沪深300", "sse": "上证指数", "szse": "深证成指", "chinext": "创业板指"}
    with ThreadPoolExecutor(max_workers=4, thread_name_prefix="txidx") as ex:
        futs = {k: ex.submit(_tx_index_kline, sym) for k, sym in tencent.TX_INDICES.items()}
        klines = {k: f.result() for k, f in futs.items()}

    out: dict = {}
    for key, sym in tencent.TX_INDICES.items():
        q = quotes.get(key) or {}
        c = klines.get(key) or []
        if len(c) >= 21:
            rets = {"ret_1d_pct": _ret(c, 1), "ret_5d_pct": _ret(c, 5), "ret_20d_pct": _ret(c, 20)}
        elif q:
            # K 线不足时至少给出当日涨跌，别让整条指数变成 __error__
            rets = {"ret_1d_pct": q.get("pct_chg"), "ret_5d_pct": None, "ret_20d_pct": None}
        else:
            out[key] = error_payload(f"index.{key}", f"{names.get(key, key)} 行情与K线均无数据")
            continue
        out[key] = jsonable(
            {
                "name": q.get("name") or names.get(key),
                "as_of": str(q.get("quote_time") or "")[:10] or None,
                "close": q.get("price") if q else r(c[-1], 2),
                **rets,
            }
        )
    return out


def _em_index_factors() -> dict:
    out: dict = {}
    for key, (symbol, cname) in _INDICES.items():
        try:
            hist = _index_hist(symbol)
        except Exception as e:  # noqa: BLE001
            out[key] = error_payload(f"index.{key}", f"{cname} {type(e).__name__}: {e}")
            continue
        if len(hist) < 21:
            out[key] = error_payload(f"index.{key}", f"{cname} 历史不足({len(hist)}根)")
            continue
        c = [float(h["close"]) for h in hist]
        out[key] = jsonable(
            {
                "name": cname,
                "as_of": hist[-1]["date"],
                "close": r(c[-1], 2),
                "ret_1d_pct": _ret(c, 1),
                "ret_5d_pct": _ret(c, 5),
                "ret_20d_pct": _ret(c, 20),
            }
        )
    return out


@cached(ttl=settings.ttl_market, src="ak.index_us_stock_sina")
def _us_index(sym: str) -> dict:
    """单个美股指数。失败直接抛，避免把 None 缓存住。"""
    import akshare as ak

    df = ak.index_us_stock_sina(symbol=sym)
    if df is None or df.empty:
        raise RuntimeError("返回空表")
    cc = find_col(df, "close", "收盘")
    dc = find_col(df, "date", "日期")
    if not cc:
        raise RuntimeError(f"列名异常: {list(df.columns)}")

    df = df.copy()
    df[cc] = pd.to_numeric(df[cc], errors="coerce")
    df = df.dropna(subset=[cc])
    if dc:
        df[dc] = pd.to_datetime(df[dc]).dt.strftime("%Y-%m-%d")
        df = df.sort_values(dc)
    c = df[cc].astype(float).tolist()
    if not c:
        raise RuntimeError("无有效收盘价")

    return jsonable(
        {
            "as_of": str(df[dc].iloc[-1]) if dc else None,
            "close": r(c[-1], 2),
            "ret_1d_pct": _ret(c, 1),
            "ret_5d_pct": _ret(c, 5),
        }
    )


def us_overnight() -> dict:
    """隔夜美股。A 股开盘情绪的主要外生变量。单指数失败降级为 None。"""
    if source.is_tencent():
        try:
            q = tencent.get_us_quotes()
        except Exception as e:  # noqa: BLE001
            log.warning("腾讯美股指数失败: %s", e)
            return {"sp500": None, "nasdaq": None}
        rename = {"sp500": "标普500", "nasdaq": "纳斯达克", "dow": "道琼斯"}
        for k, v in q.items():
            if isinstance(v, dict):
                v["name"] = rename.get(k, v.get("name"))
        return q

    out: dict = {}
    for key, sym, cname in (("sp500", ".INX", "标普500"), ("nasdaq", ".IXIC", "纳斯达克")):
        try:
            d = _us_index(sym)
            d["name"] = cname
            out[key] = d
        except Exception as e:  # noqa: BLE001
            log.warning("美股 %s 抓取失败: %s", cname, e)
            out[key] = None
    return out


@cached(ttl=settings.ttl_market, src="ak.stock_market_activity_legu")
def breadth() -> dict:
    """市场宽度：涨跌家数 / 涨停跌停数 —— 最直白的风险偏好指标。

    失败一律抛异常（不返回 __error__），否则错误结果会被缓存 30 分钟。
    """
    import akshare as ak

    df = ak.stock_market_activity_legu()
    if df is None or df.empty:
        raise RuntimeError("涨跌家数接口返回空")

    ic, vc = find_col(df, "item", "项目"), find_col(df, "value", "数值")
    if not ic or not vc:
        raise RuntimeError(f"宽度表列名异常: {list(df.columns)}")

    raw = {str(k): v for k, v in zip(df[ic], df[vc])}
    norm = jsonable({k: (int(v) if str(v).lstrip("-").isdigit() else r(v, 2))
                     for k, v in raw.items()})

    up = norm.get("上涨")
    down = norm.get("下跌")
    limit_up = norm.get("涨停") or norm.get("真实涨停")
    limit_down = norm.get("跌停") or norm.get("真实跌停")

    out = {
        "raw": norm,
        "up_count": up,
        "down_count": down,
        "limit_up_count": limit_up,
        "limit_down_count": limit_down,
        "up_down_ratio": r(up / down, 2) if up is not None and down not in (None, 0) else None,
        "sentiment": None,
    }
    if out["up_down_ratio"] is not None:
        ratio = out["up_down_ratio"]
        out["sentiment"] = (
            "极度亢奋" if ratio >= 3 else
            "偏暖" if ratio >= 1.5 else
            "中性" if ratio >= 0.67 else
            "偏冷" if ratio >= 0.33 else
            "极度恐慌"
        )
    return jsonable(out)


def market_turnover() -> dict:
    """沪深两市总成交额。

    akshare 源：用全市场快照求和。
    tencent 源：上证综指(sh000001) + 深证综指(sz399106) 的成交额相加。
      注意必须是**综指**不是成指 —— 深证成指只覆盖 500 只成分股，会严重低估深市。
      上证综指覆盖全部沪市股票，深证综指覆盖全部深市股票，相加即两市真实成交额。
    """
    if source.is_tencent():
        try:
            q = tencent.get_index_quotes()
        except Exception as e:  # noqa: BLE001
            return error_payload("turnover", f"{type(e).__name__}: {e}")
        sh = (q.get("_sh_comp") or {}).get("amount_yi")
        sz = (q.get("_sz_comp") or {}).get("amount_yi")
        if sh is None or sz is None:
            return error_payload("turnover", f"综指成交额缺失 sh={sh} sz={sz}")
        total_yi = r(sh + sz, 1)
        return jsonable(
            {
                "total_amount_yi": total_yi,
                "sh_amount_yi": sh,
                "sz_amount_yi": sz,
                "level": _turnover_level(total_yi),
                "note": "上证综指+深证综指成交额合计，单位亿元；阈值仅为经验分档",
            }
        )

    try:
        from app.factors.fundamental import _spot_map

        m = _spot_map()
    except Exception as e:  # noqa: BLE001
        return error_payload("turnover", f"无法计算两市成交额: {type(e).__name__}: {e}")

    total = sum(float(v["amount"]) for v in m.values()
                if isinstance(v.get("amount"), (int, float)))
    if total <= 0:
        return error_payload("turnover", "快照成交额合计为 0，数据源可能异常")

    total_yi = r(total / 1e8, 1)
    return jsonable(
        {
            "total_amount_yi": total_yi,
            "stocks_counted": len(m),
            "level": _turnover_level(total_yi),
            "note": "沪深两市全部 A 股成交额合计，单位亿元；阈值仅为经验分档",
        }
    )


def _turnover_level(total_yi: float | None) -> str:
    """两市成交额分档。阈值是经验值，仅供 LLM 定性参考，不是交易信号。"""
    if total_yi is None:
        return "未知"
    return (
        "极度放量" if total_yi >= 20000 else
        "活跃" if total_yi >= 12000 else
        "正常" if total_yi >= 8000 else
        "清淡" if total_yi >= 5000 else
        "极度萎缩"
    )


@cached(ttl=7 * 86400, src="ak.tool_trade_date_hist_sina")
def _trade_dates() -> list[str]:
    import akshare as ak

    df = ak.tool_trade_date_hist_sina()
    c = find_col(df, "trade_date", "日期")
    if not c:
        return []
    return [pd.Timestamp(x).strftime("%Y-%m-%d") for x in df[c]]


def session_status(now: datetime | None = None) -> dict:
    """当前交易时段。LLM 需要知道"现在"是盘前还是盘后 ——
    盘前给的因子是昨日收盘口径，盘中是实时口径，两者的置信度完全不同。
    """
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(settings.timezone)
    except Exception:  # pragma: no cover - tzdata 缺失时退回固定偏移
        tz = timezone(timedelta(hours=8))

    now = now or datetime.now(tz)
    today = now.strftime("%Y-%m-%d")
    weekday = now.weekday()  # 0=周一
    is_weekend = weekday >= 5

    is_trade_day = None
    market_stat = None
    sh_open = None
    if not is_weekend:
        if source.is_tencent():
            # 腾讯源下 akshare 的交易日历不可达，改用 marketStat（交易所权威口径）
            market_stat = _market_stat_safe()
            sh_state = (market_stat or {}).get("SH") or [None]
            if sh_state[0] in ("open", "close"):
                is_trade_day = True
                sh_open = sh_state[0] == "open"
            elif sh_state[0]:
                is_trade_day = False
        if is_trade_day is None:
            try:
                dates = _trade_dates()
                if dates:
                    is_trade_day = today in dates
            except Exception as e:  # noqa: BLE001
                log.warning("交易日历获取失败，按工作日近似: %s", e)

    if is_weekend:
        phase, desc = "休市", "周末休市"
    elif is_trade_day is False:
        phase, desc = "休市", "法定节假日休市"
    else:
        hm = now.hour * 60 + now.minute
        if hm < 9 * 60 + 15:
            phase, desc = "盘前", "尚未开始集合竞价"
        elif hm < 9 * 60 + 25:
            phase, desc = "集合竞价", "9:15-9:25 开盘集合竞价"
        elif hm < 9 * 60 + 30:
            phase, desc = "盘前", "竞价已结束，等待开盘"
        elif hm < 11 * 60 + 30:
            phase, desc = "盘中", "上午连续竞价"
        elif hm < 13 * 60:
            phase, desc = "午间休市", "11:30-13:00"
        elif hm < 14 * 60 + 57:
            phase, desc = "盘中", "下午连续竞价"
        elif hm < 15 * 60:
            phase, desc = "盘中", "收盘集合竞价"
        else:
            phase, desc = "盘后", "已收盘，当日数据为最终值"

    # marketStat 是交易所口径。它说"交易中"而本地时间推算说不是，以它为准
    # （本机时钟/时区错乱是常见故障）。反方向不覆盖：marketStat 的 close
    # 同时涵盖午休、收盘、节假日三种情况，语义不够细，不能拿来否定本地推算。
    intraday = phase == "盘中"
    if sh_open is True and phase != "盘中":
        phase, desc, intraday = "盘中", "marketStat 显示沪市交易中（以交易所口径为准）", True
    elif sh_open is not None:
        intraday = sh_open

    return jsonable(
        {
            "now": now.isoformat(timespec="seconds"),
            "timezone": settings.timezone,
            "date": today,
            "is_weekend": is_weekend,
            "is_trade_day": is_trade_day,
            "phase": phase,
            "desc": desc,
            "intraday_data": intraday,
            "market_stat": market_stat,
            "note": "盘中取到的是实时快照（可能延迟），盘后/休市取到的是最近交易日收盘数据",
        }
    )


def _market_stat_safe() -> dict | None:
    """只保留与本项目相关的几个市场状态，失败返回 None。"""
    try:
        ms = tencent.get_market_stat()
    except Exception as e:  # noqa: BLE001
        log.warning("marketStat 获取失败: %s", e)
        return None
    keep = ("SH", "SZ", "KCB", "HK", "US")
    out = {k: ms[k] for k in keep if k in ms}
    return out or None


def market_factors() -> dict:
    """G + H 汇总。任何一路失败只在该子键留 __error__。"""
    idx = index_factors()
    return jsonable(
        {
            "indices": idx,
            "hs300": idx.get("hs300"),  # 冗余一份，方便 relative_strength 直接取
            "breadth": breadth_safe(),
            "turnover": market_turnover(),
            "us_overnight": us_overnight_safe(),
            "session": session_status(),
        }
    )


def breadth_safe() -> dict:
    if source.is_tencent():
        # 涨跌家数只有乐咕口径，腾讯无对应接口（bkzs/pt01 均已下线）
        return source.gap_error("breadth", "market.breadth")
    try:
        return breadth()
    except Exception as e:  # noqa: BLE001
        return error_payload("breadth", f"{type(e).__name__}: {e}")


def us_overnight_safe() -> dict:
    try:
        return us_overnight()
    except Exception as e:  # noqa: BLE001
        return error_payload("us_overnight", f"{type(e).__name__}: {e}")
