"""应用装配：create_app 注入配置、会话工厂、模型桩（便于测试与私有化部署）。"""

from __future__ import annotations

import os

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from . import __version__, scorecard
from .api.routes import router
from .config import Settings
from .crm_stub import CrmStub
from .db import Base, build_session_factory, create_engine_from_url
from .errors import SaiError
from .iam_stub import IamStub
from .llm import build_llm
from .models import Base as ModelBase  # noqa: F401  (同义引用，导入即注册元数据)

__all__ = ["create_app", "app"]


def create_app(
    *,
    settings: Settings | None = None,
    engine=None,
    session_factory=None,
    llm=None,
    crm: CrmStub | None = None,
    iam: IamStub | None = None,
    clock=None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    engine = engine or create_engine_from_url(settings.database_url)
    factory = session_factory or build_session_factory(engine)

    app = FastAPI(
        title="SAI 线索初判服务",
        version=__version__,
        description="线索初判接口、CRM 事件订阅、评分卡与业务员确认回写（ClawHunt #2558）",
    )
    app.state.settings = settings
    app.state.engine = engine
    app.state.session_factory = factory
    app.state.llm = llm if llm is not None else build_llm(settings)
    app.state.crm = crm if crm is not None else CrmStub()
    app.state.iam = iam or IamStub(settings.duty_manager_id, settings.duty_manager_role)
    app.state.clock = clock

    app.include_router(router)

    @app.exception_handler(SaiError)
    async def _sai_error_handler(request: Request, exc: SaiError):
        return JSONResponse(status_code=exc.status_code, content=exc.to_dict())

    @app.exception_handler(RequestValidationError)
    async def _validation_handler(request: Request, exc: RequestValidationError):
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "request_invalid",
                    "message": "请求体/路径参数校验失败",
                    "details": exc.errors(),
                }
            },
        )

    @app.on_event("startup")
    def _maybe_create_schema():  # 仅本地演示用；生产建表走 alembic
        if os.environ.get("SAI_AUTO_CREATE") == "1":
            Base.metadata.create_all(engine)

    @app.get("/")
    def _index():
        return {
            "service": "sai-lead-assessment",
            "scorecard_version": scorecard.SCORECARD_VERSION,
            "docs": "/docs",
            "health": "/healthz",
        }

    return app


app = create_app()
