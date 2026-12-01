from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any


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

    def deposit(self, account_id: int, amount: int) -> dict[str, int]:
        with self.connect() as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    "SELECT balance FROM accounts WHERE id = ?", (account_id,)
                ).fetchone()
                if row is None:
                    raise WalletError("account_not_found", "Account not found", 404)

                new_balance = row["balance"] + amount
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
                connection.commit()
                return {"id": account_id, "balance": new_balance}
            except Exception:
                connection.rollback()
                raise

    def transfer(
        self, from_account_id: int, to_account_id: int, amount: int
    ) -> dict[str, Any]:
        with self.connect() as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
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
                connection.commit()
                return {
                    "transfer": {
                        "id": cursor.lastrowid,
                        "from_account_id": from_account_id,
                        "to_account_id": to_account_id,
                        "amount": amount,
                    }
                }
            except Exception:
                connection.rollback()
                raise

