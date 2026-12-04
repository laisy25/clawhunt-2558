"""演示/测试用虚构线索数据（不含任何真实企业或个人信息）。"""

from __future__ import annotations

import uuid

from sqlalchemy.orm import Session

from .config import Settings
from .models import Lead

ORG_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")
SITE_ID = uuid.UUID("22222222-2222-4222-8222-222222222222")
OWNER_ID = uuid.UUID("33333333-3333-4333-8333-333333333333")

# 演示线索：行业、规模、联系人、预算（分）、紧迫度都用虚构值
DEMO_LEADS: tuple[dict, ...] = (
    {
        "key": "alpha",
        "company_name": "示例智造科技（虚构）",
        "industry": "智能制造",
        "region": "华东",
        "scale_band": "200-500人",
        "contact_role": "决策人",
        "source_channel": "老会员推荐",
        "demand_note": "计划在会员空间办三场产业链对接会，希望打包场地、嘉宾邀约与媒体传播，预算已立项。",
        "urgency": "高",
        "budget_cents": 6_800_000,
        "owner_id": OWNER_ID,
    },
    {
        "key": "beta",
        "company_name": "示例供应链服务（虚构）",
        "industry": "供应链",
        "region": "华南",
        "scale_band": "50-200人",
        "contact_role": "市场负责人",
        "source_channel": "官网表单",
        "demand_note": "想了解年度会员权益与资源对接服务。",
        "urgency": "中",
        "budget_cents": 1_200_000,
        "owner_id": None,
    },
    {
        "key": "gamma",
        "company_name": "示例文旅运营（虚构）",
        "industry": "文旅",
        "region": "西南",
        "scale_band": "20-50人",
        "contact_role": "行政专员",
        "source_channel": "展会扫码",
        "demand_note": "",
        "urgency": "低",
        "budget_cents": 0,
        "owner_id": None,
    },
)


def seed(session: Session, settings: Settings, *, org_id=ORG_ID, site_id=SITE_ID) -> dict[str, uuid.UUID]:
    """写入演示线索，返回 key -> lead_id。重复调用是幂等的（按 external_ref 去重）。"""
    ids: dict[str, uuid.UUID] = {}
    for item in DEMO_LEADS:
        external_ref = f"demo-{item['key']}"
        existing = (
            session.query(Lead)
            .filter(Lead.org_id == org_id, Lead.external_ref == external_ref)
            .one_or_none()
        )
        if existing is not None:
            ids[item["key"]] = existing.id
            continue
        lead = Lead(
            id=uuid.uuid4(),
            org_id=org_id,
            site_id=site_id,
            created_by=settings.default_actor,
            external_ref=external_ref,
            **{k: v for k, v in item.items() if k != "key"},
        )
        session.add(lead)
        session.flush()
        ids[item["key"]] = lead.id
    session.commit()
    return ids
