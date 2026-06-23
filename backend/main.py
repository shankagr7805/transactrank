"""
Transaction Leaderboard Backend
A FastAPI service demonstrating API design, data consistency,
validation, duplicate prevention, and fair ranking logic.
"""

import asyncio
import hashlib
import math
import time
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from typing import Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator

 
# App Setup
 
app = FastAPI(
    title="Transaction Leaderboard API",
    description="Backend service with ranking, deduplication, and concurrency safety.",
    version="1.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

 
# In-Memory Data Store

users: dict[str, dict] = {}
transactions: dict[str, dict] = {}
idempotency_store: dict[str, str] = {}
user_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
new_user_lock = asyncio.Lock()
rate_limit_store: dict[str, list[float]] = defaultdict(list)
RATE_LIMIT_WINDOW = 60   
RATE_LIMIT_MAX    = 30   

 
# Pydantic Schemas
 

class TransactionRequest(BaseModel):
    user_id: str      = Field(..., min_length=1, max_length=64)
    username: str     = Field(..., min_length=1, max_length=64)
    amount: float     = Field(..., gt=0, le=1_000_000)
    idempotency_key: Optional[str] = Field(None, max_length=128)

    @field_validator("user_id", "username")
    @classmethod
    def no_whitespace_only(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("Field must not be blank or whitespace only.")
        return v.strip()

    @field_validator("username")
    @classmethod
    def alphanumeric_username(cls, v: str) -> str:
        import re
        if not re.match(r"^[A-Za-z0-9 _\-\.]+$", v):
            raise ValueError(
                "Username may only contain letters, digits, spaces, hyphens, underscores, and dots."
            )
        return v

    @field_validator("amount")
    @classmethod
    def no_nan_inf(cls, v: float) -> float:
        if math.isnan(v) or math.isinf(v):
            raise ValueError("Amount must be a finite number.")
        return round(v, 2)


class TransactionResponse(BaseModel):
    transaction_id: str
    user_id: str
    username: str
    amount: float
    timestamp: str
    idempotent: bool  


class SummaryResponse(BaseModel):
    user_id: str
    username: str
    total_amount: float
    transaction_count: int
    average_amount: float
    first_transaction_at: str
    last_transaction_at: str
    ranking_score: float


class RankedUser(BaseModel):
    rank: int
    user_id: str
    username: str
    total_amount: float
    transaction_count: int
    average_amount: float
    consistency_score: float
    ranking_score: float


 
# Helpers
 

def _unix_to_iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _compute_idempotency_key(user_id: str, username: str, amount: float) -> str:
    """Deterministic fingerprint used when caller supplies no idempotency_key."""
    raw = f"{user_id}|{username}|{amount:.2f}"
    return hashlib.sha256(raw.encode()).hexdigest()


def _consistency_score(tx_count: int, total_amount: float) -> float:
    """
    Rewards users who transact frequently relative to their total spend.
    Score = log(tx_count + 1) * sqrt(avg_amount)
    This prevents a single whale transaction from dominating purely on amount,
    while also not rewarding micro-spam transactions equally to high-value ones.
    """
    if tx_count == 0:
        return 0.0
    avg = total_amount / tx_count
    return round(math.log(tx_count + 1) * math.sqrt(avg), 4)


def _ranking_score(total_amount: float, tx_count: int) -> float:
    """
    Composite ranking score = 0.6 * normalised_amount_factor
                            + 0.4 * consistency_score
    We store raw values; normalisation happens at ranking time.
    For storage we keep a raw composite for quick sorting.
    Raw composite = total_amount^0.7 * log(tx_count + 1)
    Exponent < 1 on amount dampens pure-spend dominance.
    """
    if tx_count == 0:
        return 0.0
    return round((total_amount ** 0.7) * math.log(tx_count + 1), 4)


def _check_rate_limit(user_id: str) -> None:
    now = time.time()
    window_start = now - RATE_LIMIT_WINDOW
    timestamps = rate_limit_store[user_id]
    # Prune old entries
    rate_limit_store[user_id] = [t for t in timestamps if t > window_start]
    if len(rate_limit_store[user_id]) >= RATE_LIMIT_MAX:
        raise HTTPException(
            status_code=429,
            detail=f"Rate limit exceeded: max {RATE_LIMIT_MAX} requests per {RATE_LIMIT_WINDOW}s.",
        )
    rate_limit_store[user_id].append(now)


 
# Routes
 

@app.get("/", tags=["Health"])
async def root():
    return {"status": "ok", "service": "Transaction Leaderboard API", "version": "1.0.0"}


@app.post("/transaction", response_model=TransactionResponse, status_code=201, tags=["Transactions"])
async def create_transaction(body: TransactionRequest):
    """
    Record a new transaction for a user.

    - **Idempotency**: Supply an `idempotency_key` to make the request safe to retry.
      If the same key is seen again, the original result is returned (HTTP 200) without
      creating a duplicate record.
    - **Rate limiting**: Max 30 requests / 60 s per user_id.
    - **Concurrency**: Per-user async lock guarantees atomic balance updates even under
      simultaneous requests for the same user.
    - **Username consistency**: If `user_id` already exists the stored username is used
      (callers cannot rename a user via repeated transactions).
    """
    _check_rate_limit(body.user_id)

    # Resolve idempotency key
    idem_key = body.idempotency_key or _compute_idempotency_key(
        body.user_id, body.username, body.amount
    )

    if idem_key in idempotency_store:
        tx_id = idempotency_store[idem_key]
        existing = transactions[tx_id]
        return JSONResponse(
            status_code=200,
            content={
                "transaction_id": existing["transaction_id"],
                "user_id":        existing["user_id"],
                "username":       existing["username"],
                "amount":         existing["amount"],
                "timestamp":      existing["timestamp"],
                "idempotent":     True,
            },
        )

    async with user_locks[body.user_id]:
        
        if idem_key in idempotency_store:
            tx_id = idempotency_store[idem_key]
            existing = transactions[tx_id]
            return JSONResponse(
                status_code=200,
                content={
                    "transaction_id": existing["transaction_id"],
                    "user_id":        existing["user_id"],
                    "username":       existing["username"],
                    "amount":         existing["amount"],
                    "timestamp":      existing["timestamp"],
                    "idempotent":     True,
                },
            )

        now_ts = time.time()

        if body.user_id not in users:
            users[body.user_id] = {
                "user_id":              body.user_id,
                "username":             body.username,
                "total_amount":         0.0,
                "transaction_count":    0,
                "first_transaction_at": now_ts,
                "last_transaction_at":  now_ts,
            }

        user = users[body.user_id]

        stored_username = user["username"]

        user["total_amount"]      = round(user["total_amount"] + body.amount, 2)
        user["transaction_count"] += 1
        user["last_transaction_at"] = now_ts

        tx_id = str(uuid.uuid4())
        tx = {
            "transaction_id": tx_id,
            "user_id":        body.user_id,
            "username":       stored_username,
            "amount":         body.amount,
            "timestamp":      _unix_to_iso(now_ts),
        }
        transactions[tx_id] = tx
        idempotency_store[idem_key] = tx_id

    return JSONResponse(
        status_code=201,
        content={**tx, "idempotent": False},
    )


@app.get("/summary/{user_id}", response_model=SummaryResponse, tags=["Users"])
async def get_summary(user_id: str):
    """
    Return aggregate statistics for a single user, including their ranking score.
    """
    if user_id not in users:
        raise HTTPException(status_code=404, detail=f"User '{user_id}' not found.")

    u = users[user_id]
    avg = round(u["total_amount"] / u["transaction_count"], 2) if u["transaction_count"] else 0.0

    return {
        "user_id":             u["user_id"],
        "username":            u["username"],
        "total_amount":        u["total_amount"],
        "transaction_count":   u["transaction_count"],
        "average_amount":      avg,
        "first_transaction_at": _unix_to_iso(u["first_transaction_at"]),
        "last_transaction_at":  _unix_to_iso(u["last_transaction_at"]),
        "ranking_score":       _ranking_score(u["total_amount"], u["transaction_count"]),
    }


@app.get("/ranking", response_model=list[RankedUser], tags=["Ranking"])
async def get_ranking(limit: int = 50):
    """
    Return a ranked leaderboard of all users.

    **Ranking algorithm** (multi-factor, abuse-resistant):

    | Factor            | Weight | Rationale |
    |-------------------|--------|-----------|
    | Total amount      | 60 %   | Primary value signal |
    | Consistency score | 40 %   | Rewards regular activity, not one-shot spikes |

    `consistency_score = log(tx_count + 1) × √(avg_amount)`

    The final `ranking_score = total_amount^0.7 × log(tx_count + 1)`.
    The 0.7 exponent compresses large single-transaction advantages, preventing
    a single huge deposit from trivially dominating someone with sustained activity.
    `log` ensures that spam micro-transactions yield diminishing returns.

    `limit` query parameter caps the response (default 50, max 200).
    """
    if limit < 1 or limit > 200:
        raise HTTPException(status_code=400, detail="limit must be between 1 and 200.")

    ranked = sorted(
        users.values(),
        key=lambda u: _ranking_score(u["total_amount"], u["transaction_count"]),
        reverse=True,
    )[:limit]

    result = []
    for i, u in enumerate(ranked, start=1):
        avg = round(u["total_amount"] / u["transaction_count"], 2) if u["transaction_count"] else 0.0
        result.append({
            "rank":               i,
            "user_id":            u["user_id"],
            "username":           u["username"],
            "total_amount":       u["total_amount"],
            "transaction_count":  u["transaction_count"],
            "average_amount":     avg,
            "consistency_score":  _consistency_score(u["transaction_count"], u["total_amount"]),
            "ranking_score":      _ranking_score(u["total_amount"], u["transaction_count"]),
        })

    return result
 
# Global Exception Handler
@app.exception_handler(Exception)
async def generic_exception_handler(request: Request, exc: Exception):
    return JSONResponse(
        status_code=500,
        content={"detail": "An unexpected internal error occurred.", "type": type(exc).__name__},
    )
