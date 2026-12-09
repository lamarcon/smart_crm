from __future__ import annotations

import anthropic
import httpx

from app.ai_cli import run_check

KEY = {"SMART_CRM_ANTHROPIC_API_KEY_SECRET_FILE": r"C:\ProgramData\SmartCRM\service-secrets\anthropic-api-key.bin"}


class Models:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.asked: list[str] = []

    def retrieve(self, model: str) -> object:
        self.asked.append(model)
        if self.error:
            raise self.error
        return object()


class Client:
    def __init__(self, error: Exception | None = None) -> None:
        self.models = Models(error)


def _status_error(cls, status: int):  # noqa: ANN001, ANN202
    request = httpx.Request("GET", "https://api.anthropic.com/v1/models/x")
    return cls("falhou", response=httpx.Response(status, request=request), body=None)


def test_check_passes_and_never_prints_the_key() -> None:
    client = Client()
    code, line = run_check(environ=KEY, read_secret=lambda _path: "sk-ant-segredo", client_factory=lambda **_options: client)
    assert (code, line) == (0, "ai check: PASS model=claude-opus-5-5")
    assert client.models.asked == ["claude-opus-5-5"]
    assert "segredo" not in line


def test_check_reports_each_failure_with_a_code() -> None:
    assert run_check(environ={}, read_secret=lambda _p: "x")[1] == "ai check: FAIL code=ai_not_configured"
    assert run_check(environ={**KEY, "SMART_CRM_AI_MODEL": "x y"}, read_secret=lambda _p: "x")[1] == "ai check: FAIL code=ai_config_invalid"
    cases = (
        (_status_error(anthropic.AuthenticationError, 401), "ai_key_rejected"),
        (_status_error(anthropic.NotFoundError, 404), "ai_model_unavailable"),
        (anthropic.APIConnectionError(request=httpx.Request("GET", "https://api.anthropic.com")), "ai_unreachable"),
    )
    for error, code in cases:
        result = run_check(environ=KEY, read_secret=lambda _p: "x", client_factory=lambda **_o: Client(error))
        assert result == (1, f"ai check: FAIL code={code}")
