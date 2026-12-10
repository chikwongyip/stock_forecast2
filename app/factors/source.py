"""数据源选择：akshare（东财系，境内网络）vs tencent（境外网络可用）。

背景：东方财富 push2/push2his API 对境外和机房 IP 做地域封锁，
AKShare 的 A 股数据几乎全依赖它，所以在境外会整层失效。腾讯不封锁。

设计成 **自动探测 + 可强制覆盖**：
- `DATA_SOURCE=auto`（默认）：启动后首次取数时探一次东财连通性，结果缓存 30 分钟。
  这样同一份代码在境内服务器上是满血 28 因子，在境外自动降级到腾讯子集。
- `DATA_SOURCE=akshare|tencent`：强制指定，跳过探测。

同时维护一份**结构性缺失清单**：某些因子在腾讯源下根本不存在
（资金流/公告/新闻/行业），这和"抓取失败"必须区分开 ——
前者是永久性的、应该让模型知道并接受，后者是偶发的、应该重试并下调置信度。
"""

from __future__ import annotations

import logging

import requests

from app import db
from app.config import settings

log = logging.getLogger("source")

AKSHARE = "akshare"
TENCENT = "tencent"

_DETECT_KEY = "source:detect"
_DETECT_TTL = 1800
_PROBE_URL = "https://push2.eastmoney.com/api/qt/stock/get?secid=1.600519&fields=f43"

# 腾讯源下**结构性不存在**的因子：键 = 快照里的字段路径，值 = 给 LLM 看的原因
TENCENT_GAPS: dict[str, str] = {
    "fund_flow": "资金流（主力/超大单净流入）为东方财富专有口径，腾讯不提供",
    "events": "公司公告列表东财专有，腾讯不提供；无法获知业绩预告/减持/立案等硬事件",
    "news": "个股新闻舆情东财专有，腾讯不提供；无法判断近期舆论倾向",
    "industry_perf": "行业板块行情与个股超额收益东财专有，腾讯不提供；无法剥离板块 beta",
    "financial": "ROE/营收净利同比/毛利率等财务质量指标乐咕专有，腾讯只给 PE/PB 估值",
    "market.breadth": "全市场涨跌家数与涨停跌停数（乐咕口径）腾讯不提供，市场情绪只能靠指数与成交额判断",
    "valuation.pe_ttm_percentile_3y": "PE 历史分位需要长历史估值序列（乐咕），腾讯只提供当日 PE-TTM",
}


def gap_error(name: str, key: str) -> dict:
    """把 TENCENT_GAPS 的一条包装成**结构性**降级标记（区别于偶发抓取失败）。"""
    from app.factors.base import error_payload

    return error_payload(name, TENCENT_GAPS[key], structural=True)


def _probe_eastmoney() -> bool:
    """探测东财 API 是否可达。地域封锁的表现是 TCP/TLS 通、但请求发完后空响应或 502。"""
    try:
        resp = requests.get(
            _PROBE_URL,
            timeout=6,
            headers={"User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"},
        )
    except requests.RequestException as e:
        log.info("东财探测失败(%s)，改用腾讯数据源", type(e).__name__)
        return False
    if resp.status_code != 200:
        log.info("东财探测返回 HTTP %s，改用腾讯数据源", resp.status_code)
        return False
    body = (resp.text or "").strip()
    # 被地域封锁时会是空串；正常时是 {"rc":0,...,"data":{...}}
    if not body.startswith("{") or '"data"' not in body:
        log.info("东财探测响应异常(%r)，改用腾讯数据源", body[:60])
        return False
    return True


def detect() -> str:
    """返回当前应该使用的数据源名称。结果缓存 30 分钟。"""
    cfg = (settings.data_source or "auto").strip().lower()
    if cfg in (AKSHARE, TENCENT):
        return cfg
    if cfg not in ("", "auto"):
        log.warning("未知的 DATA_SOURCE=%r，按 auto 处理", settings.data_source)

    try:
        hit = db.cache_get(_DETECT_KEY)
    except Exception:  # noqa: BLE001
        hit = None
    if hit in (AKSHARE, TENCENT):
        return hit

    src = AKSHARE if _probe_eastmoney() else TENCENT
    try:
        db.cache_set(_DETECT_KEY, src, _DETECT_TTL, "source.detect")
    except Exception:  # noqa: BLE001
        log.warning("数据源探测结果写缓存失败（忽略）", exc_info=True)
    log.info("数据源探测结果: %s", src)
    return src


def is_tencent() -> bool:
    return detect() == TENCENT


def gaps() -> dict[str, str]:
    """当前数据源下结构性缺失的因子及原因。akshare 源下为空。"""
    return dict(TENCENT_GAPS) if is_tencent() else {}


def reset() -> None:
    """强制重新探测（改了网络环境后不用等 30 分钟）。"""
    try:
        with db.connect() as c:
            c.execute("DELETE FROM cache WHERE k=?", (_DETECT_KEY,))
    except Exception:  # noqa: BLE001
        log.warning("清除数据源探测缓存失败", exc_info=True)
