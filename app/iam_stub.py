"""S2-IAM 接口桩：复核人解析与数据范围。

真实实现里这里换成 IAM 的角色/数据范围查询；本单按约定先用桩，
README 标注对接点（README > 对接点）。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass


@dataclass(frozen=True)
class Reviewer:
    user_id: uuid.UUID
    role_label: str


class IamStub:
    def __init__(self, duty_manager_id: uuid.UUID, duty_manager_role: str = "招商主管"):
        self.duty_manager_id = duty_manager_id
        self.duty_manager_role = duty_manager_role
        self.role_lookups: list[uuid.UUID] = []

    def resolve_reviewer(self, lead) -> Reviewer:
        """线索已分配 -> 线索负责人；未分配 -> 招商主管。"""
        self.role_lookups.append(lead.id)
        if getattr(lead, "owner_id", None):
            return Reviewer(user_id=lead.owner_id, role_label="线索负责人")
        return Reviewer(user_id=self.duty_manager_id, role_label=self.duty_manager_role)

    def can_review(self, actor: str, lead) -> bool:
        """桩：数据范围按 org 收敛（路由层已校验 org），角色检查在确认接口做。"""
        return bool(actor)
