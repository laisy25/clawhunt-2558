"""HTTP 接口：手动触发、事件订阅、查询、确认、重跑。"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Body, Depends, Header, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from .. import scorecard
from ..errors import OrgMismatch
from ..service import SaiService

router = APIRouter()


# ---------------------------------------------------------------- 依赖
def get_session(request: Request):
    factory = request.app.state.session_factory
    session: Session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_service(request: Request, session: Session = Depends(get_session)) -> SaiService:
    state = request.app.state
    return SaiService(
        session,
        state.settings,
        llm=state.llm,
        crm=state.crm,
        iam=state.iam,
        clock=getattr(state, "clock", None),
    )


def org_of(request: Request, x_org_id: str | None = Header(default=None)) -> uuid.UUID:
    if x_org_id:
        try:
            return uuid.UUID(x_org_id)
        except ValueError:
            pass
    return request.app.state.settings.default_org_id


def actor_of(request: Request, x_actor: str | None = Header(default=None)) -> str:
    return (x_actor or request.app.state.settings.default_actor).strip() or "svc.sai"


# ---------------------------------------------------------------- 基础
@router.get("/healthz")
def healthz(request: Request):
    settings = request.app.state.settings
    return {
        "status": "ok",
        "service": "sai-lead-assessment",
        "scorecard_version": settings.scorecard_version,
        "daily_auto_limit": settings.daily_auto_limit,
        "llm_mode": settings.llm_mode,
    }


@router.get("/api/sai/scorecard")
def get_scorecard(request: Request):
    settings = request.app.state.settings
    body = scorecard.describe()
    body["default_daily_auto_limit"] = settings.daily_auto_limit
    return body


# ---------------------------------------------------------------- 手动触发
@router.post("/api/sai/leads/{lead_id}/assess", status_code=201)
def assess_lead(
    lead_id: uuid.UUID,
    request: Request,
    service: SaiService = Depends(get_service),
    org_id: uuid.UUID = Depends(org_of),
    actor: str = Depends(actor_of),
):
    result = service.assess(lead_id, org_id, actor)
    return JSONResponse(status_code=201, content=result)


# ---------------------------------------------------------------- 事件订阅
@router.post("/api/sai/events/crm", status_code=202)
def ingest_crm_event(
    request: Request,
    payload: dict = Body(...),
    service: SaiService = Depends(get_service),
    org_id: uuid.UUID = Depends(org_of),
):
    payload_org = payload.get("org_id")
    if payload_org and str(payload_org).strip().lower() != str(org_id).lower():
        raise OrgMismatch(
            "事件 org_id 与当前请求租户不一致",
            [{"payload_org": str(payload_org), "request_org": str(org_id)}],
        )
    result = service.ingest_event(payload)
    return JSONResponse(status_code=202, content=result)


# ---------------------------------------------------------------- 查询
@router.get("/api/sai/leads/{lead_id}/assessment")
def get_assessment(
    lead_id: uuid.UUID,
    service: SaiService = Depends(get_service),
    org_id: uuid.UUID = Depends(org_of),
):
    return service.get_assessment(lead_id, org_id)


# ---------------------------------------------------------------- 确认
@router.post("/api/sai/leads/{lead_id}/assessment/{task_id}/confirm")
def confirm_assessment(
    lead_id: uuid.UUID,
    task_id: uuid.UUID,
    service: SaiService = Depends(get_service),
    org_id: uuid.UUID = Depends(org_of),
    actor: str = Depends(actor_of),
    body: dict | None = Body(default=None),
):
    return service.confirm(lead_id, task_id, body or {}, org_id, actor)


# ---------------------------------------------------------------- 重跑
@router.post("/api/sai/tasks/{task_id}/run")
def run_task(
    task_id: uuid.UUID,
    service: SaiService = Depends(get_service),
    org_id: uuid.UUID = Depends(org_of),
    actor: str = Depends(actor_of),
):
    return service.retry_task(task_id, org_id, actor)
