"""离线逻辑自检：不联网、不调 LLM，只验证纯计算与存储层的正确性。

跑法（本机装了 requirements 里的依赖即可，akshare 可以缺）：

    python -m tests.test_logic

因子抓取层（AKShare 相关）不在这里覆盖 —— 那部分只能联网验证，
用 `curl localhost:8000/api/snapshot/600519` 看 `meta.missing` 是否为空。
"""

from __future__ import annotations

import math
import os
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

# 必须在 import app.* 之前设置，config 在导入期就读环境变量
_TMP = tempfile.mkdtemp(prefix="sf-test-")
os.environ["DB_PATH"] = str(Path(_TMP) / "test.db")
os.environ["LLM_API_KEY"] = "sk-test-dummy"
os.environ["LOG_LEVEL"] = "ERROR"
# 必须显式指定数据源：auto 会去探测东财连通性，那会让"离线"测试联网且变慢
os.environ["DATA_SOURCE"] = "akshare"

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import db, evaluate, plain  # noqa: E402
from app.factors import base, event, industry, market, quote  # noqa: E402
from app.llm import LLMError, Prediction, extract_json  # noqa: E402
from app.normalize import InvalidSymbol, limit_pct, normalize  # noqa: E402
from app.snapshot import base_close_from, snapshot_hash  # noqa: E402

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


def section(title: str) -> None:
    print(f"\n[{title}]")


# ------------------------------------------------------------------ 合成数据

def trade_dates(n: int, end: datetime | None = None) -> list[str]:
    """从今天往回数 n 个工作日（跳周末），再正序返回。

    必须以"今天"为终点：event.trading_status 会拿 K 线最后一根的日期
    和当前时间比，超过 7 天就判定停牌。用固定的历史日期会让所有状态类
    断言假失败。
    """
    d = (end or datetime.now()).date()
    out: list[str] = []
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.strftime("%Y-%m-%d"))
        d -= timedelta(days=1)
    out.reverse()
    return out


def make_kline(n: int = 250, start_price: float = 100.0, drift: float = 0.001,
               end: datetime | None = None) -> list[dict]:
    """确定性合成 K 线（价格不用随机数，保证测试可重复）。"""
    dates = trade_dates(n, end=end)
    out = []
    for i, ds in enumerate(dates):
        # 正弦叠加缓慢漂移，产生有波动但完全可预测的序列
        wave = math.sin(i / 7.0) * 1.5 + math.cos(i / 23.0) * 2.0
        price = max(start_price * (1 + drift * i) + wave, 1.0)
        o = price * (1 + math.sin(i) * 0.004)
        out.append({
            "date": ds,
            "open": round(o, 2), "close": round(price, 2),
            "high": round(max(o, price) * 1.012, 2), "low": round(min(o, price) * 0.988, 2),
            "volume": 1_000_000 + i * 1000, "amount": 1e8 + i * 1e5,
            "turnover": 1.5 + (i % 10) * 0.1, "amplitude": 2.4, "pct_chg": 0.3,
        })
    return out


# ------------------------------------------------------------------ 测试

def test_normalize() -> None:
    section("normalize 代码归一化")
    for raw, code, mkt, suffix, board in [
        ("600519", "600519", "sh", "SH", "main_sh"),
        ("sh600519", "600519", "sh", "SH", "main_sh"),
        ("600519.SH", "600519", "sh", "SH", "main_sh"),
        (" 600519 ", "600519", "sh", "SH", "main_sh"),
        ("000001", "000001", "sz", "SZ", "main_sz"),
        ("300750", "300750", "sz", "SZ", "chinext"),
        ("688981", "688981", "sh", "SH", "star"),
        ("832000", "832000", "bj", "BJ", "bj"),
    ]:
        s = normalize(raw)
        check(f"normalize({raw!r})", (s.code, s.market, s.suffix, s.board) == (code, mkt, suffix, board),
              f"got {(s.code, s.market, s.suffix, s.board)}")

    for bad in ["", "12345", "1234567", "600519.SZ", "AAPL", "00700.HK", None]:
        try:
            normalize(bad)
            check(f"reject({bad!r})", False, "应当抛 InvalidSymbol 但没有")
        except InvalidSymbol:
            check(f"reject({bad!r})", True)

    check("limit_pct 主板", limit_pct(normalize("600519")) == 0.10)
    check("limit_pct 创业板", limit_pct(normalize("300750")) == 0.20)
    check("limit_pct 主板ST", limit_pct(normalize("600519"), is_st=True) == 0.05)
    check("limit_pct 创业板ST仍20%", limit_pct(normalize("300750"), is_st=True) == 0.20)


def test_tech_factors() -> None:
    section("quote.tech_factors 技术因子")
    kl = make_kline(250)
    t = quote.tech_factors(kl)
    check("非错误结果", not base.is_error(t), str(t)[:120])

    required = ["as_of", "ret_1d_pct", "ret_5d_pct", "ret_20d_pct", "ret_60d_pct",
                "vol_20d_annual_pct", "ma5", "ma20", "ma60", "bias_ma20_pct", "rsi14",
                "macd_hist", "macd_cross", "drawdown_from_60d_high_pct", "vol_ratio_5d",
                "turnover_pct", "up_down_streak_days", "close_hfq", "pos_in_range_pct"]
    missing = [k for k in required if k not in t]
    check("字段齐全", not missing, f"缺 {missing}")

    # MA5 手工复算
    closes = [float(x["close"]) for x in kl]
    expect_ma5 = round(sum(closes[-5:]) / 5, 3)
    check("MA5 数值正确", t["ma5"] == expect_ma5, f"{t['ma5']} != {expect_ma5}")

    # ret_1d 手工复算
    expect_r1 = round((closes[-1] / closes[-2] - 1) * 100, 2)
    check("ret_1d 数值正确", t["ret_1d_pct"] == expect_r1, f"{t['ret_1d_pct']} != {expect_r1}")

    # ret_20 手工复算
    expect_r20 = round((closes[-1] / closes[-21] - 1) * 100, 2)
    check("ret_20d 数值正确", t["ret_20d_pct"] == expect_r20, f"{t['ret_20d_pct']} != {expect_r20}")

    check("RSI 在 0~100", t["rsi14"] is None or 0 <= t["rsi14"] <= 100, str(t["rsi14"]))
    check("回撤 <= 0", (t["drawdown_from_60d_high_pct"] or 0) <= 0, str(t["drawdown_from_60d_high_pct"]))
    check("波动率为正", (t["vol_20d_annual_pct"] or 0) > 0, str(t["vol_20d_annual_pct"]))
    check("区间位置在 0~100", 0 <= (t["pos_in_range_pct"] or 0) <= 100, str(t["pos_in_range_pct"]))
    check("as_of = 最后一根", t["as_of"] == kl[-1]["date"])
    check("bars = 250", t["bars"] == 250)
    check("macd_cross 合法", t["macd_cross"] in ("金叉", "死叉", "无"))

    # 不足 30 根必须报数据不足（坑 #7）
    short = quote.tech_factors(make_kline(20))
    check("K线不足报 __error__", base.is_error(short), str(short)[:80])
    check("空 K 线报 __error__", base.is_error(quote.tech_factors([])))

    # JSON 可序列化且不含 NaN
    import json
    blob = json.dumps(t)
    check("无 NaN 字面量", "NaN" not in blob)


def test_forward_return() -> None:
    section("quote.forward_return 结算收益")
    kl = make_kline(60)
    as_of = kl[10]["date"]
    got = quote.forward_return(kl, as_of, 5)
    check("能取到结算结果", got is not None)
    if got:
        ret, settle_date = got
        expect = round((float(kl[15]["close"]) / float(kl[10]["close"]) - 1) * 100, 4)
        check("收益数值正确", ret == expect, f"{ret} != {expect}")
        check("结算日正确", settle_date == kl[15]["date"], f"{settle_date} != {kl[15]['date']}")

    # as_of 落在周六 -> 应回退到前一个交易日(周五)，结算结果与直接用周五一致
    fri = next((i for i, x in enumerate(kl)
                if datetime.strptime(x["date"], "%Y-%m-%d").weekday() == 4), None)
    check("样本中存在周五", fri is not None and fri + 5 < len(kl))
    if fri is not None and fri + 5 < len(kl):
        saturday = (datetime.strptime(kl[fri]["date"], "%Y-%m-%d")
                    + timedelta(days=1)).strftime("%Y-%m-%d")
        expect_fri = quote.forward_return(kl, kl[fri]["date"], 5)
        check("周六 as_of 回退到周五",
              quote.forward_return(kl, saturday, 5) == expect_fri,
              f"{quote.forward_return(kl, saturday, 5)} vs {expect_fri}")

    # 未到期
    check("未到期返回 None", quote.forward_return(kl, kl[-3]["date"], 5) is None)
    # as_of 早于全部数据
    check("过早日期返回 None", quote.forward_return(kl, "1990-01-01", 5) is None)

    c = quote.close_on_or_before(kl, kl[20]["date"])
    check("close_on_or_before 命中", c is not None and c[0] == kl[20]["date"])


def test_scoring() -> None:
    section("evaluate.score 命中判定")
    band = 2.0
    check("看涨 +3% 命中", evaluate.score("看涨", 3.0) == 1)
    check("看涨 -3% 未中", evaluate.score("看涨", -3.0) == 0)
    check("看涨 0% 未中", evaluate.score("看涨", 0.0) == 0)
    check("看跌 -3% 命中", evaluate.score("看跌", -3.0) == 1)
    check("看跌 +3% 未中", evaluate.score("看跌", 3.0) == 0)
    check(f"震荡 +{band}% 命中", evaluate.score("震荡", band) == 1)
    check(f"震荡 +{band + 1}% 未中", evaluate.score("震荡", band + 1) == 0)
    check("震荡 -5% 未中", evaluate.score("震荡", -5.0) == 0)


def test_extract_json() -> None:
    section("llm.extract_json 输出解析")
    obj = {"a": 1, "b": {"c": [1, 2, 3]}}
    good = '{"a": 1, "b": {"c": [1, 2, 3]}}'
    check("裸 JSON", extract_json(good) == obj)
    check("```json 围栏", extract_json("```json\n" + good + "\n```") == obj)
    check("``` 无语言围栏", extract_json("```\n" + good + "\n```") == obj)
    check("前后有废话", extract_json("好的，结果如下：\n" + good + "\n hope this helps") == obj)
    check("字符串内含花括号", extract_json('{"s": "a { b } c", "n": 2}') == {"s": "a { b } c", "n": 2})
    check("转义引号", extract_json(r'{"s": "he said \"hi\""}') == {"s": 'he said "hi"'})

    for bad, label in [("", "空串"), ("   ", "空白"), ("no json here", "无花括号"),
                       ('{"a": 1', "括号未配平"), ("[1,2,3]", "顶层是数组")]:
        try:
            extract_json(bad)
            check(f"拒绝 {label}", False, "应当抛 LLMError")
        except LLMError:
            check(f"拒绝 {label}", True)


def test_prediction_schema() -> None:
    section("llm.Prediction 结构校验")
    good = {
        "horizon_days": 5, "direction": "看涨", "prob_up": 0.62,
        "expected_range_pct": [-1.5, 6.0], "confidence": "中",
        "summary": "主力资金连续净流入且板块走强，短期偏多。",
        "key_drivers": ["fund_flow.main_net_5d_yi = 2.31，主力连续净流入",
                        "technical.macd_cross = 金叉"],
        "risks": ["市场整体成交额萎缩"],
        "invalidation": "跌破 MA20 且主力转为净流出",
        "scenario_bull": "放量突破前高", "scenario_bear": "板块回调拖累",
        "data_gaps": ["news 缺失"], "disclaimer": "不构成投资建议",
    }
    p = Prediction(**good)
    check("合法样本通过", p.prob_up == 0.62)
    check("区间被规整", p.expected_range_pct == [-1.5, 6.0])

    cases = [
        ("看涨但 prob_up=0.5", {**good, "prob_up": 0.50}),
        ("看跌但 prob_up=0.6", {**good, "direction": "看跌", "prob_up": 0.60}),
        ("震荡但 prob_up=0.8", {**good, "direction": "震荡", "prob_up": 0.80}),
        ("prob_up 超上限", {**good, "prob_up": 0.99}),
        ("prob_up 低于下限", {**good, "direction": "看跌", "prob_up": 0.01}),
        ("区间下限>=上限", {**good, "expected_range_pct": [5.0, -1.0]}),
        ("区间三个数", {**good, "expected_range_pct": [1.0, 2.0, 3.0]}),
        ("依据无法追溯", {**good, "key_drivers": ["资金面偏弱", "技术面一般", "情绪不好"]}),
        ("key_drivers 为空", {**good, "key_drivers": []}),
        ("缺 invalidation", {k: v for k, v in good.items() if k != "invalidation"}),
        ("direction 非法值", {**good, "direction": "强烈看涨"}),
    ]
    for label, payload in cases:
        try:
            Prediction(**payload)
            check(f"拒绝：{label}", False, "应当校验失败")
        except Exception:
            check(f"拒绝：{label}", True)


def test_db_and_stats() -> None:
    section("db + evaluate.compute_stats 闭环")
    db.init_db()

    # 缓存：写入/读取/过期/清理
    db.cache_set("k1", '{"x":1}', 60)
    check("缓存命中", db.cache_get("k1") == '{"x":1}')
    db.cache_set("k2", '{"x":2}', -1)     # 立刻过期
    check("过期缓存返回 None", db.cache_get("k2") is None)
    check("清理过期缓存", db.cache_purge() >= 1)
    check("缓存统计", db.cache_stats()["alive"] >= 1)

    # 预测落库 + 幂等去重
    payload = {"direction": "看涨", "prob_up": 0.6, "confidence": "中"}
    pid1, created1 = db.save_prediction(
        symbol="600519", name="贵州茅台", industry="白酒", as_of_date="2025-01-06",
        horizon_days=5, payload=payload, snapshot={"meta": {}}, snapshot_hash="h1",
        base_close=1500.0, base_ret5d=2.0, model="qwen-plus")
    pid2, created2 = db.save_prediction(
        symbol="600519", name="贵州茅台", industry="白酒", as_of_date="2025-01-06",
        horizon_days=5, payload=payload, snapshot={"meta": {}}, snapshot_hash="h1",
        base_close=1500.0, base_ret5d=2.0, model="qwen-plus")
    check("首次落库 created=True", created1 is True)
    check("重复落库被去重", created2 is False and pid2 == pid1)
    check("find_prediction 命中", db.find_prediction("600519", "2025-01-06", 5, "h1") is not None)
    check("find_prediction 不同哈希不命中",
          db.find_prediction("600519", "2025-01-06", 5, "other") is None)
    check("get_prediction 反序列化 payload",
          isinstance(db.get_prediction(pid1)["payload"], dict))

    # 造 30 条已结算样本，验证统计口径
    # 规律：prob_up 高的更容易涨 -> 统计上应当表现为命中率 > 基线、Brier < 0.25
    import random
    rnd = random.Random(42)
    for i in range(30):
        prob = round(0.3 + (i % 5) * 0.12, 2)          # 0.30 ~ 0.78
        up = 1 if rnd.random() < prob else 0
        actual = round(rnd.uniform(0.5, 5.0), 2) if up else round(rnd.uniform(-5.0, -0.5), 2)
        direction = "看涨" if prob >= 0.55 else "看跌" if prob <= 0.45 else "震荡"
        pid, _ = db.save_prediction(
            symbol=f"60{i:04d}", name=f"样本{i}", industry="测试",
            as_of_date=f"2025-02-{(i % 28) + 1:02d}", horizon_days=5,
            payload={"direction": direction, "prob_up": prob, "confidence": "中"},
            snapshot=None, snapshot_hash=f"s{i}", base_close=10.0,
            base_ret5d=1.0 if up else -1.0, model="qwen-plus")
        db.save_outcome(pid, actual_ret_pct=actual, up=up,
                        hit=evaluate.score(direction, actual),
                        brier=round((prob - up) ** 2, 6), settle_date="2025-02-20")

    st = evaluate.compute_stats()
    check("统计有样本", st["resolved"] >= 30, str(st.get("resolved")))
    m = st["model"]
    check("命中率在 0~1", 0 <= m["hit_rate"] <= 1, str(m))
    check("Brier 在 0~1", 0 <= m["avg_brier"] <= 1, str(m))
    check("平均 prob_up 合理", 0 < m["avg_prob_up"] < 1, str(m))
    bl = st["baselines"]
    rows_all = db.joined_for_stats()
    manual_up_rate = sum(r["up"] for r in rows_all) / len(rows_all)
    check("永远猜涨基线命中率 = 实际上涨率",
          abs(bl["always_up"]["hit_rate"] - manual_up_rate) < 1e-3,
          f"{bl['always_up']['hit_rate']} vs {manual_up_rate}")
    check("永远猜涨 Brier = 1 - 上涨率",
          abs(bl["always_up"]["brier"] - (1 - manual_up_rate)) < 1e-3)
    check("随机基线 Brier=0.25", bl["random_50"]["brier"] == 0.25)
    check("动量基线有样本", bl["momentum_5d"]["n"] >= 30, str(bl["momentum_5d"]))
    check("校准分桶非空", len(st["calibration"]) >= 2, str(st["calibration"]))
    check("分层统计存在", len(st["by_direction"]) >= 1 and len(st["by_confidence"]) >= 1)
    check("有结论文本", bool(st["criteria"]["verdict"]))

    # Brier 口径手工复核：与逐条重算一致
    rows = db.joined_for_stats()
    manual = sum((r["prob_up"] - r["up"]) ** 2 for r in rows) / len(rows)
    check("Brier 口径可复算", abs(manual - m["avg_brier"]) < 1e-3, f"{manual} vs {m['avg_brier']}")

    # 手动重算命中率
    manual_hit = sum(evaluate.score(r["direction"], r["actual_ret_pct"]) for r in rows) / len(rows)
    check("命中率口径可复算", abs(manual_hit - m["hit_rate"]) < 1e-3, f"{manual_hit} vs {m['hit_rate']}")

    # counts.predictions 含未结算的（去重测试那条就没有 outcome），
    # 只有 evaluated 应当等于 join 后的行数
    check("counts.evaluated = join 行数", db.counts()["evaluated"] == len(rows),
          f"{db.counts()} vs {len(rows)}")
    check("counts.pending = 差值",
          db.counts()["pending"] == db.counts()["predictions"] - db.counts()["evaluated"])


def test_brier_missing_handling() -> None:
    """prob_up 缺失时 Brier 必须记 NULL，且分桶均值的分子分母必须同源。

    两处缺陷是耦合的，必须一起锁：
      1. evaluate_one 曾把缺失的 Brier 兜成 0.0 —— 而 Brier 的 0.0 恰好是
         "完美预测"，等于把缺失值当满分计入均值，统计会静默变好看。
      2. group_by 的 avg_brier / avg_actual_ret_pct 曾在分子过滤 None、
         分母用整组条数 —— 组内每缺一条，均值就被系统性拉低一档。
    单独修 1 会立刻让 2 变成活 bug，所以这里用同一组数据同时验证。
    """
    section("Brier 缺失值处理（回归）")

    kline = make_kline(40)
    as_of = kline[10]["date"]
    bucket = "回归桶"          # 独占一个 confidence 标签，避免混入其它测试的样本
    orig = quote.get_kline
    quote.get_kline = lambda code, adjust="hfq", days=250: kline
    try:
        # 样本 A：payload 无 prob_up（历史数据/回填时会出现），结算应记 NULL 而非 0.0
        pid_a, _ = db.save_prediction(
            symbol="609001", name="缺概率样本", industry="测试",
            as_of_date=as_of, horizon_days=5,
            payload={"direction": "看涨", "confidence": bucket},
            snapshot=None, snapshot_hash="brier-miss-a",
            base_close=100.0, base_ret5d=1.0, model="qwen-plus")
        res_a = evaluate.evaluate_one(db.get_prediction(pid_a))
        check("缺 prob_up 仍能正常结算", res_a is not None, str(res_a))
        check("缺 prob_up 时 Brier 记 NULL 而非 0.0",
              res_a is not None and res_a["brier"] is None, str(res_a))
        row_a = [r for r in db.joined_for_stats() if r["id"] == pid_a]
        check("NULL Brier 已如实落库", bool(row_a) and row_a[0]["brier"] is None,
              str(row_a[:1]))

        # 样本 B/C：同一桶内两条 Brier 已知的，用于检查分桶均值不被缺失值稀释
        for i, (prob, up) in enumerate([(0.80, 1), (0.60, 0)]):
            pid, _ = db.save_prediction(
                symbol=f"60910{i}", name=f"分桶样本{i}", industry="测试",
                as_of_date=as_of, horizon_days=5,
                payload={"direction": "看涨", "prob_up": prob, "confidence": bucket},
                snapshot=None, snapshot_hash=f"brier-miss-bc-{i}",
                base_close=100.0, base_ret5d=1.0, model="qwen-plus")
            actual = 3.0 if up else -3.0
            db.save_outcome(pid, actual_ret_pct=actual, up=up,
                            hit=evaluate.score("看涨", actual),
                            brier=round((prob - up) ** 2, 6), settle_date="2025-03-01")

        st = evaluate.compute_stats()
        grp = next((b for b in st["by_confidence"] if b["confidence"] == bucket), None)
        check("回归桶已生成", grp is not None, str(st["by_confidence"]))
        if grp:
            check("桶内共 3 条（含 1 条 Brier 缺失）", grp["n"] == 3, str(grp))
            # 只对两条有效值求平均：((0.8-1)^2 + (0.6-0)^2) / 2 = 0.20
            # 旧写法会除以 3 得 0.1333；若缺失被兜成 0.0 同样是 0.1333
            expect = ((0.80 - 1) ** 2 + (0.60 - 0) ** 2) / 2
            check("分桶 Brier 均值只对有效值求平均（分子分母同源）",
                  grp["avg_brier"] is not None and abs(grp["avg_brier"] - expect) < 1e-3,
                  f"{grp['avg_brier']} vs 期望 {round(expect, 4)}")
            check("缺失值未被当成 0.0 拉低均值",
                  grp["avg_brier"] is not None and grp["avg_brier"] > expect - 1e-9,
                  str(grp["avg_brier"]))

        # 全局 avg_brier 同样只统计有值的条目（容差 1e-3：内部 round 到 4 位）
        rows = [r for r in db.joined_for_stats() if r["brier"] is not None]
        manual = sum(r["brier"] for r in rows) / len(rows)
        check("全局 avg_brier 排除 NULL 条目",
              abs(st["model"]["avg_brier"] - manual) < 1e-3,
              f"{st['model']['avg_brier']} vs {manual}")
    finally:
        quote.get_kline = orig


def test_plain_language() -> None:
    """人话版翻译层。每条断言都对应一个实测踩到的坑，不是凑数。

    背景：2026-12-09 用 30 只真实预测跑过，发现的问题包括
    模型把 vol_ratio_5d 解说成"20日均值"（实际是前5日均量）、
    "板块beta" 被翻成"板块板块整体涨跌"、`excess_vs_industry_*` 被部分替换成中英混排。
    """
    section("人话版翻译层（plain.py）")

    # --- 1. 数值解读：以 factors 的真实算法为准 ---
    check("量比按前5日均量解读，不提20日",
          "前5日" in plain.interpret("vol_ratio_5d", 0.74)
          and "20日" not in plain.interpret("vol_ratio_5d", 0.74),
          plain.interpret("vol_ratio_5d", 0.74))
    check("量比 0.74 判为缩量", "缩量" in plain.interpret("vol_ratio_5d", 0.74))
    check("量比 2.5 判为放量", "放量" in plain.interpret("vol_ratio_5d", 2.5))
    check("RSI 62.9 偏强未超买", "偏强" in plain.interpret("rsi14", 62.9))
    check("RSI 85 判为严重超买", "严重超买" in plain.interpret("rsi14", 85))
    check("RSI 25 判为超卖", "超卖" in plain.interpret("rsi14", 25))
    check("多头排列有解释", "趋势偏强" in plain.interpret("ma_alignment", "多头排列"))
    check("纠缠有解释", "不明朗" in plain.interpret("ma_alignment", "纠缠"))
    check("null 值统一话术", plain.interpret("pe_ttm", None) == "这项数据当前取不到")
    check("负PE 说明亏损而非便宜", "亏损" in plain.interpret("pe_ttm", -12.3))
    check("PE>300 判为失真", "失真" in plain.interpret("pe_dynamic", 2955.8))
    check("5日涨跌带方向", "跌" in plain.interpret("ret_5d_pct", -16.92))
    check("跑赢大盘带方向", "强于大盘" in plain.interpret("excess_vs_hs300_5d_pct", 4.75))
    check("跑输大盘带方向", "弱于大盘" in plain.interpret("excess_vs_hs300_5d_pct", -3.45))
    check("52周高位提示空间有限",
          "空间可能有限" in plain.interpret("pos_in_52w_range_pct", 95.6))

    # --- 2. 丢尾巴：模型自己的解说可能算错，不能照抄 ---
    h = plain.humanize_claim("technical.vol_ratio_5d = 0.74，成交热度略低于20日均值，量能支撑偏弱")
    check("丢弃模型的错误解说", "20日" not in h["plain"], h["plain"])
    check("保留我们的确定性解读", "前5日" in h["plain"], h["plain"])
    check("humanize 标记非空值", h["null"] is False)

    # --- 3. 元数据字段必须保留尾巴，否则重点全丢 ---
    h2 = plain.humanize_claim(
        "technical.bars = 250，K线数据充足，但估值分位缺失")
    check("元数据字段保留尾巴", "K线数据充足" in h2["plain"], h2["plain"])

    # --- 4. 复合句要抓到有信号的那个引用，而不是第一个 ---
    h3 = plain.humanize_claim(
        "technical.bars = 250，K线数据充足，但 valuation.pe_ttm_percentile_3y = null")
    check("复合句选中非元数据字段", "市盈率3年分位" in h3["plain"], h3["plain"])
    check("复合句识别出空值", h3["null"] is True)

    # --- 5. 空值引用要标记为 null，供上层归入"盲区"而非"风险" ---
    h4 = plain.humanize_claim("行业归属未知（identity.industry = null），无法锚定beta")
    check("空值引用 null=True", h4["null"] is True)
    check("右括号不残留", "，）" not in h4["plain"] and "）," not in h4["plain"], h4["plain"])

    # --- 6. 散文去术语 ---
    check("MA5 被翻译", "5日均线" in plain.dejargon("跌破MA5（1511.176）"))
    check("数字原样保留", "1511.176" in plain.dejargon("跌破MA5（1511.176）"))
    check("RSI14 被翻译", "RSI强弱指标" in plain.dejargon("RSI14下穿55"))
    check("vol_ratio 被翻译", "量比" in plain.dejargon("放大至vol_ratio≥1.5"))
    # 回归：译文自带"板块"会与原文的"板块"叠成"板块板块"
    check("板块beta 不重复",
          "板块板块" not in plain.dejargon("无法评估板块beta影响"),
          plain.dejargon("无法评估板块beta影响"))
    # 回归：通配写法若被部分替换会拼出中英混排
    check("通配字段不产生中英混排",
          "excess_vs_所属行业" not in plain.dejargon("excess_vs_industry_*全部为空"),
          plain.dejargon("excess_vs_industry_*全部为空"))
    check("不完整通配写法也不混排",
          "所属行业系列" not in plain.dejargon("excess_vs_industry系列字段全部为空"),
          plain.dejargon("excess_vs_industry系列字段全部为空"))
    check("= null 被改写", "null" not in plain.dejargon("市盈率3年分位 = null，无法评估"))
    check("为null 也被改写", "null" not in plain.dejargon("所属行业字段为null"))
    check("未知字段不编造译名",
          plain.dejargon("看 zz_unknown_qq 指标") == "看 zz_unknown_qq 指标")
    # 回归：只替换 DIF 会把 "MACD DIF" 拼成 "MACD MACD快线"
    check("MACD DIF 不重复前缀",
          "MACD MACD" not in plain.dejargon("MACD DIF上穿DEA"),
          plain.dejargon("MACD DIF上穿DEA"))
    # 回归：模型也会写大写下划线变体
    check("PE_TTM 大写变体被翻译",
          "PE_TTM" not in plain.dejargon("PE_TTM=20.73 的合理性不可判别"),
          plain.dejargon("PE_TTM=20.73 的合理性不可判别"))
    # 回归：字段名翻成中文后残留的 "=" 读起来像代码
    check("中文标签后的等号改为「为」",
          plain.dejargon("K线滞后天数 = 1，最新K线截至昨日") == "K线滞后天数 为 1，最新K线截至昨日",
          plain.dejargon("K线滞后天数 = 1，最新K线截至昨日"))

    # --- 7. 百分比区间换算成用户关心的价格 ---
    check("价格区间换算正确",
          plain.price_window([-0.5, 4.2], 1523.0) == "1515.38 ~ 1586.97 元",
          plain.price_window([-0.5, 4.2], 1523.0))
    # lo/hi 传反了也要输出正序区间：100*(1-0.5%)=99.50, 100*(1+4.2%)=104.20
    check("区间倒序自动纠正",
          plain.price_window([4.2, -0.5], 100.0) == "99.50 ~ 104.20 元",
          plain.price_window([4.2, -0.5], 100.0))
    check("缺数据时不编造", plain.price_window(None, 100.0) == "未给出")

    # --- 8. 把握程度的措辞 ---
    check("概率贴近0.5 说把握很小", "很小" in plain._confidence_word("低", 0.52))
    check("高置信+大概率 说把握较大", "较大" in plain._confidence_word("高", 0.78))
    check("中置信 说把握中等", plain._confidence_word("中", 0.62) == "把握中等")

    # --- 9. 整体渲染：数据缺失不能混进"需要担心" ---
    payload = {
        "horizon_days": 5, "direction": "看涨", "prob_up": 0.68, "confidence": "中",
        "expected_range_pct": [-0.5, 4.2],
        "summary": "均线多头排列，MA5 上行。",
        "key_drivers": ["technical.ma_alignment = 多头排列"],
        "risks": [
            "technical.pos_in_52w_range_pct = 95.6，接近高位",
            "数据源为tencent，无资金流/财务/行业/公告/新闻数据，无法验证基本面",
        ],
        "invalidation": "跌破MA5（1511.176）",
        "scenario_bull": "突破52周高点", "scenario_bear": "跌破MA20",
        "data_gaps": ["缺乏资金流与财务数据交叉验证"],
    }
    snap = {
        "meta": {"as_of_date": "2026-12-09", "data_source": "tencent",
                 "unavailable": ["fund_flow", "financial", "events"]},
        "price": {"price": 1523.0, "pct_chg": 1.4},
        "identity": {"name": "测试股"},
    }
    v = plain.plain_prediction(payload, snap, symbol="600519", name="测试股",
                               as_of="2026-12-09", base_close=1523.0)
    check("数据缺失类 risk 被摘出", len(v["需要担心的地方"]) == 1,
          str(v["需要担心的地方"]))
    check("摘出的内容进了盲区", len(v["当前看不到的重要信息"]) >= 3,
          str(v["当前看不到的重要信息"]))
    check("盲区是人话不是字段名",
          all("fund_flow" not in x for x in v["当前看不到的重要信息"]))
    check("结论含把握程度", "把握" in v["一句话结论"], v["一句话结论"])
    check("摘要里的术语被翻译", "MA5" not in v["模型摘要"], v["模型摘要"])
    check("失效条件里的术语被翻译", "MA5" not in v["判断失效的条件"])
    check("现价来自不复权报价", v["现价"] == "1523.00 元", v["现价"])

    # 小词典只解释本次引用到的指标，且与标签同源
    check("小词典覆盖引用到的指标",
          any(x.startswith("均线排列：") for x in v["指标小词典"]),
          str(v["指标小词典"]))
    check("小词典不收录未引用的指标",
          not any(x.startswith("换手率：") for x in v["指标小词典"]),
          str(v["指标小词典"]))
    check("小词典无重复条目",
          len(v["指标小词典"]) == len({x.split("：")[0] for x in v["指标小词典"]}))

    txt = plain.render_text(v)
    check("文本版含结论段", "【结论】" in txt)
    check("文本版含小词典段", "上面这些指标是什么意思" in txt)
    check("文本版含价格区间", "1515.38 ~ 1586.97 元" in txt)
    check("文本版含免责", "不构成" in txt or "投资建议" in txt)
    check("文本版声明概率是主观估计", "主观估计" in txt)

    # --- 10. 已结算时要给出人话的事后验证 ---
    v2 = plain.plain_prediction(payload, snap, symbol="600519", name="测试股",
                                as_of="2026-12-09", base_close=1523.0,
                                outcome={"settle_date": "2026-12-16",
                                         "actual_ret_pct": 2.5, "hit": 1, "brier": 0.1})
    check("结算后给出方向对错", v2["事后验证"]["方向"] == "猜对了", str(v2["事后验证"]))
    check("结算后提醒方向≠赚钱", "不代表能赚钱" in v2["事后验证"]["说明"])


def test_snapshot_helpers() -> None:
    section("snapshot 指纹与状态合成")
    kl = make_kline(250)
    tech = quote.tech_factors(kl)
    base_snap = {
        "meta": {"generated_at": "2025-03-03T10:00:00+08:00", "as_of_date": tech["as_of"]},
        "session": {"phase": "盘中"},
        "technical": tech,
        "valuation": {"pe_ttm": 22.5},
        "fund_flow": {"main_net_5d_yi": 1.2},
        "financial": {"roe_pct": 30.1},
        "relative": {"excess_vs_industry_5d_pct": 1.1},
        "industry_perf": {"board_pct_5d": 0.5},
        "kline_recent": kl[-30:],
    }
    h1 = snapshot_hash(base_snap)

    later = dict(base_snap)
    later["meta"] = {**base_snap["meta"], "generated_at": "2025-03-03T14:59:00+08:00"}
    later["session"] = {"phase": "盘后"}
    check("时间戳/时段变化不改变指纹", snapshot_hash(later) == h1)

    changed = dict(base_snap)
    changed["technical"] = {**tech, "rsi14": 12.3}
    check("因子变化改变指纹", snapshot_hash(changed) != h1)
    check("base_close 取值", base_close_from(base_snap) == tech["close_hfq"])

    # ---- 交易状态合成 ----
    sym = normalize("600519")
    as_of = tech["as_of"]

    st = event.trading_status(
        sym, name="贵州茅台", spot={"price": 1500.0, "pct_chg": 1.2},
        tech=tech, listing_date="2001-08-27", market_as_of=as_of)
    check("正常标的可交易且无警告", st["tradable"] is True and not st["warnings"], str(st["warnings"]))

    # 长假回归测试：个股与大盘同时滞后 9 天（国庆/春节）-> 不能误判停牌
    old_kline = quote.tech_factors(make_kline(250, end=datetime.now() - timedelta(days=9)))
    old_as_of = old_kline["as_of"]
    st_holiday = event.trading_status(
        sym, name="贵州茅台", spot={"price": 1500.0, "pct_chg": 0.0},
        tech=old_kline, listing_date=None, market_as_of=old_as_of)
    check("长假期间不误判停牌",
          st_holiday["is_suspended"] is False and st_holiday["tradable"] is True,
          str(st_holiday["warnings"]))
    check("长假滞后天数被记录", (st_holiday["kline_stale_days"] or 0) >= 7)

    # 个股比大盘落后 -> 真停牌
    ahead = (datetime.strptime(as_of, "%Y-%m-%d") + timedelta(days=3)).strftime("%Y-%m-%d")
    st_lag = event.trading_status(
        sym, name="停牌股", spot={"price": 10.0, "pct_chg": 0.0},
        tech=tech, listing_date=None, market_as_of=ahead)
    check("个股落后大盘判定停牌",
          st_lag["is_suspended"] is True and st_lag["tradable"] is False
          and st_lag["lag_vs_market_days"] == 3, str(st_lag))

    # 无大盘基准 + 滞后 25 天 -> 兜底判定停牌
    very_old = quote.tech_factors(make_kline(250, end=datetime.now() - timedelta(days=25)))
    st_veryold = event.trading_status(
        sym, name="长期停牌", spot={"price": 10.0, "pct_chg": 0.0},
        tech=very_old, listing_date=None, market_as_of=None)
    check("无基准+滞后25天判定停牌", st_veryold["is_suspended"] is True)

    st_st = event.trading_status(sym, name="ST某某", spot={"price": 3.0, "pct_chg": 4.95},
                                 tech=tech, listing_date=None, market_as_of=as_of)
    check("ST 被识别", st_st["is_st"] is True and st_st["limit_pct"] == 0.05)
    check("ST 涨停 4.95% 命中", st_st["limit_up_today"] is True, str(st_st))
    # ST 仍可交易（只是有警告）；只有停牌/次新/退市风险才 tradable=False
    check("ST 仍可交易但带警告", st_st["tradable"] is True and len(st_st["warnings"]) >= 1,
          str(st_st["warnings"]))

    st_susp = event.trading_status(sym, name="某某股份", spot={"price": None, "pct_chg": None},
                                   tech=tech, listing_date=None, market_as_of=as_of)
    check("无价格判定停牌", st_susp["is_suspended"] is True and st_susp["tradable"] is False)

    recent = (datetime.now() - timedelta(days=10)).strftime("%Y-%m-%d")
    st_new = event.trading_status(normalize("301999"), name="次新股", spot={"price": 50, "pct_chg": 30},
                                  tech=tech, listing_date=recent, market_as_of=as_of)
    check("次新股被识别", st_new["is_new_listing"] is True and st_new["tradable"] is False)
    check("次新股跳过涨跌停判定", st_new["limit_up_today"] is False)

    st_dead = event.trading_status(sym, name="退市某某", spot={"price": 0.5, "pct_chg": -5},
                                   tech=tech, listing_date=None, market_as_of=as_of)
    check("退市风险被识别", st_dead["is_delisting_risk"] is True and st_dead["tradable"] is False)

    # 创业板 20% 涨跌停
    st_cyb = event.trading_status(normalize("300750"), name="宁德时代",
                                  spot={"price": 200, "pct_chg": 19.98}, tech=tech,
                                  listing_date=None, market_as_of=as_of)
    check("创业板 20% 涨停命中", st_cyb["limit_up_today"] is True and st_cyb["limit_pct"] == 0.20)
    # 主板 19.98% 不可能出现，但主板 10% 阈值不应把它当涨停
    st_main = event.trading_status(sym, name="某某", spot={"price": 10, "pct_chg": 9.98},
                                   tech=tech, listing_date=None, market_as_of=as_of)
    check("主板 10% 涨停命中", st_main["limit_up_today"] is True)
    st_main2 = event.trading_status(sym, name="某某", spot={"price": 10, "pct_chg": 5.0},
                                    tech=tech, listing_date=None, market_as_of=as_of)
    check("主板 5% 不算涨停", st_main2["limit_up_today"] is False)


def test_scan_missing() -> None:
    section("snapshot._scan_missing 降级收集")
    from app.snapshot import _scan_missing

    snap = {
        "meta": {"missing": [], "missing_detail": {}, "as_of_date": "2025-03-03"},
        "technical": {"as_of": "2025-03-03", "rsi14": 55.0},
        "price": {"__error__": "valuation: 快照抓取失败"},
        "market": {
            "indices": {"hs300": {"__error__": "index.hs300: boom"},
                        "sse": {"close": 3200.0}},
            "breadth": {"__error__": "breadth: 空表"},
            "us_overnight": {"sp500": None, "nasdaq": None},
            "turnover": {"total_amount_yi": 12000.0},
        },
        "news": {"__error__": "news: 接口超时"},
        "status": {"warnings": [], "tradable": True},
        "events": {"items": [], "count": 0},
        "kline_recent": [],
    }
    transient, structural, detail = _scan_missing(snap)
    paths = transient + structural

    check("顶层降级被收集", "news" in paths and "price" in paths, str(paths))
    check("三层嵌套降级被收集", "market.indices.hs300" in paths, str(paths))
    check("二层嵌套降级被收集", "market.breadth" in paths, str(paths))
    check("普通失败归入 transient",
          set(transient) == {"price", "market.indices.hs300", "market.breadth", "news"},
          str(transient))
    check("无结构性缺失时 structural 为空", structural == [], str(structural))
    check("正常节点不报缺失",
          "technical" not in paths and "status" not in paths
          and "market.turnover" not in paths and "meta" not in paths, str(paths))
    check("空列表不当作缺失（无新闻/无警告是有效状态）",
          not any(p.startswith(("events", "status", "kline_recent")) for p in paths), str(paths))
    check("None 值不当作缺失", "market.us_overnight" not in paths
          and "market.us_overnight.sp500" not in paths, str(paths))
    check("detail 带原始错误信息", detail.get("news") == "news: 接口超时", str(detail))
    check("detail 覆盖全部路径", set(detail) == set(paths), f"{set(detail)} vs {set(paths)}")

    # 结构性缺失必须与偶发失败分开
    mixed = {
        "news": {"__error__": "news: 腾讯不提供", "__structural__": True},
        "fund_flow": {"__error__": "fund_flow: 超时"},
        "market": {"breadth": {"__error__": "breadth: 腾讯不提供", "__structural__": True}},
    }
    t2, s2, d2 = _scan_missing(mixed)
    check("结构性缺失归入 structural",
          set(s2) == {"news", "market.breadth"}, str(s2))
    check("偶发失败仍归入 transient", t2 == ["fund_flow"], str(t2))
    check("两类共用一份 detail", set(d2) == {"news", "market.breadth", "fund_flow"}, str(d2))


def test_source_dispatch() -> None:
    section("数据源分派：tencent 下的结构性缺失（不联网）")
    from app.config import settings
    from app.factors import event, flow, fundamental, industry, market, news, source
    from app.factors.base import is_structural

    orig = settings.data_source
    try:
        settings.data_source = "akshare"
        check("akshare 源无结构性缺失", source.gaps() == {})
        check("akshare 源 is_tencent()=False", source.is_tencent() is False)

        settings.data_source = "tencent"
        check("tencent 源 is_tencent()=True", source.is_tencent() is True)
        gaps = source.gaps()
        check("tencent 源声明 7 项结构性缺失", len(gaps) == 7, str(sorted(gaps)))

        cases = [
            ("资金流", flow.get_fund_flow("600519", "sh")),
            ("新闻", news.get_news("600519")),
            ("公告", event.get_notices("600519")),
            ("行业板块", industry.get_industry_perf("白酒")),
            ("财务质量", fundamental.get_financial("600519")),
            ("涨跌家数", market.breadth_safe()),
        ]
        for label, res in cases:
            check(f"{label} 被标记为结构性缺失", is_structural(res), str(res)[:90])
            msg = res.get("__error__", "")
            check(f"{label} 原因取自 TENCENT_GAPS",
                  any(g in msg for g in gaps.values()), msg[:110])

        # 结构性缺失必须与偶发失败可区分，否则提示词的置信度规则会永远判"低"
        check("结构性标记不会误伤普通错误",
              not is_structural({"__error__": "x: 超时"}))
    finally:
        settings.data_source = orig


def test_limit_price_detection() -> None:
    section("涨跌停判定：精确价 vs 幅度反推")
    today = trade_dates(2)[-1]
    tech = {"as_of": today, "ret_1d_pct": 10.0}
    sym = normalize("600519")

    # 腾讯源给精确涨跌停价：价格触板即判定，不依赖板块幅度猜测
    st = event.trading_status(
        sym, name="贵州茅台",
        spot={"price": 1686.17, "pct_chg": 10.0,
              "limit_up_price": 1686.17, "limit_down_price": 1379.59},
        tech=tech, market_as_of=today)
    check("精确涨停价命中", st["limit_up_today"] is True and st["limit_down_today"] is False)
    check("涨跌停价被透出", st["limit_up_price"] == 1686.17)

    st2 = event.trading_status(
        sym, name="贵州茅台",
        spot={"price": 1500.0, "pct_chg": -1.0,
              "limit_up_price": 1686.17, "limit_down_price": 1379.59},
        tech={"as_of": today, "ret_1d_pct": -1.0}, market_as_of=today)
    check("未触板不误判", st2["limit_up_today"] is False and st2["limit_down_today"] is False)

    # ST 股：精确价能正确识别 5% 板，幅度反推也能，但精确价不需要知道它是 ST
    st3 = event.trading_status(
        sym, name="普通股份",
        spot={"price": 11.0, "pct_chg": 10.0, "limit_up_price": 11.0, "limit_down_price": 9.0},
        tech={"as_of": today, "ret_1d_pct": 10.0}, market_as_of=today)
    check("精确价判定涨停(不依赖ST识别)", st3["limit_up_today"] is True)

    # 东财源不给涨跌停价 -> 回落到板块幅度反推
    st4 = event.trading_status(
        sym, name="贵州茅台", spot={"price": 100.0, "pct_chg": 10.02},
        tech={"as_of": today, "ret_1d_pct": 10.02}, market_as_of=today)
    check("无精确价时回落幅度反推(主板10%)", st4["limit_up_today"] is True)
    st5 = event.trading_status(
        normalize("300750"), name="宁德时代", spot={"price": 200.0, "pct_chg": 10.02},
        tech={"as_of": today, "ret_1d_pct": 10.02}, market_as_of=today)
    check("创业板10%不算涨停(20%板)", st5["limit_up_today"] is False)


def test_relative_and_session() -> None:
    section("relative_strength / session_status")
    tech = {"ret_1d_pct": 2.0, "ret_5d_pct": 5.0, "ret_20d_pct": -3.0}
    ip = {"board_pct_1d": 1.0, "board_pct_5d": 2.0, "board_pct_20d": -1.0}
    mk = {"hs300": {"ret_1d_pct": 0.5, "ret_5d_pct": 1.0, "ret_20d_pct": 0.0}}
    rl = industry.relative_strength(tech, ip, mk)
    check("超额 vs 行业 1d", rl["excess_vs_industry_1d_pct"] == 1.0, str(rl))
    check("超额 vs 行业 5d", rl["excess_vs_industry_5d_pct"] == 3.0)
    check("超额 vs 行业 20d", rl["excess_vs_industry_20d_pct"] == -2.0)
    check("超额 vs 沪深300 5d", rl["excess_vs_hs300_5d_pct"] == 4.0)

    rl2 = industry.relative_strength({"ret_1d_pct": None}, ip, mk)
    check("缺失收益 -> 超额为 None", rl2["excess_vs_industry_1d_pct"] is None)
    rl3 = industry.relative_strength(tech, {"__error__": "x"}, mk)
    check("行业缺失 -> 超额为 None", rl3["excess_vs_industry_1d_pct"] is None)

    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("Asia/Shanghai")
    except Exception:
        tz = None

    def at(y, mo, d, h, mi):
        return datetime(y, mo, d, h, mi, tzinfo=tz) if tz else datetime(y, mo, d, h, mi)

    # 2025-03-03 是周一
    cases = [
        (at(2025, 3, 3, 8, 30), "盘前"), (at(2025, 3, 3, 9, 20), "集合竞价"),
        (at(2025, 3, 3, 9, 28), "盘前"), (at(2025, 3, 3, 10, 0), "盘中"),
        (at(2025, 3, 3, 12, 0), "午间休市"), (at(2025, 3, 3, 14, 0), "盘中"),
        (at(2025, 3, 3, 14, 58), "盘中"), (at(2025, 3, 3, 15, 30), "盘后"),
        (at(2025, 3, 8, 10, 0), "休市"),   # 周六
    ]
    for dt, expect in cases:
        s = market.session_status(dt)
        check(f"session {dt.strftime('%m-%d %H:%M')} -> {expect}",
              s["phase"] == expect, f"got {s['phase']}/{s['desc']}")
    s_intraday = market.session_status(at(2025, 3, 3, 10, 0))
    check("盘中 intraday_data=True", s_intraday["intraday_data"] is True)
    s_after = market.session_status(at(2025, 3, 3, 16, 0))
    check("盘后 intraday_data=False", s_after["intraday_data"] is False)


def test_financial_matching() -> None:
    section("fundamental 财务指标模糊匹配")
    from app.factors.fundamental import _match_abs, _match_indicator

    labels = ["净资产收益率", "营业总收入", "营业总收入同比增长率", "净利润",
              "净利润同比增长率", "毛利率", "资产负债率", "每股收益", "每股净资产",
              "每股经营现金流量净额", "经营现金流量净额"]

    # 绝对额绝不能匹配到同比/率/每股
    check("净利润 -> 绝对额行", _match_abs(labels, ("净利润", "归母净利润")) == "净利润")
    check("营业总收入 -> 绝对额行", _match_abs(labels, ("营业总收入", "营业收入")) == "营业总收入")
    check("经营现金流 -> 排除每股口径",
          _match_abs(labels, ("经营现金流量净额",)) == "经营现金流量净额")

    # 去掉精确行后，前缀匹配也必须避开"同比增长率"
    partial = [lb for lb in labels if lb not in ("净利润", "营业总收入")]
    check("无精确行时不误取同比增长率(净利)",
          _match_abs(partial, ("净利润", "归母净利润")) is None,
          str(_match_abs(partial, ("净利润",))))
    check("无精确行时不误取同比增长率(营收)",
          _match_abs(partial, ("营业总收入", "营业收入")) is None,
          str(_match_abs(partial, ("营业总收入",))))

    # 比率类照常匹配（它们本来就该带"率"）
    check("同比率可匹配", _match_indicator(labels, ("净利润同比增长率",)) == "净利润同比增长率")
    check("ROE 可匹配", _match_indicator(labels, ("净资产收益率", "ROE")) == "净资产收益率")
    check("未命中返回 None", _match_indicator(labels, ("不存在的指标",)) is None)


def test_base_helpers() -> None:
    section("base 缓存 / jsonable / 容错")
    import numpy as np
    import pandas as pd

    j = base.jsonable({
        "i": np.int64(3), "f": np.float64(1.5), "b": np.bool_(True),
        "nan": float("nan"), "inf": float("inf"),
        "ts": pd.Timestamp("2025-03-03"),
        "nested": [np.float32(2.5), {"x": np.int32(7)}],
    })
    import json
    blob = json.dumps(j)  # 不能抛
    check("numpy 标量转原生", j["i"] == 3 and isinstance(j["i"], int))
    check("NaN -> None", j["nan"] is None)
    check("Inf -> None", j["inf"] is None)
    check("Timestamp -> 字符串", j["ts"] == "2025-03-03")
    check("嵌套转换", j["nested"][1]["x"] == 7)
    check("可 JSON 序列化", "NaN" not in blob and "Infinity" not in blob)

    check("r() 空值", base.r(None) is None and base.r("abc") is None and base.r(float("nan")) is None)
    check("r() 四舍五入", base.r(3.14159, 2) == 3.14)
    check("yi() 元转亿", base.yi(2.5e8) == 2.5)
    check("yi() 空值", base.yi(None) is None)

    # 容错：抛异常 -> __error__，不冒泡
    def boom():
        raise RuntimeError("炸了")
    out = base.safe(boom, "test.boom")
    check("safe 吞异常并标记", base.is_error(out) and "炸了" in out["__error__"], str(out))
    check("safe 带默认值", base.safe(boom, "x", default={"ok": 1}) == {"ok": 1})

    # 重试：前两次失败第三次成功
    calls = {"n": 0}
    def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise ConnectionError("timeout")
        return {"ok": True}
    check("safe 重试后成功", base.safe(flaky, "flaky", retries=3) == {"ok": True} and calls["n"] == 3)

    # 缓存装饰器：命中缓存后不再执行函数体；错误结果不入缓存
    hits = {"n": 0}

    @base.cached(ttl=60, src="test")
    def fetch_ok(x):
        hits["n"] += 1
        return {"v": x * 2}

    check("首次执行", fetch_ok(21) == {"v": 42} and hits["n"] == 1)
    check("二次命中缓存", fetch_ok(21) == {"v": 42} and hits["n"] == 1)
    check("不同参数不命中", fetch_ok(1) == {"v": 2} and hits["n"] == 2)

    err_hits = {"n": 0}

    @base.cached(ttl=60, src="test")
    def fetch_err():
        err_hits["n"] += 1
        return base.error_payload("fetch_err", "boom")

    fetch_err(); fetch_err()
    check("错误结果不被缓存", err_hits["n"] == 2, f"执行了 {err_hits['n']} 次")

    df = pd.DataFrame({"a": [1, 2], "bb": [3, 4]})
    check("find_col 命中", base.find_col(df, "a") == "a" and base.find_col(df, "b") == "bb")
    check("find_col 未命中", base.find_col(df, "zzz") is None)
    check("pick 候选列", base.pick({"x": 1}, "y", "x") == 1)
    check("pick 缺失返回默认", base.pick({"x": 1}, "y") is None)


def main() -> int:
    print("=" * 64)
    print("stock-forecast MVP · 离线逻辑自检")
    print(f"临时数据库: {os.environ['DB_PATH']}")
    print("=" * 64)

    db.init_db()
    for fn in (test_normalize, test_tech_factors, test_forward_return, test_scoring,
               test_extract_json, test_prediction_schema, test_financial_matching,
               test_base_helpers, test_snapshot_helpers, test_scan_missing,
               test_source_dispatch, test_limit_price_detection,
               test_relative_and_session, test_db_and_stats,
               # 必须排在 test_db_and_stats 之后：本用例会写入一条 prob_up 为 NULL 的
               # 样本，而 test_db_and_stats 会对全表重算 Brier，遇到 NULL 会 TypeError
               test_brier_missing_handling, test_plain_language):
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
