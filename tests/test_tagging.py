import httpx
import pytest

from app import tagging as tagging_module
from app.models import Address, CanonicalEmail, EmailMessage
from app.tagging import TaggingError, tag_email


def _email() -> CanonicalEmail:
    return CanonicalEmail(
        namespace="acme-ecom",
        account_id="acc-1",
        source="gmail",
        mailbox="support@acme.com",
        message_id="msg-1",
        thread_id="thread-1",
        subject="Where is my order 1234?",
        messages=[
            EmailMessage(
                message_id="msg-1",
                internet_message_id="<in@example.com>",
                from_address=Address(name="Daniel", email="daniel@example.com"),
                body_text="Where is my order 1234?",
            )
        ],
    )


class FakeResponse:
    def __init__(self, status_code: int, payload=None, text: str = ""):
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class FakeClient:
    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.calls: list[dict] = []

    async def post(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        if self.error is not None:
            raise self.error
        return self.response


def _use_client(monkeypatch, client: FakeClient) -> None:
    monkeypatch.setattr(tagging_module.http, "client", lambda: client)


async def test_tag_email_posts_canonical_email_with_shared_api_key(monkeypatch):
    client = FakeClient(
        FakeResponse(
            200,
            {
                "run_id": "tag-run",
                "tags": [{"tag": "product_issue", "confidence": 0.95}],
            },
        )
    )
    _use_client(monkeypatch, client)

    response = await tag_email(_email())

    assert response.run_id == "tag-run"
    assert response.tags[0].tag == "product_issue"
    assert len(client.calls) == 1
    call = client.calls[0]
    assert call["url"] == "http://localhost:8000/v1/tag"
    assert call["headers"] == {"X-API-Key": tagging_module.settings.api_key}
    assert call["timeout"] == 300.0
    payload = call["json"]
    assert payload["namespace"] == "acme-ecom"
    assert payload["message_id"] == "msg-1"


async def test_tag_email_uses_override_url_when_given(monkeypatch):
    client = FakeClient(FakeResponse(200, {"run_id": "r", "tags": []}))
    _use_client(monkeypatch, client)

    await tag_email(_email(), url="https://custom.example/v1/tag")

    assert client.calls[0]["url"] == "https://custom.example/v1/tag"


async def test_tag_email_preserves_run_id_from_service_502(monkeypatch):
    client = FakeClient(
        FakeResponse(
            502,
            {
                "error": {
                    "code": "tagging_failed",
                    "message": "Graph failed",
                    "run_id": "failed-run-1",
                }
            },
        )
    )
    _use_client(monkeypatch, client)

    with pytest.raises(TaggingError) as exc_info:
        await tag_email(_email())

    assert exc_info.value.transient is True
    assert exc_info.value.run_id == "failed-run-1"


async def test_tag_email_run_id_is_none_without_envelope_run_id(monkeypatch):
    client = FakeClient(FakeResponse(500, None, "server error"))
    _use_client(monkeypatch, client)

    with pytest.raises(TaggingError) as exc_info:
        await tag_email(_email())

    assert exc_info.value.transient is True
    assert exc_info.value.run_id is None


@pytest.mark.parametrize(
    "status_code,payload,text",
    [
        (502, {"error": {"code": "tagging_failed", "message": "Tagging failed"}}, ""),
        (500, None, "server error"),
        (429, None, "rate limited"),
    ],
)
async def test_tag_email_marks_retryable_statuses_transient(
    monkeypatch, status_code, payload, text
):
    _use_client(monkeypatch, FakeClient(FakeResponse(status_code, payload, text)))

    with pytest.raises(TaggingError) as exc_info:
        await tag_email(_email())

    assert exc_info.value.transient is True


@pytest.mark.parametrize(
    "status_code,payload,text",
    [
        (404, {"error": {"code": "tenant_not_found", "message": "Missing"}}, ""),
        (422, {"error": {"code": "validation_error", "message": "Bad body"}}, ""),
        (400, None, "bad request"),
    ],
)
async def test_tag_email_marks_client_errors_permanent(
    monkeypatch, status_code, payload, text
):
    _use_client(monkeypatch, FakeClient(FakeResponse(status_code, payload, text)))

    with pytest.raises(TaggingError) as exc_info:
        await tag_email(_email())

    assert exc_info.value.transient is False


async def test_tag_email_marks_network_error_transient(monkeypatch):
    _use_client(
        monkeypatch,
        FakeClient(error=httpx.ConnectError("connection refused")),
    )

    with pytest.raises(TaggingError) as exc_info:
        await tag_email(_email())

    assert exc_info.value.transient is True


async def test_tag_email_rejects_invalid_success_payload(monkeypatch):
    _use_client(
        monkeypatch,
        FakeClient(FakeResponse(200, {"run_id": "run", "tags": "not-a-list"})),
    )

    with pytest.raises(TaggingError) as exc_info:
        await tag_email(_email())

    assert exc_info.value.transient is False
    assert "invalid response" in str(exc_info.value)
