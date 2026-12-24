import copy
from datetime import datetime, timezone

import pytest

from app import store, worker
from app.drafter import DraftingError
from app.models import (
    Address,
    CanonicalEmail,
    DraftResponse,
    EmailMessage,
    Tag,
    TagResponse,
)
from app.providers.base import ProviderError, ReplyResult


def _account(**overrides) -> dict:
    account = {
        "account_id": "acc-1",
        "namespace": "acme-ecom",
        "provider": "gmail",
        "email": "support@acme.com",
        "status": "active",
    }
    account.update(overrides)
    return account


def _message(**overrides) -> EmailMessage:
    data = {
        "message_id": "msg-1",
        "internet_message_id": "<in@example.com>",
        "references": ["<prev@example.com>"],
        "from": {"name": "Daniel", "email": "daniel@example.com"},
        "to": [{"name": "Acme Support", "email": "support@acme.com"}],
        "body_text": "Where is my order 1234?",
    }
    data.update(overrides)
    return EmailMessage(**data)


def _own_reply(**overrides) -> EmailMessage:
    data = {
        "message_id": "own-reply-1",
        "internet_message_id": "<out@example.com>",
        "in_reply_to": "<in@example.com>",
        "from": {"name": "Acme Support", "email": "support@acme.com"},
        "to": [{"name": "Daniel", "email": "daniel@example.com"}],
        "body_text": "Hi Daniel, order shipped.",
        "auto_submitted": "auto-replied",
    }
    data.update(overrides)
    return EmailMessage(**data)


def _canonical(*, messages=None, thread_id="thread-1", subject="Where is my order 1234?"):
    return CanonicalEmail(
        namespace="acme-ecom",
        account_id="acc-1",
        source="gmail",
        mailbox="support@acme.com",
        message_id="msg-1",
        thread_id=thread_id,
        subject=subject,
        messages=messages or [_message()],
    )


def _draft(**overrides) -> DraftResponse:
    data = {
        "run_id": "draft-run",
        "action": "draft",
        "mode": "template",
        "format": "text",
        "template_id": "order_status_reply",
        "body": "Hi Daniel, order shipped.",
        "missing_placeholders": [],
        "fallback_reason": None,
    }
    data.update(overrides)
    return DraftResponse(**data)


def _job() -> dict:
    return {
        "_id": "job-1",
        "job_type": "process_message",
        "account_id": "acc-1",
        "payload": {"message_id": "msg-1", "thread_id": "thread-1"},
        "attempts": 1,
    }


class FakeStore:
    def __init__(
        self, account: dict, message: dict | None = None, tenant_settings=None
    ):
        self.account = account
        self.messages: dict[tuple[str, str], dict] = {}
        self.sends: dict[tuple[str, str], dict] = {}
        self.tenant_settings = tenant_settings
        self.completed_jobs: list = []
        self.failed_jobs: list = []
        if message is not None:
            self.messages[(account["account_id"], message["message_id"])] = message

    async def get_account(self, account_id):
        return self.account if self.account["account_id"] == account_id else None

    async def get_message(self, account_id, message_id):
        document = self.messages.get((account_id, message_id))
        return copy.deepcopy(document) if document is not None else None

    async def get_tenant_settings(self, namespace):
        return self.tenant_settings

    async def reserve_message(self, account_id, message_id, thread_id):
        key = (account_id, message_id)
        if key not in self.messages:
            now = datetime(2026, 12, 18, tzinfo=timezone.utc)
            self.messages[key] = {
                "account_id": account_id,
                "message_id": message_id,
                "thread_id": thread_id,
                "status": "pending",
                "tags": [],
                "labels": [],
                "tagging_run_id": None,
                "drafting_run_id": None,
                "reply": None,
                "error": None,
                "created_at": now,
                "updated_at": now,
            }
        return copy.deepcopy(self.messages[key])

    async def update_message(self, account_id, message_id, fields):
        key = (account_id, message_id)
        if key not in self.messages:
            self.messages[key] = {"account_id": account_id, "message_id": message_id}
        self.messages[key].update(fields)

    async def get_send(self, account_id, idempotency_key):
        document = self.sends.get((account_id, idempotency_key))
        return copy.deepcopy(document) if document is not None else None

    async def create_send(self, document):
        key = (document["account_id"], document["idempotency_key"])
        if key in self.sends:
            return False
        self.sends[key] = copy.deepcopy(document)
        return True

    async def update_send(self, account_id, idempotency_key, fields):
        key = (account_id, idempotency_key)
        if key not in self.sends:
            self.sends[key] = {
                "account_id": account_id,
                "idempotency_key": idempotency_key,
            }
        self.sends[key].update(fields)

    async def complete_job(self, job_id):
        self.completed_jobs.append(job_id)

    async def fail_job(self, job, error, *, permanent):
        self.failed_jobs.append((job["_id"], error, permanent))


class FakeProvider:
    def __init__(self, canonical: CanonicalEmail):
        self.canonical = canonical
        self.labels_calls: list[list[str]] = []
        self.draft_calls = []
        self.send_calls = []
        self.reply_error: Exception | None = None
        self.fetch_error: Exception | None = None

    async def fetch_thread(self, account, message_id, thread_id):
        if self.fetch_error is not None:
            raise self.fetch_error
        return self.canonical

    async def apply_labels(self, account, message_id, tags):
        self.labels_calls.append(list(tags))
        return list(tags)

    async def create_draft(self, account, reply):
        if self.reply_error is not None:
            raise self.reply_error
        self.draft_calls.append(reply)
        return ReplyResult(
            provider_message_id="draft-msg-1",
            thread_id=reply.thread_id,
            draft_id="draft-1",
        )

    async def send_reply(self, account, reply):
        if self.reply_error is not None:
            raise self.reply_error
        self.send_calls.append(reply)
        return ReplyResult(
            provider_message_id="sent-msg-1",
            thread_id=reply.thread_id,
        )


def _patch_store(monkeypatch, fake: FakeStore) -> None:
    for name in (
        "get_account",
        "get_message",
        "get_tenant_settings",
        "reserve_message",
        "update_message",
        "get_send",
        "create_send",
        "update_send",
        "complete_job",
        "fail_job",
    ):
        monkeypatch.setattr(store, name, getattr(fake, name))


def _setup(
    monkeypatch,
    *,
    canonical: CanonicalEmail | None = None,
    draft_response=None,
    message: dict | None = None,
    tenant_settings=None,
    account_overrides: dict | None = None,
):
    fake_store = FakeStore(
        _account(**(account_overrides or {})),
        message,
        tenant_settings=tenant_settings,
    )
    _patch_store(monkeypatch, fake_store)
    provider = FakeProvider(canonical or _canonical())
    monkeypatch.setattr(worker, "get_provider", lambda name: provider)
    calls = {"tag": [], "draft": []}

    async def fake_tag(email, *, url=None):
        calls["tag"].append({"email": email, "url": url})
        return TagResponse(
            run_id="tag-run", tags=[Tag(tag="product_issue", confidence=0.95)]
        )

    async def fake_draft(email, tags, *, url=None):
        calls["draft"].append({"email": email, "tags": tags, "url": url})
        response = draft_response
        if isinstance(response, list):
            index = min(len(calls["draft"]) - 1, len(response) - 1)
            response = response[index]
        if isinstance(response, Exception):
            raise response
        return response if response is not None else _draft()

    monkeypatch.setattr(worker, "tag_email", fake_tag)
    monkeypatch.setattr(worker, "draft_email", fake_draft)
    return worker.Worker(), fake_store, provider, calls


async def test_process_message_routes_via_tenant_endpoint_overrides(monkeypatch):
    instance, fake_store, provider, calls = _setup(
        monkeypatch,
        tenant_settings={
            "namespace": "acme-ecom",
            "tagging_url": "https://custom-tag.example/v1/tag",
            "drafting_url": "https://custom-draft.example/v1/draft",
        },
    )

    await instance._process_message(_job())

    assert calls["tag"][0]["url"] == "https://custom-tag.example/v1/tag"
    assert calls["draft"][0]["url"] == "https://custom-draft.example/v1/draft"
    message = fake_store.messages[("acc-1", "msg-1")]
    assert message["tagging_endpoint"] == "https://custom-tag.example/v1/tag"
    assert message["drafting_endpoint"] == "https://custom-draft.example/v1/draft"


async def test_process_message_skips_terminal_when_tagging_disabled(monkeypatch):
    instance, fake_store, provider, calls = _setup(
        monkeypatch, account_overrides={"tagging_enabled": False}
    )

    await instance._run(_job())

    assert calls["tag"] == []
    assert calls["draft"] == []
    assert provider.labels_calls == []
    message = fake_store.messages[("acc-1", "msg-1")]
    assert message["status"] == "skipped"
    assert "Tagging is disabled" in message["error"]
    assert fake_store.completed_jobs == ["job-1"]


async def test_process_message_skips_terminal_when_drafting_disabled(monkeypatch):
    instance, fake_store, provider, calls = _setup(
        monkeypatch, account_overrides={"drafting_enabled": False}
    )

    await instance._run(_job())

    assert calls["tag"] != []
    assert calls["draft"] == []
    assert provider.labels_calls == [["product_issue"]]
    message = fake_store.messages[("acc-1", "msg-1")]
    assert message["status"] == "skipped"
    assert "Drafting is disabled" in message["error"]
    assert fake_store.completed_jobs == ["job-1"]


async def test_process_message_tags_labels_drafts_and_records_send(monkeypatch):
    instance, fake_store, provider, calls = _setup(monkeypatch)

    await instance._process_message(_job())

    assert len(calls["tag"]) == 1
    assert provider.labels_calls == [["product_issue"]]
    assert len(calls["draft"]) == 1
    assert calls["draft"][0]["tags"] == [Tag(tag="product_issue", confidence=0.95)]
    assert len(provider.draft_calls) == 1
    reply = provider.draft_calls[0]
    assert reply.message_id == "msg-1"
    assert reply.thread_id == "thread-1"
    assert reply.recipient == Address(name="Daniel", email="daniel@example.com")
    assert reply.subject == "Re: Where is my order 1234?"
    assert reply.in_reply_to == "<in@example.com>"
    assert reply.references == ["<prev@example.com>", "<in@example.com>"]
    assert reply.body == "Hi Daniel, order shipped."
    assert reply.body_format == "text"

    message = fake_store.messages[("acc-1", "msg-1")]
    assert message["status"] == "drafted"
    assert message["labels"] == ["product_issue"]
    assert message["tagging_run_id"] == "tag-run"
    assert message["error"] is None
    assert message["reply"]["run_id"] == "draft-run"
    assert message["reply"]["provider_message_id"] == "draft-msg-1"
    assert message["reply"]["draft_id"] == "draft-1"
    assert message["reply"]["template_id"] == "order_status_reply"

    send = fake_store.sends[("acc-1", "draft-run")]
    assert send["status"] == "drafted"
    assert send["action"] == "draft"
    assert send["provider_message_id"] == "draft-msg-1"
    assert send["draft_id"] == "draft-1"
    assert send["in_reply_to"] == "<in@example.com>"


async def test_process_message_sends_reply_when_action_send(monkeypatch):
    response = _draft(
        action="send",
        format="html",
        body="<p>Hi Daniel, order shipped.</p>",
        template_id="product_inquiry_reply",
    )
    instance, fake_store, provider, _ = _setup(
        monkeypatch, draft_response=response
    )

    await instance._process_message(_job())

    assert provider.draft_calls == []
    assert len(provider.send_calls) == 1
    assert provider.send_calls[0].body_format == "html"
    message = fake_store.messages[("acc-1", "msg-1")]
    assert message["status"] == "sent"
    assert message["reply"]["provider_message_id"] == "sent-msg-1"
    assert message["reply"]["draft_id"] is None
    send = fake_store.sends[("acc-1", "draft-run")]
    assert send["status"] == "sent"
    assert send["action"] == "send"


async def test_process_message_action_none_skips_provider(monkeypatch):
    response = _draft(
        action="none",
        mode="none",
        format="text",
        template_id=None,
        body=None,
        fallback_reason=None,
    )
    instance, fake_store, provider, _ = _setup(
        monkeypatch, draft_response=response
    )

    await instance._process_message(_job())

    assert provider.draft_calls == []
    assert provider.send_calls == []
    message = fake_store.messages[("acc-1", "msg-1")]
    assert message["status"] == "no_reply"
    assert message["reply"]["action"] == "none"
    assert fake_store.sends == {}
    assert provider.labels_calls == [["product_issue"]]


@pytest.mark.parametrize(
    "overrides,expected_reason",
    [
        ({"auto_submitted": "auto-replied"}, "automated"),
        ({"auto_submitted": "auto-generated"}, "automated"),
        ({"precedence": "bulk"}, "bulk"),
        ({"precedence": "list"}, "bulk"),
        ({"list_id": "<list@example.com>"}, "mailing_list"),
        (
            {"reply_to": [{"name": "Acme", "email": "support@acme.com"}]},
            "self",
        ),
    ],
)
async def test_process_message_gates_automated_bulk_and_self_replies(
    monkeypatch, overrides, expected_reason
):
    canonical = _canonical(messages=[_message(**overrides)])
    instance, fake_store, provider, calls = _setup(
        monkeypatch, canonical=canonical
    )

    await instance._process_message(_job())

    assert calls["draft"] == []
    assert provider.draft_calls == []
    assert provider.send_calls == []
    assert provider.labels_calls == [["product_issue"]]
    message = fake_store.messages[("acc-1", "msg-1")]
    assert message["status"] == "no_reply"
    assert message["reply"] == {
        "action": "none",
        "skipped_reason": expected_reason,
    }
    assert fake_store.sends == {}


async def test_process_message_skips_reply_when_thread_unknown(monkeypatch):
    canonical = _canonical(thread_id=None)
    instance, fake_store, provider, calls = _setup(
        monkeypatch, canonical=canonical
    )

    await instance._process_message(_job())

    assert calls["draft"] == []
    assert provider.draft_calls == []
    message = fake_store.messages[("acc-1", "msg-1")]
    assert message["status"] == "no_reply"
    assert message["reply"] == {
        "action": "none",
        "skipped_reason": "thread_unknown",
    }


@pytest.mark.parametrize("status", ["drafted", "sent", "no_reply", "skipped"])
async def test_process_message_returns_early_for_terminal_statuses(
    monkeypatch, status
):
    message = {
        "account_id": "acc-1",
        "message_id": "msg-1",
        "status": status,
        "tags": [],
        "labels": [],
        "tagging_run_id": "tag-run",
        "reply": None,
        "error": None,
    }
    instance, fake_store, provider, calls = _setup(monkeypatch, message=message)
    provider.fetch_error = AssertionError("fetch should not run")

    await instance._process_message(_job())

    assert calls["tag"] == []
    assert calls["draft"] == []
    assert fake_store.messages[("acc-1", "msg-1")]["status"] == status


async def test_process_message_reuses_stored_reply_and_send_idempotency_key(
    monkeypatch,
):
    stored_reply = _draft(action="send").model_dump(mode="json")
    message = {
        "account_id": "acc-1",
        "message_id": "msg-1",
        "status": "failed",
        "tags": [{"tag": "product_issue", "confidence": 0.95}],
        "labels": [],
            "tagging_run_id": "tag-run",
        "reply": stored_reply,
        "error": "prior failure",
    }
    instance, fake_store, provider, calls = _setup(
        monkeypatch, message=message
    )
    fake_store.sends[("acc-1", "draft-run")] = {
        "send_id": "send-1",
        "account_id": "acc-1",
        "idempotency_key": "draft-run",
        "status": "sent",
        "provider_message_id": "prior-sent-msg",
        "thread_id": "thread-1",
        "draft_id": None,
    }
    provider.reply_error = AssertionError("reply should not be sent twice")

    await instance._process_message(_job())

    assert calls["tag"] == []
    assert calls["draft"] == []
    assert provider.send_calls == []
    assert provider.draft_calls == []
    current = fake_store.messages[("acc-1", "msg-1")]
    assert current["status"] == "sent"
    assert current["reply"]["provider_message_id"] == "prior-sent-msg"
    assert current["error"] is None


async def test_process_message_detects_existing_auto_reply_in_thread(
    monkeypatch,
):
    canonical = _canonical(messages=[_message(), _own_reply()])
    stored_reply = _draft(action="send").model_dump(mode="json")
    message = {
        "account_id": "acc-1",
        "message_id": "msg-1",
        "status": "failed",
        "tags": [{"tag": "product_issue", "confidence": 0.95}],
        "labels": [],
            "tagging_run_id": "tag-run",
        "reply": stored_reply,
        "error": "crash after send",
    }
    instance, fake_store, provider, _ = _setup(
        monkeypatch, canonical=canonical, message=message
    )
    provider.reply_error = AssertionError("must not send a duplicate")

    await instance._process_message(_job())

    assert provider.send_calls == []
    current = fake_store.messages[("acc-1", "msg-1")]
    assert current["status"] == "sent"
    assert current["reply"]["provider_message_id"] == "own-reply-1"
    send = fake_store.sends[("acc-1", "draft-run")]
    assert send["status"] == "sent"
    assert send["provider_message_id"] == "own-reply-1"


async def test_process_message_reuses_tags_when_retrying(monkeypatch):
    message = {
        "account_id": "acc-1",
        "message_id": "msg-1",
        "status": "failed",
        "tags": [{"tag": "product_issue", "confidence": 0.95}],
        "labels": [],
            "tagging_run_id": "tag-run",
        "reply": None,
        "error": "drafter down",
    }
    instance, fake_store, provider, calls = _setup(
        monkeypatch, message=message
    )

    await instance._process_message(_job())

    assert calls["tag"] == []
    assert len(calls["draft"]) == 1
    assert fake_store.messages[("acc-1", "msg-1")]["status"] == "drafted"


async def test_worker_run_records_drafting_failure_and_retries(monkeypatch):
    failure = DraftingError(
        "Drafting service error 502: drafting_failed: Drafting failed",
        transient=True,
    )
    instance, fake_store, provider, calls = _setup(
        monkeypatch, draft_response=[failure, _draft()]
    )

    await instance._run(_job())

    assert len(fake_store.failed_jobs) == 1
    job_id, error, permanent = fake_store.failed_jobs[0]
    assert job_id == "job-1"
    assert "502" in error
    assert permanent is False
    assert fake_store.completed_jobs == []
    message = fake_store.messages[("acc-1", "msg-1")]
    assert message["status"] == "failed"
    assert "502" in message["error"]
    assert message["tagging_run_id"] == "tag-run"

    await instance._run(_job())

    assert len(fake_store.failed_jobs) == 1
    assert fake_store.completed_jobs == ["job-1"]
    assert len(calls["tag"]) == 1
    assert len(calls["draft"]) == 2
    assert fake_store.messages[("acc-1", "msg-1")]["status"] == "drafted"


async def test_worker_run_marks_permanent_drafting_error(monkeypatch):
    failure = DraftingError(
        "Drafting service rejected the email (404): tenant_not_found: Missing",
        transient=False,
    )
    instance, fake_store, _, _ = _setup(monkeypatch, draft_response=failure)

    await instance._run(_job())

    assert len(fake_store.failed_jobs) == 1
    _, error, permanent = fake_store.failed_jobs[0]
    assert "tenant_not_found" in error
    assert permanent is True
    assert fake_store.messages[("acc-1", "msg-1")]["status"] == "failed"


async def test_provider_reply_failure_then_retry_succeeds_once(monkeypatch):
    response = _draft(action="send")
    instance, fake_store, provider, calls = _setup(
        monkeypatch, draft_response=response
    )
    provider.reply_error = ProviderError(
        "Gmail POST /messages/send failed: 503 unavailable",
        transient=True,
        status=503,
    )

    await instance._run(_job())

    assert len(fake_store.failed_jobs) == 1
    assert fake_store.failed_jobs[0][2] is False
    message = fake_store.messages[("acc-1", "msg-1")]
    assert message["status"] == "failed"
    assert message["reply"]["run_id"] == "draft-run"
    send = fake_store.sends[("acc-1", "draft-run")]
    assert send["status"] == "failed"
    assert "503" in send["error"]

    provider.reply_error = None
    await instance._run(_job())

    assert fake_store.completed_jobs == ["job-1"]
    assert len(calls["draft"]) == 1
    assert len(provider.send_calls) == 1
    assert fake_store.messages[("acc-1", "msg-1")]["status"] == "sent"
    send = fake_store.sends[("acc-1", "draft-run")]
    assert send["status"] == "sent"
    assert send["provider_message_id"] == "sent-msg-1"


async def test_worker_run_skips_own_mail_and_completes_job(monkeypatch):
    own = _message(
        **{"from": {"name": "Acme Support", "email": "support@acme.com"}}
    )
    canonical = _canonical(messages=[own])
    instance, fake_store, provider, calls = _setup(
        monkeypatch, canonical=canonical
    )

    await instance._run(_job())

    assert calls["tag"] == []
    assert calls["draft"] == []
    assert provider.labels_calls == []
    assert fake_store.completed_jobs == ["job-1"]
    assert fake_store.failed_jobs == []
    message = fake_store.messages[("acc-1", "msg-1")]
    assert message["status"] == "skipped"
    assert message["error"] == "Message was sent by the mailbox itself"


def test_reply_subject_variants():
    assert worker._reply_subject("") == "Re:"
    assert worker._reply_subject("Order 1234") == "Re: Order 1234"
    assert worker._reply_subject("Re: Order 1234") == "Re: Order 1234"
    assert worker._reply_subject("RE: Order 1234") == "RE: Order 1234"


def test_reply_references_append_only_missing_message_id():
    current = _message(
        internet_message_id="<in@example.com>",
        references=["<prev@example.com>"],
    )
    assert worker._reply_references(current) == [
        "<prev@example.com>",
        "<in@example.com>",
    ]

    current = _message(
        internet_message_id=None,
        references=["<prev@example.com>"],
    )
    assert worker._reply_references(current) == ["<prev@example.com>"]

    current = _message(
        internet_message_id="<in@example.com>",
        references=["<in@example.com>"],
    )
    assert worker._reply_references(current) == ["<in@example.com>"]
