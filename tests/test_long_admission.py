"""Prompt-size admission across multiple gateways using the same Redis."""
import asyncio
from dataclasses import replace
from uuid import uuid4

import pytest
from redis.asyncio import Redis

from app.admission import Admission, LeaseLost, Limits, Rejected
from app.traffic import configured_admission


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def pair(redis_url):
    prefix = f"test:{uuid4().hex}"
    async with (
        Redis.from_url(redis_url, decode_responses=True) as first,
        Redis.from_url(redis_url, decode_responses=True) as second,
    ):
        def build(**settings):
            limits = Limits(**settings)
            return Admission(first, limits, prefix), Admission(second, limits, prefix)

        yield build


async def refused(operation, bucket, reason="capacity"):
    with pytest.raises(Rejected) as exc:
        await operation
    assert (exc.value.reason, exc.value.bucket) == (reason, bucket)
    assert exc.value.retry_after >= 1


def test_classify_at_inclusive_threshold_and_configure_separate_pools(monkeypatch):
    for key, value in {
        "LONG_PROMPT_TOKENS": "900", "LONG_CONCURRENCY": "3", "SHORT_RESERVED_SLOTS": "2",
        "INFERENCE_SLOTS": "6", "GLOBAL_CONCURRENCY": "5", "DEDICATED_LONG_SLOTS": "2",
        "REDIS_URL": "redis://127.0.0.1:6379/0",
    }.items():
        monkeypatch.setenv(key, value)
    limits = configured_admission().limits
    assert not limits.is_long(899) and limits.is_long(900)
    assert limits.short_reserve == 2 and limits.long_limit == 3
    assert limits.pool_limit(long=True) == 2 and limits.pool_limit(long=False) == 3


@pytest.mark.parametrize("settings", [
    {"long_prompt_tokens": 0}, {"long_limit": 0}, {"short_reserve": 0},
    {"global_limit": 2, "short_reserve": 2}, {"dedicated_long_slots": -1},
    {"dedicated_long_slots": 4}, {"dedicated_long_slots": True},
    {"dedicated_long_slots": 2, "short_reserve": 3},
])
def test_invalid_partition(settings):
    with pytest.raises(ValueError):
        Limits(**settings)


@pytest.mark.core
@pytest.mark.anyio
async def test_atomic_long_limit_does_not_charge_rejected_users(pair):
    a, b = pair(input_tpm=1024)
    users = [f"user:{i}" for i in range(8)]
    results = await asyncio.gather(*(
        (a if i % 2 else b).try_acquire(user, "job", 1024) for i, user in enumerate(users)
    ), return_exceptions=True)
    assert results.count(None) == 1
    assert all(isinstance(r, Rejected) and r.reason == "capacity" and r.bucket == "long"
               for r in results if r is not None)
    winner = results.index(None)
    await refused(b.try_acquire(users[winner], "busy", 1024), None, "user_busy")
    for i in range(3):
        await b.try_acquire(f"short:{i}", "job", 1023)
    assert await a.active(users[winner]) == (1, 4)
    await a.release(users[winner], "job", 700, 1)
    # The denied request would have spent this user's entire input quota.
    await b.try_acquire(users[(winner + 1) % len(users)], "retry", 1024)


@pytest.mark.core
@pytest.mark.anyio
async def test_short_reserve_caps_longs_but_short_can_use_the_whole_shared_model(pair):
    a, b = pair(short_reserve=2, long_limit=4)
    for i in range(2):
        await a.try_acquire(f"long:{i}", "job", 2900)
    await refused(b.try_acquire("long:2", "job", 2900), "long")
    for i in range(2):
        await b.try_acquire(f"short:{i}", "job", 33)
        await a.release(f"long:{i}", "job", 2900, 64)
    for i in (2, 3):
        await b.try_acquire(f"short:{i}", "job", 33)
    assert await a.active("short:3") == (1, 4)
    await refused(a.try_acquire("short:4", "job", 33), None)


@pytest.mark.core
@pytest.mark.anyio
async def test_dedicated_model_reserves_physical_capacity_in_both_directions(pair):
    a, b = pair(global_limit=4, long_limit=3, dedicated_long_slots=1)
    for i in range(3):
        await a.try_acquire(f"short:{i}", "job", 12)
    await refused(b.try_acquire("short:3", "job", 12), "short")
    await b.try_acquire("long:0", "job", 2900)
    await a.release("short:0", "job", 12, 1)
    await refused(a.try_acquire("long:1", "job", 2900), "long")
    await b.try_acquire("short:3", "job", 12)


@pytest.mark.anyio
async def test_one_slot_can_serve_either_class(pair):
    a, b = pair(global_limit=1)
    await a.try_acquire("long", "first", 2900)
    await refused(b.try_acquire("short", "second", 40), None)
    await b.release("long", "first", 2900, 10)
    await b.try_acquire("short", "second", 40)


@pytest.mark.core
@pytest.mark.anyio
async def test_renewal_extends_all_memberships_then_crash_frees_long_slot(pair):
    a, b = pair()
    await a.try_acquire("a", "old", 2000)
    user, shared, ledger, _, _, long_pool, _ = a._keys("a", "old")
    original = await a.redis.zscore(long_pool, ledger)
    a.limits = replace(a.limits, lease_ms=30000)
    await a.renew("a", "old", 5)
    renewed = await a.redis.zscore(long_pool, ledger)
    assert renewed > original
    for slots in (user, shared, long_pool):
        assert await a.redis.zscore(slots, ledger) == renewed
        assert await a.redis.pexpiretime(slots) == renewed
    assert await a.redis.pexpiretime(ledger) == renewed
    await refused(b.try_acquire("b", "new", 2000), "long")
    # Force stale scores as if the worker had crashed. No wall-clock sleeps.
    await a.redis.pexpireat(ledger, 1)
    for slots in (user, shared, long_pool):
        await a.redis.zadd(slots, {ledger: 1})
    await b.try_acquire("b", "new", 2000)
    with pytest.raises(LeaseLost):
        await a.renew("a", "old", 10)
    await a.release("a", "old", 2000, 10)
    await refused(a.try_acquire("c", "third", 2000), "long")


@pytest.mark.anyio
@pytest.mark.parametrize("legacy", [False, True])
async def test_incomplete_membership_fails_closed_and_settles_once(pair, legacy):
    a, b = pair()
    await a.try_acquire("a", "job", 2000)
    keys = a._keys("a", "job")
    await a.redis.zrem(keys[5], keys[2])
    if legacy:
        await a.redis.hdel(keys[2], "pool")
    # Neither an unclassified lease nor a lost pool key means there is spare long capacity.
    await refused(b.try_acquire("b", "retry", 2000), "long")
    with pytest.raises(LeaseLost):
        await a.renew("a", "job", 5)
    await a.release("a", "job", 2000, 5)
    await b.try_acquire("b", "retry", 2000)
    await a.release("a", "job", 2000, 5)
    assert await b.active("b") == (1, 1)


@pytest.mark.core
def test_long_request_rejected_before_sse_headers_short_request_still_works(
        client, token, upstream, monkeypatch):
    admission = client.app.state.admission
    monkeypatch.setattr(admission, "limits", replace(admission.limits, long_prompt_tokens=128))
    client.portal.call(admission.try_acquire, "user:long", "job", 128)

    def send(text):
        return client.post("/v1/chat", headers={"Authorization": "Bearer " + token("other")},
                           json={"messages": [{"role": "user", "content": text}], "stream": True})

    rejected = send("word " * 128)
    assert rejected.status_code == 429 and rejected.json()["bucket"] == "long"
    assert rejected.json()["error"] == "capacity"
    assert int(rejected.headers["Retry-After"]) >= 1 and not upstream
    assert send("short").status_code == 200 and len(upstream) == 1
