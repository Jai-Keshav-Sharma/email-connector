import base64
import logging
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage as MimeMessage
from email.utils import formataddr
from urllib.parse import urlencode

import httpx

from app import http
from app.settings import settings
from app.models import CanonicalEmail, EmailMessage
from app.normalize import html_to_text, parse_addresses, parse_date, parse_references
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
    utcnow,
)

logger = logging.getLogger("app")

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
API_URL = "https://gmail.googleapis.com/gmail/v1/users/me"
SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.send",
]
LABEL_CACHE_TTL = timedelta(minutes=10)
# Gmail only accepts label colors from a fixed palette. Each entry is a
# background/text pair that is readable and allowed by the API.
LABEL_COLORS = (
    {"backgroundColor": "#4a86e8", "textColor": "#ffffff"},  # blue
    {"backgroundColor": "#16a766", "textColor": "#ffffff"},  # green
    {"backgroundColor": "#a479e2", "textColor": "#ffffff"},  # purple
    {"backgroundColor": "#fad165", "textColor": "#000000"},  # yellow
    {"backgroundColor": "#fb4c2f", "textColor": "#ffffff"},  # red
    {"backgroundColor": "#2da2bb", "textColor": "#ffffff"},  # teal
    {"backgroundColor": "#ffad47", "textColor": "#000000"},  # orange
    {"backgroundColor": "#f691b3", "textColor": "#000000"},  # pink
    {"backgroundColor": "#43d692", "textColor": "#000000"},  # mint
    {"backgroundColor": "#1c4587", "textColor": "#ffffff"},  # dark blue
    {"backgroundColor": "#076239", "textColor": "#ffffff"},  # dark green
    {"backgroundColor": "#822111", "textColor": "#ffffff"},  # dark red
    {"backgroundColor": "#41236d", "textColor": "#ffffff"},  # dark purple
    {"backgroundColor": "#a46a21", "textColor": "#ffffff"},  # dark orange
    {"backgroundColor": "#83334c", "textColor": "#ffffff"},  # dark pink
    {"backgroundColor": "#7a4706", "textColor": "#ffffff"},  # brown
)


def next_label_color(labels: dict[str, dict], prefix: str) -> dict[str, str]:
    """Pick the next palette color that no other connector label uses."""
    own = [
        label
        for name, label in labels.items()
        if name.startswith(prefix) and label.get("type") != "system"
    ]
    used = {
        label["color"]["backgroundColor"]
        for label in own
        if label.get("color")
    }
    start = len(own) % len(LABEL_COLORS)
    for offset in range(len(LABEL_COLORS)):
        color = LABEL_COLORS[(start + offset) % len(LABEL_COLORS)]
        if color["backgroundColor"] not in used:
            return dict(color)
    return dict(LABEL_COLORS[start])


class GmailProvider(Provider):
    name = "gmail"
    renew_margin = timedelta(days=6)

    def __init__(self) -> None:
        self._label_cache: dict[str, tuple[datetime, dict[str, dict]]] = {}

    @property
    def redirect_uri(self) -> str:
        return f"{settings.public_origin}/oauth/gmail/callback"

    def _config(self) -> tuple[str, str]:
        if not settings.google_client_id or not settings.google_client_secret:
            raise ProviderNotConfigured("Gmail")
        return settings.google_client_id, settings.google_client_secret

    def auth_url(self, state: str) -> str:
        client_id, _ = self._config()
        params = {
            "client_id": client_id,
            "redirect_uri": self.redirect_uri,
            "response_type": "code",
            "scope": " ".join(SCOPES),
            "access_type": "offline",
            "prompt": "consent",
            "state": state,
        }
        return f"{AUTH_URL}?{urlencode(params)}"

    async def exchange_code(self, code: str) -> TokenSet:
        client_id, client_secret = self._config()
        data = {
            "code": code,
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": self.redirect_uri,
            "grant_type": "authorization_code",
        }
        return await self._token_request(data)

    async def refresh(self, refresh_token: str) -> TokenSet:
        client_id, client_secret = self._config()
        data = {
            "refresh_token": refresh_token,
            "client_id": client_id,
            "client_secret": client_secret,
            "grant_type": "refresh_token",
        }
        return await self._token_request(data, previous_refresh=refresh_token)

    async def _token_request(
        self, data: dict, previous_refresh: str | None = None
    ) -> TokenSet:
        try:
            response = await http.client().post(TOKEN_URL, data=data)
        except httpx.HTTPError as exc:
            raise ProviderError(f"Gmail token request failed: {exc}") from exc

        if response.status_code >= 400:
            payload = _json_or_empty(response)
            if payload.get("error") == "invalid_grant":
                raise ReauthRequired("Google grant is no longer valid")
            raise ProviderError(
                f"Gmail token request failed: {response.status_code} "
                f"{error_detail(response)}",
                transient=is_transient_status(response.status_code),
                status=response.status_code,
            )

        payload = response.json()
        if "access_token" not in payload:
            raise ProviderError(
                "Gmail token response has no access_token", transient=False
            )
        return TokenSet(
            access_token=payload["access_token"],
            refresh_token=payload.get("refresh_token") or previous_refresh,
            expires_at=expires_in(int(payload.get("expires_in", 3600))),
            scopes=payload.get("scope", "").split(),
        )

    async def identity(self, access_token: str) -> tuple[str, str]:
        response = await self._send("GET", "/profile", access_token)
        if response.status_code >= 400:
            raise ProviderError(
                "Gmail GET /profile failed: "
                f"{response.status_code} {error_detail(response)}",
                transient=is_transient_status(response.status_code),
                status=response.status_code,
            )
        email = response.json()["emailAddress"].lower()
        return email, email

    async def _send(
        self,
        method: str,
        path: str,
        token: str,
        *,
        params: dict | None = None,
        json: dict | None = None,
    ) -> httpx.Response:
        try:
            return await http.client().request(
                method,
                f"{API_URL}{path}",
                headers={"Authorization": f"Bearer {token}"},
                params=params,
                json=json,
            )
        except httpx.HTTPError as exc:
            raise ProviderError(f"Gmail request failed: {exc}") from exc

    async def _request(
        self,
        method: str,
        path: str,
        account: dict,
        *,
        params: dict | None = None,
        json: dict | None = None,
    ) -> dict:
        """Call the Gmail API as the account; refresh the token once on a 401."""
        token = await self.access_token(account)
        response = await self._send(method, path, token, params=params, json=json)
        if response.status_code == 401:
            token = await self.access_token(account, force=True)
            response = await self._send(
                method, path, token, params=params, json=json
            )
        if response.status_code == 401:
            raise ReauthRequired("Gmail rejected the access token")
        if response.status_code >= 400:
            raise ProviderError(
                f"Gmail {method} {path} failed: {response.status_code} "
                f"{error_detail(response)}",
                transient=is_transient_status(response.status_code),
                status=response.status_code,
            )
        if response.status_code == 204 or not response.content:
            return {}
        return response.json()

    async def _watch(self, account: dict) -> tuple[str, dict]:
        if not settings.google_pubsub_topic:
            raise ProviderNotConfigured("Gmail push (GOOGLE_PUBSUB_TOPIC)")
        payload = await self._request(
            "POST",
            "/watch",
            account,
            json={
                "topicName": settings.google_pubsub_topic,
                "labelIds": ["INBOX"],
            },
        )
        expiration = datetime.fromtimestamp(
            int(payload["expiration"]) / 1000, tz=timezone.utc
        )
        return str(payload["historyId"]), {"expires_at": expiration}

    async def start_watch(self, account: dict) -> WatchResult:
        history_id, watch = await self._watch(account)
        return WatchResult(cursor={"history_id": history_id}, watch=watch)

    async def renew_watch(self, account: dict) -> dict:
        # A renewed watch returns the mailbox's current historyId, which is
        # newer than the stored cursor. Keep the cursor; only the expiry moves.
        _, watch = await self._watch(account)
        return watch

    async def stop_watch(self, account: dict) -> None:
        await self._request("POST", "/stop", account, json={})

    async def sync(self, account: dict) -> SyncResult:
        cursor = account["cursor"]["history_id"]
        messages: list[MessageRef] = []
        seen: set[str] = set()
        latest_history_id = cursor
        page_token: str | None = None

        while True:
            params = {
                "startHistoryId": cursor,
                "historyTypes": "messageAdded",
                "labelId": "INBOX",
                "maxResults": 500,
            }
            if page_token:
                params["pageToken"] = page_token
            try:
                payload = await self._request(
                    "GET", "/history", account, params=params
                )
            except ProviderError as exc:
                if exc.status == 404:
                    logger.warning(
                        "Gmail history expired for account %s; resetting cursor",
                        account["account_id"],
                    )
                    profile = await self._request("GET", "/profile", account)
                    return SyncResult(
                        messages=[],
                        cursor={"history_id": str(profile["historyId"])},
                    )
                raise

            latest_history_id = str(
                payload.get("historyId", latest_history_id)
            )
            for history in payload.get("history", []):
                for added in history.get("messagesAdded", []):
                    message = added["message"]
                    message_id = message["id"]
                    if message_id in seen:
                        continue
                    seen.add(message_id)
                    messages.append(
                        MessageRef(
                            message_id=message_id,
                            thread_id=message.get("threadId"),
                        )
                    )

            page_token = payload.get("nextPageToken")
            if not page_token:
                break

        return SyncResult(
            messages=messages, cursor={"history_id": latest_history_id}
        )

    async def fetch_thread(
        self, account: dict, message_id: str, thread_id: str | None
    ) -> CanonicalEmail:
        if not thread_id:
            minimal = await self._request(
                "GET",
                f"/messages/{message_id}",
                account,
                params={"format": "minimal"},
            )
            thread_id = minimal["threadId"]

        payload = await self._request(
            "GET", f"/threads/{thread_id}", account, params={"format": "full"}
        )

        messages: list[EmailMessage] = []
        subject = ""
        found_target = False
        raw_messages = sorted(
            payload.get("messages", []),
            key=lambda raw: int(raw.get("internalDate", 0)),
        )
        for raw in raw_messages:
            if "DRAFT" in raw.get("labelIds", []):
                continue
            message, message_subject = _normalize_message(raw)
            if raw["id"] == message_id:
                found_target = True
                subject = message_subject
            if message is not None:
                messages.append(message)

        if not found_target:
            raise SkipMessage("Message is a draft or missing from its thread")
        if not any(message.message_id == message_id for message in messages):
            raise SkipMessage("Message has no text body")

        return CanonicalEmail(
            namespace=account["namespace"],
            account_id=account["account_id"],
            source="gmail",
            mailbox=account["email"],
            message_id=message_id,
            thread_id=thread_id,
            subject=subject,
            messages=messages,
        )

    async def apply_labels(
        self, account: dict, message_id: str, tags: list[str]
    ) -> list[str]:
        names = [f"{settings.label_prefix}{tag}" for tag in tags]
        if not names:
            return []
        labels = await self._labels(account)

        for name in names:
            if name not in labels:
                try:
                    created = await self._request(
                        "POST",
                        "/labels",
                        account,
                        json={
                            "name": name,
                            "labelListVisibility": "labelShow",
                            "messageListVisibility": "show",
                            "color": next_label_color(
                                labels, settings.label_prefix
                            ),
                        },
                    )
                    labels[name] = created
                except ProviderError as exc:
                    if exc.status != 409:
                        raise
                    labels = await self._load_labels(account)
                    if name not in labels:
                        raise

            label = labels[name]
            if not label.get("color"):
                color = next_label_color(labels, settings.label_prefix)
                await self._request(
                    "PATCH",
                    f"/labels/{label['id']}",
                    account,
                    json={"color": color},
                )
                label["color"] = color

        self._label_cache[account["account_id"]] = (
            utcnow() + LABEL_CACHE_TTL,
            labels,
        )
        await self._request(
            "POST",
            f"/messages/{message_id}/modify",
            account,
            json={"addLabelIds": [labels[name]["id"] for name in names]},
        )
        return names

    async def create_draft(
        self, account: dict, reply: ReplyRequest
    ) -> ReplyResult:
        raw = _encode_reply(account, reply)
        payload = await self._request(
            "POST",
            "/drafts",
            account,
            json={"message": {"raw": raw, "threadId": reply.thread_id}},
        )
        message = payload.get("message") or {}
        return ReplyResult(
            provider_message_id=message.get("id") or payload["id"],
            thread_id=message.get("threadId") or reply.thread_id,
            draft_id=payload.get("id"),
        )

    async def send_reply(
        self, account: dict, reply: ReplyRequest
    ) -> ReplyResult:
        raw = _encode_reply(account, reply)
        payload = await self._request(
            "POST",
            "/messages/send",
            account,
            json={"raw": raw, "threadId": reply.thread_id},
        )
        return ReplyResult(
            provider_message_id=payload["id"],
            thread_id=payload.get("threadId") or reply.thread_id,
        )

    async def _labels(self, account: dict) -> dict[str, dict]:
        cached = self._label_cache.get(account["account_id"])
        if cached and cached[0] > utcnow():
            return dict(cached[1])
        return await self._load_labels(account)

    async def _load_labels(self, account: dict) -> dict[str, dict]:
        payload = await self._request("GET", "/labels", account)
        labels = {
            label["name"]: label for label in payload.get("labels", [])
        }
        self._label_cache[account["account_id"]] = (
            utcnow() + LABEL_CACHE_TTL,
            labels,
        )
        return dict(labels)


def _encode_reply(account: dict, reply: ReplyRequest) -> str:
    message = MimeMessage()
    message["From"] = account["email"]
    message["To"] = _format_recipient(reply.recipient)
    message["Subject"] = reply.subject
    if reply.in_reply_to:
        message["In-Reply-To"] = reply.in_reply_to
    if reply.references:
        message["References"] = " ".join(reply.references)
    message["Auto-Submitted"] = "auto-replied"
    subtype = "html" if reply.body_format == "html" else "plain"
    message.set_content(reply.body, subtype=subtype, charset="utf-8")
    return base64.urlsafe_b64encode(message.as_bytes()).decode("ascii")


def _format_recipient(address) -> str:
    if address.name:
        return formataddr((address.name, address.email))
    return address.email


def _json_or_empty(response: httpx.Response) -> dict:
    try:
        payload = response.json()
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _normalize_message(raw: dict) -> tuple[EmailMessage | None, str]:
    payload = raw.get("payload", {})
    headers = {
        header["name"].lower(): header["value"]
        for header in payload.get("headers", [])
    }
    subject = headers.get("subject", "")

    text, html = _extract_bodies(payload)
    body_text = text.strip()
    if not body_text and html:
        body_text = html_to_text(html)
    if not body_text:
        return None, subject

    from_list = parse_addresses(headers.get("from"))
    if not from_list:
        return None, subject
    sender_list = parse_addresses(headers.get("sender"))

    internal_date = raw.get("internalDate")
    received_at = (
        datetime.fromtimestamp(int(internal_date) / 1000, tz=timezone.utc)
        if internal_date
        else None
    )

    message = EmailMessage(
        message_id=raw["id"],
        internet_message_id=headers.get("message-id"),
        in_reply_to=headers.get("in-reply-to"),
        references=parse_references(headers.get("references")),
        from_address=from_list[0],
        sender=sender_list[0] if sender_list else None,
        to=parse_addresses(headers.get("to")),
        cc=parse_addresses(headers.get("cc")),
        bcc=parse_addresses(headers.get("bcc")),
        reply_to=parse_addresses(headers.get("reply-to")),
        sent_at=parse_date(headers.get("date")),
        received_at=received_at,
        body_text=body_text,
        body_html=html or None,
        auto_submitted=headers.get("auto-submitted"),
        precedence=headers.get("precedence"),
        list_id=headers.get("list-id"),
    )
    return message, subject


def _extract_bodies(payload: dict) -> tuple[str, str | None]:
    text = ""
    html: str | None = None
    mime_type = payload.get("mimeType", "")
    data = payload.get("body", {}).get("data")
    if data:
        decoded = _decode_body(data)
        if mime_type == "text/plain":
            text = decoded
        elif mime_type == "text/html":
            html = decoded

    for part in payload.get("parts") or []:
        part_text, part_html = _extract_bodies(part)
        if part_text and not text:
            text = part_text
        if part_html and html is None:
            html = part_html
    return text, html


def _decode_body(data: str) -> str:
    padded = data + "=" * (-len(data) % 4)
    try:
        return base64.urlsafe_b64decode(padded).decode("utf-8", errors="replace")
    except (ValueError, TypeError):
        return ""
