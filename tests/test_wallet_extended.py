from __future__ import annotations

import os
import socket
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from random import Random

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import create_app


@pytest.fixture
def wallet(tmp_path: Path) -> tuple[TestClient, Path]:
    database_path = tmp_path / "wallet.db"
    with TestClient(create_app(str(database_path))) as client:
        yield client, database_path


def create_account(client: TestClient) -> int:
    response = client.post("/accounts")
    assert response.status_code == 201
    assert response.json()["balance"] == 0
    return response.json()["id"]


def deposit(
    client: TestClient,
    account_id: int,
    amount: int,
    key: str | None = None,
):
    headers = {"Idempotency-Key": key} if key is not None else None
    return client.post(
        f"/accounts/{account_id}/deposit",
        json={"amount": amount},
        headers=headers,
    )


def transfer(
    client: TestClient,
    source: int,
    destination: int,
    amount: int,
    key: str | None = None,
):
    headers = {"Idempotency-Key": key} if key is not None else None
    return client.post(
        "/transfers",
        json={
            "from_account_id": source,
            "to_account_id": destination,
            "amount": amount,
        },
        headers=headers,
    )


def ledger_count(database_path: Path) -> int:
    with sqlite3.connect(database_path) as connection:
        return connection.execute("SELECT COUNT(*) FROM ledger").fetchone()[0]


def assert_error_envelope(response) -> None:
    body = response.json()
    assert set(body) == {"error"}
    assert set(body["error"]) == {"code", "message"}
    assert isinstance(body["error"]["code"], str)
    assert isinstance(body["error"]["message"], str)


def test_account_ids_are_unique(wallet: tuple[TestClient, Path]) -> None:
    client, _ = wallet
    account_ids = [create_account(client) for _ in range(3)]
    assert len(set(account_ids)) == 3


@pytest.mark.parametrize(
    "account_id",
    ["not-an-id", "0", "-1", "9223372036854775808"],
)
def test_malformed_or_out_of_range_account_id_is_not_a_500(
    wallet: tuple[TestClient, Path], account_id: str
) -> None:
    client, _ = wallet
    response = client.get(f"/accounts/{account_id}")
    assert response.status_code in {400, 404}
    assert_error_envelope(response)


@pytest.mark.parametrize(
    "payload",
    [
        {"amount": "100"},
        {"amount": None},
        {},
        {"amount": 1, "unexpected": True},
    ],
)
def test_deposit_rejects_other_invalid_payloads(
    wallet: tuple[TestClient, Path], payload: dict[str, object]
) -> None:
    client, database_path = wallet
    account_id = create_account(client)
    response = client.post(f"/accounts/{account_id}/deposit", json=payload)
    assert response.status_code == 400
    assert_error_envelope(response)
    assert client.get(f"/accounts/{account_id}").json()["balance"] == 0
    assert ledger_count(database_path) == 0


@pytest.mark.parametrize(
    ("body", "content_type"),
    [(b"", "application/json"), (b'{"amount":', "application/json")],
)
def test_deposit_rejects_empty_or_invalid_json(
    wallet: tuple[TestClient, Path], body: bytes, content_type: str
) -> None:
    client, database_path = wallet
    account_id = create_account(client)
    response = client.post(
        f"/accounts/{account_id}/deposit",
        content=body,
        headers={"Content-Type": content_type},
    )
    assert response.status_code == 400
    assert_error_envelope(response)
    assert ledger_count(database_path) == 0


def test_large_deposit_is_stored_exactly(wallet: tuple[TestClient, Path]) -> None:
    client, _ = wallet
    account_id = create_account(client)
    amount = 10**15
    response = deposit(client, account_id, amount)
    assert response.status_code == 200
    assert response.json() == {"id": account_id, "balance": amount}
    assert client.get(f"/accounts/{account_id}").json()["balance"] == amount


def test_deposit_beyond_sqlite_integer_range_is_rejected_cleanly(
    wallet: tuple[TestClient, Path],
) -> None:
    client, database_path = wallet
    account_id = create_account(client)
    response = deposit(client, account_id, 2**63)
    assert 400 <= response.status_code < 500
    assert_error_envelope(response)
    assert client.get(f"/accounts/{account_id}").json()["balance"] == 0
    assert ledger_count(database_path) == 0


def test_cumulative_deposit_overflow_is_rejected_cleanly(
    wallet: tuple[TestClient, Path],
) -> None:
    client, database_path = wallet
    account_id = create_account(client)
    assert deposit(client, account_id, 2**63 - 1).status_code == 200
    response = deposit(client, account_id, 1)
    assert 400 <= response.status_code < 500
    assert_error_envelope(response)
    assert client.get(f"/accounts/{account_id}").json()["balance"] == 2**63 - 1
    assert ledger_count(database_path) == 1


def test_transfer_receiver_overflow_is_rejected_without_changes(
    wallet: tuple[TestClient, Path],
) -> None:
    client, database_path = wallet
    source, destination = create_account(client), create_account(client)
    assert deposit(client, source, 1).status_code == 200
    assert deposit(client, destination, 2**63 - 1).status_code == 200
    response = transfer(client, source, destination, 1)
    assert response.status_code == 400
    assert_error_envelope(response)
    assert client.get(f"/accounts/{source}").json()["balance"] == 1
    assert client.get(f"/accounts/{destination}").json()["balance"] == 2**63 - 1
    assert ledger_count(database_path) == 2


def test_transfer_rejects_values_beyond_sqlite_integer_range(
    wallet: tuple[TestClient, Path],
) -> None:
    client, database_path = wallet
    source, destination = create_account(client), create_account(client)
    response = client.post(
        "/transfers",
        json={
            "from_account_id": source,
            "to_account_id": destination,
            "amount": 2**63,
        },
    )
    assert response.status_code == 400
    assert_error_envelope(response)
    assert ledger_count(database_path) == 0


def test_deposit_to_unknown_account_writes_nothing(
    wallet: tuple[TestClient, Path],
) -> None:
    client, database_path = wallet
    response = deposit(client, 999, 100, "unknown-deposit")
    assert response.status_code == 404
    assert_error_envelope(response)
    with sqlite3.connect(database_path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM ledger").fetchone()[0] == 0
        assert (
            connection.execute("SELECT COUNT(*) FROM idempotency_keys").fetchone()[0]
            == 0
        )


def test_full_balance_transfer_leaves_exactly_zero(
    wallet: tuple[TestClient, Path],
) -> None:
    client, _ = wallet
    source, destination = create_account(client), create_account(client)
    deposit(client, source, 500)
    response = transfer(client, source, destination, 500)
    assert response.status_code == 201
    assert client.get(f"/accounts/{source}").json()["balance"] == 0
    assert client.get(f"/accounts/{destination}").json()["balance"] == 500


@pytest.mark.parametrize("missing", ["source", "destination", "both"])
def test_unknown_transfer_accounts_write_nothing(
    wallet: tuple[TestClient, Path], missing: str
) -> None:
    client, database_path = wallet
    source, destination = create_account(client), create_account(client)
    deposit(client, source, 100)
    before = ledger_count(database_path)
    if missing in {"source", "both"}:
        source = 999_001
    if missing in {"destination", "both"}:
        destination = 999_002
    response = transfer(client, source, destination, 10)
    assert response.status_code == 404
    assert_error_envelope(response)
    assert ledger_count(database_path) == before


@pytest.mark.parametrize(
    "amount",
    [0, -1, 10.5, "100", None, True],
)
def test_transfer_rejects_invalid_amounts_without_a_ledger_row(
    wallet: tuple[TestClient, Path], amount: object
) -> None:
    client, database_path = wallet
    source, destination = create_account(client), create_account(client)
    deposit(client, source, 100)
    before = ledger_count(database_path)
    response = client.post(
        "/transfers",
        json={
            "from_account_id": source,
            "to_account_id": destination,
            "amount": amount,
        },
    )
    assert response.status_code == 400
    assert_error_envelope(response)
    assert ledger_count(database_path) == before


def test_refused_transfer_creates_no_ledger_row(
    wallet: tuple[TestClient, Path],
) -> None:
    client, database_path = wallet
    source, destination = create_account(client), create_account(client)
    deposit(client, source, 10)
    before = ledger_count(database_path)
    response = transfer(client, source, destination, 11)
    assert response.status_code == 409
    assert ledger_count(database_path) == before


def test_balances_and_ledger_reconcile(wallet: tuple[TestClient, Path]) -> None:
    client, database_path = wallet
    accounts = [create_account(client) for _ in range(3)]
    deposit(client, accounts[0], 1_000)
    deposit(client, accounts[1], 400)
    transfer(client, accounts[0], accounts[1], 125)
    transfer(client, accounts[1], accounts[2], 250)

    replayed = {account_id: 0 for account_id in accounts}
    with sqlite3.connect(database_path) as connection:
        rows = connection.execute(
            "SELECT entry_type, from_account_id, to_account_id, amount "
            "FROM ledger ORDER BY id"
        ).fetchall()
        stored = dict(connection.execute("SELECT id, balance FROM accounts"))
    for entry_type, source, destination, amount in rows:
        if entry_type == "transfer":
            replayed[source] -= amount
        replayed[destination] += amount
    assert replayed == stored
    assert all(balance >= 0 for balance in stored.values())
    assert sum(stored.values()) == 1_400


def test_sqlite_check_constraint_refuses_negative_balance(
    wallet: tuple[TestClient, Path],
) -> None:
    client, database_path = wallet
    account_id = create_account(client)
    with sqlite3.connect(database_path) as connection:
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "UPDATE accounts SET balance = -1 WHERE id = ?", (account_id,)
            )


def test_same_key_can_be_used_for_deposit_and_transfer(
    wallet: tuple[TestClient, Path],
) -> None:
    client, _ = wallet
    source, destination = create_account(client), create_account(client)
    key = "cross-operation"
    first = deposit(client, source, 200, key)
    second = transfer(client, source, destination, 75, key)
    assert first.status_code == 200
    assert second.status_code == 201
    assert client.get(f"/accounts/{source}").json()["balance"] == 125
    assert client.get(f"/accounts/{destination}").json()["balance"] == 75


def test_same_deposit_key_is_scoped_per_account(
    wallet: tuple[TestClient, Path],
) -> None:
    client, _ = wallet
    first_account, second_account = create_account(client), create_account(client)
    assert deposit(client, first_account, 40, "shared-key").status_code == 200
    assert deposit(client, second_account, 60, "shared-key").status_code == 200
    assert client.get(f"/accounts/{first_account}").json()["balance"] == 40
    assert client.get(f"/accounts/{second_account}").json()["balance"] == 60


def test_requests_without_keys_are_applied_twice(
    wallet: tuple[TestClient, Path],
) -> None:
    client, _ = wallet
    source, destination = create_account(client), create_account(client)
    deposit(client, source, 300)
    deposit(client, source, 300)
    transfer(client, source, destination, 100)
    transfer(client, source, destination, 100)
    assert client.get(f"/accounts/{source}").json()["balance"] == 400
    assert client.get(f"/accounts/{destination}").json()["balance"] == 200


def test_failed_keyed_request_retries_as_same_failure(
    wallet: tuple[TestClient, Path],
) -> None:
    client, database_path = wallet
    source, destination = create_account(client), create_account(client)
    deposit(client, source, 10)
    first = transfer(client, source, destination, 11, "failed-transfer")
    replay = transfer(client, source, destination, 11, "failed-transfer")
    assert first.status_code == replay.status_code == 409
    assert first.json() == replay.json()
    assert client.get(f"/accounts/{source}").json()["balance"] == 10
    assert client.get(f"/accounts/{destination}").json()["balance"] == 0
    assert ledger_count(database_path) == 1


def test_same_key_sent_concurrently_moves_money_once(
    wallet: tuple[TestClient, Path],
) -> None:
    client, database_path = wallet
    account_id = create_account(client)

    def send(_: int):
        return deposit(client, account_id, 25, "concurrent-deposit")

    with ThreadPoolExecutor(max_workers=8) as executor:
        responses = list(executor.map(send, range(16)))
    assert {response.status_code for response in responses} == {200}
    assert all(response.json() == responses[0].json() for response in responses)
    assert client.get(f"/accounts/{account_id}").json()["balance"] == 25
    assert ledger_count(database_path) == 1


def test_concurrent_same_key_with_different_bodies_moves_money_once(
    wallet: tuple[TestClient, Path],
) -> None:
    client, database_path = wallet
    account_id = create_account(client)

    def send(amount: int):
        return deposit(client, account_id, amount, "concurrent-conflict")

    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(executor.map(send, [25, 40]))
    statuses = sorted(response.status_code for response in responses)
    assert statuses == [200, 409]
    assert client.get(f"/accounts/{account_id}").json()["balance"] in {25, 40}
    assert ledger_count(database_path) == 1


def test_concurrent_overdrafts_only_spend_available_balance(
    wallet: tuple[TestClient, Path],
) -> None:
    client, database_path = wallet
    source, destination = create_account(client), create_account(client)
    deposit(client, source, 7)

    def send(_: int):
        return transfer(client, source, destination, 1)

    with ThreadPoolExecutor(max_workers=12) as executor:
        responses = list(executor.map(send, range(20)))
    statuses = [response.status_code for response in responses]
    assert statuses.count(201) == 7
    assert statuses.count(409) == 13
    assert client.get(f"/accounts/{source}").json()["balance"] == 0
    assert client.get(f"/accounts/{destination}").json()["balance"] == 7
    assert ledger_count(database_path) == 8


def test_opposing_transfers_in_parallel_do_not_deadlock(
    wallet: tuple[TestClient, Path],
) -> None:
    client, _ = wallet
    first, second = create_account(client), create_account(client)
    deposit(client, first, 500)
    deposit(client, second, 500)
    pairs = [(first, second), (second, first)] * 50

    def send(pair: tuple[int, int]):
        return transfer(client, pair[0], pair[1], 1)

    with ThreadPoolExecutor(max_workers=12) as executor:
        responses = list(executor.map(send, pairs))
    assert [response.status_code for response in responses] == [201] * 100
    balances = [
        client.get(f"/accounts/{account_id}").json()["balance"]
        for account_id in (first, second)
    ]
    assert balances == [500, 500]


def test_concurrent_deposits_are_not_lost(wallet: tuple[TestClient, Path]) -> None:
    client, database_path = wallet
    account_id = create_account(client)

    def send(amount: int):
        return deposit(client, account_id, amount)

    amounts = list(range(1, 41))
    with ThreadPoolExecutor(max_workers=12) as executor:
        responses = list(executor.map(send, amounts))
    assert [response.status_code for response in responses] == [200] * len(amounts)
    assert client.get(f"/accounts/{account_id}").json()["balance"] == sum(amounts)
    assert ledger_count(database_path) == len(amounts)


def test_random_concurrent_transfers_preserve_invariants(
    wallet: tuple[TestClient, Path],
) -> None:
    client, database_path = wallet
    account_ids = [create_account(client) for _ in range(6)]
    for account_id in account_ids:
        assert deposit(client, account_id, 500).status_code == 200
    random = Random(20261201)
    requests = []
    for _ in range(250):
        source = random.choice(account_ids)
        destination = random.choice([item for item in account_ids if item != source])
        requests.append((source, destination, random.randint(1, 25)))

    def send(request: tuple[int, int, int]):
        return transfer(client, request[0], request[1], request[2])

    with ThreadPoolExecutor(max_workers=16) as executor:
        responses = list(executor.map(send, requests))
    assert {response.status_code for response in responses} <= {201, 409}
    for response in responses:
        if response.status_code == 409:
            assert response.json()["error"]["code"] == "insufficient_funds"
    balances = [
        client.get(f"/accounts/{account_id}").json()["balance"]
        for account_id in account_ids
    ]
    assert sum(balances) == 3_000
    assert all(balance >= 0 for balance in balances)
    with sqlite3.connect(database_path) as connection:
        locked_errors = connection.execute(
            "SELECT COUNT(*) FROM ledger WHERE amount <= 0"
        ).fetchone()[0]
    assert locked_errors == 0


@pytest.mark.parametrize("key", ["", "   ", "x" * 256])
def test_invalid_idempotency_keys_are_rejected(
    wallet: tuple[TestClient, Path], key: str
) -> None:
    client, database_path = wallet
    account_id = create_account(client)
    response = deposit(client, account_id, 10, key)
    assert response.status_code == 400
    assert_error_envelope(response)
    assert ledger_count(database_path) == 0


@pytest.mark.parametrize("length", [1, 255])
def test_valid_idempotency_key_boundaries(
    wallet: tuple[TestClient, Path], length: int
) -> None:
    client, _ = wallet
    account_id = create_account(client)
    response = deposit(client, account_id, 10, "x" * length)
    assert response.status_code == 200


def test_persistence_includes_ledger_and_idempotent_replay(tmp_path: Path) -> None:
    database_path = tmp_path / "persistent.db"
    key = "persistent-transfer"
    with TestClient(create_app(str(database_path))) as client:
        source, destination = create_account(client), create_account(client)
        deposit(client, source, 300, "persistent-deposit")
        original = transfer(client, source, destination, 125, key)
        assert original.status_code == 201

    with TestClient(create_app(str(database_path))) as restarted:
        replay = transfer(restarted, source, destination, 125, key)
        assert replay.status_code == original.status_code
        assert replay.json() == original.json()
        assert restarted.get(f"/accounts/{source}").json()["balance"] == 175
        assert restarted.get(f"/accounts/{destination}").json()["balance"] == 125
    with sqlite3.connect(database_path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM ledger").fetchone()[0] == 2
        assert (
            connection.execute("SELECT COUNT(*) FROM idempotency_keys").fetchone()[0]
            == 2
        )


def test_data_and_idempotency_survive_server_process_restart(tmp_path: Path) -> None:
    database_path = tmp_path / "process-persistent.db"
    repository_root = Path(__file__).resolve().parents[1]
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    base_url = f"http://127.0.0.1:{port}"
    environment = os.environ.copy()
    environment.update({"DATABASE_PATH": str(database_path), "PORT": str(port)})

    def start_server() -> subprocess.Popen[bytes]:
        process = subprocess.Popen(
            [sys.executable, "-m", "app"],
            cwd=repository_root,
            env=environment,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise AssertionError("wallet server exited during startup")
            try:
                if httpx.get(f"{base_url}/health", timeout=0.2).status_code == 200:
                    return process
            except httpx.HTTPError:
                time.sleep(0.05)
        process.terminate()
        process.wait(timeout=5)
        raise AssertionError("wallet server did not become healthy")

    def stop_server(process: subprocess.Popen[bytes]) -> None:
        process.terminate()
        process.wait(timeout=5)

    first_process = start_server()
    try:
        source = httpx.post(f"{base_url}/accounts").json()["id"]
        destination = httpx.post(f"{base_url}/accounts").json()["id"]
        deposit_response = httpx.post(
            f"{base_url}/accounts/{source}/deposit",
            json={"amount": 300},
            headers={"Idempotency-Key": "process-deposit"},
        )
        assert deposit_response.status_code == 200
        request = {
            "from_account_id": source,
            "to_account_id": destination,
            "amount": 125,
        }
        original = httpx.post(
            f"{base_url}/transfers",
            json=request,
            headers={"Idempotency-Key": "process-transfer"},
        )
        assert original.status_code == 201
    finally:
        stop_server(first_process)

    restarted_process = start_server()
    try:
        replay = httpx.post(
            f"{base_url}/transfers",
            json=request,
            headers={"Idempotency-Key": "process-transfer"},
        )
        assert replay.status_code == original.status_code
        assert replay.json() == original.json()
        assert httpx.get(f"{base_url}/accounts/{source}").json()["balance"] == 175
        assert (
            httpx.get(f"{base_url}/accounts/{destination}").json()["balance"]
            == 125
        )
    finally:
        stop_server(restarted_process)

    with sqlite3.connect(database_path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM ledger").fetchone()[0] == 2
        assert (
            connection.execute("SELECT COUNT(*) FROM idempotency_keys").fetchone()[0]
            == 2
        )


def test_fresh_database_has_complete_empty_schema(tmp_path: Path) -> None:
    database_path = tmp_path / "fresh.db"
    with TestClient(create_app(str(database_path))):
        pass
    with sqlite3.connect(database_path) as connection:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert {"accounts", "ledger", "idempotency_keys"} <= tables
        assert connection.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM ledger").fetchone()[0] == 0
        assert (
            connection.execute("SELECT COUNT(*) FROM idempotency_keys").fetchone()[0]
            == 0
        )


@pytest.mark.parametrize(
    ("method", "path", "expected"),
    [("GET", "/transfers", 405), ("DELETE", "/accounts", 405), ("GET", "/nope", 404)],
)
def test_wrong_methods_and_unknown_routes(
    wallet: tuple[TestClient, Path], method: str, path: str, expected: int
) -> None:
    client, _ = wallet
    response = client.request(method, path)
    assert response.status_code == expected
    assert_error_envelope(response)
    if expected == 405:
        assert "allow" in response.headers

