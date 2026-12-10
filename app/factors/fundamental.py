"""C 类因子：估值 + 基本面质量。双数据源。

akshare 源（境内网络）：
- 实时快照走东财全市场表 `stock_zh_a_spot_em`，一次抓全市场再按代码过滤，
  比逐只调接口快一个数量级，缓存 5 分钟。
- PE-TTM/PB/股息率/PE 历史分位走乐咕 `stock_a_indicator_lg`。
  注意东财快照里的"市盈率-动态"是年化口径，不是 TTM，两者别混用。
- 财务质量/成长走 `stock_financial_abstract`。

tencent 源（境外网络）：
- 一个 `qt.gtimg.cn` 请求就同时给出 价格/量比/换手/振幅/PE-TTM/PB/总市值/流通市值，
  比东财那条路径还省事，也省掉了"抓全市场 5000 行"的开销。
- 财务质量指标（ROE/营收净利同比/毛利率）腾讯不提供 —— 这是结构性缺失，
  不是抓取失败，见 factors/source.py 的 TENCENT_GAPS。
"""

from __future__ import annotations

import logging
import re
from datetime import datetime

import pandas as pd

from app.config import settings
from app.factors import source, tencent
from app.factors.base import cached, error_payload, find_col, jsonable, r, yi

log = logging.getLogger("factors.fundamental")


# ------------------------------------------------------------------ 实时快照

def get_spot(code: str, provider: str | None = None) -> dict:
    provider = provider or source.detect()
    if provider == source.TENCENT:
        return _tx_spot(code)
    return _em_spot(code)


def _tx_spot(code: str) -> dict:
    """腾讯实时行情 -> 与东财路径同构的 price 段。"""
    q = tencent.get_stock_quote(code)
    return jsonable(
        {
            "name": q.get("name"),
            "price": q.get("price"),
            "pct_chg": q.get("pct_chg"),
            "chg": q.get("chg"),
            "open": q.get("open"),
            "pre_close": q.get("pre_close"),
            "high": q.get("high"),
            "low": q.get("low"),
            "amount_yi": q.get("amount_yi"),
            "amplitude_pct": q.get("amplitude_pct"),
            "vol_ratio": q.get("vol_ratio"),
            "turnover_pct": q.get("turnover_pct"),
            "avg_price": q.get("avg_price"),
            "quote_time": q.get("quote_time"),
            # 腾讯直接给出当日涨跌停价，比按板块幅度反推准确（ST/新股都能对上）
            "limit_up_price": q.get("limit_up_price"),
            "limit_down_price": q.get("limit_down_price"),
            # 60日/年初至今涨跌：腾讯行情不给，但 technical.ret_60d_pct 已覆盖
            "ret_60d_pct": None,
            "ret_ytd_pct": None,
            "unit_note": "price 为不复权真实成交价；amount_yi 单位亿元",
        }
    )


def _em_spot(code: str) -> dict:
    """东财全市场快照 -> 单只股票。"""
    try:
        m = _spot_map()
    except Exception as e:  # noqa: BLE001
        return error_payload("valuation", f"全市场快照抓取失败 {type(e).__name__}: {e}")

    row = m.get(code)
    if row is None:
        return error_payload("valuation", f"{code} 不在东财 A 股快照中（可能已退市/停牌/非A股）")

    return jsonable(
        {
            "name": row.get("name"),
            "price": r(row.get("price"), 3),
            "pct_chg": r(row.get("pct_chg"), 2),
            "chg": r(row.get("chg"), 3),
            "open": r(row.get("open"), 3),
            "pre_close": r(row.get("pre_close"), 3),
            "high": r(row.get("high"), 3),
            "low": r(row.get("low"), 3),
            "amount_yi": yi(row.get("amount"), 2),
            "amplitude_pct": r(row.get("amplitude"), 2),
            "vol_ratio": r(row.get("vol_ratio"), 2),
            "turnover_pct": r(row.get("turnover"), 2),
            "ret_60d_pct": r(row.get("ret_60d"), 2),
            "ret_ytd_pct": r(row.get("ret_ytd"), 2),
            "unit_note": "price 为不复权真实成交价；amount_yi 单位亿元",
        }
    )


@cached(ttl=settings.ttl_spot, src="ak.stock_zh_a_spot_em")
def _spot_map() -> dict[str, dict]:
    """全市场 A 股实时快照，压成 {代码: 精简字段} 后缓存。"""
    import akshare as ak

    df = ak.stock_zh_a_spot_em()
    if df is None or df.empty:
        raise RuntimeError("东财全市场快照返回空表")

    def col(*kw):
        return find_col(df, *kw)

    c_code = col("代码")
    c_price = col("最新价")
    if not c_code or not c_price:
        raise RuntimeError(f"快照列名异常: {list(df.columns)}")

    mapping = {
        "name": col("名称"),
        "price": c_price,
        "pct_chg": col("涨跌幅"),
        "chg": col("涨跌额"),
        "open": col("今开"),
        "pre_close": col("昨收"),
        "high": col("最高"),
        "low": col("最低"),
        "volume": col("成交量"),
        "amount": col("成交额"),
        "amplitude": col("振幅"),
        "vol_ratio": col("量比"),
        "turnover": col("换手率"),
        "speed": col("涨速"),
        "ret_60d": col("60日涨跌幅"),
        "ret_ytd": col("年初至今涨跌幅"),
    }

    out: dict[str, dict] = {}
    for _, row in df.iterrows():
        code = str(row[c_code]).strip().zfill(6)
        rec = {}
        for k, c in mapping.items():
            rec[k] = row[c] if c else None
        out[code] = jsonable(rec)
    return out


# ------------------------------------------------------------------ 估值

def get_valuation(code: str, provider: str | None = None) -> dict:
    provider = provider or source.detect()
    if provider == source.TENCENT:
        return _tx_valuation(code)
    return _lg_valuation(code)


def _tx_valuation(code: str) -> dict:
    """腾讯行情直接带 PE-TTM / PB / 市值，无需第二个数据源。

    没有 PE 历史分位（需要乐咕的长历史估值序列），属结构性缺失。
    """
    q = tencent.get_stock_quote(code)
    hi, lo = q.get("high_52w"), q.get("low_52w")
    price = q.get("price")
    return jsonable(
        {
            "as_of": q.get("quote_time"),
            "pe_ttm": q.get("pe_ttm"),
            "pe_dynamic": q.get("pe_dynamic"),
            "pe_static": q.get("pe_static"),
            "pb": q.get("pb"),
            "total_mv_yi": q.get("total_mv_yi"),
            "float_mv_yi": q.get("float_mv_yi"),
            "high_52w": hi,
            "low_52w": lo,
            "pos_in_52w_range_pct": (
                r((price - lo) / (hi - lo) * 100, 1)
                if None not in (price, hi, lo) and hi and hi > lo else None
            ),
            "pe_ttm_percentile_3y": None,
            "pe_percentile_note": "腾讯源不提供 PE 历史分位（结构性缺失，非抓取失败）",
        }
    )


@cached(ttl=settings.ttl_financial, src="ak.stock_a_indicator_lg")
def _lg_valuation(code: str) -> dict:
    """乐咕：PE-TTM / PB / 股息率 / 总市值 + PE-TTM 三年历史分位。"""
    import akshare as ak

    df = ak.stock_a_indicator_lg(symbol=code)
    if df is None or df.empty:
        return error_payload("valuation_lg", f"{code} 无估值历史")

    dcol = find_col(df, "trade_date", "日期")
    if dcol:
        df = df.copy()
        df[dcol] = pd.to_datetime(df[dcol]).dt.strftime("%Y-%m-%d")
        df = df.sort_values(dcol)

    last = df.iloc[-1]

    def num(key: str) -> float | None:
        return r(last[key], 4) if key in df.columns else None

    pctile = None
    if "pe_ttm" in df.columns:
        s = pd.to_numeric(df["pe_ttm"], errors="coerce").dropna()
        s = s[s > 0]  # 亏损期 PE 为负，进分位数没有意义
        if len(s) >= 60:
            window = s.tail(750)  # 约 3 年交易日
            cur = float(s.iloc[-1])
            pctile = r(float((window < cur).mean()) * 100, 1)

    # total_mv 的单位在不同 AKShare 版本里出现过「万元」和「元」两种，
    # 靠量级自动判别：贵州茅台约 2e8 万元 / 2e12 元，阈值 1e11 足够分开。
    mv_yi = None
    if "total_mv" in df.columns:
        raw = pd.to_numeric(pd.Series([last["total_mv"]]), errors="coerce").iloc[0]
        if not pd.isna(raw) and float(raw) > 0:
            raw = float(raw)
            mv_yi = r(raw / 1e4 if raw > 1e11 else raw * 1e4 / 1e8, 2)

    return jsonable(
        {
            "as_of": str(last[dcol]) if dcol else None,
            "pe": num("pe"),
            "pe_ttm": num("pe_ttm"),
            "pb": num("pb"),
            "ps_ttm": num("ps_ttm"),
            "dv_ratio_pct": num("dv_ratio"),
            "dv_ttm_pct": num("dv_ttm"),
            "total_mv_yi": mv_yi,
            "pe_ttm_percentile_3y": pctile,
            "pe_percentile_note": "分位数越高代表当前估值越贵（相对自身近3年）；亏损期样本已剔除",
        }
    )


# ------------------------------------------------------------------ 财务

# 输出字段 -> 候选指标名（按精确度从高到低）。
# AKShare 的 `stock_financial_abstract` 指标名会随版本微调，所以一律模糊匹配。
_FIN_MAP: dict[str, tuple[str, ...]] = {
    "roe_pct": ("净资产收益率", "加权净资产收益率", "ROE"),
    "revenue_yoy_pct": ("营业总收入同比增长率", "营业收入同比增长率", "营业总收入-同比增长率"),
    "net_profit_yoy_pct": ("净利润同比增长率", "净利润-同比增长率", "归属净利润同比增长率"),
    "gross_margin_pct": ("销售毛利率", "毛利率"),
    "net_margin_pct": ("销售净利率", "净利率"),
    "debt_ratio_pct": ("资产负债率",),
    "eps": ("基本每股收益", "每股收益", "摊薄每股收益"),
    "bps": ("每股净资产",),
}
_FIN_ABSOLUTE: dict[str, tuple[str, ...]] = {
    "revenue_yi": ("营业总收入", "营业收入"),
    "net_profit_yi": ("净利润", "归母净利润", "归属净利润"),
    "ocf_yi": ("经营现金流量净额", "经营活动产生的现金流量净额"),
}


def _match_indicator(
    labels: list[str], keywords: tuple[str, ...], exclude: tuple[str, ...] = ()
) -> str | None:
    """在指标名列表里按 精确 > 前缀 > 包含 的优先级找匹配。

    exclude 是必须的：找"净利润"这个**绝对额**时，
    前缀匹配会命中"净利润同比增长率"——量级差好几个数量级，
    一旦塞给 LLM 就是灾难性的误导。比率类指标不排除（它们本来就该带"率"）。
    """
    def ok(lb: str) -> bool:
        return not any(x in lb for x in exclude)

    for kw in keywords:
        for lb in labels:
            if lb == kw:
                return lb
    for kw in keywords:
        for lb in labels:
            if lb.startswith(kw) and ok(lb):
                return lb
    for kw in keywords:
        for lb in labels:
            if kw in lb and ok(lb):
                return lb
    return None


# 绝对额指标（营收/净利/现金流）必须排除的修饰词
_ABS_EXCLUDE = ("同比", "环比", "增长", "率", "每股", "占比")


def _match_abs(labels: list[str], keywords: tuple[str, ...]) -> str | None:
    return _match_indicator(labels, keywords, exclude=_ABS_EXCLUDE)


def get_financial(code: str, provider: str | None = None) -> dict:
    """最近报告期的质量与成长因子。腾讯源下为结构性缺失。"""
    provider = provider or source.detect()
    if provider == source.TENCENT:
        return source.gap_error("financial", "financial")
    return _abs_financial(code)


@cached(ttl=settings.ttl_financial, src="ak.stock_financial_abstract")
def _abs_financial(code: str) -> dict:
    import akshare as ak

    try:
        df = ak.stock_financial_abstract(symbol=code)
    except Exception as e:  # noqa: BLE001
        log.warning("stock_financial_abstract 失败，转 indicator 兜底: %s", e)
        return _financial_from_indicator(code)

    if df is None or df.empty:
        return _financial_from_indicator(code)

    ind_col = find_col(df, "指标")
    if not ind_col:
        return _financial_from_indicator(code)

    # 报告期列：形如 20240331 或 2024-03-31
    period_cols = [
        str(c) for c in df.columns
        if re.fullmatch(r"\d{8}", str(c)) or re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(c))
    ]
    if not period_cols:
        return _financial_from_indicator(code)

    def norm(p: str) -> str:
        return p.replace("-", "")

    period_cols.sort(key=norm)
    latest = period_cols[-1]
    prev_year = None
    for p in reversed(period_cols[:-1]):
        # 去年同期，用于自己算同比（源表若已给同比列则优先用源表的）
        if norm(p)[4:] == norm(latest)[4:] and norm(p)[:4] != norm(latest)[:4]:
            prev_year = p
            break

    labels = [str(x) for x in df[ind_col].tolist()]
    rows = {str(r_[ind_col]): r_ for _, r_ in df.iterrows()}

    def _cell(key: str | None, colname: str) -> float | None:
        """从 rows[key][colname] 取一个纯 float，脏值/空值一律 None。"""
        if not key:
            return None
        row = rows.get(key)
        if row is None or colname not in row.index:
            return None
        raw = row[colname]
        if raw is None or isinstance(raw, str) and not raw.strip():
            return None
        v = pd.to_numeric(pd.Series([raw]), errors="coerce").iloc[0]
        return None if pd.isna(v) else float(v)

    def value(key: str | None, colname: str, nd: int = 2) -> float | None:
        v = _cell(key, colname)
        return None if v is None else r(v, nd)

    def scaled(key: str | None, colname: str, nd: int = 3) -> float | None:
        v = _cell(key, colname)
        return None if v is None else r(v / 1e8, nd)

    out: dict = {
        "as_of": f"{norm(latest)[:4]}-{norm(latest)[4:6]}-{norm(latest)[6:]}",
        "source": "stock_financial_abstract",
        "unit_note": "revenue_yi/net_profit_yi/ocf_yi 单位亿元，其余为百分比或元/股",
    }

    for k, kws in _FIN_MAP.items():
        hit = _match_indicator(labels, kws)
        out[k] = value(hit, latest, nd=2) if hit else None

    for k, kws in _FIN_ABSOLUTE.items():
        hit = _match_abs(labels, kws)
        out[k] = scaled(hit, latest) if hit else None

    # 源表没给同比时，用去年同期自己算
    if out.get("revenue_yoy_pct") is None and prev_year:
        hit = _match_abs(labels, _FIN_ABSOLUTE["revenue_yi"])
        cur = scaled(hit, latest, 6) if hit else None
        pre = scaled(hit, prev_year, 6) if hit else None
        if cur is not None and pre not in (None, 0):
            out["revenue_yoy_pct"] = r((cur / pre - 1) * 100, 2)
    if out.get("net_profit_yoy_pct") is None and prev_year:
        hit = _match_abs(labels, _FIN_ABSOLUTE["net_profit_yi"])
        cur = scaled(hit, latest, 6) if hit else None
        pre = scaled(hit, prev_year, 6) if hit else None
        if cur is not None and pre is not None and pre > 0:
            out["net_profit_yoy_pct"] = r((cur / pre - 1) * 100, 2)

    if all(out.get(k) is None for k in list(_FIN_MAP) + list(_FIN_ABSOLUTE)):
        return _financial_from_indicator(code)
    return jsonable(out)


def _financial_from_indicator(code: str) -> dict:
    """兜底：新浪财务指标表（列结构与 abstract 完全不同）。"""
    import akshare as ak

    try:
        year = str(datetime.now().year - 1)
        df = ak.stock_financial_analysis_indicator(symbol=code, start_year=year)
    except Exception as e:  # noqa: BLE001
        return error_payload("financial", f"财务数据两路来源均失败: {type(e).__name__}: {e}")

    if df is None or df.empty:
        return error_payload("financial", f"{code} 无财务指标数据")

    dcol = find_col(df, "日期")
    if dcol:
        df = df.copy()
        df[dcol] = pd.to_datetime(df[dcol]).dt.strftime("%Y-%m-%d")
        df = df.sort_values(dcol)
    row = df.iloc[-1]
    cols = [str(c) for c in df.columns]

    def g(*kw: str, nd: int = 2) -> float | None:
        for k in kw:
            for cc in cols:
                if k in cc:
                    v = pd.to_numeric(pd.Series([row[cc]]), errors="coerce").iloc[0]
                    return None if pd.isna(v) else r(float(v), nd)
        return None

    return jsonable(
        {
            "as_of": str(row[dcol]) if dcol else None,
            "source": "stock_financial_analysis_indicator(兜底)",
            "roe_pct": g("净资产收益率"),
            "revenue_yoy_pct": g("主营业务收入增长率", "营业收入增长率"),
            "net_profit_yoy_pct": g("净利润增长率"),
            "gross_margin_pct": g("销售毛利率"),
            "net_margin_pct": g("销售净利率"),
            "debt_ratio_pct": g("资产负债率"),
            "eps": g("摊薄每股收益", "每股收益"),
            "bps": g("每股净资产"),
            "revenue_yi": None,
            "net_profit_yi": None,
            "ocf_yi": g("每股经营性现金流", nd=3),
            "unit_note": "兜底源不含营收/净利绝对值；ocf 为每股口径",
        }
    )
