import logging
import uuid
from datetime import datetime, timezone

from app import store
from app.providers import get_provider
from app.providers.base import (
    ProviderError,
    ProviderNotConfigured,
    ReauthRequired,
    token_fields,
)

logger = logging.getLogger("app")


class InvalidState(Exception):
    pass


class ConnectionFailed(Exception):
    pass


class AccountNotActive(Exception):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def begin_connection(namespace: str, provider_name: str) -> dict:
    """Create a pending account and return the provider authorization URL."""
    provider = get_provider(provider_name)
    account_id = uuid.uuid4().hex
    state = store.new_state()
    auth_url = provider.auth_url(state)

    timestamp = _now()
    await store.insert_account(
        {
            "account_id": account_id,
            "namespace": namespace,
            "provider": provider_name,
            "email": None,
            "provider_account_id": None,
            "tokens": None,
            "scopes": [],
            "status": "pending",
            "cursor": {},
            "watch": {},
            "last_error": None,
            "created_at": timestamp,
            "updated_at": timestamp,
        }
    )
    await store.create_state(state, account_id)
    return {"account_id": account_id, "auth_url": auth_url}


async def complete_connection(
    provider_name: str, code: str, state: str
) -> dict:
    """Handle the OAuth callback: store tokens and start notifications."""
    provider = get_provider(provider_name)
    state_doc = await store.consume_state(state)
    if state_doc is None:
        raise InvalidState("OAuth state is missing or expired")

    pending = await store.get_account(state_doc["account_id"])
    if pending is None or pending["provider"] != provider_name:
        raise InvalidState("OAuth state does not match a pending connection")

    try:
        tokens = await provider.exchange_code(code)
        email, provider_account_id = await provider.identity(tokens.access_token)
    except (ProviderError, ReauthRequired, ProviderNotConfigured) as exc:
        await store.delete_account_data(pending["account_id"])
        raise ConnectionFailed(str(exc)) from exc

    existing = await store.get_account_by_email(provider_name, email)
    if existing and existing["account_id"] != pending["account_id"]:
        await store.delete_account_data(pending["account_id"])
        account = existing
    else:
        account = pending

    await store.update_account(
        account["account_id"],
        {
            "namespace": pending["namespace"],
            "email": email,
            "provider_account_id": provider_account_id,
            "tokens": token_fields(tokens),
            "scopes": tokens.scopes,
            "status": "pending",
            "last_error": None,
        },
    )
    account = await store.get_account(account["account_id"])

    try:
        watch_result = await provider.start_watch(account)
    except (ProviderError, ReauthRequired, ProviderNotConfigured) as exc:
        await store.update_account(
            account["account_id"], {"status": "error", "last_error": str(exc)}
        )
        raise ConnectionFailed(f"Notification setup failed: {exc}") from exc

    await store.update_account(
        account["account_id"],
        {
            "status": "active",
            "cursor": watch_result.cursor,
            "watch": watch_result.watch,
            "last_error": None,
        },
    )
    return await store.get_account(account["account_id"])


def account_view(account: dict) -> dict:
    watch = account.get("watch") or {}
    return {
        "account_id": account["account_id"],
        "namespace": account["namespace"],
        "provider": account["provider"],
        "email": account.get("email"),
        "status": account["status"],
        "tagging_enabled": account.get("tagging_enabled", True),
        "drafting_enabled": account.get("drafting_enabled", True),
        "cursor": account.get("cursor") or {},
        "watch_expires_at": watch.get("expires_at"),
        "last_error": account.get("last_error"),
        "created_at": account["created_at"],
        "updated_at": account["updated_at"],
    }


async def list_accounts() -> list[dict]:
    return [account_view(account) for account in await store.list_accounts()]


async def disconnect_account(account_id: str) -> bool:
    account = await store.get_account(account_id)
    if account is None:
        return False
    provider = get_provider(account["provider"])
    if account.get("tokens"):
        try:
            await provider.stop_watch(account)
        except (ProviderError, ReauthRequired, ProviderNotConfigured) as exc:
            logger.warning(
                "Could not stop notifications for account %s: %s", account_id, exc
            )
    await store.delete_account_data(account_id)
    return True


async def request_sync(account_id: str) -> bool:
    account = await store.get_account(account_id)
    if account is None:
        return False
    if account["status"] != "active":
        raise AccountNotActive(f"Account is {account['status']}")
    await store.enqueue_job("sync_account", account_id)
    return True
