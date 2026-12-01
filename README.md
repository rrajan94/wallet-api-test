# Wallet API

A small FastAPI and SQLite service in which accounts hold balances in integer
paise. It supports account creation, deposits, transfers, balance reads, and
safe retries with idempotency keys.

Live URL: [https://wallet-api-production-84033c52.up.railway.app](https://wallet-api-production-84033c52.up.railway.app/)

## Run locally

Python 3.12 is required.

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m app
```

The service listens on `0.0.0.0:${PORT:-8000}` and stores data at
`${DATABASE_PATH:-./wallet.db}`.

Run the tests with:

```sh
.venv/bin/python -m pytest -q
```

## API

Set the base URL once for the examples:

```sh
BASE_URL=http://localhost:8000
```

Create an account:

```sh
curl -i -X POST "$BASE_URL/accounts"
```

Deposit 1,000 paise. The optional idempotency key makes retries safe:

```sh
curl -i -X POST "$BASE_URL/accounts/1/deposit" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: deposit-001" \
  -d '{"amount":1000}'
```

Transfer 250 paise between different accounts:

```sh
curl -i -X POST "$BASE_URL/transfers" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: transfer-001" \
  -d '{"from_account_id":1,"to_account_id":2,"amount":250}'
```

Read a balance:

```sh
curl -i "$BASE_URL/accounts/1"
```

Check service health:

```sh
curl -i "$BASE_URL/health"
```

Amounts must be positive integers. Errors have the shape:

```json
{"error":{"code":"insufficient_funds","message":"Insufficient funds"}}
```

Invalid input returns `400`, an unknown account returns `404`, insufficient
funds returns `409`, and conflicting reuse of an idempotency key returns `409`.

## Design decisions

- Every deposit and transfer uses `BEGIN IMMEDIATE`, so the balance check,
  updates, ledger entry, and optional idempotency record are one transaction.
- SQLite also enforces `CHECK (balance >= 0)`. WAL mode and a five-second busy
  timeout support concurrent requests while Railway runs one replica.
- A unified ledger records both deposits and transfers. Idempotency records use
  a SHA-256 hash of canonical request JSON and store the exact response.
- The database path comes only from `DATABASE_PATH`; no credentials or secrets
  are stored in this repository.

## Deployment

`Dockerfile` and `railway.json` configure Railway to run `python -m app` and
check `/health`. Mount a Railway volume at `/data`, set
`DATABASE_PATH=/data/wallet.db`, and keep the service at one replica because
SQLite is a single-file database.

## Completion notes

All requested stretches were completed: idempotent deposits and transfers, a
threaded conservation test, and SQLite persistence across application restarts.
The implementation stopped after persistence and deployment files, as planned.

One thing I'd change: for a larger or multi-replica production service, I would
move storage to PostgreSQL and use row-level locking rather than relying on
SQLite's single-writer model.
