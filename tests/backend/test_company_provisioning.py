"""Automatic company creation against a real PostgreSQL server."""

from __future__ import annotations

import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.admin_cli import AdminOperationError, AdminService, main
from app.control_database import ControlDatabase, ControlRepository
from app.control_models import ControlBase
from app.mail import InMemoryMailSender, MailDeliveryError, render_welcome_email
from app.models import CrmUser, TenantIdentity
from app.security.secrets import InMemorySecretProvider
from app.services.account_access import AccountAccessService
from app.services.auth import SecurityAuditService
from app.services.company_provisioning import (
    PROVISIONER_SECRET_REF,
    TENANT_GROUP_ROLE,
    CompanyProvisioningError,
    CompanyProvisioningResult,
    CompanyProvisioningService,
    PostgresDatabaseProvisioner,
    database_name_for,
)
from app.tenant_database import (
    ControlTenantProfileLoader,
    TenantDatabaseRouter,
    TenantDatabaseRouterSettings,
)


ROOT = Path(__file__).resolve().parents[2]
TEST_DATABASE_URL = os.getenv(
    "SMART_CRM_TEST_DATABASE_URL",
    "postgresql+psycopg://smartcrm:smartcrm_local_dev@127.0.0.1:5432/smartcrm_test",
)
TENANT_HEAD = "d8f2b6a4c1e7"
NOW = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)


def _server_engine():  # noqa: ANN202
    return create_engine(
        make_url(TEST_DATABASE_URL).set(database="postgres"),
        isolation_level="AUTOCOMMIT",
        poolclass=NullPool,
    )


def _drop_database_and_role(name: str) -> None:
    engine = _server_engine()
    try:
        with engine.connect() as connection:
            connection.execute(
                text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = :name AND pid <> pg_backend_pid()"
                ),
                {"name": name},
            )
            connection.exec_driver_sql(f'DROP DATABASE IF EXISTS "{name}"')
            connection.exec_driver_sql(f'DROP ROLE IF EXISTS "{name}"')
    finally:
        engine.dispose()


@pytest.fixture(scope="module")
def provisioner_url() -> str:
    """A restricted provisioner role, like the one created on the server."""

    role = f"provisioner_{uuid.uuid4().hex[:12]}"
    password = uuid.uuid4().hex
    engine = _server_engine()
    with engine.connect() as connection:
        exists = connection.scalar(
            text("SELECT 1 FROM pg_roles WHERE rolname = :name"), {"name": TENANT_GROUP_ROLE}
        )
        if not exists:
            connection.exec_driver_sql(f"CREATE ROLE {TENANT_GROUP_ROLE} NOLOGIN")
        connection.exec_driver_sql(
            f"CREATE ROLE {role} LOGIN CREATEDB CREATEROLE NOSUPERUSER PASSWORD '{password}'"
        )
        connection.exec_driver_sql(f"GRANT {TENANT_GROUP_ROLE} TO {role} WITH ADMIN OPTION")
    url = (
        make_url(TEST_DATABASE_URL)
        .set(username=role, password=password, database="postgres")
        .render_as_string(hide_password=False)
    )
    try:
        yield url
    finally:
        with engine.connect() as connection:
            connection.exec_driver_sql(f"DROP OWNED BY {role}")
            connection.exec_driver_sql(f"DROP ROLE IF EXISTS {role}")
        engine.dispose()


class Stack:
    def __init__(self, provisioner_url: str, mail) -> None:  # noqa: ANN001
        self.schema = f"provisioning_control_{uuid.uuid4().hex}"
        self.root = create_engine(TEST_DATABASE_URL, poolclass=NullPool)
        with self.root.begin() as connection:
            connection.exec_driver_sql(f'CREATE SCHEMA "{self.schema}"')
        self.control_engine = create_engine(
            TEST_DATABASE_URL,
            connect_args={"options": f"-csearch_path={self.schema}"},
            poolclass=NullPool,
        )
        ControlBase.metadata.create_all(self.control_engine)
        self.control = ControlDatabase(engine=self.control_engine)
        self.secrets = InMemorySecretProvider()
        self.mail = mail
        audit = SecurityAuditService(self.control)
        self.router = TenantDatabaseRouter(
            ControlTenantProfileLoader(self.control),
            self.secrets,
            settings=TenantDatabaseRouterSettings(allow_insecure_loopback=True),
            security_event_recorder=audit.record,
        )
        self.account_access = AccountAccessService(
            self.control,
            self.router,
            mail,
            public_origin="https://crm.example.test",
            security_audit=audit,
        )
        url = make_url(TEST_DATABASE_URL)
        self.provisioner = PostgresDatabaseProvisioner(provisioner_url)
        self.service_kwargs = dict(
            database_provisioner=self.provisioner,
            tenant_host=url.host,
            tenant_port=url.port or 5432,
            allow_insecure_loopback=True,
            now=lambda: NOW,
        )
        self.service = CompanyProvisioningService(
            self.control, self.secrets, self.account_access, **self.service_kwargs
        )
        self.databases: list[str] = []

    def create(self, slug: str, **overrides) -> CompanyProvisioningResult:  # noqa: ANN003
        self.databases.append(database_name_for(slug))
        values = dict(
            slug=slug,
            display_name="ACME Ltda",
            admin_email="Joao@Acme.test",
            admin_name="João Silva",
        )
        values.update(overrides)
        return self.service.create_company(**values)

    def tenant(self, slug: str):  # noqa: ANN201
        with self.control.session_scope() as session:
            tenant = ControlRepository(session).find_tenant_by_slug(slug)
            session.expunge(tenant)
            return tenant

    def close(self) -> None:
        self.router.dispose()
        self.control.dispose()
        for name in set(self.databases):
            _drop_database_and_role(name)
        with self.root.begin() as connection:
            connection.exec_driver_sql(f'DROP SCHEMA "{self.schema}" CASCADE')
        self.root.dispose()


@pytest.fixture
def stack(provisioner_url: str):  # noqa: ANN201
    current = Stack(provisioner_url, InMemoryMailSender())
    try:
        yield current
    finally:
        current.close()


def _slug() -> str:
    return f"acme-{uuid.uuid4().hex[:8]}"


def _token(message) -> str:  # noqa: ANN001
    match = re.search(r"#token=([A-Za-z0-9_-]+)", message.action_link)
    assert match
    return match.group(1)


def _tenant_session(stack: Stack, slug: str) -> Session:
    url = stack.secrets.get_database_secret(f"db-{slug}")
    engine = create_engine(url, poolclass=NullPool)
    session = Session(engine)
    session.execute(text("SELECT set_config('smartcrm.workspace_id', 'default', false)"))
    return session


def test_create_company_builds_an_isolated_database_and_sends_the_welcome_email(
    stack: Stack,
) -> None:
    slug = _slug()
    result = stack.create(slug)

    database = database_name_for(slug)
    assert result.slug == slug and result.database == database
    assert result.delivery_status == "sent"

    tenant = stack.tenant(slug)
    assert tenant.status == "active"
    assert tenant.provisioning_checkpoint == "active"
    assert tenant.expected_tenant_revision == TENANT_HEAD
    assert tenant.secret_ref == f"db-{slug}"

    engine = _server_engine()
    with engine.connect() as connection:
        owner, public_connect = connection.execute(
            text(
                "SELECT pg_get_userbyid(datdba), has_database_privilege('public', oid, 'CONNECT') "
                "FROM pg_database WHERE datname = :name"
            ),
            {"name": database},
        ).one()
        role = connection.execute(
            text(
                "SELECT rolsuper, rolcreatedb, rolcreaterole, "
                "pg_has_role(oid, (SELECT oid FROM pg_roles WHERE rolname = :group), 'MEMBER') "
                "FROM pg_roles WHERE rolname = :name"
            ),
            {"name": database, "group": TENANT_GROUP_ROLE},
        ).one()
    engine.dispose()
    assert owner == database
    assert public_connect is False
    assert tuple(role) == (False, False, False, True)

    # The secret is the company's own role, never the provisioner.
    secret = make_url(stack.secrets.get_database_secret(f"db-{slug}"))
    assert secret.username == database and secret.database == database

    with _tenant_session(stack, slug) as session:
        assert session.scalar(text("SELECT version_num FROM alembic_version")) == TENANT_HEAD
        identity = session.get(TenantIdentity, "identity")
        assert identity.control_tenant_id == tenant.id
        admin = session.scalar(select(CrmUser).where(CrmUser.id == result.admin_user_id))
        assert admin.normalized_email == "joao@acme.test"
        assert admin.role == "Administrador"
        assert admin.status == "Pendente"
        assert admin.password_hash is None and admin.auth_enabled is False

    [message] = stack.mail.messages
    assert message.recipient == "joao@acme.test"
    assert message.subject == "O Smart Control da ACME Ltda está pronto"
    assert message.action_link.startswith(f"https://crm.example.test/{slug}/accept-invite#token=")
    assert "Criar minha senha" in message.html_body

    stack.account_access.accept_invitation(
        slug, _token(message), "senha segura 123", "senha segura 123", "127.0.0.1"
    )
    with _tenant_session(stack, slug) as session:
        admin = session.scalar(select(CrmUser).where(CrmUser.id == result.admin_user_id))
        assert admin.status == "Ativo" and admin.auth_enabled is True


def test_running_again_resends_the_welcome_email_until_the_admin_accepts(stack: Stack) -> None:
    slug = _slug()
    first = stack.create(slug)
    second = stack.create(slug)

    assert second.admin_user_id == first.admin_user_id
    assert len(stack.mail.messages) == 2
    old_token, new_token = (_token(message) for message in stack.mail.messages)
    assert old_token != new_token

    # Only the newest link works.
    stack.account_access.accept_invitation(
        slug, new_token, "senha segura 123", "senha segura 123", "127.0.0.1"
    )
    with pytest.raises(CompanyProvisioningError) as error:
        stack.create(slug)
    assert error.value.code == "company_already_in_use"
    assert len(stack.mail.messages) == 2


def test_a_failed_welcome_email_is_reported_and_fixed_by_running_again(
    provisioner_url: str,
) -> None:
    class FlakyMail(InMemoryMailSender):
        fail = True

        def send(self, message) -> None:  # noqa: ANN001
            if self.fail:
                raise MailDeliveryError("smtp_timeout")
            super().send(message)

    stack = Stack(provisioner_url, FlakyMail())
    try:
        slug = _slug()
        result = stack.create(slug)
        assert result.delivery_status == "failed"
        assert result.delivery_failure_code == "smtp_timeout"
        assert stack.tenant(slug).status == "active"

        stack.mail.fail = False
        again = stack.create(slug)
        assert again.delivery_status == "sent"
        assert again.admin_user_id == result.admin_user_id
        assert len(stack.mail.messages) == 1
    finally:
        stack.close()


def test_a_failure_in_the_middle_is_resumed_by_running_again(stack: Stack) -> None:
    slug = _slug()
    calls: list[str] = []
    real = stack.service._migrator

    def failing_migrator(url: str, head: str) -> None:
        calls.append(head)
        raise RuntimeError("connection lost")

    broken = CompanyProvisioningService(
        stack.control,
        stack.secrets,
        stack.account_access,
        migrator=failing_migrator,
        **stack.service_kwargs,
    )
    stack.databases.append(database_name_for(slug))
    with pytest.raises(CompanyProvisioningError) as error:
        broken.create_company(
            slug=slug,
            display_name="ACME Ltda",
            admin_email="joao@acme.test",
            admin_name="João Silva",
        )
    assert error.value.code == "migration_failed"
    tenant = stack.tenant(slug)
    assert tenant.status == "provisioning"
    assert tenant.provisioning_checkpoint == "migration"
    assert tenant.last_error_code == "migration_failed"
    assert stack.mail.messages == []

    assert stack.service._migrator is real
    result = stack.create(slug)
    assert result.delivery_status == "sent"
    assert stack.tenant(slug).status == "active"
    # The role password was rotated and the stored secret still connects.
    with _tenant_session(stack, slug) as session:
        assert session.scalar(text("SELECT count(*) FROM crm_users")) == 1


def test_another_company_name_for_the_same_identifier_is_refused(stack: Stack) -> None:
    slug = _slug()
    stack.create(slug)
    with pytest.raises(CompanyProvisioningError) as error:
        stack.create(slug, display_name="Outra Empresa")
    assert error.value.code == "company_already_exists"
    assert len(stack.mail.messages) == 1


def test_a_role_that_provisioning_did_not_create_is_never_taken_over(stack: Stack) -> None:
    slug = _slug()
    name = database_name_for(slug)
    stack.databases.append(name)
    engine = _server_engine()
    with engine.connect() as connection:
        connection.exec_driver_sql(f'CREATE ROLE "{name}" LOGIN PASSWORD \'x\'')
    engine.dispose()

    with pytest.raises(CompanyProvisioningError) as error:
        stack.create(slug)
    assert error.value.code == "database_role_conflict"
    with stack.control.session_scope() as session:
        assert ControlRepository(session).find_tenant_by_slug(slug) is None


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"slug": "Não Vale"}, "invalid_company_identifier"),
        ({"display_name": "   "}, "invalid_company_name"),
        ({"admin_email": "sem-arroba"}, "invalid_admin_email"),
        ({"admin_name": ""}, "invalid_admin_name"),
    ],
)
def test_invalid_input_is_refused_before_touching_the_server(
    overrides: dict[str, str], code: str
) -> None:
    class Untouchable:
        def ensure_database(self, *_args) -> None:  # noqa: ANN002
            raise AssertionError("must not create anything")

    service = CompanyProvisioningService(
        object(), InMemorySecretProvider(), object(), database_provisioner=Untouchable()
    )
    values = dict(
        slug="acme", display_name="ACME", admin_email="a@acme.test", admin_name="Ana"
    )
    values.update(overrides)
    with pytest.raises(CompanyProvisioningError) as error:
        service.create_company(**values)
    assert error.value.code == code


def test_database_names_follow_the_company_identifier() -> None:
    assert database_name_for("acme-sul") == "sc_acme_sul"
    with pytest.raises(CompanyProvisioningError):
        database_name_for('x"; DROP ROLE postgres; --')


def test_provisioner_check_refuses_a_superuser_and_accepts_the_restricted_role(
    provisioner_url: str,
) -> None:
    PostgresDatabaseProvisioner(provisioner_url).verify()
    superuser = make_url(TEST_DATABASE_URL).set(database="postgres").render_as_string(
        hide_password=False
    )
    with pytest.raises(CompanyProvisioningError) as error:
        PostgresDatabaseProvisioner(superuser).verify()
    assert error.value.code == "provisioner_must_not_be_superuser"


# Command line -------------------------------------------------------------


class FakeProvisioning:
    def __init__(self, outcome) -> None:  # noqa: ANN001
        self.outcome = outcome
        self.calls: list[dict[str, str]] = []

    def create_company(self, **values):  # noqa: ANN003, ANN201
        self.calls.append(values)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def _result(status: str = "sent", code: str | None = None) -> CompanyProvisioningResult:
    return CompanyProvisioningResult(
        tenant_id=uuid.uuid4(),
        slug="acme",
        database="sc_acme",
        admin_user_id="admin-1",
        delivery_status=status,
        delivery_failure_code=code,
    )


ARGS = [
    "create-company",
    "acme",
    "--display-name",
    "ACME Ltda",
    "--admin-email",
    "joao@acme.test",
    "--admin-name",
    "João Silva",
]


def test_cli_creates_the_company_and_prints_only_safe_facts() -> None:
    lines: list[str] = []
    fake = FakeProvisioning(_result())
    code = main(ARGS, service=object(), provisioning_service=fake, output=lines.append)
    assert code == 0
    assert lines == ["company=acme status=active database=sc_acme welcome_email=sent"]
    assert fake.calls == [
        {
            "slug": "acme",
            "display_name": "ACME Ltda",
            "admin_email": "joao@acme.test",
            "admin_name": "João Silva",
            "locale": "pt-BR",
        }
    ]


def test_cli_reports_a_failed_email_and_a_failed_step_with_their_codes() -> None:
    lines: list[str] = []
    code = main(
        ARGS,
        service=object(),
        provisioning_service=FakeProvisioning(_result("failed", "smtp_timeout")),
        output=lines.append,
    )
    assert code == 3
    assert lines[0].endswith("welcome_email=failed code=smtp_timeout")

    lines.clear()
    code = main(
        ARGS,
        service=object(),
        provisioning_service=FakeProvisioning(CompanyProvisioningError("migration_failed")),
        output=lines.append,
    )
    assert code == 1
    assert lines == ["company=acme status=failed code=migration_failed"]


def test_cli_stores_the_provisioner_secret_only_after_checking_it() -> None:
    secrets = InMemorySecretProvider()
    admin = AdminService(object(), secrets, allow_insecure_loopback=True)
    local = "postgresql+psycopg://smartcrm_provisioner:segredo@127.0.0.1:5432/postgres"
    checked: list[str] = []
    admin.store_provisioner_secret(local, verifier=checked.append)
    assert checked == [local]
    assert secrets.get_database_secret(PROVISIONER_SECRET_REF) == local

    def refuse(_url: str) -> None:
        raise CompanyProvisioningError("provisioner_must_not_be_superuser")

    with pytest.raises(AdminOperationError) as error:
        admin.store_provisioner_secret(local, verifier=refuse)
    assert "provisioner_must_not_be_superuser" in str(error.value)

    remote = "postgresql+psycopg://smartcrm_provisioner:segredo@db.example.test/postgres"
    with pytest.raises(AdminOperationError):
        admin.store_provisioner_secret(remote, verifier=checked.append)

    lines: list[str] = []
    fresh = InMemorySecretProvider()
    cli_admin = AdminService(object(), fresh, allow_insecure_loopback=True)
    cli_admin.store_provisioner_secret = lambda value: fresh.put_database_secret(  # type: ignore[method-assign]
        PROVISIONER_SECRET_REF, value
    )
    assert main(
        ["set-provisioner-secret"],
        service=cli_admin,
        secret_reader=lambda _prompt: local,
        output=lines.append,
    ) == 0
    assert lines == ["provisioner secret: STORED"]
    assert local not in " ".join(lines)


def test_welcome_email_is_translated() -> None:
    message = render_welcome_email(
        "ACME", "ana@acme.test", "https://crm.example.test/acme/accept-invite#token=x", "en",
        recipient_name="Ana Souza",
    )
    assert message.subject == "ACME's Smart Control is ready"
    assert "Create my password" in message.text_body
    assert "Ana" in message.text_body and "Ana Souza" not in message.subject
