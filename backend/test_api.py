"""
Tests for the Transaction Leaderboard API.
Run with:  pytest test_api.py -v
"""

import asyncio
import pytest
from httpx import AsyncClient, ASGITransport
from main import app, users, transactions, idempotency_store, rate_limit_store


# Fixtures  

@pytest.fixture(autouse=True)
def clear_state():
    """Reset in-memory state before every test."""
    users.clear()
    transactions.clear()
    idempotency_store.clear()
    rate_limit_store.clear()
    yield


@pytest.fixture
def client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


# Helpers 

async def post_tx(client, user_id="u1", username="Alice", amount=100.0, idem_key=None):
    payload = {"user_id": user_id, "username": username, "amount": amount}
    if idem_key:
        payload["idempotency_key"] = idem_key
    return await client.post("/transaction", json=payload)


# Health 

@pytest.mark.asyncio
async def test_root(client):
    async with client as c:
        r = await c.get("/")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


# POST /transaction  

@pytest.mark.asyncio
async def test_create_transaction_success(client):
    async with client as c:
        r = await post_tx(c)
    assert r.status_code == 201
    body = r.json()
    assert body["user_id"] == "u1"
    assert body["amount"] == 100.0
    assert body["idempotent"] is False


@pytest.mark.asyncio
async def test_idempotency_key_prevents_duplicate(client):
    async with client as c:
        r1 = await post_tx(c, idem_key="key-abc")
        r2 = await post_tx(c, idem_key="key-abc")
    assert r1.status_code == 201
    assert r2.status_code == 200
    assert r2.json()["idempotent"] is True
    assert r1.json()["transaction_id"] == r2.json()["transaction_id"]
    # Only one transaction stored
    assert len(transactions) == 1
    # User counted only once
    assert users["u1"]["transaction_count"] == 1


@pytest.mark.asyncio
async def test_auto_dedup_same_payload(client):
    """Same user/amount without explicit key should also be deduplicated."""
    async with client as c:
        r1 = await post_tx(c)
        r2 = await post_tx(c)
    assert r1.status_code == 201
    assert r2.status_code == 200
    assert r2.json()["idempotent"] is True


@pytest.mark.asyncio
async def test_different_amounts_not_deduped(client):
    async with client as c:
        r1 = await post_tx(c, amount=50.0)
        r2 = await post_tx(c, amount=99.0)
    assert r1.status_code == 201
    assert r2.status_code == 201
    assert len(transactions) == 2
    assert users["u1"]["transaction_count"] == 2


@pytest.mark.asyncio
async def test_validation_negative_amount(client):
    async with client as c:
        r = await c.post("/transaction", json={"user_id": "u1", "username": "Alice", "amount": -5})
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_validation_zero_amount(client):
    async with client as c:
        r = await c.post("/transaction", json={"user_id": "u1", "username": "Alice", "amount": 0})
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_validation_missing_fields(client):
    async with client as c:
        r = await c.post("/transaction", json={"user_id": "u1"})
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_username_cannot_be_changed(client):
    """Second transaction with same user_id but different username uses stored name."""
    async with client as c:
        await post_tx(c, user_id="u99", username="Original", amount=10.0)
        r2 = await post_tx(c, user_id="u99", username="Hacker", amount=20.0)
    assert r2.json()["username"] == "Original"
    assert users["u99"]["username"] == "Original"


# GET /summary/:userId

@pytest.mark.asyncio
async def test_summary_after_transactions(client):
    async with client as c:
        await post_tx(c, amount=200.0, idem_key="k1")
        await post_tx(c, amount=300.0, idem_key="k2")
        r = await c.get("/summary/u1")
    body = r.json()
    assert r.status_code == 200
    assert body["total_amount"] == 500.0
    assert body["transaction_count"] == 2
    assert body["average_amount"] == 250.0


@pytest.mark.asyncio
async def test_summary_not_found(client):
    async with client as c:
        r = await c.get("/summary/nonexistent")
    assert r.status_code == 404


# GET /ranking 

@pytest.mark.asyncio
async def test_ranking_order(client):
    async with client as c:
        # user A: 1 tx of 1000 → raw score = 1000^0.7 * log(2)
        await c.post("/transaction", json={"user_id": "a", "username": "A", "amount": 1000.0, "idempotency_key": "a1"})
        # user B: 5 txs of 100 each → raw score = 500^0.7 * log(6)
        for i in range(5):
            await c.post("/transaction", json={"user_id": "b", "username": "B", "amount": 100.0, "idempotency_key": f"b{i}"})
        r = await c.get("/ranking")
    body = r.json()
    assert r.status_code == 200
    assert len(body) == 2
    # Verify rank fields exist
    assert body[0]["rank"] == 1
    assert body[1]["rank"] == 2


@pytest.mark.asyncio
async def test_ranking_limit(client):
    async with client as c:
        for i in range(5):
            await c.post("/transaction", json={
                "user_id": f"u{i}", "username": f"User{i}", "amount": float(i + 1) * 10
            })
        r = await c.get("/ranking?limit=3")
    assert len(r.json()) == 3


@pytest.mark.asyncio
async def test_ranking_invalid_limit(client):
    async with client as c:
        r = await c.get("/ranking?limit=0")
    assert r.status_code == 400


# Concurrency

@pytest.mark.asyncio
async def test_concurrent_transactions_no_lost_updates(client):
    """Fire 20 concurrent transactions for same user; all should be counted."""
    async with client as c:
        tasks = [
            post_tx(c, user_id="concurrent_user", username="CUser", amount=1.0, idem_key=f"ck{i}")
            for i in range(20)
        ]
        responses = await asyncio.gather(*tasks)

    status_codes = [r.status_code for r in responses]
    assert all(s in (200, 201) for s in status_codes)
    assert users["concurrent_user"]["transaction_count"] == 20
    assert round(users["concurrent_user"]["total_amount"], 2) == 20.0
