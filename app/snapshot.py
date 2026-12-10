"""快照编排：并发聚合 8 类因子 -> 统一 JSON。

两个原则：
1. **部分降级**：任何一路 fetcher 挂掉只在对应字段留 `__error__`，
   并把键名收进 `meta.missing`，绝不整体 500。
2. **时间纪律**（坑 #2 未来函数）：`meta.generated_at` 就是"现在"，
   所有子模块已按此过滤新闻/公告；这里再统一盖一个 as_of 戳，
   评估阶段据此判断预测是否已到期。
"""

from __future__ import annotations

import hashlib
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from app.config import settings
from app.factors import event, flow, fundamental, industry, market, news, quote, source
from app.factors.base import error_payload, is_error, is_structural, jsonable, safe
from app.normalize import Symbol

log = logging.getLogger("snapshot")

# 因子模块最多同时打多少个外部请求。太大容易被东财限流，太小拖慢首屏。
MAX_WORKERS = 8


def _now(tz_name: str) -> datetime:
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo(tz_name))
    except Exception:  # pragma: no cover
        return datetime.now(timezone(timedelta(hours=8)))


def _scan_missing(
    raw: dict, max_depth: int = 3
) -> tuple[list[str], list[str], dict[str, str]]:
    """递归收集所有降级的因子路径，并区分两类。

    返回 (transient, structural, detail)：
      transient  —— 本次抓取失败（网络抖动、接口改名）。偶发，应重试，
                    模型必须在 data_gaps 里逐项说明并下调置信度。
      structural —— 当前数据源根本不提供该因子（如腾讯源下的资金流/公告/新闻/行业）。
                    永久事实，模型应当接受，不该每次都当成"数据出问题了"。
      两者混在一起会让提示词的置信度规则失效：腾讯源下永远有 6 项缺失，
      按"缺失>3项则置信度不得高于低"的规则，结论会永远是"低置信度"，
      反而丢失了区分度。

    必须递归：`market.indices.hs300` 这类三层嵌套的降级如果漏报，
    模型会以为大盘数据齐全，进而给出高置信度结论。

    刻意**不**把空列表当缺失：`news.items=[]` 是"近期无新闻"、
    `status.warnings=[]` 是"没有风控警告"，都是有效信息而不是数据缺口。
    K 线为空的情况在调用点显式处理。
    """
    transient: list[str] = []
    structural: list[str] = []
    detail: dict[str, str] = {}

    def walk(node, prefix: str, depth: int) -> None:
        if is_error(node):
            (structural if is_structural(node) else transient).append(prefix)
            detail[prefix] = str(node["__error__"])
            return
        if not isinstance(node, dict) or depth >= max_depth:
            return
        for k, v in node.items():
            if k in ("__error__", "__structural__", "missing", "missing_detail", "unavailable"):
                continue
            walk(v, f"{prefix}.{k}" if prefix else str(k), depth + 1)

    walk(raw, "", 0)
    return transient, structural, detail


def build_snapshot(sym: Symbol, *, include_kline_bars: int = 30) -> dict:
    """聚合一只股票的全部因子。

    include_kline_bars: 塞进快照给 LLM 看的 K 线根数。只给最近 30 根控 token，
    完整 250 根留在缓存里供前端画图/评估用。
    """
    code, mkt = sym.code, sym.market
    # 解析一次并复用：detect() 结果缓存在 SQLite，但每个因子都各自查一次纯属浪费
    provider = source.detect()

    # ---- 第一波：彼此无依赖，全部并发 ----
    wave1 = {
        "kline_hfq": lambda: quote.get_kline(code, adjust="hfq", days=250),
        "kline_raw": lambda: quote.get_kline(code, adjust="", days=120),
        "spot": lambda: fundamental.get_spot(code),
        "valuation": lambda: fundamental.get_valuation(code),
        "financial": lambda: fundamental.get_financial(code),
        "fund_flow": lambda: flow.get_fund_flow(code, mkt),
        "notices": lambda: event.get_notices(code),
        "news": lambda: news.get_news(code),
        "identity": lambda: industry.get_info(code),
    }

    with ThreadPoolExecutor(max_workers=MAX_WORKERS, thread_name_prefix="factor") as ex:
        futs = {k: ex.submit(_run, fn, k) for k, fn in wave1.items()}
        raw = {k: f.result() for k, f in futs.items()}

    # 大盘因子单独一路：与个股无关，内部已并发过指数，这里串行调用即可
    raw["market"] = _run(market.market_factors, "market")

    kline_hfq = raw["kline_hfq"] if isinstance(raw["kline_hfq"], list) else []
    kline_raw = raw["kline_raw"] if isinstance(raw["kline_raw"], list) else []

    technical = quote.tech_factors(kline_hfq)
    spot = raw["spot"]
    identity = raw["identity"]

    # 腾讯 K 线不含换手率/振幅列（东财含），但实时行情里有当日值 —— 回填，
    # 否则 LLM 会看到 None 并把它当成"数据缺失"，其实只是字段在另一处。
    if (isinstance(technical, dict) and not is_error(technical)
            and isinstance(spot, dict) and spot.get("price") is not None):
        for key in ("turnover_pct", "amplitude_pct"):
            if technical.get(key) is None and spot.get(key) is not None:
                technical[key] = spot[key]

    name = None
    if isinstance(identity, dict) and identity.get("name"):
        name = identity["name"]
    if not name and isinstance(spot, dict):
        name = spot.get("name")

    industry_name = identity.get("industry") if isinstance(identity, dict) else None
    listing_date = identity.get("listing_date") if isinstance(identity, dict) else None

    # ---- 第二波：依赖第一波结果 ----
    industry_perf = _run(lambda: industry.get_industry_perf(industry_name), "industry_perf")
    status = event.trading_status(
        sym,
        name=name,
        spot=spot,
        tech=technical,
        listing_date=listing_date,
        market_as_of=_market_as_of(raw["market"]),
    )
    relative = industry.relative_strength(technical, industry_perf, raw["market"])

    now = _now(settings.timezone)
    as_of = None
    if isinstance(technical, dict) and technical.get("as_of"):
        as_of = technical["as_of"]
    elif kline_hfq:
        as_of = str(kline_hfq[-1]["date"])

    snap = jsonable(
        {
            "meta": {
                "symbol": sym.full,
                "code": code,
                "market": mkt,
                "generated_at": now.isoformat(timespec="seconds"),
                "as_of_date": as_of,
                "adjust": f"技术指标与验证基于{quote.adjusted_kind(provider)}；展示价格为不复权真实价",
                "data_delay": "免费行情源可能延迟 15 分钟以上，非交易所直连",
                "horizon_default": settings.horizon_days,
                "data_source": provider,
                # missing / unavailable / missing_detail 在下面扫完整棵快照后回填
                "missing": [],
                "unavailable": [],
                "missing_detail": {},
            },
            "session": raw["market"].get("session") if isinstance(raw["market"], dict) else None,
            "identity": {
                "name": name,
                "code": code,
                "symbol": sym.full,
                "industry": industry_name,
                "listing_date": listing_date,
                "total_mv_yi": identity.get("total_mv_yi") if isinstance(identity, dict) else None,
                "float_mv_yi": identity.get("float_mv_yi") if isinstance(identity, dict) else None,
            },
            "status": status,
            "price": spot,
            "technical": technical,
            "valuation": raw["valuation"],
            "fund_flow": raw["fund_flow"],
            "financial": raw["financial"],
            "industry_perf": industry_perf,
            "relative": relative,
            "market": raw["market"],
            "events": raw["notices"],
            "news": raw["news"],
            "kline_recent": kline_raw[-include_kline_bars:],
        }
    )

    # 扫的是最终快照本身（而不是中间的 raw），报出来的路径就是 LLM 看到的字段名。
    missing, unavailable, detail = _scan_missing(snap)
    # K 线不进快照正文（省 token），所以空 K 线要在这里显式补报
    if not kline_hfq:
        missing.insert(0, "kline_hfq")
        detail["kline_hfq"] = "后复权K线为空，技术指标与后续验证都无法进行"
    if not kline_raw:
        missing.insert(0, "kline_raw")
        detail["kline_raw"] = "不复权K线为空，前端无法画图"
    snap["meta"]["missing"] = missing
    snap["meta"]["unavailable"] = unavailable
    snap["meta"]["missing_detail"] = detail
    return snap


def _market_as_of(market_payload) -> str | None:
    """大盘指数的最后交易日，用作"个股是否停牌"的基准。

    拿指数而不是拿自然日当基准：春节/国庆长假全市场 K 线一起滞后 8~9 天，
    用固定天数阈值会把所有股票都误报成停牌。
    """
    if not isinstance(market_payload, dict):
        return None
    indices = market_payload.get("indices")
    if not isinstance(indices, dict):
        return None
    for key in ("hs300", "sse", "szse", "chinext"):  # 优先沪深300，其余兜底
        v = indices.get(key)
        if isinstance(v, dict) and v.get("as_of"):
            return str(v["as_of"])
    for v in indices.values():
        if isinstance(v, dict) and v.get("as_of"):
            return str(v["as_of"])
    return None


def _run(fn, name: str, retries: int = 2):
    """统一容错入口：失败降级成 __error__，不抛给编排层。"""
    try:
        return safe(fn, name, retries=retries)
    except Exception as e:  # noqa: BLE001 - 理论上 safe 已经吞掉一切
        log.exception("safe() 自身异常: %s", name)
        return error_payload(name, f"{type(e).__name__}: {e}")


def snapshot_hash(snap: dict) -> str:
    """快照指纹。同一交易日内因子没变化 -> 复用上次的 LLM 结果，省 token。

    刻意排除 generated_at / session / kline_recent 这类每次都在变但不影响判断的字段。
    """
    core = {
        "as_of": snap.get("meta", {}).get("as_of_date"),
        "technical": snap.get("technical"),
        "valuation": snap.get("valuation"),
        "fund_flow": snap.get("fund_flow"),
        "financial": snap.get("financial"),
        "relative": snap.get("relative"),
        "industry_perf": snap.get("industry_perf"),
    }
    blob = json.dumps(core, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.md5(blob.encode("utf-8")).hexdigest()


def base_close_from(snap: dict) -> float | None:
    """预测时点的后复权收盘价，验证阶段据此对齐。"""
    t = snap.get("technical")
    return t.get("close_hfq") if isinstance(t, dict) else None
