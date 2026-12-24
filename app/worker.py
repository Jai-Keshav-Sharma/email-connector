import asyncio
import logging
import uuid

from app import store
from app.drafter import DraftingError, draft_email
from app.models import CanonicalEmail, EmailMessage, Tag
from app.providers import get_provider
from app.providers.base import (
    ProviderError,
    ReauthRequired,
    ReplyRequest,
    ReplyResult,
    SkipMessage,
    utcnow,
)
from app.settings import settings
from app.tagging import TaggingError, tag_email

logger = logging.getLogger("app")

MAINTENANCE_INTERVAL_SECONDS = 60
TERMINAL_STATUSES = {"drafted", "sent", "no_reply", "skipped"}
AUTOMATED_PRECEDENCE = {"bulk", "list", "junk"}


class Worker:
    """In-process job worker: one task per concurrency slot plus maintenance."""

    def __init__(self) -> None:
        self._tasks: list[asyncio.Task] = []
        self._stopping = asyncio.Event()

    def start(self) -> None:
        for index in range(settings.worker_concurrency):
            self._tasks.append(
                asyncio.create_task(
                    self._worker_loop(index), name=f"worker-{index}"
                )
            )
        self._tasks.append(
            asyncio.create_task(self._maintenance_loop(), name="maintenance")
        )

    async def stop(self) -> None:
        self._stopping.set()
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    async def _worker_loop(self, index: int) -> None:
        interval = settings.worker_poll_ms / 1000
        while not self._stopping.is_set():
            try:
                job = await store.claim_job()
            except Exception:
                logger.exception("Worker %s could not claim a job", index)
                await asyncio.sleep(interval)
                continue
            if job is None:
                await asyncio.sleep(interval)
                continue
            try:
                await self._run(job)
            except Exception:
                logger.exception("Worker %s could not finish job %s", index, job["_id"])

    async def _run(self, job: dict) -> None:
        try:
            await self._execute(job)
            await store.complete_job(job["_id"])
        except SkipMessage as exc:
            await self._mark_skipped(job, str(exc))
            await store.complete_job(job["_id"])
        except ReauthRequired as exc:
            await self._mark_needs_reauth(job["account_id"], str(exc))
            await store.fail_job(job, str(exc), permanent=True)
        except ProviderError as exc:
            await self._record_failure(job, str(exc))
            if job["job_type"] == "renew_account" and not exc.transient:
                await self._mark_needs_reauth(job["account_id"], str(exc))
            await store.fail_job(job, str(exc), permanent=not exc.transient)
        except TaggingError as exc:
            await self._record_failure(job, str(exc), tagging_run_id=exc.run_id)
            await store.fail_job(job, str(exc), permanent=not exc.transient)
        except DraftingError as exc:
            await self._record_failure(job, str(exc), drafting_run_id=exc.run_id)
            await store.fail_job(job, str(exc), permanent=not exc.transient)
        except Exception as exc:
            logger.exception("Job %s failed unexpectedly", job["_id"])
            message = f"{type(exc).__name__}: {exc}"
            await self._record_failure(job, message)
            await store.fail_job(job, message, permanent=False)

    async def _execute(self, job: dict) -> None:
        job_type = job["job_type"]
        if job_type == "sync_account":
            await self._sync_account(job)
        elif job_type == "process_message":
            await self._process_message(job)
        elif job_type == "renew_account":
            await self._renew_account(job)
        else:
            raise ProviderError(
                f"Unknown job type: {job_type}", transient=False
            )

    async def _sync_account(self, job: dict) -> None:
        account = await self._active_account(job["account_id"])
        provider = get_provider(account["provider"])
        result = await provider.sync(account)

        # Enqueue first, then move the cursor. A crash in between replays the
        # window, which is safe because message jobs and message docs dedupe.
        for ref in result.messages:
            if await store.message_exists(account["account_id"], ref.message_id):
                continue
            await store.enqueue_job(
                "process_message",
                account["account_id"],
                {"message_id": ref.message_id, "thread_id": ref.thread_id},
            )
        if result.cursor:
            await store.update_account(
                account["account_id"], {"cursor": result.cursor}
            )

    async def _process_message(self, job: dict) -> None:
        account = await self._active_account(job["account_id"])
        provider = get_provider(account["provider"])
        message_id = job["payload"]["message_id"]
        thread_id = job["payload"].get("thread_id")

        # Per-tenant endpoint overrides apply on the next job without a restart.
        tenant_settings_doc = await store.get_tenant_settings(account["namespace"])
        tagging_endpoint = (
            (tenant_settings_doc or {}).get("tagging_url") or settings.tagging_url
        )
        drafting_endpoint = (
            (tenant_settings_doc or {}).get("drafting_url") or settings.drafter_url
        )

        existing = await store.get_message(account["account_id"], message_id)
        if existing and existing["status"] in TERMINAL_STATUSES:
            return
        if existing is None:
            existing = await store.reserve_message(
                account["account_id"], message_id, thread_id
            )

        canonical = await provider.fetch_thread(account, message_id, thread_id)
        current = next(
            (
                message
                for message in canonical.messages
                if message.message_id == message_id
            ),
            canonical.messages[-1],
        )

        # Store the canonical copy before any gate so the portal can show the
        # body and thread even for skipped and failed messages.
        await store.update_message(
            account["account_id"],
            message_id,
            _canonical_fields(canonical, current),
        )

        if current.from_address.email.lower() == account["email"].lower():
            raise SkipMessage("Message was sent by the mailbox itself")

        if not account.get("tagging_enabled", True):
            await store.update_message(
                account["account_id"],
                message_id,
                {
                    "status": "skipped",
                    "error": "Tagging is disabled for this mailbox",
                },
            )
            return

        # A retry after a labelling or drafting failure reuses the tags already fetched.
        if existing.get("tagging_run_id"):
            tags = [Tag.model_validate(tag) for tag in existing["tags"]]
            tagging_run_id = existing["tagging_run_id"]
        else:
            response = await tag_email(canonical, url=tagging_endpoint)
            tags = response.tags
            tagging_run_id = response.run_id
            await store.update_message(
                account["account_id"],
                message_id,
                {
                    "status": "classified",
                    "thread_id": canonical.thread_id or thread_id,
                    "tags": [tag.model_dump() for tag in tags],
                    "tagging_run_id": tagging_run_id,
                    "tagging_endpoint": tagging_endpoint,
                    "error": None,
                },
            )

        applied = await provider.apply_labels(
            account, message_id, [tag.tag for tag in tags]
        )
        await store.update_message(
            account["account_id"],
            message_id,
            {
                "status": "tagged",
                "thread_id": canonical.thread_id or thread_id,
                "labels": applied,
                "error": None,
            },
        )

        if not account.get("drafting_enabled", True):
            await store.update_message(
                account["account_id"],
                message_id,
                {
                    "status": "skipped",
                    "error": "Drafting is disabled for this mailbox",
                },
            )
            return

        # The reply output is stored before the provider action so retries reuse
        # the same drafter run_id as the idempotency key.
        reply = existing.get("reply")
        if reply is None:
            skip_reason = _reply_skip_reason(account, canonical, current)
            if skip_reason is not None:
                reply = {"action": "none", "skipped_reason": skip_reason}
                await store.update_message(
                    account["account_id"],
                    message_id,
                    {"status": "no_reply", "reply": reply, "error": None},
                )
                return

            draft = await draft_email(canonical, tags, url=drafting_endpoint)
            reply = draft.model_dump(mode="json")
            if reply["action"] != "none" and not reply.get("body"):
                # Keep the drafter run for the portal even though the reply is
                # unusable.
                await store.update_message(
                    account["account_id"],
                    message_id,
                    {
                        "reply": reply,
                        "drafting_run_id": reply["run_id"],
                        "drafting_endpoint": drafting_endpoint,
                    },
                )
                raise DraftingError(
                    "Drafting service returned an empty body", transient=False
                )
            await store.update_message(
                account["account_id"],
                message_id,
                {
                    "reply": reply,
                    "drafting_run_id": reply["run_id"],
                    "drafting_endpoint": drafting_endpoint,
                    "error": None,
                },
            )

        if reply.get("action") == "none":
            await store.update_message(
                account["account_id"],
                message_id,
                {"status": "no_reply", "reply": reply, "error": None},
            )
            return

        result = await self._deliver_reply(
            account, provider, canonical, current, reply
        )
        status = "drafted" if reply["action"] == "draft" else "sent"
        stored_reply = {
            **reply,
            "provider_message_id": result.provider_message_id,
            "thread_id": result.thread_id,
            "draft_id": result.draft_id,
        }
        await store.update_message(
            account["account_id"],
            message_id,
            {"status": status, "reply": stored_reply, "error": None},
        )

    async def _deliver_reply(
        self,
        account: dict,
        provider,
        canonical: CanonicalEmail,
        current: EmailMessage,
        reply: dict,
    ) -> ReplyResult:
        account_id = account["account_id"]
        key = reply["run_id"]
        action = reply["action"]
        known = await store.get_send(account_id, key)
        if known and known.get("status") in ("drafted", "sent"):
            return ReplyResult(
                provider_message_id=known["provider_message_id"],
                thread_id=known.get("thread_id"),
                draft_id=known.get("draft_id"),
            )

        # A crash after Gmail sent the reply leaves it visible in the thread.
        existing_reply = _existing_auto_reply(account, canonical, current)
        if existing_reply is not None:
            result = ReplyResult(
                provider_message_id=existing_reply.message_id or key,
                thread_id=canonical.thread_id,
            )
            record = _send_record(account, canonical, current, reply, "sent", result)
            if known is None:
                await store.create_send(record)
            else:
                await store.update_send(
                    account_id,
                    key,
                    {
                        "status": "sent",
                        "provider_message_id": result.provider_message_id,
                        "thread_id": result.thread_id,
                        "error": None,
                    },
                )
            return result

        record = _send_record(account, canonical, current, reply, "sending")
        if known is None:
            if not await store.create_send(record):
                current_send = await store.get_send(account_id, key)
                if current_send and current_send.get("status") in ("drafted", "sent"):
                    return ReplyResult(
                        provider_message_id=current_send["provider_message_id"],
                        thread_id=current_send.get("thread_id"),
                        draft_id=current_send.get("draft_id"),
                    )
                raise ProviderError(
                    "Reply is already being processed", transient=False
                )
        else:
            await store.update_send(
                account_id,
                key,
                {"status": "sending", "action": action, "error": None},
            )

        request = ReplyRequest(
            message_id=current.message_id or "",
            thread_id=canonical.thread_id or "",
            recipient=_reply_recipient(current),
            subject=_reply_subject(canonical.subject),
            in_reply_to=current.internet_message_id,
            references=_reply_references(current),
            body=reply["body"],
            body_format=reply["format"],
        )
        try:
            if action == "draft":
                result = await provider.create_draft(account, request)
            else:
                result = await provider.send_reply(account, request)
        except ProviderError as exc:
            await store.update_send(
                account_id, key, {"status": "failed", "error": str(exc)}
            )
            raise

        await store.update_send(
            account_id,
            key,
            {
                "status": "drafted" if action == "draft" else "sent",
                "provider_message_id": result.provider_message_id,
                "thread_id": result.thread_id,
                "draft_id": result.draft_id,
                "error": None,
            },
        )
        return result

    async def _renew_account(self, job: dict) -> None:
        account = await self._active_account(job["account_id"])
        provider = get_provider(account["provider"])
        watch = await provider.renew_watch(account)
        await store.update_account(account["account_id"], {"watch": watch})

    async def _active_account(self, account_id: str) -> dict:
        account = await store.get_account(account_id)
        if account is None:
            raise ProviderError("Account no longer exists", transient=False)
        if account["status"] != "active":
            raise ProviderError(
                f"Account is {account['status']}", transient=False
            )
        return account

    async def _mark_needs_reauth(self, account_id: str, error: str) -> None:
        await store.update_account(
            account_id, {"status": "needs_reauth", "last_error": error}
        )

    async def _record_failure(
        self,
        job: dict,
        error: str,
        *,
        tagging_run_id: str | None = None,
        drafting_run_id: str | None = None,
    ) -> None:
        if job["job_type"] != "process_message":
            return
        fields: dict = {"status": "failed", "error": error}
        if tagging_run_id:
            fields["tagging_run_id"] = tagging_run_id
        if drafting_run_id:
            fields["drafting_run_id"] = drafting_run_id
        await store.update_message(
            job["account_id"],
            job["payload"]["message_id"],
            fields,
        )

    async def _mark_skipped(self, job: dict, reason: str) -> None:
        if job["job_type"] != "process_message":
            return
        await store.update_message(
            job["account_id"],
            job["payload"]["message_id"],
            {"status": "skipped", "error": reason},
        )

    async def _maintenance_loop(self) -> None:
        while not self._stopping.is_set():
            try:
                reaped = await store.reap_expired_jobs()
                if reaped:
                    logger.warning("Requeued %s jobs with expired leases", reaped)
                await self._schedule_renewals()
            except Exception:
                logger.exception("Maintenance pass failed")
            await asyncio.sleep(MAINTENANCE_INTERVAL_SECONDS)

    async def _schedule_renewals(self) -> None:
        now = utcnow()
        for account in await store.list_active_accounts():
            expires_at = (account.get("watch") or {}).get("expires_at")
            if expires_at is None:
                continue
            provider = get_provider(account["provider"])
            if expires_at - now <= provider.renew_margin:
                await store.enqueue_job("renew_account", account["account_id"])


def _canonical_fields(
    canonical: CanonicalEmail, current: EmailMessage
) -> dict:
    """Canonical content stored on the message document for the portal."""
    snippet_source = current.body_text or ""
    return {
        "from_address": current.from_address.model_dump(),
        "to": [address.model_dump() for address in current.to],
        "cc": [address.model_dump() for address in current.cc],
        "subject": canonical.subject,
        "received_at": current.received_at,
        "body_text": current.body_text,
        "body_html": current.body_html,
        "snippet": snippet_source[:160],
    }


def _reply_skip_reason(
    account: dict, canonical: CanonicalEmail, current: EmailMessage
) -> str | None:
    """Connector-owned reply gates: no self replies, no automated/bulk replies."""
    if not canonical.thread_id:
        return "thread_unknown"
    auto_submitted = (current.auto_submitted or "").strip().lower()
    if auto_submitted and auto_submitted != "no":
        return "automated"
    precedence = (current.precedence or "").strip().lower()
    if precedence in AUTOMATED_PRECEDENCE:
        return "bulk"
    if current.list_id:
        return "mailing_list"
    if current.from_address.email.lower() == account["email"].lower():
        return "self"
    recipient = _reply_recipient(current)
    if recipient.email.lower() == account["email"].lower():
        return "self"
    return None


def _reply_recipient(current: EmailMessage):
    return current.reply_to[0] if current.reply_to else current.from_address


def _reply_subject(subject: str) -> str:
    stripped = (subject or "").strip()
    if not stripped:
        return "Re:"
    if stripped.lower().startswith("re:"):
        return stripped
    return f"Re: {stripped}"


def _reply_references(current: EmailMessage) -> list[str]:
    references = list(current.references)
    if current.internet_message_id and current.internet_message_id not in references:
        references.append(current.internet_message_id)
    return references


def _existing_auto_reply(
    account: dict, canonical: CanonicalEmail, current: EmailMessage
) -> EmailMessage | None:
    try:
        target_index = canonical.messages.index(current)
    except ValueError:
        target_index = len(canonical.messages) - 1
    own_email = account["email"].lower()
    for message in canonical.messages[target_index + 1 :]:
        if (
            message.from_address.email.lower() == own_email
            and (message.auto_submitted or "").strip().lower() == "auto-replied"
        ):
            return message
    return None


def _send_record(
    account: dict,
    canonical: CanonicalEmail,
    current: EmailMessage,
    reply: dict,
    status: str,
    result: ReplyResult | None = None,
) -> dict:
    timestamp = utcnow()
    return {
        "send_id": uuid.uuid4().hex,
        "account_id": account["account_id"],
        "idempotency_key": reply["run_id"],
        "thread_id": canonical.thread_id,
        "in_reply_to": current.internet_message_id,
        "action": reply["action"],
        "status": status,
        "provider_message_id": (
            result.provider_message_id if result is not None else None
        ),
        "draft_id": result.draft_id if result is not None else None,
        "error": None,
        "created_at": timestamp,
        "updated_at": timestamp,
    }
