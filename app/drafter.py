import httpx

from app import http
from app.models import CanonicalEmail, DraftResponse, Tag
from app.settings import settings


class DraftingError(Exception):
    def __init__(
        self, message: str, *, transient: bool, run_id: str | None = None
    ):
        super().__init__(message)
        self.transient = transient
        self.run_id = run_id


async def draft_email(
    email: CanonicalEmail, tags: list[Tag], *, url: str | None = None
) -> DraftResponse:
    endpoint = (url or settings.drafter_url).rstrip("/")
    try:
        response = await http.client().post(
            endpoint,
            json=email.to_draft_request(tags),
            headers={"X-API-Key": settings.api_key},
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

    message, run_id = _error_details(response)
    if response.status_code == 429 or response.status_code >= 500:
        raise DraftingError(
            f"Drafting service error {response.status_code}: {message}",
            transient=True,
            run_id=run_id,
        )
    raise DraftingError(
        f"Drafting service rejected the email ({response.status_code}): {message}",
        transient=False,
        run_id=run_id,
    )


def _error_details(response: httpx.Response) -> tuple[str, str | None]:
    try:
        payload = response.json()
    except ValueError:
        return response.text[:300], None
    error = payload.get("error")
    if isinstance(error, dict):
        return (
            f"{error.get('code')}: {error.get('message')}",
            error.get("run_id"),
        )
    return (str(error) if error else response.text[:300]), None
