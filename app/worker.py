import asyncio
import logging

from app import store
from app.models import Tag
from app.providers import get_provider
from app.providers.base import ProviderError, ReauthRequired, SkipMessage, utcnow
from app.settings import settings
from app.tagging import TaggingError, tag_email

logger = logging.getLogger("app")

MAINTENANCE_INTERVAL_SECONDS = 60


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
            await self._record_failure(job, str(exc))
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

        existing = await store.get_message(account["account_id"], message_id)
        if existing and existing["status"] in ("tagged", "skipped"):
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
        if current.from_address.email.lower() == account["email"].lower():
            raise SkipMessage("Message was sent by the mailbox itself")

        # A retry after a labelling failure reuses the tags already fetched.
        if existing["run_id"]:
            tags = [Tag.model_validate(tag) for tag in existing["tags"]]
            run_id = existing["run_id"]
        else:
            response = await tag_email(canonical)
            tags = response.tags
            run_id = response.run_id
            await store.update_message(
                account["account_id"],
                message_id,
                {
                    "status": "classified",
                    "thread_id": canonical.thread_id or thread_id,
                    "tags": [tag.model_dump() for tag in tags],
                    "run_id": run_id,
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

    async def _record_failure(self, job: dict, error: str) -> None:
        if job["job_type"] != "process_message":
            return
        await store.update_message(
            job["account_id"],
            job["payload"]["message_id"],
            {"status": "failed", "error": error},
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
