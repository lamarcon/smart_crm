from __future__ import annotations

import os
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, func, inspect, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.models import AiConversation, AiMessage, AiPendingAction, CrmUser
from app.repositories.assistant import AssistantRepository, AssistantScopeError


ROOT = Path(__file__).resolve().parents[2]
TEST_DATABASE_URL = os.getenv(
    "SMART_CRM_TEST_DATABASE_URL",
    "postgresql+psycopg://smartcrm:smartcrm_local_dev@127.0.0.1:5432/smartcrm_test",
)
TENANT_HEAD = "d8f2b6a4c1e7"
PREVIOUS_HEAD = "c6e3a9f1d7b4"
WORKSPACE_ID = "default"
OTHER_WORKSPACE_ID = "other-workspace"
NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
AI_TABLES = ("ai_conversations", "ai_messages", "ai_pending_actions")


def _tenant_config(connection) -> Config:  # noqa: ANN001
    config = Config(str(ROOT / "alembic.ini"))
    config.attributes["connection"] = connection
    return config


@pytest.fixture(scope="module")
def assistant_database_url() -> str:
    database_name = f"assistant_repository_{uuid.uuid4().hex}"
    admin_url = make_url(TEST_DATABASE_URL).set(database="postgres")
    tenant_url = make_url(TEST_DATABASE_URL).set(database=database_name)
    admin_engine = create_engine(admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    tenant_engine = None
    try:
        with admin_engine.connect() as connection:
            connection.execute(text(f'CREATE DATABASE "{database_name}"'))
        tenant_engine = create_engine(tenant_url, poolclass=NullPool)
        with tenant_engine.connect() as connection:
            command.upgrade(_tenant_config(connection), TENANT_HEAD)
            connection.execute(
                text("INSERT INTO workspaces (id, version) VALUES (:id, 0) ON CONFLICT DO NOTHING"),
                {"id": OTHER_WORKSPACE_ID},
            )
            connection.commit()
        yield tenant_url.render_as_string(hide_password=False)
    finally:
        if tenant_engine is not None:
            tenant_engine.dispose()
        with admin_engine.connect() as connection:
            connection.execute(
                text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = :database_name AND pid <> pg_backend_pid()"
                ),
                {"database_name": database_name},
            )
            connection.execute(text(f'DROP DATABASE IF EXISTS "{database_name}"'))
        admin_engine.dispose()


def _set_workspace(session: Session, workspace_id: str) -> None:
    session.execute(
        text("SELECT set_config('smartcrm.workspace_id', :workspace_id, true)"),
        {"workspace_id": workspace_id},
    )


def _seed_user(session: Session, user_id: str, workspace_id: str = WORKSPACE_ID) -> None:
    session.add(
        CrmUser(
            id=user_id,
            workspace_id=workspace_id,
            name=user_id,
            email=f"{user_id}@example.test",
            normalized_email=f"{user_id}@example.test",
            auth_enabled=False,
            auth_version=0,
            job_title="",
            role="Vendedor",
            status="Ativo",
            payload={},
        )
    )
    session.flush()


@contextmanager
def repository_scope(database_url: str, *user_ids: str, workspace_id: str = WORKSPACE_ID):
    """One transaction, rolled back at the end, with the given users seeded."""
    engine = create_engine(database_url, poolclass=NullPool)
    session = Session(bind=engine, expire_on_commit=False)
    transaction = session.begin()
    try:
        _set_workspace(session, workspace_id)
        for user_id in user_ids:
            _seed_user(session, user_id, workspace_id)
        yield AssistantRepository(session, workspace_id), session
    finally:
        transaction.rollback()
        session.close()
        engine.dispose()


def _user() -> str:
    return f"ai-user-{uuid.uuid4().hex}"


def _text(value: str) -> list[dict]:
    return [{"type": "text", "text": value}]


def test_repository_requires_a_matching_workspace_context(assistant_database_url: str) -> None:
    engine = create_engine(assistant_database_url, poolclass=NullPool)
    try:
        with Session(bind=engine) as session, session.begin():
            with pytest.raises(AssistantScopeError):
                AssistantRepository(session, WORKSPACE_ID)
            _set_workspace(session, WORKSPACE_ID)
            with pytest.raises(AssistantScopeError):
                AssistantRepository(session, OTHER_WORKSPACE_ID)
    finally:
        engine.dispose()


def test_conversations_are_private_and_listed_newest_first(assistant_database_url: str) -> None:
    owner, other = _user(), _user()
    with repository_scope(assistant_database_url, owner, other) as (repository, _session):
        first = repository.create_conversation(user_id=owner, title="  Primeira  ", now=NOW)
        second = repository.create_conversation(user_id=owner, title="x" * 300, now=NOW + timedelta(minutes=1))
        foreign = repository.create_conversation(user_id=other, title="Alheia", now=NOW)

        assert first.title == "Primeira"
        assert len(second.title) == 200
        assert [item.id for item in repository.list_conversations(owner)] == [second.id, first.id]

        repository.append_message(first.id, role="user", content=_text("oi"), now=NOW + timedelta(minutes=5))
        assert [item.id for item in repository.list_conversations(owner)] == [first.id, second.id]

        assert repository.get_conversation(first.id, owner) is not None
        assert repository.get_conversation(foreign.id, owner) is None
        assert [item.id for item in repository.list_conversations(other)] == [foreign.id]
        assert repository.delete_conversation(foreign.id, owner) is False
        assert repository.get_conversation(foreign.id, other) is not None


def test_messages_get_consecutive_sequences_and_load_in_order(assistant_database_url: str) -> None:
    owner = _user()
    with repository_scope(assistant_database_url, owner) as (repository, session):
        conversation = repository.create_conversation(user_id=owner, now=NOW)
        blocks = [
            {"type": "text", "text": "Vou criar o Lead."},
            {"type": "tool_use", "id": "toolu_1", "name": "create_lead", "input": {"name": "ACME"}},
        ]
        repository.append_message(conversation.id, role="user", content=_text("crie um lead"), now=NOW)
        repository.append_message(
            conversation.id,
            role="assistant",
            content=blocks,
            input_tokens=120,
            output_tokens=40,
            cache_read_tokens=10,
            now=NOW + timedelta(seconds=1),
        )
        repository.append_message(
            conversation.id,
            role="user",
            content=[{"type": "tool_result", "tool_use_id": "toolu_1", "content": "ok"}],
            now=NOW + timedelta(seconds=2),
        )

        messages = repository.load_messages(conversation.id)
        assert [message.sequence for message in messages] == [0, 1, 2]
        assert [message.role for message in messages] == ["user", "assistant", "user"]
        assert messages[1].content == blocks
        assert (messages[1].input_tokens, messages[1].output_tokens, messages[1].cache_read_tokens) == (120, 40, 10)

        with pytest.raises(ValueError):
            repository.append_message(conversation.id, role="system", content=_text("x"))

        savepoint = session.begin_nested()
        with pytest.raises(IntegrityError):
            session.add(
                AiMessage(
                    workspace_id=WORKSPACE_ID,
                    conversation_id=conversation.id,
                    sequence=1,
                    role="user",
                    content=_text("duplicada"),
                )
            )
            session.flush()
        savepoint.rollback()


def _pending(repository: AssistantRepository, conversation_id: str, user_id: str, expires_at: datetime):
    return repository.create_pending_action(
        conversation_id=conversation_id,
        user_id=user_id,
        tool_use_id=f"toolu_{uuid.uuid4().hex[:8]}",
        tool_name="update_deal",
        tool_input={"id": "deal-1", "amount": 10},
        preview={"summary": "Alterar valor do Negocio"},
        expires_at=expires_at,
        now=NOW,
    )


def test_pending_action_resolves_only_once_and_stays_private(assistant_database_url: str) -> None:
    owner, other = _user(), _user()
    with repository_scope(assistant_database_url, owner, other) as (repository, _session):
        conversation = repository.create_conversation(user_id=owner, now=NOW)
        action = _pending(repository, conversation.id, owner, NOW + timedelta(minutes=15))

        assert repository.get_pending_action(action.id, other) is None
        assert repository.get_pending_action(action.id, owner).status == "pending"

        resolved = repository.resolve_pending_action(
            action.id, "confirmed", {"ok": True}, now=NOW + timedelta(minutes=1)
        )
        assert resolved is not None
        assert (resolved.status, resolved.result, resolved.resolved_at) == (
            "confirmed",
            {"ok": True},
            NOW + timedelta(minutes=1),
        )
        assert repository.resolve_pending_action(action.id, "cancelled", now=NOW + timedelta(minutes=2)) is None
        assert repository.resolve_pending_action(action.id, "confirmed", now=NOW + timedelta(minutes=2)) is None
        assert repository.get_pending_action(action.id, owner).status == "confirmed"

        cancelled = _pending(repository, conversation.id, owner, NOW + timedelta(minutes=15))
        assert repository.resolve_pending_action(cancelled.id, "cancelled", now=NOW).status == "cancelled"
        assert repository.resolve_pending_action(str(uuid.uuid4()), "confirmed", now=NOW) is None
        with pytest.raises(ValueError):
            repository.resolve_pending_action(action.id, "pending")


def test_expired_pending_actions_cannot_be_confirmed(assistant_database_url: str) -> None:
    owner = _user()
    with repository_scope(assistant_database_url, owner) as (repository, _session):
        conversation = repository.create_conversation(user_id=owner, now=NOW)
        stale = _pending(repository, conversation.id, owner, NOW + timedelta(minutes=15))
        fresh = _pending(repository, conversation.id, owner, NOW + timedelta(minutes=30))
        late = _pending(repository, conversation.id, owner, NOW + timedelta(minutes=15))

        assert repository.resolve_pending_action(late.id, "confirmed", now=NOW + timedelta(minutes=16)) is None
        assert repository.get_pending_action(late.id, owner).status == "expired"

        assert repository.expire_pending_actions(NOW + timedelta(minutes=20)) == 1
        assert repository.get_pending_action(stale.id, owner).status == "expired"
        assert repository.get_pending_action(stale.id, owner).resolved_at == NOW + timedelta(minutes=20)
        assert repository.get_pending_action(fresh.id, owner).status == "pending"
        assert repository.expire_pending_actions(NOW + timedelta(minutes=20)) == 0
        assert repository.resolve_pending_action(stale.id, "confirmed", now=NOW) is None


def test_retention_delete_cascades_to_messages_and_actions(assistant_database_url: str) -> None:
    owner = _user()
    with repository_scope(assistant_database_url, owner) as (repository, session):
        old = repository.create_conversation(user_id=owner, now=NOW - timedelta(days=100))
        repository.append_message(old.id, role="user", content=_text("antiga"), now=NOW - timedelta(days=95))
        _pending(repository, old.id, owner, NOW - timedelta(days=95))
        recent = repository.create_conversation(user_id=owner, now=NOW - timedelta(days=100))
        repository.append_message(recent.id, role="user", content=_text("nova"), now=NOW - timedelta(days=1))

        old_id, recent_id = old.id, recent.id

        assert repository.delete_conversations_older_than(NOW - timedelta(days=90)) == 1

        assert repository.get_conversation(old_id, owner) is None
        assert repository.get_conversation(recent_id, owner) is not None
        assert session.scalar(
            select(func.count()).select_from(AiMessage).where(AiMessage.conversation_id == old_id)
        ) == 0
        assert session.scalar(
            select(func.count()).select_from(AiPendingAction).where(AiPendingAction.conversation_id == old_id)
        ) == 0
        assert len(repository.load_messages(recent_id)) == 1


def test_usage_totals_sum_assistant_tokens_per_user_and_period(assistant_database_url: str) -> None:
    first, second = _user(), _user()
    with repository_scope(assistant_database_url, first, second) as (repository, _session):
        baseline = repository.usage_totals(since=NOW)
        one = repository.create_conversation(user_id=first, now=NOW)
        two = repository.create_conversation(user_id=second, now=NOW)
        repository.append_message(one.id, role="user", content=_text("a"), input_tokens=999, now=NOW)
        repository.append_message(
            one.id, role="assistant", content=_text("b"), input_tokens=100, output_tokens=20,
            cache_read_tokens=5, now=NOW + timedelta(minutes=1),
        )
        repository.append_message(
            two.id, role="assistant", content=_text("c"), input_tokens=50, output_tokens=10, now=NOW + timedelta(days=2)
        )

        mine = repository.usage_totals(user_id=first, since=NOW)
        assert (mine.input_tokens, mine.output_tokens, mine.cache_read_tokens, mine.messages) == (100, 20, 5, 1)
        everyone = repository.usage_totals(since=NOW)
        assert everyone.input_tokens - baseline.input_tokens == 150
        assert everyone.messages - baseline.messages == 2
        later = repository.usage_totals(user_id=second, since=NOW + timedelta(days=1))
        assert (later.input_tokens, later.output_tokens, later.messages) == (50, 10, 1)
        assert repository.usage_totals(user_id=second, since=NOW + timedelta(days=3)).messages == 0


def test_rls_keeps_each_workspace_apart(assistant_database_url: str) -> None:
    owner, outsider = _user(), _user()
    engine = create_engine(assistant_database_url, poolclass=NullPool)
    role = f"smartcrm_runtime_{uuid.uuid4().hex}"
    try:
        with engine.begin() as connection:
            connection.execute(text(f'CREATE ROLE "{role}" NOLOGIN'))
            connection.execute(text(f'GRANT USAGE ON SCHEMA public TO "{role}"'))
            connection.execute(
                text(f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO "{role}"')
            )
        with Session(bind=engine) as session:
            transaction = session.begin()
            try:
                _set_workspace(session, WORKSPACE_ID)
                _seed_user(session, owner, WORKSPACE_ID)
                _set_workspace(session, OTHER_WORKSPACE_ID)
                _seed_user(session, outsider, OTHER_WORKSPACE_ID)
                session.execute(text(f'SET LOCAL ROLE "{role}"'))

                _set_workspace(session, WORKSPACE_ID)
                repository = AssistantRepository(session, WORKSPACE_ID)
                conversation = repository.create_conversation(user_id=owner, now=NOW)
                repository.append_message(conversation.id, role="user", content=_text("oi"), now=NOW)
                _pending(repository, conversation.id, owner, NOW + timedelta(minutes=15))

                _set_workspace(session, OTHER_WORKSPACE_ID)
                session.expire_all()
                for model in (AiConversation, AiMessage, AiPendingAction):
                    assert session.scalar(select(func.count()).select_from(model)) == 0
                other_repository = AssistantRepository(session, OTHER_WORKSPACE_ID)
                assert other_repository.delete_conversations_older_than(NOW + timedelta(days=365)) == 0

                savepoint = session.begin_nested()
                with pytest.raises(Exception):
                    session.execute(
                        text(
                            "INSERT INTO ai_conversations (id, workspace_id, user_id, title) "
                            "VALUES (:id, :workspace_id, :user_id, '')"
                        ),
                        {"id": str(uuid.uuid4()), "workspace_id": WORKSPACE_ID, "user_id": owner},
                    )
                savepoint.rollback()

                _set_workspace(session, WORKSPACE_ID)
                assert session.scalar(select(func.count()).select_from(AiConversation)) == 1
                assert session.scalar(select(func.count()).select_from(AiMessage)) == 1
                assert session.scalar(select(func.count()).select_from(AiPendingAction)) == 1
            finally:
                transaction.rollback()
    finally:
        with engine.begin() as connection:
            connection.execute(text(f'DROP OWNED BY "{role}"'))
            connection.execute(text(f'DROP ROLE "{role}"'))
        engine.dispose()


@pytest.fixture
def isolated_schema():
    engine = create_engine(TEST_DATABASE_URL)
    schema = f"migration_{uuid.uuid4().hex}"
    with engine.begin() as setup:
        setup.execute(text(f'CREATE SCHEMA "{schema}"'))
    connection = engine.connect()
    connection.execute(text(f'SET search_path TO "{schema}"'))
    try:
        yield connection, schema, _tenant_config(connection)
    finally:
        connection.close()
        with engine.begin() as cleanup:
            cleanup.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        engine.dispose()


def test_migration_creates_forced_rls_and_downgrades_cleanly(isolated_schema) -> None:
    connection, schema, config = isolated_schema
    command.upgrade(config, "head")
    assert connection.scalar(text("SELECT version_num FROM alembic_version")) == TENANT_HEAD

    flags = connection.execute(
        text(
            "SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity, "
            "(SELECT count(*) FROM pg_policies p WHERE p.schemaname = n.nspname "
            "AND p.tablename = c.relname AND p.policyname = 'smartcrm_workspace_scope') "
            "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = :schema AND c.relname = ANY(:tables) ORDER BY c.relname"
        ),
        {"schema": schema, "tables": list(AI_TABLES)},
    ).all()
    assert [tuple(row) for row in flags] == [(table, True, True, 1) for table in AI_TABLES]

    inspector = inspect(connection)
    message_constraints = {item["name"] for item in inspector.get_check_constraints("ai_messages", schema=schema)}
    assert {"ck_ai_messages_valid_role", "ck_ai_messages_sequence_nonnegative"} <= message_constraints
    assert {item["name"] for item in inspector.get_unique_constraints("ai_messages", schema=schema)} == {
        "uq_ai_messages_conversation_id_sequence"
    }
    cascades = {
        (item["referred_table"], item["options"].get("ondelete"))
        for table in ("ai_messages", "ai_pending_actions")
        for item in inspector.get_foreign_keys(table, schema=schema)
    }
    assert ("ai_conversations", "CASCADE") in cascades
    assert {"ix_ai_conversations_workspace_user_updated"} <= {
        item["name"] for item in inspector.get_indexes("ai_conversations", schema=schema)
    }
    connection.commit()

    command.downgrade(config, PREVIOUS_HEAD)
    assert connection.scalar(text("SELECT version_num FROM alembic_version")) == PREVIOUS_HEAD
    assert not set(AI_TABLES) & set(inspect(connection).get_table_names(schema=schema))
    assert connection.scalar(
        text("SELECT count(*) FROM pg_policies WHERE schemaname = :schema AND tablename LIKE 'ai\\_%'"),
        {"schema": schema},
    ) == 0
    connection.commit()

    command.upgrade(config, "head")
    assert set(AI_TABLES) <= set(inspect(connection).get_table_names(schema=schema))
