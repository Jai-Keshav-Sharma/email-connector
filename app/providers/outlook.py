import logging
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import httpx

from app import http
from app.settings import settings
from app.models import Address, CanonicalEmail, EmailMessage
from app.normalize import html_to_text, parse_references
from app.providers.base import (
    MessageRef,
    Provider,
    ProviderError,
    ProviderNotConfigured,
    ReauthRequired,
    ReplyRequest,
    ReplyResult,
    SkipMessage,
    SyncResult,
    TokenSet,
    WatchResult,
    error_detail,
    expires_in,
    is_transient_status,
)

logger = logging.getLogger("app")

GRAPH_URL = "https://graph.microsoft.com/v1.0"
SCOPES = [
    "offline_access",
    "https://graph.microsoft.com/Mail.ReadWrite",
    "https://graph.microsoft.com/Mail.Send",
    "https://graph.microsoft.com/User.Read",
]
MESSAGE_SELECT = (
    "id,conversationId,internetMessageId,subject,from,sender,toRecipients,"
    "ccRecipients,bccRecipients,replyTo,sentDateTime,receivedDateTime,body,"
    "internetMessageHeaders,isDraft"
)
DELTA_SELECT = "id,conversationId"
SUBSCRIPTION_LIFETIME = timedelta(days=2)


class OutlookProvider(Provider):
    name = "outlook"
    renew_margin = timedelta(days=1)

    @property
    def redirect_uri(self) -> str:
        return f"{settings.public_origin}/oauth/outlook/callback"

    @property
    def authority(self) -> str:
        tenant = settings.microsoft_tenant or "common"
        return f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0"

    def _config(self) -> tuple[str, str]:
        if not settings.microsoft_client_id or not settings.microsoft_client_secret:
            raise ProviderNotConfigured("Outlook")
        return settings.microsoft_client_id, settings.microsoft_client_secret

    def auth_url(self, state: str) -> str:
        client_id, _ = self._config()
        params = {
            "client_id": client_id,
            "response_type": "code",
            "redirect_uri": self.redirect_uri,
            "response_mode": "query",
            "scope": " ".join(SCOPES),
            "state": state,
        }
        return f"{self.authority}/authorize?{urlencode(params)}"

    async def exchange_code(self, code: str) -> TokenSet:
        client_id, client_secret = self._config()
        data = {
            "client_id": client_id,
            "client_secret": client_secret,
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self.redirect_uri,
            "scope": " ".join(SCOPES),
        }
        return await self._token_request(data)

    async def refresh(self, refresh_token: str) -> TokenSet:
        client_id, client_secret = self._config()
        data = {
            "client_id": client_id,
            "client_secret": client_secret,
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "scope": " ".join(SCOPES),
        }
        return await self._token_request(data, previous_refresh=refresh_token)

    async def _token_request(
        self, data: dict, previous_refresh: str | None = None
    ) -> TokenSet:
        try:
            response = await http.client().post(
                f"{self.authority}/token", data=data
            )
        except httpx.HTTPError as exc:
            raise ProviderError(f"Microsoft token request failed: {exc}") from exc

        if response.status_code >= 400:
            payload = _json_or_empty(response)
            error = payload.get("error", "")
            if error in (
                "invalid_grant",
                "interaction_required",
                "consent_required",
            ):
                raise ReauthRequired("Microsoft grant is no longer valid")
            raise ProviderError(
                f"Microsoft token request failed: {response.status_code} "
                f"{error_detail(response)}",
                transient=is_transient_status(response.status_code),
                status=response.status_code,
            )

        payload = response.json()
        if "access_token" not in payload:
            raise ProviderError(
                "Microsoft token response has no access_token", transient=False
            )
        return TokenSet(
            access_token=payload["access_token"],
            refresh_token=payload.get("refresh_token") or previous_refresh,
            expires_at=expires_in(int(payload.get("expires_in", 3600))),
            scopes=payload.get("scope", "").split(),
        )

    async def identity(self, access_token: str) -> tuple[str, str]:
        response = await self._send(
            "GET",
            "/me",
            access_token,
            params={"$select": "id,mail,userPrincipalName"},
        )
        payload = _checked(response, "GET", "/me")
        email = payload.get("mail") or payload.get("userPrincipalName")
        if not email:
            raise ProviderError(
                "Microsoft account has no mailbox address", transient=False
            )
        return email.lower(), payload["id"]

    async def _send(
        self,
        method: str,
        path: str,
        token: str,
        *,
        params: dict | None = None,
        json: dict | None = None,
    ) -> httpx.Response:
        url = path if path.startswith("https://") else f"{GRAPH_URL}{path}"
        headers = {
            "Authorization": f"Bearer {token}",
            "Prefer": 'IdType="ImmutableId"',
        }
        try:
            return await http.client().request(
                method, url, headers=headers, params=params, json=json
            )
        except httpx.HTTPError as exc:
            raise ProviderError(f"Graph request failed: {exc}") from exc

    async def _request(
        self,
        method: str,
        path: str,
        account: dict,
        *,
        params: dict | None = None,
        json: dict | None = None,
    ) -> dict:
        """Call Graph as the account; refresh the token once on a 401."""
        token = await self.access_token(account)
        response = await self._send(method, path, token, params=params, json=json)
        if response.status_code == 401:
            token = await self.access_token(account, force=True)
            response = await self._send(
                method, path, token, params=params, json=json
            )
        return _checked(response, method, path)

    async def _create_subscription(self, account: dict) -> dict:
        client_state = secrets.token_urlsafe(32)
        body = {
            "changeType": "created",
            "notificationUrl": f"{settings.public_origin}/webhooks/graph",
            "lifecycleNotificationUrl": (
                f"{settings.public_origin}/webhooks/graph/lifecycle"
            ),
            "resource": "/me/mailFolders('Inbox')/messages",
            "expirationDateTime": _isoformat(
                datetime.now(timezone.utc) + SUBSCRIPTION_LIFETIME
            ),
            "clientState": client_state,
        }
        created = await self._request("POST", "/subscriptions", account, json=body)
        return {
            "subscription_id": created["id"],
            "client_state": client_state,
            "expires_at": _parse_graph_time(created["expirationDateTime"]),
        }

    async def _initial_delta_link(self, account: dict) -> str:
        url = f"{GRAPH_URL}/me/mailFolders('Inbox')/messages/delta"
        params: dict | None = {
            "$select": DELTA_SELECT,
            "$top": 100,
        }
        while True:
            payload = await self._request("GET", url, account, params=params)
            next_link = payload.get("@odata.nextLink")
            if next_link:
                url, params = next_link, None
                continue
            delta_link = payload.get("@odata.deltaLink")
            if not delta_link:
                raise ProviderError(
                    "Graph delta response has no deltaLink", transient=False
                )
            return delta_link

    async def start_watch(self, account: dict) -> WatchResult:
        watch = await self._create_subscription(account)
        delta_link = await self._initial_delta_link(account)
        return WatchResult(cursor={"delta_link": delta_link}, watch=watch)

    async def renew_watch(self, account: dict) -> dict:
        subscription_id = account["watch"]["subscription_id"]
        try:
            payload = await self._request(
                "PATCH",
                f"/subscriptions/{subscription_id}",
                account,
                json={
                    "expirationDateTime": _isoformat(
                        datetime.now(timezone.utc) + SUBSCRIPTION_LIFETIME
                    )
                },
            )
        except ProviderError as exc:
            if exc.status == 404:
                return await self._create_subscription(account)
            raise
        return {
            **account["watch"],
            "expires_at": _parse_graph_time(payload["expirationDateTime"]),
        }

    async def stop_watch(self, account: dict) -> None:
        subscription_id = (account.get("watch") or {}).get("subscription_id")
        if not subscription_id:
            return
        await self._request("DELETE", f"/subscriptions/{subscription_id}", account)

    async def sync(self, account: dict) -> SyncResult:
        try:
            messages, delta_link = await self._collect_delta(
                account, account["cursor"]["delta_link"]
            )
        except ProviderError as exc:
            if exc.status != 410:
                raise
            logger.warning(
                "Graph delta expired for account %s; resyncing",
                account["account_id"],
            )
            messages, delta_link = await self._collect_delta(
                account,
                f"{GRAPH_URL}/me/mailFolders('Inbox')/messages/delta",
                params={"$select": DELTA_SELECT, "$top": 100},
            )
        return SyncResult(
            messages=messages, cursor={"delta_link": delta_link}
        )

    async def _collect_delta(
        self,
        account: dict,
        url: str,
        params: dict | None = None,
    ) -> tuple[list[MessageRef], str]:
        messages: list[MessageRef] = []
        seen: set[str] = set()
        while True:
            payload = await self._request("GET", url, account, params=params)
            for item in payload.get("value", []):
                if "@removed" in item:
                    continue
                message_id = item.get("id")
                if not message_id or message_id in seen:
                    continue
                seen.add(message_id)
                messages.append(
                    MessageRef(
                        message_id=message_id,
                        thread_id=item.get("conversationId"),
                    )
                )
            next_link = payload.get("@odata.nextLink")
            if next_link:
                url, params = next_link, None
                continue
            delta_link = payload.get("@odata.deltaLink")
            if not delta_link:
                raise ProviderError(
                    "Graph delta response has no deltaLink", transient=False
                )
            return messages, delta_link

    async def fetch_thread(
        self, account: dict, message_id: str, thread_id: str | None
    ) -> CanonicalEmail:
        target = await self._request(
            "GET",
            f"/me/messages/{message_id}",
            account,
            params={"$select": MESSAGE_SELECT},
        )
        conversation_id = thread_id or target.get("conversationId")
        raw_messages: list[dict] = []

        if conversation_id:
            escaped = conversation_id.replace("'", "''")
            payload = await self._request(
                "GET",
                "/me/messages",
                account,
                params={
                    "$filter": f"conversationId eq '{escaped}'",
                    "$orderby": "sentDateTime asc",
                    "$top": 100,
                    "$select": MESSAGE_SELECT,
                },
            )
            raw_messages = payload.get("value", [])

        if not any(item.get("id") == message_id for item in raw_messages):
            raw_messages.append(target)

        raw_messages = [
            item for item in raw_messages if not item.get("isDraft")
        ]
        raw_messages.sort(key=lambda item: item.get("sentDateTime") or "")

        messages: list[EmailMessage] = []
        for raw in raw_messages:
            message = _normalize_message(raw)
            if message is not None:
                messages.append(message)

        if not any(message.message_id == message_id for message in messages):
            raise SkipMessage("Message is a draft or has no text body")

        return CanonicalEmail(
            namespace=account["namespace"],
            account_id=account["account_id"],
            source="outlook",
            mailbox=account["email"],
            message_id=message_id,
            thread_id=conversation_id,
            subject=target.get("subject", ""),
            messages=messages,
        )

    async def apply_labels(
        self, account: dict, message_id: str, tags: list[str]
    ) -> list[str]:
        names = [f"{settings.label_prefix}{tag}" for tag in tags]
        if not names:
            return []
        current = await self._request(
            "GET",
            f"/me/messages/{message_id}",
            account,
            params={"$select": "categories"},
        )
        categories = current.get("categories") or []
        merged = categories + [name for name in names if name not in categories]
        if len(merged) != len(categories):
            await self._request(
                "PATCH",
                f"/me/messages/{message_id}",
                account,
                json={"categories": merged},
            )
        return names

    async def create_draft(
        self, account: dict, reply: ReplyRequest
    ) -> ReplyResult:
        draft = await self._create_reply_draft(account, reply)
        return ReplyResult(
            provider_message_id=draft["id"],
            thread_id=draft.get("conversationId") or reply.thread_id,
            draft_id=draft["id"],
        )

    async def send_reply(
        self, account: dict, reply: ReplyRequest
    ) -> ReplyResult:
        draft = await self._create_reply_draft(account, reply)
        await self._request(
            "POST", f"/me/messages/{draft['id']}/send", account, json={}
        )
        return ReplyResult(
            provider_message_id=draft["id"],
            thread_id=draft.get("conversationId") or reply.thread_id,
        )

    async def _create_reply_draft(
        self, account: dict, reply: ReplyRequest
    ) -> dict:
        draft = await self._request(
            "POST", f"/me/messages/{reply.message_id}/createReply", account, json={}
        )
        draft_id = draft["id"]
        await self._request(
            "PATCH",
            f"/me/messages/{draft_id}",
            account,
            json={
                "body": {
                    "contentType": (
                        "html" if reply.body_format == "html" else "text"
                    ),
                    "content": reply.body,
                }
            },
        )
        return draft


def _checked(response: httpx.Response, method: str, path: str) -> dict:
    if response.status_code == 401:
        raise ReauthRequired("Microsoft Graph rejected the access token")
    if response.status_code >= 400:
        raise ProviderError(
            f"Graph {method} {path} failed: {response.status_code} "
            f"{error_detail(response)}",
            transient=is_transient_status(response.status_code),
            status=response.status_code,
        )
    if response.status_code == 204 or not response.content:
        return {}
    return response.json()


def _json_or_empty(response: httpx.Response) -> dict:
    try:
        payload = response.json()
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _isoformat(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_graph_time(value: str | None) -> datetime | None:
    if not value or value.startswith("0001-01-01"):
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _recipient(value: dict | None) -> Address | None:
    if not value:
        return None
    email = value.get("emailAddress") or {}
    address = email.get("address")
    if not address:
        return None
    return Address(name=email.get("name") or "", email=address)


def _recipients(values: list | None) -> list[Address]:
    result = []
    for value in values or []:
        address = _recipient(value)
        if address:
            result.append(address)
    return result


def _normalize_message(raw: dict) -> EmailMessage | None:
    headers = {
        header["name"].lower(): header["value"]
        for header in raw.get("internetMessageHeaders") or []
    }
    body = raw.get("body") or {}
    content = body.get("content") or ""
    if (body.get("contentType") or "").lower() == "html":
        body_text = html_to_text(content)
        body_html = content or None
    else:
        body_text = content.strip()
        body_html = None
    if not body_text:
        return None

    from_address = _recipient(raw.get("from"))
    if from_address is None:
        return None

    return EmailMessage(
        message_id=raw["id"],
        internet_message_id=raw.get("internetMessageId")
        or headers.get("message-id"),
        in_reply_to=headers.get("in-reply-to"),
        references=parse_references(headers.get("references")),
        from_address=from_address,
        sender=_recipient(raw.get("sender")),
        to=_recipients(raw.get("toRecipients")),
        cc=_recipients(raw.get("ccRecipients")),
        bcc=_recipients(raw.get("bccRecipients")),
        reply_to=_recipients(raw.get("replyTo")),
        sent_at=_parse_graph_time(raw.get("sentDateTime")),
        received_at=_parse_graph_time(raw.get("receivedDateTime")),
        body_text=body_text,
        body_html=body_html,
        auto_submitted=headers.get("auto-submitted"),
        precedence=headers.get("precedence"),
        list_id=headers.get("list-id"),
    )
