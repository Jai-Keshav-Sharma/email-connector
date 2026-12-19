import base64
from email import message_from_bytes, policy

import httpx

from app.models import Address
from app.providers.base import ReplyRequest
from app.providers.gmail import GmailProvider, _encode_reply
from app.providers.outlook import OutlookProvider


def _account(email: str = "support@acme.com") -> dict:
    return {"account_id": "acc-1", "email": email}


def _reply(body_format: str = "text", name: str = "Daniel") -> ReplyRequest:
    return ReplyRequest(
        message_id="gmail-msg-1",
        thread_id="gmail-thread-1",
        recipient=Address(name=name, email="daniel@example.com"),
        subject="Re: Where is my order 1234?",
        in_reply_to="<in@example.com>",
        references=["<prev@example.com>", "<in@example.com>"],
        body="<p>Hi Daniel</p>" if body_format == "html" else "Hi Daniel",
        body_format=body_format,
    )


def _decode(raw: str):
    return message_from_bytes(base64.urlsafe_b64decode(raw), policy=policy.default)


def test_gmail_reply_mime_for_plain_text():
    message = _decode(_encode_reply(_account(), _reply("text")))

    assert message["From"] == "support@acme.com"
    assert message["To"] == "Daniel <daniel@example.com>"
    assert message["Subject"] == "Re: Where is my order 1234?"
    assert message["In-Reply-To"] == "<in@example.com>"
    assert message["References"] == "<prev@example.com> <in@example.com>"
    assert message["Auto-Submitted"] == "auto-replied"
    assert message.get_content_type() == "text/plain"
    assert message.get_content().strip() == "Hi Daniel"


def test_gmail_reply_mime_for_html_and_plain_recipient():
    message = _decode(_encode_reply(_account(), _reply("html", name="")))

    assert message["To"] == "daniel@example.com"
    assert message.get_content_type() == "text/html"
    assert "<p>Hi Daniel</p>" in message.get_content()


async def test_gmail_request_accepts_no_content(monkeypatch):
    provider = GmailProvider()

    async def fake_access_token(account, *, force=False):
        return "token"

    async def fake_send(method, path, token, *, params=None, json=None):
        return httpx.Response(204)

    monkeypatch.setattr(provider, "access_token", fake_access_token)
    provider._send = fake_send

    assert await provider._request("POST", "/stop", _account(), json={}) == {}


async def test_gmail_create_draft_uses_drafts_api_with_thread_id():
    provider = GmailProvider()
    calls: list[dict] = []

    async def fake_request(method, path, account, *, params=None, json=None):
        calls.append({"method": method, "path": path, "json": json})
        return {
            "id": "draft-1",
            "message": {"id": "msg-2", "threadId": "gmail-thread-1"},
        }

    provider._request = fake_request
    result = await provider.create_draft(_account(), _reply())

    assert result.provider_message_id == "msg-2"
    assert result.draft_id == "draft-1"
    assert result.thread_id == "gmail-thread-1"
    assert calls[0]["method"] == "POST"
    assert calls[0]["path"] == "/drafts"
    assert calls[0]["json"]["message"]["threadId"] == "gmail-thread-1"
    message = _decode(calls[0]["json"]["message"]["raw"])
    assert message["To"] == "Daniel <daniel@example.com>"
    assert message.get_content_type() == "text/plain"


async def test_gmail_send_reply_uses_messages_send_api_with_thread_id():
    provider = GmailProvider()
    calls: list[dict] = []

    async def fake_request(method, path, account, *, params=None, json=None):
        calls.append({"method": method, "path": path, "json": json})
        return {"id": "sent-msg-1", "threadId": "gmail-thread-1"}

    provider._request = fake_request
    result = await provider.send_reply(_account(), _reply("html"))

    assert result.provider_message_id == "sent-msg-1"
    assert result.thread_id == "gmail-thread-1"
    assert result.draft_id is None
    assert calls[0]["method"] == "POST"
    assert calls[0]["path"] == "/messages/send"
    assert calls[0]["json"]["threadId"] == "gmail-thread-1"
    message = _decode(calls[0]["json"]["raw"])
    assert message.get_content_type() == "text/html"


async def test_outlook_create_draft_patches_body_and_keeps_draft():
    provider = OutlookProvider()
    calls: list[dict] = []

    async def fake_request(method, path, account, *, params=None, json=None):
        calls.append({"method": method, "path": path, "json": json})
        if path.endswith("/createReply"):
            return {"id": "graph-draft-1", "conversationId": "conv-1"}
        return {"id": "graph-draft-1"}

    provider._request = fake_request
    result = await provider.create_draft(_account(), _reply("html"))

    assert result.provider_message_id == "graph-draft-1"
    assert result.draft_id == "graph-draft-1"
    assert result.thread_id == "conv-1"
    assert calls[0] == {
        "method": "POST",
        "path": "/me/messages/gmail-msg-1/createReply",
        "json": {},
    }
    assert calls[1] == {
        "method": "PATCH",
        "path": "/me/messages/graph-draft-1",
        "json": {"body": {"contentType": "html", "content": "<p>Hi Daniel</p>"}},
    }
    assert len(calls) == 2


async def test_outlook_send_reply_creates_sets_body_and_sends_draft():
    provider = OutlookProvider()
    calls: list[dict] = []

    async def fake_request(method, path, account, *, params=None, json=None):
        calls.append({"method": method, "path": path, "json": json})
        if path.endswith("/createReply"):
            return {"id": "graph-draft-1", "conversationId": "conv-1"}
        return {"id": "graph-draft-1"}

    provider._request = fake_request
    result = await provider.send_reply(_account(), _reply("text"))

    assert result.provider_message_id == "graph-draft-1"
    assert result.draft_id is None
    assert [call["path"] for call in calls] == [
        "/me/messages/gmail-msg-1/createReply",
        "/me/messages/graph-draft-1",
        "/me/messages/graph-draft-1/send",
    ]
    assert calls[1]["json"] == {
        "body": {"contentType": "text", "content": "Hi Daniel"}
    }
    assert calls[2]["json"] == {}
