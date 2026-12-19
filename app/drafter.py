import httpx

from app import http
from app.models import CanonicalEmail, DraftResponse, Tag
from app.settings import settings


class DraftingError(Exception):
    def __init__(self, message: str, *, transient: bool):
        super().__init__(message)
        self.transient = transient


async def draft_email(email: CanonicalEmail, tags: list[Tag]) -> DraftResponse:
    url = f"{settings.drafter_base_url.rstrip('/')}/v1/draft"
    try:
        response = await http.client().post(
            url,
            json=email.to_draft_request(tags),
            headers={"X-API-Key": settings.drafter_api_key},
            timeout=240.0,
        )
    except httpx.HTTPError as exc:
        raise DraftingError(
            f"Drafting request failed: {exc}", transient=True
        ) from exc

    if response.status_code == 200:
        try:
            return DraftResponse.model_validate(response.json())
        except ValueError as exc:
            raise DraftingError(
                "Drafting service returned an invalid response", transient=False
            ) from exc

    message = _error_message(response)
    if response.status_code == 429 or response.status_code >= 500:
        raise DraftingError(
            f"Drafting service error {response.status_code}: {message}",
            transient=True,
        )
    raise DraftingError(
        f"Drafting service rejected the email ({response.status_code}): {message}",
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
