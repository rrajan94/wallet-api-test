from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any


SQLITE_INTEGER_MAX = 2**63 - 1


class WalletError(Exception):
    def __init__(self, code: str, message: str, status_code: int) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


class WalletDB:
    def __init__(self, database_path: str) -> None:
        self.database_path = database_path

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self.database_path,
            timeout=5,
            isolation_level=None,
            check_same_thread=False,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        return connection

    def initialize(self) -> None:
        database = Path(self.database_path)
        if database.parent != Path("."):
            database.parent.mkdir(parents=True, exist_ok=True)

        with self.connect() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS accounts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    balance INTEGER NOT NULL DEFAULT 0 CHECK (balance >= 0),
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE IF NOT EXISTS ledger (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    entry_type TEXT NOT NULL
                        CHECK (entry_type IN ('deposit', 'transfer')),
                    from_account_id INTEGER REFERENCES accounts(id),
                    to_account_id INTEGER NOT NULL REFERENCES accounts(id),
                    amount INTEGER NOT NULL CHECK (amount > 0),
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE IF NOT EXISTS idempotency_keys (
                    scope TEXT NOT NULL,
                    key TEXT NOT NULL,
                    request_hash TEXT NOT NULL,
                    response_status INTEGER NOT NULL,
                    response_body TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (scope, key)
                );
                """
            )

    def create_account(self) -> dict[str, int]:
        with self.connect() as connection:
            cursor = connection.execute("INSERT INTO accounts DEFAULT VALUES")
            return {"id": cursor.lastrowid, "balance": 0}

    def get_account(self, account_id: int) -> dict[str, int]:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT id, balance FROM accounts WHERE id = ?", (account_id,)
            ).fetchone()
        if row is None:
            raise WalletError("account_not_found", "Account not found", 404)
        return {"id": row["id"], "balance": row["balance"]}

    @staticmethod
    def _saved_response(
        connection: sqlite3.Connection,
        scope: str,
        idempotency_key: str | None,
        request_hash: str,
    ) -> dict[str, Any] | None:
        if idempotency_key is None:
            return None
        row = connection.execute(
            """
            SELECT request_hash, response_body
            FROM idempotency_keys
            WHERE scope = ? AND key = ?
            """,
            (scope, idempotency_key),
        ).fetchone()
        if row is None:
            return None
        if row["request_hash"] != request_hash:
            raise WalletError(
                "idempotency_conflict",
                "Idempotency key was already used with a different request",
                409,
            )
        return json.loads(row["response_body"])

    @staticmethod
    def _save_response(
        connection: sqlite3.Connection,
        scope: str,
        idempotency_key: str | None,
        request_hash: str,
        status_code: int,
        response: dict[str, Any],
    ) -> None:
        if idempotency_key is None:
            return
        connection.execute(
            """
            INSERT INTO idempotency_keys
                (scope, key, request_hash, response_status, response_body)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                scope,
                idempotency_key,
                request_hash,
                status_code,
                json.dumps(response, sort_keys=True, separators=(",", ":")),
            ),
        )

    def deposit(
        self,
        account_id: int,
        amount: int,
        idempotency_key: str | None = None,
        request_hash: str = "",
    ) -> dict[str, int]:
        with self.connect() as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                scope = f"deposit:{account_id}"
                saved = self._saved_response(
                    connection, scope, idempotency_key, request_hash
                )
                if saved is not None:
                    connection.commit()
                    return saved
                row = connection.execute(
                    "SELECT balance FROM accounts WHERE id = ?", (account_id,)
                ).fetchone()
                if row is None:
                    raise WalletError("account_not_found", "Account not found", 404)

                new_balance = row["balance"] + amount
                if new_balance > SQLITE_INTEGER_MAX:
                    raise WalletError(
                        "balance_overflow",
                        "Balance exceeds supported maximum",
                        400,
                    )
                connection.execute(
                    "UPDATE accounts SET balance = ? WHERE id = ?",
                    (new_balance, account_id),
                )
                connection.execute(
                    """
                    INSERT INTO ledger (entry_type, to_account_id, amount)
                    VALUES ('deposit', ?, ?)
                    """,
                    (account_id, amount),
                )
                response = {"id": account_id, "balance": new_balance}
                self._save_response(
                    connection,
                    scope,
                    idempotency_key,
                    request_hash,
                    200,
                    response,
                )
                connection.commit()
                return response
            except Exception:
                connection.rollback()
                raise

    def transfer(
        self,
        from_account_id: int,
        to_account_id: int,
        amount: int,
        idempotency_key: str | None = None,
        request_hash: str = "",
    ) -> dict[str, Any]:
        with self.connect() as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                scope = "transfer"
                saved = self._saved_response(
                    connection, scope, idempotency_key, request_hash
                )
                if saved is not None:
                    connection.commit()
                    return saved
                rows = connection.execute(
                    "SELECT id, balance FROM accounts WHERE id IN (?, ?)",
                    (from_account_id, to_account_id),
                ).fetchall()
                accounts = {row["id"]: row["balance"] for row in rows}
                if from_account_id not in accounts or to_account_id not in accounts:
                    raise WalletError("account_not_found", "Account not found", 404)
                if accounts[from_account_id] < amount:
                    raise WalletError(
                        "insufficient_funds", "Insufficient funds", 409
                    )
                if accounts[to_account_id] > SQLITE_INTEGER_MAX - amount:
                    raise WalletError(
                        "balance_overflow",
                        "Balance exceeds supported maximum",
                        400,
                    )

                connection.execute(
                    "UPDATE accounts SET balance = balance - ? WHERE id = ?",
                    (amount, from_account_id),
                )
                connection.execute(
                    "UPDATE accounts SET balance = balance + ? WHERE id = ?",
                    (amount, to_account_id),
                )
                cursor = connection.execute(
                    """
                    INSERT INTO ledger
                        (entry_type, from_account_id, to_account_id, amount)
                    VALUES ('transfer', ?, ?, ?)
                    """,
                    (from_account_id, to_account_id, amount),
                )
                response = {
                    "transfer": {
                        "id": cursor.lastrowid,
                        "from_account_id": from_account_id,
                        "to_account_id": to_account_id,
                        "amount": amount,
                    }
                }
                self._save_response(
                    connection,
                    scope,
                    idempotency_key,
                    request_hash,
                    201,
                    response,
                )
                connection.commit()
                return response
            except Exception:
                connection.rollback()
                raise

