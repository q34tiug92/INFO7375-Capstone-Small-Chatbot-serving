"""Two independent gateways sharing one real Redis. Never flush other tests' keys."""
import asyncio
from uuid import uuid4

import pytest
from redis.asyncio import Redis

from app.admission import Admission, LeaseLost, Limits, Rejected

pytestmark = pytest.mark.anyio
ALICE = "user:alice"
BOB = "user:bob"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def gateways(redis_url):
    prefix = f"test:{uuid4().hex}"
    async with (
        Redis.from_url(redis_url, decode_responses=True) as first,
        Redis.from_url(redis_url, decode_responses=True) as second,
    ):
        def pair(**settings):
            limits = Limits(**settings)
            return Admission(first, limits, prefix), Admission(second, limits, prefix)

        yield pair


async def denied(operation, reason, bucket=None):
    with pytest.raises(Rejected) as exc:
        await operation
    error = exc.value
    assert (error.reason, error.bucket) == (reason, bucket)
    assert isinstance(error.retry_after, int) and error.retry_after >= 1
    return error


@pytest.mark.core
async def test_two_gateways_share_four_slots_and_denied_users_keep_their_tokens(gateways):
    a, b = gateways(input_tpm=100, global_limit=4)
    users = [f"user:{i}" for i in range(16)]
    results = await asyncio.gather(*(
        (a if i % 2 else b).try_acquire(user, f"r{i}", 100)
        for i, user in enumerate(users)
    ), return_exceptions=True)
    winners = [i for i, result in enumerate(results) if result is None]
    losers = [i for i, result in enumerate(results) if isinstance(result, Rejected)]
    assert (len(winners), len(losers)) == (4, 12), results
    assert all(results[i].reason == "capacity" for i in losers)
    i, j = winners[0], losers[0]
    assert await a.active(users[i]) == (1, 4)
    assert await b.active(users[j]) == (0, 4)
    await a.release(users[i], f"r{i}", 100, 3)
    # The rejected prompt would have used the entire bucket if it were charged.
    await b.try_acquire(users[j], "retry", 100)
    assert await a.active(users[j]) == (1, 4)


@pytest.mark.core
async def test_concurrent_requests_from_one_owner_leave_room_for_another(gateways):
    a, b = gateways(input_tpm=100, user_limit=1, global_limit=4)
    results = await asyncio.gather(*(
        (a if i % 2 else b).try_acquire(ALICE, f"a{i}", 10) for i in range(8)
    ), return_exceptions=True)
    assert results.count(None) == 1, results
    assert all(isinstance(r, Rejected) and r.reason == "user_busy"
               for r in results if r is not None)
    await b.try_acquire(BOB, "bob", 100)
    assert await a.active(BOB) == (1, 2)
    await a.release(ALICE, f"a{results.index(None)}", 10, 2)
    await b.try_acquire(ALICE, "retry", 90)
    assert await a.active(ALICE) == (1, 2)


async def test_attempts_count_toward_rpm_even_when_user_busy(gateways):
    a, b = gateways(rpm=2)
    await a.check_rpm(ALICE)
    await a.try_acquire(ALICE, "first", 5)
    await b.check_rpm(ALICE)
    await denied(b.try_acquire(ALICE, "busy", 5), "user_busy")
    await a.release(ALICE, "first", 5, 4)
    await denied(b.check_rpm(ALICE), "quota", "rpm")
    await b.check_rpm(BOB)
    assert await a.active(BOB) == (0, 0)


@pytest.mark.core
async def test_actual_prompt_usage_replaces_estimate_exactly_once(gateways):
    a, b = gateways(input_tpm=100)
    await a.try_acquire(ALICE, "one", 75)
    await a.release(ALICE, "one", 40, 1)
    await b.release(ALICE, "one", 40, 1)
    await b.try_acquire(ALICE, "two", 50)
    await b.release(ALICE, "two", 50, 1)
    # With one correction 10 remain. A duplicate refund would leave 45.
    await denied(a.try_acquire(ALICE, "three", 20), "quota", "input")
    assert await b.active(ALICE) == (0, 0)
    await a.try_acquire(ALICE, "four", 10)
    await b.try_acquire(BOB, "other", 100)


@pytest.mark.core
async def test_output_uses_cumulative_counts_and_settles_once(gateways):
    a, b = gateways(output_tpm=100)
    await a.try_acquire(ALICE, "one", 5)
    for count in (20, 70, 70):
        await a.renew(ALICE, "one", count)
    await a.release(ALICE, "one", 5, 40)
    await b.release(ALICE, "one", 5, 40)
    # The model reports 40, then 45, then 30. Allow the last answer to
    # finish even though it leaves a debt. Only the next request is rejected.
    for request_id, actual in (("two", 45), ("three", 30)):
        await b.try_acquire(ALICE, request_id, 5)
        await b.release(ALICE, request_id, 5, actual)
    await denied(a.try_acquire(ALICE, "four", 5), "quota", "output")
    assert await b.active(ALICE) == (0, 0)
    await b.try_acquire(BOB, "other", 5)


async def test_provisional_usage_is_visible_to_other_gateways_before_completion(gateways):
    a, b = gateways(output_tpm=40, user_limit=2)
    await a.try_acquire(ALICE, "generating", 5)
    await a.renew(ALICE, "generating", 55)
    await denied(b.try_acquire(ALICE, "too-early", 5), "quota", "output")
    assert await b.active(ALICE) == (1, 1)
    await a.release(ALICE, "generating", 5, 30)
    await b.try_acquire(ALICE, "corrected", 5)


async def test_input_refill_allows_retry_after_advertised_delay(gateways):
    a, b = gateways(input_tpm=120)  # Two tokens per second.
    await a.try_acquire(ALICE, "first", 120)
    await a.release(ALICE, "first", 120, 1)
    error = await denied(b.try_acquire(ALICE, "early", 2), "quota", "input")
    assert error.retry_after == 1
    await asyncio.sleep(error.retry_after + 0.1)
    await b.try_acquire(ALICE, "retry", 2)


async def test_renew_then_crash_expires_lease_without_releasing_successor(gateways):
    a, b = gateways(global_limit=2, lease_ms=1200)
    await a.try_acquire(ALICE, "old", 5)
    await asyncio.sleep(0.7)
    await a.renew(ALICE, "old", 1)
    await asyncio.sleep(0.7)  # Past the original deadline, before the renewal expires.
    assert await b.active(ALICE) == (1, 1)
    await asyncio.sleep(0.7)  # Simulate a gateway crash with no final release.
    await b.try_acquire(ALICE, "new", 5)
    await b.try_acquire(BOB, "other", 5)
    with pytest.raises(LeaseLost):
        await a.renew(ALICE, "old", 2)
    await a.release(ALICE, "old", 5, 2)
    assert await a.active(ALICE) == (1, 2)
    assert await b.active(BOB) == (1, 2)
