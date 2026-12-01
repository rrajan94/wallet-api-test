from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import Annotated, AsyncIterator

from fastapi import FastAPI, Path, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, StrictInt

from app.db import WalletDB, WalletError


class AmountRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    amount: StrictInt


class TransferRequest(AmountRequest):
    from_account_id: StrictInt
    to_account_id: StrictInt


def error_response(status_code: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"error": {"code": code, "message": message}},
    )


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

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/accounts", status_code=201)
    def create_account() -> dict[str, int]:
        return db.create_account()

    @app.get("/accounts/{account_id}")
    def get_account(
        account_id: Annotated[int, Path(gt=0)],
    ) -> dict[str, int]:
        return db.get_account(account_id)

    @app.post("/accounts/{account_id}/deposit")
    def deposit(
        account_id: Annotated[int, Path(gt=0)], request: AmountRequest
    ) -> dict[str, int]:
        if request.amount <= 0:
            raise WalletError("invalid_amount", "Amount must be positive", 400)
        return db.deposit(account_id, request.amount)

    @app.post("/transfers", status_code=201)
    def transfer(request: TransferRequest) -> dict[str, object]:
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
        return db.transfer(
            request.from_account_id, request.to_account_id, request.amount
        )

    return app


app = create_app()

