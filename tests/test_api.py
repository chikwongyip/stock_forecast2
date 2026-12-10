"""API 层离线自检：不联网、不调 LLM，用桩替换数据源与模型，验证整条管道。

跑法（需要额外装 httpx，见 requirements-dev.txt）：

    pip install -r requirements-dev.txt
    python -m tests.test_api

覆盖：路由与状态码、快照聚合的降级路径、LLM 结果落库与幂等去重、
定时结算的完整回填链路、统计口径随结算结果变化。
"""

from __future__ import annotations

import os
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="sf-api-")
os.environ["DB_PATH"] = str(Path(_TMP) / "api.db")
os.environ["LLM_API_KEY"] = "sk-test-dummy"
os.environ["LLM_JSON_MODE"] = "false"
os.environ["LOG_LEVEL"] = "ERROR"
os.environ["DATA_SOURCE"] = "akshare"   # 避免 auto 触发联网探测

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient  # noqa: E402

from app import db, main as app_main  # noqa: E402
from app.factors import quote  # noqa: E402
from app.snapshot import snapshot_hash  # noqa: E402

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


# ------------------------------------------------------------------ 桩

def _trade_dates(n: int, end: datetime | None = None) -> list[str]:
    d = (end or datetime.now()).date()
    out: list[str] = []
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.strftime("%Y-%m-%d"))
        d -= timedelta(days=1)
    out.reverse()
    return out


# sys.modules.get 的哨兵：用来区分"原本没导入过 akshare"和"导入过但值为 None"
_ABSENT = object()


def _fake_kline(code: str, n: int = 250, end: datetime | None = None,
                start_price: float = 100.0) -> list[dict]:
    """确定性合成 K 线：前 n-10 根横盘，最后 10 根稳步上涨 8%。

    这样"10 个交易日前"做的看涨预测必然命中，验证结算链路时结果可预期。
    """
    dates = _trade_dates(n, end=end)
    out = []
    for i, ds in enumerate(dates):
        price = start_price if i < n - 10 else start_price * (1 + 0.008 * (i - (n - 11)))
        out.append({
            "date": ds, "open": round(price, 2), "close": round(price, 2),
            "high": round(price * 1.01, 2), "low": round(price * 0.99, 2),
            "volume": 1_000_000, "amount": 1e8, "turnover": 1.5,
            "amplitude": 2.0, "pct_chg": 0.8,
        })
    return out


def _fake_snapshot(code: str) -> dict:
    """一份"因子齐全"的合成快照，用于打通 analyze 全流程。"""
    kl = _fake_kline(code)
    tech = quote.tech_factors(kl)
    return {
        "meta": {
            "symbol": f"{code}.SH", "code": code, "market": "sh",
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "as_of_date": tech["as_of"], "adjust": "hfq", "data_delay": "test",
            "horizon_default": 5, "data_source": "akshare",
            "missing": [], "unavailable": [], "missing_detail": {},
        },
        "session": {"phase": "盘后", "desc": "已收盘", "intraday_data": False},
        "identity": {"name": "测试股份", "code": code, "symbol": f"{code}.SH",
                     "industry": "白酒", "listing_date": "2001-08-27",
                     "total_mv_yi": 100.0, "float_mv_yi": 80.0},
        "status": {"name": "测试股份", "is_st": False, "is_delisting_risk": False,
                   "is_suspended": False, "is_new_listing": False,
                   "limit_up_today": False, "limit_down_today": False,
                   "limit_pct": 0.10, "kline_as_of": tech["as_of"],
                   "kline_stale_days": 0, "market_as_of": tech["as_of"],
                   "lag_vs_market_days": 0, "tradable": True, "warnings": []},
        "price": {"name": "测试股份", "price": 108.0, "pct_chg": 0.8, "amount_yi": 1.0,
                  "vol_ratio": 1.1, "turnover_pct": 1.5},
        "technical": tech,
        "valuation": {"pe_ttm": 22.5, "pb": 6.1, "total_mv_yi": 100.0,
                      "pe_ttm_percentile_3y": 40.0},
        "fund_flow": {"main_net_1d_yi": 0.31, "main_net_5d_yi": 1.22,
                      "main_inflow_days_of_last5": 4, "trend_5d": []},
        "financial": {"as_of": "2025-09-30", "roe_pct": 30.1, "revenue_yoy_pct": 15.2,
                      "net_profit_yoy_pct": 12.0},
        "industry_perf": {"board_name": "白酒", "board_pct_1d": 0.5,
                          "board_pct_5d": 1.2, "board_pct_20d": -0.8},
        "relative": {"excess_vs_industry_5d_pct": 2.1, "excess_vs_hs300_5d_pct": 3.0},
        "market": {"indices": {"hs300": {"name": "沪深300", "as_of": tech["as_of"],
                                         "close": 3900.0, "ret_1d_pct": 0.4,
                                         "ret_5d_pct": 1.1, "ret_20d_pct": -0.5}},
                   "hs300": {"as_of": tech["as_of"], "ret_1d_pct": 0.4,
                             "ret_5d_pct": 1.1, "ret_20d_pct": -0.5},
                   "breadth": {"up_count": 3000, "down_count": 1800, "limit_up_count": 40,
                               "limit_down_count": 3, "up_down_ratio": 1.67, "sentiment": "偏暖"},
                   "turnover": {"total_amount_yi": 13000.0, "level": "活跃"},
                   "us_overnight": {"sp500": {"ret_1d_pct": 0.3}, "nasdaq": {"ret_1d_pct": 0.5}},
                   "session": {"phase": "盘后", "intraday_data": False}},
        "events": {"count": 2, "window_days": 30, "items": [], "highlight": []},
        "news": {"count_in_window": 3, "count_24h": 1, "window_days": 7, "items": []},
        "kline_recent": kl[-30:],
    }


_FAKE_PREDICTION = {
    "horizon_days": 5, "direction": "看涨", "prob_up": 0.62,
    "expected_range_pct": [-1.5, 6.0], "confidence": "中",
    "summary": "主力资金连续净流入且板块走强，短期偏多。",
    "key_drivers": ["fund_flow.main_net_5d_yi = 1.22，主力连续 4/5 日净流入",
                    "technical.macd_cross = 金叉"],
    "risks": ["两市成交额未进一步放大"],
    "invalidation": "跌破 MA20 且主力转为净流出",
    "scenario_bull": "放量突破前高", "scenario_bear": "板块回调拖累",
    "data_gaps": [], "disclaimer": "不构成投资建议",
}


# ------------------------------------------------------------------ 测试

def test_routes(client: TestClient) -> None:
    section("路由与状态码")
    r = client.get("/health")
    check("/health 200", r.status_code == 200, str(r.status_code))
    h = r.json()
    check("/health 字段齐全",
          all(k in h for k in ("status", "version", "llm_ready", "db", "counts", "jobs",
                               "data_source", "unavailable_factors")))
    check("/health llm_ready=True（已注入测试 key）", h["llm_ready"] is True)
    check("/health 调度任务已注册", len(h["jobs"]) == 2, str(h["jobs"]))
    check("/health 报告数据源", h["data_source"] == "akshare", str(h["data_source"]))
    check("/health akshare 源无结构性缺失", h["unavailable_factors"] == [])

    r = client.post("/api/source/reset")
    check("/api/source/reset 200", r.status_code == 200)
    check("reset 后报告数据源", r.json().get("data_source") == "akshare", str(r.json()))

    r = client.get("/")
    check("/ 返回 HTML", r.status_code == 200 and "text/html" in r.headers.get("content-type", ""))
    check("页面含 ECharts 容器", '<div id="chart">' in r.text)
    check("页面含免责声明区", 'id="disclaimer"' in r.text)

    # 空代码走不到路由（Starlette 的 {code} 不匹配空串），归一化侧已在 test_logic 覆盖
    for bad, label in [("12345", "位数不足"), ("00700.HK", "港股"), ("AAPL", "美股"),
                       ("600519.SZ", "市场后缀冲突")]:
        r = client.get(f"/api/snapshot/{bad}")
        check(f"/api/snapshot 拒绝{label}", r.status_code == 400, f"{bad} -> {r.status_code}")

    r = client.post("/api/analyze", json={})
    check("/api/analyze 缺 code -> 400", r.status_code == 400)
    r = client.post("/api/analyze", json={"code": "12345"})
    check("/api/analyze 非法 code -> 400", r.status_code == 400)
    r = client.post("/api/analyze", json={"code": "600519", "horizon": 99})
    check("/api/analyze horizon 越界 -> 400", r.status_code == 400)
    # horizon=0 必须报错，不能被 `or` 静默换成默认值
    r = client.post("/api/analyze", json={"code": "600519", "horizon": 0})
    check("/api/analyze horizon=0 -> 400", r.status_code == 400)
    r = client.post("/api/analyze", json={"code": "600519", "horizon": -5})
    check("/api/analyze horizon 负数 -> 400", r.status_code == 400)
    r = client.post("/api/analyze", json={"code": "600519", "horizon": "abc"})
    check("/api/analyze horizon 非数字 -> 400", r.status_code == 400)

    check("/api/prediction/999999 -> 404", client.get("/api/prediction/999999").status_code == 404)
    check("/api/stats 200", client.get("/api/stats").status_code == 200)
    check("/api/predictions 200", client.get("/api/predictions").status_code == 200)
    check("/api/predictions 非法 symbol -> 400",
          client.get("/api/predictions", params={"symbol": "xx"}).status_code == 400)
    check("/docs 可用", client.get("/docs").status_code == 200)
    check("/openapi.json 可用", client.get("/openapi.json").status_code == 200)


def test_snapshot_degrades(client: TestClient) -> None:
    section("快照聚合的降级路径（akshare 缺失）")
    # 用 sys.modules 屏蔽 akshare，让每个 fetcher 都在 `import akshare` 处失败。
    #
    # **不能依赖"环境里东财正好被封"**：东财对境外机房 IP 的封锁是**间歇性**的
    # （根路径能返回 404，实际 API 却 RemoteDisconnected）。2026-12-10 实测同一份
    # 代码连跑两次，一次 93/0、一次 89/2 —— 取数偶尔成功，本用例就随机变红。
    # 屏蔽后测试真正离线（与文件头的"不联网"承诺一致），而且走的仍是真实的
    # safe() 降级链路：fetcher 抛异常 -> __error__ 标记 -> missing 清单 -> 422 短路。
    saved = sys.modules.get("akshare", _ABSENT)
    sys.modules["akshare"] = None
    try:
        r = client.get("/api/snapshot/600519")
        if r.status_code == 500:
            detail = r.json().get("detail", "")
            check("快照不应 500", False, detail[:200])
            return
        check("/api/snapshot 200", r.status_code == 200, str(r.status_code))
        body = r.json()
        snap = body["snapshot"]
        check("返回结构含 meta/technical/market",
              all(k in snap for k in ("meta", "technical", "market", "status")))
        check("数据源全挂时 missing 非空", len(snap["meta"]["missing"]) > 0,
              str(snap["meta"]["missing"]))
        check("technical 标记为错误而非崩溃", "__error__" in (snap.get("technical") or {}),
              str(snap.get("technical"))[:120])
        check("带免责声明", "投资建议" in body.get("disclaimer", ""))
        check("有耗时统计", body["elapsed_ms"] >= 0)

        # 数据不足时 analyze 必须短路成 422，不许白烧 token
        r = client.post("/api/analyze", json={"code": "600519"})
        check("数据不足 -> 422", r.status_code == 422, str(r.status_code))
        if r.status_code == 422:
            b = r.json()
            check("422 仍带 snapshot 供排查", isinstance(b.get("snapshot"), dict))
            check("422 标明 reason", b.get("reason") == "data_insufficient")
    finally:
        if saved is _ABSENT:
            sys.modules.pop("akshare", None)
        else:
            sys.modules["akshare"] = saved


def test_analyze_roundtrip(client: TestClient) -> None:
    section("analyze 全流程（桩替换数据源与 LLM）")
    calls = {"llm": 0}

    def fake_predict(snapshot, horizon=None):
        calls["llm"] += 1
        return dict(_FAKE_PREDICTION, horizon_days=int(horizon or 5)), {
            "model": "stub", "horizon": horizon, "attempts": 1,
            "prompt_tokens": 1234, "completion_tokens": 321}

    orig_snap, orig_pred = app_main.snap_mod.build_snapshot, app_main.predict
    app_main.snap_mod.build_snapshot = lambda sym, **kw: _fake_snapshot(sym.code)
    app_main.predict = fake_predict
    try:
        r = client.post("/api/analyze", json={"code": "600519", "horizon": 5})
        check("analyze 200", r.status_code == 200, f"{r.status_code} {str(r.text)[:300]}")
        if r.status_code != 200:
            return
        b = r.json()
        check("ok=True", b["ok"] is True)
        check("首次非缓存", b["cached"] is False)
        check("返回 pred_id", isinstance(b["pred_id"], int) and b["pred_id"] > 0)
        check("prediction 结构完整",
              b["prediction"]["direction"] == "看涨" and b["prediction"]["prob_up"] == 0.62)
        check("symbol 带后缀", b["symbol"] == "600519.SH")
        check("有 as_of_date", bool(b["as_of_date"]))
        check("LLM 被调用一次", calls["llm"] == 1)
        check("耗时被记录", b["timing_ms"]["llm"] >= 0 and b["timing_ms"]["snapshot"] >= 0)
        pid = b["pred_id"]

        # 幂等：同一份因子指纹不应重复调 LLM
        r2 = client.post("/api/analyze", json={"code": "600519", "horizon": 5})
        b2 = r2.json()
        check("二次调用命中缓存", b2.get("cached") is True and b2["pred_id"] == pid,
              str(b2.get("pred_id")))
        check("二次调用没有再调 LLM", calls["llm"] == 1, f"调用了 {calls['llm']} 次")

        # force=true 应绕过缓存再调一次，并覆盖同一条记录（不产生重复行）
        r3 = client.post("/api/analyze", json={"code": "600519", "horizon": 5, "force": True})
        b3 = r3.json()
        check("force 重新调用 LLM", calls["llm"] == 2, f"调用了 {calls['llm']} 次")
        check("force 复用同一条记录 id", b3["pred_id"] == pid, str(b3["pred_id"]))
        check("force 标记为非缓存", b3["cached"] is False)

        # horizon 不同 -> 不同记录
        r4 = client.post("/api/analyze", json={"code": "600519", "horizon": 1})
        check("不同 horizon 独立记录", r4.json()["pred_id"] != pid)

        # 落库内容正确
        stored = db.get_prediction(pid)
        check("predictions 表 symbol 存 6 位代码", stored["symbol"] == "600519")
        check("predictions 表存了名称与行业",
              stored["name"] == "测试股份" and stored["industry"] == "白酒")
        check("base_close 已记录（结算对齐用）", stored["base_close"] is not None)
        check("base_ret5d 已记录（动量基线用）", stored["base_ret5d"] is not None)
        check("snapshot 已落库可复现", isinstance(stored["snapshot"], dict))
        check("prompt_tokens 已记录", stored["prompt_tokens"] == 1234)

        # 列表接口
        lst = client.get("/api/predictions", params={"limit": 10}).json()
        check("列表含该条", any(x["id"] == pid for x in lst["items"]))
        check("列表带 summary 摘要",
              any(x.get("summary") for x in lst["items"]))
        # 600519 应当恰好 2 条：5日 + 1日；force 重跑覆盖同一行，不产生重复记录
        filtered = client.get("/api/predictions", params={"symbol": "sh600519"}).json()["items"]
        check("按标的过滤生效（且 force 未增行）",
              len(filtered) == 2 and all(x["symbol"] == "600519" for x in filtered),
              f"{len(filtered)} 条: {[x['horizon_days'] for x in filtered]}")
        check("过滤接受 sh600519 写法", len(filtered) == 2)

        # 单条详情
        one = client.get(f"/api/prediction/{pid}").json()
        check("详情接口返回完整预测", one["prediction"]["id"] == pid)
    finally:
        app_main.snap_mod.build_snapshot = orig_snap
        app_main.predict = orig_pred


def test_evaluate_roundtrip(client: TestClient) -> None:
    section("结算回填链路")
    # 造一条 10 个交易日前生成、horizon=5 的预测：桩 K 线里那之后涨了，应当判"命中"
    old_dates = _trade_dates(60, end=datetime.now() - timedelta(days=12))
    as_of = old_dates[-1]
    pid, _ = db.save_prediction(
        symbol="600519", name="测试股份", industry="白酒", as_of_date=as_of,
        horizon_days=5, payload=dict(_FAKE_PREDICTION), snapshot=None,
        snapshot_hash="settle-test", base_close=100.0, base_ret5d=0.0, model="stub")

    orig = quote.get_kline
    quote.get_kline = lambda code, adjust="hfq", days=250: _fake_kline(code, n=days,
                                                                     end=datetime.now())
    try:
        # 桩 K 线以"今天"结尾，as_of 是 12 天前 -> 之间应有 >= 5 个交易日，可结算
        r = client.post("/api/evaluate")
        check("/api/evaluate 200", r.status_code == 200, str(r.text)[:200])
        res = r.json()["result"]
        check("扫描到了未结算预测", res["scanned"] >= 1, str(res))
        check("成功结算 1 条", res["settled"] == 1, str(res))
        settled = res["results"][0] if res["results"] else {}
        check("结算到目标预测", settled.get("id") == pid, str(settled))
        check("实际收益为正（桩数据末尾上涨）",
              (settled.get("actual_ret_pct") or 0) > 0, str(settled))
        check("看涨 + 上涨 -> 命中", settled.get("hit") == 1, str(settled))
        check("Brier 已计算", settled.get("brier") is not None
              and 0 <= settled["brier"] <= 1, str(settled))
        check("Brier = (0.62-1)^2", abs(settled.get("brier", 0) - (0.62 - 1) ** 2) < 1e-6,
              str(settled.get("brier")))
        check("结算日被记录", bool(settled.get("settle_date")))

        # 幂等：再跑一次不应重复结算
        res2 = client.post("/api/evaluate").json()["result"]
        check("二次结算不重复", res2["settled"] == 0, str(res2))

        # 详情接口必须带出结算结果（曾经漏 join outcomes 导致恒为 null）
        detail = client.get(f"/api/prediction/{pid}").json()
        check("详情接口带出结算结果",
              detail["outcome"] is not None and detail["outcome"]["hit"] == 1,
              str(detail["outcome"]))

        # 统计随之更新
        st = r.json()["stats"]
        check("统计已计入该条", st["resolved"] >= 1, str(st.get("resolved")))
        check("统计给出结论", bool(st["criteria"]["verdict"]))
        check("统计含基线对比", "always_up" in st["baselines"])

        # force 覆盖：payload 更新，且旧 outcome 被清除（否则统计会对应到旧观点）
        db.save_prediction(
            symbol="600519", name="测试股份", industry="白酒", as_of_date=as_of,
            horizon_days=5, payload=dict(_FAKE_PREDICTION, direction="看跌", prob_up=0.30),
            snapshot=None, snapshot_hash="settle-test", base_close=100.0,
            base_ret5d=0.0, model="stub", force=True)
        after = db.get_prediction(pid)
        check("force 覆盖 payload", after["payload"]["direction"] == "看跌"
              and after["prob_up"] == 0.30, str(after["payload"].get("direction")))
        check("force 清除旧 outcome", after.get("evaluated_at") is None, str(after.get("brier")))
        check("force 覆盖后统计样本减 1",
              client.get("/api/stats").json()["stats"]["resolved"] == st["resolved"] - 1)

        # 重新结算应按新 payload 打分：看涨->看跌，实际上涨 -> 变成未命中
        res3 = client.post("/api/evaluate").json()["result"]
        check("force 后可重新结算", res3["settled"] == 1, str(res3))
        if res3["results"]:
            check("按新方向判定为未命中", res3["results"][0]["hit"] == 0,
                  str(res3["results"][0]))
            # Brier = (prob_up - up)^2 = (0.30 - 1)^2 = 0.49；实际上涨而模型看跌 -> 重罚
            check("Brier 用新概率计算",
                  abs(res3["results"][0]["brier"] - (0.30 - 1) ** 2) < 1e-6,
                  str(res3["results"][0]["brier"]))
    finally:
        quote.get_kline = orig


def test_llm_failure_path(client: TestClient) -> None:
    section("LLM 失败路径")
    from app.llm import LLMError

    orig_snap, orig_pred = app_main.snap_mod.build_snapshot, app_main.predict
    app_main.snap_mod.build_snapshot = lambda sym, **kw: _fake_snapshot(sym.code)

    def boom(snapshot, horizon=None):
        raise LLMError("上游模型返回空内容")

    app_main.predict = boom
    try:
        r = client.post("/api/analyze", json={"code": "000001", "horizon": 5})
        check("LLM 失败 -> 502", r.status_code == 502, str(r.status_code))
        check("502 带可读原因", "空内容" in r.json().get("detail", ""), str(r.json())[:200])

        snap = _fake_snapshot("000001")
        check("LLM 失败不落库",
              db.find_prediction("000001", snap["meta"]["as_of_date"], 5,
                                 snapshot_hash(snap)) is None)
    finally:
        app_main.snap_mod.build_snapshot = orig_snap
        app_main.predict = orig_pred


def test_structural_gaps_surfaced(client: TestClient) -> None:
    """腾讯源下的结构性缺失必须一路透传到 API 响应，前端才能区分"故障"和"能力边界"。"""
    section("结构性缺失透传（腾讯源）")
    from app.factors import source

    snap = _fake_snapshot("600519")
    gaps = source.TENCENT_GAPS
    snap["meta"]["data_source"] = "tencent"
    snap["fund_flow"] = source.gap_error("fund_flow", "fund_flow")
    snap["news"] = source.gap_error("news", "news")
    snap["events"] = source.gap_error("events", "events")
    snap["market"]["breadth"] = source.gap_error("breadth", "market.breadth")
    # 再混入一个偶发失败，验证两者不会混淆
    snap["valuation"] = {"__error__": "valuation: ConnectionError 超时"}
    # 让 technical 变成错误，触发 422 短路分支
    snap["technical"] = {"__error__": "technical: 无K线数据"}

    transient, structural, detail = app_main.snap_mod._scan_missing(snap)
    # technical 也算偶发失败（上面为了触发 422 故意把它设成 __error__）
    check("偶发失败归入 missing", set(transient) == {"technical", "valuation"}, str(transient))
    check("结构性缺失归入 unavailable",
          set(structural) == {"fund_flow", "news", "events", "market.breadth"}, str(structural))
    check("两类不重叠", not (set(transient) & set(structural)))
    check("detail 覆盖两类", len(detail) == 6, str(sorted(detail)))
    check("结构性原因可追溯到 TENCENT_GAPS",
          any(g in detail["news"] for g in gaps.values()), detail["news"])

    orig_snap = app_main.snap_mod.build_snapshot
    app_main.snap_mod.build_snapshot = lambda sym, **kw: snap
    try:
        r = client.post("/api/analyze", json={"code": "600519", "horizon": 5})
        check("数据不足仍 422", r.status_code == 422, str(r.status_code))
        b = r.json()
        check("422 响应带 data_source", b.get("data_source") == "tencent", str(b.get("data_source")))
        check("422 响应分别给出 missing / unavailable",
              "unavailable" in b and "missing" in b, str(sorted(b)))
        # /api/analyze 的 422 里 missing 来自 meta，需先把扫描结果写回 meta 才准确
    finally:
        app_main.snap_mod.build_snapshot = orig_snap


def main() -> int:
    print("=" * 64)
    print("stock-forecast MVP · API 层离线自检")
    print(f"临时数据库: {os.environ['DB_PATH']}")
    print("=" * 64)

    with TestClient(app_main.app) as client:
        test_routes(client)
        test_snapshot_degrades(client)
        test_analyze_roundtrip(client)
        test_evaluate_roundtrip(client)
        test_llm_failure_path(client)
        test_structural_gaps_surfaced(client)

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
