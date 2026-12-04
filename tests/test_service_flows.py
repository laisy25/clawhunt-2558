"""其余流程：复核人解析、GET 契约、降级重跑、状态冲突、评分卡边界。"""

from __future__ import annotations

import uuid

import pytest

from app import scorecard
from app.crm_stub import CrmEventPublisher
from app.llm import FakeLLM


# ---------------------------------------------------------------- 复核人
def test_unassigned_lead_reviewer_is_duty_manager(ctx):
    lead_id = ctx.lead("beta")  # beta 未分配 owner
    response = ctx.client.post(f"/api/sai/leads/{lead_id}/assess")
    assert response.status_code == 201
    task = response.json()["task"]
    assert task["reviewer_role"] == "招商主管"
    assert task["assigned_reviewer_id"] == "9f0d1c2a-0000-4000-8000-0000000000a1"
    assert task["review_queue"] == "sai_review_l1"


def test_assigned_lead_reviewer_is_owner(ctx):
    lead_id = ctx.lead("alpha")  # alpha 已分配 owner
    task = ctx.client.post(f"/api/sai/leads/{lead_id}/assess").json()["task"]
    assert task["reviewer_role"] == "线索负责人"
    assert task["assigned_reviewer_id"] == "33333333-3333-4333-8333-333333333333"


# ---------------------------------------------------------------- GET 契约
def test_get_assessment_contract(ctx):
    lead_id = ctx.lead("beta")
    assert ctx.client.get(f"/api/sai/leads/{lead_id}/assessment").status_code == 404

    ctx.client.post(f"/api/sai/leads/{lead_id}/assess")
    body = ctx.client.get(f"/api/sai/leads/{lead_id}/assessment").json()

    assert body["assessment"]["scorecard_version"] == "SAI-LEAD-V1"
    assert body["assessment"]["source"] == "ai"
    assert body["assessment"]["grade"] == "B"
    assert len(body["assessment"]["dimensions"]) == 5
    for dim in body["assessment"]["dimensions"]:
        assert set(dim) >= {"code", "label", "weight", "level", "points", "evidence"}
        assert dim["evidence"], "每个维度都必须带证据"
    assert body["review"]["level"] == "L1"
    assert body["review"]["status"] == "pending"
    assert body["review"]["queue"] == "sai_review_l1"
    assert body["auto_limit"]["limit"] == 300
    assert body["history"][0]["version"] == 1
    assert body["lead"]["ai_grade"] is None, "确认前不写 CRM 字段"


def test_unknown_lead_returns_404(ctx):
    response = ctx.client.post(f"/api/sai/leads/{uuid.uuid4()}/assess")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def test_deleted_lead_is_out_of_scope(ctx):
    import datetime as dt

    from app.models import Lead

    lead_id = ctx.lead("beta")
    with ctx.db() as session:
        lead = session.get(Lead, lead_id)
        lead.deleted_at = dt.datetime.now(dt.timezone.utc)
        session.commit()
    response = ctx.client.post(f"/api/sai/leads/{lead_id}/assess")
    assert response.status_code == 404


def test_scorecard_endpoint_matches_module(ctx):
    body = ctx.client.get("/api/sai/scorecard").json()
    assert body["scorecard_version"] == scorecard.SCORECARD_VERSION
    assert abs(sum(d["weight"] for d in body["dimensions"]) - 1.0) < 1e-9
    assert [g["grade"] for g in body["grade_bands"]] == ["A", "B", "C", "D"]


# ---------------------------------------------------------------- 降级与重跑
def test_llm_failure_marks_task_failed_then_retry_succeeds(make_ctx):
    ctx = make_ctx(llm=FakeLLM(fail_times=1))
    lead_id = ctx.lead("beta")
    response = ctx.client.post(f"/api/sai/leads/{lead_id}/assess")
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["task"]["status"] == "failed"
    assert body["output"] is None
    assert "timeout" in body["task"]["error"]
    assert len(ctx.ops("llm_failed")) == 1
    assert ctx.outputs(lead_id) == []

    retry = ctx.client.post(f"/api/sai/tasks/{body['task']['id']}/run")
    assert retry.status_code == 200, retry.text
    retried = retry.json()
    assert retried["idempotent"] is False
    assert retried["task"]["status"] == "succeeded"
    assert retried["output"]["version"] == 1
    assert retried["output"]["score"] == 75


def test_retry_on_succeeded_task_is_idempotent(ctx):
    lead_id = ctx.lead("beta")
    task_id = ctx.client.post(f"/api/sai/leads/{lead_id}/assess").json()["task"]["id"]
    again = ctx.client.post(f"/api/sai/tasks/{task_id}/run")
    assert again.status_code == 200
    assert again.json()["idempotent"] is True
    assert len(ctx.outputs(lead_id)) == 1, "重跑成功任务不能多出版本"


def test_confirm_on_failed_task_conflicts(make_ctx):
    ctx = make_ctx(llm=FakeLLM(fail_times=1))
    lead_id = ctx.lead("beta")
    task_id = ctx.client.post(f"/api/sai/leads/{lead_id}/assess").json()["task"]["id"]
    response = ctx.client.post(
        f"/api/sai/leads/{lead_id}/assessment/{task_id}/confirm",
        json={"edits": [{"dimension": "timing", "level": "A", "reason": "客户催得急"}]},
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "conflict"


def test_confirm_with_wrong_lead_returns_404(ctx):
    lead_id = ctx.lead("beta")
    task_id = ctx.client.post(f"/api/sai/leads/{lead_id}/assess").json()["task"]["id"]
    other = ctx.lead("alpha")
    response = ctx.client.post(
        f"/api/sai/leads/{other}/assessment/{task_id}/confirm",
        json={"edits": [{"dimension": "timing", "level": "A", "reason": "走错单了"}]},
    )
    assert response.status_code == 404


def test_confirm_without_edits_confirms_ai_version(ctx):
    lead_id = ctx.lead("beta")
    task_id = ctx.client.post(f"/api/sai/leads/{lead_id}/assess").json()["task"]["id"]
    response = ctx.client.post(f"/api/sai/leads/{lead_id}/assessment/{task_id}/confirm", json={})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["output"]["version"] == 1
    assert body["output"]["source"] == "ai"
    assert body["task"]["review_status"] == "confirmed"
    assert body["writeback"]["fields"] == {"ai_grade": "B", "ai_score": 75}
    assert len(ctx.outputs(lead_id)) == 1, "没改动就不该新增版本"


# ---------------------------------------------------------------- 事件契约
def test_event_requires_event_id(ctx):
    payload = ctx.event_payload("alpha")
    payload.pop("event_id")
    response = ctx.client.post("/api/sai/events/crm", json=payload)
    assert response.status_code == 422
    assert response.json()["error"]["details"][0]["field"] == "event_id"


def test_event_for_unknown_lead_returns_404(ctx):
    payload = ctx.event_payload("alpha")
    payload["lead_id"] = str(uuid.uuid4())
    response = ctx.client.post("/api/sai/events/crm", json=payload)
    assert response.status_code == 404


def test_crm_publisher_payload_shape(ctx):
    lead = ctx.get_lead("alpha")
    publisher = CrmEventPublisher(org_id=lead.org_id, site_id=lead.site_id)
    created = publisher.lead_created(lead, event_id="evt-shape-1")
    assert created["event_type"] == "lead.created"
    assert created["event_id"] == "evt-shape-1"
    assert created["lead_id"] == str(lead.id)
    assert created["org_id"] == str(lead.org_id)
    enriched = publisher.enrichment_accepted(lead)
    assert enriched["event_type"] == "lead.enriched.accepted"
    assert enriched["enrichment"]["accepted"] is True


# ---------------------------------------------------------------- 评分卡单元
@pytest.mark.parametrize(
    "level,expected",
    [("A", 100), ("B", 75), ("C", 50), ("D", 25)],
)
def test_level_points(level, expected):
    assert scorecard.LEVEL_POINTS[level] == expected


def test_grade_boundaries():
    assert scorecard.grade_for(80)[0] == "A"
    assert scorecard.grade_for(79)[0] == "B"
    assert scorecard.grade_for(65)[0] == "B"
    assert scorecard.grade_for(64)[0] == "C"
    assert scorecard.grade_for(50)[0] == "C"
    assert scorecard.grade_for(49)[0] == "D"


def test_evaluate_rejects_missing_dimension():
    rows = [
        {"code": "company_fit", "level": "A"},
        {"code": "demand_clarity", "level": "A"},
    ]
    with pytest.raises(scorecard.ScorecardError) as exc:
        scorecard.evaluate(rows)
    assert "缺少维度" in str(exc.value)


def test_evaluate_rejects_bad_level():
    rows = [
        {"code": d.code, "level": "A"} for d in scorecard.DIMENSIONS
    ]
    rows[0]["level"] = "S"
    with pytest.raises(scorecard.ScorecardError):
        scorecard.evaluate(rows)


def test_normalize_keeps_evidence_and_order():
    rows = [
        {"code": "timing", "level": "A", "rationale": "高", "evidence": ["lead.urgency=高"]},
        {"code": "company_fit", "level": "B", "rationale": "一般", "evidence": ["lead.industry=x"]},
        {"code": "demand_clarity", "level": "B", "rationale": "", "evidence": []},
        {"code": "budget_signal", "level": "C", "rationale": "", "evidence": []},
        {"code": "decision_role", "level": "B", "rationale": "", "evidence": []},
    ]
    dims = scorecard.normalize(rows)
    assert [d["code"] for d in dims] == [d.code for d in scorecard.DIMENSIONS]
    assert dims[0]["weight"] == 0.30
    assert dims[-1]["level"] == "A"


# ---------------------------------------------------------------- 配置
def test_settings_default_and_env_daily_limit(monkeypatch):
    from app.config import Settings

    monkeypatch.delenv("SAI_ASSESS_DAILY_LIMIT", raising=False)
    assert Settings.from_env().daily_auto_limit == 300, "默认上限必须是 300"
    monkeypatch.setenv("SAI_ASSESS_DAILY_LIMIT", "50")
    assert Settings.from_env().daily_auto_limit == 50, "必须从环境变量读取上限"
    monkeypatch.setenv("SAI_SCORECARD_VERSION", "SAI-LEAD-V2")
    assert Settings.from_env().scorecard_version == "SAI-LEAD-V2"


# ---------------------------------------------------------------- 并发回归
def test_locked_quota_refreshes_counter_after_waiting(ctx):
    """回归：等锁后必须重读计数，否则并发事件会按旧值放行 -> 任务超发。

    用两个会话模拟「先读到旧值、等锁期间别人已提交」的场景：
    没有 populate_existing 时这里会读到 0。
    """
    from sqlalchemy import select

    from app.models import AssessQuota
    from app.seed import ORG_ID
    from app.service import SaiService

    day = ctx.clock_value.astimezone().date()
    with ctx.db() as session_a, ctx.db() as session_b:
        service = SaiService(
            session_a,
            ctx.settings,
            llm=ctx.llm,
            crm=ctx.crm,
            clock=lambda: ctx.clock_value,
        )
        row = service._locked_quota(ORG_ID, day)  # 建行并加载到 session_a 的身份映射
        session_a.commit()
        assert row.auto_triggered == 0

        # 另一个消费者把今天已经入队的次数推到 5 并提交
        other = session_b.execute(
            select(AssessQuota).where(
                AssessQuota.org_id == ORG_ID, AssessQuota.quota_date == day
            )
        ).scalar_one()
        other.auto_triggered = 5
        session_b.commit()

        refreshed = service._quota_row(ORG_ID, day, lock=True)
        assert refreshed.auto_triggered == 5, "等锁后必须拿到最新计数，否则会丢更新"
