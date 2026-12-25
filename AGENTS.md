# Agent Guide — Email Connector

Read `README.md` and `DESIGN.md` before changing behavior. This file is a quick
orientation; the README is the API/config reference.

## What this repo owns

- Mailbox OAuth for Gmail and Outlook, encrypted token storage, refresh and
  reconnection handling.
- Provider push/webhook verification, incremental sync, canonical email
  normalization, and the MongoDB-backed job worker.
- Calling the tagging service (`POST /v1/tag`) and drafting service
  (`POST /v1/draft`) from its worker.
- Applying returned tags as Gmail labels or Outlook categories.
- Creating Gmail/Outlook drafts or sending threaded replies, reply gates
  (automated/bulk mail, self-mail, one automatic reply per inbound message),
  `Auto-Submitted: auto-replied`, MIME/thread headers, and idempotent delivery.
- Message/account/job/send state and admin API.

It does **not** contain tagging graphs or drafting/template generation logic.

## Local workspace links

- Sibling docs: `../email-tagging/README.md`, `../email-drafter/README.md`,
  `../control-plane/DESIGN.md`, `../control-plane/INTEGRATIONS.md`, and root
  `../AGENTS.md`.
- Upstream: <https://github.com/Jai-Keshav-Sharma/email-connector>

## Run and test

```bash
uv sync
uv run uvicorn app.main:app --host 0.0.0.0 --port 8001
uv run --frozen pytest -q
```

- Local three-service layout uses connector host port `8001`, tagging on
  `8000`, and drafter on `8002`; the connector `.env.example` points
  `TAGGING_BASE_URL` and `DRAFTER_BASE_URL` at those addresses.
- Tests live in `tests/` (`uv run --frozen pytest -q` currently passes).
  New connector work must include automated tests.
- `GET /health` is unauthenticated and returns `{"status": "ok"}`.
- `/admin/*` uses `X-API-Key: <ADMIN_API_KEY>`; `API_KEY` is required by
  settings but `/v1/*` has no routes in this service currently.
- The container exposes port `8000`; publish it with `-p 8001:8000` locally or
  use the public HTTPS ingress in deployment.

## Config and data

- Default Mongo DB: `email_connector`; collections: `accounts`, `jobs`,
  `messages`, `oauth_states`, `sends`, `tenant_settings` (names configurable
  via env).
- Provider setup and env vars: see README sections "Provider setup" and
  "Environment variables". `PUBLIC_BASE_URL` must be a stable public HTTPS
  origin in production; OAuth callback and webhook URLs derive from it.
- `TOKEN_ENCRYPTION_KEY` must remain stable; changing it requires reconnecting
  mailboxes. OAuth tokens are encrypted in `accounts` and never returned by
  admin endpoints.
- Existing admin routes are `POST /admin/accounts`, `GET /admin/accounts`,
  `POST /admin/account/delete`, and `POST /admin/account/sync`. OAuth callback
  and webhook routes are public.
- Public OAuth link state is single-use and expires after 10 minutes.
- `POST /admin/accounts` creates a pending account and returns
  `{account_id, auth_url}`; the client must open the link and consent as the
  actual mailbox account. Existing mail is not backfilled.
- Message statuses include `pending`, `classified`, `tagged`, `drafted`,
  `sent`, `no_reply`, `skipped`, and `failed`; see `app/worker.py` and README
  for details.
- Control-plane additions (implemented): per-tenant endpoint URL overrides
  (`tagging_url` / `drafting_url`, full URLs, no per-tenant keys) in the
  `tenant_settings` collection with `GET/POST /admin/tenant-settings`; global
  env is `TAGGING_URL` / `DRAFTER_URL` (full endpoints) and outbound calls use
  the shared `API_KEY`; per-account `tagging_enabled` / `drafting_enabled`
  toggles with `POST /admin/account/toggles`; canonical email content and
  explicit `tagging_run_id` / `drafting_run_id` (including preserved failed-run
  ids) plus `tagging_endpoint` / `drafting_endpoint` on message documents;
  admin read endpoints `GET /admin/messages`, `POST /admin/message/get`,
  `POST /admin/thread/get`.

## Rules

- Every new feature or bug fix needs automated tests in `tests/`.
- Update `README.md` and/or `DESIGN.md` when changing API shapes, webhooks,
  OAuth scopes, env vars, provider behavior, data fields, or delivery gates.
- Keep docs/examples aligned with repository conventions: use
  `gemini-3.5-flash-lite` / `gemini-embedding-2` in examples where relevant;
  avoid model-limitation, free-tier, or testing-rationale commentary.
- Never print, copy, or commit `.env` contents or decrypted OAuth tokens. Use
  `.env.example` for variable names and placeholders.
- Preserve sent/reply safety gates and idempotency; do not add speculative
  delivery paths without tests and design notes.
- Short commit messages, no LLM/assistant attribution.
