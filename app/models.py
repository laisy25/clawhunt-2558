"""数据模型。

统一约定（客户技术约定）：业务表含 id(UUID)、org_id、site_id、created_at、
created_by、updated_at、deleted_at；金额以「分」存整数。

本单 7 张表：
  leads                CRM 线索镜像（S2-CRM 的只读投影 + ai_grade/ai_score 回写位）
  crm_events           CRM 事件收件箱（幂等键 event_id 唯一）
  assess_tasks         初判任务（lead_assess 任务，进 L1 复核队列）
  assess_outputs       输出版本（AI 一版、每次人工修改再一版，按 lead 递增版本号）
  writeback_logs       回写 CRM 的日志（幂等键 request_id 唯一）
  ops_logs             运维/限流日志（limit_reached、llm_failed、writeback_failed）
  assess_quota         每 org 每日自动触发计数器（org_id + quota_date 唯一，行锁）
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class OrgScopedMixin:
    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False, index=True)
    site_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, server_default=func.now()
    )
    created_by: Mapped[str] = mapped_column(String(64), nullable=False, default="svc.sai")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Lead(OrgScopedMixin, Base):
    """CRM 线索镜像。字段与 S2-CRM 线索对象对齐，ai_grade/ai_score 由本服务回写。"""

    __tablename__ = "leads"

    external_ref: Mapped[str | None] = mapped_column(String(64), nullable=True)
    company_name: Mapped[str] = mapped_column(String(128), nullable=False)
    industry: Mapped[str | None] = mapped_column(String(64), nullable=True)
    region: Mapped[str | None] = mapped_column(String(64), nullable=True)
    scale_band: Mapped[str | None] = mapped_column(String(32), nullable=True)
    contact_role: Mapped[str | None] = mapped_column(String(32), nullable=True)
    source_channel: Mapped[str | None] = mapped_column(String(64), nullable=True)
    demand_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    urgency: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # 金额一律「分」
    budget_cents: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    owner_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="new")
    ai_grade: Mapped[str | None] = mapped_column(String(8), nullable=True)
    ai_score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    crm_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)


class CrmEvent(OrgScopedMixin, Base):
    """CRM 事件收件箱。event_id 唯一 -> 同一事件重复投递只处理一次。"""

    __tablename__ = "crm_events"
    __table_args__ = (UniqueConstraint("event_id", name="uq_crm_events_event_id"),)

    event_id: Mapped[str] = mapped_column(String(80), nullable=False)
    event_type: Mapped[str] = mapped_column(String(40), nullable=False)
    lead_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False, index=True)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    result: Mapped[str | None] = mapped_column(String(32), nullable=True)
    task_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)


class AssessTask(OrgScopedMixin, Base):
    """lead_assess 任务；成功后进 L1 复核队列。"""

    __tablename__ = "assess_tasks"
    __table_args__ = (
        CheckConstraint(
            "status IN ('queued','running','succeeded','failed')", name="ck_assess_tasks_status"
        ),
        CheckConstraint(
            "trigger IN ('manual','event_lead_created','event_enrichment_accepted')",
            name="ck_assess_tasks_trigger",
        ),
        CheckConstraint(
            "review_status IN ('pending','confirmed','skipped')",
            name="ck_assess_tasks_review_status",
        ),
        Index("ix_assess_tasks_lead_created", "lead_id", "created_at"),
    )

    lead_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    trigger: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="queued")
    scorecard_version: Mapped[str] = mapped_column(String(32), nullable=False)
    review_status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    review_queue: Mapped[str] = mapped_column(String(32), nullable=False)
    assigned_reviewer_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    reviewer_role: Mapped[str | None] = mapped_column(String(32), nullable=True)
    reviewed_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class AssessOutput(OrgScopedMixin, Base):
    """输出版本：source=ai 为初判结果，source=human_edit 为业务员改等级后的新版本。"""

    __tablename__ = "assess_outputs"
    __table_args__ = (
        UniqueConstraint("lead_id", "version", name="uq_assess_outputs_lead_version"),
        CheckConstraint("source IN ('ai','human_edit')", name="ck_assess_outputs_source"),
        Index("ix_assess_outputs_lead_current", "lead_id", "is_current"),
    )

    task_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("assess_tasks.id"), nullable=False, index=True
    )
    lead_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    dimensions: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    score: Mapped[int] = mapped_column(Integer, nullable=False)
    grade: Mapped[str] = mapped_column(String(8), nullable=False)
    scorecard_version: Mapped[str] = mapped_column(String(32), nullable=False)
    is_current: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    edited_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    edit_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    llm_model: Mapped[str | None] = mapped_column(String(64), nullable=True)


class WritebackLog(OrgScopedMixin, Base):
    """回写 CRM 的日志，request_id 唯一保证「确认」重复调用不会重复写。"""

    __tablename__ = "writeback_logs"
    __table_args__ = (
        UniqueConstraint("request_id", name="uq_writeback_logs_request_id"),
        CheckConstraint("status IN ('ok','failed')", name="ck_writeback_logs_status"),
    )

    lead_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False, index=True)
    task_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    output_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    request_id: Mapped[str] = mapped_column(String(96), nullable=False)
    target: Mapped[str] = mapped_column(String(32), nullable=False, default="crm")
    fields: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    response: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)


class OpsLog(OrgScopedMixin, Base):
    """运维日志：limit_reached / llm_failed / writeback_failed / task_succeeded。"""

    __tablename__ = "ops_logs"
    __table_args__ = (Index("ix_ops_logs_code_created", "event_code", "created_at"),)

    event_code: Mapped[str] = mapped_column(String(32), nullable=False)
    lead_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    task_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)


class AssessQuota(OrgScopedMixin, Base):
    """每 org 每日自动触发计数。(org_id, quota_date) 唯一，事件消费时行锁递增。"""

    __tablename__ = "assess_quota"
    __table_args__ = (UniqueConstraint("org_id", "quota_date", name="uq_assess_quota_org_day"),)

    quota_date: Mapped[date] = mapped_column(Date, nullable=False)
    auto_triggered: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
