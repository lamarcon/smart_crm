"""Normalized PostgreSQL model for the Smart CRM workspace."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    CHAR,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    MetaData,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID as PostgreSQLUUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class SoftDeleteMixin:
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Workspace(Base, TimestampMixin):
    __tablename__ = "workspaces"
    __table_args__ = (
        CheckConstraint("version >= 0", name="version_nonnegative"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    initialized_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class DealPipeline(Base, TimestampMixin):
    __tablename__ = "deal_pipelines"
    __table_args__ = (
        CheckConstraint("version >= 1", name="version_positive"),
        UniqueConstraint("workspace_id", "id"),
        ForeignKeyConstraint(
            ["workspace_id", "default_stage_id"],
            ["deal_pipeline_stages.workspace_id", "deal_pipeline_stages.id"],
            name="fk_deal_pipelines_default_stage",
            ondelete="RESTRICT",
            use_alter=True,
            deferrable=True,
            initially="DEFERRED",
        ),
        Index(
            "uq_deal_pipelines_workspace_default",
            "workspace_id",
            unique=True,
            postgresql_where=text("is_default"),
        ),
        CheckConstraint("NOT (is_default AND archived_at IS NOT NULL)", name="default_not_archived"),
        CheckConstraint("NOT (is_default AND menu_tab)", name="default_not_menu_tab"),
    )

    id: Mapped[UUID] = mapped_column(PostgreSQLUUID(as_uuid=True), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(
        ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    default_stage_id: Mapped[UUID | None] = mapped_column(PostgreSQLUUID(as_uuid=True))
    # Order of the pipelines on screen; archived pipelines keep their deals' history.
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Shown as its own tab in the side menu instead of under "Negócios".
    menu_tab: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    menu_icon: Mapped[str | None] = mapped_column(String(8))


class DealPipelineStage(Base, TimestampMixin):
    __tablename__ = "deal_pipeline_stages"
    __table_args__ = (
        CheckConstraint("semantic_type IN ('open', 'won', 'lost')", name="valid_semantic_type"),
        CheckConstraint("color ~ '^#[0-9A-Fa-f]{6}$'", name="valid_color"),
        CheckConstraint("position >= 0", name="position_nonnegative"),
        UniqueConstraint("workspace_id", "id"),
        UniqueConstraint("workspace_id", "pipeline_id", "id"),
        ForeignKeyConstraint(
            ["workspace_id", "pipeline_id"],
            ["deal_pipelines.workspace_id", "deal_pipelines.id"],
            ondelete="RESTRICT",
        ),
        Index(
            "uq_deal_pipeline_stages_active_name",
            "workspace_id",
            "pipeline_id",
            func.lower(text("name")),
            unique=True,
            postgresql_where=text("archived_at IS NULL"),
        ),
        Index(
            "uq_deal_pipeline_stages_active_position",
            "workspace_id",
            "pipeline_id",
            "position",
            unique=True,
            postgresql_where=text("archived_at IS NULL"),
        ),
        Index(
            "uq_deal_pipeline_stages_system_key",
            "workspace_id",
            "system_key",
            unique=True,
            postgresql_where=text("system_key IS NOT NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(PostgreSQLUUID(as_uuid=True), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(64), nullable=False)
    pipeline_id: Mapped[UUID] = mapped_column(PostgreSQLUUID(as_uuid=True), nullable=False)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    semantic_type: Mapped[str] = mapped_column(String(16), nullable=False)
    color: Mapped[str] = mapped_column(String(7), nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    system_key: Mapped[str | None] = mapped_column(String(32))
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class DealPipelineAuditEvent(Base):
    __tablename__ = "deal_pipeline_audit_events"
    __table_args__ = (
        CheckConstraint("pipeline_version >= 1", name="pipeline_version_positive"),
        ForeignKeyConstraint(
            ["workspace_id", "pipeline_id"],
            ["deal_pipelines.workspace_id", "deal_pipelines.id"],
            ondelete="RESTRICT",
        ),
        Index("ix_deal_pipeline_audit_workspace_cursor", "workspace_id", "id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    workspace_id: Mapped[str] = mapped_column(String(64), nullable=False)
    pipeline_id: Mapped[UUID] = mapped_column(PostgreSQLUUID(as_uuid=True), nullable=False)
    actor_user_id: Mapped[str] = mapped_column(
        ForeignKey("crm_users.id", ondelete="RESTRICT"), nullable=False
    )
    pipeline_version: Mapped[int] = mapped_column(Integer, nullable=False)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    actions: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False, default=list)
    before_state: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    after_state: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    transfer_summary: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False, default=list)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class TenantIdentity(Base):
    __tablename__ = "tenant_identity"
    __table_args__ = (
        CheckConstraint("singleton_key = 'identity'", name="singleton_key_identity"),
        UniqueConstraint("control_tenant_id"),
    )

    singleton_key: Mapped[str] = mapped_column(String(16), primary_key=True, default="identity")
    control_tenant_id: Mapped[UUID] = mapped_column(PostgreSQLUUID(as_uuid=True), nullable=False)
    workspace_id: Mapped[str] = mapped_column(
        ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=False
    )
    schema_contract: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class Team(Base, TimestampMixin):
    __tablename__ = "teams"
    __table_args__ = (UniqueConstraint("workspace_id", "name"),)

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(
        ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)


class CrmUser(Base, TimestampMixin, SoftDeleteMixin):
    __tablename__ = "crm_users"
    __table_args__ = (
        UniqueConstraint("workspace_id", "email"),
        UniqueConstraint("workspace_id", "normalized_email"),
        CheckConstraint(
            "status IN ('Ativo', 'Pendente', 'Inativo', 'Cancelado', 'Convidado')",
            name="valid_status",
        ),
        CheckConstraint("auth_version >= 0", name="auth_version_nonnegative"),
        Index("ix_crm_users_workspace_active", "workspace_id", "deleted_at"),
    )

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(
        ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=False
    )
    team_id: Mapped[str | None] = mapped_column(ForeignKey("teams.id", ondelete="RESTRICT"))
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    email: Mapped[str] = mapped_column(String(320), nullable=False)
    normalized_email: Mapped[str | None] = mapped_column(String(320))
    password_hash: Mapped[str | None] = mapped_column(Text)
    auth_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    auth_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    job_title: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    role: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="Ativo")
    invited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # crm_users.locale (migration e9a4c2b7d1f3) is read and written only through
    # app.i18n.read_user_locale/write_user_locale, never mapped: ORM inserts would
    # otherwise send it (as NULL) and fleet provisioning still runs against older
    # tenant revisions that lack the column.
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)


class AccountActionToken(Base, TimestampMixin):
    __tablename__ = "account_action_tokens"
    __table_args__ = (
        CheckConstraint(
            "purpose IN ('invitation', 'password_reset')",
            name="valid_purpose",
        ),
        CheckConstraint(
            "delivery_status IN ('pending', 'sent', 'failed')",
            name="valid_delivery_status",
        ),
        CheckConstraint("char_length(token_digest) = 64", name="digest_length"),
        CheckConstraint(
            "NOT (consumed_at IS NOT NULL AND invalidated_at IS NOT NULL)",
            name="single_terminal_state",
        ),
        UniqueConstraint("token_digest"),
    )

    id: Mapped[UUID] = mapped_column(
        PostgreSQLUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    workspace_id: Mapped[str] = mapped_column(
        ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=False
    )
    user_id: Mapped[str] = mapped_column(
        ForeignKey("crm_users.id", ondelete="RESTRICT"), nullable=False
    )
    purpose: Mapped[str] = mapped_column(String(32), nullable=False)
    token_digest: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    invalidated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    invalidation_reason: Mapped[str | None] = mapped_column(String(64))
    delivery_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending", server_default="pending"
    )
    delivery_attempted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    delivery_failure_code: Mapped[str | None] = mapped_column(String(64))
    created_by_user_id: Mapped[str | None] = mapped_column(
        ForeignKey("crm_users.id", ondelete="SET NULL")
    )


Index(
    "ix_account_action_tokens_user_purpose_created",
    AccountActionToken.workspace_id,
    AccountActionToken.user_id,
    AccountActionToken.purpose,
    AccountActionToken.created_at.desc(),
)


class Lead(Base, TimestampMixin, SoftDeleteMixin):
    __tablename__ = "leads"
    __table_args__ = (
        Index("ix_leads_workspace_active", "workspace_id", "deleted_at"),
        Index("ix_leads_workspace_responsible", "workspace_id", "responsible_id"),
        Index("ix_leads_workspace_stage", "workspace_id", "stage"),
        Index("ix_leads_workspace_bitrix", "workspace_id", "bitrix_id"),
    )

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=False)
    responsible_id: Mapped[str | None] = mapped_column(ForeignKey("crm_users.id", ondelete="RESTRICT"))
    team_id: Mapped[str | None] = mapped_column(ForeignKey("teams.id", ondelete="RESTRICT"))
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    company: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    email: Mapped[str] = mapped_column(String(320), nullable=False, default="")
    phone: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    segment: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    source: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    stage: Mapped[str] = mapped_column(String(128), nullable=False)
    discard_reason: Mapped[str | None] = mapped_column(Text)
    bitrix_id: Mapped[str | None] = mapped_column(String(128))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)


class Company(Base, TimestampMixin, SoftDeleteMixin):
    __tablename__ = "companies"
    __table_args__ = (
        Index("ix_companies_workspace_active", "workspace_id", "deleted_at"),
        Index("ix_companies_workspace_owner", "workspace_id", "owner_id"),
        Index("ix_companies_workspace_bitrix", "workspace_id", "bitrix_id"),
    )

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=False)
    owner_id: Mapped[str | None] = mapped_column(ForeignKey("crm_users.id", ondelete="RESTRICT"))
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    city: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    segment: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    phone: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    bitrix_id: Mapped[str | None] = mapped_column(String(128))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)


class Contact(Base, TimestampMixin, SoftDeleteMixin):
    __tablename__ = "contacts"
    __table_args__ = (
        Index("ix_contacts_workspace_active", "workspace_id", "deleted_at"),
        Index("ix_contacts_workspace_company", "workspace_id", "company_id"),
        Index("ix_contacts_workspace_bitrix", "workspace_id", "bitrix_id"),
    )

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=False)
    company_id: Mapped[str | None] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"))
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    company_text: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    email: Mapped[str] = mapped_column(String(320), nullable=False, default="")
    phone: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    role: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    bitrix_id: Mapped[str | None] = mapped_column(String(128))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)


class Deal(Base, TimestampMixin, SoftDeleteMixin):
    __tablename__ = "deals"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "pipeline_id", "stage_id"],
            [
                "deal_pipeline_stages.workspace_id",
                "deal_pipeline_stages.pipeline_id",
                "deal_pipeline_stages.id",
            ],
            ondelete="RESTRICT",
        ),
        Index("ix_deals_workspace_active", "workspace_id", "deleted_at"),
        Index("ix_deals_workspace_stage", "workspace_id", "stage"),
        Index("ix_deals_workspace_responsible", "workspace_id", "responsible_id"),
        Index("ix_deals_workspace_created", "workspace_id", "created_at"),
        Index("ix_deals_workspace_bitrix", "workspace_id", "bitrix_id"),
        CheckConstraint("currency IN ('BRL', 'USD', 'EUR')", name="valid_currency"),
        CheckConstraint("fx_rate IS NULL OR fx_rate > 0", name="positive_fx_rate"),
    )

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=False)
    company_id: Mapped[str | None] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"))
    contact_id: Mapped[str | None] = mapped_column(ForeignKey("contacts.id", ondelete="RESTRICT"))
    responsible_id: Mapped[str | None] = mapped_column(ForeignKey("crm_users.id", ondelete="RESTRICT"))
    team_id: Mapped[str | None] = mapped_column(ForeignKey("teams.id", ondelete="RESTRICT"))
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    company_text: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    contact_text: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False, default=0)
    currency: Mapped[str] = mapped_column(CHAR(3), nullable=False, default="BRL", server_default="BRL")
    fx_rate: Mapped[Decimal | None] = mapped_column(Numeric(18, 6))
    fx_rate_date: Mapped[date | None] = mapped_column(Date)
    stage: Mapped[str] = mapped_column(String(128), nullable=False)
    pipeline_id: Mapped[UUID] = mapped_column(PostgreSQLUUID(as_uuid=True), nullable=False)
    stage_id: Mapped[UUID] = mapped_column(PostgreSQLUUID(as_uuid=True), nullable=False)
    stage_changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    stage_changed_by_id: Mapped[str | None] = mapped_column(ForeignKey("crm_users.id", ondelete="RESTRICT"))
    won_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    bitrix_id: Mapped[str | None] = mapped_column(String(128))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)


class LeadAssistant(Base):
    __tablename__ = "lead_assistants"
    __table_args__ = (UniqueConstraint("lead_id", "user_id"),)
    workspace_id: Mapped[str] = mapped_column(
        ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=False
    )
    lead_id: Mapped[str] = mapped_column(ForeignKey("leads.id", ondelete="RESTRICT"), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("crm_users.id", ondelete="RESTRICT"), primary_key=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False)


class DealAssistant(Base):
    __tablename__ = "deal_assistants"
    __table_args__ = (UniqueConstraint("deal_id", "user_id"),)
    workspace_id: Mapped[str] = mapped_column(
        ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=False
    )
    deal_id: Mapped[str] = mapped_column(ForeignKey("deals.id", ondelete="RESTRICT"), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("crm_users.id", ondelete="RESTRICT"), primary_key=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False)


class DealStageHistory(Base):
    __tablename__ = "deal_stage_history"
    __table_args__ = (
        UniqueConstraint("deal_id", "position"),
        ForeignKeyConstraint(
            ["workspace_id", "to_stage_id"],
            ["deal_pipeline_stages.workspace_id", "deal_pipeline_stages.id"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "from_stage_id"],
            ["deal_pipeline_stages.workspace_id", "deal_pipeline_stages.id"],
            ondelete="RESTRICT",
        ),
    )
    workspace_id: Mapped[str] = mapped_column(
        ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=False
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    deal_id: Mapped[str] = mapped_column(ForeignKey("deals.id", ondelete="RESTRICT"), nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    from_stage: Mapped[str | None] = mapped_column(String(128))
    to_stage: Mapped[str] = mapped_column(String(128), nullable=False)
    from_stage_id: Mapped[UUID | None] = mapped_column(PostgreSQLUUID(as_uuid=True))
    to_stage_id: Mapped[UUID] = mapped_column(PostgreSQLUUID(as_uuid=True), nullable=False)
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    changed_by_id: Mapped[str | None] = mapped_column(ForeignKey("crm_users.id", ondelete="RESTRICT"))


class CrmActivityEvent(Base):
    __tablename__ = "crm_activity_events"
    __table_args__ = (
        CheckConstraint(
            "(deal_id IS NOT NULL AND company_id IS NULL) OR "
            "(deal_id IS NULL AND company_id IS NOT NULL)",
            name="exactly_one_subject",
        ),
        CheckConstraint(
            "category IN ('movement', 'automation', 'observation', 'change')",
            name="valid_category",
        ),
        CheckConstraint("length(btrim(event_type)) > 0", name="event_type_nonempty"),
        UniqueConstraint("workspace_id", "dedupe_key"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    workspace_id: Mapped[str] = mapped_column(
        ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=False
    )
    deal_id: Mapped[str | None] = mapped_column(ForeignKey("deals.id", ondelete="RESTRICT"))
    company_id: Mapped[str | None] = mapped_column(
        ForeignKey("companies.id", ondelete="RESTRICT")
    )
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    event_type: Mapped[str] = mapped_column(String(128), nullable=False)
    actor_user_id: Mapped[str | None] = mapped_column(
        ForeignKey("crm_users.id", ondelete="SET NULL")
    )
    actor_name: Mapped[str] = mapped_column(String(255), nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    dedupe_key: Mapped[str] = mapped_column(String(255), nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


Index(
    "ix_crm_activity_events_deal_timeline",
    CrmActivityEvent.workspace_id,
    CrmActivityEvent.deal_id,
    CrmActivityEvent.occurred_at.desc(),
    CrmActivityEvent.id.desc(),
    postgresql_where=text("deal_id IS NOT NULL"),
)
Index(
    "ix_crm_activity_events_company_timeline",
    CrmActivityEvent.workspace_id,
    CrmActivityEvent.company_id,
    CrmActivityEvent.occurred_at.desc(),
    CrmActivityEvent.id.desc(),
    postgresql_where=text("company_id IS NOT NULL"),
)


class Product(Base, TimestampMixin, SoftDeleteMixin):
    """Catalog item usable in deal quotes; ``metadata`` is a free key/value list."""

    __tablename__ = "products"
    __table_args__ = (
        CheckConstraint("currency IN ('BRL', 'USD', 'EUR')", name="valid_currency"),
        CheckConstraint("price >= 0", name="nonnegative_price"),
        CheckConstraint("char_length(btrim(name)) > 0", name="name_present"),
        CheckConstraint("jsonb_typeof(metadata) = 'array'", name="metadata_is_list"),
        Index("ix_products_workspace_active", "workspace_id", "deleted_at"),
        Index("ix_products_workspace_sku", "workspace_id", "sku"),
    )

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    sku: Mapped[str] = mapped_column(String(128), nullable=False, default="", server_default="")
    description: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    category: Mapped[str] = mapped_column(String(255), nullable=False, default="", server_default="")
    price: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False, default=0, server_default="0")
    currency: Mapped[str] = mapped_column(CHAR(3), nullable=False, default="BRL", server_default="BRL")
    unit: Mapped[str] = mapped_column(String(32), nullable=False, default="un", server_default="un")
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    # "metadata" is reserved on declarative classes; the column keeps that name.
    product_metadata: Mapped[list[Any]] = mapped_column(
        "metadata", JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb"))


class LeadIntakeKey(Base, TimestampMixin):
    """Secret key (sha256 digest only) that lets an external system create leads."""

    __tablename__ = "lead_intake_keys"
    __table_args__ = (
        CheckConstraint("char_length(key_digest) = 64", name="digest_length"),
        CheckConstraint("char_length(btrim(name)) > 0", name="name_present"),
        UniqueConstraint("key_digest"),
    )

    id: Mapped[UUID] = mapped_column(PostgreSQLUUID(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    key_digest: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    default_channel: Mapped[str] = mapped_column(String(32), nullable=False)
    default_responsible_id: Mapped[str] = mapped_column(ForeignKey("crm_users.id", ondelete="RESTRICT"), nullable=False)
    created_by_user_id: Mapped[str | None] = mapped_column(ForeignKey("crm_users.id", ondelete="SET NULL"))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ApiToken(Base, TimestampMixin):
    """Personal REST API token (sha256 digest only); acts with its user's current profile."""

    __tablename__ = "api_tokens"
    __table_args__ = (
        CheckConstraint("char_length(token_digest) = 64", name="digest_length"),
        CheckConstraint("char_length(btrim(name)) > 0", name="name_present"),
        CheckConstraint("access IN ('read', 'write')", name="valid_access"),
        UniqueConstraint("token_digest"),
        Index("ix_api_tokens_workspace_user", "workspace_id", "user_id"),
    )

    id: Mapped[UUID] = mapped_column(PostgreSQLUUID(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=False)
    user_id: Mapped[str] = mapped_column(ForeignKey("crm_users.id", ondelete="RESTRICT"), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    access: Mapped[str] = mapped_column(String(8), nullable=False)
    token_digest: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    token_hint: Mapped[str] = mapped_column(String(8), nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_by_user_id: Mapped[str | None] = mapped_column(ForeignKey("crm_users.id", ondelete="SET NULL"))


def _new_string_uuid() -> str:
    return str(uuid4())


class AiConversation(Base, TimestampMixin):
    """In-app assistant chat, private to its user (deleted after the retention period)."""

    __tablename__ = "ai_conversations"
    __table_args__ = (
        Index("ix_ai_conversations_workspace_user_updated", "workspace_id", "user_id", "updated_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_string_uuid)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=False)
    user_id: Mapped[str] = mapped_column(ForeignKey("crm_users.id", ondelete="RESTRICT"), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False, default="", server_default=text("''"))


class AiMessage(Base):
    """One assistant chat message; ``content`` holds Anthropic Messages API content blocks."""

    __tablename__ = "ai_messages"
    __table_args__ = (
        CheckConstraint("role IN ('user', 'assistant')", name="valid_role"),
        CheckConstraint("sequence >= 0", name="sequence_nonnegative"),
        CheckConstraint(
            "(input_tokens IS NULL OR input_tokens >= 0) "
            "AND (output_tokens IS NULL OR output_tokens >= 0) "
            "AND (cache_read_tokens IS NULL OR cache_read_tokens >= 0)",
            name="tokens_nonnegative",
        ),
        UniqueConstraint("conversation_id", "sequence"),
        Index("ix_ai_messages_workspace_created", "workspace_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_string_uuid)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=False)
    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("ai_conversations.id", ondelete="CASCADE"), nullable=False
    )
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    content: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    cache_read_tokens: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class AiPendingAction(Base):
    """A write the assistant proposed; it runs only after the user confirms it."""

    __tablename__ = "ai_pending_actions"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'confirmed', 'cancelled', 'expired', 'failed')",
            name="valid_status",
        ),
        CheckConstraint("(status = 'pending') = (resolved_at IS NULL)", name="resolved_when_final"),
        Index("ix_ai_pending_actions_conversation", "conversation_id"),
        Index("ix_ai_pending_actions_workspace_status_expires", "workspace_id", "status", "expires_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_string_uuid)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=False)
    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("ai_conversations.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[str] = mapped_column(ForeignKey("crm_users.id", ondelete="RESTRICT"), nullable=False)
    tool_use_id: Mapped[str] = mapped_column(String(128), nullable=False)
    tool_name: Mapped[str] = mapped_column(String(128), nullable=False)
    tool_input: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    preview: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending", server_default=text("'pending'")
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class Quote(Base, TimestampMixin, SoftDeleteMixin):
    __tablename__ = "quotes"
    __table_args__ = (Index("ix_quotes_deal_active", "deal_id", "deleted_at"),)
    workspace_id: Mapped[str] = mapped_column(
        ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=False
    )
    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    deal_id: Mapped[str] = mapped_column(ForeignKey("deals.id", ondelete="RESTRICT"), nullable=False)
    product_id: Mapped[str | None] = mapped_column(ForeignKey("products.id", ondelete="RESTRICT"))
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    quantity: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False, default=1)
    unit_price: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False, default=0)
    discount: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False, default=0)
    total: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False, default=0)
    valid_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    state: Mapped[str] = mapped_column(String(64), nullable=False, default="Rascunho")
    pdf_name: Mapped[str | None] = mapped_column(String(512))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)


class Notification(Base, TimestampMixin, SoftDeleteMixin):
    __tablename__ = "notifications"
    __table_args__ = (Index("ix_notifications_user_active", "user_id", "deleted_at"),)
    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=False)
    user_id: Mapped[str] = mapped_column(ForeignKey("crm_users.id", ondelete="RESTRICT"), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    detail: Mapped[str] = mapped_column(Text, nullable=False, default="")
    displayed_time: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    is_read: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)


class CustomFieldDefinition(Base, TimestampMixin, SoftDeleteMixin):
    __tablename__ = "custom_field_definitions"
    __table_args__ = (
        UniqueConstraint("workspace_id", "module", "key"),
        UniqueConstraint("workspace_id", "module", "source_name", "source_occurrence"),
        Index("ix_custom_definitions_module_active", "workspace_id", "module", "deleted_at"),
        ForeignKeyConstraint(
            ["workspace_id", "pipeline_id"],
            ["deal_pipelines.workspace_id", "deal_pipelines.id"],
            name="fk_custom_field_definitions_pipeline",
            ondelete="RESTRICT",
        ),
        CheckConstraint("pipeline_id IS NULL OR module = 'deals'", name="pipeline_only_deals"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=False)
    module: Mapped[str] = mapped_column(String(32), nullable=False)
    key: Mapped[str] = mapped_column(String(255), nullable=False)
    label: Mapped[str] = mapped_column(String(255), nullable=False)
    field_type: Mapped[str] = mapped_column(String(64), nullable=False)
    options: Mapped[list[Any]] = mapped_column(JSONB, nullable=False, default=list)
    source: Mapped[str] = mapped_column(String(64), nullable=False, default="custom")
    source_name: Mapped[str | None] = mapped_column(String(255))
    source_occurrence: Mapped[int | None] = mapped_column(Integer)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    user_created: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    redact_in_history: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    # A deal field of one pipeline only shows on that pipeline's deals.
    pipeline_id: Mapped[UUID | None] = mapped_column(PostgreSQLUUID(as_uuid=True))


class CustomFieldValue(Base):
    __tablename__ = "custom_field_values"
    __table_args__ = (
        UniqueConstraint("workspace_id", "module", "record_id", "field_key", "position"),
        Index("ix_custom_values_record", "workspace_id", "module", "record_id"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=False)
    definition_id: Mapped[int] = mapped_column(ForeignKey("custom_field_definitions.id", ondelete="RESTRICT"), nullable=False)
    module: Mapped[str] = mapped_column(String(32), nullable=False)
    record_id: Mapped[str] = mapped_column(String(128), nullable=False)
    field_key: Mapped[str] = mapped_column(String(255), nullable=False)
    value: Mapped[Any] = mapped_column(JSONB, nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class RecordVisibleCustomField(Base):
    __tablename__ = "record_visible_custom_fields"
    __table_args__ = (UniqueConstraint("workspace_id", "module", "record_id", "field_key"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=False)
    module: Mapped[str] = mapped_column(String(32), nullable=False)
    record_id: Mapped[str] = mapped_column(String(128), nullable=False)
    field_key: Mapped[str] = mapped_column(String(255), nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False)


class ExternalSourceField(Base):
    __tablename__ = "external_source_fields"
    __table_args__ = (
        UniqueConstraint("workspace_id", "module", "record_id", "source", "position"),
        Index("ix_external_fields_record", "workspace_id", "module", "record_id"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=False)
    module: Mapped[str] = mapped_column(String(32), nullable=False)
    record_id: Mapped[str] = mapped_column(String(128), nullable=False)
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    occurrence: Mapped[int] = mapped_column(Integer, nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    value: Mapped[Any] = mapped_column(JSONB, nullable=False)


class ModuleFieldSetting(Base):
    __tablename__ = "module_field_settings"
    __table_args__ = (UniqueConstraint("workspace_id", "module"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=False)
    module: Mapped[str] = mapped_column(String(32), nullable=False)
    hidden_standard_fields: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    hidden_custom_field_keys: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)


class SavedFilter(Base, TimestampMixin, SoftDeleteMixin):
    __tablename__ = "saved_filters"
    __table_args__ = (
        UniqueConstraint("workspace_id", "user_id", "scope", "name"),
        Index("ix_saved_filters_user_active", "user_id", "deleted_at"),
    )
    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=False)
    user_id: Mapped[str] = mapped_column(ForeignKey("crm_users.id", ondelete="RESTRICT"), nullable=False)
    scope: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    filter: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)


class UserModulePreference(Base):
    __tablename__ = "user_module_preferences"
    __table_args__ = (
        UniqueConstraint("workspace_id", "user_id", "module"),
        CheckConstraint("view_mode IN ('list', 'kanban')", name="valid_view_mode"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=False)
    user_id: Mapped[str] = mapped_column(ForeignKey("crm_users.id", ondelete="RESTRICT"), nullable=False)
    module: Mapped[str] = mapped_column(String(32), nullable=False)
    view_mode: Mapped[str] = mapped_column(String(16), nullable=False)


class UserDashboardPreference(Base):
    __tablename__ = "user_dashboard_preferences"
    __table_args__ = (
        UniqueConstraint("workspace_id", "user_id"),
        CheckConstraint("scope IN ('all', 'leads', 'deals')", name="valid_scope"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=False)
    user_id: Mapped[str] = mapped_column(ForeignKey("crm_users.id", ondelete="RESTRICT"), nullable=False)
    scope: Mapped[str] = mapped_column(String(16), nullable=False)
