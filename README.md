<p align="center">
  <img src="https://img.shields.io/badge/Python-3.12%2B-3776AB?style=for-the-badge&logo=python&logoColor=white" alt="Python 3.12+" />
  <img src="https://img.shields.io/badge/FastAPI-async-009688?style=for-the-badge&logo=fastapi&logoColor=white" alt="FastAPI" />
  <img src="https://img.shields.io/badge/MongoDB-jobs%20%26%20state-47A248?style=for-the-badge&logo=mongodb&logoColor=white" alt="MongoDB" />
  <img src="https://img.shields.io/badge/Docker-port%208000-2496ED?style=for-the-badge&logo=docker&logoColor=white" alt="Docker" />
</p>

<h1 align="center">Email Connector</h1>

<p align="center">
  <strong>Open-source Gmail and Outlook connector for self-hosted email tagging, drafting, and sending.</strong><br/>
  OAuth · push notifications · normalization · labels · drafts and replies
</p>

---

**Most tagging and drafting services stop at the HTTP boundary.** This open-source, self-hosted connector is the other half: it owns the mailbox connection and feeds [Email Tagging](https://github.com/Jai-Keshav-Sharma/email-tagging) and [Email Drafter](https://github.com/Jai-Keshav-Sharma/email-drafter) clean, canonical threads.

It holds the Gmail and Microsoft Graph credentials, receives push notifications, fetches new inbound mail, normalizes it, calls `POST /v1/tag`, writes the returned tags back as Gmail labels or Outlook categories, then calls `POST /v1/draft` and either stages the reply as a provider draft or sends it in the same thread. Neither the tagging nor the drafting service sees a provider API.

<p align="center">
  <a href="#how-it-works">How it works</a> ·
  <a href="#in-gmail">In Gmail</a> ·
  <a href="#quick-start">Quick start</a> ·
  <a href="#connect-a-mailbox">Connect a mailbox</a> ·
  <a href="#drafting-and-replies">Drafting and replies</a> ·
  <a href="#provider-setup">Provider setup</a> ·
  <a href="#admin-api">Admin API</a> ·
  <a href="#project-map">Project map</a> ·
  <a href="#design-notes">Design notes</a>
</p>

---

## How it works

```text
Gmail ──Pub/Sub push──┐
                      ├─▶ webhook route ──▶ jobs (Mongo) ──▶ worker ──▶ tagging service
Graph ────push────────┘                                          │
                                                                 ├─▶ Gmail labels / Graph categories
                                                                 │
                                                                 ├─▶ drafting service
                                                                 └─▶ Gmail drafts · Outlook drafts · send reply
```

1. **Connect.** `POST /admin/accounts` returns a provider authorization URL. After consent, the callback stores encrypted tokens and starts push notifications.
2. **Notify.** Google Pub/Sub or Microsoft Graph posts to the webhook. The route verifies the request, enqueues a `sync_account` job, and returns immediately.
3. **Sync.** The worker pulls only new Inbox messages after the stored cursor and enqueues a `process_message` job per message.
4. **Fetch and normalize.** The provider adapter fetches the full thread (oldest to newest, drafts excluded) and builds the canonical email event.
5. **Tag and label.** The worker calls the tagging service, adds the returned tags as labels or categories, and records the result on the message document.
6. **Gate and draft.** The connector applies its reply gates, calls the drafting service with the canonical email and tags, and stores the returned draft on the message document.
7. **Deliver.** The worker creates a provider draft or sends a threaded reply according to the drafting service's `action` (`draft`, `send`, or `none`); the drafting service never touches provider APIs.

One FastAPI process runs the API and an in-process worker; there is no second container. MongoDB is the only state store, so several replicas are safe because job claiming is atomic. See [DESIGN.md](DESIGN.md) for the full design and decisions.

## In Gmail

The connector creates missing labels and applies every tag returned by the tagging service. A thread can match tags from several buckets at once:

![Gmail thread with payment_issue, product_inquiry, product_issue, quality_issue, and services_inquiry labels](docs/screenshots/gmail-multi-tag.png)

A single-tag thread follows the same path:

![Gmail thread with a product_inquiry label](docs/screenshots/gmail-single-tag.png)

## Quick start

### Run it locally

You need Python 3.12+, [uv](https://docs.astral.sh/uv/), a MongoDB instance, the tagging service, the drafting service, and a provider app (Google, Microsoft, or both).

```bash
git clone https://github.com/Jai-Keshav-Sharma/email-connector.git
cd email-connector
uv sync
cp .env.example .env   # fill in the values
uv run uvicorn app.main:app --host 0.0.0.0 --port 8001
```

Open [http://localhost:8001/docs](http://localhost:8001/docs). On startup the app connects to Mongo, ensures indexes, and starts the worker. The example `.env` uses port `8001` so it can run next to the tagging service on `8000` and the drafting service on `8002`.

`GET /health` returns `{"status": "ok"}` without a key. It does not touch Mongo or providers.

### Run it in a container

```bash
docker build -t email-connector .
docker run --name email-connector --env-file .env -p 8001:8000 email-connector
```

The container exposes port `8000`, runs as a non-root user, and starts a single uvicorn worker. `.env` is not baked into the image; `--env-file .env` supplies the configuration at runtime.

> [!NOTE]
> `MONGODB_URI` must be reachable from inside the container. For Docker Desktop on the host machine, that usually means `host.docker.internal` in the URI; in a compose/Kubernetes setup, use the Mongo service name.

> [!IMPORTANT]
> Keep values in `.env` unquoted. Local dotenv parsing strips quotes, but `docker run --env-file` does not, so `MONGODB_URI="..."` reaches the container with literal quotes and fails URI parsing.

### Environment variables

| Variable | Required | Purpose |
|---|---|---|
| `MONGODB_URI` | Yes | MongoDB connection URI. |
| `MONGODB_DB` | No (`email_connector`) | Mongo database name. |
| `API_KEY` | Yes | Shared processing-plane key: outbound `X-API-Key` for `POST {TAGGING_URL}` and `POST {DRAFTER_URL}` (and reserved for future `/v1/*` routes). |
| `ADMIN_API_KEY` | Yes | Key for `X-API-Key` on `/admin/*` routes. |
| `TAGGING_URL` | No (`http://localhost:8000/v1/tag`) | Global tagging endpoint; overridden per tenant by tenant settings. |
| `DRAFTER_URL` | No (`http://localhost:8002/v1/draft`) | Global drafting endpoint; overridden per tenant by tenant settings. |
| `PUBLIC_BASE_URL` | Yes | Public origin; webhook and OAuth callback URLs derive from it. HTTPS is required by both providers in production. |
| `GOOGLE_CLIENT_ID` | For Gmail | Google OAuth client ID. |
| `GOOGLE_CLIENT_SECRET` | For Gmail | Google OAuth client secret. |
| `GOOGLE_PUBSUB_TOPIC` | For Gmail | Full Pub/Sub topic name, e.g. `projects/my-project/topics/gmail-push`. |
| `GOOGLE_PUBSUB_AUDIENCE` | For Gmail | Expected audience of the Pub/Sub push OIDC token (the push service account email). |
| `MICROSOFT_CLIENT_ID` | For Outlook | Entra app client ID. |
| `MICROSOFT_CLIENT_SECRET` | For Outlook | Entra app client secret. |
| `MICROSOFT_TENANT` | No (`common`) | `common`, `organizations`, `consumers`, or a tenant ID. |
| `TOKEN_ENCRYPTION_KEY` | Yes | Fernet key used to encrypt stored OAuth tokens. |
| `LABEL_PREFIX` | No (empty) | Prepended to every label/category name, e.g. `ai/`. |
| `WORKER_POLL_MS` | No (`1000`) | How often the worker looks for a job. |
| `WORKER_CONCURRENCY` | No (`4`) | Jobs processed at once. |

Collection names are also configurable via `MONGODB_ACCOUNTS_COLLECTION`, `MONGODB_JOBS_COLLECTION`, `MONGODB_MESSAGES_COLLECTION`, `MONGODB_STATES_COLLECTION`, and `MONGODB_SENDS_COLLECTION` (defaults: `accounts`, `jobs`, `messages`, `oauth_states`, `sends`).

Generate a token encryption key once and keep it stable; rotating it requires reconnecting mailboxes:

```bash
uv run python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

## Connect a mailbox

1. Start the OAuth flow:

   ```bash
   curl -sS -X POST http://localhost:8001/admin/accounts \
     -H "X-API-Key: $ADMIN_API_KEY" \
     -H "Content-Type: application/json" \
     -d '{"namespace": "acme-ecom", "provider": "gmail"}'
   ```

   ```json
   {
     "account_id": "7f3c...",
     "auth_url": "https://accounts.google.com/o/oauth2/v2/auth?..."
   }
   ```

2. Open `auth_url` in a browser and approve the requested permissions.
3. The provider redirects to `{PUBLIC_BASE_URL}/oauth/{provider}/callback`. The connector validates the single-use state, exchanges the code, stores encrypted tokens, reads the mailbox address from the provider, creates the watch or Graph subscription, and returns a small confirmation page.

The admin never types an email address, and existing mail is not backfilled: the connector stores the current sync position and processes only mail that arrives afterwards. Reconnecting an existing mailbox updates its credentials and restarts notifications under the same account.

Tags are written as `{LABEL_PREFIX}{tag}`. Gmail labels are created when missing and cached in process. Each Gmail label gets the next unused color from Gmail's allowed label palette; existing connector labels without a color are colored on first use, and colors set in Gmail are left untouched. Outlook categories are merged into the message's existing categories. Labels are only ever added, never removed.

## Drafting and replies

After labels are applied, the worker sends the canonical thread and its tags to the drafting service:

```text
POST {DRAFTER_BASE_URL}/v1/draft
X-API-Key: {DRAFTER_API_KEY}
```

The response drives delivery:

| `action` | Connector behavior |
|---|---|
| `draft` | Creates a reply draft in the same Gmail thread or Outlook conversation. |
| `send` | Sends the reply in the same thread. |
| `none` | Marks the message `no_reply` and leaves the mailbox untouched. |

The drafting service returns `run_id`, `action`, `mode`, `format`, `template_id`, `body`, `missing_placeholders`, and `fallback_reason`. The connector stores that result on the message document before any provider call, so retries reuse the same reply and the same `run_id` as the idempotency key.

The connector owns every send gate:

- the account is active and the thread is known;
- the inbound message is not automated or bulk (`Auto-Submitted`, `Precedence`, `List-Id`);
- the sender and reply recipient are not the connected mailbox;
- one automatic reply per inbound message; an existing automatic reply in the thread is recorded instead of sent again.

Outgoing replies carry `Auto-Submitted: auto-replied`. Gmail receives RFC 2822 MIME with the matching `Subject`, `In-Reply-To`, `References`, and `threadId`; HTML replies use a `text/html; charset=UTF-8` part. Outlook uses `createReply` on the inbound message, patches the draft body, then leaves it as a draft or sends it.

In Gmail, `draft` stages the reply in the thread for review:

![Gmail thread with a product_inquiry label and a generated reply draft](docs/screenshots/gmail-draft-reply.png)

With `send`, the reply is delivered in the same thread; the inbound message can carry several tags at once:

![Gmail thread with payment_issue, product_issue, and quality_issue labels and a sent reply](docs/screenshots/gmail-sent-reply.png)

Delivery is idempotent. The `sends` collection has a unique `(account_id, idempotency_key)` index keyed by the drafting service's `run_id`. Before sending, the worker also looks for an existing automatic reply in the thread, so a crash after a provider send does not produce a duplicate.

Message status moves `pending` → `classified` → `tagged` → `drafted`, `sent`, `no_reply`, or `skipped`. `failed` stays retryable with the usual backoff.

## Provider setup

### Google (Gmail)

1. Create a Google Cloud project and enable the Gmail API.
2. Configure the OAuth consent screen and publish the app.
3. Create a Web OAuth client and add the redirect URI `{PUBLIC_BASE_URL}/oauth/gmail/callback`.
4. Create a Pub/Sub topic and grant `gmail-api-push@system.gserviceaccount.com` the Publisher role.
5. Create a push subscription on that topic pointing at `{PUBLIC_BASE_URL}/webhooks/gmail` with authentication enabled. Put the topic name in `GOOGLE_PUBSUB_TOPIC` and the push service account email in `GOOGLE_PUBSUB_AUDIENCE`.

The service requests `gmail.modify` and `gmail.send` from the first consent, so drafts and replies work without reconnecting.

### Microsoft (Outlook)

1. Register an app in Entra ID.
2. Add the redirect URI `{PUBLIC_BASE_URL}/oauth/outlook/callback`.
3. Add delegated permissions `Mail.ReadWrite`, `Mail.Send`, `offline_access`, and `User.Read`.
4. Create a client secret and put the app ID and secret in `MICROSOFT_CLIENT_ID` and `MICROSOFT_CLIENT_SECRET`.

Graph subscribes to `/me/mailFolders('Inbox')/messages` with a random `clientState` and posts notifications to `{PUBLIC_BASE_URL}/webhooks/graph`. Lifecycle events go to `{PUBLIC_BASE_URL}/webhooks/graph/lifecycle`. The webhook must be publicly reachable over HTTPS.

## Admin API

All admin routes use `X-API-Key: <ADMIN_API_KEY>`. IDs stay in JSON bodies, never in URL paths.

| Route | Body | What it does |
|---|---|---|
| `POST /admin/accounts` | `{"namespace": "...", "provider": "gmail" \| "outlook"}` | Creates a pending account and returns `{account_id, auth_url}`. |
| `GET /admin/accounts` | none | Lists mailboxes with provider, email, status, `tagging_enabled`/`drafting_enabled`, cursor, watch expiry, and last error. No credentials are returned. |
| `POST /admin/account/delete` | `{"account_id": "..."}` | Stops notifications, deletes the account, its pending jobs, and its message records. Returns `{"account_id": "...", "deleted": true}`. |
| `POST /admin/account/sync` | `{"account_id": "..."}` | Queues an immediate delta sync for an active account. Returns `{"account_id": "...", "queued": true}`. |
| `POST /admin/account/toggles` | `{"account_id": "...", "tagging_enabled": bool?, "drafting_enabled": bool?}` | Updates per-mailbox processing toggles (at least one required). Changes apply to queued mail: `tagging_enabled=false` marks new messages terminal `skipped`; `drafting_enabled=false` tags and labels, then marks them `skipped`. Re-enabling does not replay older mail. |
| `GET /admin/messages` | query params | Paginated message summaries (no bodies), newest first. Filters: `namespace`, `account_id`, `status`, `from` (case-insensitive sender match), `received_after`/`received_before` (ISO datetimes), `limit` (1–200, default 50), `cursor`. Returns `{"messages": [...], "next_cursor": ...}`; items are joined with `namespace`, `provider`, `mailbox`. |
| `POST /admin/message/get` | `{"account_id": "...", "message_id": "..."}` | Full message including `body_text`/`body_html`. `404 message_not_found` when absent. |
| `POST /admin/thread/get` | `{"account_id": "...", "thread_id": "..."}` | All messages in the thread with bodies, ordered by `received_at`. `404 message_not_found` when the thread is empty. |
| `GET /admin/tenant-settings` | none | Lists per-tenant endpoint overrides `{namespace, tagging_url, drafting_url, updated_at}`. |
| `POST /admin/tenant-settings` | `{"namespace": "...", "tagging_url": url \| null?, "drafting_url": url \| null?}` | Upserts per-tenant endpoint overrides (full `http(s)` URLs). Present fields replace, `null` clears, omitted fields are preserved. The worker applies overrides on the next job without a restart. |
| `GET /oauth/{provider}/callback` | Provider redirect parameters | Completes OAuth; validated by the single-use `state`. |
| `POST /webhooks/gmail` | Pub/Sub push payload | Verifies the OIDC token and queues a sync for the matching mailbox. |
| `POST /webhooks/graph` | Graph notification or validation request | Echoes `validationToken` on subscription validation; verifies `clientState` and queues a sync. |
| `POST /webhooks/graph/lifecycle` | Graph lifecycle events | Renews subscriptions on `reauthorizationRequired` and `subscriptionRemoved`; syncs on `missed`. |

A mailbox `status` is `pending`, `active`, `needs_reauth`, or `error`. When a refresh token is revoked (`invalid_grant`) or renewing a subscription fails permanently, the account becomes `needs_reauth` and stops processing work until it is reconnected.

### Error envelope

Every error uses a consistent `error` object envelope (`code` and `message`):

```json
{
  "error": {
    "code": "account_not_active",
    "message": "Account is needs_reauth"
  }
}
```

| Status | Code | When |
|---|---|---|
| `400` | `provider_not_configured` | Provider env vars are missing when starting OAuth. |
| `400` | `account_not_active` | Manual sync requested for a non-active account. |
| `400` | `invalid_state` / `oauth_denied` / `bad_request` | OAuth state missing or expired, consent denied, or callback parameters missing. |
| `401` | `unauthorized` | Missing or wrong API key, or an unverified webhook request. |
| `404` | `account_not_found` / `message_not_found` / `not_found` | Unknown account, message, or route. |
| `422` | `validation_error` | Request validation failed. |
| `502` | `connection_failed` | Token exchange, identity lookup, or notification setup failed during OAuth. |

## Project map

| Area | Files | What lives there |
|---|---|---|
| API | `app/main.py`, `app/routes.py`, `app/auth.py`, `app/errors.py` | FastAPI lifespan, health, admin/oauth/webhook routes, API-key guards, error envelope. |
| Config & models | `app/settings.py`, `app/models.py`, `app/normalize.py`, `app/security.py` | Env settings, canonical email and tag models, HTML/address/date parsing, Fernet token encryption. |
| Storage & jobs | `app/db.py`, `app/store.py`, `app/worker.py`, `app/connections.py` | Mongo collections and indexes, account/job/message/send operations, claim/lease/retry worker, OAuth account lifecycle. |
| Providers | `app/providers/base.py`, `app/providers/gmail.py`, `app/providers/outlook.py` | Provider interface, token refresh with one retry on 401, Gmail/Graph adapters for OAuth, watch, sync, thread fetch, labels, drafts, and replies. |
| Service clients | `app/tagging.py`, `app/drafter.py`, `app/http.py` | Tagging and drafting calls with retry classification; shared async HTTP client. |
| Design | `DESIGN.md`, `Dockerfile`, `.env.example` | Design record, container image, environment template. |

## Design notes

- **Push plus durable jobs.** Webhooks only verify and enqueue. All slow provider and tagging calls happen in the worker with leases, retries, and a reaper, so a container restart never loses work.
- **Mongo over a broker.** At support-inbox volume a Mongo-backed job queue is simpler than running Redis or RabbitMQ and is already the store for accounts, cursors, and dedupe. Claiming is atomic through `findOneAndUpdate`.
- **Tag once per message.** A unique `(account_id, message_id)` record is the dedupe gate. If applying labels fails after tagging, the retry reuses the stored tags instead of calling the tagging service again.
- **Reply gates live here.** Mail sent by the mailbox itself is skipped, and automated or bulk mail (`Auto-Submitted`, `Precedence`, `List-Id`) never gets a reply. The connector also allows one automatic reply per inbound message.
- **Drafting is an HTTP call; delivery is provider-owned.** The worker stores the drafting result before touching the provider, then creates a Gmail draft or Outlook draft, or sends a threaded reply. The drafting service never holds provider credentials.
- **Idempotent delivery.** The drafting service's `run_id` is the send key, and the thread is checked for an existing automatic reply before a send, so retries do not duplicate drafts or replies.

---

<p align="center">
  <sub>FastAPI · MongoDB · uv · Docker</sub><br/>
  <sub>Curious why something is built this way? <a href="DESIGN.md">DESIGN.md</a> has the decisions, trade-offs, and alternatives that were left on the table.</sub>
</p>
