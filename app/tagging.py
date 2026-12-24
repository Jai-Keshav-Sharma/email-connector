import httpx

from app import http
from app.settings import settings
from app.models import CanonicalEmail, TagResponse


class TaggingError(Exception):
    def __init__(
        self, message: str, *, transient: bool, run_id: str | None = None
    ):
        super().__init__(message)
        self.transient = transient
        self.run_id = run_id


async def tag_email(
    email: CanonicalEmail, *, url: str | None = None
) -> TagResponse:
    endpoint = (url or settings.tagging_url).rstrip("/")
    try:
        response = await http.client().post(
            endpoint,
            json=email.to_tag_request(),
            headers={"X-API-Key": settings.api_key},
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

    message, run_id = _error_details(response)
    if response.status_code == 429 or response.status_code >= 500:
        raise TaggingError(
            f"Tagging service error {response.status_code}: {message}",
            transient=True,
            run_id=run_id,
        )
    raise TaggingError(
        f"Tagging service rejected the email ({response.status_code}): {message}",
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
