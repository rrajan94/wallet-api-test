from __future__ import annotations

import hashlib
import json
import os
from contextlib import asynccontextmanager
from typing import Annotated, AsyncIterator

from fastapi import FastAPI, Header, Path, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictInt
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.db import SQLITE_INTEGER_MAX, WalletDB, WalletError


SQLiteInteger = Annotated[StrictInt, Field(le=SQLITE_INTEGER_MAX)]


class AmountRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    amount: SQLiteInteger


class TransferRequest(AmountRequest):
    from_account_id: SQLiteInteger
    to_account_id: SQLiteInteger


def error_response(status_code: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"error": {"code": code, "message": message}},
    )


def request_hash(data: dict[str, int]) -> str:
    canonical = json.dumps(data, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def validate_idempotency_key(value: str | None) -> str | None:
    if value is not None and (not value.strip() or len(value) > 255):
        raise WalletError(
            "invalid_idempotency_key",
            "Idempotency-Key must contain 1 to 255 characters",
            400,
        )
    return value


def create_app(database_path: str | None = None) -> FastAPI:
    db = WalletDB(database_path or os.getenv("DATABASE_PATH", "./wallet.db"))

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        db.initialize()
        yield

    app = FastAPI(title="Wallet API", lifespan=lifespan)
    app.state.db = db

    @app.exception_handler(WalletError)
    async def wallet_error_handler(_: Request, exc: WalletError) -> JSONResponse:
        return error_response(exc.status_code, exc.code, exc.message)

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(
        _: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return error_response(400, "invalid_input", "Request input is invalid")

    @app.exception_handler(StarletteHTTPException)
    async def http_error_handler(
        _: Request, exc: StarletteHTTPException
    ) -> JSONResponse:
        codes = {404: "not_found", 405: "method_not_allowed"}
        message = exc.detail if isinstance(exc.detail, str) else "Request failed"
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {
                    "code": codes.get(exc.status_code, "http_error"),
                    "message": message,
                }
            },
            headers=exc.headers,
        )

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/accounts", status_code=201)
    def create_account() -> dict[str, int]:
        return db.create_account()

    @app.get("/accounts/{account_id}")
    def get_account(
        account_id: Annotated[int, Path(gt=0, le=SQLITE_INTEGER_MAX)],
    ) -> dict[str, int]:
        return db.get_account(account_id)

    @app.post("/accounts/{account_id}/deposit")
    def deposit(
        account_id: Annotated[int, Path(gt=0, le=SQLITE_INTEGER_MAX)],
        request: AmountRequest,
        idempotency_key: Annotated[str | None, Header()] = None,
    ) -> dict[str, int]:
        if request.amount <= 0:
            raise WalletError("invalid_amount", "Amount must be positive", 400)
        key = validate_idempotency_key(idempotency_key)
        body = {"amount": request.amount}
        return db.deposit(account_id, request.amount, key, request_hash(body))

    @app.post("/transfers", status_code=201)
    def transfer(
        request: TransferRequest,
        idempotency_key: Annotated[str | None, Header()] = None,
    ) -> dict[str, object]:
        if request.amount <= 0:
            raise WalletError("invalid_amount", "Amount must be positive", 400)
        if request.from_account_id <= 0 or request.to_account_id <= 0:
            raise WalletError(
                "invalid_account", "Account IDs must be positive", 400
            )
        if request.from_account_id == request.to_account_id:
            raise WalletError(
                "same_account", "Transfer accounts must be different", 400
            )
        key = validate_idempotency_key(idempotency_key)
        body = request.model_dump()
        return db.transfer(
            request.from_account_id,
            request.to_account_id,
            request.amount,
            key,
            request_hash(body),
        )

    return app


app = create_app()

