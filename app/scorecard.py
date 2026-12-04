"""评分卡：维度权重、等级点位、分档规则、版本号。

评分卡驱动一切：LLM 只给「维度等级 + 证据」，分数与分档一律由程序算，
所以确认改等级后重算分数不需要再调模型，也不会出现口径漂移。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

SCORECARD_VERSION = "SAI-LEAD-V1"

# 等级 -> 点位（0-100）
LEVEL_POINTS: dict[str, int] = {"A": 100, "B": 75, "C": 50, "D": 25}
LEVEL_LABELS: dict[str, str] = {"A": "强", "B": "较好", "C": "一般", "D": "弱"}
LEVEL_ORDER = ("A", "B", "C", "D")


@dataclass(frozen=True)
class Dimension:
    code: str
    label: str
    weight: float


DIMENSIONS: tuple[Dimension, ...] = (
    Dimension("company_fit", "企业匹配度", 0.30),
    Dimension("demand_clarity", "需求清晰度", 0.25),
    Dimension("budget_signal", "预算信号", 0.20),
    Dimension("decision_role", "决策角色", 0.15),
    Dimension("timing", "时机紧迫度", 0.10),
)

DIMENSION_BY_CODE = {d.code: d for d in DIMENSIONS}

# 分档：按分数下界从高到低匹配
GRADE_BANDS: tuple[tuple[str, int, str], ...] = (
    ("A", 80, "A 档 · 优先跟进"),
    ("B", 65, "B 档 · 正常跟进"),
    ("C", 50, "C 档 · 观察培育"),
    ("D", 0, "D 档 · 低优先级"),
)


class ScorecardError(ValueError):
    """维度缺失、等级非法等评分卡错误 -> 由接口层转 422。"""


def grade_for(score: int) -> tuple[str, str]:
    for grade, floor, label in GRADE_BANDS:
        if score >= floor:
            return grade, label
    return "D", GRADE_BANDS[-1][2]


def evaluate(dimensions: Iterable[dict]) -> tuple[int, str, str]:
    """按维度等级算分并分档。缺维度或等级非法直接抛 ScorecardError。"""
    rows = list(dimensions)
    seen = {row.get("code") for row in rows}
    missing = [d.code for d in DIMENSIONS if d.code not in seen]
    if missing:
        raise ScorecardError(f"缺少维度: {','.join(missing)}")
    total = 0.0
    for row in rows:
        code = row.get("code")
        dim = DIMENSION_BY_CODE.get(code)
        if dim is None:
            raise ScorecardError(f"未知维度: {code}")
        level = row.get("level")
        if level not in LEVEL_POINTS:
            raise ScorecardError(f"维度 {code} 等级非法: {level!r}")
        total += dim.weight * LEVEL_POINTS[level]
    score = int(round(total))
    grade, label = grade_for(score)
    return score, grade, label


def normalize(rows: Iterable[dict]) -> list[dict]:
    """把 LLM 输出补齐评分卡元数据，作为 stored JSON 的稳定结构。"""
    out: list[dict] = []
    for row in rows:
        code = row.get("code") or row.get("dimension")
        dim = DIMENSION_BY_CODE.get(code)  # type: ignore[arg-type]
        if dim is None:
            raise ScorecardError(f"未知维度: {code}")
        level = row.get("level")
        if level not in LEVEL_POINTS:
            raise ScorecardError(f"维度 {code} 等级非法: {level!r}")
        out.append(
            {
                "code": dim.code,
                "label": dim.label,
                "weight": dim.weight,
                "level": level,
                "level_label": LEVEL_LABELS[level],
                "points": LEVEL_POINTS[level],
                "rationale": str(row.get("rationale") or "").strip(),
                "evidence": [str(e) for e in (row.get("evidence") or [])],
                "edited": False,
            }
        )
    out.sort(key=lambda item: dim_order(item["code"]))
    return out


def dim_order(code: str) -> int:
    for idx, dim in enumerate(DIMENSIONS):
        if dim.code == code:
            return idx
    return len(DIMENSIONS)


def describe() -> dict:
    return {
        "scorecard_version": SCORECARD_VERSION,
        "dimensions": [
            {"code": d.code, "label": d.label, "weight": d.weight} for d in DIMENSIONS
        ],
        "levels": [
            {"level": level, "points": LEVEL_POINTS[level], "label": LEVEL_LABELS[level]}
            for level in LEVEL_ORDER
        ],
        "grade_bands": [
            {"grade": grade, "min_score": floor, "label": label}
            for grade, floor, label in GRADE_BANDS
        ],
    }
