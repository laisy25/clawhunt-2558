"""初判服务：事件消费、任务流水线、确认重算与 CRM 回写。

关键不变量：
  1. 事件幂等 —— crm_events.event_id 唯一，重复投递不产生第二个任务；
  2. 配额 —— assess_quota 按 (org_id, 自然日) 行锁递增，只有真正入队的自动任务计数；
  3. 版本 —— assess_outputs(lead_id, version) 唯一，确认一次加一版，历史不可改；
  4. 回写幂等 —— writeback_logs.request_id 唯一，重复确认不会写两次 CRM。
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from . import scorecard
from .config import Settings
from .crm_stub import (
    ENRICHMENT_ACCEPTED,
    LEAD_CREATED,
    CrmStub,
    CrmUnavailable,
)
from .errors import Conflict, NotFound, UpstreamFailed, ValidationError
from .iam_stub import IamStub
from .llm import LeadSnapshot, LlmError, build_llm
from .models import (
    AssessOutput,
    AssessQuota,
    AssessTask,
    CrmEvent,
    Lead,
    OpsLog,
    WritebackLog,
)
from .scorecard import DIMENSION_BY_CODE, DIMENSIONS, LEVEL_LABELS, LEVEL_POINTS

TRIGGER_MANUAL = "manual"
TRIGGER_LEAD_CREATED = "event_lead_created"
TRIGGER_ENRICHMENT = "event_enrichment_accepted"
AUTO_TRIGGERS = (TRIGGER_LEAD_CREATED, TRIGGER_ENRICHMENT)
REASON_MAX_LEN = 100


class SaiService:
    def __init__(
        self,
        session,
        settings: Settings,
        *,
        llm=None,
        crm: CrmStub | None = None,
        iam: IamStub | None = None,
        clock=None,
    ):
        self.session = session
        self.settings = settings
        self.llm = llm if llm is not None else build_llm(settings)
        self.crm = crm if crm is not None else CrmStub()
        self.iam = iam or IamStub(settings.duty_manager_id, settings.duty_manager_role)
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    # ------------------------------------------------------------------ 基础设施
    def now(self) -> datetime:
        return self._clock()

    def _today(self) -> date:
        # 自然日按部署机时区算（客户环境 TZ=Asia/Shanghai），与本机当前时钟一致
        return self.now().astimezone().date()

    def _log(
        self,
        code: str,
        *,
        org_id: uuid.UUID,
        site_id: uuid.UUID,
        lead_id: uuid.UUID | None = None,
        task_id: uuid.UUID | None = None,
        detail: str | None = None,
        payload: dict | None = None,
    ) -> None:
        self.session.add(
            OpsLog(
                id=uuid.uuid4(),
                org_id=org_id,
                site_id=site_id,
                created_by=self.settings.default_actor,
                event_code=code,
                lead_id=lead_id,
                task_id=task_id,
                detail=detail,
                payload=payload or {},
            )
        )

    def _quota_row(self, org_id: uuid.UUID, day: date, *, lock: bool) -> AssessQuota | None:
        stmt = select(AssessQuota).where(
            AssessQuota.org_id == org_id, AssessQuota.quota_date == day
        )
        if lock:
            # populate_existing 是关键：等锁期间别的消费者可能已提交新计数，
            # 不加它拿到的仍是本会话早先读到的旧值，会丢更新（并发下超发任务）。
            stmt = stmt.with_for_update().execution_options(populate_existing=True)
        return self.session.execute(stmt).scalar_one_or_none()

    def _locked_quota(self, org_id: uuid.UUID, day: date) -> AssessQuota:
        row = self._quota_row(org_id, day, lock=False)
        if row is None:
            try:
                with self.session.begin_nested():
                    self.session.add(
                        AssessQuota(
                            id=uuid.uuid4(),
                            org_id=org_id,
                            site_id=self.settings.default_site_id,
                            created_by=self.settings.default_actor,
                            quota_date=day,
                            auto_triggered=0,
                        )
                    )
            except IntegrityError:
                pass  # 并发下另一个消费者已建好这一行，回退到加锁读
            row = self._quota_row(org_id, day, lock=True)
        else:
            row = self._quota_row(org_id, day, lock=True)
        if row is None:  # 理论上不会发生
            raise Conflict("配额行创建失败，请重试")
        return row

    def quota_state(self, org_id: uuid.UUID) -> dict:
        day = self._today()
        row = self._quota_row(org_id, day, lock=False)
        used = row.auto_triggered if row is not None else 0
        limit = self.settings.daily_auto_limit
        remaining = max(limit - used, 0)
        manual_only = used >= limit
        return {
            "quota_date": day.isoformat(),
            "limit": limit,
            "used": used,
            "remaining": remaining,
            "manual_only": manual_only,
            "hint": (
                "今日自动初判已达上限，新的线索事件不再入队；请手动触发初判"
                if manual_only
                else ""
            ),
        }

    # ------------------------------------------------------------------ 读
    def get_lead(self, lead_id, org_id: uuid.UUID) -> Lead:
        lead = self.session.get(Lead, lead_id)
        if lead is None or lead.deleted_at is not None or lead.org_id != org_id:
            raise NotFound(f"线索不存在或不在当前数据范围: {lead_id}")
        return lead

    def _current_output(self, lead_id: uuid.UUID) -> AssessOutput | None:
        stmt = (
            select(AssessOutput)
            .where(AssessOutput.lead_id == lead_id, AssessOutput.is_current.is_(True))
            .order_by(AssessOutput.version.desc())
        )
        return self.session.execute(stmt).scalars().first()

    def _next_version(self, lead_id: uuid.UUID) -> int:
        current = self.session.execute(
            select(func.max(AssessOutput.version)).where(AssessOutput.lead_id == lead_id)
        ).scalar()
        return int(current or 0) + 1

    # ------------------------------------------------------------------ 事件
    def ingest_event(self, payload: dict) -> dict:
        event_type = str(payload.get("event_type") or "").strip()
        if event_type not in (LEAD_CREATED, ENRICHMENT_ACCEPTED):
            raise ValidationError(
                f"不支持的事件类型: {event_type!r}",
                [{"field": "event_type", "allowed": [LEAD_CREATED, ENRICHMENT_ACCEPTED]}],
            )
        event_id = str(payload.get("event_id") or "").strip()
        if not event_id:
            raise ValidationError("event_id 必填（幂等键）", [{"field": "event_id"}])
        lead_id = _parse_uuid(payload.get("lead_id"), "lead_id")

        existing = self.session.execute(
            select(CrmEvent).where(CrmEvent.event_id == event_id)
        ).scalar_one_or_none()
        if existing is not None:
            return {
                "deduped": True,
                "event_id": event_id,
                "event_type": existing.event_type,
                "lead_id": str(existing.lead_id),
                "task_id": str(existing.task_id) if existing.task_id else None,
                "status": existing.result or "received",
                "auto_limit": self.quota_state(existing.org_id),
            }

        org_id = _parse_uuid(payload.get("org_id"), "org_id") if payload.get("org_id") else None
        lead = self.session.get(Lead, lead_id)
        if lead is None or lead.deleted_at is not None:
            raise NotFound(f"线索不存在: {lead_id}（CRM 事件需先同步线索）")
        if org_id is None:
            org_id = lead.org_id
        if lead.org_id != org_id:
            raise NotFound(f"线索不在当前 org 数据范围: {lead_id}")
        site_id = (
            _parse_uuid(payload["site_id"], "site_id") if payload.get("site_id") else lead.site_id
        )

        event = CrmEvent(
            id=uuid.uuid4(),
            org_id=org_id,
            site_id=site_id,
            created_by=self.settings.default_actor,
            event_id=event_id,
            event_type=event_type,
            lead_id=lead.id,
            payload=payload,
        )
        self.session.add(event)
        self.session.flush()  # event_id 唯一约束在这里生效

        day = self._today()
        quota = self._locked_quota(org_id, day)
        limit = self.settings.daily_auto_limit
        state_after = None

        if quota.auto_triggered >= limit:
            self._log(
                "limit_reached",
                org_id=org_id,
                site_id=site_id,
                lead_id=lead.id,
                detail=(
                    f"自动触发配额已满（{quota.auto_triggered}/{limit}），"
                    f"事件 {event_id} 未入队，仅可手动触发"
                ),
                payload={
                    "event_id": event_id,
                    "event_type": event_type,
                    "used": quota.auto_triggered,
                    "limit": limit,
                    "quota_date": day.isoformat(),
                },
            )
            event.processed_at = self.now()
            event.result = "limit_reached"
            self.session.flush()
            return {
                "deduped": False,
                "event_id": event_id,
                "event_type": event_type,
                "lead_id": str(lead.id),
                "task_id": None,
                "status": "limit_reached",
                "manual_assess_url": f"/api/sai/leads/{lead.id}/assess",
                "auto_limit": self.quota_state(org_id),
            }

        quota.auto_triggered += 1
        trigger = TRIGGER_LEAD_CREATED if event_type == LEAD_CREATED else TRIGGER_ENRICHMENT
        task = self._create_task(lead, trigger)
        output = self._run_task(task, lead)
        event.task_id = task.id
        event.processed_at = self.now()
        event.result = "task_created" if task.status == "succeeded" else "task_failed"
        self.session.flush()
        state_after = self.quota_state(org_id)
        return {
            "deduped": False,
            "event_id": event_id,
            "event_type": event_type,
            "lead_id": str(lead.id),
            "task_id": str(task.id),
            "status": event.result,
            "task": serialize_task(task),
            "output": serialize_output(output) if output is not None else None,
            "auto_limit": state_after,
        }

    # ------------------------------------------------------------------ 触发
    def assess(self, lead_id, org_id: uuid.UUID, actor: str) -> dict:
        lead = self.get_lead(lead_id, org_id)
        task = self._create_task(lead, TRIGGER_MANUAL, actor=actor)
        output = self._run_task(task, lead, actor=actor)
        return {
            "task": serialize_task(task),
            "output": serialize_output(output) if output is not None else None,
            "auto_limit": self.quota_state(org_id),
        }

    def retry_task(self, task_id: uuid.UUID, org_id: uuid.UUID, actor: str) -> dict:
        task = self.session.get(AssessTask, task_id)
        if task is None or task.org_id != org_id:
            raise NotFound(f"任务不存在: {task_id}")
        lead = self.get_lead(task.lead_id, org_id)
        current = self._current_output(lead.id)
        if task.status == "succeeded" and current is not None and current.task_id == task.id:
            return {
                "task": serialize_task(task),
                "output": serialize_output(current),
                "idempotent": True,
                "auto_limit": self.quota_state(org_id),
            }
        output = self._run_task(task, lead, actor=actor)
        if output is None:
            raise UpstreamFailed(
                "初判重跑仍失败",
                [{"task_id": str(task.id), "status": task.status, "error": task.error}],
            )
        return {
            "task": serialize_task(task),
            "output": serialize_output(output),
            "idempotent": False,
            "auto_limit": self.quota_state(org_id),
        }

    # ------------------------------------------------------------------ 流水线
    def _create_task(self, lead: Lead, trigger: str, actor: str | None = None) -> AssessTask:
        task = AssessTask(
            id=uuid.uuid4(),
            org_id=lead.org_id,
            site_id=lead.site_id,
            created_by=actor or self.settings.default_actor,
            lead_id=lead.id,
            trigger=trigger,
            status="queued",
            scorecard_version=self.settings.scorecard_version,
            review_status="pending",
            review_queue=self.settings.review_queue,
        )
        self.session.add(task)
        self.session.flush()
        return task

    def _run_task(self, task: AssessTask, lead: Lead, actor: str | None = None) -> AssessOutput | None:
        task.status = "running"
        task.started_at = self.now()
        try:
            rows = self.llm.assess(snapshot_of(lead), DIMENSIONS)
            dims = scorecard.normalize(rows)
            score, grade, _band = scorecard.evaluate(dims)
        except (LlmError, scorecard.ScorecardError) as exc:
            task.status = "failed"
            task.error = f"{type(exc).__name__}: {exc}"[:500]
            task.finished_at = self.now()
            self._log(
                "llm_failed",
                org_id=lead.org_id,
                site_id=lead.site_id,
                lead_id=lead.id,
                task_id=task.id,
                detail=task.error,
            )
            self.session.flush()
            return None

        version = self._next_version(lead.id)
        self.session.execute(
            update(AssessOutput)
            .where(AssessOutput.lead_id == lead.id, AssessOutput.is_current.is_(True))
            .values(is_current=False)
        )
        output = AssessOutput(
            id=uuid.uuid4(),
            org_id=lead.org_id,
            site_id=lead.site_id,
            created_by=actor or self.settings.default_actor,
            task_id=task.id,
            lead_id=lead.id,
            version=version,
            source="ai",
            dimensions=dims,
            score=score,
            grade=grade,
            scorecard_version=self.settings.scorecard_version,
            is_current=True,
            llm_model=getattr(self.llm, "model", None),
        )
        reviewer = self.iam.resolve_reviewer(lead)
        task.assigned_reviewer_id = reviewer.user_id
        task.reviewer_role = reviewer.role_label
        task.status = "succeeded"
        task.finished_at = self.now()
        task.error = None
        self.session.add(output)
        self.session.flush()
        self._log(
            "task_succeeded",
            org_id=lead.org_id,
            site_id=lead.site_id,
            lead_id=lead.id,
            task_id=task.id,
            detail=f"trigger={task.trigger} version={version} score={score} grade={grade}",
            payload={"trigger": task.trigger, "version": version, "score": score, "grade": grade},
        )
        return output

    # ------------------------------------------------------------------ 确认
    def confirm(
        self, lead_id, task_id, body: dict, org_id: uuid.UUID, actor: str
    ) -> dict:
        lead = self.get_lead(lead_id, org_id)
        task = self.session.get(AssessTask, task_id)
        if task is None or task.lead_id != lead.id or task.org_id != org_id:
            raise NotFound(f"任务不存在或不属于该线索: {task_id}")
        if task.status != "succeeded":
            raise Conflict(f"任务未成功（status={task.status}），不能确认", [{"task_id": str(task.id)}])
        current = self._current_output(lead.id)
        if current is None or current.task_id != task.id:
            raise Conflict("该任务没有可确认的当前输出", [{"task_id": str(task.id)}])

        edits = body.get("edits") or []
        validated = self._validate_edits(edits, current)

        if validated:
            dims = [dict(row) for row in current.dimensions]
            changed: list[dict] = []
            for edit in validated:
                for row in dims:
                    if row["code"] != edit["dimension"]:
                        continue
                    before = row["level"]
                    if before == edit["level"]:
                        continue
                    changed.append(
                        {
                            "dimension": edit["dimension"],
                            "from": before,
                            "to": edit["level"],
                            "reason": edit["reason"],
                        }
                    )
                    row["level"] = edit["level"]
                    row["level_label"] = LEVEL_LABELS[edit["level"]]
                    row["points"] = LEVEL_POINTS[edit["level"]]
                    row["edited"] = True
                    row["edit_reason"] = edit["reason"]
            if not changed:
                # 全部等级与当前一致：已确认过就按幂等重放处理，未确认过则说明这次没改动
                if task.review_status != "confirmed":
                    raise ValidationError(
                        "修改后的等级与当前等级一致，无需生成人工修改版本",
                        [{"edits": validated}],
                    )
                output = current
            else:
                try:
                    score, grade, _band = scorecard.evaluate(dims)
                except scorecard.ScorecardError as exc:  # 防御：等级非法已被拦截
                    raise ValidationError(str(exc)) from exc

                self.session.execute(
                    update(AssessOutput)
                    .where(AssessOutput.lead_id == lead.id, AssessOutput.is_current.is_(True))
                    .values(is_current=False)
                )
                version = self._next_version(lead.id)
                output = AssessOutput(
                    id=uuid.uuid4(),
                    org_id=lead.org_id,
                    site_id=lead.site_id,
                    created_by=actor,
                    task_id=task.id,
                    lead_id=lead.id,
                    version=version,
                    source="human_edit",
                    dimensions=dims,
                    score=score,
                    grade=grade,
                    scorecard_version=self.settings.scorecard_version,
                    is_current=True,
                    edited_by=actor,
                    edit_reason="；".join(f"{c['dimension']}:{c['reason']}" for c in changed)[:500],
                    llm_model=current.llm_model,
                )
                self.session.add(output)
                self.session.flush()
                self._log(
                    "output_human_edit",
                    org_id=lead.org_id,
                    site_id=lead.site_id,
                    lead_id=lead.id,
                    task_id=task.id,
                    detail=f"version={version} score={score} grade={grade}",
                    payload={"changed": changed, "version": version},
                )
        else:
            output = current

        task.review_status = "confirmed"
        task.reviewed_by = actor
        task.confirmed_at = self.now()
        task.updated_at = self.now()

        writeback = self._writeback(lead, task, output, actor)
        self.session.flush()
        return {
            "task": serialize_task(task),
            "output": serialize_output(output),
            "writeback": writeback,
            "auto_limit": self.quota_state(org_id),
        }

    def _validate_edits(self, edits, current: AssessOutput) -> list[dict]:
        if not isinstance(edits, list):
            raise ValidationError("edits 必须是数组", [{"field": "edits"}])
        problems: list[dict] = []
        validated: list[dict] = []
        seen: set[str] = set()
        for index, raw in enumerate(edits):
            if not isinstance(raw, dict):
                problems.append({"index": index, "message": "编辑项必须是对象"})
                continue
            dimension = str(raw.get("dimension") or raw.get("code") or "").strip()
            if dimension not in DIMENSION_BY_CODE:
                problems.append(
                    {
                        "index": index,
                        "field": "dimension",
                        "message": f"未知维度: {dimension!r}",
                        "allowed": list(DIMENSION_BY_CODE),
                    }
                )
                continue
            if dimension in seen:
                problems.append({"index": index, "field": "dimension", "message": "同一维度重复修改"})
                continue
            seen.add(dimension)
            level = str(raw.get("level") or "").strip().upper()
            if level not in LEVEL_POINTS:
                problems.append(
                    {
                        "index": index,
                        "field": "level",
                        "message": f"维度 {dimension} 等级必须是 A/B/C/D",
                        "got": raw.get("level"),
                    }
                )
                continue
            reason = str(raw.get("reason") or "").strip()
            if not reason:
                problems.append(
                    {
                        "index": index,
                        "field": "reason",
                        "message": "修改维度等级必须填写修改原因",
                        "dimension": dimension,
                    }
                )
                continue
            if len(reason) > REASON_MAX_LEN:
                problems.append(
                    {
                        "index": index,
                        "field": "reason",
                        "message": f"修改原因最多 {REASON_MAX_LEN} 字",
                        "length": len(reason),
                    }
                )
                continue
            validated.append({"dimension": dimension, "level": level, "reason": reason})
        if problems:
            raise ValidationError("确认参数校验失败", problems)
        return validated

    def _writeback(self, lead: Lead, task: AssessTask, output: AssessOutput, actor: str) -> dict:
        request_id = f"wb:{task.id}:{output.id}"
        existing = self.session.execute(
            select(WritebackLog).where(WritebackLog.request_id == request_id)
        ).scalar_one_or_none()
        if existing is not None:
            return {
                "status": existing.status,
                "idempotent": True,
                "fields": dict(existing.fields),
                "attempts": existing.attempts,
            }

        fields = {"ai_grade": output.grade, "ai_score": output.score}
        max_attempts = max(1, int(self.settings.writeback_max_attempts))
        last_error = None
        attempts = 0
        for attempt in range(1, max_attempts + 1):
            attempts = attempt
            try:
                response = self.crm.writeback(lead.id, fields, request_id, attempt)
            except CrmUnavailable as exc:
                last_error = str(exc)
                continue
            lead.ai_grade = output.grade
            lead.ai_score = output.score
            lead.crm_version = int(response.get("crm_version", lead.crm_version + 1))
            lead.updated_at = self.now()
            log = WritebackLog(
                id=uuid.uuid4(),
                org_id=lead.org_id,
                site_id=lead.site_id,
                created_by=actor,
                lead_id=lead.id,
                task_id=task.id,
                output_id=output.id,
                request_id=request_id,
                target="crm",
                fields=fields,
                attempts=attempt,
                status="ok",
                response=response,
            )
            self.session.add(log)
            self.session.flush()
            return {
                "status": "ok",
                "idempotent": False,
                "fields": fields,
                "attempts": attempt,
                "response": response,
            }

        self._log(
            "writeback_failed",
            org_id=lead.org_id,
            site_id=lead.site_id,
            lead_id=lead.id,
            task_id=task.id,
            detail=f"CRM 回写失败，重试 {attempts} 次：{last_error}",
            payload={"fields": fields, "request_id": request_id},
        )
        raise UpstreamFailed(
            f"CRM 回写失败（已重试 {attempts} 次），可原样重试确认接口",
            [{"lead_id": str(lead.id), "fields": fields, "error": last_error, "request_id": request_id}],
        )

    # ------------------------------------------------------------------ 查询
    def get_assessment(self, lead_id, org_id: uuid.UUID) -> dict:
        lead = self.get_lead(lead_id, org_id)
        current = self._current_output(lead.id)
        if current is None:
            raise NotFound(f"线索还没有初判结果: {lead_id}")
        task = self.session.get(AssessTask, current.task_id)
        history = list(
            self.session.execute(
                select(AssessOutput)
                .where(AssessOutput.lead_id == lead.id)
                .order_by(AssessOutput.version.desc())
            ).scalars()
        )
        return {
            "lead": {
                "id": str(lead.id),
                "company_name": lead.company_name,
                "owner_id": str(lead.owner_id) if lead.owner_id else None,
                "ai_grade": lead.ai_grade,
                "ai_score": lead.ai_score,
            },
            "task_id": str(current.task_id),
            "trigger": task.trigger if task is not None else None,
            "assessment": serialize_output(current),
            "review": {
                "queue": task.review_queue if task is not None else self.settings.review_queue,
                "level": "L1",
                "status": task.review_status if task is not None else "pending",
                "reviewer_id": str(task.assigned_reviewer_id) if task and task.assigned_reviewer_id else None,
                "reviewer_role": task.reviewer_role if task is not None else None,
                "reviewed_by": task.reviewed_by if task is not None else None,
                "confirmed_at": task.confirmed_at.isoformat() if task and task.confirmed_at else None,
            },
            "auto_limit": self.quota_state(org_id),
            "history": [
                {
                    "id": str(row.id),
                    "version": row.version,
                    "source": row.source,
                    "score": row.score,
                    "grade": row.grade,
                    "created_at": row.created_at.isoformat() if row.created_at else None,
                }
                for row in history
            ],
        }


# ---------------------------------------------------------------- 序列化工具
def snapshot_of(lead: Lead) -> LeadSnapshot:
    return LeadSnapshot(
        lead_id=str(lead.id),
        company_name=lead.company_name,
        industry=lead.industry,
        region=lead.region,
        scale_band=lead.scale_band,
        contact_role=lead.contact_role,
        source_channel=lead.source_channel,
        demand_note=lead.demand_note,
        urgency=lead.urgency,
        budget_cents=lead.budget_cents,
    )


def serialize_task(task: AssessTask) -> dict:
    return {
        "id": str(task.id),
        "lead_id": str(task.lead_id),
        "trigger": task.trigger,
        "status": task.status,
        "scorecard_version": task.scorecard_version,
        "review_status": task.review_status,
        "review_queue": task.review_queue,
        "assigned_reviewer_id": str(task.assigned_reviewer_id) if task.assigned_reviewer_id else None,
        "reviewer_role": task.reviewer_role,
        "created_at": task.created_at.isoformat() if task.created_at else None,
        "finished_at": task.finished_at.isoformat() if task.finished_at else None,
        "error": task.error,
    }


def serialize_output(output: AssessOutput | None) -> dict | None:
    if output is None:
        return None
    return {
        "id": str(output.id),
        "task_id": str(output.task_id),
        "lead_id": str(output.lead_id),
        "version": output.version,
        "source": output.source,
        "score": output.score,
        "grade": output.grade,
        "grade_band": scorecard.grade_for(output.score)[1],
        "scorecard_version": output.scorecard_version,
        "dimensions": output.dimensions,
        "edited_by": output.edited_by,
        "edit_reason": output.edit_reason,
        "llm_model": output.llm_model,
        "created_at": output.created_at.isoformat() if output.created_at else None,
    }


def _parse_uuid(raw, field: str) -> uuid.UUID:
    if raw is None or str(raw).strip() == "":
        raise ValidationError(f"{field} 必填", [{"field": field}])
    try:
        return uuid.UUID(str(raw))
    except (ValueError, AttributeError, TypeError) as exc:
        raise ValidationError(f"{field} 不是合法 UUID", [{"field": field, "got": str(raw)}]) from exc
