"""Central FastAPI runtime for isolated tenant databases."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from fastapi import FastAPI
from sqlalchemy import text

from app.ai_config import ai_client_from_environment, ai_settings_from_environment
from app.services.assistant import AssistantSettings
from app.auth import AuthSettings
from app.control_database import ControlDatabase
from app.mail import (
    MailSender,
    SmtpMailSender,
    UnconfiguredMailSender,
    smtp_settings_from_environment,
)
from app.main import STATIC_DIR, create_app as create_http_app
from app.security.database_urls import insecure_tenant_loopback_enabled
from app.security.secrets import (
    DpapiFileSecretProvider,
    SecretProvider,
    read_dpapi_secret_file,
)
from app.services.account_access import AccountAccessService
from app.services.api_tokens import ApiTokenService
from app.services.lead_intake import LeadIntakeService
from app.services.auth import AuthService, SecurityAuditService
from app.tenant_database import (
    ControlTenantProfileLoader,
    TenantDatabaseRouter,
    TenantDatabaseRouterSettings,
)


CONTROL_SCHEMA_REVISION = "d5f0a8c3e7b2"


class RuntimeBootstrapError(RuntimeError):
    """Generic startup failure that deliberately carries no connection detail."""


@dataclass(repr=False)
class CentralRuntime:
    control_database: ControlDatabase
    tenant_router: TenantDatabaseRouter
    auth_service: AuthService
    account_access_service: AccountAccessService | None = None
    lead_intake_service: LeadIntakeService | None = None
    api_token_service: ApiTokenService | None = None
    assistant_client: object | None = None
    assistant_settings: AssistantSettings | None = None

    def control_is_ready(self) -> bool:
        try:
            return _control_revision(self.control_database) == CONTROL_SCHEMA_REVISION
        except Exception:
            return False

    def dispose(self) -> None:
        self.tenant_router.dispose()
        self.control_database.dispose()

    def __repr__(self) -> str:
        return "CentralRuntime(control=configured, tenant_router=lazy)"


def _control_revision(control_database: ControlDatabase) -> str | None:
    with control_database.session_scope() as session:
        value = session.scalar(text("SELECT version_num FROM alembic_control_version"))
    return str(value) if value is not None else None


def _default_secret_provider() -> SecretProvider:
    root = os.getenv("SMART_CRM_TENANT_SECRET_STORE")
    if not root:
        raise RuntimeBootstrapError("central runtime unavailable")
    return DpapiFileSecretProvider(Path(root))


DEFAULT_EXPECTED_ORIGIN = "https://sc2030.brbots.com"


def _expected_origin() -> str:
    return os.getenv("SMART_CRM_EXPECTED_ORIGIN", DEFAULT_EXPECTED_ORIGIN)


def _default_mail_sender() -> MailSender:
    """SMTP from the environment; the password only ever comes from DPAPI."""

    settings = smtp_settings_from_environment(os.environ, read_password=read_dpapi_secret_file)
    return UnconfiguredMailSender() if settings is None else SmtpMailSender(settings)


def _tenant_router_settings() -> TenantDatabaseRouterSettings:
    defaults = TenantDatabaseRouterSettings()

    def integer(name: str, default: int) -> int:
        raw = os.getenv(name)
        return default if raw is None else int(raw)

    def number(name: str, default: float) -> float:
        raw = os.getenv(name)
        return default if raw is None else float(raw)

    return TenantDatabaseRouterSettings(
        max_cached_engines=integer(
            "SMART_CRM_TENANT_MAX_CACHED_ENGINES", defaults.max_cached_engines
        ),
        pool_size=integer("SMART_CRM_TENANT_POOL_SIZE", defaults.pool_size),
        max_overflow=integer(
            "SMART_CRM_TENANT_MAX_OVERFLOW", defaults.max_overflow
        ),
        pool_timeout=number(
            "SMART_CRM_TENANT_POOL_TIMEOUT_SECONDS", defaults.pool_timeout
        ),
        connect_timeout=integer(
            "SMART_CRM_TENANT_CONNECT_TIMEOUT_SECONDS", defaults.connect_timeout
        ),
        allow_insecure_loopback=insecure_tenant_loopback_enabled(),
    )


def bootstrap_runtime(
    *,
    control_database: ControlDatabase | None = None,
    control_database_factory: Callable[[], ControlDatabase] = ControlDatabase,
    secret_provider: SecretProvider | None = None,
    mail_sender: MailSender | None = None,
    ai_secret_reader: Callable[[str], str] | None = None,
) -> CentralRuntime:
    """Validate the control lineage and compose lazy tenant routing."""

    active_control = control_database
    try:
        active_control = active_control or control_database_factory()
        if _control_revision(active_control) != CONTROL_SCHEMA_REVISION:
            raise RuntimeBootstrapError("central runtime unavailable")
        provider = secret_provider or _default_secret_provider()
        security_audit = SecurityAuditService(active_control)
        router = TenantDatabaseRouter(
            ControlTenantProfileLoader(active_control),
            provider,
            security_event_recorder=security_audit.record,
            settings=_tenant_router_settings(),
        )
        active_mail_sender = mail_sender or _default_mail_sender()
        assistant_settings = ai_settings_from_environment(os.environ)
        assistant_client = ai_client_from_environment(
            os.environ, read_secret=ai_secret_reader or read_dpapi_secret_file
        )
        return CentralRuntime(
            control_database=active_control,
            tenant_router=router,
            auth_service=AuthService(
                active_control,
                router,
                security_audit=security_audit,
            ),
            account_access_service=AccountAccessService(
                active_control,
                router,
                active_mail_sender,
                public_origin=_expected_origin(),
                security_audit=security_audit,
            ),
            lead_intake_service=LeadIntakeService(
                active_control,
                router,
                security_audit=security_audit,
            ),
            api_token_service=ApiTokenService(
                active_control,
                router,
                security_audit=security_audit,
            ),
            assistant_client=assistant_client,
            assistant_settings=assistant_settings,
        )
    except Exception:
        if active_control is not None:
            try:
                active_control.dispose()
            except Exception:
                pass
        raise RuntimeBootstrapError("central runtime unavailable") from None


def create_app(
    settings=None,  # noqa: ANN001 - Uvicorn factory compatibility
    *,
    runtime: CentralRuntime | None = None,
    static_dir: Path = STATIC_DIR,
) -> FastAPI:
    """Build the production app only after the control plane is compatible."""

    del settings
    active_runtime = runtime or bootstrap_runtime()
    application = create_http_app(
        static_dir=static_dir,
        auth_service=active_runtime.auth_service,
        tenant_router=active_runtime.tenant_router,
        auth_settings=AuthSettings(expected_origin=_expected_origin()),
        health_check=active_runtime.control_is_ready,
        account_access_service=active_runtime.account_access_service,
        lead_intake_service=active_runtime.lead_intake_service,
        api_token_service=active_runtime.api_token_service,
        assistant_client=active_runtime.assistant_client,
        assistant_settings=active_runtime.assistant_settings,
    )
    application.state.central_runtime = active_runtime
    application.add_event_handler("shutdown", active_runtime.dispose)
    return application


def create_central_app() -> FastAPI:
    """Return the production central app for Uvicorn's --factory contract."""

    return create_app()
