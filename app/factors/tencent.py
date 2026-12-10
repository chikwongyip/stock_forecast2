"""腾讯行情数据源（境外网络可用）。

为什么需要它：东方财富的 push2/push2his API 网关对**境外和机房 IP 做地域封锁**
（TCP 通、TLS 通、请求发完，然后 Empty reply from server），乐咕/新浪同样 403。
AKShare 的 A 股数据几乎全部依赖这几个源，所以在境外网络下整套因子层会全灭。
腾讯的 qt.gtimg.cn / web.ifzq.gtimg.cn 不封锁，实测可用。

**不要用 akshare 的 `stock_zh_index_daily_tx` / `stock_zh_a_hist_tx`**：
它们会翻页拉全量历史（指数 5326~8734 行），实测 65~92 秒；
直连 ifzq 接口带 count 参数只要 2.4 秒。

字段口径全部经实测确认（2026-12-08，sh600519 / sh000001 / sz399106 三方对照）。
"""

from __future__ import annotations

import json
import logging
import re

import requests

from app.config import settings
from app.factors.base import cached, jsonable, r

log = logging.getLogger("factors.tencent")

QUOTE_URL = "https://qt.gtimg.cn/q={symbols}"
KLINE_URL = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={symbol},day,,,{count},{adjust}"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36",
    "Referer": "https://gu.qq.com/",
}
TIMEOUT = 15

# ------------------------------------------------------------------ 行情字段下标
# qt.gtimg.cn 返回 `~` 分隔的 88 个字段，下标固定。股票与指数通用。
F_NAME, F_CODE, F_PRICE, F_PRE_CLOSE, F_OPEN, F_VOLUME = 1, 2, 3, 4, 5, 6
F_TIME, F_CHG, F_PCT, F_HIGH, F_LOW = 30, 31, 32, 33, 34
F_AMOUNT_WAN, F_TURNOVER, F_PE_TTM = 37, 38, 39
F_AMPLITUDE, F_FLOAT_MV_YI, F_TOTAL_MV_YI, F_PB = 43, 44, 45, 46
F_LIMIT_UP, F_LIMIT_DOWN, F_VOL_RATIO, F_AVG_PRICE = 47, 48, 49, 51
F_PE_DYN, F_PE_STATIC = 52, 53
F_52W_HIGH, F_52W_LOW = 67, 68

# 沪深两市总成交额 = 上证综指(全沪市) + 深证综指(全深市)。
# 注意别用深证成指(399001)，它只覆盖成分股，会严重低估。
TX_SH_COMP = "sh000001"
TX_SZ_COMP = "sz399106"
TX_INDICES = {
    "hs300": "sh000300",
    "sse": TX_SH_COMP,
    "szse": "sz399001",
    "chinext": "sz399006",
}


class TencentError(RuntimeError):
    pass


def _f(fields: list[str], idx: int) -> float | None:
    """安全取字段并转 float；空串/越界/'-' 一律 None。"""
    if idx >= len(fields):
        return None
    v = fields[idx].strip()
    if not v or v in ("-", "—"):
        return None
    try:
        f = float(v)
    except ValueError:
        return None
    return None if f != f else f


def _s(fields: list[str], idx: int) -> str | None:
    if idx >= len(fields):
        return None
    v = fields[idx].strip()
    return v or None


def to_tx_symbol(code: str) -> str:
    """6 位代码 -> 腾讯带市场前缀的 symbol（sh600519）。"""
    from app.normalize import normalize

    sym = normalize(code)
    return f"{sym.market}{sym.code}"


# ------------------------------------------------------------------ HTTP

def _fetch(url: str, *, encoding: str | None = None, retries: int = 2) -> str:
    last: Exception | None = None
    for attempt in range(retries):
        try:
            resp = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
            resp.raise_for_status()
            if encoding:
                resp.encoding = encoding
            elif resp.encoding in (None, "ISO-8859-1"):
                # qt.gtimg.cn 是 GBK 但不声明 charset，requests 会默认成 ISO-8859-1
                resp.encoding = resp.apparent_encoding or "utf-8"
            return resp.text
        except Exception as e:  # noqa: BLE001
            last = e
            if attempt + 1 < retries:
                continue
    raise TencentError(f"{type(last).__name__}: {last}")


_QUOTE_RE = re.compile(r'v_([\w.]+)="([^"]*)"')


def parse_quotes(text: str) -> dict[str, list[str]]:
    """把 qt.gtimg.cn 的响应解析成 {symbol: 字段列表}。抽出来单独测。

    无效代码会返回 `v_pv_none_match="1"`，必须过滤掉，
    否则会被当成一个叫 pv_none_match 的标的。
    """
    out: dict[str, list[str]] = {}
    for sym, body in _QUOTE_RE.findall(text or ""):
        if body and "none_match" not in sym:
            out[sym] = body.split("~")
    return out


@cached(ttl=settings.ttl_spot, src="tencent.qt")
def _quotes_raw(symbols_key: str) -> dict[str, list[str]]:
    """批量取行情，返回 {symbol: 字段列表}。symbols_key 为逗号分隔串（也是缓存键）。"""
    text = _fetch(QUOTE_URL.format(symbols=symbols_key), encoding="GBK")
    out = parse_quotes(text)
    if not out:
        raise TencentError(f"行情解析为空，原始响应前 120 字符: {text[:120]}")
    return out


def _quote_dict(fields: list[str], *, is_index: bool = False) -> dict:
    """把字段列表转成有名字的 dict。"""
    amount_wan = _f(fields, F_AMOUNT_WAN)
    limit_up, limit_down = _f(fields, F_LIMIT_UP), _f(fields, F_LIMIT_DOWN)
    # 指数没有涨跌停价，腾讯返回 -1，不是真实价格
    if is_index:
        limit_up = limit_down = None
    elif limit_up is not None and limit_up < 0:
        limit_up = None
    elif limit_down is not None and limit_down < 0:
        limit_down = None

    d = {
        "name": _s(fields, F_NAME),
        "code": _s(fields, F_CODE),
        "price": _f(fields, F_PRICE),
        "pre_close": _f(fields, F_PRE_CLOSE),
        "open": _f(fields, F_OPEN),
        "high": _f(fields, F_HIGH),
        "low": _f(fields, F_LOW),
        "chg": _f(fields, F_CHG),
        "pct_chg": _f(fields, F_PCT),
        "volume_hand": _f(fields, F_VOLUME),
        "amount_yi": None if amount_wan is None else r(amount_wan / 1e4, 3),
        "turnover_pct": _f(fields, F_TURNOVER),
        "amplitude_pct": _f(fields, F_AMPLITUDE),
        "vol_ratio": _f(fields, F_VOL_RATIO),
        "avg_price": _f(fields, F_AVG_PRICE),
        "limit_up_price": limit_up,
        "limit_down_price": limit_down,
        "quote_time": _s(fields, F_TIME),
    }
    if not is_index:
        d.update({
            "pe_ttm": _f(fields, F_PE_TTM),
            "pe_dynamic": _f(fields, F_PE_DYN),
            "pe_static": _f(fields, F_PE_STATIC),
            "pb": _f(fields, F_PB),
            "float_mv_yi": _f(fields, F_FLOAT_MV_YI),
            "total_mv_yi": _f(fields, F_TOTAL_MV_YI),
            "high_52w": _f(fields, F_52W_HIGH),
            "low_52w": _f(fields, F_52W_LOW),
        })
    return jsonable(d)


def get_stock_quote(code: str) -> dict:
    """个股实时行情（含 PE-TTM / PB / 市值 / 换手 / 量比 / 涨跌停价）。"""
    sym = to_tx_symbol(code)
    raw = _quotes_raw(sym)
    if sym not in raw:
        raise TencentError(f"腾讯行情未返回 {sym}（代码可能不存在或已退市）")
    return _quote_dict(raw[sym], is_index=False)


TX_US = {"sp500": "usINX", "nasdaq": "usIXIC", "dow": "usDJI"}


def get_us_quotes() -> dict[str, dict]:
    """隔夜美股指数。腾讯的字段下标 30~34（时间/涨跌额/涨跌%/最高/最低）与 A 股一致，
    但成交额、市值、涨跌停价等字段对美股无意义，只取需要的几项。
    """
    raw = _quotes_raw(",".join(TX_US.values()))
    out: dict[str, dict] = {}
    for key, sym in TX_US.items():
        f = raw.get(sym)
        if not f:
            out[key] = None
            continue
        out[key] = jsonable(
            {
                "name": _s(f, F_NAME),
                "price": _f(f, F_PRICE),
                "chg": _f(f, F_CHG),
                "ret_1d_pct": _f(f, F_PCT),
                "high": _f(f, F_HIGH),
                "low": _f(f, F_LOW),
                "quote_time": _s(f, F_TIME),
            }
        )
    return out


def get_index_quotes() -> dict[str, dict]:
    """四大指数 + 上证综指/深证综指，一次批量请求。"""
    syms = list(dict.fromkeys([*TX_INDICES.values(), TX_SH_COMP, TX_SZ_COMP]))
    raw = _quotes_raw(",".join(syms))
    out = {k: _quote_dict(raw[s], is_index=True) for k, s in TX_INDICES.items() if s in raw}
    out["_sh_comp"] = _quote_dict(raw[TX_SH_COMP], is_index=True) if TX_SH_COMP in raw else None
    out["_sz_comp"] = _quote_dict(raw[TX_SZ_COMP], is_index=True) if TX_SZ_COMP in raw else None
    return out


# ------------------------------------------------------------------ K 线

def get_kline(symbol: str, count: int = 250, adjust: str = "hfq") -> list[dict]:
    """日 K 线。adjust: "hfq" 后复权 / "qfq" 前复权 / "" 不复权。

    返回 list[dict]，列名与 AKShare 路径保持一致（date/open/close/high/low/volume），
    这样 tech_factors() 不需要知道数据来自哪个源。

    不加 @cached：调用方 quote._get_kline 已经缓存了，重复缓存只会浪费一次序列化。
    """
    url = KLINE_URL.format(symbol=symbol, count=int(count), adjust=adjust or "")
    text = _fetch(url)
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as e:
        raise TencentError(f"K线响应非 JSON: {e}; 前 120 字符: {text[:120]}") from e
    return parse_kline(payload, symbol, adjust, count)


def parse_kline(payload: dict, symbol: str, adjust: str = "hfq",
                count: int = 250) -> list[dict]:
    """解析 ifzq K 线响应。抽出来单独测。

    行格式: [date, open, close, high, low, volume(手)]
    —— 注意最后一列是**成交量(手)**，不是成交额。akshare 的 `stock_zh_a_hist_tx`
    把它命名成 `amount`，那是错的，照抄会让量比因子整体失真。
    """
    if payload.get("code") not in (0, None):
        raise TencentError(f"K线接口返回 code={payload.get('code')} msg={payload.get('msg')}")

    node = (payload.get("data") or {}).get(symbol)
    if not isinstance(node, dict):
        raise TencentError(f"K线响应缺少 data.{symbol} 节点")

    # 复权类型决定键名：hfq -> "hfqday"，qfq -> "qfqday"，不复权 -> "day"
    rows = node.get(f"{adjust}day" if adjust else "day") or node.get("day") or []
    out = []
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            continue
        out.append({
            "date": str(row[0]),
            "open": _num(row[1]), "close": _num(row[2]),
            "high": _num(row[3]), "low": _num(row[4]),
            "volume": _num(row[5]),
        })
    return jsonable(out[-int(count):])


def _num(v) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if f != f else round(f, 4)


# ------------------------------------------------------------------ 市场状态

@cached(ttl=300, src="tencent.marketStat")
def get_market_stat() -> dict:
    """权威的开闭市状态（腾讯自己的口径，比按本地时间推算准）。"""
    return parse_market_stat(_fetch(QUOTE_URL.format(symbols="marketStat"), encoding="GBK"))


def parse_market_stat(text: str) -> dict:
    """解析 marketStat。返回 {"SH": ["close","已收盘"], ..., "_as_of": [...]}。抽出来单独测。"""
    m = _QUOTE_RE.search(text or "")
    if not m:
        raise TencentError("marketStat 解析失败")
    parts = m.group(2).split("|")
    out: dict[str, list[str]] = {}
    for p in parts[1:]:
        seg = p.split("_")
        if len(seg) >= 3:
            out[seg[0]] = [seg[1], "_".join(seg[2:])]
    if not out:
        raise TencentError(f"marketStat 无有效字段: {m.group(2)[:120]}")
    out["_as_of"] = [parts[0], parts[0]]
    return jsonable(out)
