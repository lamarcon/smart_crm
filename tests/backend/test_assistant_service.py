"""The in-app assistant loop, with a scripted fake Anthropic client and a real tenant database."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from itertools import count

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AiPendingAction, Workspace
from app.policies import PrincipalScope
from app.repositories.permissions import read_role_permissions
from app.repositories.workspace import WorkspaceRepository
from app.services.activity import ActivityService
from app.services.assistant import AssistantError, AssistantService, AssistantSettings, AssistantUser, history_messages
from app.services.crm_tools import TOOLS_BY_NAME, CrmOperations, ToolContext
from app.services.pipeline import DealPipelineService
from app.services.workspace import WorkspaceService
from test_account_access_api import _engine, _seed_member
from test_account_access_service import (  # noqa: F401 - fixtures
    RecoveryRouter,
    TENANT_ID,
    _set_workspace,
    account_access_database_url,
)

NOW = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)


# --- Fake Anthropic client ---------------------------------------------------------------


class Block:
    def __init__(self, data: dict) -> None:
        self.data = data

    def model_dump(self, **_kwargs) -> dict:  # noqa: ANN003
        return dict(self.data)


class Usage:
    input_tokens = 100
    output_tokens = 20
    cache_read_input_tokens = 900


class Message:
    def __init__(self, blocks: list[dict], stop_reason: str) -> None:
        self.content = [Block(block) for block in blocks]
        self.stop_reason = stop_reason
        self.usage = Usage()


class TextEvent:
    type = "text"

    def __init__(self, text: str) -> None:
        self.text = text


class Stream:
    def __init__(self, reply) -> None:  # noqa: ANN001
        self.reply = reply

    def __enter__(self):  # noqa: ANN204
        return self

    def __exit__(self, *exc) -> None:  # noqa: ANN002
        return None

    def __iter__(self):  # noqa: ANN204
        if isinstance(self.reply, Exception):
            raise self.reply
        for block in self.reply.content:
            if block.data.get("type") == "text":
                yield TextEvent(block.data["text"])

    def get_final_message(self) -> Message:
        return self.reply


class FakeClient:
    """Answers each model call with the next scripted reply and records the requests."""

    def __init__(self) -> None:
        self.replies: list = []
        self.requests: list[dict] = []
        self.ids = count(1)
        self.beta = self
        self.messages = self

    def say(self, text: str) -> None:
        self.replies.append(Message([{"type": "text", "text": text}], "end_turn"))

    def call(self, name: str, payload: dict, *, text: str = "", extra: list[tuple[str, dict]] = ()) -> None:  # noqa: B006
        blocks = [{"type": "text", "text": text}] if text else []
        for tool_name, tool_input in [(name, payload), *extra]:
            blocks.append({"type": "tool_use", "id": f"toolu_{next(self.ids)}", "name": tool_name, "input": tool_input})
        self.replies.append(Message(blocks, "tool_use"))

    def stream(self, **params) -> Stream:  # noqa: ANN003
        self.requests.append(params)
        assert self.replies, "the model was called more times than scripted"
        return Stream(self.replies.pop(0))


def assert_valid_history(messages: list[dict]) -> None:
    """Every tool_use is answered by the next (user) message, and roles alternate."""
    roles = [message["role"] for message in messages]
    assert roles[0] == "user"
    assert all(a != b for a, b in zip(roles, roles[1:])), roles
    for index, message in enumerate(messages):
        uses = [block["id"] for block in message["content"] if block.get("type") == "tool_use"]
        if uses:
            answered = {block["tool_use_id"] for block in messages[index + 1]["content"] if block.get("type") == "tool_result"}
            assert answered == set(uses)


# --- Fixture ------------------------------------------------------------------------------


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


class Stack:
    def __init__(self, url: str, router: RecoveryRouter, client: FakeClient, clock: Clock, users: dict[str, AssistantUser]) -> None:
        self.url = url
        self.router = router
        self.client = client
        self.clock = clock
        self.users = users
        self.operations = CrmOperations(WorkspaceService(), DealPipelineService(), ActivityService(), clock=clock)
        self.service = AssistantService(router, self.operations, client, settings=AssistantSettings(messages_per_minute=5), clock=clock, knowledge="guia")

    def run_tool(self, who: str, name: str, payload: dict):  # noqa: ANN201
        user = self.users[who]
        with self.router.tenant_session_scope(TENANT_ID) as session:
            return TOOLS_BY_NAME[name].run(self.operations, ToolContext(user.principal, session, user.user_name), payload)

    def state(self) -> dict:
        with self.router.tenant_session_scope(TENANT_ID) as session:
            return WorkspaceRepository(session, "default").read_active().model_dump(by_alias=True, exclude_none=True)

    def conversation(self, who: str = "admin") -> str:
        return self.service.create_conversation(self.users[who])["id"]


def _principal(url: str, user_id: str, role: str) -> PrincipalScope:
    engine = _engine(url)
    try:
        with Session(bind=engine) as session, session.begin():
            _set_workspace(session)
            permissions = read_role_permissions(session, "default", role)
    finally:
        engine.dispose()
    return PrincipalScope(tenant_id=TENANT_ID, workspace_id="default", user_id=user_id, role=role, team_id=None, auth_version=1, permissions=permissions)


@pytest.fixture
def stack(account_access_database_url: str) -> Stack:  # noqa: F811
    engine = _engine(account_access_database_url)
    try:
        with Session(bind=engine) as session, session.begin():
            _set_workspace(session)
            workspace = session.get(Workspace, "default")
            workspace.initialized_at = workspace.initialized_at or NOW
    finally:
        engine.dispose()
    users = {}
    for who, role in (("admin", "Administrador"), ("seller", "Vendedor")):
        user_id, _email = _seed_member(account_access_database_url, role=role)
        users[who] = AssistantUser(_principal(account_access_database_url, user_id, role), user_name=who)
    return Stack(account_access_database_url, RecoveryRouter({TENANT_ID: account_access_database_url}), FakeClient(), Clock(), users)


def events(iterator) -> list[dict]:  # noqa: ANN001
    return list(iterator)


def card_of(iterator) -> dict:  # noqa: ANN001
    return next(item for item in iterator if item["type"] == "action")


def _lead(stack: Stack, who: str = "admin", name: str = "Maria Souza") -> str:
    created = stack.run_tool(who, "criar_registro", {"modulo": "leads", "campos": {"name": name, "company": "Acme Ltda"}})
    return _created_id(created)


def _created_id(created: dict) -> str:
    return created["criado"].split()[1]


# --- Tests --------------------------------------------------------------------------------


def test_a_read_tool_runs_at_once_and_the_answer_streams_and_is_stored(stack: Stack) -> None:
    _lead(stack)
    stack.client.call("buscar_registros", {"modulo": "leads", "texto": "maria"}, text="Vou buscar.")
    stack.client.say("Você tem 1 Lead: Maria Souza.")
    conversation = stack.conversation()

    result = events(stack.service.send(stack.users["admin"], conversation, "Quais leads eu tenho?"))

    assert [item["type"] for item in result] == ["text", "tool", "text", "done"]
    assert result[-2]["text"] == "Você tem 1 Lead: Maria Souza."
    second = stack.client.requests[1]
    assert_valid_history(second["messages"])
    tool_result = second["messages"][-1]["content"][0]
    assert "Maria Souza" in tool_result["content"] and not tool_result.get("is_error")
    # Request shape: cached system prompt with the guide, the user's language, fallbacks.
    assert second["system"][0]["cache_control"] == {"type": "ephemeral"} and second["system"][0]["text"].endswith("guia")
    assert "Responda em português do Brasil" in second["system"][1]["text"]
    assert second["model"] == "claude-opus-5-5" and second["fallbacks"] == "default"
    assert "temperature" not in second and "tool_choice" not in second

    shown = stack.service.conversation(stack.users["admin"], conversation)
    assert shown["title"] == "Quais leads eu tenho?"
    assert [(item["role"], item["text"]) for item in shown["items"]] == [
        ("user", "Quais leads eu tenho?"),
        ("assistant", "Vou buscar."),
        ("assistant", "Você tem 1 Lead: Maria Souza."),
    ]


def test_a_write_waits_for_confirmation_and_runs_as_the_user_when_confirmed(stack: Stack) -> None:
    stack.client.call("criar_registro", {"modulo": "companies", "campos": {"name": "Beta Corp", "city": "Curitiba"}})
    conversation = stack.conversation()

    result = events(stack.service.send(stack.users["admin"], conversation, "Cadastre a empresa Beta Corp"))

    assert [item["type"] for item in result] == ["tool", "action", "done"]
    card = result[1]
    assert card["status"] == "pending" and card["preview"]["acao"] == "criar"
    assert card["preview"]["campos"]["name"] == "Beta Corp"
    assert result[-1]["awaiting"] == "confirmation"
    assert not [item for item in stack.state().get("companies", []) if item["name"] == "Beta Corp"]

    stack.client.say("Pronto, a Beta Corp foi cadastrada.")
    resumed = events(stack.service.resolve_action(stack.users["admin"], card["id"], confirm=True))

    assert [item["type"] for item in resumed] == ["action", "changed", "text", "done"]
    assert resumed[0]["status"] == "confirmed" and resumed[0]["outcome"] == "Alteração gravada."
    assert [item["name"] for item in stack.state()["companies"] if item["name"] == "Beta Corp"] == ["Beta Corp"]
    assert_valid_history(stack.client.requests[-1]["messages"])

    with pytest.raises(AssistantError) as again:
        stack.service.resolve_action(stack.users["admin"], card["id"], confirm=True)
    assert again.value.status == 409


def test_cancelling_tells_the_model_and_writes_nothing(stack: Stack) -> None:
    stack.client.call("criar_registro", {"modulo": "companies", "campos": {"name": "Gama SA"}})
    conversation = stack.conversation()
    card = card_of(stack.service.send(stack.users["admin"], conversation, "Cadastre a Gama"))

    stack.client.say("Tudo bem, não cadastrei.")
    resumed = events(stack.service.resolve_action(stack.users["admin"], card["id"], confirm=False))

    assert resumed[0]["status"] == "cancelled" and "changed" not in [item["type"] for item in resumed]
    last = stack.client.requests[-1]["messages"][-1]["content"]
    assert "recusou" in last[-1]["content"]
    assert not [item for item in stack.state().get("companies", []) if item["name"] == "Gama SA"]


def test_reads_in_the_same_turn_are_kept_with_the_pending_write(stack: Stack) -> None:
    stack.client.call(
        "criar_registro",
        {"modulo": "companies", "campos": {"name": "Delta"}},
        extra=[("listar_funis", {}), ("criar_registro", {"modulo": "companies", "campos": {"name": "Épsilon"}})],
    )
    conversation = stack.conversation()
    card = card_of(stack.service.send(stack.users["admin"], conversation, "Cadastre Delta e Épsilon"))

    stack.client.say("Delta cadastrada.")
    events(stack.service.resolve_action(stack.users["admin"], card["id"], confirm=True))

    messages = stack.client.requests[-1]["messages"]
    assert_valid_history(messages)
    results = {block["tool_use_id"]: block for block in messages[-1]["content"]}
    assert len(results) == 3
    assert sum(1 for block in results.values() if "uma alteração por vez" in str(block["content"])) == 1
    names = [item["name"] for item in stack.state()["companies"]]
    assert "Delta" in names and "Épsilon" not in names


def test_a_new_message_drops_the_unconfirmed_write_and_keeps_the_history_valid(stack: Stack) -> None:
    stack.client.call("criar_registro", {"modulo": "companies", "campos": {"name": "Zeta"}})
    conversation = stack.conversation()
    card = card_of(stack.service.send(stack.users["admin"], conversation, "Cadastre a Zeta"))

    stack.client.say("Certo, deixei de lado.")
    events(stack.service.send(stack.users["admin"], conversation, "Esquece, não precisa"))

    assert_valid_history(stack.client.requests[-1]["messages"])
    with pytest.raises(AssistantError) as closed:
        stack.service.resolve_action(stack.users["admin"], card["id"], confirm=True)
    assert closed.value.status == 409
    assert not [item for item in stack.state().get("companies", []) if item["name"] == "Zeta"]


def test_an_expired_action_cannot_be_confirmed(stack: Stack) -> None:
    stack.client.call("criar_registro", {"modulo": "companies", "campos": {"name": "Eta"}})
    conversation = stack.conversation()
    card = card_of(stack.service.send(stack.users["admin"], conversation, "Cadastre a Eta"))

    stack.clock.now = NOW + timedelta(minutes=16)
    with pytest.raises(AssistantError) as expired:
        stack.service.resolve_action(stack.users["admin"], card["id"], confirm=True)
    assert expired.value.status == 409
    assert not [item for item in stack.state().get("companies", []) if item["name"] == "Eta"]


def test_conversations_and_actions_belong_to_their_user(stack: Stack) -> None:
    stack.client.call("criar_registro", {"modulo": "companies", "campos": {"name": "Teta"}})
    conversation = stack.conversation("admin")
    card = card_of(stack.service.send(stack.users["admin"], conversation, "Cadastre a Teta"))

    seller = stack.users["seller"]
    assert stack.service.list_conversations(seller) == []
    for attempt in (
        lambda: stack.service.conversation(seller, conversation),
        lambda: stack.service.send(seller, conversation, "oi"),
        lambda: stack.service.resolve_action(seller, card["id"], confirm=True),
        lambda: stack.service.delete_conversation(seller, conversation),
    ):
        with pytest.raises(AssistantError) as denied:
            attempt()
        assert denied.value.status == 404


def test_tools_respect_the_users_permissions(stack: Stack) -> None:
    lead = _lead(stack, "admin", "Lead do admin")
    stack.client.call("ver_registro", {"modulo": "leads", "id": lead}, extra=[("criar_registro", {"modulo": "products", "campos": {"name": "X", "price": 10}})])
    stack.client.say("Não encontrei.")
    conversation = stack.conversation("seller")

    result = events(stack.service.send(stack.users["seller"], conversation, "Mostre o lead"))

    assert "action" not in [item["type"] for item in result]
    answers = stack.client.requests[-1]["messages"][-1]["content"]
    assert all(block.get("is_error") for block in answers)
    assert "Lead do admin" not in str(answers)
    with stack.router.tenant_session_scope(TENANT_ID) as session:
        assert session.scalar(select(AiPendingAction.id).where(AiPendingAction.user_id == stack.users["seller"].principal.user_id)) is None


def test_a_confirmed_observation_is_marked_as_made_by_the_assistant(stack: Stack) -> None:
    company_id = _created_id(stack.run_tool("admin", "criar_registro", {"modulo": "companies", "campos": {"name": "Iota Ltda"}}))
    stack.client.call("adicionar_observacao", {"modulo": "companies", "id": company_id, "texto": "Cliente pediu desconto."})
    conversation = stack.conversation()
    card = card_of(stack.service.send(stack.users["admin"], conversation, "Anote o pedido de desconto"))
    assert card["preview"]["registro"] == company_id
    stack.client.say("Anotado.")
    events(stack.service.resolve_action(stack.users["admin"], card["id"], confirm=True))

    detail = stack.run_tool("admin", "ver_registro", {"modulo": "companies", "id": company_id})
    entries = [entry for entry in detail["linhaDoTempo"] if "Cliente pediu desconto." in str(entry)]
    assert len(entries) == 1 and entries[0]["viaAssistente"] is True


def test_limits_errors_and_refusals_become_calm_messages(stack: Stack) -> None:
    import anthropic
    import httpx

    admin = stack.users["admin"]
    conversation = stack.conversation()
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    stack.client.replies.append(anthropic.RateLimitError("busy", response=httpx.Response(429, request=request), body=None))
    result = events(stack.service.send(admin, conversation, "oi"))
    assert result == [{"type": "error", "code": "ai_busy", "message": "O Assistente está muito ocupado agora. Tente de novo em instantes."}]

    stack.client.replies.append(Message([], "refusal"))
    assert events(stack.service.send(admin, conversation, "oi de novo"))[-1]["code"] == "ai_refused"

    for _ in range(3):
        stack.client.say("ok")
        events(stack.service.send(admin, conversation, "mais"))
    with pytest.raises(AssistantError) as limited:
        stack.service.send(admin, conversation, "demais")
    assert limited.value.status == 429

    with pytest.raises(AssistantError) as empty:
        stack.service.send(stack.users["seller"], stack.conversation("seller"), "   ")
    assert empty.value.status == 422


def test_the_loop_stops_after_the_tool_round_limit(stack: Stack) -> None:
    stack.service.settings = AssistantSettings(max_tool_rounds=2)
    stack.client.call("listar_funis", {})
    stack.client.call("listar_funis", {})
    result = events(stack.service.send(stack.users["admin"], stack.conversation(), "funis?"))
    assert result[-1]["code"] == "too_many_steps"


def test_disabled_without_a_client(stack: Stack) -> None:
    service = AssistantService(stack.router, stack.operations, None, knowledge="")
    assert service.enabled is False
    with pytest.raises(AssistantError) as disabled:
        service.send(stack.users["admin"], "x", "oi")
    assert disabled.value.status == 503


def test_history_merges_consecutive_turns_of_one_role() -> None:
    class Row:
        def __init__(self, role: str, content: list[dict]) -> None:
            self.role, self.content = role, content

    merged = history_messages([
        Row("user", [{"type": "text", "text": "a"}]),
        Row("assistant", [{"type": "tool_use", "id": "t1", "name": "x", "input": {}}]),
        Row("user", [{"type": "tool_result", "tool_use_id": "t1", "content": "r"}]),
        Row("user", [{"type": "text", "text": "b"}]),
    ])
    assert [message["role"] for message in merged] == ["user", "assistant", "user"]
    assert [block["type"] for block in merged[-1]["content"]] == ["tool_result", "text"]
