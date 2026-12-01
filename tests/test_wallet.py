from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    app = create_app(str(tmp_path / "wallet.db"))
    with TestClient(app) as test_client:
        yield test_client


def create_account(client: TestClient) -> int:
    response = client.post("/accounts")
    assert response.status_code == 201
    return response.json()["id"]


def test_health_and_new_account(client: TestClient) -> None:
    assert client.get("/health").json() == {"status": "ok"}
    account_id = create_account(client)
    response = client.get(f"/accounts/{account_id}")
    assert response.status_code == 200
    assert response.json() == {"id": account_id, "balance": 0}


def test_deposit_updates_balance(client: TestClient) -> None:
    account_id = create_account(client)
    response = client.post(f"/accounts/{account_id}/deposit", json={"amount": 500})
    assert response.status_code == 200
    assert response.json() == {"id": account_id, "balance": 500}


@pytest.mark.parametrize("amount", [0, -1, 1.5, True])
def test_deposit_rejects_invalid_amounts(
    client: TestClient, amount: object
) -> None:
    account_id = create_account(client)
    response = client.post(
        f"/accounts/{account_id}/deposit", json={"amount": amount}
    )
    assert response.status_code == 400
    assert "error" in response.json()


def test_transfer_succeeds_and_preserves_total(client: TestClient) -> None:
    source = create_account(client)
    destination = create_account(client)
    client.post(f"/accounts/{source}/deposit", json={"amount": 1_000})

    response = client.post(
        "/transfers",
        json={
            "from_account_id": source,
            "to_account_id": destination,
            "amount": 350,
        },
    )

    assert response.status_code == 201
    transfer = response.json()["transfer"]
    assert isinstance(transfer["id"], int)
    assert transfer == {
        "id": transfer["id"],
        "from_account_id": source,
        "to_account_id": destination,
        "amount": 350,
    }
    balances = [
        client.get(f"/accounts/{account_id}").json()["balance"]
        for account_id in (source, destination)
    ]
    assert balances == [650, 350]
    assert sum(balances) == 1_000


def test_transfer_is_refused_without_changing_balances(client: TestClient) -> None:
    source = create_account(client)
    destination = create_account(client)
    client.post(f"/accounts/{source}/deposit", json={"amount": 100})

    response = client.post(
        "/transfers",
        json={
            "from_account_id": source,
            "to_account_id": destination,
            "amount": 101,
        },
    )

    assert response.status_code == 409
    assert response.json() == {
        "error": {
            "code": "insufficient_funds",
            "message": "Insufficient funds",
        }
    }
    assert client.get(f"/accounts/{source}").json()["balance"] == 100
    assert client.get(f"/accounts/{destination}").json()["balance"] == 0


def test_missing_and_same_accounts_return_documented_errors(
    client: TestClient,
) -> None:
    account_id = create_account(client)
    missing = client.get("/accounts/999")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "account_not_found"

    same = client.post(
        "/transfers",
        json={
            "from_account_id": account_id,
            "to_account_id": account_id,
            "amount": 1,
        },
    )
    assert same.status_code == 400
    assert same.json()["error"]["code"] == "same_account"


def test_idempotent_deposit_is_applied_once(client: TestClient) -> None:
    account_id = create_account(client)
    headers = {"Idempotency-Key": "deposit-001"}

    first = client.post(
        f"/accounts/{account_id}/deposit", json={"amount": 500}, headers=headers
    )
    replay = client.post(
        f"/accounts/{account_id}/deposit", json={"amount": 500}, headers=headers
    )

    assert first.status_code == replay.status_code == 200
    assert replay.json() == first.json()
    assert client.get(f"/accounts/{account_id}").json()["balance"] == 500


def test_idempotent_transfer_is_applied_once(client: TestClient) -> None:
    source = create_account(client)
    destination = create_account(client)
    client.post(f"/accounts/{source}/deposit", json={"amount": 500})
    request = {
        "from_account_id": source,
        "to_account_id": destination,
        "amount": 125,
    }
    headers = {"Idempotency-Key": "transfer-001"}

    first = client.post("/transfers", json=request, headers=headers)
    replay = client.post("/transfers", json=request, headers=headers)

    assert first.status_code == replay.status_code == 201
    assert replay.json() == first.json()
    assert client.get(f"/accounts/{source}").json()["balance"] == 375
    assert client.get(f"/accounts/{destination}").json()["balance"] == 125


def test_idempotency_key_reuse_with_different_body_conflicts(
    client: TestClient,
) -> None:
    account_id = create_account(client)
    headers = {"Idempotency-Key": "deposit-conflict"}
    client.post(
        f"/accounts/{account_id}/deposit", json={"amount": 100}, headers=headers
    )

    conflict = client.post(
        f"/accounts/{account_id}/deposit", json={"amount": 200}, headers=headers
    )

    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "idempotency_conflict"
    assert client.get(f"/accounts/{account_id}").json()["balance"] == 100


def test_concurrent_transfers_preserve_total_and_nonnegative_balances(
    client: TestClient,
) -> None:
    account_ids = [create_account(client) for _ in range(4)]
    for account_id in account_ids:
        response = client.post(
            f"/accounts/{account_id}/deposit", json={"amount": 1_000}
        )
        assert response.status_code == 200

    transfers = [
        (account_ids[index % 4], account_ids[(index + 1) % 4])
        for index in range(200)
    ]

    def send_transfer(pair: tuple[int, int]) -> int:
        source, destination = pair
        return client.post(
            "/transfers",
            json={
                "from_account_id": source,
                "to_account_id": destination,
                "amount": 3,
            },
        ).status_code

    with ThreadPoolExecutor(max_workers=12) as executor:
        statuses = list(executor.map(send_transfer, transfers))

    assert statuses == [201] * len(transfers)
    balances = [
        client.get(f"/accounts/{account_id}").json()["balance"]
        for account_id in account_ids
    ]
    assert sum(balances) == 4_000
    assert all(balance >= 0 for balance in balances)


def test_data_survives_application_restart(tmp_path: Path) -> None:
    database_path = str(tmp_path / "persistent-wallet.db")
    first_app = create_app(database_path)
    with TestClient(first_app) as first_client:
        account_id = create_account(first_client)
        response = first_client.post(
            f"/accounts/{account_id}/deposit", json={"amount": 750}
        )
        assert response.status_code == 200

    restarted_app = create_app(database_path)
    with TestClient(restarted_app) as restarted_client:
        response = restarted_client.get(f"/accounts/{account_id}")

    assert response.status_code == 200
    assert response.json() == {"id": account_id, "balance": 750}

