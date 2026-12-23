# MyFXJournal

Full-stack trading journal and performance analytics web application for CFD/FX and Futures traders. Previously operated as a free beta at `myfxjournal.com` (now archived and unhosted as a portfolio repository).

## Engineering Capabilities

- **Full-stack trading journal & performance analytics** — Flask, Jinja templates, and Lightweight Charts with multi-account CFD/FX and Futures workflows, cash-flow-aware running PnL, session/pair/weekday breakdowns, and bundle-aware metrics.
- **PostgreSQL relational database architecture** — SQLAlchemy ORM across 30 models and 64 Alembic migrations enforcing foreign-key lifecycle rules, account isolation, and cleanup tombstones, with a SQLite fallback for local development and testing.
- **MetaTrader 5 integration & trade synchronization** — Read-only investor credentials encrypted at rest with Fernet, per-account Windows VM terminal orchestration, broker-server clock offset probing, and M5 OHLC bar caching with derived M15 chart replay.
- **Celery & Redis asynchronous background processing** — Self-paced 30-second Beat sweep with task expiry and backlog guards, VM-scoped queues (`mt5_priority.<vm>`, `mt5_sync.<vm>`, `mt5_setup.<vm>`), Redis locks/caching, and rate-limit storage.
- **MT5 & Tradovate/Topstep imports and deduplication** — Auto-detected parsers for MT5 XLSX, Tradovate CSV, and Topstep CSV plus live MT5 sync; deterministic `import_dedupe_key` pre-filtering prevents mixed duplicate/new uploads from rolling back valid rows. Includes CFD alias canonicalization and an exchange-verified futures contract/tick catalog.
- **Deterministic metrics + LLM-assisted qualitative analysis** — Deterministic trade-bundle grouping, sizing-shift classification, execution/outcome archetypes, and bar-derived market context feed a persisted two-pass OpenAI weekly review (diagnosis → plain-English rewrite) and review-scoped follow-up chat with inline trade/bundle citations.
- **Account isolation, authentication & strategy management** — User- and trade-account-scoped queries, email verification and email-change confirmation tokens, optional Google OAuth, password reset, CSRF protection, rate limiting, versioned strategies/playbooks, and a centrally enforced read-only admin support view.

## Screenshots

### Dashboard & Weekly AI Review
MT5 sync status tracker, persisted weekly AI review with inline trade/bundle citations, rolling trends, account KPI cards, and trade table.

![MyFXJournal Dashboard](static/images/features/dashboard.png)

### Performance Analytics
Account-scoped KPI summary grid with session performance chart and breakdown table.

![MyFXJournal Performance Analytics](static/images/features/analytics.png)

### Trade Chart Replay
Lightweight Charts M5/M15 candlestick replay with entry/exit markers and SL/TP price lines.

![MyFXJournal Chart Replay](static/images/features/replay-chart.png)

## Architecture Overview

```text
[Browser]
   |  HTTPS
   v
[Flask / Gunicorn Web Service]
   |--> [PostgreSQL]        Durable app data (SQLAlchemy + Alembic; SQLite locally)
   |--> [Redis]             Celery broker/results, locks, cache, rate limiting
   |--> [Resend / OAuth]    Transactional email & optional Google OAuth
   |--> [OpenAI API]        Weekly AI review & review-scoped follow-up chat

[Celery Worker + Beat (Linux)]
   |--> default `celery` queue: weekly AI generation, check-in cleanup, health checks
   |--> Beat publishes self-paced 30s MT5 sync sweep into Redis

[Windows VM Celery Workers (--pool=solo --concurrency=1)]  <--> same Redis
   |--> VM-scoped queues: mt5_priority.<vm>, mt5_sync.<vm>, mt5_setup.<vm>
   |--> Launches/verifies MetaTrader 5 terminals, syncs deals/positions & M5 bars
   |--> POSTs normalized payloads to secret-gated Flask internal APIs (MT5_SYNC_SECRET)
```

MT5 Python sessions keep process-global state, so Windows MT5 workers run with `solo` concurrency (`1`) and consume VM-scoped queues derived from each account's assigned `vm_id`.

## Product Adoption

During its free beta, MyFXJournal reached approximately **100 total users**, of whom approximately **10–15 registered and logged trades**. Usage was intermittent rather than consistently active. The service operated without paid billing or recurring paying customers and is no longer publicly hosted.

## Local Setup

No production credentials are required to run the web app locally. SQLite, console email delivery, and in-memory rate limiting work out of the box.

1. Create and activate a virtual environment:

   ```bash
   python -m venv .venv
   # Windows PowerShell
   .venv\Scripts\Activate.ps1
   # macOS / Linux
   source .venv/bin/activate
   ```

2. Install dependencies (`MetaTrader5` and `pywinauto` are automatically skipped outside Windows):

   ```bash
   pip install -r requirements.txt
   ```

3. Copy the example environment file and optionally set local values:

   ```bash
   cp .env.example .env
   ```

   Defaults in `.env.example` use SQLite (`sqlite:///FXJournal.db`), `EMAIL_PROVIDER=console`, `EMAIL_SEND_ENABLED=0`, and in-memory rate limiting. Leave `OPENAI_API_KEY`, `REDIS_URL`, `RESEND_API_KEY`, and Google OAuth variables blank unless testing those integrations.

4. Apply database migrations:

   ```bash
   flask --app app db upgrade
   ```

5. Start the development server:

   ```bash
   flask --app app run
   ```

Open `http://localhost:5000`.

## Testing

The repository includes 64 pytest modules covering trading math, import parsing and deduplication, auth/access control, admin operations, MT5 lifecycle/sync orchestration, analytics/running PnL, and AI payload/chat pipelines.

```bash
pytest -q
```

GitHub Actions (`.github/workflows/ci.yml`) runs dependency installation, a fresh SQLite Alembic upgrade + boot smoke check, and the full pytest suite on pushes and pull requests to `main`.

## Known Limitations

- **Windows-only MT5 execution:** The MetaTrader 5 Python API requires an interactive Windows desktop session and a `solo` Celery worker pool; live MT5 sync does not run on Linux containers.
- **PostgreSQL production target:** Production ran on PostgreSQL. SQLite is supported for local development and CI, including batch-mode compatibility shims for migrations `20260411_0039` and `20260510_0057`.
- **Single-process pending signup state:** `PENDING_REGISTRATIONS` is stored in memory, assuming a single web process during signup verification.
- **External integrations optional locally:** Live MT5 sync requires Redis and Windows VM workers; AI weekly reviews and follow-up chat require `OPENAI_API_KEY`; real email delivery requires `RESEND_API_KEY`.
- **Hosted deployment retired:** `myfxjournal.com` and billing/checkout flows are inactive; this repository is maintained for portfolio review.

## AI-Assisted Development Disclosure

This project was built with substantial AI assistance (ChatGPT, OpenAI Codex, and Claude). AI tools generated and iterated on a large share of the application code, templates, migration scripts, and automated tests.

I owned the product concept and requirements, domain rules (CFD/futures math, bundle-aware metrics, read-only MT5 safety model), overall system architecture (multi-tier Render + Windows VM Celery topology, VM-scoped queues, deterministic-before-LLM review pipeline), production deployment and operations, debugging of live sync/broker issues, and final verification.
