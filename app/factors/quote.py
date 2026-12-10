"""A 类因子：K 线 / 技术指标。

复权纪律（方案第八节坑 #1）：
- **指标与验证一律用复权价，展示用不复权真实价**，UI 上必须标清楚是哪一种。
- 复权口径按数据源而定：akshare(东财) 用 **hfq 后复权**，tencent 用 **qfq 前复权**
  —— 腾讯的 hfq 当日 bar 有系统性缺陷，详见下方 _TENCENT_ADJUST 的实测记录。
- 前复权"历史会随除权平移"的顾虑不影响验证正确性：forward_return() 的起点与
  终点取自同一次抓取的同一序列，重新锚定会自然抵消。
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

import numpy as np
import pandas as pd

from app.config import settings
from app.factors import source, tencent
from app.factors.base import cached, error_payload, jsonable, r

log = logging.getLogger("factors.quote")

_RENAME = {
    "日期": "date",
    "开盘": "open",
    "收盘": "close",
    "最高": "high",
    "最低": "low",
    "成交量": "volume",
    "成交额": "amount",
    "换手率": "turnover",
    "振幅": "amplitude",
    "涨跌幅": "pct_chg",
    "涨跌额": "chg",
}


def get_kline(code: str, adjust: str = "hfq", days: int = 250) -> list[dict]:
    """日 K 线，按当前数据源分派。

    两个要点：
    1. provider 进缓存键，避免换源后读到旧源的复权值。
    2. **复权映射必须发生在缓存键之外**。如果把 hfq->qfq 的转换放进被 @cached
       装饰的函数内部，缓存键里的 adjust 仍是 "hfq"，改完策略后会直接命中
       改之前抓到的坏数据（TTL 6 小时），而且完全无声 —— 实测踩过。
    """
    provider = source.detect()
    effective = _TENCENT_ADJUST.get(adjust, adjust) if provider == source.TENCENT else adjust
    return _get_kline(code, effective, days, provider)


# 腾讯 hfq 的**当日 bar 有系统性缺陷**，必须改用 qfq。
#
# 实测（2026-12-08，4 只股票，对比 hfq/raw 的复权比值）：
#   sz300750 宁德时代  比值 1.9940 -> 1.0000（当日完全没复权），1日收益率偏差 48.7%
#   sh601318 中国平安  比值 2.8799 -> 2.3504，                  偏差 18.5%
#   sh600519 贵州茅台  比值 6.8042 -> 6.3941，                  偏差  5.9%
#   sz000001 平安银行  比值 196.9567 -> 196.9186，              正常
# 即当日那根 K 线是拿不复权价直接塞进 hfq 序列的。而当日 bar 恰恰是 as_of、
# ret_1d、以及整个 T+N 验证闭环的基准 —— 用它等于让所有指标和打分都是错的。
#
# qfq 则经同样 4 只股票验证：当日 bar 恒等于不复权真实价（前复权以最新价为锚），
# 70 个交易日内仅 0~1 天与 raw 有偏差，且都落在除权除息日，属正确行为。
#
# 方案原本担心的"前复权历史会随除权整体平移、导致不同日期抓取的指标不一致"
# 在本项目里不成立：forward_return() 的起点和终点取自**同一次**抓取的同一序列，
# 重新锚定会自然抵消，因此即使预测与结算之间发生分红，验证结果依然正确。
_TENCENT_ADJUST = {"hfq": "qfq", "qfq": "qfq", "": ""}


def adjusted_kind(provider: str | None = None) -> str:
    """当前数据源实际使用的复权口径，写进快照供前端与 LLM 参考。"""
    return "qfq(前复权)" if (provider or source.detect()) == source.TENCENT else "hfq(后复权)"


@cached(ttl=settings.ttl_kline, src="kline")
def _get_kline(code: str, adjust: str, days: int, provider: str) -> list[dict]:
    """adjust 已是**生效口径**（映射由 get_kline 完成），这里只负责取数。"""
    if provider == source.TENCENT:
        return tencent.get_kline(tencent.to_tx_symbol(code), count=days, adjust=adjust)
    return _ak_kline(code, adjust, days)


def _ak_kline(code: str, adjust: str, days: int) -> list[dict]:
    """东财日 K 线。adjust: "hfq" 后复权 / "qfq" 前复权 / "" 不复权。

    返回 list[dict]（不是 DataFrame），因为要进 SQLite 缓存。
    """
    import akshare as ak

    end = datetime.now().strftime("%Y%m%d")
    # 交易日约占自然日的 2/3，多取一倍冗余，确保能凑够 days 根
    start = (datetime.now() - timedelta(days=int(days * 1.8) + 60)).strftime("%Y%m%d")

    df = ak.stock_zh_a_hist(
        symbol=code, period="daily", start_date=start, end_date=end, adjust=adjust
    )
    if df is None or df.empty:
        return []

    df = df.rename(columns={k: v for k, v in _RENAME.items() if k in df.columns})
    if "date" not in df.columns or "close" not in df.columns:
        raise RuntimeError(f"K线列名异常，实际列: {list(df.columns)}")

    df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
    df = df.sort_values("date").tail(days).reset_index(drop=True)

    num_cols = [c for c in ("open", "close", "high", "low", "volume", "amount",
                            "turnover", "amplitude", "pct_chg", "chg") if c in df.columns]
    for c in num_cols:
        df[c] = pd.to_numeric(df[c], errors="coerce")

    keep = ["date"] + num_cols
    return jsonable(df[keep].to_dict("records"))


def _frame(kline: list[dict]) -> pd.DataFrame:
    df = pd.DataFrame(kline)
    for c in ("open", "close", "high", "low", "volume", "amount", "turnover", "pct_chg"):
        if c not in df.columns:
            df[c] = np.nan
    return df


def tech_factors(kline: list[dict]) -> dict:
    """纯 Python 计算全部技术因子。

    LLM 不许自己算数（坑 #5），所以这里必须算全、算对，并且缺失就是 None。
    """
    if not kline:
        return error_payload("technical", "无K线数据")
    if len(kline) < 30:
        # 坑 #7：新股/长期停牌 K 线不足，硬算 MA60/RSI 出来的都是垃圾数字
        return error_payload(
            "technical", f"K线仅 {len(kline)} 根(<30)，疑似新股或长期停牌，不计算技术指标"
        )

    df = _frame(kline)
    c = df["close"].astype(float)
    v = df["volume"].astype(float)
    last = float(c.iloc[-1])

    def ret(n: int) -> float | None:
        if len(c) <= n:
            return None
        base = float(c.iloc[-1 - n])
        return None if base == 0 else r((last / base - 1) * 100, 2)

    def ma(n: int) -> float | None:
        return r(float(c.tail(n).mean()), 3) if len(c) >= n else None

    ma5, ma20, ma60 = ma(5), ma(20), ma(60)

    # --- RSI(14) 简单均值口径（与通达信/东财一致）---
    rsi14 = None
    delta = c.diff()
    up = delta.clip(lower=0).rolling(14).mean()
    dn = (-delta.clip(upper=0)).rolling(14).mean()
    if len(up.dropna()) and len(dn.dropna()):
        u, d = float(up.iloc[-1]), float(dn.iloc[-1])
        rsi14 = r(100.0 if d == 0 else 100 - 100 / (1 + u / d), 1)

    # --- MACD (12,26,9)，hist = (DIF-DEA)*2 为国内软件口径 ---
    e12 = c.ewm(span=12, adjust=False).mean()
    e26 = c.ewm(span=26, adjust=False).mean()
    dif = e12 - e26
    dea = dif.ewm(span=9, adjust=False).mean()
    hist = (dif - dea) * 2
    macd_cross = "无"
    if len(hist.dropna()) >= 2:
        h0, h1 = float(hist.iloc[-2]), float(hist.iloc[-1])
        if h1 > 0 >= h0:
            macd_cross = "金叉"
        elif h1 < 0 <= h0:
            macd_cross = "死叉"

    # --- 量能 ---
    vol_ratio_5d = None
    if len(v) >= 6:
        prev5 = float(v.tail(6).head(5).mean())
        vol_ratio_5d = r(float(v.iloc[-1]) / prev5, 2) if prev5 > 0 else None

    # --- 连涨/连跌天数（正数连涨，负数连跌）---
    streak = 0
    for i in range(len(c) - 1, 0, -1):
        d = float(c.iloc[i]) - float(c.iloc[i - 1])
        if d == 0:
            break
        s = 1 if d > 0 else -1
        if streak == 0:
            streak = s
        elif (streak > 0) == (s > 0):
            streak += s
        else:
            break

    hi60 = float(c.tail(60).max())
    lo60 = float(c.tail(60).min())
    hi_all = float(c.max())
    lo_all = float(c.min())

    out = {
        "as_of": str(df["date"].iloc[-1]),
        "bars": int(len(df)),
        "close_hfq": r(last, 3),
        "ret_1d_pct": ret(1),
        "ret_5d_pct": ret(5),
        "ret_20d_pct": ret(20),
        "ret_60d_pct": ret(60),
        "vol_20d_annual_pct": r(float(c.pct_change().tail(20).std()) * np.sqrt(252) * 100, 1)
        if len(c) >= 21 else None,
        "ma5": ma5,
        "ma20": ma20,
        "ma60": ma60,
        "bias_ma5_pct": r((last / ma5 - 1) * 100, 2) if ma5 else None,
        "bias_ma20_pct": r((last / ma20 - 1) * 100, 2) if ma20 else None,
        "bias_ma60_pct": r((last / ma60 - 1) * 100, 2) if ma60 else None,
        "ma_alignment": (
            "多头排列" if ma5 and ma20 and ma60 and ma5 > ma20 > ma60
            else "空头排列" if ma5 and ma20 and ma60 and ma5 < ma20 < ma60
            else "纠缠"
        ),
        "rsi14": rsi14,
        "macd_dif": r(float(dif.iloc[-1]), 4),
        "macd_dea": r(float(dea.iloc[-1]), 4),
        "macd_hist": r(float(hist.iloc[-1]), 4),
        "macd_cross": macd_cross,
        "drawdown_from_60d_high_pct": r((last / hi60 - 1) * 100, 2) if hi60 else None,
        "above_60d_low_pct": r((last / lo60 - 1) * 100, 2) if lo60 else None,
        "pos_in_range_pct": (
            r((last - lo_all) / (hi_all - lo_all) * 100, 1) if hi_all > lo_all else None
        ),
        "vol_ratio_5d": vol_ratio_5d,
        "turnover_pct": r(df["turnover"].iloc[-1], 2) if "turnover" in df else None,
        "amplitude_pct": r(df["amplitude"].iloc[-1], 2) if "amplitude" in df else None,
        "up_down_streak_days": int(streak),
    }
    return jsonable(out)


def close_on_or_before(kline: list[dict], date_str: str) -> tuple[str, float] | None:
    """取 <= date_str 的最近一根 K 线收盘价。返回 (实际日期, 收盘)。"""
    hit = None
    for row in kline:
        if str(row["date"]) <= date_str:
            hit = row
        else:
            break
    if hit is None or hit.get("close") is None:
        return None
    return str(hit["date"]), float(hit["close"])


def forward_return(
    kline: list[dict], as_of_date: str, horizon_days: int
) -> tuple[float, str] | None:
    """从 as_of_date 起往后数 horizon_days 个**交易日**的实际收益率(%)。

    还没到期 / 停牌跨越导致数据不足 → 返回 None（调用方跳过，不写脏结果）。
    """
    dates = [str(row["date"]) for row in kline]
    # as_of 当天可能不是交易日（例如盘前用昨日数据），定位到 <= as_of 的最后一根
    idx = None
    for i, d in enumerate(dates):
        if d <= as_of_date:
            idx = i
        else:
            break
    if idx is None:
        return None

    target = idx + horizon_days
    if target >= len(dates):
        return None

    base = kline[idx].get("close")
    end = kline[target].get("close")
    if not base or not end:
        return None
    return r((float(end) / float(base) - 1) * 100, 4), dates[target]
