"""CRM operations shared by the REST API v1, the in-app assistant and the MCP endpoint.

Every operation runs as one user (``ToolContext.principal``) inside an open tenant
session. Reads go through ``WorkspaceService.load`` (only what that user may see)
and writes through ``WorkspaceService.save`` (record permissions, references,
stage rules, history, timeline and automations), exactly like the screens.

The assistant tools at the bottom wrap these operations. Read tools run at once;
write tools first build a *preview* (validated, nothing saved) and only run after
the user confirms it.
"""

from __future__ import annotations

import unicodedata
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Company, Contact, Deal, Lead, Product
from app.policies import SCOPE_NONE, PrincipalScope, permission_scope
from app.schemas import (
    ActivityQuery,
    CompanyActivityQuery,
    ObservationCreateRequest,
    WorkspaceState,
)
from app.services.workspace import WorkspaceNotInitialized

MODULES: dict[str, tuple[str, type]] = {
    "leads": ("L", Lead),
    "contacts": ("C", Contact),
    "companies": ("E", Company),
    "deals": ("N", Deal),
    "products": ("P", Product),
}
MODULE_LABELS = {
    "leads": "Lead",
    "contacts": "Contato",
    "companies": "Empresa",
    "deals": "Negócio",
    "products": "Produto",
}
PROTECTED_FIELDS = frozenset({"id", "createdAt", "restricted"})
# Fields the assistant never writes directly: server-kept stage metadata,
# timestamps and nested structures with their own editors.
ASSISTANT_PROTECTED_FIELDS = PROTECTED_FIELDS | frozenset(
    {"updatedAt", "stageChangedAt", "stageChangedById", "stageHistory", "quotes", "team"}
)
LEAD_OPEN_STAGE = "Em contato"
LEAD_STAGES = ("Em contato", "Lead descartado", "Lead convertido")
ASSISTANT_ORIGIN = "assistant"
SEARCH_LIMIT = 50


class CrmToolError(Exception):
    """A failure with an HTTP-like status, a stable code and a user-facing message."""

    def __init__(self, status: int, code: str, message: str, **details: object) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details


@dataclass
class ToolContext:
    principal: PrincipalScope
    session: Session
    user_name: str = ""
    origin: str | None = None


def stamp(now: datetime) -> str:
    return now.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def next_number(ids: list[str], prefix: str) -> int:
    highest = 0
    for value in ids:
        head, _, number = str(value).partition("-")
        if head == prefix and number.isdigit():
            highest = max(highest, int(number))
    return highest + 1


def normalized(value: object) -> str:
    text = unicodedata.normalize("NFD", str(value or ""))
    text = "".join(char for char in text if unicodedata.category(char) != "Mn")
    return " ".join(text.split()).lower()


def visible(records: list[dict]) -> list[dict]:
    return [record for record in records if not record.get("restricted")]


FORBIDDEN_MESSAGE = "O seu perfil não permite esta ação."


def require(principal: PrincipalScope, module: str, action: str) -> None:
    if permission_scope(principal, module, action) == SCOPE_NONE:
        raise CrmToolError(403, "forbidden", FORBIDDEN_MESSAGE)


def require_module(module: str) -> None:
    if module not in MODULES:
        raise CrmToolError(404, "not_found", "Recurso não encontrado.")


def _record_name(module: str, record: dict) -> str:
    if module == "deals":
        return str(record.get("title") or record.get("id") or "")
    return str(record.get("name") or record.get("id") or "")


@dataclass
class _Data:
    version: int
    data: dict

    def records(self, module: str) -> list[dict]:
        return self.data.get(module) or []

    def users(self) -> dict[str, dict]:
        return {str(user.get("id")): user for user in self.data.get("users") or []}


class CrmOperations:
    def __init__(
        self,
        workspace_service: Any,
        pipeline_service: Any,
        activity_service: Any | None = None,
        *,
        clock: Callable[[], datetime] | None = None,
        forbidden_message: str = FORBIDDEN_MESSAGE,
    ) -> None:
        self.forbidden_message = forbidden_message
        self.workspace_service = workspace_service
        self.pipeline_service = pipeline_service
        self.activity_service = activity_service
        self.now = clock or (lambda: datetime.now(timezone.utc))

    def _require(self, principal: PrincipalScope, module: str, action: str) -> None:
        if permission_scope(principal, module, action) == SCOPE_NONE:
            raise CrmToolError(403, "forbidden", self.forbidden_message)

    # Workspace access --------------------------------------------------------------

    def load(self, ctx: ToolContext) -> _Data:
        loaded = self.workspace_service.load(ctx.session, ctx.principal)
        if not loaded.initialized or loaded.state is None:
            raise WorkspaceNotInitialized("workspace not initialized")
        return _Data(loaded.version, loaded.state.model_dump(by_alias=True, exclude_none=True))

    def save(self, ctx: ToolContext, loaded: _Data) -> dict:
        state = WorkspaceState.model_validate(loaded.data)
        if ctx.origin:
            result = self.workspace_service.save(
                ctx.session, ctx.principal, loaded.version, state, origin=ctx.origin
            )
        else:
            result = self.workspace_service.save(ctx.session, ctx.principal, loaded.version, state)
        return result.state.model_dump(by_alias=True, exclude_none=True)

    def _ids(self, ctx: ToolContext, module: str) -> list[str]:
        _prefix, model = MODULES[module]
        return list(
            ctx.session.scalars(
                select(model.id).where(model.workspace_id == ctx.principal.workspace_id)
            )
        )

    def _new_id(self, ctx: ToolContext, module: str, taken: list[str] = ()) -> str:
        prefix, _model = MODULES[module]
        return f"{prefix}-{next_number([*self._ids(ctx, module), *taken], prefix)}"

    @staticmethod
    def _fill_team(record: dict, loaded: _Data) -> None:
        responsible = loaded.users().get(str(record.get("responsibleId") or ""))
        if responsible and responsible.get("team"):
            record["team"] = responsible["team"]

    def pipelines(self, ctx: ToolContext) -> list:
        return self.pipeline_service.list(ctx.session, ctx.principal)

    def _pipeline(self, ctx: ToolContext, wanted: object) -> Any:
        """A pipeline by id or name (case/accents ignored); the main one when empty."""
        pipelines = self.pipelines(ctx)
        text = str(wanted or "").strip()
        if not text:
            match = next((item for item in pipelines if item.is_default), None)
        else:
            match = next((item for item in pipelines if str(item.id) == text), None) or next(
                (item for item in pipelines if normalized(item.name) == normalized(text)), None
            )
        if match is None:
            raise CrmToolError(422, "validation_error", "Funil não encontrado.", field="pipelineId")
        return match

    @staticmethod
    def _stage(pipeline: Any, wanted: object) -> Any:
        text = str(wanted or "").strip()
        active = [stage for stage in pipeline.stages if stage.active]
        match = next((stage for stage in active if str(stage.id) == text), None) or next(
            (stage for stage in active if normalized(stage.name) == normalized(text)), None
        )
        if match is None:
            raise CrmToolError(
                422,
                "validation_error",
                f"Etapa não encontrada no funil {pipeline.name}.",
                field="stageId",
            )
        return match

    # REST-shaped operations (used by API v1) -------------------------------------------

    def me(self, ctx: ToolContext) -> dict:
        return {
            "user": {"id": ctx.principal.user_id, "name": ctx.user_name, "role": ctx.principal.role},
            "permissions": {
                module: {
                    action: permission_scope(ctx.principal, module, action)
                    for action in ("read", "create", "update", "delete")
                }
                for module in MODULES
            },
        }

    def list_pipelines(self, ctx: ToolContext) -> list[dict]:
        self._require(ctx.principal, "deals", "read")
        return [item.model_dump(by_alias=True, mode="json") for item in self.pipelines(ctx)]

    def list_records(self, ctx: ToolContext, module: str, *, limit: int, offset: int) -> dict:
        require_module(module)
        self._require(ctx.principal, module, "read")
        records = visible(self.load(ctx).records(module))
        return {"items": records[offset: offset + limit], "total": len(records), "limit": limit, "offset": offset}

    def get_record(self, ctx: ToolContext, module: str, record_id: str) -> dict:
        require_module(module)
        self._require(ctx.principal, module, "read")
        record = next(
            (item for item in visible(self.load(ctx).records(module)) if item.get("id") == record_id),
            None,
        )
        if record is None:
            raise CrmToolError(404, "not_found", "Registro não encontrado.")
        return record

    def build_new_record(self, ctx: ToolContext, loaded: _Data, module: str, payload: dict) -> dict:
        """The record a create would add (nothing saved); used for previews too."""
        require_module(module)
        self._require(ctx.principal, module, "create")
        moment = stamp(self.now())
        record = {key: deepcopy(value) for key, value in payload.items() if key not in PROTECTED_FIELDS}
        record["id"] = self._new_id(ctx, module)
        record["createdAt"] = moment
        record["updatedAt"] = moment
        user_id = ctx.principal.user_id
        if module == "leads":
            record.setdefault("stage", LEAD_OPEN_STAGE)
            record.setdefault("responsibleId", user_id)
            record.setdefault("assistants", [])
            self._fill_team(record, loaded)
        elif module == "deals":
            record.setdefault("responsibleId", user_id)
            record.setdefault("assistants", [])
            record.setdefault("quotes", [])
            # A new deal starts at the initial stage of its pipeline (the main one by default).
            pipeline = self._pipeline(ctx, record.get("pipelineId"))
            record["pipelineId"] = str(pipeline.id)
            record["stageId"] = str(pipeline.default_stage_id)
            record.pop("stage", None)
            record["stageChangedAt"] = moment
            record["stageChangedById"] = user_id
            self._fill_team(record, loaded)
        elif module == "companies":
            record.setdefault("ownerId", user_id)
        return record

    def create_record(self, ctx: ToolContext, module: str, payload: dict) -> dict:
        loaded = self.load(ctx)
        record = self.build_new_record(ctx, loaded, module, payload)
        loaded.data[module] = [record, *loaded.records(module)]
        return self._saved(ctx, loaded, module, record["id"])

    def apply_update(self, ctx: ToolContext, loaded: _Data, module: str, record_id: str, payload: dict) -> tuple[dict, dict]:
        """Apply ``payload`` to the record in ``loaded`` (nothing saved). Returns (before, after)."""
        require_module(module)
        self._require(ctx.principal, module, "update")
        record = next(
            (item for item in loaded.records(module) if item.get("id") == record_id and not item.get("restricted")),
            None,
        )
        if record is None:
            raise CrmToolError(404, "not_found", "Registro não encontrado.")
        before = deepcopy(record)
        for key, value in payload.items():
            if key in PROTECTED_FIELDS:
                continue
            if value is None:
                record.pop(key, None)
            else:
                record[key] = deepcopy(value)
        record["updatedAt"] = stamp(self.now())
        if module in ("leads", "deals") and "responsibleId" in payload:
            self._fill_team(record, loaded)
        return before, record

    def update_record(self, ctx: ToolContext, module: str, record_id: str, payload: dict) -> dict:
        loaded = self.load(ctx)
        self.apply_update(ctx, loaded, module, record_id, payload)
        return self._saved(ctx, loaded, module, record_id)

    def delete_record(self, ctx: ToolContext, module: str, record_id: str) -> None:
        require_module(module)
        self._require(ctx.principal, module, "delete")
        loaded = self.load(ctx)
        records = loaded.records(module)
        if not any(item.get("id") == record_id and not item.get("restricted") for item in records):
            raise CrmToolError(404, "not_found", "Registro não encontrado.")
        loaded.data[module] = [item for item in records if item.get("id") != record_id]
        self.save(ctx, loaded)

    def _saved(self, ctx: ToolContext, loaded: _Data, module: str, record_id: str) -> dict:
        saved = self.save(ctx, loaded)
        record = next((item for item in saved.get(module) or [] if item.get("id") == record_id), None)
        if record is None:
            raise CrmToolError(403, "forbidden", self.forbidden_message)
        return record

    # Assistant reads ---------------------------------------------------------------------

    def _compact(self, module: str, record: dict, users: dict[str, dict], stages: dict[str, Any]) -> dict:
        responsible = users.get(str(record.get("responsibleId") or record.get("ownerId") or ""))
        item: dict[str, Any] = {"id": record.get("id"), "nome": _record_name(module, record)}
        if module == "leads":
            item.update(
                empresa=record.get("company"), email=record.get("email"), telefone=record.get("phone"),
                etapa=record.get("stage"), origem=record.get("source"),
            )
        elif module == "deals":
            stage = stages.get(str(record.get("stageId") or ""))
            item.update(
                empresa=record.get("company"), contato=record.get("contact"),
                funil=stage[0] if stage else None, etapa=stage[1] if stage else record.get("stage"),
                valor=record.get("amount"), moeda=record.get("currency") or "BRL",
            )
        elif module == "contacts":
            item.update(empresa=record.get("company"), email=record.get("email"), telefone=record.get("phone"), cargo=record.get("role"))
        elif module == "companies":
            item.update(cidade=record.get("city"), segmento=record.get("segment"), telefone=record.get("phone"))
        elif module == "products":
            item.update(sku=record.get("sku"), preco=record.get("price"), categoria=record.get("category"))
        if responsible:
            item["responsavel"] = responsible.get("name")
        item["atualizadoEm"] = record.get("updatedAt")
        return {key: value for key, value in item.items() if value not in (None, "")}

    def _stage_names(self, ctx: ToolContext) -> dict[str, tuple[str, str]]:
        if permission_scope(ctx.principal, "deals", "read") == SCOPE_NONE:
            return {}
        return {
            str(stage.id): (pipeline.name, stage.name)
            for pipeline in self.pipelines(ctx)
            for stage in pipeline.stages
        }

    def search(
        self,
        ctx: ToolContext,
        module: str,
        *,
        text: str = "",
        stage: str = "",
        pipeline: str = "",
        responsible: str = "",
        created_from: str = "",
        created_to: str = "",
        limit: int = 20,
    ) -> dict:
        require_module(module)
        self._require(ctx.principal, module, "read")
        loaded = self.load(ctx)
        users = loaded.users()
        stages = self._stage_names(ctx)
        records = visible(loaded.records(module))
        if text:
            query = normalized(text)
            records = [
                record for record in records
                if any(query in normalized(value) for value in record.values() if isinstance(value, (str, int, float)))
            ]
        if stage:
            wanted = normalized(stage)
            records = [
                record for record in records
                if normalized(record.get("stage")) == wanted
                or str(record.get("stageId") or "") == stage
                or normalized(stages.get(str(record.get("stageId") or ""), ("", ""))[1]) == wanted
            ]
        if pipeline and module == "deals":
            chosen = self._pipeline(ctx, pipeline)
            records = [record for record in records if str(record.get("pipelineId") or "") == str(chosen.id)]
        if responsible:
            wanted = normalized(responsible)
            ids = {key for key, user in users.items() if normalized(user.get("name")) == wanted or key == responsible}
            records = [
                record for record in records
                if str(record.get("responsibleId") or record.get("ownerId") or "") in ids
            ]
        if created_from:
            records = [record for record in records if str(record.get("createdAt") or "") >= created_from]
        if created_to:
            records = [record for record in records if str(record.get("createdAt") or "")[: len(created_to)] <= created_to]
        limit = max(1, min(int(limit or 20), SEARCH_LIMIT))
        return {
            "modulo": module,
            "total": len(records),
            "itens": [self._compact(module, record, users, stages) for record in records[:limit]],
        }

    def detail(self, ctx: ToolContext, module: str, record_id: str) -> dict:
        record = self.get_record(ctx, module, record_id)
        result: dict[str, Any] = {"registro": record}
        if self.activity_service is not None and module in ("deals", "companies"):
            try:
                if module == "deals":
                    page = self.activity_service.deal_timeline(
                        ctx.session, ctx.principal, record_id, ActivityQuery(limit=15)
                    )
                else:
                    page = self.activity_service.company_timeline(
                        ctx.session, ctx.principal, record_id, CompanyActivityQuery(limit=15)
                    )
                result["linhaDoTempo"] = [
                    {
                        "quando": item.occurred_at.isoformat(),
                        "quem": item.actor.name,
                        "resumo": item.summary,
                        **({"texto": item.details["text"]} if "text" in item.details else {}),
                        **({"viaAssistente": True} if item.details.get("origin") == ASSISTANT_ORIGIN else {}),
                    }
                    for item in page.items
                ]
            except Exception:  # the record itself is still useful without its timeline
                result["linhaDoTempo"] = []
        return result

    def deal_summary(
        self,
        ctx: ToolContext,
        *,
        pipeline: str = "",
        responsible: str = "",
        created_from: str = "",
        created_to: str = "",
    ) -> dict:
        self._require(ctx.principal, "deals", "read")
        loaded = self.load(ctx)
        users = loaded.users()
        deals = visible(loaded.records("deals"))
        if responsible:
            wanted = normalized(responsible)
            ids = {key for key, user in users.items() if normalized(user.get("name")) == wanted or key == responsible}
            deals = [deal for deal in deals if str(deal.get("responsibleId") or "") in ids]
        if created_from:
            deals = [deal for deal in deals if str(deal.get("createdAt") or "") >= created_from]
        if created_to:
            deals = [deal for deal in deals if str(deal.get("createdAt") or "")[: len(created_to)] <= created_to]
        pipelines = self.pipelines(ctx)
        if pipeline:
            chosen = self._pipeline(ctx, pipeline)
            pipelines = [item for item in pipelines if item.id == chosen.id]
        summary = []
        for item in pipelines:
            in_pipeline = [deal for deal in deals if str(deal.get("pipelineId") or "") == str(item.id)]
            stages = []
            for stage in item.stages:
                in_stage = [deal for deal in in_pipeline if str(deal.get("stageId") or "") == str(stage.id)]
                if not in_stage and not stage.active:
                    continue
                totals: dict[str, float] = {}
                for deal in in_stage:
                    currency = str(deal.get("currency") or "BRL")
                    try:
                        totals[currency] = totals.get(currency, 0.0) + float(deal.get("amount") or 0)
                    except (TypeError, ValueError):
                        continue
                stages.append(
                    {
                        "etapa": stage.name,
                        "tipo": {"open": "aberta", "won": "ganho", "lost": "perdido"}[stage.semantic_type],
                        "quantidade": len(in_stage),
                        "valor": {key: round(value, 2) for key, value in totals.items()},
                    }
                )
            summary.append({"funil": item.name, "principal": item.is_default, "negocios": len(in_pipeline), "etapas": stages})
        return {"funis": summary, "observacao": "Valores somados por moeda; só entram os Negócios que você pode ver."}

    # Assistant writes --------------------------------------------------------------------

    def add_observation(self, ctx: ToolContext, module: str, record_id: str, text: str, idempotency_key: str) -> dict:
        if self.activity_service is None:
            raise CrmToolError(503, "unavailable", "Serviço temporariamente indisponível.")
        if module not in ("deals", "companies"):
            raise CrmToolError(422, "validation_error", "Observações só existem em Negócios e Empresas.")
        request = ObservationCreateRequest.model_validate({"text": text, "idempotencyKey": idempotency_key})
        add = self.activity_service.add_deal_observation if module == "deals" else self.activity_service.add_company_observation
        event = add(ctx.session, ctx.principal, record_id, request, origin=ctx.origin)
        return {"ok": True, "registro": record_id, "evento": event.id}

    def plan_lead_conversion(self, ctx: ToolContext, loaded: _Data, lead_id: str, pipeline: str = "") -> dict:
        """Apply a Lead conversion to ``loaded`` (nothing saved), like the screen does."""
        self._require(ctx.principal, "leads", "update")
        self._require(ctx.principal, "deals", "create")
        lead = next(
            (item for item in loaded.records("leads") if item.get("id") == lead_id and not item.get("restricted")),
            None,
        )
        if lead is None:
            raise CrmToolError(404, "not_found", "Registro não encontrado.")
        if lead.get("stage") != LEAD_OPEN_STAGE:
            raise CrmToolError(409, "lead_not_open", "Só Leads em contato podem ser convertidos.")
        if not str(lead.get("company") or "").strip() or not str(lead.get("name") or "").strip():
            raise CrmToolError(422, "validation_error", "Preencha o nome e a empresa do Lead antes de converter.")
        chosen = self._pipeline(ctx, pipeline)
        destination = next((stage for stage in chosen.stages if stage.id == chosen.default_stage_id), None)
        moment = stamp(self.now())
        created: list[str] = []

        companies = visible(loaded.records("companies"))
        company = next((item for item in companies if normalized(item.get("name")) == normalized(lead.get("company"))), None)
        if company is None:
            self._require(ctx.principal, "companies", "create")
            company = {
                "id": self._new_id(ctx, "companies"),
                "name": " ".join(str(lead["company"]).split()),
                "city": "", "segment": lead.get("segment") or "", "phone": "",
                "ownerId": lead.get("responsibleId"), "createdAt": moment, "updatedAt": moment,
            }
            loaded.data["companies"] = [company, *loaded.records("companies")]
            created.append(f"Empresa {company['name']}")

        email = str(lead.get("email") or "").strip().lower()
        contacts = visible(loaded.records("contacts"))

        def belongs(contact: dict) -> bool:
            if contact.get("companyId"):
                return contact.get("companyId") == company["id"]
            return normalized(contact.get("company")) == normalized(company["name"])

        contact = (
            next((item for item in contacts if email and str(item.get("email") or "").strip().lower() == email), None)
            or next((item for item in contacts if belongs(item) and normalized(item.get("name")) == normalized(lead.get("name"))), None)
        )
        if contact is None:
            self._require(ctx.principal, "contacts", "create")
            contact = {
                "id": self._new_id(ctx, "contacts"),
                "name": str(lead["name"]).strip(), "company": company["name"], "companyId": company["id"],
                "email": lead.get("email") or "", "phone": lead.get("phone") or "", "role": "",
                "createdAt": moment, "updatedAt": moment,
            }
            loaded.data["contacts"] = [contact, *loaded.records("contacts")]
            created.append(f"Contato {contact['name']}")

        lead["stage"] = "Lead convertido"
        lead["updatedAt"] = moment
        responsible = loaded.users().get(str(lead.get("responsibleId") or ""))
        deal = {
            "id": self._new_id(ctx, "deals"),
            "title": f"Oportunidade {company['name']}",
            "company": company["name"], "companyId": company["id"],
            "contact": contact["name"], "contactId": contact["id"],
            "amount": 0, "additionalAmount": 0, "additionalReason": "",
            "pipelineId": str(chosen.id), "stageId": str(chosen.default_stage_id),
            "responsibleId": lead.get("responsibleId"),
            "assistants": list(lead.get("assistants") or []),
            "createdAt": moment, "updatedAt": moment,
            "stageChangedAt": moment, "stageChangedById": ctx.principal.user_id,
            "stageHistory": [], "quotes": [],
        }
        team = lead.get("team") or (responsible or {}).get("team")
        if team:
            deal["team"] = team
        loaded.data["deals"] = [deal, *loaded.records("deals")]
        return {
            "lead": lead_id,
            "negocio": deal["id"],
            "funil": chosen.name,
            "etapa": destination.name if destination else None,
            "criados": created,
        }

    def convert_lead(self, ctx: ToolContext, lead_id: str, pipeline: str = "") -> dict:
        loaded = self.load(ctx)
        outcome = self.plan_lead_conversion(ctx, loaded, lead_id, pipeline)
        saved = self.save(ctx, loaded)
        if not any(item.get("id") == outcome["negocio"] for item in saved.get("deals") or []):
            raise CrmToolError(403, "forbidden", self.forbidden_message)
        return outcome


# --------------------------------------------------------------------------------------
# Assistant / MCP tool catalogue
# --------------------------------------------------------------------------------------

_MODULE_ENUM = list(MODULES)


def _obj(properties: dict, required: list[str]) -> dict:
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


def _text(description: str, max_length: int = 200) -> dict:
    return {"type": "string", "description": description, "maxLength": max_length}


@dataclass(frozen=True)
class CrmTool:
    name: str
    description: str
    input_schema: dict
    write: bool
    run: Callable[[CrmOperations, ToolContext, dict], Any]
    preview: Callable[[CrmOperations, ToolContext, dict], dict] | None = None
    # Values generated once when the write is proposed (kept with the pending action).
    prepare: Callable[[dict], dict] = field(default=lambda payload: payload)

    def definition(self) -> dict:
        return {"name": self.name, "description": self.description, "input_schema": self.input_schema}


def _fields_payload(module: str, fields: dict) -> dict:
    if not isinstance(fields, dict) or not fields:
        raise CrmToolError(422, "validation_error", "Informe ao menos um campo.")
    return {key: value for key, value in fields.items() if key not in ASSISTANT_PROTECTED_FIELDS}


def _deal_moves(ops: CrmOperations, ctx: ToolContext, loaded: _Data, record_id: str, input_: dict) -> dict:
    """Translate the friendly ``funil``/``etapa`` of a deal update into ids."""
    extra: dict[str, Any] = {}
    pipeline_name = str(input_.get("funil") or "").strip()
    stage_name = str(input_.get("etapa") or "").strip()
    if not pipeline_name and not stage_name:
        return extra
    current = next((item for item in loaded.records("deals") if item.get("id") == record_id), None)
    if current is None:
        raise CrmToolError(404, "not_found", "Registro não encontrado.")
    pipeline = ops._pipeline(ctx, pipeline_name or current.get("pipelineId"))
    if pipeline_name:
        extra["pipelineId"] = str(pipeline.id)
    stage = ops._stage(pipeline, stage_name) if stage_name else None
    if stage is not None:
        extra["stageId"] = str(stage.id)
    elif pipeline_name and str(pipeline.id) != str(current.get("pipelineId")):
        extra["stageId"] = str(pipeline.default_stage_id)
    return extra


def _label(module: str, record: dict) -> str:
    return f"{MODULE_LABELS[module]} {record.get('id')} ({_record_name(module, record)})"


def _stage_label(ops: CrmOperations, ctx: ToolContext, record: dict) -> str | None:
    names = ops._stage_names(ctx)
    found = names.get(str(record.get("stageId") or ""))
    return f"{found[0]} › {found[1]}" if found else record.get("stage")


def _preview_create(ops: CrmOperations, ctx: ToolContext, input_: dict) -> dict:
    module = input_["modulo"]
    loaded = ops.load(ctx)
    record = ops.build_new_record(ctx, loaded, module, _fields_payload(module, input_.get("campos") or {}))
    shown = {key: value for key, value in record.items() if key not in {"createdAt", "updatedAt", "stageChangedAt", "stageChangedById", "assistants", "quotes"}}
    if module == "deals":
        shown["etapa"] = _stage_label(ops, ctx, record)
    return {"acao": "criar", "titulo": f"Criar {MODULE_LABELS[module]}", "registro": record["id"], "campos": shown}


def _run_create(ops: CrmOperations, ctx: ToolContext, input_: dict) -> dict:
    module = input_["modulo"]
    record = ops.create_record(ctx, module, _fields_payload(module, input_.get("campos") or {}))
    return {"ok": True, "criado": _label(module, record)}


def _update_payload(ops: CrmOperations, ctx: ToolContext, loaded: _Data, input_: dict) -> dict:
    module = input_["modulo"]
    payload = _fields_payload(module, input_.get("campos") or {}) if input_.get("campos") else {}
    if module == "deals":
        payload.update(_deal_moves(ops, ctx, loaded, input_["id"], input_))
    elif input_.get("funil") or input_.get("etapa"):
        if module == "leads" and input_.get("etapa"):
            stage = next((value for value in LEAD_STAGES if normalized(value) == normalized(input_["etapa"])), None)
            if stage is None or stage == "Lead convertido":
                raise CrmToolError(422, "validation_error", "Etapa de Lead inválida. Para converter, use converter_lead.")
            payload["stage"] = stage
        else:
            raise CrmToolError(422, "validation_error", "Funil e etapa só valem para Negócios e Leads.")
    if not payload:
        raise CrmToolError(422, "validation_error", "Informe ao menos um campo.")
    return payload


def _preview_update(ops: CrmOperations, ctx: ToolContext, input_: dict) -> dict:
    module = input_["modulo"]
    loaded = ops.load(ctx)
    payload = _update_payload(ops, ctx, loaded, input_)
    before, after = ops.apply_update(ctx, loaded, module, input_["id"], payload)
    changes = []
    for key in sorted(set(before) | set(after)):
        if key in ("updatedAt", "team"):
            continue
        if before.get(key) != after.get(key):
            old, new = before.get(key), after.get(key)
            if key == "stageId":
                key, old, new = "etapa", _stage_label(ops, ctx, before), _stage_label(ops, ctx, after)
            elif key == "pipelineId":
                names = {str(item.id): item.name for item in ops.pipelines(ctx)}
                key, old, new = "funil", names.get(str(old), old), names.get(str(new), new)
            changes.append({"campo": key, "antes": old, "depois": new})
    if not changes:
        raise CrmToolError(422, "no_changes", "Nada mudaria neste registro.")
    return {"acao": "alterar", "titulo": f"Alterar {_label(module, before)}", "registro": input_["id"], "mudancas": changes}


def _run_update(ops: CrmOperations, ctx: ToolContext, input_: dict) -> dict:
    module = input_["modulo"]
    loaded = ops.load(ctx)
    payload = _update_payload(ops, ctx, loaded, input_)
    ops.apply_update(ctx, loaded, module, input_["id"], payload)
    record = ops._saved(ctx, loaded, module, input_["id"])
    return {"ok": True, "alterado": _label(module, record)}


def _preview_observation(ops: CrmOperations, ctx: ToolContext, input_: dict) -> dict:
    module = input_["modulo"]
    if module not in ("deals", "companies"):
        raise CrmToolError(422, "validation_error", "Observações só existem em Negócios e Empresas.")
    require(ctx.principal, module, "update")
    record = ops.get_record(ctx, module, input_["id"])
    text = str(input_.get("texto") or "").strip()
    if not 1 <= len(text) <= 4000:
        raise CrmToolError(422, "validation_error", "A observação precisa ter de 1 a 4000 caracteres.")
    return {"acao": "observacao", "titulo": f"Observação em {_label(module, record)}", "registro": input_["id"], "texto": text}


def _run_observation(ops: CrmOperations, ctx: ToolContext, input_: dict) -> dict:
    return ops.add_observation(ctx, input_["modulo"], input_["id"], str(input_["texto"]).strip(), input_["chave"])


def _preview_conversion(ops: CrmOperations, ctx: ToolContext, input_: dict) -> dict:
    loaded = ops.load(ctx)
    outcome = ops.plan_lead_conversion(ctx, loaded, input_["id"], input_.get("funil") or "")
    lead = next(item for item in loaded.records("leads") if item.get("id") == input_["id"])
    return {
        "acao": "converter",
        "titulo": f"Converter {_label('leads', lead)} em Negócio",
        "registro": input_["id"],
        "negocio": outcome["negocio"],
        "funil": outcome["funil"],
        "etapa": outcome["etapa"],
        "criados": outcome["criados"],
    }


def _run_conversion(ops: CrmOperations, ctx: ToolContext, input_: dict) -> dict:
    outcome = ops.convert_lead(ctx, input_["id"], input_.get("funil") or "")
    return {"ok": True, **outcome}


def _with_key(payload: dict) -> dict:
    return {**payload, "chave": payload.get("chave") or str(uuid4())}


_FIELDS_DESCRIPTION = (
    "Campos do registro, com os nomes usados pelo CRM (veja ver_registro de um registro "
    "do mesmo módulo). Ex. Lead: name, company, email, phone, source, responsibleId; "
    "Negócio: title, company, companyId, contact, contactId, amount, currency, responsibleId; "
    "Empresa: name, city, segment, phone; Contato: name, company, companyId, email, phone, role; "
    "Produto: name, sku, price, category. Para remover um campo, envie null."
)

TOOLS: tuple[CrmTool, ...] = (
    CrmTool(
        name="meu_perfil",
        description="Mostra o usuário atual, o perfil e o que ele pode ler, criar, alterar e excluir em cada módulo.",
        input_schema=_obj({}, []),
        write=False,
        run=lambda ops, ctx, _input: ops.me(ctx),
    ),
    CrmTool(
        name="listar_funis",
        description="Lista os funis de Negócios com as etapas (nome, tipo aberta/ganho/perdido, ativa) e qual é o principal.",
        input_schema=_obj({}, []),
        write=False,
        run=lambda ops, ctx, _input: [
            {
                "id": item["id"], "nome": item["name"], "principal": item["isDefault"],
                "etapas": [
                    {"id": stage["id"], "nome": stage["name"], "tipo": stage["semanticType"], "ativa": stage["active"], "inicial": stage["initial"]}
                    for stage in item["stages"]
                ],
            }
            for item in ops.list_pipelines(ctx)
        ],
    ),
    CrmTool(
        name="buscar_registros",
        description=(
            "Busca registros que o usuário pode ver em um módulo, com filtros opcionais, e devolve um resumo de cada "
            "(até 50) e o total encontrado. Use ver_registro para os detalhes de um registro."
        ),
        input_schema=_obj(
            {
                "modulo": {"type": "string", "enum": _MODULE_ENUM, "description": "leads, contacts (Contatos), companies (Empresas), deals (Negócios) ou products (Produtos)."},
                "texto": _text("Texto procurado em qualquer campo (sem diferenciar acentos e maiúsculas)."),
                "etapa": _text("Etapa (nome). Leads: Em contato, Lead descartado, Lead convertido."),
                "funil": _text("Só Negócios: nome ou id do funil."),
                "responsavel": _text("Nome ou id do usuário responsável."),
                "criadoDesde": _text("Data inicial de criação, AAAA-MM-DD.", 10),
                "criadoAte": _text("Data final de criação, AAAA-MM-DD.", 10),
                "limite": {"type": "integer", "minimum": 1, "maximum": SEARCH_LIMIT},
            },
            ["modulo"],
        ),
        write=False,
        run=lambda ops, ctx, input_: ops.search(
            ctx, input_["modulo"], text=input_.get("texto") or "", stage=input_.get("etapa") or "",
            pipeline=input_.get("funil") or "", responsible=input_.get("responsavel") or "",
            created_from=input_.get("criadoDesde") or "", created_to=input_.get("criadoAte") or "",
            limit=input_.get("limite") or 20,
        ),
    ),
    CrmTool(
        name="ver_registro",
        description="Mostra todos os campos de um registro e, para Negócios e Empresas, as últimas entradas da linha do tempo.",
        input_schema=_obj(
            {"modulo": {"type": "string", "enum": _MODULE_ENUM}, "id": _text("Id do registro, ex. N-12.", 128)},
            ["modulo", "id"],
        ),
        write=False,
        run=lambda ops, ctx, input_: ops.detail(ctx, input_["modulo"], input_["id"]),
    ),
    CrmTool(
        name="resumo_negocios",
        description=(
            "Resumo dos Negócios visíveis ao usuário: por funil e etapa, a quantidade e o valor somado por moeda, "
            "com filtros opcionais de funil, responsável e período de criação."
        ),
        input_schema=_obj(
            {
                "funil": _text("Nome ou id do funil (todos quando vazio)."),
                "responsavel": _text("Nome ou id do responsável."),
                "criadoDesde": _text("AAAA-MM-DD", 10),
                "criadoAte": _text("AAAA-MM-DD", 10),
            },
            [],
        ),
        write=False,
        run=lambda ops, ctx, input_: ops.deal_summary(
            ctx, pipeline=input_.get("funil") or "", responsible=input_.get("responsavel") or "",
            created_from=input_.get("criadoDesde") or "", created_to=input_.get("criadoAte") or "",
        ),
    ),
    CrmTool(
        name="criar_registro",
        description=(
            "Propõe criar um registro. Nada é gravado até o usuário confirmar na tela. "
            "Negócios novos começam na etapa inicial do funil (pipelineId; o principal quando vazio)."
        ),
        input_schema=_obj(
            {
                "modulo": {"type": "string", "enum": _MODULE_ENUM},
                "campos": {"type": "object", "description": _FIELDS_DESCRIPTION},
            },
            ["modulo", "campos"],
        ),
        write=True,
        run=_run_create,
        preview=_preview_create,
    ),
    CrmTool(
        name="alterar_registro",
        description=(
            "Propõe alterar um registro. Nada é gravado até o usuário confirmar na tela. "
            "Para mover um Negócio, informe etapa (e funil, se mudar de funil); para um Lead, etapa "
            "Em contato ou Lead descartado. Para converter um Lead use converter_lead."
        ),
        input_schema=_obj(
            {
                "modulo": {"type": "string", "enum": _MODULE_ENUM},
                "id": _text("Id do registro.", 128),
                "campos": {"type": "object", "description": _FIELDS_DESCRIPTION},
                "etapa": _text("Nova etapa (nome ou id)."),
                "funil": _text("Só Negócios: novo funil (nome ou id)."),
            },
            ["modulo", "id"],
        ),
        write=True,
        run=_run_update,
        preview=_preview_update,
    ),
    CrmTool(
        name="adicionar_observacao",
        description="Propõe adicionar uma observação na linha do tempo de um Negócio ou de uma Empresa. Só grava após a confirmação.",
        input_schema=_obj(
            {
                "modulo": {"type": "string", "enum": ["deals", "companies"]},
                "id": _text("Id do Negócio ou da Empresa.", 128),
                "texto": _text("Texto da observação.", 4000),
            },
            ["modulo", "id", "texto"],
        ),
        write=True,
        run=_run_observation,
        preview=_preview_observation,
        prepare=_with_key,
    ),
    CrmTool(
        name="converter_lead",
        description=(
            "Propõe converter um Lead em contato em Negócio, como o botão Converter da tela: reaproveita ou cadastra "
            "a Empresa e o Contato e cria o Negócio na etapa inicial do funil. Só grava após a confirmação."
        ),
        input_schema=_obj(
            {"id": _text("Id do Lead.", 128), "funil": _text("Funil do novo Negócio (o principal quando vazio).")},
            ["id"],
        ),
        write=True,
        run=_run_conversion,
        preview=_preview_conversion,
    ),
)
TOOLS_BY_NAME = {tool.name: tool for tool in TOOLS}


def validate_tool_input(tool: CrmTool, payload: object) -> dict:
    """Check a model-produced tool input against the tool schema (types, enums, required)."""
    if not isinstance(payload, dict):
        raise CrmToolError(422, "invalid_input", "Entrada da ferramenta inválida.")
    schema = tool.input_schema
    properties = schema["properties"]
    unknown = [key for key in payload if key not in properties and key != "chave"]
    if unknown:
        raise CrmToolError(422, "invalid_input", f"Campos desconhecidos: {', '.join(sorted(unknown))}.")
    for key in schema["required"]:
        if payload.get(key) in (None, ""):
            raise CrmToolError(422, "invalid_input", f"Campo obrigatório: {key}.")
    for key, value in payload.items():
        if key == "chave" or value is None:
            continue
        spec = properties[key]
        kind = spec.get("type")
        if kind == "string":
            if not isinstance(value, str) or len(value) > spec.get("maxLength", 10_000):
                raise CrmToolError(422, "invalid_input", f"Valor inválido em {key}.")
            if "enum" in spec and value not in spec["enum"]:
                raise CrmToolError(422, "invalid_input", f"Valor inválido em {key}.")
        elif kind == "integer":
            if isinstance(value, bool) or not isinstance(value, int) or not spec.get("minimum", value) <= value <= spec.get("maximum", value):
                raise CrmToolError(422, "invalid_input", f"Valor inválido em {key}.")
        elif kind == "object" and not isinstance(value, dict):
            raise CrmToolError(422, "invalid_input", f"Valor inválido em {key}.")
    return payload


def is_uuid(value: object) -> bool:
    try:
        UUID(str(value))
    except ValueError:
        return False
    return True


__all__ = [
    "ASSISTANT_ORIGIN",
    "CrmOperations",
    "CrmTool",
    "CrmToolError",
    "MODULES",
    "TOOLS",
    "TOOLS_BY_NAME",
    "ToolContext",
    "ValidationError",
    "validate_tool_input",
]
