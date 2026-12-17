# Email Connector — Design Notes

Status: **design agreed, v1 implemented.**
Last updated: 2026-12-16
Purpose: capture every agreed decision so nothing is lost between sessions.

---

## 1. Goal

Self-hosted service that connects Gmail and Outlook mailboxes to the tagging
service, then writes the returned tags back as provider labels/categories.

It is the **only** service that holds mailbox credentials and the **only** one
that calls Gmail or Microsoft Graph. The tagging service stays provider-free.

Later, the same service will call the auto-reply service and send the reply. That
is one more HTTP call and one send endpoint; nothing else in this design changes.

Shape: separate repository, separate deployable, built like the tagging service —
FastAPI, async Python, one container, MongoDB for all state.

---

## 2. Scope

**v1**

- OAuth connect for Gmail and Outlook; refresh and re-auth handling.
- Push notifications: Gmail through Google Pub/Sub, Outlook through Graph
  subscriptions.
- Incremental sync: Gmail `history.list`, Graph `messages/delta`.
- Normalize provider payloads into the canonical email event.
- Call the tagging service and apply the returned tags.
- Durable jobs, dedupe, retries, lease-based worker.
- Health and admin endpoints.

**Not in v1**

- Sending replies. The `POST /v1/send` contract is defined here but not
  implemented.
- Attachments.
- Backfill of mail that arrived before the mailbox was connected.
- Dashboard or web UI.
- Per-tenant OAuth apps. One app per deployment.

---

## 3. Architecture

```
Gmail ──Pub/Sub push──┐
                      ├─▶ webhook route ──▶ jobs (Mongo) ──▶ worker ──▶ tagging service
Graph ────push────────┘                                        │
                                                               ├─▶ Gmail labels / Graph categories
                                                               └─▶ (later) auto-reply, then send
```

One process: the FastAPI app plus background worker tasks started in the
lifespan. One uvicorn worker, like the tagging service. All state is in Mongo, so
running several replicas is safe — job claiming is atomic. No second container.

The webhook route does no provider work. It verifies the request, writes a job,
and returns 200 in milliseconds. Everything slow happens in the worker.

---

## 4. Configuration

| Variable | Default | Purpose |
|---|---|---|
| `MONGODB_URI` | required | Mongo connection string. |
| `MONGODB_DB` | `email_connector` | Database name. |
| `API_KEY` | required | Protects `/v1/*` (the future send endpoint). |
| `ADMIN_API_KEY` | required | Protects `/admin/*`. |
| `TAGGING_BASE_URL` | required | e.g. `http://email-tagging:8000`. |
| `TAGGING_API_KEY` | required | The tagging service's `API_KEY`. |
| `PUBLIC_BASE_URL` | required | Public HTTPS origin; webhook and OAuth URLs derive from it. |
| `GOOGLE_CLIENT_ID` | required for Gmail | OAuth client. |
| `GOOGLE_CLIENT_SECRET` | required for Gmail | OAuth client secret. |
| `GOOGLE_PUBSUB_TOPIC` | required for Gmail | Full topic name, e.g. `projects/my-project/topics/gmail-push`. |
| `GOOGLE_PUBSUB_AUDIENCE` | required for Gmail | Expected audience of the Pub/Sub push OIDC token. |
| `MICROSOFT_CLIENT_ID` | required for Outlook | Entra app client id. |
| `MICROSOFT_CLIENT_SECRET` | required for Outlook | Entra app secret. |
| `MICROSOFT_TENANT` | `common` | `common`, `organizations`, `consumers`, or a tenant id. |
| `TOKEN_ENCRYPTION_KEY` | required | Fernet key used to encrypt stored tokens. |
| `LABEL_PREFIX` | empty | Prepended to every label/category name. |
| `WORKER_POLL_MS` | `1000` | How often the worker looks for a job. |
| `WORKER_CONCURRENCY` | `4` | Jobs processed at once. |

Collection names are env-configurable, same as the tagging service:
`MONGODB_ACCOUNTS_COLLECTION`, `MONGODB_JOBS_COLLECTION`,
`MONGODB_MESSAGES_COLLECTION`, `MONGODB_STATES_COLLECTION`,
`MONGODB_SENDS_COLLECTION`.

Redirect URI: `{PUBLIC_BASE_URL}/oauth/{provider}/callback`. It must be
registered in the Google and Microsoft apps exactly.

---

## 5. OAuth

### Flow

1. `POST /admin/accounts` with `{namespace, provider}` creates a pending account
   and returns `{account_id, auth_url}`.
2. The admin opens `auth_url` in a browser and approves the permissions.
3. The provider redirects to `/oauth/{provider}/callback?code=...&state=...`.
4. The callback validates `state` (single use, 10-minute TTL), exchanges the
   code, reads the mailbox address and provider account id, activates the
   account, and starts the watch/subscription.
5. The callback returns a small HTML page: "Mailbox connected."

The mailbox address is learned only in the callback; the admin never types an
email address. The pending record exists so the callback knows which namespace
to attach the mailbox to; it is removed if the callback fails.

### Scopes

Requested from day one, so connecting again is never needed when sending ships.

- **Google:** `gmail.modify`, `gmail.send`.
  Auth URL uses `access_type=offline` and `prompt=consent` so a refresh token is
  always returned.
- **Microsoft:** `offline_access`, `Mail.ReadWrite`, `Mail.Send`, `User.Read`.

`gmail.modify` does not include sending and `Mail.ReadWrite` does not include
sending; send is always a separate scope.

### Tokens

Refresh token and access token are encrypted with Fernet
(`cryptography`) using `TOKEN_ENCRYPTION_KEY` and stored on the account doc.
Access tokens are refreshed when they expire within five minutes.

`invalid_grant` on refresh means the user revoked access: the account is marked
`needs_reauth`, its pending jobs stop, and the admin reconnects it. Nothing
retries forever against a dead grant.

### Watch / subscription

- **Gmail:** `users.watch` with `topicName` and `labelIds=["INBOX"]`. Returns
  `historyId` and `expiration`. Renewed once a day; Gmail stops delivering after
  seven days without renewal.
- **Outlook:** `POST /subscriptions` on `/me/mailFolders('Inbox')/messages`,
  `changeType: "created"`, with `notificationUrl`, `lifecycleNotificationUrl`,
  and a random `clientState`. Microsoft caps message subscriptions at a few
  days, so it is renewed before expiry.

### Starting point

Connecting a mailbox does **not** tag existing mail. The connector stores the
current position and processes only what arrives afterwards.

- Gmail: the `historyId` returned by `watch`.
- Outlook: run one delta query to obtain a `deltaLink`, discard the returned
  messages, store the link.

---

## 6. Notifications and sync

### Gmail push

Pub/Sub posts `{"message": {"data": "<base64>"}}`. The decoded data is
`{"emailAddress": "...", "historyId": "..."}`.

The request carries an OIDC token in `Authorization: Bearer`. It is verified
with Google's public keys: issuer `accounts.google.com`, audience equal to
`GOOGLE_PUBSUB_AUDIENCE`. Anything else is rejected with 401.

The account is looked up by `emailAddress`. Unknown mailboxes return 200 and are
ignored — the notification may belong to another deployment.

### Outlook push

- **Validation:** Microsoft sends a request with a `validationToken` query
  parameter when a subscription is created or renewed. The response must be 200
  with the token as `text/plain`, within 10 seconds, with no auth check.
- **Notifications:** `{"value": [{"subscriptionId", "clientState", ...}]}`.
  `clientState` must match the value stored for that subscription; mismatches are
  dropped.
- **Lifecycle:** `reauthorizationRequired` → renew the subscription, or mark
  `needs_reauth` if renewal fails. `subscriptionRemoved` → recreate it.
  `missed` → run a delta sync immediately.

### Sync

- **Gmail:** `users.history.list` from the stored `historyId`, with
  `historyTypes=messageAdded` and `labelId=INBOX`. Pages through the results,
  collects message ids, and stores the newest `historyId` as the cursor.
  A 404 means the history window expired; the cursor is reset to the current
  `historyId` and the gap is logged. Mail older than the window is not recovered.
- **Outlook:** follows `@odata.nextLink` until `@odata.deltaLink` and stores the
  link. A 410 means the delta token expired; the delta restarts from scratch and
  the replay is harmless because of message dedupe.

Only the Inbox is synced. Sent mail, drafts, spam, and trash are never tagged.

Each new message becomes a `process_message` job. One pending job per account is
enough for `sync_account`; repeated notifications while a sync is queued do not
add more.

---

## 7. Canonical email event

A superset of the tagging service's `TagRequest`. The extra fields exist for the
future reply path and are ignored by the tagging service.

```json
{
  "namespace": "acme-ecom",
  "account_id": "acc_7f3c...",
  "source": "gmail",
  "mailbox": "support@acme.com",
  "message_id": "18f2c9b7d1a2",
  "thread_id": "18f2c9a1e4b0",
  "subject": "Re: order 1234",
  "messages": [
    {
      "message_id": "18f2c9b7d1a2",
      "internet_message_id": "<abc123@mail.example.com>",
      "in_reply_to": "<def456@mail.example.com>",
      "references": ["<def456@mail.example.com>"],
      "from": { "name": "Jane Doe", "email": "customer@example.com" },
      "sender": null,
      "to": [ { "name": "Acme Support", "email": "support@acme.com" } ],
      "cc": [],
      "bcc": [],
      "reply_to": [],
      "sent_at": "2026-12-01T10:00:00Z",
      "received_at": "2026-12-01T10:00:02Z",
      "body_text": "I was charged twice for order 1234. Please refund.",
      "body_html": "<p>I was charged twice for order 1234. Please refund.</p>",
      "auto_submitted": null,
      "precedence": null,
      "list_id": null
    }
  ]
}
```

- `message_id` is the provider's immutable id. Every Graph request sends
  `Prefer: IdType="ImmutableId"`.
- `thread_id` is Gmail `threadId` or Graph `conversationId`.
- `messages` is ordered oldest to newest and excludes drafts.
- Gmail threads come from `threads.get`. Outlook conversations come from
  `messages?$filter=conversationId eq '...'&$orderby=sentDateTime asc`, capped at
  100 messages.
- `auto_submitted`, `precedence`, and `list_id` are the raw header values, or
  `null`. They are captured now because they cost nothing at fetch time and the
  reply path needs them.
- `body_text` is the `text/plain` part. If there is none, the HTML is stripped
  with the standard library parser. Messages with no usable text are skipped.
- Attachments are ignored.

The tagging call sends only the fields `TagRequest` accepts; the rest stay in the
connector and travel with the event when the auto-reply service arrives.

---

## 8. Tagging call and labels

`POST {TAGGING_BASE_URL}/v1/tag` with `X-API-Key: {TAGGING_API_KEY}` and a
timeout of 300 seconds.

- 200 → apply the returned tags.
- 404 `tenant_not_found` and other 4xx → permanent failure; the job fails with a
  clear error.
- 5xx, timeouts, and connection errors → retry with backoff.

Label naming: `LABEL_PREFIX + tag`, e.g. `product_inquiry` or `ai/product_inquiry`.

- **Gmail:** labels must exist before they can be applied. The connector lists
  labels (cached briefly in process), creates missing ones, then calls
  `messages.modify` with `addLabelIds`. New labels get the next unused color
  from Gmail's fixed palette, so tags are visually distinct. The API only
  accepts preset hex colors; existing labels without a color are patched on
  first use, and a color already set in Gmail is left alone.
- **Outlook:** categories are plain strings. `PATCH` the message with the union
  of its existing categories and the new names.

Labels are only ever added. A message is tagged once; the dedupe record prevents
reprocessing, so nothing needs to be removed. Applying the same label twice is
harmless.

---

## 9. Worker and jobs

```json
{
  "job_type": "process_message",
  "account_id": "acc_7f3c...",
  "payload": { "message_id": "18f2c9b7d1a2" },
  "status": "pending",
  "attempts": 0,
  "run_at": "...",
  "lease_until": null,
  "last_error": null,
  "created_at": "...",
  "updated_at": "..."
}
```

Claim: `find_one_and_update` on `{status: "pending", run_at <= now}`, sorted by
`run_at`, setting `status: "running"`, `lease_until = now + 5 min`, and
incrementing `attempts`. Atomic, so several replicas never take the same job.

Reaper: every 60 seconds, jobs still `running` with an expired lease go back to
`pending`. This is what makes a crash or a container restart safe.

Job types:

- `sync_account` — pull changes for one account and enqueue `process_message`.
- `process_message` — fetch, normalize, tag, label.
- `renew_account` — extend the Gmail watch or Graph subscription before expiry.

Retries: transient failures (429, 5xx, timeouts, network) are retried with
exponential backoff at 30 s, 2 m, 10 m, 1 h, 6 h; after six attempts the job is
`failed` and the error is kept. Permanent failures (4xx other than 429) fail
immediately. A 401 triggers one token refresh; if it still fails, the account is
marked `needs_reauth`.

Watch and subscription renewal is driven by a periodic maintenance tick over the
accounts collection. When an account's watch is inside its renewal window the
tick enqueues a `renew_account` job, so provider calls stay inside the worker
with leases and retries. A permanent renewal failure marks the account
`needs_reauth`.

---

## 10. API

| Method | Path | Auth | Purpose |
|---|---|---|---|
| `GET` | `/health` | none | `{"status":"ok"}`. Liveness only. |
| `POST` | `/admin/accounts` | `ADMIN_API_KEY` | Start connecting a mailbox; returns `auth_url`. |
| `GET` | `/admin/accounts` | `ADMIN_API_KEY` | List accounts with status and sync position. |
| `POST` | `/admin/account/delete` | `ADMIN_API_KEY` | Body `{account_id}`. Stops the watch, deletes the account. |
| `POST` | `/admin/account/sync` | `ADMIN_API_KEY` | Body `{account_id}`. Queues a sync now. |
| `GET` | `/oauth/{provider}/callback` | none | Provider redirect target; validated by `state`. |
| `POST` | `/webhooks/gmail` | Pub/Sub OIDC | Gmail push. |
| `POST` | `/webhooks/graph` | `clientState` | Outlook notifications and validation. |
| `POST` | `/webhooks/graph/lifecycle` | `clientState` | Outlook lifecycle events. |
| `POST` | `/v1/send` | `API_KEY` | Reserved; not implemented in v1. |

No ids in URL paths, same convention as the tagging service; the OAuth callbacks
are the only exception because the provider defines them. Errors use the same
envelope:

```json
{ "error": { "code": "...", "message": "..." } }
```

### Reserved send contract

```json
{
  "namespace": "acme-ecom",
  "account_id": "acc_7f3c...",
  "thread_id": "18f2c9a1e4b0",
  "in_reply_to": "<abc123@mail.example.com>",
  "body_text": "Thanks, your replacement is on the way.",
  "idempotency_key": "run_6f1c9a2b8d3e4f5a"
}
```

Returns `{send_id, provider_message_id, thread_id}`.

The connector is the gate for sending: account active, thread known, no earlier
send for this idempotency key, inbound message not automated (`Auto-Submitted`,
`Precedence`, `List-Id`), sender is not our own mailbox, and one automatic reply
per inbound message. Outgoing replies carry `Auto-Submitted: auto-replied`.
Gmail sends a MIME message with `In-Reply-To`, `References`, and `threadId`.
Outlook uses `POST /me/messages/{id}/reply`, which threads natively.

---

## 11. MongoDB layout

### `accounts`

```json
{
  "account_id": "acc_7f3c...",
  "namespace": "acme-ecom",
  "provider": "gmail",
  "email": "support@acme.com",
  "provider_account_id": "...",
  "tokens": {
    "refresh_token": "<encrypted>",
    "access_token": "<encrypted>",
    "expires_at": "..."
  },
  "scopes": ["gmail.modify", "gmail.send"],
  "status": "active",
  "cursor": { "history_id": "12345" },
  "watch": { "expires_at": "..." },
  "created_at": "...",
  "updated_at": "..."
}
```

`provider` is `gmail` or `outlook`. `status` is `pending` before OAuth
completes, `active` while syncing, `needs_reauth` when the grant is dead, and
`error` if notification setup failed during the OAuth callback. Outlook accounts
store `subscription_id` and `client_state` in `watch` and
`cursor.delta_link` instead of `history_id`.

### `jobs`

As shown in §9. Indexes: `(status, run_at)`, `account_id`, and a partial unique
index on `(job_type, account_id, payload.message_id)` where `active` is `true`.
`active` flips to `false` when a job finishes or fails permanently, so the
unique index is the dedupe gate for all three job types.

### `messages` (dedupe)

```json
{
  "account_id": "acc_7f3c...",
  "message_id": "18f2c9b7d1a2",
  "thread_id": "18f2c9a1e4b0",
  "status": "tagged",
  "tags": [ { "tag": "payment_issue", "confidence": 0.91 } ],
  "labels": ["payment_issue"],
  "run_id": "...",
  "error": null,
  "created_at": "...",
  "updated_at": "..."
}
```

Unique index `(account_id, message_id)`. This is the duplicate gate: a message is
processed once no matter how many notifications arrive or how often a delta is
replayed.

Status moves `pending` → `classified` (tagging call done, tags and `run_id`
stored) → `tagged` (labels applied), or to `skipped` / `failed` with the reason
in `error`. On a retry after a labelling failure the stored tags are reused, so
the tagging service is called once per message.

### `oauth_states`

`{state, account_id, created_at}` with a TTL index of 10 minutes. The pending
account holds `namespace` and `provider`. Single use.

### `sends` (reserved)

`{send_id, account_id, idempotency_key, thread_id, in_reply_to, status,
provider_message_id, created_at}` with a unique index on
`(account_id, idempotency_key)`. Created in v1 so the send path has a home, not
used until v2.

---

## 12. Why Mongo instead of Redis or RabbitMQ

The connector needs a durable to-do list, not a message broker. Three facts
decided it:

1. **Volume.** A busy support inbox is roughly 100–1,000 emails per day, about
   0.01 jobs per second. Database-backed queues are comfortable below about
   1,000 jobs per second, and workable to a few thousand with tuning. This
   deployment is roughly five orders of magnitude below that.
2. **Precedent.** Clipboard Health runs about 40 million background jobs per week
   on MongoDB (peaking around 850 jobs per second) with `findOneAndUpdate` for
   claiming, a unique index for dedupe, and a reaper for dead workers. That is
   the same design used here.
3. **Operational surface.** Mongo is already required for accounts, dedupe, and
   cursors. Redis or RabbitMQ would add a second stateful service to back up,
   monitor, and secure for no gain at this volume.

The pattern itself is not unusual. Inbound email services all do the same thing:
verify the webhook, store the event durably, return 2xx, and let a worker do the
slow part. MXHook defaults to a Postgres queue, ParsedMail uses a Postgres table,
inbound.new uses Redis with BullMQ. The storage varies; the pattern does not.

The job layer is one small module. If volume ever justifies Redis Streams, that
module is the only thing that changes.

References:

- Big Iron, *The Postgres-as-a-message-queue pattern* —
  <https://www.bigiron.cc/guides/the-postgres-as-a-message-queue-pattern-when-its-fine-when-its-not>
- Clipboard Health, *mongo-jobs* —
  <https://github.com/ClipboardHealth/mongo-jobs>
- MXHook, *Concepts* — <https://docs.mxhook.dev/guide/concepts>
- inbound.new, *Receive email in Node.js with webhooks* —
  <https://inbound.new/guides/receive-email-nodejs>

---

## 13. Security

- `/admin/*` and `/v1/*` use `X-API-Key`, same as the tagging service.
- Webhooks are verified by provider signature/state, never by API key, because
  the caller is Google or Microsoft.
- Tokens are encrypted at rest and never logged.
- The service must run behind HTTPS; both providers require it for webhooks and
  redirect URIs.
- Logs carry account id, message id, and job id — not message bodies.

---

## 14. Deployment

Same shape as the tagging service: multi-stage `python:3.12-slim`, pinned
`uv`, non-root user, one uvicorn worker, `EXPOSE 8000`, `.env` supplied at run
time and never baked in.

Setup the self-hoster performs once:

**Google**
1. Create a Google Cloud project and enable the Gmail API.
2. Configure the OAuth consent screen and publish the app. Leaving it in
   "Testing" makes Google expire refresh tokens after seven days.
3. Create a Web OAuth client; add `{PUBLIC_BASE_URL}/oauth/gmail/callback`.
4. Create a Pub/Sub topic and grant `gmail-api-push@system.gserviceaccount.com`
   the Publisher role.
5. Create a push subscription on that topic pointing at
   `{PUBLIC_BASE_URL}/webhooks/gmail`, with authentication enabled. Use the
   service account email as `GOOGLE_PUBSUB_AUDIENCE`.

**Microsoft**
1. Register an app in Entra ID.
2. Add the redirect URI `{PUBLIC_BASE_URL}/oauth/outlook/callback`.
3. Add delegated permissions `Mail.ReadWrite`, `Mail.Send`, `offline_access`,
   `User.Read`.
4. Create a client secret.

`PUBLIC_BASE_URL` must be reachable from the internet; the connector cannot
receive push notifications behind a private network without a tunnel or reverse
proxy.

---

## 15. Explicit non-goals for v1

- Auto-reply generation or sending.
- Attachments.
- Backfill before connection time.
- Label removal or re-tagging.
- Per-tenant OAuth apps or per-tenant admin users.
- A web UI.
- Multiple providers beyond Gmail and Outlook.

---

## 16. Resolved decisions

- The connector is a separate repository and deployable.
- The connector calls the tagging service synchronously over HTTP. Auto-reply
  will be wired the same way later; no broker sits between the services.
- The connector owns the send boundary and loop prevention. The auto-reply
  service will never hold provider credentials.
- Send scopes are requested from the first consent, so no reconnect is needed
  later.
- Each deployment uses its own Google and Microsoft app; credentials live in
  `.env`.
- Mongo is the job store; no Redis or RabbitMQ.
- One process with an in-process worker; multiple replicas are safe because
  claiming is atomic.
- Only the Inbox is synced, and only mail arriving after connection.
- The full thread is sent to the tagging service.
- Labels are added, never removed.
- Gmail and Outlook ids are stored as immutable provider ids.
