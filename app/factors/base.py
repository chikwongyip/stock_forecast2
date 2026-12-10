"""因子层基础设施：SQLite TTL 缓存 + 单点容错 + 数值规整。

三条铁律（对应方案第八节的坑）：
1. 缓存绝不写入错误结果 —— 否则一次网络抖动会把坏数据钉死 6 小时。
2. 单因子失败必须降级成 `{"__error__": ...}`，绝不让整个 snapshot 500。
3. 缺失就标 null，绝不填 0 —— 填 0 会让 LLM 把"没数据"读成"资金流入为 0"。
"""

from __future__ import annotations

import functools
import hashlib
import json
import logging
import time
import traceback
from typing import Any, Callable

import numpy as np
import pandas as pd

from app import db

log = logging.getLogger("factors")


# ------------------------------------------------------------------ 数值规整

def jsonable(obj: Any) -> Any:
    """把 numpy / pandas / datetime 标量递归转成纯 JSON 类型。

    必须做这一步：`df.to_dict("records")` 出来的是 np.float64，
    json.dumps(default=str) 会把它们变成字符串 "600.5"，
    LLM 读到字符串数字后很容易在叙述里搞错量级。
    NaN/Inf 一律转 None，因为 JSON 里 NaN 非法，且 LLM 会把它当成"值为 0"。
    """
    if obj is None or isinstance(obj, (bool, int, str)):
        return obj
    if isinstance(obj, float):
        return None if (obj != obj or obj in (float("inf"), float("-inf"))) else obj
    if isinstance(obj, (np.bool_,)):
        return bool(obj)
    if isinstance(obj, (np.integer,)):
        return int(obj)
    if isinstance(obj, (np.floating,)):
        v = float(obj)
        return None if (v != v or v in (float("inf"), float("-inf"))) else v
    if isinstance(obj, (pd.Timestamp,)):
        return obj.strftime("%Y-%m-%d")
    if isinstance(obj, dict):
        return {str(k): jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [jsonable(v) for v in obj]
    if hasattr(obj, "isoformat"):
        try:
            return obj.isoformat()
        except Exception:  # pragma: no cover
            pass
    return str(obj)


def r(value: Any, nd: int = 2) -> float | None:
    """安全 round。空值/NaN/非法值一律 None。"""
    try:
        if value is None:
            return None
        f = float(value)
    except (TypeError, ValueError):
        return None
    if f != f or f in (float("inf"), float("-inf")):
        return None
    return round(f, nd)


def yi(value: Any, nd: int = 3) -> float | None:
    """元 -> 亿元。资金流/市值的原始单位是元，直接给 LLM 一长串数字既费 token 又易读错。"""
    v = r(value, 6)
    return None if v is None else round(v / 1e8, nd)


# ------------------------------------------------------------------ 错误标记

def error_payload(name: str, exc: BaseException | str, structural: bool = False) -> dict:
    """构造降级标记。

    structural=True 表示**结构性缺失**（当前数据源根本不提供这个因子），
    与偶发的抓取失败必须区分：前者是永久事实，模型应当接受并据此降低信息面预期；
    后者是本次运气不好，模型应当在 data_gaps 里逐项说明并下调置信度。
    """
    msg = exc if isinstance(exc, str) else f"{type(exc).__name__}: {exc}"
    out = {"__error__": f"{name}: {msg}"}
    if structural:
        out["__structural__"] = True
    return out


def is_error(obj: Any) -> bool:
    return isinstance(obj, dict) and "__error__" in obj


def is_structural(obj: Any) -> bool:
    return isinstance(obj, dict) and bool(obj.get("__structural__"))


# ------------------------------------------------------------------ 缓存

def cached(ttl: int, src: str | None = None):
    """SQLite TTL 缓存。key = 函数名 + 全部实参。

    注意：被装饰函数的返回值必须 JSON 可序列化（先过 jsonable）。
    """

    def deco(fn: Callable):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            raw = f"{fn.__module__}.{fn.__name__}|{args}|{sorted(kwargs.items())}"
            key = hashlib.md5(raw.encode("utf-8")).hexdigest()

            try:
                hit = db.cache_get(key)
            except Exception:  # 缓存层挂了不该拖垮数据层
                hit = None
                log.warning("cache_get 失败，直连数据源: %s", traceback.format_exc(limit=1))

            if hit is not None:
                try:
                    return json.loads(hit)
                except json.JSONDecodeError:
                    pass  # 脏缓存，穿透重取

            data = fn(*args, **kwargs)

            # 错误结果绝不入缓存
            if data is not None and not is_error(data):
                try:
                    db.cache_set(
                        key,
                        json.dumps(jsonable(data), ensure_ascii=False),
                        ttl,
                        src or fn.__name__,
                    )
                except Exception:
                    log.warning("cache_set 失败（忽略）: %s", traceback.format_exc(limit=1))
            return data

        wrapper.__cache_ttl__ = ttl
        return wrapper

    return deco


# ------------------------------------------------------------------ 容错

def safe(fn: Callable[[], Any], name: str, default: Any = None, retries: int = 1) -> Any:
    """跑一个因子抓取任务，失败降级。

    retries=1 表示总共尝试 1 次（不重试）。AKShare 打东财偶发超时/空响应，
    对幂等的读接口重试一次能把可用率抬上去不少。
    """
    last: BaseException | None = None
    for attempt in range(max(retries, 1)):
        try:
            out = fn()
            if out is None:
                return default if default is not None else error_payload(name, "返回空值(None)")
            return out
        except Exception as e:  # noqa: BLE001 - 因子层必须吞掉一切异常
            last = e
            if attempt + 1 < max(retries, 1):
                time.sleep(0.8 * (attempt + 1))
                continue
            log.warning("因子 %s 抓取失败: %s: %s", name, type(e).__name__, e)
            log.debug(traceback.format_exc())

    return default if default is not None else error_payload(name, last or "unknown")


# ------------------------------------------------------------------ 表格工具

def pick(row: dict | pd.Series, *names: str, default: Any = None) -> Any:
    """按候选列名顺序取第一个存在的值。

    AKShare 返回的中文列名会随版本微调（"主力净流入-净额" vs "主力净流入净额"），
    用候选列表比硬编码列名抗变动得多。
    """
    for n in names:
        if n in row:
            v = row[n]
            if v is None:
                continue
            if isinstance(v, float) and v != v:
                continue
            return v
    return default


def find_col(df: pd.DataFrame, *keywords: str) -> str | None:
    """在 df.columns 里找第一个包含任一关键词的列名。"""
    for kw in keywords:
        for c in df.columns:
            if kw in str(c):
                return c
    return None
