from __future__ import annotations

import pytest

from app.ai_config import AiConfigurationError, ai_client_from_environment, ai_settings_from_environment


def _secret(path: str) -> str:
    assert path == r"C:\SmartCRM\service-secrets\anthropic-api-key.bin"
    return "chave-protegida"


def _factory(**options):  # noqa: ANN003, ANN202
    return options


KEY_FILE = {"SMART_CRM_ANTHROPIC_API_KEY_SECRET_FILE": r"C:\SmartCRM\service-secrets\anthropic-api-key.bin"}


def test_without_a_key_file_the_assistant_is_off() -> None:
    assert ai_client_from_environment({}, read_secret=_secret, client_factory=_factory) is None


def test_the_key_comes_only_from_the_protected_file() -> None:
    options = ai_client_from_environment(KEY_FILE, read_secret=_secret, client_factory=_factory)
    assert options["api_key"] == "chave-protegida" and options["max_retries"] == 2
    with pytest.raises(AiConfigurationError):
        ai_client_from_environment({**KEY_FILE, "SMART_CRM_ANTHROPIC_API_KEY": "texto-puro"}, read_secret=_secret, client_factory=_factory)


def test_an_unreadable_key_turns_the_assistant_off_instead_of_stopping_the_crm() -> None:
    def broken(_path: str) -> str:
        raise OSError("missing")

    assert ai_client_from_environment(KEY_FILE, read_secret=broken, client_factory=_factory) is None


def test_proxy_and_model_are_validated() -> None:
    options = ai_client_from_environment({**KEY_FILE, "SMART_CRM_AI_HTTPS_PROXY": "http://proxy.local:3128"}, read_secret=_secret, client_factory=_factory)
    assert options["http_client"] is not None
    with pytest.raises(AiConfigurationError):
        ai_client_from_environment({**KEY_FILE, "SMART_CRM_AI_HTTPS_PROXY": "proxy sem esquema"}, read_secret=_secret, client_factory=_factory)
    assert ai_settings_from_environment({}).model == "claude-opus-5-5"
    assert ai_settings_from_environment({"SMART_CRM_AI_MODEL": "claude-sonnet-5-5"}).model == "claude-sonnet-5-5"
    with pytest.raises(AiConfigurationError):
        ai_settings_from_environment({"SMART_CRM_AI_MODEL": "gpt; rm"})
