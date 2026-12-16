import secrets
from typing import Annotated

from fastapi import HTTPException, Security, status
from fastapi.security import APIKeyHeader

from app.settings import settings

api_key_header = APIKeyHeader(
    name="X-API-Key",
    scheme_name="ApiKeyHeader",
    description="Use API_KEY for /v1 routes and ADMIN_API_KEY for /admin routes.",
    auto_error=False,
)


def _verify_key(provided: str | None, expected: str) -> None:
    if provided is None or not secrets.compare_digest(
        provided.encode("utf-8"), expected.encode("utf-8")
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing API key",
            headers={"WWW-Authenticate": "APIKey"},
        )


async def require_api_key(
    api_key: Annotated[str | None, Security(api_key_header)],
) -> None:
    _verify_key(api_key, settings.api_key)


async def require_admin_key(
    api_key: Annotated[str | None, Security(api_key_header)],
) -> None:
    _verify_key(api_key, settings.admin_api_key)
