"""第四步：预测落库后的自动验证。

**没有这一步，你永远不知道模型是不是在胡说。**

结算口径：
- 用后复权(hfq)收盘价算 T+N 实际收益 —— 前复权会随除权漂移，导致同一笔预测
  在不同日期结算出不同结果。
- N 是**交易日**而不是自然日，直接从 K 线序列往后数，天然规避节假日。
- 到期没数据就跳过，不写半截结果。

命中判定：
- 看涨 -> actual > 0 命中
- 看跌 -> actual < 0 命中
- 震荡 -> |actual| <= FLAT_BAND_PCT 命中
  （震荡必须给一个带宽，否则"猜震荡"永远命中或永远不命中，统计毫无意义）
"""

from __future__ import annotations

import logging

from app import db
from app.factors import quote
from app.llm import FLAT_BAND_PCT

log = logging.getLogger("evaluate")


def _kline(code: str) -> list[dict]:
    # days 与 snapshot 保持一致(250)，才能命中同一条缓存，不额外打接口
    return quote.get_kline(code, adjust="hfq", days=250)


def score(direction: str, actual: float) -> int:
    if direction == "看涨":
        return 1 if actual > 0 else 0
    if direction == "看跌":
        return 1 if actual < 0 else 0
    return 1 if abs(actual) <= FLAT_BAND_PCT else 0


def evaluate_one(pred: dict) -> dict | None:
    """结算单条预测。未到期或数据不足返回 None。"""
    code = str(pred["symbol"]).split(".")[0]
    as_of = pred["as_of_date"]
    horizon = int(pred["horizon_days"] or 5)

    try:
        kline = _kline(code)
    except Exception as e:  # noqa: BLE001
        log.warning("结算 %s 取 K 线失败: %s", code, e)
        return None

    got = quote.forward_return(kline, as_of, horizon)
    if got is None:
        return None  # 还没到期
    actual, settle_date = got

    prob_up = pred.get("prob_up")
    up = 1 if actual > 0 else 0
    hit = score(pred["direction"], actual)
    brier = None if prob_up is None else round((float(prob_up) - up) ** 2, 6)

    db.save_outcome(
        int(pred["id"]),
        actual_ret_pct=actual,
        up=up,
        hit=hit,
        # 缺失就写 NULL，不能兜成 0.0：Brier 的 0.0 是"完美预测"，
        # 兜成 0.0 会把一个缺失值当满分计入均值，让统计静默变好看。
        brier=brier,
        settle_date=settle_date,
    )
    return {
        "id": pred["id"],
        "symbol": pred["symbol"],
        "direction": pred["direction"],
        "prob_up": prob_up,
        "actual_ret_pct": actual,
        "settle_date": settle_date,
        "hit": hit,
        "brier": brier,
    }


def evaluate_due(limit: int = 500) -> dict:
    """扫描所有未结算预测，能算的都算掉。定时任务与手动触发共用。"""
    out = {"scanned": 0, "settled": 0, "pending": 0, "results": [], "errors": []}
    for pred in db.unresolved_predictions(limit):
        out["scanned"] += 1
        try:
            res = evaluate_one(pred)
        except Exception as e:  # noqa: BLE001
            log.exception("结算 pred_id=%s 异常", pred.get("id"))
            out["errors"].append({"id": pred.get("id"), "error": f"{type(e).__name__}: {e}"})
            continue
        if res is None:
            out["pending"] += 1
        else:
            out["settled"] += 1
            out["results"].append(res)
    if out["settled"]:
        log.info("本次结算 %d 条，仍有 %d 条未到期", out["settled"], out["pending"])
    return out


# ------------------------------------------------------------------ 统计

_BUCKETS = [
    (0.00, 0.25, "0.00-0.25 强烈看跌"),
    (0.25, 0.45, "0.25-0.45 偏跌"),
    (0.45, 0.55, "0.45-0.55 无观点"),
    (0.55, 0.75, "0.55-0.75 偏涨"),
    (0.75, 1.01, "0.75-1.00 强烈看涨"),
]


def compute_stats() -> dict:
    """命中率 / Brier / 校准 / 基线对比。

    基线是这套统计的核心 —— 不与基线比的命中率毫无意义：
    A 股长期略偏多头，"永远猜涨"本身就有 50%+ 的命中率。
    """
    rows = db.joined_for_stats()
    n = len(rows)
    base: dict = {
        "resolved": n,
        "counts": db.counts(),
        "cache": db.cache_stats(),
        "flat_band_pct": FLAT_BAND_PCT,
    }
    if n == 0:
        base["message"] = "还没有已结算的预测。T+5 的预测需要至少 5 个交易日后才能验证。"
        return base

    ups = [r["up"] for r in rows]
    hits = [r["hit"] for r in rows]
    briers = [r["brier"] for r in rows if r["brier"] is not None]
    actuals = [r["actual_ret_pct"] for r in rows if r["actual_ret_pct"] is not None]
    probs = [r["prob_up"] for r in rows if r["prob_up"] is not None]

    hit_rate = sum(hits) / n
    up_rate = sum(ups) / n

    # ---- 基线 1：永远猜涨 ----
    always_up_hit = up_rate
    always_up_brier = sum((1.0 - u) ** 2 for u in ups) / n

    # ---- 基线 2：永远 50% ----
    random_brier = 0.25

    # ---- 基线 3：纯动量（预测时 5 日涨则看涨，跌则看跌）----
    mom = [r for r in rows if r.get("base_ret5d") is not None]
    mom_hit = None
    if mom:
        mom_hit = sum(
            1 for r in mom
            if (r["base_ret5d"] > 0 and r["up"] == 1) or (r["base_ret5d"] <= 0 and r["up"] == 0)
        ) / len(mom)

    # ---- 校准分桶：预测概率 vs 实际上涨频率 ----
    calibration = []
    for lo, hi, label in _BUCKETS:
        grp = [r for r in rows if r["prob_up"] is not None and lo <= r["prob_up"] < hi]
        if not grp:
            continue
        calibration.append(
            {
                "bucket": label,
                "n": len(grp),
                "avg_prob_up": round(sum(r["prob_up"] for r in grp) / len(grp), 3),
                "actual_up_rate": round(sum(r["up"] for r in grp) / len(grp), 3),
            }
        )

    # ---- 分层 ----
    def group_by(key: str) -> list[dict]:
        buckets: dict[str, list[dict]] = {}
        for r in rows:
            buckets.setdefault(str(r.get(key) or "未知"), []).append(r)

        def mean(field: str, group: list[dict], digits: int) -> float | None:
            """分子分母必须同源：只对有值的条目求平均。

            曾经分子过滤 None、分母用 len(group)，一旦组内有缺失值，
            均值就会被系统性拉低（缺一条等于给全组记了个 0）。
            没有可用值时返回 None，由前端渲染成 "—"。
            """
            vals = [x[field] for x in group if x.get(field) is not None]
            return round(sum(vals) / len(vals), digits) if vals else None

        return [
            {
                key: k,
                "n": len(v),
                "hit_rate": round(sum(x["hit"] for x in v) / len(v), 3),
                "avg_brier": mean("brier", v, 4),
                "avg_actual_ret_pct": mean("actual_ret_pct", v, 3),
            }
            for k, v in sorted(buckets.items(), key=lambda kv: -len(kv[1]))
        ]

    best_baseline_hit = max(
        x for x in (always_up_hit, 0.5, mom_hit if mom_hit is not None else 0.0)
    )
    avg_brier = sum(briers) / len(briers) if briers else None

    base.update(
        {
            "model": {
                "hit_rate": round(hit_rate, 4),
                "avg_brier": round(avg_brier, 4) if avg_brier is not None else None,
                "avg_prob_up": round(sum(probs) / len(probs), 3) if probs else None,
                "avg_actual_ret_pct": round(sum(actuals) / len(actuals), 3) if actuals else None,
            },
            "baselines": {
                "always_up": {
                    "hit_rate": round(always_up_hit, 4),
                    "brier": round(always_up_brier, 4),
                    "note": "A 股长期略偏多头，这是最强的朴素基线",
                },
                "random_50": {"hit_rate": 0.5, "brier": random_brier, "note": "纯随机"},
                "momentum_5d": {
                    "hit_rate": round(mom_hit, 4) if mom_hit is not None else None,
                    "n": len(mom),
                    "note": "无 LLM 的规则基线：预测时 5 日涨则看涨",
                },
            },
            "calibration": calibration,
            "by_direction": group_by("direction"),
            "by_confidence": group_by("confidence"),
            "by_horizon": group_by("horizon_days"),
            "criteria": {
                "hit_beats_baseline": {
                    "pass": hit_rate >= best_baseline_hit if n >= 20 else None,
                    "model": round(hit_rate, 4),
                    "best_baseline": round(best_baseline_hit, 4),
                    "need_n": 20,
                },
                "brier_below_random": {
                    "pass": avg_brier < random_brier if avg_brier is not None and n >= 20 else None,
                    "model": round(avg_brier, 4) if avg_brier is not None else None,
                    "threshold": random_brier,
                    "need_n": 20,
                },
                "verdict": None,
            },
        }
    )

    c = base["criteria"]
    if n < 20:
        c["verdict"] = f"样本仅 {n} 条(<20)，统计不显著，先攒数据再下结论"
    elif c["hit_beats_baseline"]["pass"] and c["brier_below_random"]["pass"]:
        c["verdict"] = "命中率跑赢最优朴素基线且 Brier < 0.25：概率有一定信息量"
    elif c["brier_below_random"]["pass"]:
        c["verdict"] = "概率校准尚可但方向命中率未跑赢基线：继续迭代因子，不要换更大的模型"
    else:
        c["verdict"] = "未达标：先查因子缺失率与提示词，而不是加大模型"

    return base
