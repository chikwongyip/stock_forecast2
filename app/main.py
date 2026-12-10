"""FastAPI 入口。

所有路由都定义成 **同步 def**（不是 async def）：
AKShare 底层是阻塞的 requests，放进 async 路由会卡死事件循环，
连 /health 都跟着超时。同步路由由 FastAPI 自动丢到线程池，互不影响。
"""

from __future__ import annotations

import json
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Body, FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse

from app import __version__, db, evaluate, scheduler, snapshot as snap_mod
from app.config import settings, setup_logging
from app.factors import source
from app.factors.base import is_error
from app.llm import LLMError, predict
from app.normalize import InvalidSymbol, normalize
from app import plain as plain_mod

setup_logging()
log = logging.getLogger("main")

TEMPLATE = Path(__file__).parent / "templates" / "index.html"

DISCLAIMER = (
    "本工具仅用于技术研究与信息整理，不构成任何投资建议或买卖推荐。"
    "数据来源为第三方免费接口，可能延迟、缺失或错误。"
    "LLM 预测股价方向的能力未获学术或实证支持，请独立判断并自担风险。"
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    for w in settings.warnings:
        log.warning("配置: %s", w)
    if not settings.llm_ready:
        log.warning(
            "LLM_API_KEY 未配置或仍是示例值 —— /api/snapshot 可用，/api/analyze 会报错"
        )
    scheduler.start()
    log.info("stock-forecast MVP v%s 启动完成", __version__)
    try:
        yield
    finally:
        scheduler.shutdown()


app = FastAPI(
    title="A股 LLM 因子归因 MVP",
    version=__version__,
    description="结构化归因 + 概率化观点 + 可验证记录。不是荐股工具。",
    lifespan=lifespan,
)


# ------------------------------------------------------------------ 页面与健康

@app.get("/", include_in_schema=False)
def index():
    if not TEMPLATE.exists():
        return JSONResponse({"error": "templates/index.html 缺失"}, status_code=500)
    return FileResponse(str(TEMPLATE), media_type="text/html; charset=utf-8")


@app.get("/health")
def health():
    return {
        "status": "ok",
        "version": __version__,
        "llm_ready": settings.llm_ready,
        "llm_model": settings.llm_model,
        "data_source": source.detect(),
        "data_source_config": settings.data_source,
        "unavailable_factors": sorted(source.gaps()),
        "db": str(db.db_file()),
        "counts": db.counts(),
        "jobs": scheduler.jobs(),
        "warnings": settings.warnings,
    }


@app.post("/api/source/reset")
def api_source_reset():
    """网络环境变了（例如挂上/撤掉境内代理）后强制重新探测数据源，不用等 30 分钟缓存过期。"""
    source.reset()
    return {"data_source": source.detect(), "unavailable_factors": sorted(source.gaps())}


# ------------------------------------------------------------------ 因子快照

@app.get("/api/snapshot/{code}")
def api_snapshot(code: str, bars: int = Query(default=30, ge=5, le=120)):
    """只聚合因子，不调 LLM。调试与省钱用。"""
    try:
        sym = normalize(code)
    except InvalidSymbol as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    t0 = time.perf_counter()
    try:
        snap = snap_mod.build_snapshot(sym, include_kline_bars=bars)
    except Exception as e:  # noqa: BLE001
        log.exception("快照聚合失败: %s", code)
        raise HTTPException(status_code=500, detail=f"快照聚合失败: {type(e).__name__}: {e}") from e

    return {
        "elapsed_ms": int((time.perf_counter() - t0) * 1000),
        "disclaimer": DISCLAIMER,
        "snapshot": snap,
    }


# ------------------------------------------------------------------ LLM 预测

@app.post("/api/analyze")
def api_analyze(payload: dict = Body(default_factory=dict)):
    """code + horizon -> {snapshot, prediction, pred_id}。

    同一交易日、同一份因子指纹会直接复用上次结果（省 token），
    需要强制重跑就传 {"force": true}。
    """
    code = payload.get("code") or payload.get("symbol")
    if not code:
        raise HTTPException(status_code=400, detail="缺少 code 字段")

    try:
        sym = normalize(code)
    except InvalidSymbol as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    # 显式判 None，不要用 `or`：否则 horizon=0 会被静默换成默认值，而不是报错
    raw_horizon = payload.get("horizon")
    horizon = settings.horizon_days if raw_horizon is None else raw_horizon
    try:
        horizon = int(horizon)
    except (TypeError, ValueError) as e:
        raise HTTPException(status_code=400, detail=f"horizon 必须是整数: {raw_horizon!r}") from e
    if not 1 <= horizon <= 20:
        raise HTTPException(status_code=400, detail="horizon 需在 1~20 个交易日之间")

    force = bool(payload.get("force"))
    t0 = time.perf_counter()

    snap = snap_mod.build_snapshot(sym)
    t_snap = time.perf_counter() - t0

    # 数据不足直接短路：不浪费 token 去问一个没有 K 线的标的
    if is_error(snap.get("technical")):
        return JSONResponse(
            {
                "ok": False,
                "reason": "data_insufficient",
                "detail": snap["technical"]["__error__"],
                "symbol": sym.full,
                "status": snap.get("status"),
                "data_source": snap.get("meta", {}).get("data_source"),
                "missing": snap.get("meta", {}).get("missing", []),
                "unavailable": snap.get("meta", {}).get("unavailable", []),
                "snapshot": snap,
                "disclaimer": DISCLAIMER,
                "elapsed_ms": int((time.perf_counter() - t0) * 1000),
            },
            status_code=422,
        )

    as_of = snap.get("meta", {}).get("as_of_date")
    sha = snap_mod.snapshot_hash(snap)

    if not force:
        existed = db.find_prediction(sym.code, as_of or "", horizon, sha)
        if existed:
            pv, pt = _plain_view(
                existed["payload"], snap,
                symbol=sym.full,
                name=(snap.get("identity") or {}).get("name") or existed.get("name"),
                as_of=as_of,
                base_close=existed.get("base_close"),
                outcome=_outcome_of(existed),
            )
            return {
                "ok": True,
                "cached": True,
                "pred_id": existed["id"],
                "symbol": sym.full,
                "as_of_date": as_of,
                "horizon_days": horizon,
                "prediction": existed["payload"],
                "plain": pv,
                "plain_text": pt,
                "outcome": _outcome_of(existed),
                "snapshot": snap,
                "timing_ms": {"snapshot": int(t_snap * 1000), "llm": 0},
                "disclaimer": DISCLAIMER,
            }

    t1 = time.perf_counter()
    try:
        pred, meta = predict(snap, horizon=horizon)
    except LLMError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e
    except Exception as e:  # noqa: BLE001
        log.exception("LLM 调用异常")
        raise HTTPException(status_code=502, detail=f"LLM 调用失败: {type(e).__name__}: {e}") from e
    t_llm = time.perf_counter() - t1

    base_close = snap_mod.base_close_from(snap)
    base_ret5d = (snap.get("technical") or {}).get("ret_5d_pct")

    pred_id, created = db.save_prediction(
        symbol=sym.code,
        name=(snap.get("identity") or {}).get("name"),
        industry=(snap.get("identity") or {}).get("industry"),
        as_of_date=as_of or "",
        horizon_days=horizon,
        payload=pred,
        snapshot=snap,
        snapshot_hash=sha,
        base_close=base_close,
        base_ret5d=base_ret5d,
        model=meta.get("model"),
        prompt_tokens=meta.get("prompt_tokens"),
        force=force,
    )

    # 落库后立刻试结算一次：如果 as_of 已经很旧（比如补录历史），当场就能出结果
    try:
        stored = db.get_prediction(pred_id)
        if stored:
            evaluate.evaluate_one(stored)
    except Exception:  # noqa: BLE001
        log.warning("即时结算失败（忽略）", exc_info=True)

    pv, pt = _plain_view(
        pred, snap,
        symbol=sym.full,
        name=(snap.get("identity") or {}).get("name"),
        as_of=as_of,
        base_close=base_close,
        outcome=None,
    )
    return {
        "ok": True,
        "cached": not created,
        "pred_id": pred_id,
        "symbol": sym.full,
        "as_of_date": as_of,
        "horizon_days": horizon,
        "prediction": pred,
        # 给普通用户看的人话版：结构化字段 + 可直接粘贴的纯文本，
        # 由 app/plain.py 确定性翻译而来，不额外调用 LLM
        "plain": pv,
        "plain_text": pt,
        "llm_meta": meta,
        "timing_ms": {"snapshot": int(t_snap * 1000), "llm": int(t_llm * 1000)},
        "warnings": (snap.get("status") or {}).get("warnings", []),
        "missing": snap.get("meta", {}).get("missing", []),
        "snapshot": snap,
        "disclaimer": DISCLAIMER,
    }


def _plain_view(
    payload: dict | None,
    snap: dict | None,
    *,
    symbol: str | None = None,
    name: str | None = None,
    as_of: str | None = None,
    base_close: float | None = None,
    outcome: dict | None = None,
) -> tuple[dict, str]:
    """人话版视图：把预测 JSON 翻译成普通用户能读懂的结构 + 纯文本。

    **纯确定性翻译，不再调一次 LLM**——不额外花钱、不引入新的编造风险、结果可复现。
    字段解释以 app/factors/*.py 的真实算法为准，不照抄模型自己的解说
    （实测模型会把 vol_ratio_5d 的"前5日均量"解说成"20日均值"）。
    """
    view = plain_mod.plain_prediction(
        payload or {},
        snap or {},
        symbol=symbol,
        name=name,
        as_of=as_of,
        base_close=base_close,
        outcome=outcome,
    )
    return view, plain_mod.render_text(view)


def _outcome_of(pred: dict) -> dict | None:
    if not pred.get("evaluated_at"):
        return None
    return {
        "settle_date": pred.get("settle_date"),
        "actual_ret_pct": pred.get("actual_ret_pct"),
        "hit": pred.get("hit"),
        "brier": pred.get("brier"),
    }


# ------------------------------------------------------------------ 记录与统计

@app.get("/api/predictions")
def api_predictions(
    limit: int = Query(default=50, ge=1, le=500),
    symbol: str | None = Query(default=None),
):
    code = None
    if symbol:
        try:
            code = normalize(symbol).code
        except InvalidSymbol as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    rows = db.list_predictions(limit=limit, symbol=code)
    return {
        "count": len(rows),
        "counts": db.counts(),
        "items": [
            {
                "id": r["id"],
                "symbol": r["symbol"],
                "name": r.get("name"),
                "industry": r.get("industry"),
                "created_at": r["created_at"],
                "as_of_date": r["as_of_date"],
                "horizon_days": r["horizon_days"],
                "direction": r["direction"],
                "prob_up": r.get("prob_up"),
                "confidence": r.get("confidence"),
                "model": r.get("model"),
                "summary": (r.get("payload") or {}).get("summary"),
                "outcome": _outcome_of(r),
            }
            for r in rows
        ],
    }


def _row_plain(row: dict) -> tuple[dict, str]:
    """从一条数据库记录生成人话版。snapshot 可能是 dict 或 JSON 字符串。"""
    snap = row.get("snapshot")
    if isinstance(snap, str):
        try:
            snap = json.loads(snap)
        except json.JSONDecodeError:
            snap = {}
    return _plain_view(
        row.get("payload"), snap or {},
        symbol=row.get("symbol"), name=row.get("name"),
        as_of=row.get("as_of_date"), base_close=row.get("base_close"),
        outcome=_outcome_of(row),
    )


@app.get("/api/prediction/{pred_id}")
def api_prediction(pred_id: int):
    row = db.get_prediction(pred_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"预测 {pred_id} 不存在")
    pv, pt = _row_plain(row)
    return {
        "prediction": row,
        "plain": pv,
        "plain_text": pt,
        "outcome": _outcome_of(row),
        "disclaimer": DISCLAIMER,
    }


@app.get("/api/prediction/{pred_id}/plain", include_in_schema=False)
def api_prediction_plain(pred_id: int):
    """人话版纯文本。给终端 / curl / 微信粘贴用，不是 JSON。"""
    row = db.get_prediction(pred_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"预测 {pred_id} 不存在")
    return PlainTextResponse(_row_plain(row)[1], media_type="text/plain; charset=utf-8")


@app.get("/api/stats")
def api_stats():
    return {"stats": evaluate.compute_stats(), "disclaimer": DISCLAIMER}


@app.post("/api/evaluate")
def api_evaluate(limit: int = Query(default=500, ge=1, le=5000)):
    """手动触发结算。定时任务之外想立刻看结果时用。"""
    try:
        res = evaluate.evaluate_due(limit=limit)
    except Exception as e:  # noqa: BLE001
        log.exception("手动结算失败")
        raise HTTPException(status_code=500, detail=f"结算失败: {type(e).__name__}: {e}") from e
    return {"result": res, "stats": evaluate.compute_stats()}

