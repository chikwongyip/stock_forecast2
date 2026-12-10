"""把预测 JSON 翻译成普通用户能看懂的话。

为什么需要这一层：`key_drivers` 原样是 `technical.bias_ma60_pct = 10.99，价格较60日均线
高出近11%` 这种写法，字段路径对普通用户是纯噪音；`expected_range_pct` 只给百分比不给
价格；`Brier` / `置信度` / `失效条件` 全是术语。

三条设计原则，都是实测逼出来的：

1. **纯确定性翻译，不再调一次 LLM。** 不额外花钱、不引入新的编造风险、结果可复现。
   `summary` / `risks` / `invalidation` 本来就是模型写的中文散文，只有字段引用需要翻译。

2. **字段解释一律以 `app/factors/*.py` 的真实算法为准，不照抄模型自己的解说。**
   实测模型会解说错：它写 `vol_ratio_5d = 0.74，成交热度略低于20日均值`，
   但 `quote.py:180-183` 的算法是「今日成交量 ÷ 前 5 日均量」，跟 20 日无关。
   照抄模型解说等于把它的错误放大给普通用户。

3. **按叶子字段名归一化查词典，不按完整路径。** 30 条真实预测里，36 个字段被写成了
   60 种路径（`price.ret_5d_pct` / `technical.ret_5d_pct` / `ret_5d_pct` 混用，
   见 status.md §二.4）。按完整路径查会漏掉 14.3% 的引用。
"""

from __future__ import annotations

import re

# 字段引用：`a.b.c = 值` 或 `裸字段名 = 值`，值可以是数字、带引号字符串或中文词
_CLAIM_RE = re.compile(
    r"\b([a-z_][a-z0-9_]*(?:\.[a-z0-9_]+)*)\s*=\s*"
    r"(-?[\d.]+|\"[^\"]*\"|'[^']*'|[^\s，,、）]+)"
)

# ---------------------------------------------------------------- 字段词典
# 叶子名 -> (中文标签, 这个指标在说什么)。解释口径对齐 app/factors/ 的实现。
FIELD_CN: dict[str, tuple[str, str]] = {
    # --- 趋势 / 均线 ---
    "ma_alignment": ("均线排列", "5日、20日、60日均线谁在上谁在下，用来看趋势方向"),
    "ma5": ("5日均线", "最近5个交易日的平均成本"),
    "ma20": ("20日均线", "最近20个交易日的平均成本，常当作月线"),
    "ma60": ("60日均线", "最近60个交易日的平均成本，常当作季线"),
    "bias_ma5_pct": ("偏离5日均线", "现价比5日均线高或低多少，看短期是否涨过头"),
    "bias_ma20_pct": ("偏离20日均线", "现价比20日均线高或低多少"),
    "bias_ma60_pct": ("偏离60日均线", "现价比60日均线高或低多少，看中期是否涨过头"),
    "macd_hist": ("MACD柱", "红柱代表多方占优、绿柱代表空方占优，数值大小代表力度"),
    "macd_dif": ("MACD快线", "短期与长期均线的差值"),
    "macd_dea": ("MACD慢线", "快线的平滑值"),
    "macd_cross": ("MACD交叉", "快线穿越慢线，金叉常被视为转强、死叉常被视为转弱"),
    # --- 动能 / 超买超卖 ---
    "rsi14": ("RSI强弱指标", "0~100，衡量最近14天涨跌力度，越高越接近「涨过头」"),
    "up_down_streak_days": ("连涨连跌天数", "正数是连涨几天，负数是连跌几天"),
    # --- 涨跌幅 ---
    "pct_chg": ("今日涨跌幅", "今天相对昨天收盘涨了或跌了多少"),
    "ret_1d_pct": ("最近1日涨跌", "1个交易日的涨跌幅"),
    "ret_5d_pct": ("最近5日涨跌", "5个交易日（约一周）的累计涨跌幅"),
    "ret_20d_pct": ("最近20日涨跌", "20个交易日（约一个月）的累计涨跌幅"),
    "ret_60d_pct": ("最近60日涨跌", "60个交易日（约一个季度）的累计涨跌幅"),
    "ret_ytd_pct": ("今年以来涨跌", "从年初到现在的累计涨跌幅"),
    # --- 位置 ---
    "pos_in_range_pct": ("区间位置", "现价在这一年最低价到最高价之间的位置，0%是最低、100%是最高"),
    "pos_in_52w_range_pct": ("52周位置", "现价在过去一年最低价到最高价之间的位置"),
    "high_52w": ("一年最高价", "过去52周的最高价"),
    "low_52w": ("一年最低价", "过去52周的最低价"),
    "drawdown_from_60d_high_pct": ("距60日高点回撤", "现价比过去60天最高价低了多少"),
    "above_60d_low_pct": ("距60日低点反弹", "现价比过去60天最低价高了多少"),
    # --- 量能 ---
    "vol_ratio_5d": ("量比", "今日成交量 ÷ 前5日平均成交量，看今天是不是放量"),
    "vol_ratio": ("量比", "今日成交量相对近期平均水平的倍数"),
    "turnover_pct": ("换手率", "今天成交的股份占流通股的比例，看交易活跃度"),
    "amplitude_pct": ("振幅", "今天最高价与最低价之间的波动幅度"),
    "amount_yi": ("成交额", "今天成交多少钱，单位亿元"),
    # --- 估值 ---
    "pe_ttm": ("市盈率(PE)", "股价÷过去12个月每股利润，越低通常越「便宜」，但要和同行业比"),
    "pe_dynamic": ("动态市盈率", "按预测利润算的市盈率，利润波动大时会严重失真"),
    "pb": ("市净率(PB)", "股价÷每股净资产，低于1说明股价比账面净资产还低"),
    "pe_ttm_percentile_3y": ("市盈率3年分位", "当前PE在过去3年里的高低位置，越低说明越便宜"),
    "total_mv_yi": ("总市值", "公司全部股份按现价算值多少钱，单位亿元"),
    # --- 相对强弱 ---
    "excess_vs_hs300_1d_pct": ("1日跑赢大盘", "个股涨跌减去沪深300涨跌，正数=比大盘强"),
    "excess_vs_hs300_5d_pct": ("5日跑赢大盘", "5天里个股比沪深300多涨或少涨多少，正数=比大盘强"),
    "excess_vs_hs300_20d_pct": ("20日跑赢大盘", "20天里个股比沪深300多涨或少涨多少"),
    "excess_vs_industry_5d_pct": ("5日跑赢行业", "5天里个股比所在行业板块多涨或少涨多少"),
    # --- 数据元信息 ---
    "bars": ("K线根数", "本次计算用了多少根日K线，太少会导致指标不准"),
    "close_hfq": ("复权收盘价", "计算指标用的价格，已消除分红送股造成的跳空，可能和盘口显示的价格不同"),
    "kline_as_of": ("K线截止日", "行情数据更新到哪一天"),
    "kline_stale_days": ("K线滞后天数", "行情数据落后了几个交易日，0表示最新"),
    "industry": ("所属行业", "这只股票属于哪个行业板块"),
    "price": ("现价", "最新成交价"),
}

_NULL_TEXT = "这项数据当前取不到"

# 这些字段只是"数据元信息"，不是行情信号：模型的重点全在后面的转折里，
# 实测原文如 `technical.bars = 250，K线数据充足，但 valuation.pe_ttm_percentile_3y = null`，
# 丢掉尾巴就只剩"用了250根K线"这种废话，所以强制保留尾巴。
_META_FIELDS = {
    "bars", "kline_as_of", "kline_stale_days", "industry", "close_hfq",
    "as_of", "name", "code", "symbol",
}

# ---------------------------------------------------------------- 散文去术语
# 模型在 summary / invalidation / scenario 里也会直接写字段名和缩写
# （实测出现：跌破MA5、RSI14下穿55、vol_ratio≥1.5、ret_5d_pct转正、锚定beta、PB 0.86）。
# 替换表的基础部分由 FIELD_CN 自动生成，避免两处维护、新增字段自动生效。
_JARGON_EXTRA = {
    "MA5": "5日均线", "MA20": "20日均线", "MA60": "60日均线",
    "RSI14": "RSI强弱指标", "RSI": "RSI强弱指标",
    "PE TTM": "市盈率", "PE_TTM": "市盈率", "PE": "市盈率",
    "PB": "市净率",
    # "MACD DIF" 必须整条替换：只替换 DIF 会拼出"MACD MACD快线"
    "MACD DIF": "MACD快线", "MACD DEA": "MACD慢线",
    "DIF": "MACD快线", "DEA": "MACD慢线",
    # 注意 beta 译作"整体涨跌"而非"板块整体涨跌"：模型常写"板块beta"，
    # 若译文自带"板块"会拼成"板块板块整体涨跌"
    "beta": "整体涨跌", "Beta": "整体涨跌",
    "alpha": "独立表现", "Alpha": "独立表现",
    "kline_recent": "近期K线",
    # market 块里的指数引用（实测模型会写 market.indices.chinext.ret_5d_pct）
    "indices.": "", "chinext": "创业板指", "hs300": "沪深300",
    "sse": "上证指数", "szse": "深证成指", "kcb": "科创50",
    # 先把块前缀去掉，剩下的叶子名再由词典接手
    "technical.": "", "valuation.": "", "price.": "", "relative.": "",
    "identity.": "", "status.": "", "market.": "",
}

# 过于通用、且模型会用英文写的字段（实测出现过 "current price"），
# 进替换表会把英文句子搅成中英混排，所以排除；它们仍可作为标签使用。
_JARGON_SKIP = {"price", "name", "code", "symbol", "as_of"}


def _build_jargon() -> list[tuple[str, str]]:
    t = {leaf: cn[0] for leaf, cn in FIELD_CN.items() if leaf not in _JARGON_SKIP}
    t.update(_JARGON_EXTRA)
    # 长的先替换：否则 "pe_ttm" 会先吃掉 "pe_ttm_percentile_3y" 的前半段
    return sorted(t.items(), key=lambda kv: -len(kv[0]))


_JARGON = _build_jargon()
_DOTTED_RE = re.compile(r"\b([a-z_][a-z0-9_]*(?:\.[a-z0-9_]+)+)\b")
# 通配写法，如 `excess_vs_industry_*`
_WILDCARD_RE = re.compile(r"\b[a-z_][a-z0-9_]*(?:\.[a-z0-9_]+)*_\*")


def dejargon(text: str) -> str:
    """把散文里的字段名与缩写换成中文；数字和模型自己的分析原样保留。

    只做词面替换，不改写句子——改写需要再调一次 LLM，那就重新引入了编造风险。
    """
    if not text:
        return text
    # 先处理通配与不完整写法（实测模型会写 `excess_vs_industry_*`、
    # `excess_vs_industry系列字段`）。必须放在词典替换之前。
    out = _WILDCARD_RE.sub("相关字段", text)
    out = re.sub(r"\bexcess_vs_industry[a-z0-9_]*", "相对行业涨跌", out)
    out = re.sub(r"\bexcess_vs_hs300[a-z0-9_]*", "相对大盘涨跌", out)

    # 整词替换，不做子串替换：否则 `excess_vs_industry系列` 里的 "industry"
    # 会被单独换掉，拼出 "excess_vs_所属行业系列" 这种中英混排。
    # 以 "." 结尾的键是块前缀（technical. / price. …），只在路径里出现，直接替换。
    for src, dst in _JARGON:
        if src not in out:
            continue
        if src.endswith("."):
            out = out.replace(src, dst)
        else:
            out = re.sub(rf"(?<![a-z0-9_]){re.escape(src)}(?![a-z0-9_])", dst, out)

    def _sub(m: re.Match) -> str:
        path = m.group(1)
        lab = label_of(path)
        # label_of 查不到时返回叶子名本身，此时保持原样，不编造译名
        return lab if lab != path.split(".")[-1] else m.group(0)

    out = _DOTTED_RE.sub(_sub, out)
    # 模型会在散文里直接写 `xxx = null` / `xxx字段为null`，对普通用户没有意义
    out = re.sub(r"(?:=\s*|为\s*|是\s*)(?:null|None|N/A)\b", "取不到", out)
    # 字段名已翻成中文后，残留的 "=" 读起来像代码：「K线滞后天数 = 1」→「…为 1」。
    # 只在等号左边是中文字符时替换，避免动到纯英文/数学表达式。
    return re.sub(r"(?<=[一-龥])\s*=\s*", " 为 ", out)


# ---------------------------------------------------------------- 数值解读
def _pct(v: float, digits: int = 2) -> str:
    return f"{'+' if v > 0 else ''}{v:.{digits}f}%"


def _ret(n: str, v: float) -> str:
    if abs(v) < 0.5:
        return f"最近{n}基本走平（{v:+.2f}%）"
    verb = "涨" if v > 0 else "跌"
    size = "大幅" if abs(v) >= 10 else "明显" if abs(v) >= 5 else "小幅" if abs(v) < 2 else ""
    return f"最近{n}{size}{verb}了 {abs(v):.2f}%"


def _excess(v: float) -> str:
    a = abs(v)
    if a < 1:
        return f"和大盘走势差不多（相差 {v:+.2f} 个百分点）"
    deg = "明显" if a >= 5 else "一定程度"
    return f"{deg}{'强于' if v > 0 else '弱于'}大盘（相差 {a:.2f} 个百分点）"


def _pos(v: float) -> str:
    if v >= 90:
        return f"已在一年最高价附近（{v:.1f}% 位置），往上空间可能有限"
    if v >= 70:
        return f"处于一年区间的高位（{v:.1f}% 位置）"
    if v > 30:
        return f"处于一年区间的中间位置（{v:.1f}%）"
    if v > 10:
        return f"处于一年区间的低位（{v:.1f}% 位置）"
    return f"已在一年最低价附近（{v:.1f}% 位置）"


def _bias(v: float) -> str:
    a = abs(v)
    where = "高于" if v > 0 else "低于"
    if a < 2:
        return f"基本贴着均线（{where} {a:.2f}%）"
    deg = "严重偏离，回归均线的压力较大" if a >= 20 else "偏离较大" if a >= 10 else "有一定偏离"
    return f"{where}均线 {a:.2f}%，{deg}"


def _rsi(v: float) -> str:
    if v >= 80:
        return f"{v:.1f}，严重超买，短期涨过头了，回调风险大"
    if v >= 70:
        return f"{v:.1f}，超买区，短期涨幅偏大"
    if v >= 55:
        return f"{v:.1f}，偏强但还没到超买"
    if v > 45:
        return f"{v:.1f}，多空力量接近均衡"
    if v > 30:
        return f"{v:.1f}，偏弱"
    if v >= 20:
        return f"{v:.1f}，超卖区，可能跌过头了"
    return f"{v:.1f}，严重超卖"


def _vol(v: float) -> str:
    if v >= 2:
        return f"今日成交量是前5日平均的 {v:.2f} 倍，明显放量"
    if v >= 1.3:
        return f"今日成交量是前5日平均的 {v:.2f} 倍，温和放量"
    if v > 0.8:
        return f"成交量与近期平均水平相当（{v:.2f} 倍）"
    if v > 0.5:
        return f"成交量只有前5日平均的 {v:.0%}，缩量，买盘不积极"
    return f"成交量仅为前5日平均的 {v:.0%}，严重缩量"


def _macd_hist(v: float) -> str:
    side = "红柱，多方占优" if v > 0 else "绿柱，空方占优" if v < 0 else "柱体为零，多空均衡"
    return f"{side}（数值 {v:+.4f}）"


def _align(v: str) -> str:
    return {
        "多头排列": "5日>20日>60日均线依次向上，通常代表趋势偏强",
        "空头排列": "5日<20日<60日均线依次向下，通常代表趋势偏弱",
        "纠缠": "均线交织在一起，趋势方向不明朗",
    }.get(str(v).strip(), str(v))


def _streak(v: int) -> str:
    v = int(v)
    if v == 0:
        return "今天与昨天收盘持平"
    return f"已连{'涨' if v > 0 else '跌'} {abs(v)} 天"


def _pe(v: float) -> str:
    if v <= 0:
        return f"{v:.2f}，为负说明公司过去12个月是亏损的，市盈率此时没有参考意义"
    if v > 300:
        return f"{v:.1f}，高得离谱，通常意味着利润极小或数据失真，参考价值有限"
    band = "偏低" if v < 15 else "中等" if v < 35 else "偏高"
    return f"{v:.2f} 倍，{band}（但要和同行业公司比才有意义）"


def _pb(v: float) -> str:
    if v <= 0:
        return f"{v:.2f}，为负说明净资产为负"
    if v < 1:
        return f"{v:.2f} 倍，低于1，即股价比公司账面净资产还低"
    return f"{v:.2f} 倍"


def _dd(v: float) -> str:
    return f"比过去60天最高价低了 {abs(v):.2f}%（深度回调）" if v <= -20 \
        else f"比过去60天最高价低了 {abs(v):.2f}%"


# 叶子名 -> 解读函数。不在表里、且未命中上面任何规则的字段，
# interpret() 返回 None，由 humanize_claim 退回「中文标签：原始值」，不编造解读。
_INTERP = {
    "rsi14": _rsi, "vol_ratio_5d": _vol, "vol_ratio": _vol,
    "macd_hist": _macd_hist, "ma_alignment": _align, "macd_cross": str,
    "up_down_streak_days": _streak,
    "bias_ma5_pct": _bias, "bias_ma20_pct": _bias, "bias_ma60_pct": _bias,
    "pos_in_range_pct": _pos, "pos_in_52w_range_pct": _pos,
    "drawdown_from_60d_high_pct": _dd,
    "pe_ttm": _pe, "pe_dynamic": _pe, "pb": _pb,
}


def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def interpret(leaf: str, raw) -> str | None:
    """把一个字段值翻译成人话。无法解读时返回 None，由调用方退回原始展示。"""
    leaf = leaf.split(".")[-1].split("[")[0]
    s = str(raw).strip().strip("\"'")
    if s.lower() in {"null", "none", "n/a", "nan", ""}:
        return _NULL_TEXT

    # 涨跌幅类
    if leaf.startswith("ret_") and leaf.endswith("_pct"):
        v = _num(s)
        if v is None:
            return None
        n = {"1d": "1天", "5d": "5天（约一周）", "20d": "20天（约一个月）",
             "60d": "60天（约一个季度）", "ytd": "今年以来"}.get(leaf[4:-4], leaf[4:-4])
        return _ret(n, v)
    if leaf.startswith("excess_vs_"):
        v = _num(s)
        return _excess(v) if v is not None else None
    if leaf in {"pct_chg", "amplitude_pct", "turnover_pct"}:
        v = _num(s)
        if v is None:
            return None
        # 不要再拼标签：调用方已经输出「标签：解读」，重复拼会变成
        # "换手率：换手率 0.41%"
        return f"{v:+.2f}%" if leaf == "pct_chg" else f"{v:.2f}%"
    if leaf in {"ma5", "ma20", "ma60", "high_52w", "low_52w", "price", "close_hfq"}:
        v = _num(s)
        return f"{v:.2f} 元" if v is not None else None
    if leaf in {"total_mv_yi", "amount_yi"}:
        v = _num(s)
        return f"{v:,.2f} 亿元" if v is not None else None
    if leaf == "bars":
        v = _num(s)
        return None if v is None else f"用了 {int(v)} 根日K线计算"
    if leaf == "kline_stale_days":
        v = _num(s)
        return None if v is None else ("数据是最新的" if v == 0 else f"数据落后 {int(v)} 个交易日")

    fn = _INTERP.get(leaf)
    if fn:
        v = _num(s)
        try:
            return fn(v if v is not None else s)
        except (TypeError, ValueError):
            return fn(s)
    return None


def label_of(path: str) -> str:
    """字段路径 -> 中文标签。查不到就用末段原名，不编造。"""
    leaf = path.split(".")[-1].split("[")[0]
    return FIELD_CN.get(leaf, (leaf, ""))[0]


def glossary_for(texts: list[str]) -> list[str]:
    """本次预测**实际引用到**的指标各是什么意思。

    只解释用到的那几个，不是把整张词典倒给用户——普通用户看到 RSI/MACD/量比
    这些词时，需要的是"就这一条里它指什么"，不是一份术语大全。
    数据来自 FIELD_CN 的解释位，与 label 同源，不会两处失配。
    """
    out: dict[str, str] = {}
    for t in texts or []:
        for m in _CLAIM_RE.finditer(t):
            leaf = m.group(1).split(".")[-1].split("[")[0]
            entry = FIELD_CN.get(leaf)
            if entry and entry[1]:
                out.setdefault(entry[0], entry[1])
    return [f"{k}：{v}" for k, v in out.items()]


def humanize_claim(text: str, *, keep_tail: bool = False) -> dict:
    """把一条 key_driver / risk 翻译成人话。返回 {plain, label, raw}。

    **默认丢弃模型在 `字段=值` 之后自己写的那段解说**（`keep_tail=False`）。
    实测 30 条预测里那段解说绝大多数只是把数值换句话再说一遍，对普通用户是纯冗余；
    更糟的是它**会算错** —— 例如模型写「vol_ratio_5d = 0.74，成交热度略低于20日均值」，
    而 `quote.py:180-183` 的算法是「今日量 ÷ 前5日均量」，跟 20 日毫无关系。
    照抄等于把模型的错误原样放大给普通用户。

    只有在我们**给不出**确定性解读时（字段不在词典里、值无法解析），
    才退回保留原文，宁可用模型的解说也不要什么都不说。
    专业版可传 keep_tail=True 拿到完整原文。
    """
    ms = list(_CLAIM_RE.finditer(text))
    if not ms:
        return {"plain": dejargon(text.strip()), "label": None,
                "raw": text.strip(), "null": False}

    # 一句话里可能有多个字段引用，实测有这种复合句：
    #   `technical.bars = 250，K线数据充足，但 valuation.pe_ttm_percentile_3y = null`
    # 只取第一个会抓到"用了250根K线"这种废话，真正的重点在后半句。
    # 规则：优先取**非元数据**的那个引用；全是元数据才用第一个。
    parsed = [(m, m.group(1), m.group(2).strip("\"'")) for m in ms]
    primary = next(
        (p for p in parsed if p[1].split(".")[-1].split("[")[0] not in _META_FIELDS),
        parsed[0],
    )
    m, path, raw_val = primary
    leaf = path.split(".")[-1].split("[")[0]
    label = label_of(path)
    reading = interpret(path, raw_val)
    is_null = any(interpret(p_, v_) == _NULL_TEXT for _, p_, v_ in parsed)
    # 值后面常紧跟中文右括号（原文形如 `（identity.industry = null），无法…`），
    # 不一起剥掉就会输出"取不到，），无法…"这种断句
    tail = text[m.end():].lstrip("，,、 ）)：:").strip()

    # 元数据字段、或值为空的字段，本身不携带方向性信息，
    # 模型的重点全在后面的转折里，所以强制保留尾巴。
    keep = keep_tail or leaf in _META_FIELDS or is_null

    if reading:
        plain = f"{label}：{reading}"
        if keep and tail:
            plain = f"{plain}，{dejargon(tail)}"
    else:
        # 给不出可靠解读，保留模型原文，但至少把字段名换成中文标签
        plain = f"{label}：{raw_val}" + (f"，{dejargon(tail)}" if tail else "")
    return {"plain": plain, "label": label, "raw": text.strip(), "null": is_null}


# 数据盲区类表述的关键词。用于把「看不到资金流/公告」这类话从"风险"里摘出去，
# 归到「当前看不到的重要信息」，避免同一件事在三个地方重复出现。
_GAP_WORDS = ("资金流", "财务", "公告", "新闻", "行业", "数据源", "缺乏", "缺失", "无法验证")


def is_data_gap(text: str) -> bool:
    """这条 risk / data_gap 讲的是数据缺失，而不是这只股票本身的风险？"""
    return sum(1 for w in _GAP_WORDS if w in text) >= 2


def _confidence_word(c: str | None, prob: float) -> str:
    """置信度 + 概率离 0.5 多远 -> 人话的「把握」表述。

    刻意不把 prob_up 说成客观概率：它是模型的主观估计，
    且本项目已实测模型在数据缺失时会把概率压在 0.5 附近（status.md §二.2）。
    """
    edge = abs(prob - 0.5)
    if c == "高" and edge >= 0.15:
        return "把握相对较大"
    if c == "低" or edge < 0.05:
        return "把握很小，基本等于猜"
    if c == "高" or edge >= 0.25:
        return "把握中等偏上"
    return "把握中等"


def price_window(expected_range_pct, base_price) -> str:
    """把百分比区间换算成用户真正关心的价格区间。"""
    if not expected_range_pct or len(expected_range_pct) != 2 or not base_price:
        return "未给出"
    lo, hi = expected_range_pct
    p = float(base_price)
    a, b = p * (1 + float(lo) / 100), p * (1 + float(hi) / 100)
    return f"{min(a, b):.2f} ~ {max(a, b):.2f} 元"


def plain_prediction(
    payload: dict,
    snapshot: dict | None = None,
    *,
    symbol: str | None = None,
    name: str | None = None,
    as_of: str | None = None,
    base_close: float | None = None,
    outcome: dict | None = None,
) -> dict:
    """整条预测 -> 普通用户视角的结构化人话版本。"""
    snap = snapshot or {}
    price = (snap.get("price") or {}) if isinstance(snap.get("price"), dict) else {}
    meta = (snap.get("meta") or {}) if isinstance(snap.get("meta"), dict) else {}
    ident = (snap.get("identity") or {}) if isinstance(snap.get("identity"), dict) else {}

    # 展示价用不复权的真实成交价（用户看得懂的那个），缺失才退回 base_close
    cur = _num(price.get("price")) or _num(base_close)
    prob = _num(payload.get("prob_up"))
    prob = 0.5 if prob is None else prob
    direction = payload.get("direction") or "震荡"
    horizon = payload.get("horizon_days") or 5

    dir_word = {"看涨": "偏向上涨", "看跌": "偏向下跌"}.get(direction, "方向不明、以震荡为主")
    grasp = _confidence_word(payload.get("confidence"), prob)

    headline = (
        f"未来 {horizon} 个交易日{dir_word}，模型估计上涨可能性约 {prob:.0%}，{grasp}。"
    )

    # 模型常把"数据看不到"混进 key_drivers / risks 里。这类话不是这只股票的风险，
    # 而是我们自己的盲区，统一摘到「当前看不到的重要信息」，否则同一件事出现三遍。
    why, worry, gap_texts = [], [], []

    def route(text: str, bucket: list[str]) -> None:
        h = humanize_claim(text)
        # 引用的字段值是空的、或整句在讲数据缺失 → 这是**我们的**盲区，
        # 不是这只股票的风险，归到「当前看不到的重要信息」
        (gap_texts if (h["null"] or is_data_gap(text)) else bucket).append(h["plain"])

    for t in payload.get("key_drivers") or []:
        route(t, why)
    for t in payload.get("risks") or []:
        route(t, worry)

    # 数据盲区：把 unavailable 的技术名翻成用户能懂的话
    unavail = meta.get("unavailable") or []
    blind = {
        "fund_flow": "看不到主力资金进出",
        "financial": "看不到财报质量（ROE、营收利润增速、毛利率）",
        "industry_perf": "看不到同行业其它公司的表现，分不清是它自己强还是整个板块在涨",
        "events": "看不到公司公告（业绩预告、股东减持、被立案等都可能影响股价）",
        "news": "看不到相关新闻和舆论",
        "market.breadth": "看不到全市场涨跌家数，市场情绪只能靠指数推断",
        "valuation.pe_ttm_percentile_3y": "看不到市盈率在过去3年中的高低位置",
    }
    blind_spots = [blind[u] for u in unavail if u in blind]
    model_gaps = [dejargon(g) for g in (payload.get("data_gaps") or []) if g] + gap_texts
    if not blind_spots:
        # 结构化盲区为空（例如境内满血 akshare、什么都不缺），
        # 这时模型自己声明的缺口是唯一信息源，全部保留。
        blind_spots = list(dict.fromkeys(model_gaps))
    else:
        # 结构化清单已覆盖那 6~7 大类，模型散文多半是换句话重复（还可能说错），
        # 只保留它提到的、清单里没有的**具体字段级**缺口（如"市盈率3年分位"）。
        covered = ("资金流", "财务", "行业", "公告", "新闻", "涨跌家数")
        blind_spots += list(dict.fromkeys(
            g for g in model_gaps if not any(c in g for c in covered)
        ))

    out: dict = {
        "标题": f"{name or ident.get('name') or ''}{('（' + symbol + '）') if symbol else ''}".strip()
                or (symbol or "该股票"),
        "基准日": as_of or meta.get("as_of_date"),
        "一句话结论": headline,
        "现价": f"{cur:.2f} 元" if cur else "未取到",
        "预计价格区间": price_window(payload.get("expected_range_pct"), cur),
        "模型摘要": dejargon(payload.get("summary") or ""),
        "支持这个判断的理由": why,
        "需要担心的地方": worry,
        "判断失效的条件": dejargon(payload.get("invalidation") or ""),
        "如果走强的情形": dejargon(payload.get("scenario_bull") or ""),
        "如果走弱的情形": dejargon(payload.get("scenario_bear") or ""),
        "当前看不到的重要信息": blind_spots,
        "指标小词典": glossary_for(
            (payload.get("key_drivers") or []) + (payload.get("risks") or [])
        ),
        "把握程度": grasp,
        "上涨可能性": f"{prob:.0%}",
        "免责": payload.get("disclaimer") or "",
    }

    if outcome and _num(outcome.get("actual_ret_pct")) is not None:
        hit = outcome.get("hit")
        out["事后验证"] = {
            "结算日": outcome.get("settle_date"),
            "实际涨跌": _pct(float(outcome["actual_ret_pct"])),
            "方向": "猜对了" if hit else "猜错了",
            "说明": (
                "这里的「猜对/猜错」只看方向，不代表能赚钱——"
                "涨跌幅、手续费、买卖时点都会影响真实结果。"
            ),
        }
    else:
        out["事后验证"] = f"还没有结果，要等 {horizon} 个交易日后由系统自动核对。"

    return out


def render_text(p: dict) -> str:
    """人话版 -> 终端/纯文本可直接阅读的版本。"""
    L: list[str] = []
    bar = "─" * 46
    L.append(bar)
    L.append(f"  {p['标题']}")
    L.append(f"  数据基准日：{p['基准日'] or '—'}    现价：{p['现价']}")
    L.append(bar)
    L.append("")
    L.append(f"【结论】{p['一句话结论']}")
    L.append("")
    L.append(f"【价格可能落在】{p['预计价格区间']}")
    if p["模型摘要"]:
        L.append("")
        L.append(f"【模型怎么说】{p['模型摘要']}")

    def block(title: str, items: list[str]):
        if not items:
            return
        L.append("")
        L.append(f"【{title}】")
        for i, x in enumerate(items, 1):
            L.append(f"  {i}. {x}")

    block("支持这个判断的理由", p["支持这个判断的理由"])
    block("需要担心的地方", p["需要担心的地方"])

    if p["判断失效的条件"]:
        L.append("")
        L.append(f"【什么情况下这个判断就算错了】{p['判断失效的条件']}")
    if p["如果走强的情形"] or p["如果走弱的情形"]:
        L.append("")
        L.append("【两种可能的情形】")
        if p["如果走强的情形"]:
            L.append(f"  · 走强：{p['如果走强的情形']}")
        if p["如果走弱的情形"]:
            L.append(f"  · 走弱：{p['如果走弱的情形']}")
    block("当前看不到的重要信息", p["当前看不到的重要信息"])
    block("上面这些指标是什么意思", p.get("指标小词典") or [])

    v = p["事后验证"]
    L.append("")
    if isinstance(v, dict):
        L.append(f"【事后验证】{v['结算日']} 实际{v['实际涨跌']} → {v['方向']}")
        L.append(f"  {v['说明']}")
    else:
        L.append(f"【事后验证】{v}")

    L.append("")
    L.append(bar)
    L.append("  ⚠ " + (p["免责"] or "本内容仅为数据整理，不构成任何投资建议。"))
    L.append("  ⚠ 「上涨可能性 XX%」是模型的主观估计，不是统计意义上的概率。")
    L.append("    LLM 预测股价方向的能力尚未被证实，请独立判断、自担风险。")
    L.append(bar)
    return "\n".join(L)
