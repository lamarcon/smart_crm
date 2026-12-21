"""Assistant routes (cookie session, SSE) and the MCP endpoint (API token)."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.auth import SESSION_COOKIE_NAME, AuthSettings
from app.main import create_app
from app.models import Workspace
from app.repositories.workspace import WorkspaceRepository
from app.services.api_tokens import ApiTokenService
from app.services.assistant import AssistantSettings
from test_account_access_api import (  # noqa: F401 - fixtures
    ADMIN_PASSWORD,
    ORIGIN,
    _engine,
    _seed_member,
)
from test_account_access_service import (  # noqa: F401 - fixtures
    RecordingAudit,
    RecoveryRouter,
    TENANT_ID,
    _set_workspace,
    account_access_database_url,
    recovery_control_database,
)
from test_assistant_service import FakeClient
from test_auth_api import FakeDatabase

MCP = "/mcp/brbots"
MCP_HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json", "mcp-protocol-version": "2025-06-18"}


class Stack:
    def __init__(self, client: TestClient, fake: FakeClient, url: str) -> None:
        self.client = client
        self.fake = fake
        self.url = url
        self.cookies: dict[str, str] = {}

    def login(self, who: str, email: str) -> None:
        response = self.client.post("/api/auth/login", headers={"origin": ORIGIN}, json={"slug": "brbots", "email": email, "password": ADMIN_PASSWORD})
        assert response.status_code == 200, response.text
        self.cookies[who] = response.cookies[SESSION_COOKIE_NAME]
        self.client.cookies.clear()

    def headers(self, who: str = "admin") -> dict[str, str]:
        return {"origin": ORIGIN, "cookie": f"{SESSION_COOKIE_NAME}={self.cookies[who]}"}

    def token(self, access: str, who: str = "admin") -> str:
        response = self.client.post("/api/me/api-tokens", headers=self.headers(who), json={"name": "IA", "access": access, "expiresInDays": 30})
        assert response.status_code == 201, response.text
        return response.json()["secret"]

    def stream(self, path: str, who: str = "admin", **body) -> list[dict]:  # noqa: ANN003
        response = self.client.post(path, headers=self.headers(who), json=body or None)
        assert response.status_code == 200, response.text
        assert response.headers["content-type"].startswith("text/event-stream")
        assert response.headers["cache-control"] == "no-store"
        return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]

    def mcp(self, secret: str | None, method: str, params: dict | None = None):  # noqa: ANN201
        headers = dict(MCP_HEADERS)
        if secret:
            headers["authorization"] = f"Bearer {secret}"
        return self.client.post(MCP, headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})

    def companies(self) -> list[str]:
        engine = _engine(self.url)
        try:
            with Session(bind=engine) as session, session.begin():
                _set_workspace(session)
                state = WorkspaceRepository(session, "default").read_active()
                return [item["name"] for item in state.companies]
        finally:
            engine.dispose()


def _build(url: str, control, tmp_path: Path, fake: FakeClient | None) -> TestClient:  # noqa: ANN001
    from app.services.auth import AuthService

    (tmp_path / "index.html").write_text("shell", encoding="utf-8")
    router = RecoveryRouter({TENANT_ID: url})
    audit = RecordingAudit()
    app = create_app(
        database_instance=FakeDatabase(),
        static_dir=tmp_path,
        auth_service=AuthService(control, router, security_audit=audit),
        tenant_router=router,
        auth_settings=AuthSettings(expected_origin=ORIGIN),
        api_token_service=ApiTokenService(control, router, security_audit=audit),
        assistant_client=fake,
        assistant_settings=AssistantSettings(messages_per_minute=30),
    )
    return TestClient(app, base_url=ORIGIN, raise_server_exceptions=False)


@pytest.fixture
def stack(account_access_database_url: str, recovery_control_database, tmp_path: Path) -> Stack:  # noqa: ANN001, F811
    engine = _engine(account_access_database_url)
    try:
        with Session(bind=engine) as session, session.begin():
            _set_workspace(session)
            workspace = session.get(Workspace, "default")
            workspace.initialized_at = workspace.initialized_at or datetime.now(timezone.utc)
    finally:
        engine.dispose()
    fake = FakeClient()
    result = Stack(_build(account_access_database_url, recovery_control_database, tmp_path, fake), fake, account_access_database_url)
    for who, role in (("admin", "Administrador"), ("seller", "Vendedor")):
        _user_id, email = _seed_member(account_access_database_url, role=role)
        result.login(who, email)
    return result


# --- Assistant routes ---------------------------------------------------------------------


def test_status_needs_a_session_and_reports_the_assistant(stack: Stack, account_access_database_url: str, recovery_control_database, tmp_path: Path) -> None:  # noqa: ANN001, F811
    assert stack.client.get("/api/assistant/status").status_code == 401
    response = stack.client.get("/api/assistant/status", headers=stack.headers())
    assert response.json() == {"enabled": True}
    assert response.headers["cache-control"] == "no-store"

    (tmp_path / "off").mkdir()
    disabled = _build(account_access_database_url, recovery_control_database, tmp_path / "off", None)
    assert disabled.get("/api/assistant/status", headers=stack.headers()).json() == {"enabled": False}
    blocked = disabled.post("/api/assistant/conversations", headers=stack.headers(), json={})
    assert blocked.status_code == 503 and blocked.json()["error"]["code"] == "ai_disabled"


def test_a_conversation_streams_and_a_write_is_confirmed_through_the_routes(stack: Stack) -> None:
    created = stack.client.post("/api/assistant/conversations", headers=stack.headers(), json={})
    assert created.status_code == 201
    conversation = created.json()["id"]

    stack.fake.call("criar_registro", {"modulo": "companies", "campos": {"name": "Rotas SA"}}, text="Vou propor.")
    events = stack.stream(f"/api/assistant/conversations/{conversation}/messages", text="Cadastre a Rotas SA")
    assert [event["type"] for event in events] == ["text", "tool", "action", "done"]
    action = events[2]
    assert "Rotas SA" not in stack.companies()

    stack.fake.say("Feito.")
    confirmed = stack.stream(f"/api/assistant/actions/{action['id']}/confirm")
    assert [event["type"] for event in confirmed] == ["action", "changed", "text", "done"]
    assert "Rotas SA" in stack.companies()

    again = stack.client.post(f"/api/assistant/actions/{action['id']}/confirm", headers=stack.headers())
    assert again.status_code == 409 and again.json()["error"]["code"] == "action_closed"

    listed = stack.client.get("/api/assistant/conversations", headers=stack.headers()).json()["conversations"]
    assert [item["title"] for item in listed if item["id"] == conversation] == ["Cadastre a Rotas SA"]
    shown = stack.client.get(f"/api/assistant/conversations/{conversation}", headers=stack.headers()).json()
    assert [item["kind"] for item in shown["items"]] == ["message", "message", "action", "message"]


def test_routes_check_origin_owner_and_input(stack: Stack) -> None:
    conversation = stack.client.post("/api/assistant/conversations", headers=stack.headers(), json={}).json()["id"]
    foreign = {"origin": "https://evil.example", "cookie": stack.headers()["cookie"]}
    assert stack.client.post(f"/api/assistant/conversations/{conversation}/messages", headers=foreign, json={"text": "oi"}).status_code == 403
    assert stack.client.get(f"/api/assistant/conversations/{conversation}", headers=stack.headers("seller")).status_code == 404
    assert stack.client.post(f"/api/assistant/conversations/{conversation}/messages", headers=stack.headers("seller"), json={"text": "oi"}).status_code == 404
    assert stack.client.post(f"/api/assistant/conversations/{conversation}/messages", headers=stack.headers(), json={"text": "x" * 8001}).status_code == 422
    assert stack.client.post("/api/assistant/actions/nao-existe/confirm", headers=stack.headers()).status_code == 404
    deleted = stack.client.delete(f"/api/assistant/conversations/{conversation}", headers=stack.headers())
    assert deleted.status_code == 200
    assert stack.client.get(f"/api/assistant/conversations/{conversation}", headers=stack.headers()).status_code == 404


# --- MCP ----------------------------------------------------------------------------------


def _result(response) -> dict:  # noqa: ANN001
    assert response.status_code == 200, response.text
    body = response.json()
    assert "error" not in body, body
    return body["result"]


def test_mcp_needs_a_valid_token_and_post(stack: Stack) -> None:
    missing = stack.mcp(None, "tools/list")
    assert missing.status_code == 401 and missing.headers["www-authenticate"].startswith("Bearer")
    assert stack.mcp("sct_invalido", "tools/list").status_code == 401
    assert stack.client.get(MCP, headers={"authorization": f"Bearer {stack.token('read')}"}).status_code == 405
    assert stack.client.post("/mcp/Nao Valida", headers=MCP_HEADERS, json={}).status_code == 404


def test_mcp_lists_tools_by_token_access_and_runs_them(stack: Stack) -> None:
    read_token, write_token = stack.token("read"), stack.token("write")
    initialized = _result(stack.mcp(read_token, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "teste", "version": "1"}}))
    assert initialized["serverInfo"]["name"] == "smart-control"

    read_tools = {tool["name"]: tool for tool in _result(stack.mcp(read_token, "tools/list"))["tools"]}
    write_tools = {tool["name"]: tool for tool in _result(stack.mcp(write_token, "tools/list"))["tools"]}
    assert set(read_tools) == {"meu_perfil", "listar_funis", "buscar_registros", "ver_registro", "resumo_negocios"}
    assert set(write_tools) - set(read_tools) == {"criar_registro", "alterar_registro", "adicionar_observacao", "converter_lead"}
    assert write_tools["criar_registro"]["annotations"]["destructiveHint"] is True
    assert read_tools["buscar_registros"]["annotations"]["readOnlyHint"] is True
    assert "confirmar" not in write_tools["criar_registro"]["description"]

    denied = _result(stack.mcp(read_token, "tools/call", {"name": "criar_registro", "arguments": {"modulo": "companies", "campos": {"name": "MCP Ltda"}}}))
    assert denied["isError"] is True and "MCP Ltda" not in stack.companies()

    created = _result(stack.mcp(write_token, "tools/call", {"name": "criar_registro", "arguments": {"modulo": "companies", "campos": {"name": "MCP Ltda"}}}))
    assert created["isError"] is False and "MCP Ltda" in stack.companies()

    found = _result(stack.mcp(read_token, "tools/call", {"name": "buscar_registros", "arguments": {"modulo": "companies", "texto": "mcp"}}))
    assert "MCP Ltda" in found["content"][0]["text"]

    invalid = _result(stack.mcp(read_token, "tools/call", {"name": "buscar_registros", "arguments": {"modulo": "planetas"}}))
    assert invalid["isError"] is True


def test_mcp_reads_count_against_the_token_hourly_record_limit(stack: Stack, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import api_tokens

    monkeypatch.setattr(api_tokens.WeightedWindowLimiter, "charge", lambda self, key, amount: amount <= 0)
    token = stack.token("read")
    search = {"name": "buscar_registros", "arguments": {"modulo": "companies"}}
    stack.mcp(stack.token("write"), "tools/call", {"name": "criar_registro", "arguments": {"modulo": "companies", "campos": {"name": "Limite Ltda"}}})
    blocked = _result(stack.mcp(token, "tools/call", search))
    assert blocked["isError"] is True and "registros lidos por hora" in blocked["content"][0]["text"]
    # Calls that hand out no record are not limited.
    assert _result(stack.mcp(token, "tools/call", {"name": "meu_perfil", "arguments": {}}))["isError"] is False


def test_a_seller_write_token_writes_through_mcp_only_within_the_seller_profile(stack: Stack) -> None:
    seller = stack.token("write", who="seller")
    tools = {tool["name"] for tool in _result(stack.mcp(seller, "tools/list"))["tools"]}
    assert "alterar_registro" in tools
    created = _result(stack.mcp(seller, "tools/call", {"name": "criar_registro", "arguments": {"modulo": "companies", "campos": {"name": "Do Vendedor Ltda"}}}))
    assert created["isError"] is False and "Do Vendedor Ltda" in stack.companies()
    # Sellers cannot create products, and neither can their token.
    product = _result(stack.mcp(seller, "tools/call", {"name": "criar_registro", "arguments": {"modulo": "products", "campos": {"name": "Plano", "price": 10}}}))
    assert product["isError"] is True
