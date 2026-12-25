import base64
import copy
import json
from datetime import datetime, timezone

import httpx
import pytest
from bson import ObjectId

from app import connections, store, db
from app.main import app
from app.settings import settings


@pytest.fixture()
async def admin_client(monkeypatch):
    monkeypatch.setattr(settings, "admin_api_key", "test-admin-key")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test"
    ) as client:
        client.headers["X-API-Key"] = settings.admin_api_key
        yield client


def _account(account_id: str, namespace: str) -> dict:
    return {
        "account_id": account_id,
        "namespace": namespace,
        "provider": "gmail",
        "email": f"{namespace}@mail.com",
        "status": "active",
    }


def _message(account_id: str, message_id: str, *, status="sent") -> dict:
    timestamp = datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc)
    return {
        "_id": ObjectId("6b2d00000000000000000001"),
        "account_id": account_id,
        "message_id": message_id,
        "thread_id": "thread-1",
        "from_address": {"name": "Daniel", "email": "daniel@example.com"},
        "to": [],
        "cc": [],
        "subject": "Where is my order?",
        "received_at": timestamp,
        "body_text": "Hi, where is my order?",
        "body_html": None,
        "snippet": "Hi, where is my order?",
        "status": status,
        "tags": [{"tag": "product_issue", "confidence": 0.9}],
        "labels": ["product_issue"],
        "tagging_run_id": "tag-run",
        "drafting_run_id": "draft-run",
        "reply": {"action": "send", "body": "It shipped!"},
        "error": None,
        "tagging_endpoint": "http://localhost:8000/v1/tag",
        "drafting_endpoint": "http://localhost:8002/v1/draft",
        "created_at": timestamp,
        "updated_at": timestamp,
    }


def _use_store(monkeypatch, messages: list[dict], accounts: list[dict]):
    async def fake_list_messages(**kwargs):
        captured["kwargs"] = kwargs
        return messages

    async def fake_list_accounts():
        return accounts

    async def fake_get_message(account_id, message_id):
        for document in messages:
            if (
                document["account_id"] == account_id
                and document["message_id"] == message_id
            ):
                return document
        return None

    async def fake_list_thread(account_id, thread_id):
        return [
            document
            for document in messages
            if document["account_id"] == account_id
            and document.get("thread_id") == thread_id
        ]

    monkeypatch.setattr(store, "list_messages", fake_list_messages)
    monkeypatch.setattr(connections, "list_accounts", fake_list_accounts)
    monkeypatch.setattr(store, "get_message", fake_get_message)
    monkeypatch.setattr(store, "list_thread_messages", fake_list_thread)


captured: dict = {}


async def test_list_messages_returns_summaries_without_bodies(
    admin_client, monkeypatch
):
    _use_store(
        monkeypatch,
        [_message("acc-1", "msg-1")],
        [_account("acc-1", "acme-ecom")],
    )

    response = await admin_client.get("/admin/messages")

    assert response.status_code == 200
    body = response.json()
    assert body["next_cursor"] is None
    item = body["messages"][0]
    assert item["message_id"] == "msg-1"
    assert item["namespace"] == "acme-ecom"
    assert item["provider"] == "gmail"
    assert item["mailbox"] == "acme-ecom@mail.com"
    assert item["snippet"] == "Hi, where is my order?"
    assert item["tagging_run_id"] == "tag-run"
    assert item["reply"]["action"] == "send"
    assert "body_text" not in item
    assert "body_html" not in item
    assert "body" not in item["reply"]


async def test_list_messages_passes_filters(admin_client, monkeypatch):
    _use_store(monkeypatch, [], [_account("acc-1", "acme-ecom")])

    response = await admin_client.get(
        "/admin/messages",
        params={
            "namespace": "acme-ecom",
            "status": "sent",
            "from": "daniel@example.com",
            "limit": 25,
        },
    )

    assert response.status_code == 200
    kwargs = captured["kwargs"]
    assert kwargs["account_ids"] == ["acc-1"]
    assert kwargs["status"] == "sent"
    assert kwargs["sender"] == "daniel@example.com"
    assert kwargs["limit"] == 25


async def test_list_messages_unknown_namespace_returns_empty(
    admin_client, monkeypatch
):
    _use_store(monkeypatch, [], [_account("acc-1", "acme-ecom")])

    response = await admin_client.get("/admin/messages", params={"namespace": "ghost"})

    assert response.status_code == 200
    assert response.json() == {"messages": [], "next_cursor": None}


async def test_list_messages_cursor_round_trip(admin_client, monkeypatch):
    document = _message("acc-1", "msg-1")
    _use_store(monkeypatch, [document], [_account("acc-1", "acme-ecom")])

    first = await admin_client.get("/admin/messages", params={"limit": 1})
    cursor = first.json()["next_cursor"]
    assert cursor is not None

    second = await admin_client.get("/admin/messages", params={"cursor": cursor})
    assert second.status_code == 200
    assert captured["kwargs"]["cursor"]["created_at"].year == 2026


async def test_list_messages_rejects_invalid_cursor(admin_client, monkeypatch):
    _use_store(monkeypatch, [], [_account("acc-1", "acme-ecom")])

    response = await admin_client.get(
        "/admin/messages", params={"cursor": "garbage!"}
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "bad_request"


async def test_message_get_returns_full_body(admin_client, monkeypatch):
    _use_store(
        monkeypatch,
        [_message("acc-1", "msg-1")],
        [_account("acc-1", "acme-ecom")],
    )

    response = await admin_client.post(
        "/admin/message/get", json={"account_id": "acc-1", "message_id": "msg-1"}
    )

    assert response.status_code == 200
    body = response.json()
    assert body["body_text"] == "Hi, where is my order?"
    assert "reply" in body


async def test_message_get_unknown_returns_404(admin_client, monkeypatch):
    _use_store(monkeypatch, [], [_account("acc-1", "acme-ecom")])

    response = await admin_client.post(
        "/admin/message/get", json={"account_id": "acc-1", "message_id": "missing"}
    )

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "message_not_found"


async def test_thread_get_returns_thread_messages(admin_client, monkeypatch):
    older = _message("acc-1", "msg-1")
    newer = _message("acc-1", "msg-2")
    newer["_id"] = ObjectId("6b2d00000000000000000002")
    newer["received_at"] = datetime(2026, 12, 18, 11, 0, tzinfo=timezone.utc)
    _use_store(
        monkeypatch,
        [newer, older],
        [_account("acc-1", "acme-ecom")],
    )

    response = await admin_client.post(
        "/admin/thread/get", json={"account_id": "acc-1", "thread_id": "thread-1"}
    )

    assert response.status_code == 200
    items = response.json()["messages"]
    assert {item["message_id"] for item in items} == {"msg-1", "msg-2"}
    assert items[0]["body_text"] == "Hi, where is my order?"


async def test_thread_get_unknown_returns_404(admin_client, monkeypatch):
    _use_store(monkeypatch, [], [_account("acc-1", "acme-ecom")])

    response = await admin_client.post(
        "/admin/thread/get", json={"account_id": "acc-1", "thread_id": "nope"}
    )

    assert response.status_code == 404


async def test_cursor_codec_rejects_garbage():
    assert store.decode_message_cursor("not-a-cursor") is None
    encoded = base64.urlsafe_b64encode(json.dumps({"x": 1}).encode()).decode()
    assert store.decode_message_cursor(encoded) is None


class FakeCollection:
    """Minimal async Mongo collection honoring find/filter/sort/limit/projection."""

    def __init__(self, documents):
        self._documents = documents
        self._query: dict = {}
        self._projection: dict | None = None
        self._sort: list | None = None
        self._limit: int | None = None

    def find(self, query, projection=None):
        clone = FakeCollection(self._documents)
        clone._query = query
        clone._projection = projection
        return clone

    def sort(self, keys):
        self._sort = keys
        return self

    def limit(self, count):
        self._limit = count
        return self

    async def to_list(self, length=None):
        documents = copy.deepcopy(self._documents)
        documents = [document for document in documents if _matches(document, self._query)]
        if self._sort:
            for field, direction in reversed(self._sort):
                documents.sort(key=lambda doc: doc.get(field), reverse=direction < 0)
        if self._limit is not None:
            documents = documents[: self._limit]
        if self._projection:
            documents = [_project(document, self._projection) for document in documents]
        return documents


def _matches(document: dict, query: dict) -> bool:
    for key, condition in query.items():
        if key == "$or":
            if not any(_matches(document, branch) for branch in condition):
                return False
            continue
        value = document.get(key)
        if isinstance(condition, dict):
            for operator, operand in condition.items():
                if operator == "$in":
                    if value not in operand:
                        return False
                elif operator == "$lt" and not value < operand:
                    return False
                elif operator == "$gte" and not value >= operand:
                    return False
                elif operator == "$regex":
                    import re as re_module

                    if not re_module.search(operand, value or "", re_module.I):
                        return False
        elif value != condition:
            return False
    return True


def _project(document: dict, projection: dict) -> dict:
    result = copy.deepcopy(document)
    for key, included in projection.items():
        if included:
            continue
        parts = key.split(".")
        target: object = result
        for part in parts[:-1]:
            if not isinstance(target, dict) or part not in target:
                target = None
                break
            target = target[part]
        if isinstance(target, dict):
            target.pop(parts[-1], None)
    return result


def _oid(number: int) -> ObjectId:
    return ObjectId(f"{number:024x}")


async def test_store_list_thread_messages_sorts_oldest_first(monkeypatch):
    later = _message("acc-1", "msg-2")
    later["_id"] = _oid(2)
    later["received_at"] = datetime(2026, 12, 18, 11, 0, tzinfo=timezone.utc)
    earlier = _message("acc-1", "msg-1")
    earlier["_id"] = _oid(1)
    monkeypatch.setattr(db, "messages", FakeCollection([later, earlier]))

    documents = await store.list_thread_messages("acc-1", "thread-1")

    assert [document["message_id"] for document in documents] == ["msg-1", "msg-2"]
    assert documents[0]["body_text"] == "Hi, where is my order?"


async def test_store_list_messages_sorts_newest_first_and_projects_bodies(
    monkeypatch,
):
    older = _message("acc-1", "msg-1")
    older["_id"] = _oid(1)
    older["created_at"] = datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc)
    newer = _message("acc-1", "msg-2")
    newer["_id"] = _oid(2)
    monkeypatch.setattr(db, "messages", FakeCollection([older, newer]))

    documents = await store.list_messages(limit=10)

    assert [document["message_id"] for document in documents] == ["msg-2", "msg-1"]
    for document in documents:
        assert "body_text" not in document
        assert "body_html" not in document
        assert "body" not in document["reply"]


async def test_store_list_messages_applies_filters_and_limit(monkeypatch):
    older = _message("acc-1", "msg-1")
    older["_id"] = _oid(1)
    older["status"] = "failed"
    newer = _message("acc-1", "msg-2")
    newer["_id"] = _oid(2)
    other_account = _message("acc-2", "msg-3")
    other_account["_id"] = _oid(3)
    other_account["created_at"] = datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(
        db, "messages", FakeCollection([older, newer, other_account])
    )

    documents = await store.list_messages(
        account_ids=["acc-1"], status="sent", limit=1
    )

    assert [document["message_id"] for document in documents] == ["msg-2"]
