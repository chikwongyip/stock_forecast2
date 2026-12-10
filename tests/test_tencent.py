"""腾讯数据源解析器测试 —— 基于 tests/fixtures/ 下的**真实接口响应**。

为什么必须用真实响应做夹具：`qt.gtimg.cn` 返回的是 88 个 `~` 分隔的裸字段，
没有字段名，全靠下标。腾讯哪天插入或删除一个字段，所有因子会**静默错位**
（比如把 PB 当成 PE），不报错但结论全废。这组测试就是那道防线。

其中最强的交叉校验：不复权 K 线最后一根的 open/close/high/low/volume
必须与实时行情的对应字段完全相等。若 K 线列序被误读成
(date, open, high, low, close)，这条断言会立刻失败。

跑法：python -m tests.test_tencent
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="sf-tx-")
os.environ["DB_PATH"] = str(Path(_TMP) / "tx.db")
os.environ["LLM_API_KEY"] = "sk-test-dummy"
os.environ["LOG_LEVEL"] = "ERROR"

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.factors import tencent  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"

PASS, FAIL = 0, 0
FAILURES: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        FAILURES.append(f"{name}  {detail}")
        print(f"  ✗ {name}  {detail}")


def section(t: str) -> None:
    print(f"\n[{t}]")


def load(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def load_json(name: str) -> dict:
    return json.loads(load(name))


# ------------------------------------------------------------------ 行情解析

def test_parse_quotes() -> None:
    section("parse_quotes 响应切分")
    one = tencent.parse_quotes(load("tencent_quote_stock.txt"))
    check("单只解析", list(one) == ["sh600519"], str(list(one)))
    check("字段数 88", len(one["sh600519"]) == 88, str(len(one["sh600519"])))

    multi = tencent.parse_quotes(load("tencent_quote_indices.txt"))
    check("批量解析 5 个", len(multi) == 5, str(list(multi)))
    for sym in ("sh000300", "sh000001", "sz399001", "sz399006", "sz399106"):
        check(f"含 {sym}", sym in multi)

    # 无效代码返回 v_pv_none_match="1"，必须被过滤
    check("过滤 none_match",
          "pv_none_match" not in tencent.parse_quotes('v_pv_none_match="1";'))
    check("空响应返回空 dict", tencent.parse_quotes("") == {})
    check("None 响应不炸", tencent.parse_quotes(None) == {})


def test_stock_quote_fields() -> None:
    section("个股行情字段下标（腾讯若挪字段这里必炸）")
    f = tencent.parse_quotes(load("tencent_quote_stock.txt"))["sh600519"]
    q = tencent._quote_dict(f, is_index=False)

    expect = {
        "name": "贵州茅台", "code": "600519",
        "price": 1502.00, "pre_close": 1532.88, "open": 1535.00,
        "high": 1535.00, "low": 1502.00,
        "chg": -30.88, "pct_chg": -2.01,
        "volume_hand": 40335.0,
        "amount_yi": 61.14,          # 字段37=611400万 -> /1e4
        "turnover_pct": 0.32, "pe_ttm": 22.85, "pb": 6.92,
        "amplitude_pct": 2.15, "vol_ratio": 0.97,
        "float_mv_yi": 18776.23, "total_mv_yi": 18776.23,
        "limit_up_price": 1686.17, "limit_down_price": 1379.59,
        "high_52w": 1539.98, "low_52w": 1151.01,
        "quote_time": "20261208161447",
    }
    for k, v in expect.items():
        check(k, q.get(k) == v, f"got {q.get(k)!r} want {v!r}")

    # 自洽性：涨跌额与 (现价-昨收) 一致，涨跌% 与两者比值一致
    check("涨跌额自洽", abs(q["price"] - q["pre_close"] - q["chg"]) < 0.01)
    check("涨跌%自洽",
          abs(q["pct_chg"] - (q["price"] / q["pre_close"] - 1) * 100) < 0.02)
    check("最高>=现价>=最低", q["high"] >= q["price"] >= q["low"])
    check("涨停价>现价>跌停价", q["limit_up_price"] > q["price"] > q["limit_down_price"])
    # 主板涨停幅度 10%：1532.88 * 1.1 = 1686.168 ≈ 1686.17
    check("涨停价符合主板10%规则",
          abs(q["limit_up_price"] - round(q["pre_close"] * 1.1, 2)) < 0.02,
          f"{q['limit_up_price']} vs {round(q['pre_close'] * 1.1, 2)}")
    check("跌停价符合主板10%规则",
          abs(q["limit_down_price"] - round(q["pre_close"] * 0.9, 2)) < 0.02)


def test_index_quote_fields() -> None:
    section("指数行情字段下标")
    parsed = tencent.parse_quotes(load("tencent_quote_indices.txt"))
    sh = tencent._quote_dict(parsed["sh000001"], is_index=True)
    hs = tencent._quote_dict(parsed["sh000300"], is_index=True)

    check("上证指数名称", sh["name"] == "上证指数", str(sh["name"]))
    check("上证指数收盘", sh["price"] == 3639.59)
    check("上证指数涨跌%", sh["pct_chg"] == 1.08)
    check("上证成交额(亿)", sh["amount_yi"] == 7431.42, str(sh["amount_yi"]))
    check("沪深300收盘", hs["price"] == 4013.84)
    check("沪深300涨跌%", hs["pct_chg"] == 0.49)

    # 指数没有涨跌停价，腾讯给 -1，必须转成 None 而不是当成真实价格
    check("指数涨跌停价为 None", sh["limit_up_price"] is None and sh["limit_down_price"] is None)
    # 指数不该带估值字段
    check("指数不含 PE/PB", "pe_ttm" not in sh and "pb" not in sh)

    # 两市成交额 = 上证综指 + 深证综指
    sz = tencent._quote_dict(parsed["sz399106"], is_index=True)
    check("深证综指名称", sz["name"] == "深证综指", str(sz["name"]))
    total = sh["amount_yi"] + sz["amount_yi"]
    check("两市成交额在合理区间(5000~40000亿)", 5000 < total < 40000, f"{total:.1f}")
    check("深证综指不是深证成指",
          parsed["sz399106"][1] == "深证综指" and parsed["sz399001"][1] == "深证成指")


def test_us_quote_fields() -> None:
    section("美股指数字段")
    parsed = tencent.parse_quotes(load("tencent_quote_us.txt"))
    check("解析出三个美股指数", len(parsed) == 3, str(list(parsed)))
    for sym in ("usINX", "usIXIC", "usDJI"):
        check(f"含 {sym}", sym in parsed)

    f = parsed.get("usINX") or parsed.get("usDJI")
    q = tencent._quote_dict(f, is_index=True)
    check("美股有名称", bool(q["name"]), str(q["name"]))
    check("美股有现价", q["price"] is not None and q["price"] > 0)
    check("美股有涨跌%", q["pct_chg"] is not None)
    check("美股涨跌%与价格自洽",
          abs(q["pct_chg"] - (q["price"] / q["pre_close"] - 1) * 100) < 0.02,
          f"{q['pct_chg']} vs {q['price']}/{q['pre_close']}")


# ------------------------------------------------------------------ K 线解析

def test_parse_kline() -> None:
    section("parse_kline K线解析")
    hfq = tencent.parse_kline(load_json("tencent_kline_hfq.json"), "sh600519", "hfq", 40)
    qfq = tencent.parse_kline(load_json("tencent_kline_qfq.json"), "sh600519", "qfq", 40)
    raw = tencent.parse_kline(load_json("tencent_kline_raw.json"), "sh600519", "", 10)

    check("hfq 有数据", len(hfq) > 30, str(len(hfq)))
    check("qfq 有数据", len(qfq) > 30, str(len(qfq)))
    check("raw 有数据", len(raw) >= 5, str(len(raw)))
    check("count 截断生效(hfq<=40)", len(hfq) <= 40)
    # qfq/hfq 会比请求数多返回一根（多一个前导日），必须被 count 截掉，
    # 否则 tech_factors 的窗口会比预期长一根
    check("count 截断生效(qfq<=40)", len(qfq) <= 40, str(len(qfq)))
    check("count 截断生效(raw<=10)", len(raw) <= 10)
    check("列名与 akshare 路径一致",
          set(hfq[0]) == {"date", "open", "close", "high", "low", "volume"}, str(list(hfq[0])))

    for label, rows in (("hfq", hfq), ("qfq", qfq), ("raw", raw)):
        dates = [r["date"] for r in rows]
        check(f"{label} 日期升序", dates == sorted(dates))
        check(f"{label} 日期无重复", len(set(dates)) == len(dates))
        check(f"{label} 日期格式 YYYY-MM-DD",
              all(len(d) == 10 and d[4] == "-" for d in dates), dates[0])
        bad = [r for r in rows
               if r["high"] < max(r["open"], r["close"]) - 1e-6
               or r["low"] > min(r["open"], r["close"]) + 1e-6]
        check(f"{label} OHLC 关系成立(high>=max(o,c), low<=min(o,c))", not bad, str(bad[:2]))
        check(f"{label} 成交量为正", all((r["volume"] or 0) > 0 for r in rows))
        check(f"{label} 无 NaN", all(v is None or v == v
                                    for r in rows for v in r.values() if isinstance(v, float)))

    # 最强交叉校验：不复权K线最后一根必须与实时行情逐项相等。
    # 若把列序误读成 (open, high, low, close)，这条会立刻失败。
    q = tencent._quote_dict(
        tencent.parse_quotes(load("tencent_quote_stock.txt"))["sh600519"], is_index=False)
    last = raw[-1]
    check("K线末日 == 行情日期", last["date"] == "2026-12-08", last["date"])
    check("K线收盘 == 行情现价", last["close"] == q["price"], f"{last['close']} vs {q['price']}")
    check("K线开盘 == 行情今开", last["open"] == q["open"], f"{last['open']} vs {q['open']}")
    check("K线最高 == 行情最高", last["high"] == q["high"], f"{last['high']} vs {q['high']}")
    check("K线最低 == 行情最低", last["low"] == q["low"], f"{last['low']} vs {q['low']}")
    check("K线成交量 == 行情成交量(手)",
          last["volume"] == q["volume_hand"], f"{last['volume']} vs {q['volume_hand']}")

    # 后复权价必须 >= 不复权价（茅台长期分红，hfq 会把历史抬高）
    check("hfq 收盘显著高于不复权收盘", hfq[-1]["close"] > last["close"] * 2,
          f"hfq={hfq[-1]['close']} raw={last['close']}")

    # 错误处理
    for label, payload in [
        ("code 非 0", {"code": 11, "msg": "bad"}),
        ("缺 data 节点", {"code": 0, "data": {}}),
        ("symbol 不匹配", {"code": 0, "data": {"sz000001": {"day": []}}}),
    ]:
        try:
            tencent.parse_kline(payload, "sh600519", "hfq")
            check(f"parse_kline 拒绝{label}", False, "应当抛 TencentError")
        except tencent.TencentError:
            check(f"parse_kline 拒绝{label}", True)
    check("空 day 数组返回 []",
          tencent.parse_kline({"code": 0, "data": {"sh600519": {"day": []}}}, "sh600519") == [])


# ------------------------------------------------------------------ 市场状态

def test_parse_market_stat() -> None:
    section("parse_market_stat 开闭市状态")
    ms = tencent.parse_market_stat(load("tencent_marketstat.txt"))
    for mkt in ("SH", "SZ", "KCB", "HK", "US"):
        check(f"含 {mkt}", mkt in ms, str(list(ms)))
    check("状态是 [state, 中文] 二元组",
          all(isinstance(v, list) and len(v) == 2 for k, v in ms.items() if k != "_as_of"))
    check("SH 状态可识别", ms["SH"][0] in ("open", "close"), str(ms["SH"]))
    check("带中文描述", bool(ms["SH"][1]), str(ms["SH"]))
    check("含时间戳", "_as_of" in ms and len(ms["_as_of"][0]) >= 10, str(ms.get("_as_of")))

    for label, text in [("空串", ""), ("无匹配", "garbage"), ("无分隔字段", 'v_marketStat="x"')]:
        try:
            tencent.parse_market_stat(text)
            check(f"marketStat 拒绝{label}", False, "应当抛 TencentError")
        except tencent.TencentError:
            check(f"marketStat 拒绝{label}", True)


def test_adjust_choice() -> None:
    """为什么腾讯源必须用 qfq 而不是 hfq —— 用真实夹具证明。

    论证链：
      1. qfq/raw 比值在整个窗口内恒定 1.0000，且每日涨幅与 raw 完全一致
         -> 说明该窗口内**没有除权除息事件**。
      2. 既然没有除权除息，hfq/raw 比值也**必须恒定**（后复权只在除权日跳变）。
      3. 实测 hfq/raw 比值在 6.8042~7.0300 之间漂移（极差 3.3%）-> hfq 序列不可信。
      4. 更糟的是 hfq 当日 bar 跨请求不稳定：同一天 2026-12-08 两次抓取分别得到
         9604.01 和 10256.221。而 as_of 当日 bar 是全部指标和 T+N 验证的基准。
    """
    section("复权口径选择：qfq 而非 hfq（数据质量论证）")
    from app.config import settings
    from app.factors import quote, source

    def closes(fname: str) -> dict[str, float]:
        d = load_json(fname)["data"]["sh600519"]
        key = next(k for k in d if k.endswith("day"))
        return {r[0]: float(r[2]) for r in d[key]}

    H = closes("tencent_kline_hfq.json")
    Q = closes("tencent_kline_qfq.json")
    R = closes("tencent_kline_raw.json")
    dates = sorted(set(H) & set(Q) & set(R))
    check("三方日期可对齐", len(dates) >= 30, str(len(dates)))

    qr = [Q[d] / R[d] for d in dates]
    hr = [H[d] / R[d] for d in dates]

    # (1) 窗口内无除权除息：qfq 与 raw 完全同步
    check("qfq/raw 比值恒定", max(qr) - min(qr) < 1e-9, f"{min(qr)}~{max(qr)}")
    check("qfq 末日精确等于 raw 末日", Q[dates[-1]] == R[dates[-1]],
          f"{Q[dates[-1]]} vs {R[dates[-1]]}")
    dev = max(
        abs((Q[dates[i]] / Q[dates[i - 1]] - 1) - (R[dates[i]] / R[dates[i - 1]] - 1))
        for i in range(1, len(dates))
    )
    check("qfq 与 raw 每日涨幅一致", dev < 1e-9, f"最大偏差 {dev:.2e}")

    # (2)(3) 无除权事件却比值漂移 -> hfq 不可信
    check("hfq/raw 比值漂移（证明 hfq 有问题）", max(hr) - min(hr) > 0.05,
          f"极差 {max(hr) - min(hr):.4f}")

    # 代码必须据此把 hfq 请求映射成 qfq
    check("_TENCENT_ADJUST 把 hfq 映射为 qfq", quote._TENCENT_ADJUST["hfq"] == "qfq")
    check("_TENCENT_ADJUST 保留不复权", quote._TENCENT_ADJUST[""] == "")

    orig = settings.data_source
    try:
        settings.data_source = "tencent"
        check("腾讯源标注 qfq", "qfq" in quote.adjusted_kind())
        check("腾讯源 is_tencent", source.is_tencent() is True)
        settings.data_source = "akshare"
        check("东财源标注 hfq", "hfq" in quote.adjusted_kind())
    finally:
        settings.data_source = orig


def test_symbol_mapping() -> None:
    section("代码 -> 腾讯 symbol 映射")
    for code, want in [("600519", "sh600519"), ("000001", "sz000001"),
                       ("300750", "sz300750"), ("688981", "sh688981"),
                       ("sh600519", "sh600519"), ("600519.SH", "sh600519")]:
        check(f"{code} -> {want}", tencent.to_tx_symbol(code) == want,
              tencent.to_tx_symbol(code))


def main() -> int:
    print("=" * 64)
    print("stock-forecast MVP · 腾讯数据源解析自检（真实响应夹具）")
    print(f"夹具目录: {FIXTURES}")
    print("=" * 64)

    if not FIXTURES.exists():
        print("夹具目录缺失，跳过")
        return 1

    for fn in (test_parse_quotes, test_stock_quote_fields, test_index_quote_fields,
               test_us_quote_fields, test_parse_kline, test_parse_market_stat,
               test_adjust_choice, test_symbol_mapping):
        fn()

    print("\n" + "=" * 64)
    print(f"通过 {PASS} 项，失败 {FAIL} 项")
    if FAILURES:
        print("\n失败清单：")
        for f in FAILURES:
            print("  -", f)
    print("=" * 64)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
