import asyncio
import base64
import binascii
import json
import logging
import secrets
from datetime import datetime
from html import escape

import requests
from fastapi import APIRouter, Query, Request, Security
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    Response,
)
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import Request as GoogleRequest
from google.oauth2 import id_token

from app import connections, store
from app.auth import require_admin_key
from app.errors import api_error
from app.models import (
    AccountIdRequest,
    AccountRequest,
    AccountTogglesRequest,
    MessageGetRequest,
    TenantSettingsRequest,
    ThreadGetRequest,
)
from app.providers.base import ProviderNotConfigured
from app.settings import settings

logger = logging.getLogger("app")

public_router = APIRouter(tags=["public"])
admin_router = APIRouter(
    prefix="/admin",
    tags=["admin"],
    dependencies=[Security(require_admin_key)],
)


@public_router.get("/health", tags=["ops"])
async def health() -> dict[str, str]:
    """Liveness probe: the process is up and serving requests."""
    return {"status": "ok"}


# --- admin ---


@admin_router.post("/accounts")
async def connect_account(payload: AccountRequest) -> dict:
    """Start connecting a mailbox; open auth_url in a browser to finish."""
    try:
        return await connections.begin_connection(
            payload.namespace, payload.provider
        )
    except ProviderNotConfigured as exc:
        raise api_error(400, "provider_not_configured", str(exc)) from exc


@admin_router.get("/accounts")
async def list_accounts() -> list[dict]:
    """List connected mailboxes without credentials."""
    return await connections.list_accounts()


@admin_router.post("/account/delete")
async def delete_account(payload: AccountIdRequest) -> dict:
    """Stop notifications and delete an account."""
    if not await connections.disconnect_account(payload.account_id):
        raise api_error(
            404, "account_not_found", f"Account {payload.account_id!r} not found"
        )
    return {"account_id": payload.account_id, "deleted": True}


@admin_router.post("/account/sync")
async def sync_account(payload: AccountIdRequest) -> dict:
    """Queue an immediate sync for an account."""
    try:
        found = await connections.request_sync(payload.account_id)
    except connections.AccountNotActive as exc:
        raise api_error(400, "account_not_active", str(exc)) from exc
    if not found:
        raise api_error(
            404, "account_not_found", f"Account {payload.account_id!r} not found"
        )
    return {"account_id": payload.account_id, "queued": True}


@admin_router.post("/account/toggles")
async def set_account_toggles(payload: AccountTogglesRequest) -> dict:
    """Update per-mailbox tagging/drafting toggles; changes apply to queued mail."""
    if payload.tagging_enabled is None and payload.drafting_enabled is None:
        raise api_error(
            400, "bad_request", "Set tagging_enabled or drafting_enabled"
        )
    account = await store.get_account(payload.account_id)
    if account is None:
        raise api_error(
            404,
            "account_not_found",
            f"Account {payload.account_id!r} not found",
        )
    fields = {
        key: value
        for key, value in (
            ("tagging_enabled", payload.tagging_enabled),
            ("drafting_enabled", payload.drafting_enabled),
        )
        if value is not None
    }
    await store.update_account(payload.account_id, fields)
    return {
        "account_id": payload.account_id,
        "tagging_enabled": account.get("tagging_enabled", True)
        if "tagging_enabled" not in fields
        else fields["tagging_enabled"],
        "drafting_enabled": account.get("drafting_enabled", True)
        if "drafting_enabled" not in fields
        else fields["drafting_enabled"],
    }


# --- message reads ---


@admin_router.get("/messages")
async def list_messages(
    namespace: str | None = Query(default=None),
    account_id: str | None = Query(default=None),
    status: str | None = Query(default=None),
    from_: str | None = Query(default=None, alias="from"),
    received_after: datetime | None = Query(default=None),
    received_before: datetime | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    cursor: str | None = Query(default=None),
) -> dict:
    """Paginated message summaries (no bodies), newest first."""
    account_ids: list[str] | None = None
    if namespace is not None:
        account_ids = [
            account["account_id"]
            for account in await connections.list_accounts()
            if account["namespace"] == namespace
        ]
        if not account_ids:
            return {"messages": [], "next_cursor": None}
    if account_id is not None:
        if account_ids is None:
            account_ids = [account_id]
        else:
            account_ids = [id_ for id_ in account_ids if id_ == account_id]

    cursor_doc = None
    if cursor:
        cursor_doc = store.decode_message_cursor(cursor)
        if cursor_doc is None:
            raise api_error(400, "bad_request", "Invalid cursor")

    documents = await store.list_messages(
        account_ids=account_ids,
        status=status,
        sender=from_,
        received_after=received_after,
        received_before=received_before,
        limit=limit,
        cursor=cursor_doc,
    )

    accounts = {
        account["account_id"]: account
        for account in await connections.list_accounts()
    }
    items = []
    for document in documents:
        account = accounts.get(document["account_id"], {})
        items.append(
            {
                **store.message_summary(document),
                "namespace": account.get("namespace"),
                "provider": account.get("provider"),
                "mailbox": account.get("email"),
            }
        )

    next_cursor = (
        store.encode_message_cursor(documents[-1])
        if len(documents) == limit
        else None
    )
    return {"messages": items, "next_cursor": next_cursor}


@admin_router.post("/message/get")
async def get_message(payload: MessageGetRequest) -> dict:
    """Full message including body_text and body_html."""
    document = await store.get_message(payload.account_id, payload.message_id)
    if document is None:
        raise api_error(404, "message_not_found", "Message not found")
    return store.public_message(document)


@admin_router.post("/thread/get")
async def get_thread(payload: ThreadGetRequest) -> dict:
    """All messages in a thread with bodies, oldest first."""
    documents = await store.list_thread_messages(
        payload.account_id, payload.thread_id
    )
    if not documents:
        raise api_error(404, "message_not_found", "Thread not found")
    return {
        "messages": [store.public_message(document) for document in documents]
    }


# --- tenant settings ---


def _settings_view(document: dict) -> dict:
    return {
        "namespace": document["namespace"],
        "tagging_url": document.get("tagging_url"),
        "drafting_url": document.get("drafting_url"),
        "updated_at": document.get("updated_at"),
    }


@admin_router.get("/tenant-settings")
async def list_tenant_settings() -> list[dict]:
    """List per-tenant endpoint overrides."""
    return [_settings_view(doc) for doc in await store.list_tenant_settings()]


@admin_router.post("/tenant-settings")
async def upsert_tenant_settings(payload: TenantSettingsRequest) -> dict:
    """Replace or clear per-tenant endpoint overrides."""
    current = await store.get_tenant_settings(payload.namespace)
    fields_set = payload.model_fields_set
    tagging_url = (
        payload.tagging_url
        if "tagging_url" in fields_set
        else (current or {}).get("tagging_url")
    )
    drafting_url = (
        payload.drafting_url
        if "drafting_url" in fields_set
        else (current or {}).get("drafting_url")
    )
    document = await store.upsert_tenant_settings(
        payload.namespace, tagging_url, drafting_url
    )
    return _settings_view(document)


# --- oauth callback ---


@public_router.get("/oauth/{provider}/callback")
async def oauth_callback(
    provider: str,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
) -> HTMLResponse:
    if provider not in ("gmail", "outlook"):
        raise api_error(404, "not_found", "Unknown provider")
    if error:
        raise api_error(
            400, "oauth_denied", f"Authorization was not granted: {error}"
        )
    if not code or not state:
        raise api_error(400, "bad_request", "Missing code or state")

    try:
        account = await connections.complete_connection(provider, code, state)
    except connections.InvalidState as exc:
        raise api_error(400, "invalid_state", str(exc)) from exc
    except connections.ConnectionFailed as exc:
        raise api_error(502, "connection_failed", str(exc)) from exc

    return HTMLResponse(
        "<h1>Mailbox connected</h1>"
        f"<p>{escape(account['email'])}</p>"
    )


# --- webhooks ---


@public_router.post("/webhooks/gmail")
async def gmail_webhook(request: Request) -> dict:
    if not settings.google_pubsub_audience:
        raise api_error(401, "unauthorized", "Gmail push is not configured")

    header = request.headers.get("authorization", "")
    if not header.startswith("Bearer "):
        raise api_error(401, "unauthorized", "Missing bearer token")
    token = header.removeprefix("Bearer ").strip()
    try:
        await asyncio.to_thread(
            _verify_google_token, token, settings.google_pubsub_audience
        )
    except (ValueError, GoogleAuthError, requests.RequestException) as exc:
        raise api_error(401, "unauthorized", f"Invalid Pub/Sub token: {exc}") from exc

    try:
        body = await request.json()
        data = base64.b64decode(body["message"]["data"])
        decoded = json.loads(data)
        email_address = decoded["emailAddress"]
    except (KeyError, TypeError, ValueError, binascii.Error) as exc:
        raise api_error(400, "bad_request", "Invalid Pub/Sub payload") from exc

    account = await store.get_account_by_email("gmail", email_address)
    if account is None or account["status"] != "active":
        return {"status": "ignored"}
    await store.enqueue_job("sync_account", account["account_id"])
    return {"status": "queued"}


@public_router.api_route("/webhooks/graph", methods=["GET", "POST"])
async def graph_webhook(
    request: Request,
    validation_token: str | None = Query(default=None, alias="validationToken"),
) -> Response:
    if validation_token is not None:
        return PlainTextResponse(validation_token)

    try:
        body = await request.json()
    except ValueError as exc:
        raise api_error(400, "bad_request", "Invalid notification payload") from exc
    if not isinstance(body, dict):
        raise api_error(400, "bad_request", "Invalid notification payload")

    for notification in body.get("value", []):
        if not isinstance(notification, dict):
            continue
        account = await _verified_graph_account(notification)
        if account is None or account["status"] != "active":
            continue
        await store.enqueue_job("sync_account", account["account_id"])
    return JSONResponse(status_code=202, content={"status": "accepted"})


@public_router.post("/webhooks/graph/lifecycle")
async def graph_lifecycle(request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except ValueError as exc:
        raise api_error(400, "bad_request", "Invalid lifecycle payload") from exc
    if not isinstance(body, dict):
        raise api_error(400, "bad_request", "Invalid lifecycle payload")

    for notification in body.get("value", []):
        if not isinstance(notification, dict):
            continue
        account = await _verified_graph_account(notification)
        if account is None or account["status"] != "active":
            continue
        event = notification.get("lifecycleEvent")
        if event in ("reauthorizationRequired", "subscriptionRemoved"):
            await store.enqueue_job("renew_account", account["account_id"])
        elif event == "missed":
            await store.enqueue_job("sync_account", account["account_id"])
    return JSONResponse(status_code=202, content={"status": "accepted"})


def _verify_google_token(token: str, audience: str) -> None:
    claims = id_token.verify_oauth2_token(
        token, GoogleRequest(), audience=audience
    )
    if claims.get("iss") not in (
        "accounts.google.com",
        "https://accounts.google.com",
    ):
        raise ValueError("Unexpected token issuer")


async def _verified_graph_account(notification: dict) -> dict | None:
    subscription_id = notification.get("subscriptionId")
    if not subscription_id:
        return None
    account = await store.get_account_by_subscription(subscription_id)
    if account is None:
        return None
    expected = (account.get("watch") or {}).get("client_state") or ""
    provided = notification.get("clientState") or ""
    if not expected or not secrets.compare_digest(
        provided.encode(), expected.encode()
    ):
        logger.warning(
            "Rejected Graph notification for subscription %s", subscription_id
        )
        return None
    return account
