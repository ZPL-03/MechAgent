"""MechAgent Studio 本地服务。"""

from __future__ import annotations

import json
import sys
import time
import webbrowser
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from threading import BoundedSemaphore
from typing import Any, Optional, cast
from urllib.parse import urlencode

import uvicorn
from fastapi import APIRouter, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from mechagent import MechAgent, __version__
from mechagent.config import CADSettings, MechAgentConfig, StudioSettings
from mechagent.diagnostics import run_environment_diagnostics
from mechagent.evidence import public_value, verify_manifest
from mechagent.examples import example_payloads
from mechagent.orchestrator.cad_case import (
    STORED_CASE,
    CADCaseInput,
    CADFormat,
    CADPreview,
    CADSurfaceInspection,
    check_cad_confirmation,
    check_cad_source_bytes,
    read_cad_source,
)
from mechagent.orchestrator.capabilities import all_capabilities
from mechagent.orchestrator.structured_case import (
    PreparedStructuredCase,
    StructuredCaseInput,
    prepare_structured_case,
)
from mechagent.runtime.artifacts import ArtifactTransferError
from mechagent.runtime.auth import (
    ApiKeyAuthenticator,
    AuthenticationError,
    AuthorizationError,
    Principal,
    ensure_authorized,
)
from mechagent.runtime.cad_preview import CADPreviewUnavailable, inspect_upload
from mechagent.runtime.manager import JobManager
from mechagent.runtime.rate_limit import RateLimitDecision, SlidingWindowRateLimiter
from mechagent.runtime.store import (
    TERMINAL,
    IdempotencyError,
    JobInput,
    JobStore,
    PageCursorError,
    QueueFullError,
    StorageQuotaError,
)
from mechagent.ui.cad_upload import BoundedCADRoute, CADBase64, decode_cad_upload

_STATIC_DIR = Path(__file__).resolve().parent / "static"
_STUDIO_VIEW_MODES = {"geometry", "mesh", "result"}
_PROJECT_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$"
_HTTP_ERROR_CODES = {
    400: "bad_request",
    401: "authentication_required",
    403: "forbidden",
    404: "not_found",
    409: "conflict",
    413: "request_too_large",
    415: "unsupported_media_type",
    422: "validation_error",
    429: "rate_limited",
    500: "internal_error",
    503: "service_unavailable",
    507: "storage_quota_exceeded",
}


def _api_error_payload(status_code: int, detail: Any, *, code: str | None = None) -> dict[str, Any]:
    """生成稳定的 API 错误字段，同时保留面向用户的诊断内容。"""

    return {
        "code": code or _HTTP_ERROR_CODES.get(status_code, "http_error"),
        "detail": detail,
    }


def _api_error_response(
    status_code: int,
    detail: Any,
    *,
    code: str | None = None,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content=_api_error_payload(status_code, detail, code=code),
        headers=headers,
    )


class StudioProjectScope(BaseModel):
    """作业和预检使用的组织及项目范围。"""

    model_config = ConfigDict(extra="forbid")
    project_id: str = Field(
        default="default",
        min_length=1,
        max_length=128,
        pattern=_PROJECT_ID_PATTERN,
    )
    organization: str | None = Field(default=None, min_length=1, max_length=128)


class StudioSessionScope(BaseModel):
    organization: str
    project_id: str
    can_submit: bool


class StudioSession(BaseModel):
    auth_required: bool
    subject: str
    organization: str
    roles: list[str]
    projects: list[str]
    scope: StudioSessionScope | None


class StudioRunRequest(StudioProjectScope):
    """自然语言仿真请求。"""

    request: str = Field(default="", max_length=20000)
    use_llm_agents: bool = Field(default=False, description="是否启用远端 LLM 辅助。")


class StudioCaseRequest(StudioProjectScope, StructuredCaseInput):
    """结构化仿真请求及其作业范围。"""

    def submission(self) -> StructuredCaseInput:
        return StructuredCaseInput(case=self.case, solver=self.solver)


class StudioCADPreviewRequest(StudioProjectScope):
    """读取文件拓扑，不创建作业和存储对象。"""

    format: CADFormat
    content_base64: CADBase64
    include_surface: bool = False


class StudioCADCaseRequest(StudioProjectScope):
    """提交同一文件及用户确认的外部面。"""

    case: CADCaseInput
    content_base64: CADBase64


class IdentityCreateRequest(BaseModel):
    """创建受管理主体；明文 API key 仅在创建响应中返回一次。"""

    model_config = ConfigDict(extra="forbid")
    subject: str = Field(min_length=1, max_length=128)
    organization: str = Field(min_length=1, max_length=128)
    roles: list[str] = Field(min_length=1)
    projects: list[str] = Field(min_length=1)
    api_key: str | None = Field(default=None, min_length=16, max_length=512)
    expires_at: datetime | None = None


class IdentityPatchRequest(BaseModel):
    """更新主体范围或状态；清除 expires_at 表示永不过期。"""

    model_config = ConfigDict(extra="forbid")
    organization: str = Field(min_length=1, max_length=128)
    roles: list[str] | None = Field(default=None, min_length=1)
    projects: list[str] | None = Field(default=None, min_length=1)
    active: bool | None = None
    expires_at: datetime | None = None


def create_studio_app(
    config: Path = Path("config/mechagent.yaml"), *, studio_settings: StudioSettings | None = None
) -> FastAPI:
    """创建本机单用户 ASGI 应用；生命周期启动持久队列调度。"""
    config_path = config
    if studio_settings is not None:
        configured_settings = studio_settings
    elif config_path.is_file():
        configured_settings = MechAgent.from_config(config_path).config.studio
    else:
        configured_settings = MechAgentConfig().studio
    configured_principal = Principal(
        subject=configured_settings.auth_subject,
        roles=frozenset(configured_settings.auth_roles),
        project_ids=frozenset(configured_settings.auth_projects),
        organization=configured_settings.auth_organization,
    )
    directory = tuple(
        (
            item.api_key_sha256,
            Principal(
                subject=item.subject,
                roles=frozenset(item.roles),
                project_ids=frozenset(item.projects),
                organization=item.organization,
            ),
        )
        for item in configured_settings.auth_principals
    )
    authenticator = ApiKeyAuthenticator(configured_settings.auth_api_key_sha256, directory)
    rate_limiter = SlidingWindowRateLimiter(
        configured_settings.rate_limit_requests,
        configured_settings.rate_limit_window_seconds,
    )
    manager: JobManager | None = None
    cad_import_slot = BoundedSemaphore(1)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        nonlocal manager
        settings = configured_settings
        manager = JobManager(JobStore.from_settings(settings), settings)
        manager.start()
        try:
            yield
        finally:
            manager.close()

    app = FastAPI(
        title="MechAgent Studio API",
        version=__version__,
        docs_url="/api/docs",
        redoc_url=None,
        lifespan=lifespan,
    )

    @app.exception_handler(HTTPException)
    async def handle_http_exception(_request: Request, exc: HTTPException) -> JSONResponse:
        detail = exc.detail
        return _api_error_response(
            exc.status_code,
            detail,
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return _api_error_response(
            422,
            # 校验响应保留字段位置和原因，避免回显用户提交的原始值。
            [{key: error[key] for key in ("loc", "msg", "type")} for error in exc.errors()],
            code="validation_error",
        )

    @app.middleware("http")
    async def api_compatibility_headers(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        decision: RateLimitDecision | None = None
        if (
            configured_settings.auth_required
            and request.url.path.startswith("/api")
            and request.url.path not in {"/api/health", "/api/docs", "/api/openapi.json"}
        ):
            authorization = request.headers.get("Authorization", "")
            token = (
                authorization[7:].strip() if authorization.lower().startswith("bearer ") else None
            )
            try:
                request.state.principal = authenticator.authenticate(token, configured_principal)
            except AuthenticationError as exc:
                try:
                    if manager is None:
                        raise ValueError("作业调度器未启动。")
                    request.state.principal = manager.store.authenticate_identity(token)
                except ValueError:
                    decision = rate_limiter.check(_rate_limit_key(request, None))
                    if not decision.allowed:
                        response = _rate_limit_response(decision)
                        _set_api_headers(response, request.url.path)
                        return response
                    response = _api_error_response(
                        401,
                        str(exc),
                        headers={"WWW-Authenticate": "Bearer"},
                    )
                    _set_api_headers(response, request.url.path)
                    return response
        else:
            request.state.principal = configured_principal
        decision = rate_limiter.check(_rate_limit_key(request, request.state.principal))
        if not decision.allowed:
            response = _rate_limit_response(decision)
            _set_api_headers(response, request.url.path)
            return response
        response = await call_next(request)
        _set_rate_limit_headers(response, decision)
        _set_api_headers(response, request.url.path)
        return response

    def _rate_limit_key(request: Request, current: Principal | None) -> str:
        client = request.client.host if request.client is not None else "unknown"
        subject = current.subject if current is not None else "unauthenticated"
        return f"{subject}@{client}"

    def _rate_limit_response(decision: RateLimitDecision) -> Response:
        response = Response(
            content=json.dumps(
                _api_error_payload(429, "请求频率超过当前 Studio 限额。"), ensure_ascii=False
            ),
            status_code=429,
            media_type="application/json",
        )
        _set_rate_limit_headers(response, decision)
        response.headers["Retry-After"] = str(decision.retry_after)
        return response

    def _set_api_headers(response: Response, path: str) -> None:
        # 作业数据、身份摘要及一次性密钥均不能由浏览器或代理缓存。
        if path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        if path.startswith("/api/v1/"):
            response.headers["X-MechAgent-API-Version"] = "v1"
        elif path.startswith("/api/") and path not in {"/api/docs", "/api/openapi.json"}:
            response.headers["Deprecation"] = "true"
            response.headers["Sunset"] = "2027-06-30"
            response.headers["Link"] = '</api/v1>; rel="successor-version"'

    def _set_rate_limit_headers(response: Response, decision: RateLimitDecision) -> None:
        if decision.limit is not None and decision.remaining is not None:
            response.headers["X-RateLimit-Limit"] = str(decision.limit)
            response.headers["X-RateLimit-Remaining"] = str(decision.remaining)

    def runtime() -> JobManager:
        if manager is None:
            raise HTTPException(503, "作业调度器未启动。")
        return manager

    def principal(request: Request) -> Principal:
        return getattr(request.state, "principal", configured_principal)

    def authorize(
        request: Request, action: str, project_id: str, organization: str | None = None
    ) -> Principal:
        current = principal(request)
        scope_organization = organization or current.organization
        try:
            ensure_authorized(current, action, project_id, scope_organization)
        except AuthorizationError as exc:
            if manager is not None:
                manager.store.audit(
                    subject=current.subject,
                    action=action,
                    project_id=project_id,
                    organization=scope_organization,
                    outcome="denied",
                    details={"path": request.url.path},
                )
            raise HTTPException(403, str(exc)) from exc
        if manager is not None:
            manager.store.audit(
                subject=current.subject,
                action=action,
                project_id=project_id,
                organization=scope_organization,
                outcome="allowed",
                details={"path": request.url.path},
            )
        return current

    def read(job_id: str, request: Request) -> dict[str, Any]:
        try:
            job = runtime().store.get(job_id)
        except KeyError as exc:
            raise HTTPException(404, "作业不存在。") from exc
        authorize(request, "read", str(job["project_id"]), str(job["organization"]))
        return job

    def payload(job: dict[str, Any], *, include_result: bool = True) -> dict[str, Any]:
        try:
            response = runtime().store.payload(job, include_result=include_result)
        except ArtifactTransferError as exc:
            raise HTTPException(503, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        if response.get("result") is not None:
            response["result"] = public_value(response["result"], sanitize_paths=True)
        response["events"] = public_value(response.get("events", []), sanitize_paths=True)
        return response

    def require_scope(request: Request, scope: StudioProjectScope, action: str) -> str:
        current = principal(request)
        organization = scope.organization or current.organization
        if organization == "*":
            raise HTTPException(400, "跨组织管理员必须指定 organization。")
        authorize(request, action, scope.project_id, organization)
        return organization

    @app.get("/api/v1/session")
    def session(
        request: Request,
        project_id: str | None = Query(
            None, min_length=1, max_length=128, pattern=_PROJECT_ID_PATTERN
        ),
        organization: str | None = Query(None, min_length=1, max_length=128),
    ) -> StudioSession:
        """返回当前主体；指定项目时同时确认工作台读写权限。"""

        current = principal(request)
        selected = None
        if project_id is not None:
            scope = StudioProjectScope(project_id=project_id, organization=organization)
            target = require_scope(request, scope, "read")
            selected = StudioSessionScope(
                organization=target,
                project_id=project_id,
                can_submit=current.can("submit", project_id, target),
            )
        elif organization is not None:
            raise HTTPException(400, "指定组织时需要同时选择项目。")
        return StudioSession(
            auth_required=configured_settings.auth_required,
            subject=current.subject,
            organization=current.organization,
            roles=sorted(current.roles),
            projects=sorted(current.project_ids),
            scope=selected,
        )

    def case_config() -> MechAgentConfig:
        try:
            return MechAgent.from_config(config_path).config
        except (OSError, ValueError) as exc:
            raise HTTPException(503, "无法读取作业的执行配置。") from exc

    def preflight(submission: StructuredCaseInput) -> PreparedStructuredCase:
        config = case_config()
        try:
            return prepare_structured_case(
                submission,
                node_frame_limit=config.output.static_node_frame_limit,
                min_mesh_quality=config.mesher.min_quality,
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    def submit(
        body: StudioRunRequest | StudioCaseRequest,
        request: Request,
        key: str | None,
        parent: str | None = None,
    ) -> dict[str, Any]:
        request_text = body.request.strip() if isinstance(body, StudioRunRequest) else ""
        if isinstance(body, StudioRunRequest) and not request_text:
            raise HTTPException(400, "请求不能为空。")
        target_organization = require_scope(request, body, "submit")
        case_input_json = None
        if isinstance(body, StudioCaseRequest):
            submission = body.submission()
            request_text = preflight(submission).case.case_id
            case_input_json = submission.canonical_json()
            use_llm_agents = False
        else:
            use_llm_agents = body.use_llm_agents
        return enqueue(
            request_text,
            use_llm_agents,
            request,
            body.project_id,
            target_organization,
            key,
            parent,
            case_input_json,
        )

    def enqueue(
        request_text: str,
        use_llm_agents: bool,
        request: Request,
        project_id: str,
        organization: str,
        key: str | None,
        parent: str | None,
        case_input_json: str | None,
        *,
        input_file: JobInput | None = None,
    ) -> dict[str, Any]:
        dispatcher = runtime()
        if dispatcher.error:
            raise HTTPException(503, dispatcher.error)
        try:
            return dispatcher.store.submit(
                request_text,
                use_llm_agents,
                config_path,
                max_queued=dispatcher.settings.max_queued,
                idempotency_key=key,
                parent_job_id=parent,
                owner=principal(request).subject,
                project_id=project_id,
                organization=organization,
                case_input_json=case_input_json,
                input_file=input_file,
            )
        except IdempotencyError as exc:
            raise HTTPException(409, str(exc)) from exc
        except QueueFullError as exc:
            raise HTTPException(429, str(exc), headers={"Retry-After": "2"}) from exc
        except StorageQuotaError as exc:
            raise HTTPException(507, str(exc)) from exc
        except (ArtifactTransferError, OSError) as exc:
            raise HTTPException(503, "作业输入无法写入存储。") from exc

    def cad_preview(
        content: bytes,
        source_format: CADFormat,
        settings: CADSettings,
        *,
        include_surface: bool = False,
    ) -> CADPreview:
        if not cad_import_slot.acquire(blocking=False):
            raise HTTPException(429, "CAD 导入正在处理其他请求。", headers={"Retry-After": "2"})
        try:
            return inspect_upload(content, source_format, settings, include_surface=include_surface)
        except (CADPreviewUnavailable, OSError) as exc:
            raise HTTPException(503, public_value(str(exc), sanitize_paths=True)) from exc
        except ValueError as exc:
            raise HTTPException(422, public_value(str(exc), sanitize_paths=True)) from exc
        finally:
            cad_import_slot.release()

    def submit_cad(
        submission: CADCaseInput,
        content: bytes,
        project_id: str,
        organization: str,
        request: Request,
        key: str | None,
        parent: str | None = None,
    ) -> dict[str, Any]:
        try:
            check_cad_source_bytes(content, submission.source)
            config = case_config()
            check_cad_confirmation(
                submission,
                cad_preview(content, submission.source.format, config.cad),
                submission.output_budget(config.output.static_node_frame_limit),
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return enqueue(
            submission.case_id,
            False,
            request,
            project_id,
            organization,
            key,
            parent,
            submission.canonical_json(),
            input_file=JobInput(submission.source.artifact_path, content),
        )

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return cast(
            dict[str, Any],
            public_value(
                {
                    "ok": manager is None or manager.error is None,
                    "product": "MechAgent Studio",
                    "config": str(config_path),
                    "python_executable": sys.executable,
                    "static_ready": _STATIC_DIR.joinpath("index.html").exists(),
                    "runtime": {
                        "ready": manager is not None,
                        "error": manager.error if manager else None,
                    },
                },
                sanitize_paths=True,
            ),
        )

    @app.get("/api/diagnostics")
    def diagnostics(llm: bool = False) -> dict[str, Any]:
        return cast(
            dict[str, Any],
            public_value(
                run_environment_diagnostics(config_path, check_llm=llm),
                sanitize_paths=True,
            ),
        )

    @app.get("/api/capabilities")
    def capabilities() -> dict[str, Any]:
        return {
            "capabilities": [
                {
                    "capability_id": item.capability_id,
                    "task_case_id": item.task_case_id,
                    "title": item.title,
                    "analysis_type": item.analysis_type,
                    "physics_domain": item.physics_domain,
                    "solver_name": item.solver_name,
                    "mesher_name": item.mesher_name,
                    "model_case_ids": list(item.model_case_ids),
                    "example_requests": list(item.example_requests),
                    "planner_description": item.planner_description,
                }
                for item in all_capabilities()
            ]
        }

    @app.get("/api/examples")
    def examples() -> dict[str, Any]:
        return {"examples": example_payloads()}

    @app.post("/api/run")
    def run_simulation(
        body: StudioRunRequest,
        request: Request,
        idempotency_key: str | None = Header(None, min_length=1, max_length=128),
    ) -> dict[str, Any]:
        job = submit(body, request, idempotency_key)
        while job["status"] not in TERMINAL:
            if runtime().error:
                raise HTTPException(503, runtime().error)
            time.sleep(0.25)
            job = read(job["job_id"], request)
        return payload(job)["result"] or {
            "success": False,
            "error": job["error"],
            "job_id": job["job_id"],
            "status": job["status"],
        }

    @app.post("/api/inspect")
    def inspect_simulation(body: StudioRunRequest, request: Request) -> dict[str, Any]:
        request_text = body.request.strip()
        if not request_text:
            raise HTTPException(400, "请求不能为空。")
        require_scope(request, body, "inspect")
        return cast(
            dict[str, Any],
            public_value(
                MechAgent.from_config(config_path)
                .inspect(
                    request_text,
                    use_llm_agents=body.use_llm_agents,
                )
                .model_dump(mode="json"),
                sanitize_paths=True,
            ),
        )

    @app.post("/api/jobs", status_code=202)
    def create_job(
        body: StudioRunRequest,
        request: Request,
        idempotency_key: str | None = Header(None, min_length=1, max_length=128),
    ) -> dict[str, Any]:
        return payload(submit(body, request, idempotency_key))

    @app.post("/api/v1/cases/inspect")
    def inspect_case(body: StudioCaseRequest, request: Request) -> dict[str, Any]:
        require_scope(request, body, "inspect")
        return preflight(body.submission()).inspection()

    @app.post("/api/v1/cases/jobs", status_code=202)
    def submit_case(
        body: StudioCaseRequest,
        request: Request,
        idempotency_key: str | None = Header(None, min_length=1, max_length=128),
    ) -> dict[str, Any]:
        return payload(submit(body, request, idempotency_key))

    cad_routes = APIRouter(prefix="/api/v1/cad", route_class=BoundedCADRoute)

    @cad_routes.post("/inspect", response_model=CADSurfaceInspection | CADPreview)
    def inspect_cad(body: StudioCADPreviewRequest, request: Request) -> CADPreview:
        require_scope(request, body, "inspect")
        return cad_preview(
            decode_cad_upload(body.content_base64),
            body.format,
            case_config().cad,
            include_surface=body.include_surface,
        )

    @cad_routes.post("/jobs", status_code=202)
    def submit_cad_job(
        body: StudioCADCaseRequest,
        request: Request,
        idempotency_key: str | None = Header(None, min_length=1, max_length=128),
    ) -> dict[str, Any]:
        organization = require_scope(request, body, "submit")
        return payload(
            submit_cad(
                body.case,
                decode_cad_upload(body.content_base64),
                body.project_id,
                organization,
                request,
                idempotency_key,
            )
        )

    app.include_router(cad_routes)

    @app.get("/api/jobs/{job_id}")
    def read_job(
        job_id: str,
        request: Request,
        project_id: str | None = Query(
            None, min_length=1, max_length=128, pattern=_PROJECT_ID_PATTERN
        ),
        organization: str | None = Query(None, min_length=1, max_length=128),
    ) -> dict[str, Any]:
        job = read(job_id, request)
        # 按标识打开作业可限定当前工作台范围，且继续使用作业自身的授权规则。
        if (project_id is not None and job["project_id"] != project_id) or (
            organization is not None and job["organization"] != organization
        ):
            raise HTTPException(404, "当前项目中没有该作业。")
        return payload(job)

    @app.get("/api/jobs")
    def list_jobs(
        request: Request,
        project_id: str = Query("default", min_length=1, max_length=128),
        organization: str | None = Query(None, min_length=1, max_length=128),
        limit: int = Query(50, ge=1, le=100),
        cursor: str | None = Query(None, min_length=1, max_length=512),
        offset: int | None = Query(None, ge=0),
    ) -> dict[str, Any]:
        if cursor is not None and offset is not None:
            raise HTTPException(400, "offset 和 cursor 不能同时使用。")
        current = principal(request)
        if current.organization != "*" and organization not in {None, current.organization}:
            raise HTTPException(403, "主体不能读取其他组织。")
        scope_organization = current.organization if current.organization != "*" else organization
        current = authorize(request, "read", project_id, scope_organization)
        owner = None if "admin" in current.roles else current.subject
        try:
            page = runtime().store.list_jobs_page(
                limit=limit,
                offset=offset,
                cursor=cursor,
                owner=owner,
                project_id=project_id,
                organization=scope_organization,
            )
        except PageCursorError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {
            "jobs": [payload(item, include_result=False) for item in page["items"]],
            "pagination": {
                "limit": limit,
                "next_cursor": page["next_cursor"],
                "has_more": page["has_more"],
            },
        }

    @app.get("/api/audit")
    def audit_events(
        request: Request,
        project_id: str = Query("default", min_length=1, max_length=128),
        organization: str | None = Query(None, min_length=1, max_length=128),
        limit: int = Query(100, ge=1, le=1000),
        cursor: str | None = Query(None, min_length=1, max_length=512),
    ) -> dict[str, Any]:
        current = principal(request)
        if current.organization != "*" and organization not in {None, current.organization}:
            raise HTTPException(403, "主体不能读取其他组织。")
        scope_organization = current.organization if current.organization != "*" else organization
        current = authorize(request, "inspect", project_id, scope_organization)
        if "admin" not in current.roles:
            raise HTTPException(403, "只有 admin 可以读取审计事件。")
        try:
            page = runtime().store.list_audit_events_page(
                limit=limit,
                cursor=cursor,
                project_id=project_id,
                organization=scope_organization,
            )
        except PageCursorError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {
            "events": page["items"],
            "pagination": {
                "limit": limit,
                "next_cursor": page["next_cursor"],
                "has_more": page["has_more"],
            },
        }

    @app.get("/api/metrics")
    def metrics(
        request: Request,
        project_id: str | None = Query(None, min_length=1, max_length=128),
        organization: str | None = Query(None, min_length=1, max_length=128),
    ) -> dict[str, Any]:
        """返回受项目权限约束的脱敏作业、结果、证据和 worker 资源指标。"""

        current = principal(request)
        if current.organization != "*" and organization not in {None, current.organization}:
            raise HTTPException(403, "主体不能读取其他组织。")
        scope_organization = current.organization if current.organization != "*" else organization
        if project_id is None:
            authorize(request, "inspect", "*", scope_organization)
            return {"metrics": runtime().store.metrics(organization=scope_organization)}
        authorize(request, "inspect", project_id, scope_organization)
        owner = None if "admin" in current.roles else current.subject
        return {
            "metrics": runtime().store.metrics(
                project_id=project_id, owner=owner, organization=scope_organization
            )
        }

    def require_admin(request: Request) -> Principal:
        current = principal(request)
        if "admin" not in current.roles:
            raise HTTPException(403, "只有 admin 可以管理主体目录。")
        return current

    def expires_timestamp(value: datetime | None) -> float | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise HTTPException(422, "expires_at 必须包含时区。")
        timestamp = value.astimezone(timezone.utc).timestamp()
        if timestamp <= time.time():
            raise HTTPException(422, "expires_at 必须晚于当前时间。")
        return timestamp

    @app.get("/api/identities")
    def list_identities(request: Request) -> dict[str, Any]:
        current = require_admin(request)
        scope = None if current.organization == "*" else current.organization
        return {"identities": runtime().store.list_identities(organization=scope)}

    @app.post("/api/identities", status_code=201)
    def create_identity(body: IdentityCreateRequest, request: Request) -> dict[str, Any]:
        current = require_admin(request)
        if current.organization != "*" and body.organization != current.organization:
            raise HTTPException(403, "主体只能加入当前组织。")
        try:
            identity, secret = runtime().store.create_identity(
                subject=body.subject,
                organization=body.organization,
                roles=body.roles,
                projects=body.projects,
                api_key=body.api_key,
                expires_at=expires_timestamp(body.expires_at),
            )
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        runtime().store.audit(
            subject=current.subject,
            action="identity.create",
            project_id="*",
            organization=body.organization,
            outcome="allowed",
            details={"subject": identity["subject"]},
        )
        return {"identity": identity, "api_key": secret}

    @app.patch("/api/identities/{subject}")
    def update_identity(
        subject: str, body: IdentityPatchRequest, request: Request
    ) -> dict[str, Any]:
        current = require_admin(request)
        if current.organization != "*" and body.organization != current.organization:
            raise HTTPException(403, "主体只能保留在当前组织。")
        try:
            existing = runtime().store.get_identity(subject)
            if current.organization != "*" and existing["organization"] != current.organization:
                raise HTTPException(403, "主体不属于当前组织。")
            identity = runtime().store.update_identity(
                subject,
                organization=body.organization,
                roles=body.roles,
                projects=body.projects,
                active=body.active,
                expires_at=expires_timestamp(body.expires_at),
                preserve_expires_at="expires_at" not in body.model_fields_set,
            )
        except KeyError as exc:
            raise HTTPException(404, "主体不存在。") from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        runtime().store.audit(
            subject=current.subject,
            action="identity.update",
            project_id="*",
            organization=identity["organization"],
            outcome="allowed",
            details={"subject": identity["subject"]},
        )
        if current.organization != "*" and identity["organization"] != current.organization:
            raise HTTPException(403, "主体只能保留在当前组织。")
        return {"identity": identity}

    @app.post("/api/identities/{subject}/rotate")
    def rotate_identity(subject: str, request: Request) -> dict[str, Any]:
        current = require_admin(request)
        try:
            existing = runtime().store.get_identity(subject)
            if current.organization != "*" and existing["organization"] != current.organization:
                raise HTTPException(403, "主体不属于当前组织。")
            identity, secret = runtime().store.rotate_identity(subject)
        except KeyError as exc:
            raise HTTPException(404, "主体不存在。") from exc
        runtime().store.audit(
            subject=current.subject,
            action="identity.rotate",
            project_id="*",
            organization=identity["organization"],
            outcome="allowed",
            details={"subject": identity["subject"]},
        )
        return {"identity": identity, "api_key": secret}

    @app.delete("/api/identities/{subject}")
    def disable_identity(subject: str, request: Request) -> dict[str, Any]:
        current = require_admin(request)
        try:
            existing = runtime().store.get_identity(subject)
            if current.organization != "*" and existing["organization"] != current.organization:
                raise HTTPException(403, "主体不属于当前组织。")
            identity = runtime().store.disable_identity(subject)
        except KeyError as exc:
            raise HTTPException(404, "主体不存在。") from exc
        runtime().store.audit(
            subject=current.subject,
            action="identity.disable",
            project_id="*",
            organization=identity["organization"],
            outcome="allowed",
            details={"subject": identity["subject"]},
        )
        return {"identity": identity}

    @app.post("/api/jobs/{job_id}/cancel", status_code=202)
    def cancel_job(job_id: str, request: Request) -> dict[str, Any]:
        job = read(job_id, request)
        authorize(request, "cancel", str(job["project_id"]), str(job["organization"]))
        store = runtime().store
        if store.cancel(job_id):
            try:
                store.write_job_manifest(
                    job_id, "cancelled", {"job_id": job_id, "error_code": "cancelled_before_start"}
                )
                store.index_artifacts(job_id)
            except ArtifactTransferError as exc:
                raise HTTPException(503, str(exc)) from exc
            except (OSError, ValueError) as exc:
                raise HTTPException(409, "取消作业的输入或证据清单无法校验。") from exc
        return payload(read(job_id, request))

    @app.post("/api/jobs/{job_id}/retry", status_code=202)
    def retry_job(
        job_id: str,
        request: Request,
        idempotency_key: str | None = Header(None, min_length=1, max_length=128),
    ) -> dict[str, Any]:
        job = read(job_id, request)
        authorize(request, "retry", str(job["project_id"]), str(job["organization"]))
        if job["status"] not in TERMINAL:
            raise HTTPException(409, "只有终态作业可以重试。")
        scope = {"project_id": job["project_id"], "organization": job["organization"]}
        body: StudioRunRequest | StudioCaseRequest
        if job["case_input_json"] is not None:
            try:
                original = STORED_CASE.validate_json(job["case_input_json"])
            except ValidationError as exc:
                raise HTTPException(409, "存档案例无法解析，不能重试。") from exc
            if isinstance(original, CADCaseInput):
                organization = require_scope(request, StudioProjectScope(**scope), "submit")
                try:
                    source = runtime().store.materialize_artifact(
                        job_id, original.source.artifact_path
                    )
                    content = read_cad_source(source)
                except ArtifactTransferError as exc:
                    raise HTTPException(503, "CAD 源文件存储不可用。") from exc
                except (KeyError, OSError, ValueError) as exc:
                    raise HTTPException(409, "CAD 源文件缺失或完整性校验失败。") from exc
                return payload(
                    submit_cad(
                        original,
                        content,
                        str(job["project_id"]),
                        organization,
                        request,
                        idempotency_key,
                        job_id,
                    )
                )
            body = StudioCaseRequest(case=original.case, solver=original.solver, **scope)
        else:
            body = StudioRunRequest(
                request=job["request"], use_llm_agents=job["use_llm_agents"], **scope
            )
        return payload(submit(body, request, idempotency_key, job_id))

    @app.get("/api/jobs/{job_id}/evidence")
    def job_evidence(job_id: str, request: Request) -> dict[str, Any]:
        job = read(job_id, request)
        if job["status"] not in TERMINAL:
            raise HTTPException(409, "作业尚未结束。")
        path = runtime().store.directory(job_id) / "manifest.json"
        if not path.is_file():
            raise HTTPException(409, "作业证据清单缺失。")
        errors = verify_manifest(path)
        return {
            "valid": not errors,
            "errors": errors,
            "manifest": json.loads(path.read_text(encoding="utf-8")),
        }

    @app.get("/api/jobs/{job_id}/artifacts")
    def job_artifacts(job_id: str, request: Request) -> dict[str, Any]:
        """返回作业对象索引，不暴露本机绝对路径。"""

        job = read(job_id, request)
        if job["status"] not in TERMINAL:
            raise HTTPException(409, "作业尚未结束。")
        return {"artifacts": runtime().store.list_artifacts(job_id)}

    @app.get("/api/jobs/{job_id}/artifacts/{artifact_path:path}")
    def download_job_artifact(job_id: str, artifact_path: str, request: Request) -> FileResponse:
        """在作业权限范围内恢复并返回一个对象。"""

        job = read(job_id, request)
        if job["status"] not in TERMINAL:
            raise HTTPException(409, "作业尚未结束。")
        try:
            record = next(
                item
                for item in runtime().store.list_artifacts(job_id)
                if item["path"] == artifact_path.replace("\\", "/")
            )
            path = runtime().store.materialize_artifact(job_id, artifact_path)
        except StopIteration as exc:
            raise HTTPException(404, "作业对象不存在。") from exc
        except KeyError as exc:
            raise HTTPException(404, "作业对象不存在。") from exc
        except ArtifactTransferError as exc:
            raise HTTPException(503, str(exc)) from exc
        except (OSError, ValueError) as exc:
            detail = str(exc) if isinstance(exc, ValueError) else "作业对象读取失败。"
            raise HTTPException(409, detail) from exc
        return FileResponse(
            path,
            media_type=str(record["media_type"]),
            filename=Path(str(record["path"])).name,
            headers={
                "ETag": f'"sha256:{record["sha256"]}"',
                "X-MechAgent-Artifact-SHA256": str(record["sha256"]),
            },
        )

    # v1 是稳定客户端边界；旧 /api 路径保留兼容期并通过响应头声明迁移终点。
    _versioned_routes = (
        ("/api/v1/health", health, ["GET"], None),
        ("/api/v1/diagnostics", diagnostics, ["GET"], None),
        ("/api/v1/capabilities", capabilities, ["GET"], None),
        ("/api/v1/examples", examples, ["GET"], None),
        ("/api/v1/run", run_simulation, ["POST"], None),
        ("/api/v1/inspect", inspect_simulation, ["POST"], None),
        ("/api/v1/jobs", create_job, ["POST"], 202),
        ("/api/v1/jobs/{job_id}", read_job, ["GET"], None),
        ("/api/v1/jobs", list_jobs, ["GET"], None),
        ("/api/v1/audit", audit_events, ["GET"], None),
        ("/api/v1/metrics", metrics, ["GET"], None),
        ("/api/v1/identities", list_identities, ["GET"], None),
        ("/api/v1/identities", create_identity, ["POST"], 201),
        ("/api/v1/identities/{subject}", update_identity, ["PATCH"], None),
        ("/api/v1/identities/{subject}/rotate", rotate_identity, ["POST"], None),
        ("/api/v1/identities/{subject}", disable_identity, ["DELETE"], None),
        ("/api/v1/jobs/{job_id}/cancel", cancel_job, ["POST"], 202),
        ("/api/v1/jobs/{job_id}/retry", retry_job, ["POST"], 202),
        ("/api/v1/jobs/{job_id}/evidence", job_evidence, ["GET"], None),
        ("/api/v1/jobs/{job_id}/artifacts", job_artifacts, ["GET"], None),
        (
            "/api/v1/jobs/{job_id}/artifacts/{artifact_path:path}",
            download_job_artifact,
            ["GET"],
            None,
        ),
    )
    for path, endpoint, methods, status_code in _versioned_routes:
        if status_code is None:
            app.add_api_route(path, endpoint, methods=methods, include_in_schema=True)
        else:
            app.add_api_route(
                path,
                endpoint,
                methods=methods,
                include_in_schema=True,
                status_code=status_code,
            )

    @app.get("/{full_path:path}")
    def serve_studio(full_path: str) -> Response:
        if full_path.startswith("api/"):
            raise HTTPException(404, "API 不存在。")
        if _STATIC_DIR.joinpath("index.html").exists():
            static_file = _static_file_for(full_path)
            if static_file is not None and static_file.is_file():
                return FileResponse(static_file)
            return FileResponse(_STATIC_DIR / "index.html")
        return HTMLResponse(render_index_html())

    return app


def run_studio(
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    config: Path = Path("config/mechagent.yaml"),
    open_browser: bool = False,
    request: str | None = None,
    use_llm_agents: bool = False,
    view: str = "geometry",
    auto_run: bool = False,
) -> None:
    """启动 MechAgent Studio。"""

    bind_url = _studio_url(host, port)
    browser_url = _studio_entry_url(
        host,
        port,
        request=request,
        use_llm_agents=use_llm_agents,
        view=view,
        auto_run=auto_run,
    )
    print(f"MechAgent Studio 服务: {bind_url}")
    print(f"浏览器入口: {browser_url}")
    if open_browser:
        webbrowser.open(browser_url)
    uvicorn.run(create_studio_app(config), host=host, port=port)


def _browser_url(host: str, port: int) -> str:
    browser_host = "127.0.0.1" if host in {"0.0.0.0", "::", ""} else host
    return _studio_url(browser_host, port)


def _studio_entry_url(
    host: str,
    port: int,
    *,
    request: str | None = None,
    use_llm_agents: bool = False,
    view: str = "geometry",
    auto_run: bool = False,
) -> str:
    normalized_view = _normalize_studio_view(view)
    query: dict[str, str] = {}
    request_text = request.strip() if request else ""
    if auto_run and not request_text:
        msg = "自动运行需要提供自然语言请求。"
        raise ValueError(msg)
    if request_text:
        query["request"] = request_text
    if use_llm_agents:
        query["llm"] = "1"
    if query or auto_run or normalized_view != "geometry":
        query["view"] = normalized_view
    if auto_run:
        query["run"] = "1"
    if not query:
        return _browser_url(host, port)
    return f"{_browser_url(host, port).rstrip('/')}/studio?{urlencode(query)}"


def _normalize_studio_view(view: str) -> str:
    normalized = view.strip().lower()
    if normalized not in _STUDIO_VIEW_MODES:
        choices = "、".join(sorted(_STUDIO_VIEW_MODES))
        msg = f"Studio 视图必须是 {choices}。"
        raise ValueError(msg)
    return normalized


def _studio_url(host: str, port: int) -> str:
    url_host = host
    if ":" in url_host and not url_host.startswith("["):
        url_host = f"[{url_host}]"
    return f"http://{url_host}:{port}"


def render_index_html() -> str:
    """返回静态资源缺失时的 HTML 响应。"""

    return _FALLBACK_HTML


def _static_file_for(full_path: str) -> Optional[Path]:
    relative = Path(full_path or "index.html")
    if relative.is_absolute() or ".." in relative.parts:
        return None
    candidate = (_STATIC_DIR / relative).resolve()
    try:
        candidate.relative_to(_STATIC_DIR.resolve())
    except ValueError:
        return None
    return candidate


_FALLBACK_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>MechAgent Studio</title>
  <style>
    body {
      margin: 0;
      min-height: 100vh;
      display: grid;
      place-items: center;
      background: #f5f7fa;
      color: #172033;
      font-family: Inter, "Segoe UI", "Microsoft YaHei", Arial, sans-serif;
    }
    main {
      width: min(720px, calc(100vw - 32px));
      background: #ffffff;
      border: 1px solid #d9e0e7;
      border-radius: 8px;
      padding: 28px;
      box-shadow: 0 24px 60px rgba(15, 23, 42, 0.08);
    }
    h1 { margin: 0 0 12px; font-size: 24px; letter-spacing: 0; }
    p { margin: 0; color: #5d6b82; line-height: 1.7; }
    code { color: #1e5aa7; }
  </style>
</head>
<body>
  <main>
    <h1>MechAgent Studio 静态资源未构建</h1>
    <p>运行 <code>npm --prefix apps/mechagent-studio ci --no-audit --no-fund</code> 和
      <code>npm --prefix apps/mechagent-studio run build</code> 后，
      <code>python -m mechagent.cli studio</code> 会服务完整产品界面。</p>
  </main>
</body>
</html>
"""
