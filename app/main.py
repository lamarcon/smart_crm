"""FastAPI application and HTTP contracts for the Smart CRM."""

from __future__ import annotations

import json
import logging
import uuid
from uuid import UUID
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from typing import Any, Callable, Literal

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi import Path as FastAPIPath
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from sqlalchemy.exc import SQLAlchemyError

from app.auth import (
    AuthSettings,
    CookiePrincipalResolver,
    ResolvedPrincipal,
    SESSION_COOKIE_NAME,
    expire_received_session_cookie,
    unauthenticated_error,
)
from app.database import Database, database
from app.i18n import SUPPORTED_LOCALES, ErrorMessageTranslationMiddleware, resolve_locale, write_user_locale
from app.services.export import export_csv
from app.policies import (
    ADMIN_ROLE,
    CONFIGURABLE_ROLES,
    MODULES,
    Action,
    allowed,
    allowed_scopes,
    can_perform_action,
    effective_permissions,
    module_actions,
    permissions_payload,
)
from app.repositories.permissions import (
    InvalidPermissionError,
    read_all_role_permissions,
    replace_role_permissions,
    validate_matrix,
)
from app.schemas import (
    ACCOUNT_USER_ID_MAX_LENGTH,
    INVALID_ACTION_LINK_MESSAGE,
    PASSWORD_MISMATCH_MESSAGE,
    AccountActionTokenRequest,
    AccountActionViewResponse,
    AccountUserResponse,
    ForgotPasswordRequest,
    ForgotPasswordResponse,
    InvitationAcceptRequest,
    InvitationCreateRequest,
    InvitationResponse,
    PasswordResetRequest,
    UserAccessResponse,
    ActivityEventResponse,
    ActivityPage,
    ActivityQuery,
    BootstrapRequest,
    CompanyActivityQuery,
    CompanyDealSummaryResponse,
    DealPipelineAuditPage,
    DealPipelineHistoryQuery,
    DealPipelineResponse,
    DealPipelineChangeRequest,
    DealPipelineCreateRequest,
    DealPipelineUpdateRequest,
    LOGIN_FAILURE_MESSAGE,
    LocateTenantRequest,
    LocateTenantResponse,
    LoginRequest,
    ObservationCreateRequest,
    ExportRequest,
    PermissionsRequest,
    PreferencesRequest,
    ResetRequest,
    RestoreRequest,
    SaveRequest,
    SessionResponse,
    WorkspaceReferenceError,
    normalize_tenant_identifier,
)
from app.repositories.activity import ActivityCursorError, ActivityScopeError
from app.services.account_access import (
    AccountAccessAuthorizationError,
    AccountAccessService,
    AccountAccessTenantUnavailableError,
    AccountAccessValidationError,
    AccountActionLinkInvalidError,
    AccountActionRateLimitedError,
    AccountAlreadyActiveError,
    AccountPasswordPolicyError,
    AccountReactivationStateError,
    AccountRequiresReactivationError,
    AccountStateError,
    InvitationCommand,
)
from app.services.auth import AuthenticationError, AuthService, SessionContext
from app.api_v1 import register_api_v1
from app.assistant_api import register_assistant
from app.services.assistant import AssistantService, AssistantSettings
from app.services.crm_tools import CrmOperations
from app.services.api_tokens import (
    ApiTokenAuthorizationError,
    ApiTokenNotFoundError,
    ApiTokenService,
    ApiTokenValidationError,
    token_view_payload,
)
from app.services.lead_intake import (
    MAX_BODY_BYTES as LEAD_INTAKE_MAX_BODY_BYTES,
    RETRY_AFTER_SECONDS as LEAD_INTAKE_RETRY_AFTER_SECONDS,
    LeadIntakeAuthorizationError,
    LeadIntakeKeyInvalidError,
    LeadIntakeNotFoundError,
    LeadIntakeRateLimitedError,
    LeadIntakeService,
    LeadIntakeUnavailableError,
    LeadIntakeValidationError,
    key_view_payload,
)
from app.services.activity import (
    ActivityAuthorizationError,
    ActivityNotFoundError,
    ActivityService,
    ActivityValidationError,
)
from app.services.company_deals import CompanyDealNotFoundError, CompanyDealService
from app.services.exchange_rates import ExchangeRateService, snapshot_payload
from app.services.pipeline import (
    DealPipelineAuthorizationError,
    DealPipelineService,
    DealPipelineValidationError,
    DealPipelineVersionConflict,
)
from app.repositories.pipeline import PipelineNotFoundError, PipelineScopeError, UnknownPipelineError
from app.services.workspace import (
    WorkspaceAlreadyInitialized,
    WorkspaceAuthorizationError,
    WorkspaceConflict,
    WorkspaceNotInitialized,
    WorkspaceRecordNotFound,
    WorkspaceRestoreConflict,
    WorkspaceResult,
    WorkspaceService,
    WorkspaceStageConflict,
)
from app.tenant_database import TenantDatabaseRouter, TenantUnavailableError
from app.version import APP_VERSION


APP_DIR = Path(__file__).resolve().parent
STATIC_DIR = APP_DIR / "static"
MAX_BOOTSTRAP_BYTES = 25 * 1024 * 1024
LOG = logging.getLogger("smart-crm-api")
ACCOUNT_ACTION_RETRY_AFTER_SECONDS = 15 * 60
FORGOT_PASSWORD_PATH = "/api/auth/password/forgot"
PUBLIC_TOKEN_PATHS = frozenset(
    {
        "/api/auth/invitations/inspect",
        "/api/auth/invitations/accept",
        "/api/auth/password/reset/inspect",
        "/api/auth/password/reset",
    }
)
PASSWORD_LENGTH_MESSAGE = "A senha deve ter entre 8 e 128 caracteres."
PUBLIC_ACTION_PAGES = ("accept-invite", "reset-password")
DeletedModule = Literal[
    "users", "leads", "contacts", "companies", "deals", "quotes", "products", "notifications"
]


def _revalidated(response):  # noqa: ANN001, ANN202
    """The browser keeps its copy but asks the server (ETag) before each use, so a
    deploy reaches every open screen on the next load without a forced refresh."""

    response.headers.setdefault("Cache-Control", "no-cache")
    return response


class RevalidatedStaticFiles(StaticFiles):
    """Static files (screen, translations) that are always revalidated."""

    def file_response(self, *args, **kwargs):  # noqa: ANN002, ANN003, ANN201
        return _revalidated(super().file_response(*args, **kwargs))


def _error(
    status_code: int,
    code: str,
    message: str,
    **details: object,
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"error": {"code": code, "message": message, **details}},
    )


def _state_payload(state) -> dict:  # noqa: ANN001
    return state.model_dump(by_alias=True, exclude_none=True)


def _result_payload(result: WorkspaceResult) -> dict:
    return {
        "version": result.version,
        "counts": result.counts.model_dump(by_alias=True),
        "state": _state_payload(result.state),
    }


def _session_payload(context: SessionContext) -> SessionResponse:
    return SessionResponse(
        tenant_id=context.principal.tenant_id,
        tenant_slug=context.tenant_slug,
        tenant_display_name=context.tenant_display_name,
        user_id=context.principal.user_id,
        user_name=context.user_name,
        email=context.email,
        role=context.principal.role,
        locale=context.locale if context.locale in SUPPORTED_LOCALES else "pt-BR",
        permissions=permissions_payload(
            effective_permissions(context.principal.role, context.principal.permissions or ())
        ),
    )


def _validation_path(error: RequestValidationError) -> str:
    first = error.errors()[0]
    return ".".join(str(part) for part in first.get("loc", ()))


def _password_policy_error(code: str) -> JSONResponse:
    if code == "password_mismatch":
        return _error(422, "password_mismatch", PASSWORD_MISMATCH_MESSAGE)
    return _error(422, "invalid_password", PASSWORD_LENGTH_MESSAGE)


def _public_token_validation_error(error: RequestValidationError) -> JSONResponse:
    """Map body errors on link routes without revealing anything about the link.

    A missing, oversized or malformed token or slug (or any unexpected field)
    gets the single invalid-link answer; only password problems are explained.
    """

    password_issue = False
    mismatch = False
    for item in error.errors():
        location = item.get("loc", ())
        field = location[1] if len(location) > 1 else None
        if field in {"password", "password_confirmation"}:
            password_issue = True
        elif field is None and PASSWORD_MISMATCH_MESSAGE in str(item.get("msg", "")):
            mismatch = True
        else:
            return _error(400, "invalid_link", INVALID_ACTION_LINK_MESSAGE)
    if mismatch and not password_issue:
        return _password_policy_error("password_mismatch")
    return _password_policy_error("password_length")


def create_app(
    settings=None,  # noqa: ANN001 - reserved application-factory contract
    *,
    database_instance: Database | None = None,
    workspace_service: WorkspaceService | None = None,
    pipeline_service: DealPipelineService | None = None,
    activity_service: ActivityService | None = None,
    company_deal_service: CompanyDealService | None = None,
    static_dir: Path = STATIC_DIR,
    auth_service: AuthService | None = None,
    tenant_router: TenantDatabaseRouter | None = None,
    auth_settings: AuthSettings | None = None,
    principal_dependency: Callable | None = None,
    health_check: Callable[[], bool] | None = None,
    account_access_service: AccountAccessService | None = None,
    exchange_rate_service: ExchangeRateService | None = None,
    lead_intake_service: LeadIntakeService | None = None,
    api_token_service: ApiTokenService | None = None,
    assistant_client: Any | None = None,
    assistant_settings: AssistantSettings | None = None,
) -> FastAPI:
    del settings
    active_exchange_rates = exchange_rate_service or ExchangeRateService()
    active_database = database_instance or database
    active_health_check = health_check or active_database.check_database
    service = workspace_service or WorkspaceService(exchange_rates=active_exchange_rates)
    active_pipeline_service = pipeline_service or DealPipelineService()
    active_activity_service = activity_service or ActivityService()
    active_company_deal_service = company_deal_service or CompanyDealService(
        exchange_rates=active_exchange_rates
    )
    active_auth_settings = auth_settings or AuthSettings(
        expected_origin="https://sc2030.brbots.com"
    )

    if principal_dependency is not None:
        resolve_principal = principal_dependency
    elif auth_service is not None and tenant_router is not None:
        resolve_principal = CookiePrincipalResolver(
            auth_service,
            tenant_router,
            active_auth_settings,
        )
    else:
        async def resolve_principal() -> None:
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "auth_unavailable",
                    "message": "Autenticação temporariamente indisponível.",
                },
            )

    app = FastAPI(title="Smart CRM API", docs_url=None, redoc_url=None)

    def audit_request_denial(
        request: Request,
        outcome_code: str,
        context: SessionContext | None = None,
    ) -> None:
        if getattr(request.state, "security_audited", False) or auth_service is None:
            return
        active_context = context or getattr(request.state, "session_context", None)
        if active_context is None:
            tenant_id = None
            user_id = None
            source = request.cookies.get(SESSION_COOKIE_NAME) or (
                f"{request.method}\0{request.url.path}"
            )
        else:
            tenant_id = active_context.principal.tenant_id
            user_id = active_context.principal.user_id
            source = active_context.token_digest
        correlation_digest = sha256(
            f"request-denial\0{source}".encode("utf-8")
        ).hexdigest()
        try:
            auth_service.record_security_event(
                event_type="request.denied",
                tenant_id=tenant_id,
                user_id=user_id,
                correlation_digest=correlation_digest,
                outcome_code=outcome_code,
                occurred_at=datetime.now(timezone.utc),
            )
        except Exception:
            pass
        request.state.security_audited = True


    @app.middleware("http")
    async def contract_middleware(request: Request, call_next):  # noqa: ANN001
        if (
            request.method == "POST"
            and request.url.path == "/api/workspace/bootstrap"
        ):
            content_length = request.headers.get("content-length")
            if content_length is not None:
                try:
                    if int(content_length) > MAX_BOOTSTRAP_BYTES:
                        response = _error(
                            413,
                            "payload_too_large",
                            "O corpo da migração excede 25 MB.",
                        )
                        response.headers["Cache-Control"] = "no-store"
                        return _add_security_headers(response)
                except ValueError:
                    pass

            body = bytearray()
            async for chunk in request.stream():
                body.extend(chunk)
                if len(body) > MAX_BOOTSTRAP_BYTES:
                    response = _error(
                        413,
                        "payload_too_large",
                        "O corpo da migração excede 25 MB.",
                    )
                    response.headers["Cache-Control"] = "no-store"
                    return _add_security_headers(response)
            request._body = bytes(body)

        response = await call_next(request)
        if request.url.path.startswith(
            (
                "/api/auth",
                "/api/workspace",
                "/api/deal-pipeline",
                "/api/deals",
                "/api/companies",
                "/api/users",
                "/api/lead-intake",
                "/api/public",
                "/api/me",
                "/api/assistant",
                "/mcp",
            )
        ):
            response.headers["Cache-Control"] = "no-store"
        return _add_security_headers(response)

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, error: HTTPException) -> JSONResponse:
        if error.status_code in {401, 403}:
            outcome_code = (
                str(error.detail.get("code", "request_rejected"))
                if isinstance(error.detail, dict)
                else "request_rejected"
            )
            audit_request_denial(request, outcome_code)
        if isinstance(error.detail, dict):
            code = str(error.detail.get("code", "request_rejected"))
            message = str(error.detail.get("message", "Requisição rejeitada."))
            details = {
                key: value
                for key, value in error.detail.items()
                if key not in {"code", "message"}
            }
            response = _error(error.status_code, code, message, **details)
        else:
            response = _error(error.status_code, "request_rejected", str(error.detail))
        if error.headers:
            response.headers.update(error.headers)
        return response

    @app.exception_handler(RequestValidationError)
    async def request_validation_error(
        request: Request, error: RequestValidationError
    ) -> JSONResponse:
        if request.url.path == FORGOT_PASSWORD_PATH:
            # Same answer as every other recovery request (RESET-01).
            return JSONResponse(
                status_code=202, content=ForgotPasswordResponse().model_dump()
            )
        if request.url.path in PUBLIC_TOKEN_PATHS:
            return _public_token_validation_error(error)
        return _error(
            422,
            "validation_error",
            "Payload inválido.",
            path=_validation_path(error),
        )

    @app.exception_handler(WorkspaceReferenceError)
    async def reference_error(
        _request: Request, error: WorkspaceReferenceError
    ) -> JSONResponse:
        return _error(
            422,
            "validation_error",
            error.message,
            path=error.path,
        )

    @app.exception_handler(WorkspaceAlreadyInitialized)
    async def already_initialized(
        _request: Request, error: WorkspaceAlreadyInitialized
    ) -> JSONResponse:
        return _error(
            409,
            "workspace_already_initialized",
            "Workspace já inicializado.",
            currentVersion=error.current_version,
        )

    @app.exception_handler(WorkspaceConflict)
    async def version_conflict(
        _request: Request, error: WorkspaceConflict
    ) -> JSONResponse:
        return _error(
            409,
            "version_conflict",
            "Versão do workspace desatualizada.",
            currentVersion=error.current_version,
        )

    @app.exception_handler(WorkspaceNotInitialized)
    async def not_initialized(
        _request: Request, _error_value: WorkspaceNotInitialized
    ) -> JSONResponse:
        return _error(
            409,
            "workspace_not_initialized",
            "Workspace não inicializado.",
        )

    @app.exception_handler(WorkspaceRecordNotFound)
    async def record_not_found(
        _request: Request, _error_value: WorkspaceRecordNotFound
    ) -> JSONResponse:
        return _error(404, "record_not_found", "Registro excluído não encontrado.")

    @app.exception_handler(WorkspaceRestoreConflict)
    async def restore_conflict(
        _request: Request, _error_value: WorkspaceRestoreConflict
    ) -> JSONResponse:
        return _error(409, "restore_conflict", "O registro não pode ser recuperado.")

    @app.exception_handler(WorkspaceStageConflict)
    async def workspace_stage_conflict(
        _request: Request,
        error: WorkspaceStageConflict,
    ) -> JSONResponse:
        return _error(
            409,
            "stage_configuration_changed",
            "Configuração de etapas foi alterada.",
            currentVersion=error.current_version,
        )

    @app.exception_handler(WorkspaceAuthorizationError)
    async def authorization_error(
        request: Request,
        _error_value: WorkspaceAuthorizationError,
    ) -> JSONResponse:
        audit_request_denial(request, "forbidden")
        if str(_error_value).startswith("item price"):
            return _error(
                403,
                "item_price_forbidden",
                "Seu perfil não pode alterar o preço dos itens nem dar desconto.",
            )
        return _error(403, "forbidden", "Acesso negado.")

    @app.exception_handler(DealPipelineAuthorizationError)
    async def pipeline_authorization_error(
        request: Request,
        _error_value: DealPipelineAuthorizationError,
    ) -> JSONResponse:
        audit_request_denial(request, "forbidden")
        return _error(403, "forbidden", "Acesso negado.")

    @app.exception_handler(ActivityAuthorizationError)
    async def activity_authorization_error(
        request: Request,
        _error_value: ActivityAuthorizationError,
    ) -> JSONResponse:
        audit_request_denial(request, "forbidden")
        return _error(403, "forbidden", "Acesso negado.")

    @app.exception_handler(ActivityNotFoundError)
    async def activity_not_found(
        _request: Request,
        _error_value: ActivityNotFoundError,
    ) -> JSONResponse:
        return _error(404, "activity_not_found", "Registro não encontrado.")

    @app.exception_handler(CompanyDealNotFoundError)
    async def company_deal_not_found(
        _request: Request,
        _error_value: CompanyDealNotFoundError,
    ) -> JSONResponse:
        return _error(404, "company_not_found", "Registro não encontrado.")

    @app.exception_handler(ActivityValidationError)
    @app.exception_handler(ActivityCursorError)
    async def activity_validation_error(
        _request: Request,
        _error_value: ActivityValidationError | ActivityCursorError,
    ) -> JSONResponse:
        return _error(422, "validation_error", "Parâmetros de atividade inválidos.")

    @app.exception_handler(ActivityScopeError)
    async def activity_unavailable(
        _request: Request,
        _error_value: ActivityScopeError,
    ) -> JSONResponse:
        return _error(
            503,
            "activity_unavailable",
            "Histórico temporariamente indisponível.",
        )

    @app.exception_handler(DealPipelineValidationError)
    async def pipeline_validation_error(
        _request: Request,
        error: DealPipelineValidationError,
    ) -> JSONResponse:
        return _error(422, error.code, str(error), path=error.field)

    @app.exception_handler(DealPipelineVersionConflict)
    async def pipeline_version_conflict(
        _request: Request,
        error: DealPipelineVersionConflict,
    ) -> JSONResponse:
        details: dict[str, object] = {
            "currentPipelineVersion": error.current_version,
        }
        if error.current_workspace_version is not None:
            details["currentWorkspaceVersion"] = error.current_workspace_version
        return _error(
            409,
            "pipeline_version_conflict",
            "Versão do funil desatualizada.",
            **details,
        )

    @app.exception_handler(UnknownPipelineError)
    async def pipeline_not_found(_request: Request, _error_value: UnknownPipelineError) -> JSONResponse:
        return _error(404, "pipeline_not_found", "Funil não encontrado.")

    @app.exception_handler(PipelineNotFoundError)
    @app.exception_handler(PipelineScopeError)
    async def pipeline_unavailable(
        _request: Request,
        _error_value: PipelineNotFoundError | PipelineScopeError,
    ) -> JSONResponse:
        return _error(
            503,
            "pipeline_unavailable",
            "Configuração do funil temporariamente indisponível.",
        )

    @app.exception_handler(SQLAlchemyError)
    async def database_error(_request: Request, error: SQLAlchemyError) -> JSONResponse:
        error_id = str(uuid.uuid4())
        LOG.error("database request failed errorId=%s", error_id, exc_info=error)
        return _error(
            503,
            "database_unavailable",
            "Banco de dados indisponível.",
            errorId=error_id,
        )

    @app.exception_handler(Exception)
    async def unexpected_error(_request: Request, error: Exception) -> JSONResponse:
        error_id = str(uuid.uuid4())
        LOG.error("unexpected persistence failure errorId=%s", error_id, exc_info=error)
        return _error(
            500,
            "persistence_error",
            "Não foi possível concluir a operação.",
            errorId=error_id,
        )

    @app.get("/api/version")
    def application_version() -> JSONResponse:
        return JSONResponse(
            content={"version": APP_VERSION},
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/health")
    def health() -> JSONResponse:
        try:
            available = active_health_check()
        except Exception:
            available = False
        if not available:
            return JSONResponse(
                status_code=503,
                content={"status": "degraded"},
                headers={"Cache-Control": "no-store"},
            )
        return JSONResponse(
            content={"status": "ok"},
            headers={"Cache-Control": "no-store"},
        )

    def require_auth_service() -> AuthService:
        if auth_service is None:
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "auth_unavailable",
                    "message": "Autenticação temporariamente indisponível.",
                },
            )
        return auth_service

    def require_expected_origin(request: Request) -> None:
        if request.headers.get("origin") != active_auth_settings.expected_origin:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "invalid_origin",
                    "message": "Origem da requisição inválida.",
                },
            )

    def require_action(principal: ResolvedPrincipal, action: Action) -> None:
        if not can_perform_action(principal.context.principal, action):
            raise HTTPException(
                status_code=403,
                detail={"code": "forbidden", "message": "Acesso negado."},
            )

    @app.post("/api/auth/locate", response_model=LocateTenantResponse)
    def locate_tenant(
        payload: LocateTenantRequest,
        request: Request,
    ):
        require_expected_origin(request)
        location = require_auth_service().locate_tenant(payload.slug)
        if location is None:
            return _error(404, "invalid_login", LOGIN_FAILURE_MESSAGE)
        return LocateTenantResponse(
            slug=location.slug,
            display_name=location.display_name,
        )

    @app.post("/api/auth/login", response_model=SessionResponse)
    def login(payload: LoginRequest, request: Request, response: Response):
        require_expected_origin(request)
        try:
            result = require_auth_service().login(
                payload.slug,
                payload.email,
                payload.password,
                request.client.host if request.client is not None else "unknown",
                now=datetime.now(timezone.utc),
            )
        except (AuthenticationError, TenantUnavailableError):
            return _error(401, "invalid_login", LOGIN_FAILURE_MESSAGE)
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=result.token,
            secure=True,
            httponly=True,
            samesite="strict",
            path="/",
        )
        return _session_payload(result.context)

    @app.get("/api/auth/session", response_model=SessionResponse)
    def current_session(
        principal: ResolvedPrincipal = Depends(resolve_principal),
    ) -> SessionResponse:
        return _session_payload(principal.context)

    @app.post(
        "/api/auth/logout",
        status_code=204,
        response_class=Response,
        response_model=None,
    )
    def logout(request: Request, response: Response) -> None:
        require_expected_origin(request)
        token = request.cookies.get(SESSION_COOKIE_NAME)
        if token:
            require_auth_service().logout(token, now=datetime.now(timezone.utc))
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value="",
            max_age=0,
            expires=0,
            secure=True,
            httponly=True,
            samesite="strict",
            path="/",
        )

    # Account access: invitations, acceptance and password recovery --------

    def require_account_service() -> AccountAccessService:
        if account_access_service is None:
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "account_access_unavailable",
                    "message": "Convites e recuperação de senha temporariamente indisponíveis.",
                },
            )
        return account_access_service

    async def require_public_origin(request: Request) -> None:
        require_expected_origin(request)

    async def resolve_account_admin(request: Request) -> SessionContext:
        if not isinstance(resolve_principal, CookiePrincipalResolver):
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "auth_unavailable",
                    "message": "Autenticação temporariamente indisponível.",
                },
            )
        context = await resolve_principal.authenticate(request)
        if not can_perform_action(context.principal, Action.MANAGE_USERS):
            raise HTTPException(
                status_code=403,
                detail={"code": "forbidden", "message": "Acesso negado."},
            )
        return context

    def source_ip(request: Request) -> str:
        return request.client.host if request.client is not None else "unknown"

    def run_account_admin(request: Request, operation: Callable[[], object]):  # noqa: ANN202
        try:
            return operation()
        except AccountAccessAuthorizationError:
            audit_request_denial(request, "forbidden")
            return _error(403, "forbidden", "Acesso negado.")
        except AccountActionRateLimitedError:
            response = _error(
                429,
                "rate_limited",
                "Muitos convites enviados para este e-mail ou rede. "
                "Aguarde alguns minutos e tente novamente.",
            )
            response.headers["Retry-After"] = str(ACCOUNT_ACTION_RETRY_AFTER_SECONDS)
            return response
        except AccountAlreadyActiveError:
            return _error(409, "account_active", "Este e-mail já pertence a um usuário ativo.")
        except AccountRequiresReactivationError:
            return _error(
                409,
                "account_inactive",
                "Este usuário está inativo. Reative o acesso em vez de enviar um convite.",
            )
        except AccountReactivationStateError:
            return _error(
                409,
                "account_not_inactive",
                "Somente usuários inativos podem ser reativados.",
            )
        except AccountStateError:
            return _error(
                409,
                "invitation_not_pending",
                "Este convite não está mais pendente.",
            )
        except AccountAccessValidationError:
            return _error(422, "validation_error", "Dados do convite inválidos.")
        except (AccountAccessTenantUnavailableError, TenantUnavailableError):
            return _error(
                503,
                "tenant_unavailable",
                "Banco da empresa temporariamente indisponível.",
            )

    def account_user_payload(
        account_service: AccountAccessService,
        context: SessionContext,
        user_id: str,
    ) -> AccountUserResponse:
        view = account_service.account_user(
            context.principal.tenant_id, context.principal, user_id
        )
        return AccountUserResponse(
            id=view.id,
            name=view.name,
            email=view.email,
            jobTitle=view.job_title,
            team=view.team,
            role=view.role,
            status=view.status,
            invitedAt=view.invited_at,
        )

    def account_json(model, status_code: int = 200) -> JSONResponse:  # noqa: ANN001
        return JSONResponse(
            status_code=status_code,
            content=model.model_dump(by_alias=True, mode="json"),
        )

    @app.post(
        "/api/users/invitations",
        status_code=201,
        response_model=InvitationResponse,
    )
    def create_invitation(
        payload: InvitationCreateRequest,
        request: Request,
        context: SessionContext = Depends(resolve_account_admin),
    ):
        account_service = require_account_service()

        def operation() -> JSONResponse:
            result = account_service.invite(
                context.principal.tenant_id,
                context.principal,
                InvitationCommand(
                    name=payload.name,
                    email=payload.email,
                    job_title=payload.job_title,
                    team_id=None,
                    role=payload.role,
                    team_name=payload.team,
                    locale=payload.locale,
                    message=payload.message,
                ),
                source_ip(request),
            )
            return account_json(
                InvitationResponse(
                    user=account_user_payload(account_service, context, result.user_id),
                    deliveryStatus=result.delivery_status,
                    workspaceVersion=result.workspace_version,
                ),
                status_code=201,
            )

        return run_account_admin(request, operation)

    @app.post(
        "/api/users/{user_id}/invitation/resend",
        response_model=InvitationResponse,
    )
    def resend_invitation(
        request: Request,
        user_id: str = FastAPIPath(min_length=1, max_length=ACCOUNT_USER_ID_MAX_LENGTH),
        context: SessionContext = Depends(resolve_account_admin),
    ):
        account_service = require_account_service()

        def operation() -> JSONResponse:
            result = account_service.resend_invitation(
                context.principal.tenant_id,
                context.principal,
                user_id,
                source_ip(request),
            )
            return account_json(
                InvitationResponse(
                    user=account_user_payload(account_service, context, result.user_id),
                    deliveryStatus=result.delivery_status,
                    workspaceVersion=result.workspace_version,
                )
            )

        return run_account_admin(request, operation)

    @app.post(
        "/api/users/{user_id}/invitation/cancel",
        response_model=UserAccessResponse,
    )
    def cancel_invitation(
        request: Request,
        user_id: str = FastAPIPath(min_length=1, max_length=ACCOUNT_USER_ID_MAX_LENGTH),
        context: SessionContext = Depends(resolve_account_admin),
    ):
        account_service = require_account_service()

        def operation() -> JSONResponse:
            result = account_service.cancel_invitation(
                context.principal.tenant_id, context.principal, user_id
            )
            return account_json(
                UserAccessResponse(
                    user=account_user_payload(account_service, context, result.user_id),
                    workspaceVersion=result.workspace_version,
                )
            )

        return run_account_admin(request, operation)

    @app.post(
        "/api/users/{user_id}/reactivate",
        response_model=UserAccessResponse,
    )
    def reactivate_user(
        request: Request,
        user_id: str = FastAPIPath(min_length=1, max_length=ACCOUNT_USER_ID_MAX_LENGTH),
        context: SessionContext = Depends(resolve_account_admin),
    ):
        account_service = require_account_service()

        def operation() -> JSONResponse:
            result = account_service.reactivate_user(
                context.principal.tenant_id, context.principal, user_id
            )
            return account_json(
                UserAccessResponse(
                    user=account_user_payload(account_service, context, result.user_id),
                    workspaceVersion=result.workspace_version,
                )
            )

        return run_account_admin(request, operation)

    def invalid_link_response() -> JSONResponse:
        return _error(400, "invalid_link", INVALID_ACTION_LINK_MESSAGE)

    def reject_token_query(request: Request) -> JSONResponse | None:
        # Tokens travel only in the JSON body; a query string is never accepted.
        return invalid_link_response() if request.query_params else None

    def inspect_public_action(
        payload: AccountActionTokenRequest, request: Request, purpose: str
    ):  # noqa: ANN202
        rejected = reject_token_query(request)
        if rejected is not None:
            return rejected
        try:
            view = require_account_service().inspect_action(
                payload.slug, purpose, payload.token
            )
        except AccountActionLinkInvalidError:
            return invalid_link_response()
        return AccountActionViewResponse(company_name=view.company_name, email=view.email)

    @app.post(
        "/api/auth/invitations/inspect",
        response_model=AccountActionViewResponse,
        dependencies=[Depends(require_public_origin)],
    )
    def inspect_invitation(payload: AccountActionTokenRequest, request: Request):
        return inspect_public_action(payload, request, "invitation")

    @app.post(
        "/api/auth/password/reset/inspect",
        response_model=AccountActionViewResponse,
        dependencies=[Depends(require_public_origin)],
    )
    def inspect_password_reset(payload: AccountActionTokenRequest, request: Request):
        return inspect_public_action(payload, request, "password_reset")

    def complete_public_action(request: Request, operation: Callable[[], None]):  # noqa: ANN202
        rejected = reject_token_query(request)
        if rejected is not None:
            return rejected
        try:
            operation()
        except AccountActionLinkInvalidError:
            return invalid_link_response()
        except AccountPasswordPolicyError as error:
            return _password_policy_error(error.code)
        return Response(status_code=204)

    @app.post(
        "/api/auth/invitations/accept",
        status_code=204,
        response_class=Response,
        response_model=None,
        dependencies=[Depends(require_public_origin)],
    )
    def accept_invitation(payload: InvitationAcceptRequest, request: Request):
        return complete_public_action(
            request,
            lambda: require_account_service().accept_invitation(
                payload.slug,
                payload.token,
                payload.password,
                payload.password_confirmation,
                source_ip(request),
            ),
        )

    @app.post(
        "/api/auth/password/reset",
        status_code=204,
        response_class=Response,
        response_model=None,
        dependencies=[Depends(require_public_origin)],
    )
    def reset_password(payload: PasswordResetRequest, request: Request):
        return complete_public_action(
            request,
            lambda: require_account_service().reset_password(
                payload.slug,
                payload.token,
                payload.password,
                payload.password_confirmation,
                source_ip(request),
            ),
        )

    def run_password_reset_request(slug: str, email: str, address: str) -> None:
        try:
            require_account_service().request_password_reset(slug, email, address)
        except Exception:  # pragma: no cover - the service audits its own outcomes
            LOG.error("password reset request failed", exc_info=False)

    @app.post(
        FORGOT_PASSWORD_PATH,
        status_code=202,
        response_model=ForgotPasswordResponse,
        dependencies=[Depends(require_public_origin)],
    )
    def forgot_password(
        payload: ForgotPasswordRequest,
        request: Request,
        background_tasks: BackgroundTasks,
    ) -> ForgotPasswordResponse:
        # The lookup and any SMTP call run after the response is sent, so the
        # answer neither reveals the outcome nor waits for the mail server.
        if account_access_service is not None:
            background_tasks.add_task(
                run_password_reset_request, payload.slug, payload.email, source_ip(request)
            )
        return ForgotPasswordResponse()

    @app.get("/api/exchange-rates")
    def exchange_rates(
        principal: ResolvedPrincipal = Depends(resolve_principal),
    ) -> JSONResponse:
        require_action(principal, Action.READ)
        return JSONResponse(
            content=snapshot_payload(active_exchange_rates.snapshot()),
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/workspace")
    def load_workspace(
        principal: ResolvedPrincipal = Depends(resolve_principal),
    ) -> dict:
        require_action(principal, Action.READ)
        loaded = service.load(principal.tenant_session, principal.context.principal)
        return {
            "initialized": loaded.initialized,
            "version": loaded.version,
            "state": _state_payload(loaded.state) if loaded.state is not None else None,
        }

    @app.post("/api/export/{module}")
    def export_module(
        module: str,
        payload: ExportRequest,
        request: Request,
        principal: ResolvedPrincipal = Depends(resolve_principal),
    ):  # noqa: ANN202
        require_action(principal, Action.READ)
        if module not in MODULES:
            return _error(404, "record_not_found", "Registro não encontrado.")
        scope = principal.context.principal
        if not allowed(scope, module, "export"):
            audit_request_denial(request, "forbidden")
            return _error(403, "forbidden", "Acesso negado.")
        loaded = service.load(principal.tenant_session, scope)
        if loaded.state is None:
            return _error(409, "workspace_not_initialized", "Workspace não inicializado.")
        locale = resolve_locale(request.headers.get("accept-language"))
        pipeline_names = {
            str(item.id): item.name
            for item in active_pipeline_service.list(principal.tenant_session, scope)
        } if module == "deals" else None
        body, rows = export_csv(loaded.state, module, payload.ids, locale, pipeline_names)
        LOG.info(
            "module exported",
            extra={"workspace_id": scope.workspace_id, "user_id": scope.user_id, "module": module, "rows": rows},
        )
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        return Response(
            content=body,
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="smart-crm-{module}-{stamp}.csv"',
                "Cache-Control": "no-store",
            },
        )

    @app.put("/api/me/preferences")
    def update_my_preferences(
        payload: PreferencesRequest,
        principal: ResolvedPrincipal = Depends(resolve_principal),
    ) -> dict:
        # Only the signed-in user's own language; it is not part of the workspace
        # snapshot, so the workspace version does not change.
        context = principal.context
        if not write_user_locale(
            principal.tenant_session,
            context.principal.workspace_id,
            context.principal.user_id,
            payload.locale,
        ):
            return _error(404, "record_not_found", "Registro não encontrado.")
        return {"locale": payload.locale}

    def _permissions_answer(session, workspace_id: str) -> dict:  # noqa: ANN001
        stored = read_all_role_permissions(session, workspace_id)
        return {
            "roles": {
                role: permissions_payload(effective_permissions(role, stored[role]))
                for role in CONFIGURABLE_ROLES
            },
            "defaults": {
                role: permissions_payload(effective_permissions(role)) for role in CONFIGURABLE_ROLES
            },
            "administrator": permissions_payload(effective_permissions(ADMIN_ROLE)),
            "options": {
                module: {action: list(allowed_scopes(module, action)) for action in module_actions(module)}
                for module in MODULES
            },
        }

    @app.get("/api/permissions")
    def read_permissions(principal: ResolvedPrincipal = Depends(resolve_principal)):  # noqa: ANN202
        require_action(principal, Action.MANAGE_USERS)
        response = JSONResponse(
            _permissions_answer(principal.tenant_session, principal.context.principal.workspace_id)
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.put("/api/permissions")
    def update_permissions(
        payload: PermissionsRequest,
        principal: ResolvedPrincipal = Depends(resolve_principal),
    ):  # noqa: ANN202
        require_action(principal, Action.MANAGE_USERS)
        try:
            rows = validate_matrix(payload.roles)
        except InvalidPermissionError as error:
            return _error(422, "validation_error", "Permissões inválidas.", field=f"roles.{error}")
        workspace_id = principal.context.principal.workspace_id
        replace_role_permissions(principal.tenant_session, workspace_id, rows)
        LOG.info(
            "role permissions updated",
            extra={"workspace_id": workspace_id, "user_id": principal.context.principal.user_id},
        )
        response = JSONResponse(_permissions_answer(principal.tenant_session, workspace_id))
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.post("/api/workspace/bootstrap", status_code=201)
    def bootstrap_workspace(
        payload: BootstrapRequest,
        principal: ResolvedPrincipal = Depends(resolve_principal),
    ) -> dict:
        require_action(principal, Action.IMPORT_DATA)
        return _result_payload(
            service.bootstrap(
                principal.tenant_session,
                principal.context.principal,
                payload.state,
            )
        )

    @app.put("/api/workspace")
    def save_workspace(
        payload: SaveRequest,
        principal: ResolvedPrincipal = Depends(resolve_principal),
    ) -> dict:
        require_action(principal, Action.UPDATE)
        return _result_payload(
            service.save(
                principal.tenant_session,
                principal.context.principal,
                payload.version,
                payload.state,
            )
        )

    @app.post("/api/workspace/reset")
    def reset_workspace(
        payload: ResetRequest,
        principal: ResolvedPrincipal = Depends(resolve_principal),
    ) -> dict:
        require_action(principal, Action.RESET_WORKSPACE)
        return _result_payload(
            service.reset(
                principal.tenant_session,
                principal.context.principal,
                payload.version,
                payload.state,
            )
        )

    @app.get("/api/workspace/deleted")
    def list_deleted(
        module: DeletedModule = Query(),
        principal: ResolvedPrincipal = Depends(resolve_principal),
    ) -> dict:
        require_action(principal, Action.RESTORE_DELETED)
        return {
            "module": module,
            "records": service.list_deleted(
                principal.tenant_session,
                principal.context.principal,
                module,
            ),
        }

    @app.post("/api/workspace/restore")
    def restore_workspace(
        payload: RestoreRequest,
        principal: ResolvedPrincipal = Depends(resolve_principal),
    ) -> dict:
        require_action(principal, Action.RESTORE_DELETED)
        return _result_payload(
            service.restore(
                principal.tenant_session,
                principal.context.principal,
                payload.version,
                payload.module,
                payload.record_id,
            )
        )

    @app.get("/api/deal-pipeline", response_model=DealPipelineResponse)
    def load_deal_pipeline(
        include_archived: bool = Query(default=False),
        pipeline_id: UUID | None = Query(default=None, alias="pipelineId"),
        principal: ResolvedPrincipal = Depends(resolve_principal),
    ) -> DealPipelineResponse:
        require_action(principal, Action.READ)
        if include_archived:
            require_action(principal, Action.MANAGE_PIPELINE)
        return active_pipeline_service.load(
            principal.tenant_session,
            principal.context.principal,
            include_archived=include_archived,
            pipeline_id=pipeline_id,
        )

    @app.put("/api/deal-pipeline", response_model=DealPipelineResponse)
    def update_deal_pipeline(
        payload: DealPipelineUpdateRequest,
        request: Request,
        pipeline_id: UUID | None = Query(default=None, alias="pipelineId"),
        principal: ResolvedPrincipal = Depends(resolve_principal),
    ) -> DealPipelineResponse:
        require_expected_origin(request)
        require_action(principal, Action.MANAGE_PIPELINE)
        return active_pipeline_service.update(
            principal.tenant_session,
            principal.context.principal,
            payload,
            pipeline_id=pipeline_id,
        )

    @app.get("/api/deal-pipeline/history", response_model=DealPipelineAuditPage)
    def deal_pipeline_history(
        query: DealPipelineHistoryQuery = Depends(),
        pipeline_id: UUID | None = Query(default=None, alias="pipelineId"),
        principal: ResolvedPrincipal = Depends(resolve_principal),
    ) -> DealPipelineAuditPage:
        require_action(principal, Action.MANAGE_PIPELINE)
        return active_pipeline_service.history(
            principal.tenant_session,
            principal.context.principal,
            before_id=query.before,
            limit=query.limit,
            pipeline_id=pipeline_id,
        )

    @app.get("/api/deal-pipelines", response_model=list[DealPipelineResponse])
    def list_deal_pipelines(
        include_archived: bool = Query(default=False),
        principal: ResolvedPrincipal = Depends(resolve_principal),
    ) -> list[DealPipelineResponse]:
        require_action(principal, Action.READ)
        if include_archived:
            require_action(principal, Action.MANAGE_PIPELINE)
        return active_pipeline_service.list(
            principal.tenant_session,
            principal.context.principal,
            include_archived=include_archived,
        )

    @app.post("/api/deal-pipelines", response_model=DealPipelineResponse, status_code=201)
    def create_deal_pipeline(
        payload: DealPipelineCreateRequest,
        request: Request,
        principal: ResolvedPrincipal = Depends(resolve_principal),
    ) -> DealPipelineResponse:
        require_expected_origin(request)
        require_action(principal, Action.MANAGE_PIPELINE)
        return active_pipeline_service.create(
            principal.tenant_session,
            principal.context.principal,
            payload.name,
        )

    @app.patch("/api/deal-pipelines/{pipeline_id}", response_model=DealPipelineResponse)
    def change_deal_pipeline(
        pipeline_id: UUID,
        payload: DealPipelineChangeRequest,
        request: Request,
        principal: ResolvedPrincipal = Depends(resolve_principal),
    ) -> DealPipelineResponse:
        require_expected_origin(request)
        require_action(principal, Action.MANAGE_PIPELINE)
        return active_pipeline_service.change(
            principal.tenant_session,
            principal.context.principal,
            pipeline_id,
            expected_version=payload.pipeline_version,
            name=payload.name,
            archived=payload.archived,
            is_default=payload.is_default,
            menu_tab=payload.menu_tab,
            menu_icon=payload.menu_icon,
        )

    @app.get(
        "/api/deals/{deal_id}/activities",
        response_model=ActivityPage,
    )
    def deal_activities(
        deal_id: str,
        query: ActivityQuery = Depends(),
        principal: ResolvedPrincipal = Depends(resolve_principal),
    ) -> ActivityPage:
        require_action(principal, Action.READ)
        return active_activity_service.deal_timeline(
            principal.tenant_session,
            principal.context.principal,
            deal_id,
            query,
        )

    @app.post(
        "/api/deals/{deal_id}/observations",
        response_model=ActivityEventResponse,
    )
    def add_deal_observation(
        deal_id: str,
        payload: ObservationCreateRequest,
        request: Request,
        principal: ResolvedPrincipal = Depends(resolve_principal),
    ) -> ActivityEventResponse:
        require_expected_origin(request)
        require_action(principal, Action.UPDATE)
        return active_activity_service.add_deal_observation(
            principal.tenant_session,
            principal.context.principal,
            deal_id,
            payload,
        )

    @app.get(
        "/api/companies/{company_id}/activities",
        response_model=ActivityPage,
    )
    def company_activities(
        company_id: str,
        query: CompanyActivityQuery = Depends(),
        principal: ResolvedPrincipal = Depends(resolve_principal),
    ) -> ActivityPage:
        require_action(principal, Action.READ)
        return active_activity_service.company_timeline(
            principal.tenant_session,
            principal.context.principal,
            company_id,
            query,
        )

    @app.post(
        "/api/companies/{company_id}/observations",
        response_model=ActivityEventResponse,
    )
    def add_company_observation(
        company_id: str,
        payload: ObservationCreateRequest,
        request: Request,
        principal: ResolvedPrincipal = Depends(resolve_principal),
    ) -> ActivityEventResponse:
        require_expected_origin(request)
        require_action(principal, Action.UPDATE)
        return active_activity_service.add_company_observation(
            principal.tenant_session,
            principal.context.principal,
            company_id,
            payload,
        )

    @app.get(
        "/api/companies/{company_id}/deals",
        response_model=CompanyDealSummaryResponse,
    )
    def company_deals(
        company_id: str,
        principal: ResolvedPrincipal = Depends(resolve_principal),
    ) -> CompanyDealSummaryResponse:
        require_action(principal, Action.READ)
        return active_company_deal_service.summary(
            principal.tenant_session,
            principal.context.principal,
            company_id,
        )

    # Personal API tokens and the REST API v1 ------------------------------------

    async def resolve_account_user(request: Request) -> SessionContext:
        if not isinstance(resolve_principal, CookiePrincipalResolver):
            raise HTTPException(
                status_code=503,
                detail={"code": "auth_unavailable", "message": "Autenticação temporariamente indisponível."},
            )
        return await resolve_principal.authenticate(request)

    def run_api_tokens(request: Request, operation: Callable[[ApiTokenService], object]):  # noqa: ANN202
        if api_token_service is None:
            return _error(503, "api_unavailable", "API temporariamente indisponível.")
        try:
            return operation(api_token_service)
        except ApiTokenAuthorizationError:
            audit_request_denial(request, "forbidden")
            return _error(403, "forbidden", "Acesso negado.")
        except ApiTokenValidationError as error:
            return _error(422, "validation_error", error.message, field=error.field)
        except ApiTokenNotFoundError:
            return _error(404, "not_found", "Token não encontrado.")
        except TenantUnavailableError:
            return _error(503, "tenant_unavailable", "Banco da empresa temporariamente indisponível.")

    @app.get("/api/me/api-tokens")
    def list_api_tokens(
        request: Request,
        all_users: bool = Query(default=False, alias="all"),
        context: SessionContext = Depends(resolve_account_user),
    ):
        def operation(tokens: ApiTokenService) -> JSONResponse:
            now = datetime.now(timezone.utc)
            views = tokens.list_tokens(context.principal.tenant_id, context.principal, all_users=all_users)
            return JSONResponse(content={"tokens": [token_view_payload(view, now) for view in views]})

        return run_api_tokens(request, operation)

    @app.post("/api/me/api-tokens", status_code=201)
    def create_api_token(
        payload: dict,
        request: Request,
        context: SessionContext = Depends(resolve_account_user),
    ):
        def operation(tokens: ApiTokenService) -> JSONResponse:
            created = tokens.create_token(
                context.principal.tenant_id,
                context.principal,
                name=payload.get("name"),
                access=payload.get("access"),
                expires_in_days=payload.get("expiresInDays"),
            )
            return JSONResponse(
                status_code=201,
                content={
                    "token": token_view_payload(created.token, datetime.now(timezone.utc)),
                    "secret": created.raw_token,
                },
            )

        return run_api_tokens(request, operation)

    @app.post("/api/me/api-tokens/{token_id}/revoke")
    def revoke_api_token(
        request: Request,
        token_id: str = FastAPIPath(min_length=1, max_length=64),
        context: SessionContext = Depends(resolve_account_user),
    ):
        def operation(tokens: ApiTokenService) -> JSONResponse:
            view = tokens.revoke_token(context.principal.tenant_id, context.principal, token_id)
            return JSONResponse(content={"token": token_view_payload(view, datetime.now(timezone.utc))})

        return run_api_tokens(request, operation)

    register_api_v1(
        app,
        token_service=api_token_service,
        workspace_service=service,
        pipeline_service=active_pipeline_service,
        source_ip=source_ip,
    )

    crm_operations = CrmOperations(service, active_pipeline_service, active_activity_service)
    register_assistant(
        app,
        assistant_service=(
            AssistantService(tenant_router, crm_operations, assistant_client, settings=assistant_settings)
            if assistant_client is not None and tenant_router is not None
            else None
        ),
        authenticate=resolve_account_user,
        token_service=api_token_service,
        operations=crm_operations,
        source_ip=source_ip,
    )

    # Lead intake: admin-managed keys and the public endpoint -------------------

    def require_lead_intake_service() -> LeadIntakeService:
        if lead_intake_service is None:
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "lead_intake_unavailable",
                    "message": "Captação de Leads temporariamente indisponível.",
                },
            )
        return lead_intake_service

    def run_lead_intake_admin(request: Request, operation: Callable[[], object]):  # noqa: ANN202
        try:
            return operation()
        except LeadIntakeAuthorizationError:
            audit_request_denial(request, "forbidden")
            return _error(403, "forbidden", "Acesso negado.")
        except LeadIntakeValidationError as error:
            return _error(422, "validation_error", error.message, field=error.field)
        except LeadIntakeNotFoundError:
            return _error(404, "not_found", "Chave não encontrada.")
        except TenantUnavailableError:
            return _error(503, "tenant_unavailable", "Banco da empresa temporariamente indisponível.")

    @app.get("/api/lead-intake/keys")
    def list_lead_intake_keys(
        request: Request,
        context: SessionContext = Depends(resolve_account_admin),
    ):
        service = require_lead_intake_service()
        return run_lead_intake_admin(
            request,
            lambda: JSONResponse(
                content={
                    "keys": [
                        key_view_payload(view)
                        for view in service.list_keys(context.principal.tenant_id, context.principal)
                    ]
                }
            ),
        )

    @app.post("/api/lead-intake/keys", status_code=201)
    def create_lead_intake_key(
        payload: dict,
        request: Request,
        context: SessionContext = Depends(resolve_account_admin),
    ):
        service = require_lead_intake_service()

        def operation() -> JSONResponse:
            created = service.create_key(
                context.principal.tenant_id,
                context.principal,
                name=str(payload.get("name") or ""),
                default_channel=str(payload.get("defaultChannel") or ""),
                default_responsible_id=str(payload.get("defaultResponsibleId") or ""),
            )
            return JSONResponse(
                status_code=201,
                content={"key": key_view_payload(created.key), "secret": created.raw_key},
            )

        return run_lead_intake_admin(request, operation)

    @app.post("/api/lead-intake/keys/{key_id}/revoke")
    def revoke_lead_intake_key(
        request: Request,
        key_id: str = FastAPIPath(min_length=1, max_length=64),
        context: SessionContext = Depends(resolve_account_admin),
    ):
        service = require_lead_intake_service()
        return run_lead_intake_admin(
            request,
            lambda: JSONResponse(
                content={
                    "key": key_view_payload(
                        service.revoke_key(context.principal.tenant_id, context.principal, key_id)
                    )
                }
            ),
        )

    @app.post("/api/public/{tenant_slug}/leads")
    async def public_lead_intake(
        request: Request,
        tenant_slug: str = FastAPIPath(min_length=1, max_length=64),
    ):
        service = require_lead_intake_service()
        declared = request.headers.get("content-length")
        if declared is not None and declared.isdigit() and int(declared) > LEAD_INTAKE_MAX_BODY_BYTES:
            return _error(413, "payload_too_large", "O corpo excede 16 KB.")
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > LEAD_INTAKE_MAX_BODY_BYTES:
                return _error(413, "payload_too_large", "O corpo excede 16 KB.")
        try:
            raw_payload = json.loads(bytes(body).decode("utf-8")) if body else None
        except (UnicodeDecodeError, ValueError):
            return _error(400, "invalid_json", "Envie um JSON válido em UTF-8.")
        try:
            result = await run_in_threadpool(
                service.submit,
                tenant_slug,
                request.headers.get("x-smartcrm-key"),
                raw_payload,
                source_ip(request),
            )
        except LeadIntakeRateLimitedError:
            response = _error(429, "rate_limited", "Muitas requisições. Aguarde e tente novamente.")
            response.headers["Retry-After"] = str(LEAD_INTAKE_RETRY_AFTER_SECONDS)
            return response
        except LeadIntakeKeyInvalidError:
            return _error(401, "invalid_key", "Chave de captação inválida.")
        except LeadIntakeNotFoundError:
            return _error(404, "not_found", "Empresa não encontrada.")
        except LeadIntakeValidationError as error:
            return _error(422, "validation_error", error.message, field=error.field)
        except (LeadIntakeUnavailableError, TenantUnavailableError):
            return _error(503, "unavailable", "Serviço temporariamente indisponível.")
        return JSONResponse(
            status_code=201 if result.status == "created" else 200,
            content={"leadId": result.lead_id, "status": result.status},
        )

    @app.get("/")
    def root_shell() -> FileResponse:
        return _revalidated(FileResponse(static_dir / "index.html"))

    def public_action_shell(tenant_slug: str):  # noqa: ANN202
        # The token stays in the URL fragment, which browsers never send here.
        try:
            normalize_tenant_identifier(tenant_slug)
        except ValueError:
            return _error(404, "tenant_not_found", LOGIN_FAILURE_MESSAGE)
        response = FileResponse(static_dir / "index.html")
        response.headers["Cache-Control"] = "no-store"
        return response

    for page in PUBLIC_ACTION_PAGES:
        app.add_api_route(
            f"/{{tenant_slug}}/{page}",
            public_action_shell,
            methods=["GET"],
            name=f"public_{page.replace('-', '_')}_shell",
        )

    @app.get("/{tenant_slug}")
    def tenant_shell(tenant_slug: str, request: Request):
        try:
            normalized_slug = normalize_tenant_identifier(tenant_slug)
        except ValueError:
            return _error(404, "tenant_not_found", LOGIN_FAILURE_MESSAGE)

        token = request.cookies.get(SESSION_COOKIE_NAME)
        if token is not None:
            try:
                context = require_auth_service().current_session(
                    token,
                    now=datetime.now(timezone.utc),
                )
            except AuthenticationError:
                # A page load with an expired or revoked session shows the login
                # screen (and drops the cookie) instead of a raw JSON error.
                audit_request_denial(request, "unauthenticated")
                response = FileResponse(static_dir / "index.html")
                response.headers["Cache-Control"] = "no-store"
                expire_received_session_cookie(request, response)
                return response
            request.state.session_context = context
            if context.tenant_slug != normalized_slug:
                raise HTTPException(
                    status_code=403,
                    detail={
                        "code": "tenant_mismatch",
                        "message": "Empresa da sess\u00e3o n\u00e3o corresponde \u00e0 rota.",
                    },
                )
        return _revalidated(FileResponse(static_dir / "index.html"))

    app.mount("/", RevalidatedStaticFiles(directory=static_dir, html=True), name="static")
    # Outermost: error messages follow the language the client asked for.
    app.add_middleware(ErrorMessageTranslationMiddleware)
    return app


def _add_security_headers(response):  # noqa: ANN001
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Content-Security-Policy"] = "default-src 'self' 'unsafe-inline'"
    return response


app = create_app()
