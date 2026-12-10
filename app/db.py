"""SQLite 存储层：cache / predictions / outcomes。

设计取舍：
- 每次操作开一个短连接。因子层用 ThreadPoolExecutor 并发抓取，
  共享单连接会撞 sqlite3 的 check_same_thread 限制，短连接 + WAL 反而最省心。
- 不做 ORM。MVP 三张表，裸 SQL 更容易看懂和迁移到 PG。
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from app.config import resolve_db_path

log = logging.getLogger("db")

_DB_FILE: Path | None = None


SCHEMA = """
CREATE TABLE IF NOT EXISTS cache (
    k          TEXT PRIMARY KEY,
    v          TEXT NOT NULL,
    src        TEXT,
    expire_at  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cache_expire ON cache(expire_at);

CREATE TABLE IF NOT EXISTS predictions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol        TEXT NOT NULL,
    name          TEXT,
    industry      TEXT,
    created_at    TEXT NOT NULL,          -- 预测生成时刻(ISO, 含时区)
    as_of_date    TEXT NOT NULL,          -- 因子数据的最后交易日 YYYY-MM-DD
    horizon_days  INTEGER NOT NULL,
    direction     TEXT NOT NULL,
    prob_up       REAL,
    confidence    TEXT,
    model         TEXT,
    base_close    REAL,                   -- as_of_date 的后复权收盘价，验证时对齐用
    base_ret5d    REAL,                   -- 预测时 5 日收益率，纯动量基线用
    payload       TEXT NOT NULL,          -- LLM 完整结构化输出
    snapshot      TEXT,                   -- 喂给 LLM 的因子快照(可复现)
    snapshot_hash TEXT,
    prompt_tokens INTEGER,
    UNIQUE(symbol, as_of_date, horizon_days, snapshot_hash)
);
CREATE INDEX IF NOT EXISTS idx_pred_symbol ON predictions(symbol, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_pred_asof ON predictions(as_of_date);

CREATE TABLE IF NOT EXISTS outcomes (
    pred_id        INTEGER PRIMARY KEY,
    evaluated_at   TEXT NOT NULL,
    settle_date    TEXT,                  -- 实际用于结算的交易日
    actual_ret_pct REAL,
    up             INTEGER,               -- 1 涨 / 0 跌或平
    hit            INTEGER,               -- 方向是否命中(震荡有独立判定,见 evaluate.py)
    brier          REAL,
    FOREIGN KEY(pred_id) REFERENCES predictions(id) ON DELETE CASCADE
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def db_file() -> Path:
    global _DB_FILE
    if _DB_FILE is None:
        _DB_FILE = resolve_db_path()
        log.info("SQLite 路径: %s", _DB_FILE)
    return _DB_FILE


@contextmanager
def connect():
    conn = sqlite3.connect(str(db_file()), timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    db_file().parent.mkdir(parents=True, exist_ok=True)
    with connect() as c:
        c.executescript("PRAGMA journal_mode=WAL;")
        c.executescript(SCHEMA)
    log.info("数据库初始化完成")


# ---------------------------------------------------------------- cache

def cache_get(key: str) -> str | None:
    now = int(time.time())
    with connect() as c:
        row = c.execute(
            "SELECT v FROM cache WHERE k=? AND expire_at>?", (key, now)
        ).fetchone()
    return row["v"] if row else None


def cache_set(key: str, value: str, ttl: int, src: str | None = None) -> None:
    """ttl<=0 表示立刻过期（expire_at == now，而 cache_get 要求 expire_at > now）。"""
    with connect() as c:
        c.execute(
            "INSERT INTO cache(k,v,src,expire_at) VALUES(?,?,?,?) "
            "ON CONFLICT(k) DO UPDATE SET v=excluded.v, src=excluded.src, "
            "expire_at=excluded.expire_at",
            (key, value, src, int(time.time()) + max(int(ttl), 0)),
        )


def cache_purge() -> int:
    with connect() as c:
        cur = c.execute("DELETE FROM cache WHERE expire_at<=?", (int(time.time()),))
        return cur.rowcount or 0


def cache_stats() -> dict[str, int]:
    with connect() as c:
        total = c.execute("SELECT COUNT(*) n FROM cache").fetchone()["n"]
        alive = c.execute(
            "SELECT COUNT(*) n FROM cache WHERE expire_at>?", (int(time.time()),)
        ).fetchone()["n"]
    return {"total": total, "alive": alive, "expired": max(total - alive, 0)}


# ---------------------------------------------------------------- predictions

def save_prediction(
    *,
    symbol: str,
    name: str | None,
    industry: str | None,
    as_of_date: str,
    horizon_days: int,
    payload: dict,
    snapshot: dict | None,
    snapshot_hash: str,
    base_close: float | None,
    base_ret5d: float | None,
    model: str | None,
    prompt_tokens: int | None = None,
    force: bool = False,
) -> tuple[int, bool]:
    """落库。返回 (id, written)。

    同一标的 + 同一 as_of 交易日 + 同一 horizon + 同一快照哈希 只保留一条，
    避免用户连点两次就烧两份 token。命中重复时默认返回已有 id 且不写入。

    force=True（用户勾了"强制重跑"）时用新结果覆盖旧记录，并删掉旧的 outcome ——
    方向/概率变了，原来的命中判定和 Brier 已经不再对应这条 payload，
    留着会污染统计。删掉后由结算任务按新 payload 重新打分。
    """
    with connect() as c:
        existed = c.execute(
            "SELECT id FROM predictions "
            "WHERE symbol=? AND as_of_date=? AND horizon_days=? AND snapshot_hash=?",
            (symbol, as_of_date, horizon_days, snapshot_hash),
        ).fetchone()
        if existed:
            if not force:
                return int(existed["id"]), False
            c.execute(
                """UPDATE predictions SET
                     name=?, industry=?, created_at=?, direction=?, prob_up=?,
                     confidence=?, model=?, base_close=?, base_ret5d=?,
                     payload=?, snapshot=?, prompt_tokens=?
                   WHERE id=?""",
                (
                    name, industry, now_iso(), payload.get("direction"),
                    payload.get("prob_up"), payload.get("confidence"), model,
                    base_close, base_ret5d,
                    json.dumps(payload, ensure_ascii=False, default=str),
                    json.dumps(snapshot, ensure_ascii=False, default=str) if snapshot else None,
                    prompt_tokens, int(existed["id"]),
                ),
            )
            c.execute("DELETE FROM outcomes WHERE pred_id=?", (int(existed["id"]),))
            return int(existed["id"]), True

        cur = c.execute(
            """INSERT INTO predictions
               (symbol,name,industry,created_at,as_of_date,horizon_days,direction,
                prob_up,confidence,model,base_close,base_ret5d,payload,snapshot,snapshot_hash,
                prompt_tokens)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                symbol,
                name,
                industry,
                now_iso(),
                as_of_date,
                horizon_days,
                payload.get("direction"),
                payload.get("prob_up"),
                payload.get("confidence"),
                model,
                base_close,
                base_ret5d,
                json.dumps(payload, ensure_ascii=False, default=str),
                json.dumps(snapshot, ensure_ascii=False, default=str) if snapshot else None,
                snapshot_hash,
                prompt_tokens,
            ),
        )
        return int(cur.lastrowid), True


def find_prediction(
    symbol: str, as_of_date: str, horizon_days: int, snapshot_hash: str
) -> dict | None:
    """调 LLM **之前**先查重。同一交易日同一份因子不重复烧 token。

    同样 LEFT JOIN outcomes：命中缓存时前端也要能看到这条预测是否已结算。
    """
    with connect() as c:
        row = c.execute(
            """SELECT p.*, o.actual_ret_pct, o.hit, o.brier, o.settle_date, o.evaluated_at
               FROM predictions p LEFT JOIN outcomes o ON o.pred_id = p.id
               WHERE p.symbol=? AND p.as_of_date=? AND p.horizon_days=? AND p.snapshot_hash=?
               ORDER BY p.id DESC LIMIT 1""",
            (symbol, as_of_date, horizon_days, snapshot_hash),
        ).fetchone()
    return _hydrate(row) if row else None


def get_prediction(pred_id: int) -> dict | None:
    """单条详情。必须 LEFT JOIN outcomes，否则 _outcome_of() 永远读不到结算结果。"""
    with connect() as c:
        row = c.execute(
            """SELECT p.*, o.actual_ret_pct, o.hit, o.brier, o.settle_date, o.evaluated_at
               FROM predictions p LEFT JOIN outcomes o ON o.pred_id = p.id
               WHERE p.id=?""",
            (pred_id,),
        ).fetchone()
    return _hydrate(row) if row else None


def list_predictions(limit: int = 50, symbol: str | None = None) -> list[dict]:
    sql = """
        SELECT p.*, o.actual_ret_pct, o.hit, o.brier, o.settle_date, o.evaluated_at
        FROM predictions p LEFT JOIN outcomes o ON o.pred_id = p.id
    """
    args: list[Any] = []
    if symbol:
        sql += " WHERE p.symbol=?"
        args.append(symbol)
    sql += " ORDER BY p.created_at DESC LIMIT ?"
    args.append(limit)
    with connect() as c:
        rows = c.execute(sql, args).fetchall()
    return [_hydrate(r) for r in rows]


def unresolved_predictions(limit: int = 500) -> list[dict]:
    """还没有 outcome 的预测。评估任务遍历这批，算得出实际收益就落 outcome。"""
    with connect() as c:
        rows = c.execute(
            """SELECT p.* FROM predictions p
               LEFT JOIN outcomes o ON o.pred_id=p.id
               WHERE o.pred_id IS NULL
               ORDER BY p.as_of_date ASC LIMIT ?""",
            (limit,),
        ).fetchall()
    return [_hydrate(r) for r in rows]


def save_outcome(
    pred_id: int,
    *,
    actual_ret_pct: float,
    up: int,
    hit: int,
    brier: float | None,
    settle_date: str | None = None,
) -> None:
    with connect() as c:
        c.execute(
            """INSERT INTO outcomes(pred_id,evaluated_at,settle_date,actual_ret_pct,up,hit,brier)
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(pred_id) DO UPDATE SET
                 evaluated_at=excluded.evaluated_at,
                 settle_date=excluded.settle_date,
                 actual_ret_pct=excluded.actual_ret_pct,
                 up=excluded.up, hit=excluded.hit, brier=excluded.brier""",
            (pred_id, now_iso(), settle_date, actual_ret_pct, up, hit, brier),
        )


def joined_for_stats() -> list[dict]:
    """统计用：预测 + 结果 拉平。"""
    with connect() as c:
        rows = c.execute(
            """SELECT p.id,p.symbol,p.name,p.direction,p.prob_up,p.confidence,
                      p.as_of_date,p.horizon_days,p.base_ret5d,p.model,
                      o.actual_ret_pct,o.up,o.hit,o.brier,o.settle_date
               FROM predictions p JOIN outcomes o ON o.pred_id=p.id
               ORDER BY p.as_of_date ASC"""
        ).fetchall()
    return [dict(r) for r in rows]


def counts() -> dict[str, int]:
    with connect() as c:
        total = c.execute("SELECT COUNT(*) n FROM predictions").fetchone()["n"]
        done = c.execute("SELECT COUNT(*) n FROM outcomes").fetchone()["n"]
    return {"predictions": total, "evaluated": done, "pending": max(total - done, 0)}


def _hydrate(row: sqlite3.Row) -> dict:
    d = dict(row)
    for k in ("payload", "snapshot"):
        if k in d and isinstance(d[k], str):
            try:
                d[k] = json.loads(d[k])
            except (json.JSONDecodeError, TypeError):
                pass
    return d


def bulk_insert_cache(items: Iterable[tuple[str, str, int]]) -> None:  # pragma: no cover
    """预留：批量预热缓存用。"""
    with connect() as c:
        c.executemany(
            "INSERT OR REPLACE INTO cache(k,v,src,expire_at) VALUES(?,?,'warm',?)",
            [(k, v, int(time.time()) + ttl) for k, v, ttl in items],
        )
