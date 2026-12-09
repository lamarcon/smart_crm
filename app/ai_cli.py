"""Connection check of the in-app Assistant for the Windows release, run as SmartCRMService.

Usage: ``python -m app.ai_cli check``. The API key comes only from the DPAPI file
named by ``SMART_CRM_ANTHROPIC_API_KEY_SECRET_FILE``. The check reads the
configured model from the Anthropic API (no tokens are spent) and prints one line
with ``PASS`` or a failure code, never the key.
"""

from __future__ import annotations

import argparse
import os
import sys
from typing import Any, Callable, Mapping, Sequence

from app.ai_config import AiConfigurationError, ai_client_from_environment, ai_settings_from_environment
from app.security.secrets import read_dpapi_secret_file


def run_check(
    *,
    environ: Mapping[str, str],
    read_secret: Callable[[str], str] = read_dpapi_secret_file,
    client_factory: Callable[..., Any] | None = None,
) -> tuple[int, str]:
    try:
        settings = ai_settings_from_environment(environ)
        client = ai_client_from_environment(environ, read_secret=read_secret, client_factory=client_factory)
    except AiConfigurationError:
        return 2, "ai check: FAIL code=ai_config_invalid"
    if client is None:
        return 2, "ai check: FAIL code=ai_not_configured"

    import anthropic

    try:
        client.models.retrieve(settings.model)
    except anthropic.AuthenticationError:
        return 1, "ai check: FAIL code=ai_key_rejected"
    except anthropic.PermissionDeniedError:
        return 1, "ai check: FAIL code=ai_permission_denied"
    except anthropic.NotFoundError:
        return 1, "ai check: FAIL code=ai_model_unavailable"
    except anthropic.APIConnectionError:
        return 1, "ai check: FAIL code=ai_unreachable"
    except anthropic.APIStatusError as error:
        return 1, f"ai check: FAIL code=ai_http_{error.status_code}"
    return 0, f"ai check: PASS model={settings.model}"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.ai_cli")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check")
    parser.parse_args(argv)
    code, line = run_check(environ=os.environ)
    print(line)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
