"""模型网关接入点（S5-GW）。

验收要求用 FakeLLM 跑通，所以交付里是一个确定性假模型：
它对同一份线索快照永远给同样的等级，便于断言；真实接入时实现同一个
LeadAssessorLlm 协议即可（请求体含 lead 快照 + 评分卡维度，响应为维度等级与证据）。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

from .scorecard import DIMENSIONS, LEVEL_POINTS


class LlmError(RuntimeError):
    """模型网关超时/返回不可用 -> 任务置 failed，可手动重跑。"""


@dataclass
class LeadSnapshot:
    lead_id: str
    company_name: str
    industry: str | None = None
    region: str | None = None
    scale_band: str | None = None
    contact_role: str | None = None
    source_channel: str | None = None
    demand_note: str | None = None
    urgency: str | None = None
    budget_cents: int | None = None


@runtime_checkable
class LeadAssessorLlm(Protocol):
    model: str

    def assess(self, lead: LeadSnapshot, dimensions: tuple) -> list[dict]: ...


@dataclass
class FakeLLM:
    """确定性假模型：只用虚构测试数据，不发起任何网络请求。

    fail_times > 0 时前若干次调用抛 LlmError，用于验证降级与重跑。
    """

    model: str = "fake-llm/v1"
    fail_times: int = 0
    calls: list[dict] = field(default_factory=list)

    def assess(self, lead: LeadSnapshot, dimensions: tuple = DIMENSIONS) -> list[dict]:
        self.calls.append({"lead_id": lead.lead_id, "company": lead.company_name})
        if self.fail_times > 0:
            self.fail_times -= 1
            raise LlmError("model gateway timeout after 8.0s")
        rows = []
        for dim in dimensions:
            level = self._level(lead, dim.code)
            rows.append(
                {
                    "code": dim.code,
                    "level": level,
                    "rationale": self._rationale(lead, dim.code, level),
                    "evidence": self._evidence(lead, dim.code, level),
                }
            )
        return rows

    # ---- 规则：字段 -> 等级（确定性，便于测试断言） -------------------------
    def _level(self, lead: LeadSnapshot, code: str) -> str:
        if code == "company_fit":
            if lead.industry in ("智能制造", "新能源"):
                return "A"
            if lead.industry in ("商务服务", "供应链"):
                return "B"
            return "C"
        if code == "demand_clarity":
            note = lead.demand_note or ""
            if len(note) >= 40:
                return "A"
            if note:
                return "B"
            return "C"
        if code == "budget_signal":
            budget = lead.budget_cents or 0
            if budget >= 5_000_000:
                return "A"
            if budget >= 1_000_000:
                return "B"
            if budget > 0:
                return "C"
            return "D"
        if code == "decision_role":
            role = lead.contact_role or ""
            if role == "决策人":
                return "A"
            if "负责人" in role or "总监" in role:
                return "B"
            return "C"
        if code == "timing":
            if lead.urgency == "高":
                return "A"
            if lead.urgency == "中":
                return "B"
            return "C"
        return "C"

    def _rationale(self, lead: LeadSnapshot, code: str, level: str) -> str:
        labels = {
            "company_fit": f"行业={lead.industry or '未填'}，规模={lead.scale_band or '未填'}",
            "demand_clarity": f"需求描述长度={len(lead.demand_note or '')} 字",
            "budget_signal": f"预算={lead.budget_cents or 0} 分",
            "decision_role": f"联系人角色={lead.contact_role or '未填'}",
            "timing": f"紧迫度={lead.urgency or '未填'}",
        }
        return f"按线索字段判定 {level}：{labels.get(code, '')}"

    def _evidence(self, lead: LeadSnapshot, code: str, level: str) -> list[str]:
        base = [
            f"lead.company_name={lead.company_name}",
            f"lead.industry={lead.industry}",
        ]
        extra = {
            "company_fit": [f"lead.scale_band={lead.scale_band}", f"lead.region={lead.region}"],
            "demand_clarity": [f"lead.demand_note.len={len(lead.demand_note or '')}"],
            "budget_signal": [f"lead.budget_cents={lead.budget_cents}"],
            "decision_role": [f"lead.contact_role={lead.contact_role}"],
            "timing": [f"lead.urgency={lead.urgency}"],
        }
        return base + extra.get(code, []) + [f"scorecard.level={level}"]


def build_llm(settings) -> FakeLLM:
    """按配置装配模型客户端。真实网关实现同一协议，本单交付假模型。"""
    if settings.llm_mode != "fake":
        raise LlmError(
            f"未配置可用的模型网关客户端（SAI_LLM_MODE={settings.llm_mode}）；"
            "交付默认 fake，接入 S5-GW 时实现 LeadAssessorLlm 协议"
        )
    return FakeLLM()


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def level_points(level: str) -> int:
    return LEVEL_POINTS[level]
