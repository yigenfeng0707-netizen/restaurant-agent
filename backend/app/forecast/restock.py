"""备货预测（spec 03 §6）：纯函数、无 IO，便于单元测试。

算法：移动平均（近 4 个同星期）× 节假日系数 × 天气系数，输出点估计与 p10/p90 区间。
- 样本不足 4 个时仍用现有样本计算，但置信度天然低于 0.5（低置信）。
- 冷启动（开业不足 4 周 / 新品）走 `category_advice` 品类级建议，强制低置信。
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from datetime import date

__all__ = [
    "WEATHER_FACTORS",
    "DayQty",
    "StockSuggestion",
    "category_advice",
    "guess_holiday_factor",
    "predict_qty",
]


@dataclass
class DayQty:
    """单店单菜品的单日销量。"""

    date: date
    qty: float


@dataclass
class StockSuggestion:
    """备货建议：点估计 + 区间 + 置信度 + 依据说明。"""

    point: float
    low: float
    high: float
    confidence: float
    basis: str
    extra: dict = field(default_factory=dict)
    """附加标注（如 advice_mode=reference_only、低置信原因等）。"""


# ---- 节假日系数（公历近似，运营可按 holiday_calendar 覆盖）----
HOLIDAY_FACTORS: dict[str, float] = {
    "spring_festival": 1.8,  # 春节（公历近似窗口）
    "national_day": 1.5,  # 国庆
    "new_year": 1.3,  # 元旦
    "holiday_short": 1.2,  # 清明/五一/端午/中秋等小长假
    "weekend": 1.15,  # 普通周末
    "workday": 1.0,  # 工作日
}

# 公历近似窗口（类型, 月, 日起, 日止）；春节按 2 月上中旬粗略覆盖
_HOLIDAY_WINDOWS: tuple[tuple[str, int, int, int], ...] = (
    ("new_year", 1, 1, 3),
    ("spring_festival", 2, 1, 20),
    ("holiday_short", 4, 4, 6),  # 清明
    ("holiday_short", 5, 1, 5),  # 五一
    ("holiday_short", 6, 10, 25),  # 端午（公历近似）
    ("holiday_short", 9, 10, 25),  # 中秋（公历近似）
    ("national_day", 10, 1, 7),
)

# ---- 天气修正系数（次日天气 API 映射；无外部 API 时取 1.0）----
WEATHER_FACTORS: dict[str, float] = {
    "rainstorm": 0.8,  # 暴雨
    "snow": 0.85,  # 大雪
    "heat": 0.9,  # 高温（≥35℃）
    "pleasant": 1.05,  # 宜人
    "unknown": 1.0,  # 无天气数据
}


def guess_holiday_factor(d: date) -> float:
    """按公历日期粗略猜测节假日系数（春节为公历近似，运营日历可覆盖）。"""
    for kind, month, d_from, d_to in _HOLIDAY_WINDOWS:
        if d.month == month and d_from <= d.day <= d_to:
            return HOLIDAY_FACTORS[kind]
    if d.weekday() >= 5:
        return HOLIDAY_FACTORS["weekend"]
    return HOLIDAY_FACTORS["workday"]


def _same_weekday_qty(history: list[DayQty], target_date: date, take: int = 4) -> list[float]:
    """取近 N 个同星期系数的销量（按日期升序，不足按现有样本）。"""
    picked = sorted([h for h in history if h.date.weekday() == target_date.weekday()], key=lambda h: h.date)
    return [h.qty for h in picked[-take:]]


def predict_qty(
    history: list[DayQty],
    target_date: date,
    holiday_factor: float,
    weather_factor: float,
) -> StockSuggestion:
    """移动平均 × 节假日 × 天气，输出点估计 + p10/p90 区间（±1.28σ）。"""
    samples = _same_weekday_qty(history, target_date)
    if not samples:
        # 无任何同星期样本：退化为品类级建议
        return category_advice(history, target_date=target_date, holiday_factor=holiday_factor)
    base = statistics.fmean(samples)
    adjusted = base * holiday_factor * weather_factor
    sigma = statistics.stdev(samples) if len(samples) > 1 else adjusted * 0.2
    low = max(0.0, adjusted - 1.28 * sigma)
    high = adjusted + 1.28 * sigma
    confidence = min(len(samples) / 8.0, 1.0)
    basis = f"近{len(samples)}个同星期均值 {base:.1f} × 节假日 {holiday_factor} × 天气 {weather_factor}"
    extra: dict[str, object] = {"samples": len(samples)}
    if len(samples) < 4:
        extra["advice_mode"] = "reference_only"
        extra["low_confidence_reason"] = "同星期样本不足 4 个，仅供参考"
        basis += "（样本不足，低置信）"
    return StockSuggestion(
        point=round(adjusted, 2),
        low=round(low, 2),
        high=round(high, 2),
        confidence=round(confidence, 4),
        basis=basis,
        extra=extra,
    )


def category_advice(
    history: list[DayQty],
    *,
    target_date: date | None = None,
    holiday_factor: float = 1.0,
    weather_factor: float = 1.0,
) -> StockSuggestion:
    """冷启动品类级建议：按全部历史日均上浮 10%，强制低置信。"""
    base = statistics.fmean(h.qty for h in history) if history else 0.0
    point = base * 1.1 * holiday_factor * weather_factor
    confidence = 0.3
    basis = "品类级建议：历史日均上浮 10%（数据积累中，仅供参考）"
    if not history:
        basis = "无历史数据，按品类参考价 0 计（数据积累中，仅供参考）"
    return StockSuggestion(
        point=round(point, 2),
        low=round(max(0.0, point * 0.8), 2),
        high=round(point * 1.2, 2),
        confidence=confidence,
        basis=basis,
        extra={"advice_mode": "reference_only", "low_confidence_reason": "冷启动：品类级建议"},
    )
