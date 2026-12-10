"""LLM 调用层：提示词组装 + 结构化输出校验 + 失败重试。

选型：通义千问 DashScope 的 OpenAI 兼容端点。任何 OpenAI 兼容服务
（DeepSeek / OpenAI / 本地 Ollama+OpenAI  shim）改 .env 三行即可切换。

三条工程纪律：
1. **Pydantic 校验不过就不入库** —— 脏预测会污染命中率统计，比没有预测更糟。
2. **校验失败带错误信息重试一次** —— 大模型的结构化输出错误 90% 能靠反馈自愈。
3. **JSON 抽取要能扛 markdown 包裹** —— 即使提示词明令禁止，模型仍会时不时加 ```json。
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Literal

from openai import APIError, OpenAI
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

from app import prompts
from app.config import settings

log = logging.getLogger("llm")

_client: OpenAI | None = None

PROB_FLOOR, PROB_CEIL = 0.05, 0.95
FLAT_BAND_PCT = 2.0  # |收益| <= 2% 视为"震荡"命中，评估侧同一常量


class LLMError(RuntimeError):
    """LLM 调用或输出校验彻底失败。"""


class Prediction(BaseModel):
    """LLM 必须输出的结构。校验失败 = 不入库。"""

    horizon_days: int = Field(ge=1, le=20, description="预测窗口的交易日数，须与请求一致")
    direction: Literal["看涨", "看跌", "震荡"]
    prob_up: float = Field(ge=PROB_FLOOR, le=PROB_CEIL, description="窗口内收涨的概率(0~1)")
    expected_range_pct: list[float] = Field(
        min_length=2, max_length=2, description="[下限, 上限]，累计涨跌幅百分比"
    )
    confidence: Literal["低", "中", "高"]
    summary: str = Field(min_length=8, max_length=300, description="一段话结论")
    key_drivers: list[str] = Field(min_length=1, max_length=8, description="每条须引用具体字段名")
    risks: list[str] = Field(min_length=1, max_length=6)
    invalidation: str = Field(min_length=6, max_length=300, description="什么情况下该观点失效")
    scenario_bull: str | None = Field(default=None, max_length=200)
    scenario_bear: str | None = Field(default=None, max_length=200)
    data_gaps: list[str] = Field(default_factory=list, description="缺失数据对结论的影响")
    disclaimer: str = Field(min_length=4, max_length=200)

    @field_validator("expected_range_pct")
    @classmethod
    def _check_range(cls, v: list[float]) -> list[float]:
        lo, hi = float(v[0]), float(v[1])
        if lo >= hi:
            raise ValueError(f"expected_range_pct 下限({lo})必须小于上限({hi})")
        if abs(lo) > 100 or abs(hi) > 100:
            raise ValueError("expected_range_pct 应为百分比数值且绝对值不超过 100")
        return [round(lo, 2), round(hi, 2)]

    @field_validator("summary", "invalidation", "disclaimer", mode="before")
    @classmethod
    def _strip_str(cls, v: Any) -> Any:
        return v.strip() if isinstance(v, str) else v

    @field_validator("key_drivers")
    @classmethod
    def _check_drivers(cls, v: list[str]) -> list[str]:
        out = [s.strip() for s in v if isinstance(s, str) and s.strip()]
        if not out:
            raise ValueError("key_drivers 不能为空")
        # 强制可追溯：至少一半的依据里要出现字段名特征（下划线/点号/等号）或引号
        traced = sum(1 for s in out if re.search(r"[_.=]|「|“|'", s))
        if traced < max(1, len(out) // 2):
            raise ValueError(
                "key_drivers 必须引用具体字段名（如 fund_flow.main_net_5d_yi = -2.31）"
                "或新闻/公告标题，当前大多为无法追溯的泛泛表述"
            )
        return out

    @model_validator(mode="after")
    def _check_consistency(self) -> "Prediction":
        if self.direction == "看涨" and self.prob_up < 0.55:
            raise ValueError(f"direction=看涨 但 prob_up={self.prob_up} < 0.55，不自洽")
        if self.direction == "看跌" and self.prob_up > 0.45:
            raise ValueError(f"direction=看跌 但 prob_up={self.prob_up} > 0.45，不自洽")
        if self.direction == "震荡" and not (0.45 <= self.prob_up <= 0.55):
            raise ValueError(
                f"direction=震荡 要求 prob_up 落在 [0.45, 0.55]，当前 {self.prob_up}"
            )
        return self


def get_client() -> OpenAI:
    global _client
    if _client is None:
        if not settings.llm_api_key:
            raise LLMError("未配置 LLM_API_KEY，无法调用模型（见 .env.example）")
        _client = OpenAI(
            api_key=settings.llm_api_key,
            base_url=settings.llm_base_url,
            timeout=settings.llm_timeout,
            max_retries=1,
        )
    return _client


# ------------------------------------------------------------------ JSON 抽取

_FENCE = re.compile(r"^```[a-zA-Z]*\s*|\s*```$")


def extract_json(text: str) -> dict:
    """从模型输出里抠出 JSON 对象。扛得住 markdown 围栏和前后废话。"""
    if not text or not text.strip():
        raise LLMError("模型返回空内容")

    t = text.strip()
    if t.startswith("```"):
        t = _FENCE.sub("", t).strip()

    try:
        obj = json.loads(t)
        if isinstance(obj, dict):
            return obj
        raise LLMError(f"模型返回的顶层不是 JSON 对象，而是 {type(obj).__name__}")
    except json.JSONDecodeError:
        pass

    # 退而求其次：找第一个配平的 { ... }
    start = t.find("{")
    if start < 0:
        raise LLMError(f"输出中找不到 JSON 对象，前 200 字符: {t[:200]}")

    depth, in_str, esc = 0, False, False
    for i in range(start, len(t)):
        ch = t[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    obj = json.loads(t[start : i + 1])
                except json.JSONDecodeError as e:
                    raise LLMError(f"JSON 解析失败: {e}") from e
                if isinstance(obj, dict):
                    return obj
                raise LLMError("解析出的 JSON 顶层不是对象")

    raise LLMError("JSON 对象括号未配平（输出可能被 max_tokens 截断）")


# ------------------------------------------------------------------ 调用

def _chat(messages: list[dict], json_mode: bool) -> tuple[str, dict]:
    client = get_client()
    kwargs: dict[str, Any] = {
        "model": settings.llm_model,
        "temperature": settings.llm_temperature,
        "messages": messages,
    }
    if json_mode:
        kwargs["response_format"] = {"type": "json_object"}

    try:
        resp = client.chat.completions.create(**kwargs)
    except APIError as e:
        # DashScope 对部分模型不支持 response_format，报 400；降级重试一次
        msg = str(e)
        if json_mode and ("response_format" in msg or "invalid_parameter" in msg.lower()):
            log.warning("response_format 不被支持，降级为纯提示词约束重试")
            kwargs.pop("response_format", None)
            resp = client.chat.completions.create(**kwargs)
        else:
            raise

    usage = getattr(resp, "usage", None)
    meta = {
        "prompt_tokens": getattr(usage, "prompt_tokens", None) if usage else None,
        "completion_tokens": getattr(usage, "completion_tokens", None) if usage else None,
    }
    content = resp.choices[0].message.content if resp.choices else None
    return content or "", meta


def predict(snapshot: dict, horizon: int | None = None) -> tuple[dict, dict]:
    """对一份因子快照产出结构化观点。

    返回 (payload, meta)：
      payload —— 已通过 Pydantic 校验的 dict，可直接入库
      meta    —— {model, horizon, prompt_tokens, completion_tokens, attempts}
    """
    horizon = int(horizon or settings.horizon_days)
    if not settings.llm_api_key or settings.llm_api_key.startswith("sk-xxx"):
        raise LLMError(
            "未配置 LLM_API_KEY。请先 cp .env.example .env 并填入通义千问 API Key，"
            "或调用 /api/snapshot/{code} 只取因子不调模型。"
        )

    identity = snapshot.get("identity") or {}
    meta_in = snapshot.get("meta") or {}
    session = snapshot.get("session") or {}

    schema_json = json.dumps(
        Prediction.model_json_schema(), ensure_ascii=False, indent=None
    )
    snapshot_json = json.dumps(snapshot, ensure_ascii=False, default=str)

    messages = [
        {
            "role": "system",
            "content": prompts.render_system(schema_json),
        },
        {
            "role": "user",
            "content": prompts.render_user(
                name=identity.get("name"),
                symbol=meta_in.get("symbol") or meta_in.get("code") or "",
                industry=identity.get("industry"),
                horizon=horizon,
                generated_at=meta_in.get("generated_at"),
                phase=session.get("phase"),
                data_source=meta_in.get("data_source"),
                snapshot_json=snapshot_json,
            ),
        },
    ]

    last_err: Exception | None = None
    usage: dict = {}
    attempts = 0
    content = ""  # 预置，避免校验分支里引用未绑定变量

    for attempt in range(2):  # 首次 + 一次带错误反馈的重试
        attempts += 1
        try:
            content, usage = _chat(messages, json_mode=settings.llm_json_mode)
            obj = extract_json(content)

            # 模型经常忘了回填 horizon，这里强制对齐请求值
            obj["horizon_days"] = horizon
            pred = Prediction(**obj)
            payload = pred.model_dump()
            payload["horizon_days"] = horizon
            return payload, {
                "model": settings.llm_model,
                "horizon": horizon,
                "attempts": attempts,
                **usage,
            }

        except ValidationError as e:
            last_err = e
            log.warning("LLM 输出校验失败(第 %d 次): %s", attempt + 1, e.errors()[:3])
            messages.append({"role": "assistant", "content": content[:4000]})
            messages.append({"role": "user", "content": prompts.render_retry(str(e))})
        except LLMError as e:
            last_err = e
            log.warning("LLM 输出解析失败(第 %d 次): %s", attempt + 1, e)
            messages.append({"role": "user", "content": prompts.render_retry(str(e))})
        except Exception as e:  # noqa: BLE001
            raise LLMError(f"调用 LLM 失败: {type(e).__name__}: {e}") from e

    raise LLMError(f"LLM 连续 {attempts} 次输出不合规: {last_err}")
