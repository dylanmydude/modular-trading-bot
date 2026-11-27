# Modular Trading Bot

![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-0.141.1-009688?logo=fastapi&logoColor=white)
![PostgreSQL 16](https://img.shields.io/badge/PostgreSQL-16-4169E1?logo=postgresql&logoColor=white)
![Docker Compose](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)

A modular Python platform for testing a precisely defined VWAP momentum strategy against historical and current public cryptocurrency market data. **V1 is complete and validated**, with 421 automated tests passing at the V1 release. Trading is simulated only: the application places no live orders and has no exchange-account integration. Strategy profitability has not yet been established.

## Objectives

- Make historical results reproducible and prevent look-ahead bias.
- Use the same trading decisions, risk controls, execution pricing and accounting in backtest and paper modes.
- Keep market data, strategy, risk, execution and persistence behind clear boundaries.
- Preserve enough evidence to inspect, reconcile and recover trading state after a failure.

## Key features

- Public Binance spot REST ingestion for `BTC/USDT` and `ETH/USDT`, with validated, sealed 15-minute candle datasets.
- Deterministic backtests with immutable configuration and dataset checksums.
- Separate completed-candle and executable-open events: a decision cannot see the next candle's future OHLCV values or execute on its signal candle.
- One shared indicator, strategy, risk, simulated execution and portfolio pipeline for backtests and paper trading.
- Exact `Decimal` calculations for trading values; no binary floating-point trading arithmetic.
- PostgreSQL-backed jobs, leases and idempotent management commands.
- Transactional fills and append-only ledger movements, with balances and positions checked against authoritative records.
- Crash recovery, reconciliation, audited operational actions and a durable kill switch.
- JSON, CSV and static HTML backtest reports.

## Architecture

```mermaid
flowchart LR
    Market[Binance public REST] --> Import[Historical import and validation]
    Market --> Paper[Paper REST polling]
    Import --> DB[(PostgreSQL 16)]
    Operator[Authenticated operator] --> API[FastAPI management API]
    API --> DB
    DB --> Jobs[PostgreSQL jobs and leases]
    Jobs --> Worker[General worker]
    Worker --> Replay[Historical replay]
    Paper --> Boundary[Shared CLOSE / OPEN services]
    Replay --> Boundary
    Boundary --> Indicators[Indicators]
    Indicators --> Strategy[VwapMomentumStrategy]
    Strategy --> Risk[Risk manager]
    Risk --> Simulator[Simulated execution]
    Simulator --> Portfolio[Portfolio accounting]
    Portfolio --> DB
    DB --> Reports[JSON / CSV / HTML reports]
    DB --> Safety[Reconciliation and kill switch]
```

At each boundary, the completed candle is processed first. Due exits then execute before due entries at the next open. The open event contains only an opening timestamp and price; the remainder of that candle becomes available only after it closes. Domain rules are independent of FastAPI, SQLAlchemy and Binance-specific types.

## Technology stack

| Area | Technology |
| --- | --- |
| Runtime and API | Python 3.12, FastAPI, Pydantic 2, Uvicorn |
| Persistence and migrations | PostgreSQL 16, SQLAlchemy 2, Psycopg 3, Alembic |
| Public market data | `httpx` and Binance public spot REST endpoints |
| Quality | Pytest, Ruff, Mypy |
| Local deployment | Docker Compose with separate API, worker, paper, migration and database services |

## VWAP momentum strategy

`VwapMomentumStrategy` is the only V1 strategy. It evaluates **completed** 15-minute candles. A long entry requires the close to be strictly above the current UTC-session VWAP, EMA 9 to be above EMA 21 and rising, and current volume to be at least 1.5 times the average of the preceding 20 completed candles. It also requires valid data, no open position or pending entry, and an inactive kill switch.

The VWAP resets each UTC day and uses `(high + low + close) / 3` weighted by volume. EMA 9 and EMA 21 use simple-average seeds; ATR 14 uses Wilder smoothing. Exits can follow a close below VWAP, a bearish EMA cross, a completed candle touching the fixed stop or target, or the close of holding candle 16. A stop takes explanatory precedence if the same completed candle touches both stop and target. The strategy proposes intents; it does not choose the authoritative quantity or place an order.

## Risk and simulated execution

The independent risk manager sizes and approves entries. Default limits are 0.5% of equity at risk per trade, 20% maximum notional exposure per instrument, a 2% daily realised-loss entry halt and a halt after three consecutive losing trades. V1 is long-only spot, with at most one open position per instrument and no leverage, shorts or scaling in. Risk is checked again at the executable open.

Approved intents become simulated market orders with at most one complete fill. The default fill reference is the **next** 15-minute candle open, adjusted for a 0.0002 total spread, 0.0001 adverse slippage and a 0.0010 fee per fill. Prices and quantities follow instrument tick and step rules. Fills are authoritative for executed quantity; immutable ledger entries are authoritative for balance movements. Uncertainty blocks new entries, while controlled risk-reducing exits require a valid price and consistent position state.

## Backtesting and paper trading

Historical import validates public candles and seals a dataset before replay. Backtesting uses a simulated clock and records configuration, dataset and result checksums. Repeating the same inputs produces the same semantic decisions, fills, ledger movements, portfolio result and report checksums.

Paper trading polls public REST data around candle boundaries and maintains a local simulated portfolio. It uses the same core services and CLOSE/OPEN ordering as backtesting. Starting the `paper` container does **not** start a trading session; an operator must create and start one through the API. No Binance credentials or account endpoints are used.

## Run locally with Docker Compose

You need Docker with Compose and access to the Docker daemon. The host Python version is not used by the containers. Before starting the API, set distinct management tokens in your shell (or in an ignored local `.env` file):

```bash
export MANAGEMENT_READ_TOKEN="$(openssl rand -hex 32)"
export MANAGEMENT_OPERATOR_TOKEN="$(openssl rand -hex 32)"

git clone git@github.com:dylanmydude/modular-trading-bot.git
cd modular-trading-bot
docker compose build
docker compose up -d postgres
docker compose up -d api worker
curl http://127.0.0.1:8000/health/live
```

Compose starts the database role bootstrap and Alembic migration service before the API and worker. The API is bound to `127.0.0.1:8000` by default. To enable explicit paper sessions, also run `docker compose up -d paper`. Stop the stack with `docker compose down`; the named PostgreSQL volume remains unless explicitly removed.

### Configuration and environment

Compose provides **local development defaults** for database users and passwords. Override them for any shared environment; never commit a `.env` file or real tokens. If database passwords change, keep the matching application and migration database URLs in sync.

| Variable | Purpose |
| --- | --- |
| `APP_ENV`, `APP_PORT` | Development/test mode and local API port |
| `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_ADMIN_PASSWORD` | Local PostgreSQL bootstrap database and administrator |
| `MIGRATION_DB_PASSWORD`, `APP_DB_PASSWORD` | Separate migration and runtime role passwords |
| `APP_DATABASE_URL`, `MIGRATION_DATABASE_URL` | Runtime and migration connections used by Compose |
| `MANAGEMENT_READ_TOKEN`, `MANAGEMENT_OPERATOR_TOKEN` | Distinct bearer tokens for inspection and state changes |
| `MANAGEMENT_READ_ACTOR`, `MANAGEMENT_OPERATOR_ACTOR` | Audit actor names |
| `WORKER_ID`, `PAPER_WORKER_ID` | Optional process identities for job leases |

Trading parameters belong to immutable configuration snapshots, not process environment variables. V1 supports only `backtest` and `paper` modes, the two named instruments and the fixed strategy ruleset. Decimal values in API JSON must be **strings**, not JSON numbers.

## FastAPI access and authentication

Interactive API documentation is available at `http://127.0.0.1:8000/docs`; API routes use the `/api/v1` prefix. `/health/live` and `/health/ready` are unauthenticated. Other management routes require `Authorization: Bearer <token>`. The read token can inspect state; mutations require the operator token, an `Idempotency-Key` header and persisted audit evidence. Long-running imports, backtests and reports are queued for the worker rather than run inside HTTP requests.

## Example: run a backtest

The following requests use the actual V1 API contracts. Replace the UUID placeholders with values returned by your instance. Use one distinct idempotency key per mutation.

1. Import a historical dataset. The response contains `resource.job_id`; inspect `GET /api/v1/jobs/{job_id}` until its `status` is `COMPLETED`.

   ```bash
   curl -fsS -X POST http://127.0.0.1:8000/api/v1/datasets/imports \
     -H "Authorization: Bearer $MANAGEMENT_OPERATOR_TOKEN" \
     -H 'Idempotency-Key: example-import-2024-01' \
     -H 'Content-Type: application/json' \
     -d '{"dataset_key":"example-2024-01","requested_start":"2024-01-01T00:00:00Z","requested_end":"2024-01-03T00:00:00Z"}'
   ```

2. When the job completes, read `GET /api/v1/datasets/by-key/example-2024-01` for the sealed dataset's `id`. Obtain the current `instrument_rule_versions.id` for each instrument from PostgreSQL; V1 has no management endpoint for listing these rule versions:

   ```sql
   SELECT i.canonical_symbol, r.id
   FROM instrument_rule_versions AS r
   JOIN instruments AS i ON i.id = r.instrument_id
   WHERE r.effective_to IS NULL
   ORDER BY i.canonical_symbol;
   ```

3. Create an immutable backtest configuration. The response contains `resource.configuration_id`.

   ```bash
   curl -fsS -X POST http://127.0.0.1:8000/api/v1/configurations \
     -H "Authorization: Bearer $MANAGEMENT_OPERATOR_TOKEN" \
     -H 'Idempotency-Key: example-config-2024-01' \
     -H 'Content-Type: application/json' \
     -d '{"configuration":{"mode":"backtest","historical_dataset_id":"<dataset-uuid>","instrument_rule_versions":[{"instrument":"BTC/USDT","version_id":"<btc-rule-uuid>"},{"instrument":"ETH/USDT","version_id":"<eth-rule-uuid>"}]}}'
   ```

4. Submit the backtest. `opening_quote_balance` is a decimal string. The response contains `resource.run_id` and `resource.job.job_id`.

   ```bash
   curl -fsS -X POST http://127.0.0.1:8000/api/v1/backtests \
     -H "Authorization: Bearer $MANAGEMENT_OPERATOR_TOKEN" \
     -H 'Idempotency-Key: example-backtest-2024-01' \
     -H 'Content-Type: application/json' \
     -d '{"configuration_id":"<configuration-uuid>","opening_quote_balance":"10000"}'
   ```

5. Inspect `GET /api/v1/backtests/{run_id}`. Once the run is `COMPLETED`, submit a report with `POST /api/v1/backtests/{run_id}/reports` and body `{"report_format":"JSON"}` (or `CSV` or `STATIC_HTML`). `GET /api/v1/backtests/{run_id}/reports` returns report metadata. All these requests require a bearer token; the report submission also requires a fresh idempotency key.

## Reporting

Reports record the configuration, dataset and cost assumptions alongside trade count, trades per UTC day, zero-trade days, return, drawdown, win rate, expectancy, profit factor, realised P&L, costs and time in market. Generated JSON, CSV and static HTML artefacts are stored in the worker's report volume; the management API exposes their persisted metadata and checksums. A backtest report describes simulated historical behaviour, not expected live returns.

## Testing and validation

The V1 release passed **421 automated tests**. Its golden fixtures check two-instrument determinism, backtest/paper semantic parity, safety and recovery. From the repository root:

```bash
docker compose build
docker compose up -d postgres
docker compose run --rm api pytest
docker compose run --rm api ruff check .
docker compose run --rm api mypy app tests
docker compose run --rm api alembic check
docker compose config
git diff --check
```

## Project structure

```text
app/
  api/             FastAPI routes, authentication and request schemas
  application/     Use cases and ports
  domain/          Exchange-neutral events and trading state
  indicators/      VWAP, EMA, ATR and volume calculations
  strategies/      VwapMomentumStrategy
  risk/            Independent limits and position sizing
  execution/       Simulated market-order pricing and fills
  portfolio/       Ledger, balances, positions and valuation
  backtesting/     Historical replay and recovery
  paper_trading/   Public-data polling and session orchestration
  infrastructure/  PostgreSQL mappings, repositories and public REST adapter
  reporting/       Metrics and JSON/CSV/HTML artefacts
  workers/         PostgreSQL job runners
docker/postgres/    Database role bootstrap
tests/             Unit, integration, end-to-end and architecture suites
Dockerfile         Pinned Python container image
docker-compose.yml Local multi-service stack
```

## Current limitations and possible next steps

V1 supports one strategy, two instruments, completed 15-minute candles, long-only spot simulation and one complete fill per order. It has no live trading mode, external order submission, exchange credentials, WebSocket feed, limit orders, partial fills, dashboard or multi-strategy allocation. Candle-based stops and targets do not claim intrabar execution precision. The default cost and risk parameters are hypotheses; **strategy profitability is unproven**.

Further work could test out-of-sample and walk-forward performance, broaden execution modelling, or evaluate additional strategies and market-data adapters under new specifications. Any live-trading work would require a separate security and operational design; it is not part of V1.
