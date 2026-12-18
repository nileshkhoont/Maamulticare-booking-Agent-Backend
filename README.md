# AI Calling Agent — Backend

FastAPI + MongoDB (Beanie) backend for the AI Calling Agent. Calling itself is delegated entirely
to **Sarvam Samvaad** voice agents (`apps.sarvam.ai`) — this service holds business data
(persons, appointments, business_config), decides *when* to call people (the `call_schedules`
queue), places those calls through Sarvam's Instant Outbound API, exposes the HTTP tools the
agents call mid-conversation, and receives Sarvam's call webhooks.

## Setup

```bash
python -m venv .venv
.venv/Scripts/activate      # or: source .venv/bin/activate
pip install -r requirements/dev.txt

cp .env.example .env        # then fill in JWT_SECRET_KEY / AGENT_TOOL_SECRET at minimum
```

Requires a running MongoDB (`MONGODB_URI` in `.env`) for the API, and Redis for the Celery workers.

## First run

```bash
python scripts/create_indexes.py
python scripts/seed_business_config.py   # seeds PLACEHOLDER hours — review before going live
python scripts/seed_admin.py --email admin@example.com --password "change-me-now"

uvicorn app.main:app --app-dir src --reload --port 5000
```

Open http://localhost:5000/docs for the interactive API docs.

## Wiring up Sarvam

The agents, their prompts and their tools are created and edited in the Sarvam dashboard — not
from this codebase.

1. Set `SARVAM_ORG_ID`, `SARVAM_WORKSPACE_ID` and `SARVAM_API_KEY` in `.env`, plus the phone
   connection: `SARVAM_CONNECTION_ID` and `SARVAM_AGENT_PHONE_NUMBER`.
2. Set `PUBLIC_BASE_URL` to this backend's publicly reachable HTTPS URL (Sarvam's servers call
   `agent_tools`/`webhooks` from outside your network — `localhost` will not work here).
3. On each agent, register the `api/v1/endpoints/agent_tools.py` endpoints it uses as tools
   (`POST {PUBLIC_BASE_URL}/api/v1/agent-tools/<name>`, header `X-Tool-Secret: <AGENT_TOOL_SECRET>`).
   Put each agent's id and committed version in `.env`: `SARVAM_MAIN_APP_ID/_VERSION`,
   `SARVAM_WEB_ENQUIRY_APP_ID/_VERSION`, `SARVAM_DAY_BEFORE_APP_ID/_VERSION`,
   `SARVAM_MORNING_APP_ID/_VERSION`.
4. Outbound calls: set `SARVAM_OUTBOUND_WEBHOOK_TOKEN_SECRET` to a long random string. Each call
   is placed with its own webhook URL (`{PUBLIC_BASE_URL}/api/v1/webhooks/sarvam/outbound?...`),
   so nothing has to be set up in the dashboard for it.
5. Inbound calls: in the inbound deployment, save a webhook pointing at
   `POST {PUBLIC_BASE_URL}/api/v1/webhooks/sarvam/inbound` and copy its signing secret
   (`whsec_...`) into `SARVAM_INBOUND_WEBHOOK_SIGNING_SECRET`.

### Moving an existing database from Edesy

Run once after deploying this version: `python scripts/migrate_edesy_fields.py` (moves the old
`edesy_*` fields to `provider_*`). To roll back: deploy the previous (Edesy) version, then run
this script with `--reverse` from this version's checkout.

## Workers

```bash
celery -A app.workers.celery_app worker -l info
celery -A app.workers.celery_app beat -l info
```

## Tests

```bash
pytest
```

Runs against a local MongoDB (`ai_calling_agent_test` database) — no Docker/testcontainers
required.
