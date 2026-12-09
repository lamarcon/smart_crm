"""Configuration of the in-app assistant (Anthropic API) from the environment.

The API key is optional: without it the CRM runs normally and the Assistant
stays hidden. Like the SMTP password, the key only ever comes from a DPAPI file
protected for the service account; a plain key in the environment is refused.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Mapping
from typing import Any

from app.services.assistant import DEFAULT_MODEL, AssistantSettings

KEY_FILE_VARIABLE = "SMART_CRM_ANTHROPIC_API_KEY_SECRET_FILE"
MODEL_VARIABLE = "SMART_CRM_AI_MODEL"
PROXY_VARIABLE = "SMART_CRM_AI_HTTPS_PROXY"
PLAIN_KEY_VARIABLES = ("SMART_CRM_ANTHROPIC_API_KEY",)
logger = logging.getLogger(__name__)
_MODEL_PATTERN = re.compile(r"^claude-[a-z0-9.-]{1,80}$")
_PROXY_PATTERN = re.compile(r"^https?://[^\s]+$")
REQUEST_TIMEOUT_SECONDS = 120.0
MAX_RETRIES = 2


class AiConfigurationError(ValueError):
    """The assistant settings in the environment are invalid."""


def ai_settings_from_environment(environment: Mapping[str, str]) -> AssistantSettings:
    model = (environment.get(MODEL_VARIABLE) or "").strip() or DEFAULT_MODEL
    if not _MODEL_PATTERN.fullmatch(model):
        raise AiConfigurationError(f"{MODEL_VARIABLE} is invalid")
    return AssistantSettings(model=model)


def ai_client_from_environment(
    environment: Mapping[str, str],
    *,
    read_secret: Callable[[str], str],
    client_factory: Callable[..., Any] | None = None,
) -> Any | None:
    """An Anthropic client, or None when no key file is configured."""

    for name in PLAIN_KEY_VARIABLES:
        if (environment.get(name) or "").strip():
            raise AiConfigurationError(f"{name} must not be set; use {KEY_FILE_VARIABLE}")
    key_file = (environment.get(KEY_FILE_VARIABLE) or "").strip()
    if not key_file:
        return None
    try:
        api_key = read_secret(key_file)
    except Exception:
        # An unreadable key keeps the CRM up; only the Assistant stays off.
        logger.warning("assistant disabled: the API key file could not be read")
        return None
    proxy = (environment.get(PROXY_VARIABLE) or "").strip()
    if proxy and not _PROXY_PATTERN.fullmatch(proxy):
        raise AiConfigurationError(f"{PROXY_VARIABLE} is invalid")

    import anthropic

    factory = client_factory or anthropic.Anthropic
    options: dict[str, Any] = {"api_key": api_key, "timeout": REQUEST_TIMEOUT_SECONDS, "max_retries": MAX_RETRIES}
    if proxy:
        options["http_client"] = anthropic.DefaultHttpxClient(proxy=proxy)
    return factory(**options)
