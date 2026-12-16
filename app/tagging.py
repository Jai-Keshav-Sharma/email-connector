import httpx

from app import http
from app.settings import settings
from app.models import CanonicalEmail, TagResponse


class TaggingError(Exception):
    def __init__(self, message: str, *, transient: bool):
        super().__init__(message)
        self.transient = transient


async def tag_email(email: CanonicalEmail) -> TagResponse:
    url = f"{settings.tagging_base_url.rstrip('/')}/v1/tag"
    try:
        response = await http.client().post(
            url,
            json=email.to_tag_request(),
            headers={"X-API-Key": settings.tagging_api_key},
            timeout=300.0,
        )
    except httpx.HTTPError as exc:
        raise TaggingError(
            f"Tagging request failed: {exc}", transient=True
        ) from exc

    if response.status_code == 200:
        try:
            return TagResponse.model_validate(response.json())
        except ValueError as exc:
            raise TaggingError(
                "Tagging service returned an invalid response", transient=False
            ) from exc

    message = _error_message(response)
    if response.status_code == 429 or response.status_code >= 500:
        raise TaggingError(
            f"Tagging service error {response.status_code}: {message}",
            transient=True,
        )
    raise TaggingError(
        f"Tagging service rejected the email ({response.status_code}): {message}",
        transient=False,
    )


def _error_message(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return response.text[:300]
    error = payload.get("error")
    if isinstance(error, dict):
        return f"{error.get('code')}: {error.get('message')}"
    return str(error) if error else response.text[:300]
