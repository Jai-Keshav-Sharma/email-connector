import base64
import binascii
import json
import re
import secrets
from datetime import datetime, timedelta, timezone

from bson import ObjectId
from bson.errors import InvalidId
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from app import db

JOB_MAX_ATTEMPTS = 6
JOB_BACKOFF_SECONDS = [30, 120, 600, 3600, 21600]
JOB_LEASE_SECONDS = 600
STATE_TTL = timedelta(minutes=10)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


# --- accounts ---


async def insert_account(account: dict) -> None:
    await db.accounts.insert_one(account)


async def get_account(account_id: str) -> dict | None:
    return await db.accounts.find_one({"account_id": account_id})


async def get_account_by_email(provider: str, email: str) -> dict | None:
    return await db.accounts.find_one(
        {"provider": provider, "email": email.lower()}
    )


async def get_account_by_subscription(subscription_id: str) -> dict | None:
    return await db.accounts.find_one(
        {"watch.subscription_id": subscription_id}
    )


async def update_account(account_id: str, fields: dict) -> None:
    await db.accounts.update_one(
        {"account_id": account_id},
        {"$set": {**fields, "updated_at": utcnow()}},
    )


async def list_accounts() -> list[dict]:
    return await db.accounts.find({}).sort("created_at", 1).to_list(length=None)


async def list_active_accounts() -> list[dict]:
    return await db.accounts.find({"status": "active"}).to_list(length=None)


async def delete_account_data(account_id: str) -> None:
    """Remove an account and the work/state that belongs to it."""
    await db.jobs.delete_many({"account_id": account_id, "active": True})
    await db.messages.delete_many({"account_id": account_id})
    await db.accounts.delete_one({"account_id": account_id})


# --- jobs ---


async def enqueue_job(
    job_type: str, account_id: str, payload: dict | None = None
) -> None:
    """Create a job unless one of the same kind is already pending or running."""
    payload = payload or {}
    timestamp = utcnow()
    document = {
        "job_type": job_type,
        "account_id": account_id,
        "payload": payload,
        "status": "pending",
        "active": True,
        "attempts": 0,
        "run_at": timestamp,
        "lease_until": None,
        "last_error": None,
        "created_at": timestamp,
        "updated_at": timestamp,
    }
    try:
        await db.jobs.update_one(
            {
                "job_type": job_type,
                "account_id": account_id,
                "payload.message_id": payload.get("message_id"),
                "active": True,
            },
            {"$setOnInsert": document},
            upsert=True,
        )
    except DuplicateKeyError:
        pass


async def claim_job() -> dict | None:
    timestamp = utcnow()
    return await db.jobs.find_one_and_update(
        {"status": "pending", "run_at": {"$lte": timestamp}},
        {
            "$set": {
                "status": "running",
                "lease_until": timestamp + timedelta(seconds=JOB_LEASE_SECONDS),
                "updated_at": timestamp,
            },
            "$inc": {"attempts": 1},
        },
        sort=[("run_at", 1)],
        return_document=ReturnDocument.AFTER,
    )


async def complete_job(job_id) -> None:
    await db.jobs.update_one(
        {"_id": job_id},
        {
            "$set": {
                "status": "done",
                "active": False,
                "lease_until": None,
                "updated_at": utcnow(),
            }
        },
    )


async def fail_job(job: dict, error: str, *, permanent: bool) -> None:
    """Fail permanently, or schedule a retry with backoff until attempts run out."""
    timestamp = utcnow()
    attempts = job["attempts"]
    if permanent or attempts >= JOB_MAX_ATTEMPTS:
        update = {
            "status": "failed",
            "active": False,
            "last_error": error,
            "lease_until": None,
        }
    else:
        delay = JOB_BACKOFF_SECONDS[
            min(attempts - 1, len(JOB_BACKOFF_SECONDS) - 1)
        ]
        update = {
            "status": "pending",
            "run_at": timestamp + timedelta(seconds=delay),
            "last_error": error,
            "lease_until": None,
        }
    await db.jobs.update_one(
        {"_id": job["_id"]},
        {"$set": {**update, "updated_at": timestamp}},
    )


async def reap_expired_jobs() -> int:
    """Return jobs whose worker died (expired lease) to the queue."""
    timestamp = utcnow()
    result = await db.jobs.update_many(
        {"status": "running", "lease_until": {"$lt": timestamp}},
        {
            "$set": {
                "status": "pending",
                "run_at": timestamp,
                "lease_until": None,
                "updated_at": timestamp,
            }
        },
    )
    return result.modified_count


# --- messages ---


async def get_message(account_id: str, message_id: str) -> dict | None:
    return await db.messages.find_one(
        {"account_id": account_id, "message_id": message_id}
    )


async def message_exists(account_id: str, message_id: str) -> bool:
    return (
        await db.messages.find_one(
            {"account_id": account_id, "message_id": message_id}, {"_id": 1}
        )
        is not None
    )


async def reserve_message(
    account_id: str, message_id: str, thread_id: str | None
) -> dict:
    """Create the dedupe record if absent and return the stored one."""
    timestamp = utcnow()
    document = {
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
        "created_at": timestamp,
        "updated_at": timestamp,
    }
    try:
        await db.messages.insert_one(document)
    except DuplicateKeyError:
        pass
    return await get_message(account_id, message_id)


async def update_message(
    account_id: str, message_id: str, fields: dict
) -> None:
    await db.messages.update_one(
        {"account_id": account_id, "message_id": message_id},
        {"$set": {**fields, "updated_at": utcnow()}},
    )


def public_message(document: dict) -> dict:
    """Message document without the Mongo id."""
    return {key: value for key, value in document.items() if key != "_id"}


SUMMARY_FIELDS = (
    "account_id",
    "message_id",
    "thread_id",
    "from_address",
    "to",
    "cc",
    "subject",
    "received_at",
    "snippet",
    "status",
    "tags",
    "labels",
    "tagging_run_id",
    "drafting_run_id",
    "reply",
    "error",
    "tagging_endpoint",
    "drafting_endpoint",
    "created_at",
    "updated_at",
)


def message_summary(document: dict) -> dict:
    """Explicit summary shape for list rows; no email bodies."""
    summary = {field: document.get(field) for field in SUMMARY_FIELDS}
    reply = summary.get("reply")
    if isinstance(reply, dict):
        summary["reply"] = {
            key: value for key, value in reply.items() if key != "body"
        }
    return summary


def encode_message_cursor(document: dict) -> str:
    payload = {
        "created_at": document["created_at"].isoformat(),
        "id": str(document["_id"]),
    }
    return base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()


def decode_message_cursor(cursor: str) -> dict | None:
    """Opaque keyset cursor; None when malformed."""
    try:
        payload = json.loads(base64.urlsafe_b64decode(cursor.encode()))
        return {
            "created_at": datetime.fromisoformat(payload["created_at"]),
            "id": ObjectId(payload["id"]),
        }
    except (KeyError, TypeError, ValueError, InvalidId, binascii.Error):
        return None


async def list_messages(
    *,
    account_ids: list[str] | None = None,
    status: str | None = None,
    sender: str | None = None,
    received_after: datetime | None = None,
    received_before: datetime | None = None,
    limit: int = 50,
    cursor: dict | None = None,
) -> list[dict]:
    """Summaries (no bodies) newest first, for admin message lists."""
    query: dict = {}
    if account_ids is not None:
        query["account_id"] = {"$in": account_ids}
    if status:
        query["status"] = status
    if sender:
        query["from_address.email"] = {
            "$regex": re.escape(sender),
            "$options": "i",
        }
    received_range = {}
    if received_after is not None:
        received_range["$gte"] = received_after
    if received_before is not None:
        received_range["$lt"] = received_before
    if received_range:
        query["received_at"] = received_range
    if cursor is not None:
        query["$or"] = [
            {"created_at": {"$lt": cursor["created_at"]}},
            {"created_at": cursor["created_at"], "_id": {"$lt": cursor["id"]}},
        ]
    projection = {"body_text": 0, "body_html": 0, "reply.body": 0}
    return (
        await db.messages.find(query, projection)
        .sort([("created_at", -1), ("_id", -1)])
        .limit(limit)
        .to_list(length=None)
    )


async def list_thread_messages(account_id: str, thread_id: str) -> list[dict]:
    """Full messages (bodies included) in a thread, oldest first."""
    return (
        await db.messages.find({"account_id": account_id, "thread_id": thread_id})
        .sort([("received_at", 1), ("created_at", 1)])
        .to_list(length=None)
    )


# --- sends ---


async def get_send(account_id: str, idempotency_key: str) -> dict | None:
    return await db.sends.find_one(
        {"account_id": account_id, "idempotency_key": idempotency_key}
    )


async def create_send(document: dict) -> bool:
    """Insert a send record; False when the idempotency key already exists."""
    try:
        await db.sends.insert_one(document)
        return True
    except DuplicateKeyError:
        return False


async def update_send(
    account_id: str, idempotency_key: str, fields: dict
) -> None:
    await db.sends.update_one(
        {"account_id": account_id, "idempotency_key": idempotency_key},
        {"$set": {**fields, "updated_at": utcnow()}},
    )


# --- tenant settings ---


async def get_tenant_settings(namespace: str) -> dict | None:
    return await db.tenant_settings.find_one({"namespace": namespace})


async def list_tenant_settings() -> list[dict]:
    return (
        await db.tenant_settings.find({})
        .sort("namespace", 1)
        .to_list(length=None)
    )


async def upsert_tenant_settings(
    namespace: str, tagging_url: str | None, drafting_url: str | None
) -> dict:
    """Full-replace upsert: present fields replace, None clears, omitted stays.

    Callers fetch the current document first and pass the merged values.
    """
    timestamp = utcnow()
    await db.tenant_settings.update_one(
        {"namespace": namespace},
        {
            "$set": {
                "tagging_url": tagging_url,
                "drafting_url": drafting_url,
                "updated_at": timestamp,
            },
            "$setOnInsert": {"namespace": namespace, "created_at": timestamp},
        },
        upsert=True,
    )
    return await get_tenant_settings(namespace)


# --- oauth states ---


async def create_state(state: str, account_id: str) -> None:
    await db.states.insert_one(
        {"state": state, "account_id": account_id, "created_at": utcnow()}
    )


async def consume_state(state: str) -> dict | None:
    document = await db.states.find_one_and_delete({"state": state})
    if document is None:
        return None
    if utcnow() - document["created_at"] > STATE_TTL:
        return None
    return document


def new_state() -> str:
    return secrets.token_urlsafe(32)
