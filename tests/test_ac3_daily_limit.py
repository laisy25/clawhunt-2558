"""AC3：当日自动触发达到上限后新事件不再入队，并记录 limit_reached 日志。

用例名：tests/test_ac3_daily_limit.py::test_daily_limit_blocks_new_events_and_logs
"""

from __future__ import annotations


def test_daily_limit_blocks_new_events_and_logs(make_ctx):
    ctx = make_ctx(daily_limit=2)

    first = ctx.post_event("alpha", event_id="evt-ac3-1")
    second = ctx.post_event("beta", event_id="evt-ac3-2")
    third = ctx.post_event("gamma", event_id="evt-ac3-3")

    assert first.json()["status"] == "task_created"
    assert second.json()["status"] == "task_created"

    body = third.json()
    assert body["status"] == "limit_reached"
    assert body["task_id"] is None
    assert body["auto_limit"]["limit"] == 2
    assert body["auto_limit"]["used"] == 2
    assert body["auto_limit"]["remaining"] == 0
    assert body["auto_limit"]["manual_only"] is True
    assert "手动触发" in body["auto_limit"]["hint"]

    # 第三条事件确实没有入队
    assert ctx.tasks(ctx.lead("gamma")) == []
    assert len(ctx.tasks()) == 2

    # 日志：limit_reached 记录了事件、配额与日期
    logs = ctx.ops("limit_reached")
    assert len(logs) == 1
    log = logs[0]
    assert log.lead_id == ctx.lead("gamma")
    assert log.payload["event_id"] == "evt-ac3-3"
    assert log.payload["used"] == 2 and log.payload["limit"] == 2

    # 事件收件箱也标了 limit_reached，便于对账
    from sqlalchemy import select

    from app.models import CrmEvent

    with ctx.db() as session:
        event = session.execute(
            select(CrmEvent).where(CrmEvent.event_id == "evt-ac3-3")
        ).scalar_one()
        assert event.result == "limit_reached"
        assert event.task_id is None


def test_manual_assess_still_allowed_after_limit(make_ctx):
    ctx = make_ctx(daily_limit=1)
    ctx.post_event("alpha", event_id="evt-ac3-manual-1")
    blocked = ctx.post_event("beta", event_id="evt-ac3-manual-2")
    assert blocked.json()["status"] == "limit_reached"

    # 上限后手动触发仍然可以入队，且不消耗自动配额
    response = ctx.client.post(f"/api/sai/leads/{ctx.lead('beta')}/assess")
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["task"]["trigger"] == "manual"
    assert body["output"]["score"] > 0
    assert body["auto_limit"]["used"] == 1, "手动触发不计入每日自动上限"

    # 再投一次事件仍然被拦，日志累加
    again = ctx.post_event("gamma", event_id="evt-ac3-manual-3")
    assert again.json()["status"] == "limit_reached"
    assert len(ctx.ops("limit_reached")) == 2


def test_limit_is_per_org_per_day(make_ctx):
    import uuid

    from app.models import Lead
    from app.seed import SITE_ID

    ctx = make_ctx(daily_limit=1)
    other_org = uuid.UUID("44444444-4444-4444-8444-444444444444")
    with ctx.db() as session:
        other_lead = Lead(
            id=uuid.uuid4(),
            org_id=other_org,
            site_id=SITE_ID,
            company_name="示例其他租户企业（虚构）",
            industry="新能源",
            contact_role="决策人",
            urgency="高",
            budget_cents=3_000_000,
            demand_note="另一租户的虚构线索，用于验证配额按 org 隔离，不与默认租户共享额度。",
        )
        session.add(other_lead)
        session.commit()
        other_lead_id = other_lead.id

    # 默认 org 用掉 1 次
    assert ctx.post_event("alpha", event_id="evt-ac3-org-1").json()["status"] == "task_created"

    # 另一个 org 的额度独立，事件照常入队
    response = ctx.client.post(
        "/api/sai/events/crm",
        json={
            "event_id": "evt-ac3-org-2",
            "event_type": "lead.created",
            "org_id": str(other_org),
            "site_id": str(SITE_ID),
            "lead_id": str(other_lead_id),
        },
        headers={"X-Org-Id": str(other_org)},
    )
    assert response.status_code == 202, response.text
    assert response.json()["status"] == "task_created"
    assert response.json()["auto_limit"]["used"] == 1

    # 默认 org 仍被自己的上限挡住
    blocked = ctx.post_event("beta", event_id="evt-ac3-org-3")
    assert blocked.json()["status"] == "limit_reached"
    assert blocked.json()["auto_limit"]["used"] == 1


def test_event_org_header_mismatch_is_rejected(make_ctx):
    ctx = make_ctx(daily_limit=5)
    other_org = "44444444-4444-4444-8444-444444444444"
    response = ctx.client.post(
        "/api/sai/events/crm",
        json=ctx.event_payload("beta", event_id="evt-ac3-mismatch"),
        headers={"X-Org-Id": other_org},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "org_mismatch"
    assert ctx.tasks(ctx.lead("beta")) == []


def test_quota_counter_increments_once_per_queued_task(make_ctx):
    ctx = make_ctx(daily_limit=5)
    ctx.post_event("alpha", event_id="evt-ac3-cnt-1")
    ctx.post_event("beta", event_id="evt-ac3-cnt-2")
    state = ctx.client.get(f"/api/sai/leads/{ctx.lead('alpha')}/assessment").json()["auto_limit"]
    assert state["used"] == 2
    assert state["remaining"] == 3
    assert state["manual_only"] is False
