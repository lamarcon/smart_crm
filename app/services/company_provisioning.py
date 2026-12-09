"""Automatic creation of a company: its own database, schema and first administrator.

One call creates (or resumes) every step, so a failure in the middle is fixed
by running the same command again:

1. the company role and database, created by the restricted
   ``smartcrm_provisioner`` role (CREATEDB/CREATEROLE, never superuser);
2. the encrypted connection secret and the control-plane registration;
3. the tenant migrations up to the packaged head and the tenant identity;
4. the activation and the welcome e-mail of the pending administrator.

Passwords of the company roles are random, never shown, and live only in the
secret store. Re-running rotates the role password before saving the secret,
so the stored secret always matches the role.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from secrets import token_urlsafe
from typing import Callable, Protocol
from uuid import UUID, uuid4

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

from app.control_database import ControlDatabase, ControlRepository
from app.models import TenantIdentity, Workspace
from app.schemas import normalize_tenant_identifier
from app.security.database_urls import validate_tenant_database_url
from app.security.secrets import SecretProvider
from app.services.account_access import AccountAlreadyActiveError, InvitationResult


PROVISIONER_SECRET_REF = "smartcrm-provisioner"
TENANT_GROUP_ROLE = "smartcrm_tenants"
DATABASE_PREFIX = "sc_"
SCHEMA_CONTRACT = "tenant-v1"
WORKSPACE_ID = "default"
MAX_DISPLAY_NAME_LENGTH = 120

_DATABASE_NAME = re.compile(r"sc_[a-z0-9_]{1,60}\Z")
_ROLE_PASSWORD = re.compile(r"[A-Za-z0-9_-]{32,128}\Z")
_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+\Z")


class CompanyProvisioningError(RuntimeError):
    """Stable, redacted failure of one provisioning step."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class CompanyProvisioningResult:
    tenant_id: UUID
    slug: str
    database: str
    admin_user_id: str
    delivery_status: str
    delivery_failure_code: str | None = None


class DatabaseProvisioner(Protocol):
    def ensure_database(self, database: str, password: str) -> None: ...


class FirstAdministratorInviter(Protocol):
    def invite_first_administrator(
        self, tenant_id: UUID, *, name: str, email: str, locale: str = "pt-BR"
    ) -> InvitationResult: ...


def database_name_for(slug: str) -> str:
    """``acme-sul`` -> ``sc_acme_sul``: the company's database and role name."""

    name = DATABASE_PREFIX + slug.replace("-", "_")
    if not _DATABASE_NAME.fullmatch(name):
        raise CompanyProvisioningError("invalid_company_identifier")
    return name


def _quoted(identifier: str) -> str:
    if not _DATABASE_NAME.fullmatch(identifier):
        raise CompanyProvisioningError("invalid_company_identifier")
    return f'"{identifier}"'


class PostgresDatabaseProvisioner:
    """Create the company role and database with the provisioner credential."""

    def __init__(self, provisioner_url: str) -> None:
        self._url = provisioner_url

    def verify(self) -> None:
        """Refuse a superuser or a role that cannot create databases and roles."""

        engine = create_engine(self._url, connect_args={"connect_timeout": 5})
        try:
            with engine.connect() as connection:
                facts = connection.execute(
                    text(
                        "SELECT rolsuper, rolcreatedb, rolcreaterole, "
                        "EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :group) "
                        "AND pg_has_role(current_user, :group, 'MEMBER WITH ADMIN OPTION') "
                        "FROM pg_roles WHERE rolname = current_user"
                    ),
                    {"group": TENANT_GROUP_ROLE},
                ).first()
        except Exception:
            raise CompanyProvisioningError("provisioner_connection_failed") from None
        finally:
            engine.dispose()
        if facts is None or facts[0]:
            raise CompanyProvisioningError("provisioner_must_not_be_superuser")
        if not facts[1] or not facts[2]:
            raise CompanyProvisioningError("provisioner_missing_privileges")
        if not facts[3]:
            # Missing, or granted without ADMIN OPTION (needed to add members).
            raise CompanyProvisioningError("tenant_group_role_missing")

    def ensure_database(self, database: str, password: str) -> None:
        name = _quoted(database)
        if not _ROLE_PASSWORD.fullmatch(password):
            raise CompanyProvisioningError("invalid_generated_password")
        engine = create_engine(
            self._url,
            isolation_level="AUTOCOMMIT",
            connect_args={"connect_timeout": 5},
        )
        try:
            with engine.connect() as connection:
                role = connection.execute(
                    text(
                        "SELECT r.rolsuper, r.rolcanlogin, "
                        "pg_has_role(r.oid, (SELECT oid FROM pg_roles WHERE rolname = :group), 'MEMBER') "
                        "FROM pg_roles r WHERE r.rolname = :name"
                    ),
                    {"name": database, "group": TENANT_GROUP_ROLE},
                ).first()
                if role is None:
                    # Only letters, digits, "_" and "-": safe inside the literal.
                    connection.exec_driver_sql(
                        f"CREATE ROLE {name} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
                        f"PASSWORD '{password}' IN ROLE {TENANT_GROUP_ROLE}"
                    )
                elif role[0] or not role[1] or not role[2]:
                    # A role with this name that provisioning did not create.
                    raise CompanyProvisioningError("database_role_conflict")
                else:
                    connection.exec_driver_sql(f"ALTER ROLE {name} PASSWORD '{password}'")
                # CREATE DATABASE ... OWNER requires membership in the owner role.
                connection.exec_driver_sql(f"GRANT {name} TO CURRENT_USER")
                owner = connection.scalar(
                    text(
                        "SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = :name"
                    ),
                    {"name": database},
                )
                if owner is None:
                    connection.exec_driver_sql(
                        f"CREATE DATABASE {name} OWNER {name} "
                        "ENCODING 'UTF8' TEMPLATE template0"
                    )
                elif owner != database:
                    raise CompanyProvisioningError("database_owner_conflict")
                connection.exec_driver_sql(f"REVOKE ALL ON DATABASE {name} FROM PUBLIC")
                connection.exec_driver_sql(f"GRANT CONNECT, TEMPORARY ON DATABASE {name} TO {name}")
        finally:
            engine.dispose()


def _upgrade_to_head(database_url: str, migrations_dir: Path, head: str) -> None:
    engine = create_engine(database_url, connect_args={"connect_timeout": 5})
    try:
        with engine.connect() as connection:
            config = Config()
            config.set_main_option("script_location", str(migrations_dir))
            config.attributes["connection"] = connection
            command.upgrade(config, head)
            connection.commit()
    finally:
        engine.dispose()


class CompanyProvisioningService:
    def __init__(
        self,
        control_database: ControlDatabase,
        secret_provider: SecretProvider,
        inviter: FirstAdministratorInviter,
        *,
        database_provisioner: DatabaseProvisioner | None = None,
        tenant_host: str = "127.0.0.1",
        tenant_port: int = 5432,
        allow_insecure_loopback: bool = False,
        migrations_dir: Path | None = None,
        migrator: Callable[[str, str], None] | None = None,
        password_factory: Callable[[], str] | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._control_database = control_database
        self._secret_provider = secret_provider
        self._inviter = inviter
        self._database_provisioner = database_provisioner
        self._tenant_host = tenant_host
        self._tenant_port = int(tenant_port)
        self._allow_insecure_loopback = allow_insecure_loopback
        self._migrations_dir = migrations_dir or Path(__file__).resolve().parents[2] / "migrations"
        self._migrator = migrator or (
            lambda url, head: _upgrade_to_head(url, self._migrations_dir, head)
        )
        self._password_factory = password_factory or (lambda: token_urlsafe(32))
        self._now = now or (lambda: datetime.now(timezone.utc))

    # Inputs ---------------------------------------------------------------

    @staticmethod
    def _validated(
        slug: str, display_name: str, admin_email: str, admin_name: str
    ) -> tuple[str, str, str, str]:
        try:
            normalized_slug = normalize_tenant_identifier(slug)
        except ValueError:
            raise CompanyProvisioningError("invalid_company_identifier") from None
        name = " ".join(display_name.split())
        if not name or len(name) > MAX_DISPLAY_NAME_LENGTH:
            raise CompanyProvisioningError("invalid_company_name")
        email = admin_email.strip().lower()
        if not _EMAIL.fullmatch(email):
            raise CompanyProvisioningError("invalid_admin_email")
        person = " ".join(admin_name.split())
        if not person:
            raise CompanyProvisioningError("invalid_admin_name")
        return normalized_slug, name, email, person

    def packaged_head(self) -> str:
        config = Config()
        config.set_main_option("script_location", str(self._migrations_dir))
        head = ScriptDirectory.from_config(config).get_current_head()
        if not head:
            raise CompanyProvisioningError("packaged_head_invalid")
        return head

    def _tenant_url(self, database: str, password: str) -> str:
        url = (
            f"postgresql+psycopg://{database}:{password}@{self._tenant_host}:"
            f"{self._tenant_port}/{database}?connect_timeout=5"
        )
        try:
            return validate_tenant_database_url(
                url, allow_insecure_loopback=self._allow_insecure_loopback
            )
        except ValueError:
            raise CompanyProvisioningError("tenant_database_url_rejected") from None

    # Steps ----------------------------------------------------------------

    def _existing(self, slug: str):  # noqa: ANN202
        with self._control_database.session_scope() as session:
            tenant = ControlRepository(session).find_tenant_by_slug(slug)
            if tenant is not None:
                session.expunge(tenant)
            return tenant

    def _register(
        self, tenant, slug: str, display_name: str, secret_ref: str, head: str  # noqa: ANN001
    ) -> UUID:
        with self._control_database.session_scope() as session:
            repository = ControlRepository(session)
            if tenant is None:
                created = repository.create_tenant(
                    tenant_id=uuid4(),
                    slug=slug,
                    display_name=display_name,
                    secret_ref=secret_ref,
                    expected_tenant_revision=head,
                )
                repository.transition_tenant(
                    created.id, "provisioning", checkpoint="registered", error_code=None
                )
                return created.id
            current = repository.get_tenant(tenant.id, for_update=True)
            if current.status == "failed":
                repository.transition_tenant(current.id, "provisioning")
            current.expected_tenant_revision = head
            repository.transition_tenant(
                current.id, "provisioning", checkpoint="registered", error_code=None
            )
            return current.id

    def _checkpoint(self, tenant_id: UUID, checkpoint: str, error_code: str | None = None) -> None:
        with self._control_database.session_scope() as session:
            repository = ControlRepository(session)
            current = repository.get_tenant(tenant_id, for_update=True)
            if current is None or current.status == "active":
                return
            if current.status == "failed":
                repository.transition_tenant(tenant_id, "provisioning")
            repository.transition_tenant(
                tenant_id, "provisioning", checkpoint=checkpoint, error_code=error_code
            )

    @staticmethod
    def _write_identity(database_url: str, tenant_id: UUID) -> None:
        engine = create_engine(database_url, connect_args={"connect_timeout": 5})
        try:
            with Session(engine) as session, session.begin():
                session.execute(
                    text("SELECT set_config('smartcrm.workspace_id', :workspace, true)"),
                    {"workspace": WORKSPACE_ID},
                )
                if session.scalar(select(Workspace.id).where(Workspace.id == WORKSPACE_ID)) is None:
                    raise CompanyProvisioningError("tenant_workspace_missing")
                identity = session.get(TenantIdentity, "identity")
                if identity is None:
                    session.add(
                        TenantIdentity(
                            singleton_key="identity",
                            control_tenant_id=tenant_id,
                            workspace_id=WORKSPACE_ID,
                            schema_contract=SCHEMA_CONTRACT,
                        )
                    )
                elif (
                    identity.control_tenant_id != tenant_id
                    or identity.workspace_id != WORKSPACE_ID
                    or identity.schema_contract != SCHEMA_CONTRACT
                ):
                    raise CompanyProvisioningError("tenant_identity_conflict")
        finally:
            engine.dispose()

    def _activate(self, tenant_id: UUID) -> None:
        with self._control_database.session_scope() as session:
            repository = ControlRepository(session)
            repository.transition_tenant(
                tenant_id,
                "active",
                activated_at=self._now(),
                checkpoint="active",
                error_code=None,
            )

    # Public ---------------------------------------------------------------

    def create_company(
        self,
        *,
        slug: str,
        display_name: str,
        admin_email: str,
        admin_name: str,
        locale: str = "pt-BR",
    ) -> CompanyProvisioningResult:
        slug, display_name, admin_email, admin_name = self._validated(
            slug, display_name, admin_email, admin_name
        )
        database = database_name_for(slug)
        secret_ref = f"db-{slug}"
        tenant = self._existing(slug)
        if tenant is not None and (
            tenant.display_name != display_name or tenant.secret_ref != secret_ref
        ):
            raise CompanyProvisioningError("company_already_exists")
        if tenant is not None and tenant.status not in {"provisioning", "failed", "active"}:
            raise CompanyProvisioningError("company_not_provisionable")

        if tenant is None or tenant.status != "active":
            if self._database_provisioner is None:
                raise CompanyProvisioningError("provisioner_not_configured")
            head = self.packaged_head()
            password = self._password_factory()
            tenant_url = self._tenant_url(database, password)
            try:
                self._database_provisioner.ensure_database(database, password)
            except CompanyProvisioningError:
                raise
            except Exception:
                raise CompanyProvisioningError("database_creation_failed") from None
            try:
                self._secret_provider.put_database_secret(secret_ref, tenant_url)
            except Exception:
                raise CompanyProvisioningError("secret_store_failed") from None
            tenant_id = self._register(tenant, slug, display_name, secret_ref, head)
            step = "migration"
            try:
                self._migrator(tenant_url, head)
                self._checkpoint(tenant_id, "migrated")
                step = "identity"
                self._write_identity(tenant_url, tenant_id)
                self._checkpoint(tenant_id, "identity_written")
            except CompanyProvisioningError as error:
                self._checkpoint(tenant_id, step, error.code)
                raise
            except Exception:
                code = f"{step}_failed"
                self._checkpoint(tenant_id, step, code)
                raise CompanyProvisioningError(code) from None
            self._activate(tenant_id)
        else:
            tenant_id = tenant.id

        try:
            invitation = self._inviter.invite_first_administrator(
                tenant_id, name=admin_name, email=admin_email, locale=locale
            )
        except AccountAlreadyActiveError:
            raise CompanyProvisioningError("company_already_in_use") from None
        except Exception:
            raise CompanyProvisioningError("admin_invitation_failed") from None
        return CompanyProvisioningResult(
            tenant_id=tenant_id,
            slug=slug,
            database=database,
            admin_user_id=invitation.user_id,
            delivery_status=invitation.delivery_status,
            delivery_failure_code=invitation.delivery_failure_code,
        )
