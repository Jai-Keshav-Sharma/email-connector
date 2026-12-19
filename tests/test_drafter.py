import httpx
import pytest

from app import drafter as drafter_module
from app.drafter import DraftingError, draft_email
from app.models import Address, CanonicalEmail, EmailMessage, Tag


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
                in_reply_to="<prev@example.com>",
                references=["<prev@example.com>"],
                from_address=Address(name="Daniel", email="daniel@example.com"),
                body_text="Where is my order 1234?",
                auto_submitted=None,
                precedence="bulk",
                list_id="list@example.com",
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
    monkeypatch.setattr(drafter_module.http, "client", lambda: client)


async def test_draft_email_posts_canonical_email_with_tags(monkeypatch):
    client = FakeClient(
        FakeResponse(
            200,
            {
                "run_id": "draft-run",
                "action": "draft",
                "mode": "template",
                "format": "html",
                "template_id": "product_inquiry_reply",
                "body": "<p>Hi Daniel</p>",
                "missing_placeholders": [],
                "fallback_reason": None,
            },
        )
    )
    _use_client(monkeypatch, client)
    tags = [Tag(tag="product_inquiry", confidence=0.94)]

    response = await draft_email(_email(), tags)

    assert response.run_id == "draft-run"
    assert response.action == "draft"
    assert response.format == "html"
    assert response.body == "<p>Hi Daniel</p>"
    assert len(client.calls) == 1
    call = client.calls[0]
    assert call["url"] == "http://localhost:8002/v1/draft"
    assert call["headers"] == {"X-API-Key": drafter_module.settings.drafter_api_key}
    assert call["timeout"] == 240.0
    payload = call["json"]
    assert payload["namespace"] == "acme-ecom"
    assert payload["message_id"] == "msg-1"
    assert payload["tags"] == [{"tag": "product_inquiry", "confidence": 0.94}]
    message = payload["messages"][0]
    assert message["from"] == {"name": "Daniel", "email": "daniel@example.com"}
    assert "in_reply_to" not in message
    assert "precedence" not in message
    assert "list_id" not in message


@pytest.mark.parametrize(
    "status_code,payload,text",
    [
        (502, {"error": {"code": "drafting_failed", "message": "Drafting failed"}}, ""),
        (500, None, "server error"),
        (429, None, "rate limited"),
    ],
)
async def test_draft_email_marks_retryable_statuses_transient(
    monkeypatch, status_code, payload, text
):
    _use_client(monkeypatch, FakeClient(FakeResponse(status_code, payload, text)))

    with pytest.raises(DraftingError) as exc_info:
        await draft_email(_email(), [])

    assert exc_info.value.transient is True
    assert str(status_code) in str(exc_info.value)


@pytest.mark.parametrize(
    "status_code,payload,text",
    [
        (404, {"error": {"code": "tenant_not_found", "message": "Missing"}}, ""),
        (422, {"error": {"code": "validation_error", "message": "Bad body"}}, ""),
        (400, None, "bad request"),
    ],
)
async def test_draft_email_marks_client_errors_permanent(
    monkeypatch, status_code, payload, text
):
    _use_client(monkeypatch, FakeClient(FakeResponse(status_code, payload, text)))

    with pytest.raises(DraftingError) as exc_info:
        await draft_email(_email(), [])

    assert exc_info.value.transient is False


async def test_draft_email_marks_network_error_transient(monkeypatch):
    _use_client(
        monkeypatch,
        FakeClient(error=httpx.ConnectError("connection refused")),
    )

    with pytest.raises(DraftingError) as exc_info:
        await draft_email(_email(), [])

    assert exc_info.value.transient is True


async def test_draft_email_rejects_invalid_success_payload(monkeypatch):
    _use_client(
        monkeypatch,
        FakeClient(FakeResponse(200, {"run_id": "run", "action": "invalid"})),
    )

    with pytest.raises(DraftingError) as exc_info:
        await draft_email(_email(), [])

    assert exc_info.value.transient is False
    assert "invalid response" in str(exc_info.value)
