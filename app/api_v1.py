"""REST API v1: Leads, Contatos, Empresas, Negócios and Produtos with personal tokens.

Routes live under ``/api/v1/{tenant_slug}`` and take ``Authorization: Bearer
sct_...``. Every call runs as the token's user: reads go through the same
projection as the screens (only the records that user may see) and writes go
through the same workspace save (permissions per record, references, stage
rules, history, automations and the workspace version), so open screens reload
instead of overwriting API changes.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Callable

from fastapi import FastAPI, Query, Request
from fastapi import Path as FastAPIPath
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response
from pydantic import ValidationError

from app.policies import permission_scope
from app.schemas import WorkspaceReferenceError
from app.services.api_tokens import (
    RECORDS_READ_PER_HOUR,
    RETRY_AFTER_SECONDS,
    ApiRequestContext,
    ApiTokenInvalidError,
    ApiTokenNotFoundError,
    ApiTokenRateLimitedError,
    ApiTokenReadOnlyError,
    ApiTokenReadQuotaError,
    ApiTokenService,
    count_records,
)
from app.services.crm_tools import MODULES, CrmOperations, CrmToolError, ToolContext
from app.services.pipeline import DealPipelineService
from app.services.workspace import (
    WorkspaceAuthorizationError,
    WorkspaceConflict,
    WorkspaceNotInitialized,
    WorkspaceService,
    WorkspaceStageConflict,
)
from app.tenant_database import TenantUnavailableError

API_MODULES = MODULES
MAX_BODY_BYTES = 256 * 1024
DEFAULT_LIMIT = 50
MAX_LIMIT = 200
SAVE_ATTEMPTS = 3
READ_QUOTA_RETRY_AFTER_SECONDS = 600
# Errors raised by the shared CRM operations carry status, code and message.
ApiError = CrmToolError


def _error(status: int, code: str, message: str, **details: object) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": {"code": code, "message": message, **details}})


def register_api_v1(
    app: FastAPI,
    *,
    token_service: ApiTokenService | None,
    workspace_service: WorkspaceService,
    pipeline_service: DealPipelineService,
    source_ip: Callable[[Request], str],
    clock: Callable[[], datetime] | None = None,
) -> None:
    now_of = clock or (lambda: datetime.now(timezone.utc))

    def run(request: Request, slug: str, *, write: bool, operation: Callable[[ApiRequestContext], Any]) -> Any:
        if token_service is None:
            raise ApiError(503, "api_unavailable", "API temporariamente indisponível.")
        raw_token = token_service.bearer_token(request.headers.get("authorization"))
        attempts = SAVE_ATTEMPTS if write else 1
        for attempt in range(attempts):
            try:
                with token_service.request(slug, raw_token, source_ip(request), write=write) as context:
                    result = operation(context)
                    if not write:
                        token_service.charge_reads(context, count_records(result))
                    return result
            except WorkspaceConflict:
                if attempt == attempts - 1:
                    raise ApiError(409, "version_conflict", "O workspace mudou durante a gravação. Tente de novo.") from None
        raise AssertionError("unreachable")

    async def call(request: Request, slug: str, *, write: bool, operation: Callable[[ApiRequestContext], Any], status: int = 200) -> Response:
        try:
            result = await run_in_threadpool(run, request, slug, write=write, operation=operation)
        except ApiError as error:
            return _error(error.status, error.code, error.message, **error.details)
        except ApiTokenReadQuotaError:
            response = _error(
                429,
                "read_limit",
                f"Este token atingiu o limite de {RECORDS_READ_PER_HOUR} registros lidos por hora. Aguarde e tente de novo.",
            )
            response.headers["Retry-After"] = str(READ_QUOTA_RETRY_AFTER_SECONDS)
            return response
        except ApiTokenRateLimitedError:
            response = _error(429, "rate_limited", "Muitas requisições. Aguarde e tente novamente.")
            response.headers["Retry-After"] = str(RETRY_AFTER_SECONDS)
            return response
        except ApiTokenReadOnlyError:
            return _error(403, "read_only_token", "Este token é só de leitura.")
        except ApiTokenInvalidError:
            response = _error(401, "invalid_token", "Token de API inválido.")
            response.headers["WWW-Authenticate"] = 'Bearer realm="smart-control"'
            return response
        except ApiTokenNotFoundError:
            return _error(404, "not_found", "Empresa não encontrada.")
        except WorkspaceAuthorizationError:
            return _error(403, "forbidden", "O perfil deste token não permite esta ação.")
        except WorkspaceReferenceError as error:
            return _error(422, "validation_error", str(error))
        except ValidationError as error:
            return _error(422, "validation_error", "Dados inválidos.", detail=error.errors(include_url=False, include_context=False))
        except WorkspaceStageConflict:
            return _error(409, "stage_conflict", "A etapa informada não pertence ao funil do Negócio.")
        except WorkspaceNotInitialized:
            return _error(409, "workspace_not_initialized", "O workspace ainda não foi inicializado.")
        except TenantUnavailableError:
            return _error(503, "unavailable", "Serviço temporariamente indisponível.")
        if status == 204:
            return Response(status_code=204)
        return JSONResponse(status_code=status, content=result)

    async def read_body(request: Request) -> dict:
        declared = request.headers.get("content-length")
        if declared is not None and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
            raise ApiError(413, "payload_too_large", "O corpo excede 256 KB.")
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > MAX_BODY_BYTES:
                raise ApiError(413, "payload_too_large", "O corpo excede 256 KB.")
        try:
            payload = json.loads(bytes(body).decode("utf-8")) if body else None
        except (UnicodeDecodeError, ValueError):
            raise ApiError(400, "invalid_json", "Envie um JSON válido em UTF-8.") from None
        if not isinstance(payload, dict):
            raise ApiError(422, "validation_error", "Envie um objeto JSON com os campos do registro.")
        return payload

    operations = CrmOperations(
        workspace_service,
        pipeline_service,
        clock=now_of,
        forbidden_message="O perfil deste token não permite esta ação.",
    )

    def tool_context(context: ApiRequestContext) -> ToolContext:
        return ToolContext(context.principal, context.session, context.user_name)

    # Routes -----------------------------------------------------------------------------

    @app.get("/api/v1/{tenant_slug}/me")
    async def api_me(request: Request, tenant_slug: str = FastAPIPath(min_length=1, max_length=64)) -> Response:
        def operation(context: ApiRequestContext) -> dict:
            principal = context.principal
            return {
                "user": {"id": principal.user_id, "name": context.user_name, "role": principal.role},
                "token": {"id": context.token_id, "access": context.access},
                "permissions": {
                    module: {
                        action: permission_scope(principal, module, action)
                        for action in ("read", "create", "update", "delete")
                    }
                    for module in API_MODULES
                },
            }

        return await call(request, tenant_slug, write=False, operation=operation)

    @app.get("/api/v1/{tenant_slug}/pipelines")
    async def api_pipelines(request: Request, tenant_slug: str = FastAPIPath(min_length=1, max_length=64)) -> Response:
        def operation(context: ApiRequestContext) -> dict:
            return {"items": operations.list_pipelines(tool_context(context))}

        return await call(request, tenant_slug, write=False, operation=operation)

    @app.get("/api/v1/{tenant_slug}/{module}")
    async def api_list(
        request: Request,
        tenant_slug: str = FastAPIPath(min_length=1, max_length=64),
        module: str = FastAPIPath(min_length=1, max_length=32),
        limit: int = Query(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
        offset: int = Query(default=0, ge=0),
    ) -> Response:
        if module not in API_MODULES:
            return _error(404, "not_found", "Recurso não encontrado.")

        def operation(context: ApiRequestContext) -> dict:
            return operations.list_records(tool_context(context), module, limit=limit, offset=offset)

        return await call(request, tenant_slug, write=False, operation=operation)

    @app.get("/api/v1/{tenant_slug}/{module}/{record_id}")
    async def api_get(
        request: Request,
        tenant_slug: str = FastAPIPath(min_length=1, max_length=64),
        module: str = FastAPIPath(min_length=1, max_length=32),
        record_id: str = FastAPIPath(min_length=1, max_length=128),
    ) -> Response:
        if module not in API_MODULES:
            return _error(404, "not_found", "Recurso não encontrado.")

        def operation(context: ApiRequestContext) -> dict:
            record = operations.get_record(tool_context(context), module, record_id)
            token_service.charge_reads(context, 1)
            return record

        return await call(request, tenant_slug, write=False, operation=operation)

    @app.post("/api/v1/{tenant_slug}/{module}")
    async def api_create(
        request: Request,
        tenant_slug: str = FastAPIPath(min_length=1, max_length=64),
        module: str = FastAPIPath(min_length=1, max_length=32),
    ) -> Response:
        if module not in API_MODULES:
            return _error(404, "not_found", "Recurso não encontrado.")
        try:
            payload = await read_body(request)
        except ApiError as error:
            return _error(error.status, error.code, error.message)
        def operation(context: ApiRequestContext) -> dict:
            return operations.create_record(tool_context(context), module, payload)

        return await call(request, tenant_slug, write=True, operation=operation, status=201)

    @app.patch("/api/v1/{tenant_slug}/{module}/{record_id}")
    async def api_update(
        request: Request,
        tenant_slug: str = FastAPIPath(min_length=1, max_length=64),
        module: str = FastAPIPath(min_length=1, max_length=32),
        record_id: str = FastAPIPath(min_length=1, max_length=128),
    ) -> Response:
        if module not in API_MODULES:
            return _error(404, "not_found", "Recurso não encontrado.")
        try:
            payload = await read_body(request)
        except ApiError as error:
            return _error(error.status, error.code, error.message)

        def operation(context: ApiRequestContext) -> dict:
            return operations.update_record(tool_context(context), module, record_id, payload)

        return await call(request, tenant_slug, write=True, operation=operation)

    @app.delete("/api/v1/{tenant_slug}/{module}/{record_id}")
    async def api_delete(
        request: Request,
        tenant_slug: str = FastAPIPath(min_length=1, max_length=64),
        module: str = FastAPIPath(min_length=1, max_length=32),
        record_id: str = FastAPIPath(min_length=1, max_length=128),
    ) -> Response:
        if module not in API_MODULES:
            return _error(404, "not_found", "Recurso não encontrado.")

        def operation(context: ApiRequestContext) -> None:
            operations.delete_record(tool_context(context), module, record_id)

        return await call(request, tenant_slug, write=True, operation=operation, status=204)
