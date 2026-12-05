import logging
import secrets
from http import HTTPStatus
from typing import Annotated

from fastapi import Depends, Request
from fastapi.security import APIKeyHeader

from insights.config import Settings
from insights.web.problems import ProblemError

API_KEY_HEADER = "X-API-Key"
MINIMUM_KEY_LENGTH = 32
UNAUTHORIZED_DETAIL = "A valid API key is required in the X-API-Key header."
AUTHENTICATE_HEADERS = {"WWW-Authenticate": f'ApiKey header="{API_KEY_HEADER}"'}

logger = logging.getLogger(__name__)
api_key_header = APIKeyHeader(name=API_KEY_HEADER, auto_error=False)


class SecurityConfigurationError(Exception):
    pass


def check_security_settings(settings: Settings) -> None:
    check_session_secret(settings)
    if settings.api_key is None:
        if not settings.allow_no_auth:
            raise SecurityConfigurationError(
                "INSIGHTS_API_KEY is not set. Set it to a key of at least "
                f"{MINIMUM_KEY_LENGTH} characters, or set INSIGHTS_ALLOW_NO_AUTH=true "
                "to run a local demo without authentication."
            )
        logger.warning("API key authentication is off because INSIGHTS_ALLOW_NO_AUTH=true")
        return
    if len(settings.api_key.get_secret_value()) < MINIMUM_KEY_LENGTH:
        raise SecurityConfigurationError(
            f"INSIGHTS_API_KEY must be at least {MINIMUM_KEY_LENGTH} characters long."
        )


def check_session_secret(settings: Settings) -> None:
    secret = settings.session_secret
    if secret is not None and len(secret.get_secret_value()) < MINIMUM_KEY_LENGTH:
        raise SecurityConfigurationError(
            f"INSIGHTS_SESSION_SECRET must be at least {MINIMUM_KEY_LENGTH} characters long."
        )


def session_secret(settings: Settings) -> str:
    if settings.session_secret is None:
        return secrets.token_urlsafe(MINIMUM_KEY_LENGTH)
    return settings.session_secret.get_secret_value()


def require_api_key(
    request: Request, provided: Annotated[str | None, Depends(api_key_header)]
) -> None:
    expected = request.app.state.settings.api_key
    if expected is None:
        return
    if provided is None or not keys_match(provided, expected.get_secret_value()):
        raise ProblemError(
            HTTPStatus.UNAUTHORIZED,
            HTTPStatus.UNAUTHORIZED.phrase,
            UNAUTHORIZED_DETAIL,
            headers=AUTHENTICATE_HEADERS,
        )


def keys_match(provided: str, expected: str) -> bool:
    return secrets.compare_digest(provided.encode(), expected.encode())
