# TransactRank — Backend Service & Live Frontend

A production-quality backend service (Python / FastAPI) with a live frontend that demonstrates strong fundamentals in API design, data consistency, validation, duplicate prevention, and fair multi-factor ranking.

---

## Table of Contents

1. [Quick Start](#quick-start)
2. [Project Structure](#project-structure)
3. [API Reference](#api-reference)
4. [How Ranking Is Calculated](#how-ranking-is-calculated)
5. [How Duplicate Requests Are Prevented](#how-duplicate-requests-are-prevented)
6. [How Concurrency Is Handled](#how-concurrency-is-handled)
7. [Validation & Abuse Prevention](#validation--abuse-prevention)
8. [Data Model (In-Memory)](#data-model-in-memory)
9. [Assumptions & Trade-offs](#assumptions--trade-offs)

---

## Quick Start

### Requirements

- Python 3.11+
- pip

### 1. Install dependencies

```bash
cd backend
pip install -r requirements.txt
```

### 2. Start the backend

```bash
uvicorn main:app --reload --port 8000
```

The API will be available at `http://127.0.0.1:8000`.  
Interactive docs (Swagger UI): `http://127.0.0.1:8000/docs`

### 3. Open the frontend

```bash
# Open frontend/index.html directly in any browser
open frontend/index.html
```

> **Note:** The frontend points to `http://127.0.0.1:8000` by default.  
> To point at a deployed backend, set `window.API_BASE = "https://your-deployed-url"` before the `<script>` block in `index.html`.

### 4. Run tests

```bash
cd backend
pip install pytest pytest-asyncio httpx
pytest test_api.py -v
```

---

## Project Structure

```
project/
├── backend/
│   ├── main.py           # FastAPI app — all business logic
│   ├── requirements.txt
│   └── test_api.py       # Async pytest test suite
├── frontend/
│   └── index.html        # Self-contained SPA (HTML + CSS + JS)
└── README.md
```

---

## API Reference

### `POST /transaction`

Record a financial transaction for a user.

**Request body (JSON):**

| Field             | Type    | Required | Notes                                          |
|-------------------|---------|----------|------------------------------------------------|
| `user_id`         | string  | ✓        | Max 64 chars, trimmed                          |
| `username`        | string  | ✓        | Alphanumeric + `. - _`, max 64 chars           |
| `amount`          | float   | ✓        | `> 0`, `≤ 1,000,000`, finite                   |
| `idempotency_key` | string  | ✗        | If omitted, one is auto-derived from the payload |

**Responses:**

| Status | Meaning                                                     |
|--------|-------------------------------------------------------------|
| `201`  | Transaction created; `idempotent: false`                    |
| `200`  | Duplicate detected via idempotency key; original returned, `idempotent: true` |
| `422`  | Validation error (bad amount, blank fields, etc.)           |
| `429`  | Rate limit exceeded (30 req / 60 s per `user_id`)           |

**Example:**
```json
POST /transaction
{
  "user_id": "user_42",
  "username": "Alice",
  "amount": 250.00,
  "idempotency_key": "order-8821"
}
```

---

### `GET /summary/:userId`

Return aggregate statistics for a single user.

**Response fields:** `user_id`, `username`, `total_amount`, `transaction_count`, `average_amount`, `first_transaction_at`, `last_transaction_at`, `ranking_score`.

| Status | Meaning              |
|--------|----------------------|
| `200`  | User found           |
| `404`  | User not found       |

---

### `GET /ranking`

Return a ranked leaderboard of all users.

**Query parameters:**

| Param   | Default | Range  | Description                     |
|---------|---------|--------|---------------------------------|
| `limit` | 50      | 1–200  | Max users to return             |

**Response:** Array of ranked user objects, sorted by `ranking_score` descending, each including `rank`, `consistency_score`, and all summary fields.

---

## How Ranking Is Calculated

Ranking is **multi-factor** and designed to be resistant to simple gaming.

### Formula

```
ranking_score = total_amount^0.7 × log(tx_count + 1)
```

### Why these factors?

| Factor              | Role                                                                 |
|---------------------|----------------------------------------------------------------------|
| `total_amount^0.7`  | Primary value signal; the exponent < 1 **compresses** the advantage of a single huge deposit. A user with one ₹10,000 transaction scores lower than one with ten ₹1,000 transactions. |
| `log(tx_count + 1)` | Rewards consistent, repeated activity. The log ensures **diminishing returns** — someone can't trivially climb the leaderboard by firing thousands of ₹0.01 micro-transactions. |

### Abuse resistance

- A single whale transaction cannot dominate due to the sub-linear exponent.
- Spam micro-transactions yield logarithmically diminishing returns.
- Username cannot be changed via repeat transactions (prevents impersonation).
- Rate limiting prevents any single user from flooding the system.

### Consistency score (also returned)

```
consistency_score = log(tx_count + 1) × √(avg_amount)
```

This is a secondary metric surfaced in the API responses for transparency. It rewards users who transact regularly at a meaningful value, without being dominated by either pure frequency or pure spend.

---

## How Duplicate Requests Are Prevented

### Explicit idempotency keys

Callers can supply an `idempotency_key` string with any `POST /transaction`. If the backend has already seen that key, it returns the original response (`HTTP 200`, `idempotent: true`) **without creating a new transaction or updating the user's balance**.

### Automatic deduplication

If no `idempotency_key` is supplied, the backend computes a deterministic fingerprint:

```python
sha256(f"{user_id}|{username}|{amount:.2f}")
```

This means retrying the exact same request (same user, same amount) will be detected as a duplicate automatically, even without an explicit key.

### Double-checked locking

The idempotency check is performed **before acquiring the user lock** (fast path) and **again inside the lock** (double-check pattern). This ensures that two concurrent requests with the same key race to the lock, and only one creates the record — the other sees the key and returns the cached response.

---

## How Concurrency Is Handled

- Each `user_id` gets its own `asyncio.Lock`.
- All mutations to a user's aggregate (`total_amount`, `transaction_count`, etc.) happen **inside that lock**.
- Creating a new user is guarded by a separate global lock.
- Because FastAPI is async, the lock mechanism is non-blocking — other coroutines for different users continue freely while one user's update is in progress.

This guarantees that two simultaneous requests for the same user cannot both read the same balance and both increment it — only one proceeds at a time.

---

## Validation & Abuse Prevention

| Rule                              | Implementation                                     |
|-----------------------------------|----------------------------------------------------|
| Amount must be > 0                | Pydantic `gt=0`                                    |
| Amount ≤ ₹1,000,000               | Pydantic `le=1_000_000`                            |
| Amount must be finite             | Custom validator checks `math.isnan` / `math.isinf` |
| Username alphanumeric only        | Regex validator: `[A-Za-z0-9 _\-\.]+`              |
| No blank / whitespace-only fields | Custom `no_whitespace_only` validator              |
| Username cannot be changed        | Stored username used for all subsequent transactions |
| Rate limit                        | 30 requests / 60 s per `user_id` (in-memory)       |
| Invalid ranking limit             | HTTP 400 if `limit < 1` or `limit > 200`           |

---

## Data Model (In-Memory)

The service uses pure in-memory Python dictionaries for simplicity. No external database is required.

```
users: dict[user_id → UserAggregate]
transactions: dict[transaction_id → TransactionRecord]
idempotency_store: dict[idempotency_key → transaction_id]
rate_limit_store: dict[user_id → list[timestamp]]
user_locks: dict[user_id → asyncio.Lock]
```

### Schema

**UserAggregate:**
```json
{
  "user_id": "string",
  "username": "string",
  "total_amount": 0.00,
  "transaction_count": 0,
  "first_transaction_at": 1700000000.0,
  "last_transaction_at": 1700000000.0
}
```

**TransactionRecord:**
```json
{
  "transaction_id": "uuid4",
  "user_id": "string",
  "username": "string",
  "amount": 250.00,
  "timestamp": "2024-01-01T12:00:00+00:00"
}
```

> **Note:** Data is reset when the server restarts. To persist across restarts, replace the in-memory dictionaries with a database such as PostgreSQL (with SELECT ... FOR UPDATE for locking) or Redis (with atomic INCRBYFLOAT).

---

## Assumptions & Trade-offs

| Area               | Decision                                                                 |
|--------------------|--------------------------------------------------------------------------|
| **Storage**        | In-memory for zero-dependency simplicity. Production: use a DB with row-level locking. |
| **Idempotency TTL**| Keys never expire in this implementation. Production: set a 24–48 h TTL. |
| **Rate limiting**  | Per user_id, in-memory sliding window. Production: use Redis + token bucket per IP + user. |
| **Currency**       | Treated as a generic numeric amount (displayed as ₹ in the UI for context). |
| **Authentication** | Omitted — not in scope for this assignment. Production: add JWT / API key auth. |
| **Persistence**    | None. The assignment allows in-memory with documentation.                |
| **Ranking refresh**| Computed on-demand at request time — O(n log n). Production: cache the result with a short TTL (e.g. 5 s). |
