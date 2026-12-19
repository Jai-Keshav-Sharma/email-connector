from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Literal

import httpx

from app import security, store
from app.models import Address, CanonicalEmail


class ReauthRequired(Exception):
    """The stored grant can no longer be used; the account must reconnect."""


class ProviderNotConfigured(Exception):
    def __init__(self, provider: str):
        super().__init__(f"{provider} is not configured")


class SkipMessage(Exception):
    """The message should not be tagged (empty body, own mailbox, etc.)."""


class ProviderError(Exception):
    def __init__(
        self,
        message: str,
        *,
        transient: bool = True,
        status: int | None = None,
    ):
        super().__init__(message)
        self.transient = transient
        self.status = status


@dataclass
class TokenSet:
    access_token: str
    refresh_token: str | None
    expires_at: datetime
    scopes: list[str]


@dataclass
class MessageRef:
    message_id: str
    thread_id: str | None = None


@dataclass
class SyncResult:
    messages: list[MessageRef] = field(default_factory=list)
    cursor: dict = field(default_factory=dict)


@dataclass
class WatchResult:
    cursor: dict
    watch: dict


@dataclass
class ReplyRequest:
    message_id: str
    thread_id: str
    recipient: Address
    subject: str
    in_reply_to: str | None
    references: list[str]
    body: str
    body_format: Literal["text", "html"]


@dataclass
class ReplyResult:
    provider_message_id: str
    thread_id: str | None = None
    draft_id: str | None = None


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def expires_in(seconds: int) -> datetime:
    return utcnow() + timedelta(seconds=seconds)


def is_transient_status(status_code: int) -> bool:
    return status_code == 429 or status_code >= 500


def error_detail(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return response.text[:300]
    error = payload.get("error")
    if isinstance(error, dict):
        return f"{error.get('code', '')}: {error.get('message', '')}"
    if isinstance(error, str):
        description = payload.get("error_description")
        return f"{error}: {description}" if description else error
    return response.text[:300]


def token_fields(tokens: TokenSet, fallback_refresh: str | None = None) -> dict:
    refresh_token = tokens.refresh_token or fallback_refresh
    return {
        "access_token": security.encrypt(tokens.access_token),
        "refresh_token": security.encrypt(refresh_token),
        "expires_at": tokens.expires_at,
    }


class Provider(ABC):
    name: str
    renew_margin: timedelta

    @abstractmethod
    def auth_url(self, state: str) -> str: ...

    @abstractmethod
    async def exchange_code(self, code: str) -> TokenSet: ...

    @abstractmethod
    async def refresh(self, refresh_token: str) -> TokenSet: ...

    @abstractmethod
    async def identity(self, access_token: str) -> tuple[str, str]: ...

    @abstractmethod
    async def start_watch(self, account: dict) -> WatchResult: ...

    @abstractmethod
    async def renew_watch(self, account: dict) -> dict: ...

    @abstractmethod
    async def stop_watch(self, account: dict) -> None: ...

    @abstractmethod
    async def sync(self, account: dict) -> SyncResult: ...

    @abstractmethod
    async def fetch_thread(
        self, account: dict, message_id: str, thread_id: str | None
    ) -> CanonicalEmail: ...

    @abstractmethod
    async def apply_labels(
        self, account: dict, message_id: str, tags: list[str]
    ) -> list[str]: ...

    @abstractmethod
    async def create_draft(
        self, account: dict, reply: ReplyRequest
    ) -> ReplyResult: ...

    @abstractmethod
    async def send_reply(
        self, account: dict, reply: ReplyRequest
    ) -> ReplyResult: ...

    async def access_token(self, account: dict, *, force: bool = False) -> str:
        """Return a valid access token, refreshing and persisting it if needed."""
        tokens = account["tokens"]
        if not force and tokens["expires_at"] > utcnow() + timedelta(minutes=5):
            return security.decrypt(tokens["access_token"])

        refresh_token = security.decrypt(tokens["refresh_token"])
        if not refresh_token:
            await store.update_account(
                account["account_id"], {"status": "needs_reauth"}
            )
            raise ReauthRequired("Account has no refresh token")

        try:
            refreshed = await self.refresh(refresh_token)
        except ReauthRequired:
            await store.update_account(
                account["account_id"], {"status": "needs_reauth"}
            )
            raise

        fields = token_fields(refreshed, fallback_refresh=refresh_token)
        await store.update_account(
            account["account_id"], {"tokens": fields, "status": "active"}
        )
        account["tokens"] = fields
        account["status"] = "active"
        return refreshed.access_token
