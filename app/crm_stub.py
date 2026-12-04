"""S2-CRM 桩：事件发布（lead.created / lead.enriched.accepted）与字段回写接收。

对接点（README 里同步写明）：
  * 事件：CRM 侧发布 POST /api/sai/events/crm，body 见 CrmEventPublisher.payload；
    event_id 必须由 CRM 生成且全局唯一，本服务据此幂等。
  * 回写：本服务调用 CRM 的线索更新接口，只写 ai_grade、ai_score 两个字段；
    桩在这里记录调用并返回 CRM 版本号，真实实现换成 HTTP 调用即可。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone

LEAD_CREATED = "lead.created"
ENRICHMENT_ACCEPTED = "lead.enriched.accepted"


class CrmUnavailable(RuntimeError):
    """CRM 暂时不可用 -> 回写按 attempts 重试，仍失败则记 writeback_failed。"""


@dataclass
class WritebackCall:
    lead_id: uuid.UUID
    fields: dict
    request_id: str
    attempt: int


class CrmStub:
    """CRM 回写接收端（桩）。fail_times 用于验证重试与降级。"""

    def __init__(self, fail_times: int = 0):
        self.fail_times = fail_times
        self.calls: list[WritebackCall] = []

    def writeback(self, lead_id: uuid.UUID, fields: dict, request_id: str, attempt: int = 1) -> dict:
        if self.fail_times > 0:
            self.fail_times -= 1
            raise CrmUnavailable("crm update endpoint 503")
        self.calls.append(
            WritebackCall(lead_id=lead_id, fields=dict(fields), request_id=request_id, attempt=attempt)
        )
        return {
            "accepted": True,
            "lead_id": str(lead_id),
            "fields": dict(fields),
            "crm_version": len(self.calls),
            "accepted_at": datetime.now(timezone.utc).isoformat(),
        }

    # ---- 便于断言的小工具 ------------------------------------------------
    def last_fields(self) -> dict:
        if not self.calls:
            return {}
        return dict(self.calls[-1].fields)

    def calls_for(self, lead_id: uuid.UUID) -> list[WritebackCall]:
        return [c for c in self.calls if c.lead_id == lead_id]


@dataclass
class CrmEventPublisher:
    """事件桩：把 CRM 侧事件按契约投递给 SAI（测试与本地联调用）。"""

    org_id: uuid.UUID
    site_id: uuid.UUID

    def lead_created(self, lead, event_id: str | None = None) -> dict:
        return self._payload(LEAD_CREATED, lead, event_id)

    def enrichment_accepted(
        self, lead, event_id: str | None = None, provider: str = "工商信息补全"
    ) -> dict:
        payload = self._payload(ENRICHMENT_ACCEPTED, lead, event_id)
        payload["enrichment"] = {"provider": provider, "accepted": True}
        return payload

    def _payload(self, event_type: str, lead, event_id: str | None) -> dict:
        return {
            "event_id": event_id or f"evt-{uuid.uuid4()}",
            "event_type": event_type,
            "org_id": str(getattr(lead, "org_id", self.org_id)),
            "site_id": str(getattr(lead, "site_id", self.site_id)),
            "lead_id": str(lead.id),
            "occurred_at": datetime.now(timezone.utc).isoformat(),
            "lead_snapshot": {
                "company_name": getattr(lead, "company_name", None),
                "industry": getattr(lead, "industry", None),
                "owner_id": str(lead.owner_id) if getattr(lead, "owner_id", None) else None,
            },
        }
