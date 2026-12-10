"""进程内定时任务。

MVP 不起 Celery/Redis —— APScheduler 跑在 uvicorn 进程里就够了。
代价是：多 worker（uvicorn --workers N）会重复触发，所以 Dockerfile 里固定单 worker。
"""

from __future__ import annotations

import logging

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from app import db, evaluate
from app.config import settings

log = logging.getLogger("scheduler")

_scheduler: BackgroundScheduler | None = None


def _job_evaluate() -> None:
    """收盘后结算到期预测。留 45 分钟是给免费数据源落地当日收盘数据的时间。"""
    try:
        res = evaluate.evaluate_due()
        log.info(
            "定时结算完成: 扫描 %d / 结算 %d / 未到期 %d",
            res["scanned"], res["settled"], res["pending"],
        )
    except Exception:  # noqa: BLE001
        log.exception("定时结算任务失败")


def _job_purge_cache() -> None:
    try:
        n = db.cache_purge()
        log.info("清理过期缓存 %d 条", n)
    except Exception:  # noqa: BLE001
        log.exception("缓存清理任务失败")


def start() -> BackgroundScheduler:
    global _scheduler
    if _scheduler is not None:
        return _scheduler

    tz = settings.timezone
    s = BackgroundScheduler(timezone=tz)

    # 周一到周五收盘后结算。节假日会白跑一次，但 evaluate_due 本身是幂等的，无害。
    s.add_job(
        _job_evaluate,
        CronTrigger(
            day_of_week="mon-fri",
            hour=settings.evaluate_hour,
            minute=settings.evaluate_minute,
            timezone=tz,
        ),
        id="evaluate_due",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    s.add_job(
        _job_purge_cache,
        CronTrigger(hour=3, minute=30, timezone=tz),
        id="purge_cache",
        replace_existing=True,
        misfire_grace_time=1800,
    )

    s.start()
    _scheduler = s
    log.info(
        "定时任务已启动: 结算 %02d:%02d (周一至周五), 缓存清理 03:30, 时区 %s",
        settings.evaluate_hour, settings.evaluate_minute, tz,
    )
    return s


def shutdown() -> None:
    global _scheduler
    if _scheduler is not None:
        try:
            _scheduler.shutdown(wait=False)
        except Exception:  # noqa: BLE001
            log.warning("调度器关闭异常", exc_info=True)
        _scheduler = None


def jobs() -> list[dict]:
    if _scheduler is None:
        return []
    return [
        {
            "id": j.id,
            "next_run": j.next_run_time.isoformat() if j.next_run_time else None,
        }
        for j in _scheduler.get_jobs()
    ]
