"""股票代码归一化与合法性校验。

支持输入: 600519 / sh600519 / SH600519 / 600519.SH / 600519.sh /  600519
输出统一结构，后续所有 fetcher 只吃这个结构，避免各处重复解析。
"""

from __future__ import annotations

import re
from dataclasses import dataclass


class InvalidSymbol(ValueError):
    """用户输入无法识别为 A 股代码。"""


@dataclass(frozen=True)
class Symbol:
    code: str      # 6 位纯数字，AKShare 大多数接口吃这个
    market: str    # sh / sz / bj，stock_individual_fund_flow 需要
    suffix: str    # SH / SZ / BJ
    board: str     # main_sh / main_sz / star(科创板) / chinext(创业板) / bj

    @property
    def full(self) -> str:
        return f"{self.code}.{self.suffix}"

    @property
    def is_star_or_chinext(self) -> bool:
        """科创板/创业板涨跌停幅度 20%，主板 10%。"""
        return self.board in ("star", "chinext")


def _board_of(code: str) -> str:
    if code.startswith("68"):
        return "star"
    if code.startswith("30"):
        return "chinext"
    if code.startswith("60"):
        return "main_sh"
    if code.startswith(("00", "20")):
        return "main_sz"
    return "bj"


def normalize(raw: str) -> Symbol:
    """把各种写法的 A 股代码统一成 Symbol。识别不了直接抛 InvalidSymbol。"""
    if raw is None:
        raise InvalidSymbol("代码为空")

    text = str(raw).strip()
    if not text:
        raise InvalidSymbol("代码为空")

    lowered = text.lower()

    # 600519.sh / sh600519 这类带市场前后缀的，先校验前后缀与数字不冲突
    declared = None
    m = re.match(r"^(sh|sz|bj)[.\-_]?(\d{6})$", lowered)
    if m:
        declared, digits = m.group(1), m.group(2)
    else:
        m = re.match(r"^(\d{6})[.\-_]?(sh|sz|bj)$", lowered)
        if m:
            digits, declared = m.group(1), m.group(2)
        else:
            digits = re.sub(r"\D", "", lowered)

    if len(digits) != 6:
        raise InvalidSymbol(
            f"暂只支持 6 位 A 股代码，收到: {raw!r}（港股/美股/基金/指数不在 MVP 范围）"
        )

    if digits.startswith(("60", "68", "9")):
        market, suffix = "sh", "SH"
    elif digits.startswith(("00", "30", "20")):
        market, suffix = "sz", "SZ"
    elif digits.startswith(("43", "83", "87", "88", "92")):
        market, suffix = "bj", "BJ"
    else:
        raise InvalidSymbol(
            f"无法识别市场: {raw!r}。A 股代码应以 60/68/00/30/43/83/87/92 开头"
        )

    if declared and declared != market:
        raise InvalidSymbol(
            f"代码与市场后缀冲突: {raw!r}（{digits} 属于 {suffix}，不是 {declared.upper()}）"
        )

    return Symbol(code=digits, market=market, suffix=suffix, board=_board_of(digits))


def limit_pct(sym: Symbol, is_st: bool = False, is_new_listing: bool = False) -> float:
    """涨跌停幅度（小数）。用于判断今日是否封板。

    - ST/*ST: 主板 5%；创业板/科创板 ST 仍是 20%
    - 新股上市首日: 主板 44%，创业板/科创板前 5 日不设限 —— 这类标的直接走"数据不足"分支
    """
    if is_new_listing:
        return 0.44 if not sym.is_star_or_chinext else 10.0
    if is_st and not sym.is_star_or_chinext:
        return 0.05
    return 0.20 if sym.is_star_or_chinext else 0.10
