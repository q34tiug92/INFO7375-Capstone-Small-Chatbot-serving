"""Atomic admission and settlement for one shared Redis instance."""
from redis.asyncio import Redis

from .quota import BUCKETS, CHECK_RPM, CLOCK, Limits, Rejected


class LeaseLost(Exception):
    """The gateway must cancel inference. A missing lease cannot be renewed."""


# Key order: user slots, global slots, ledger, input, output, long slots, short slots.
# Each sorted set contains ledger keys scored by expiry in Redis milliseconds.
_PRUNE = """
local user, global = KEYS[1], KEYS[2]
redis.call('ZREMRANGEBYSCORE', user, '-inf', now)
redis.call('ZREMRANGEBYSCORE', global, '-inf', now)
"""

_EXTEND = """
local ledger = KEYS[3]
local function pool_key(pool)
    return pool == 'long' and KEYS[6] or KEYS[7]
end
local function extend(lease_ms, pool)
    local deadline = now + lease_ms
    redis.call('PEXPIREAT', ledger, deadline)
    for _, slots in ipairs({KEYS[1], KEYS[2], pool_key(pool)}) do
        redis.call('ZADD', slots, deadline, ledger)
        local latest = redis.call('ZREVRANGE', slots, 0, 0, 'WITHSCORES')[2]
        redis.call('PEXPIREAT', slots, latest)
    end
end
"""

_ACQUIRE = BUCKETS + _PRUNE + _EXTEND + """
local input_rate, output_rate = tonumber(ARGV[1]), tonumber(ARGV[2])
local user_limit, global_limit = tonumber(ARGV[3]), tonumber(ARGV[4])
local lease_ms, prompt = tonumber(ARGV[5]), tonumber(ARGV[6])
local pool, pool_limit = ARGV[7], tonumber(ARGV[8])

local function retry_after(slots)
    local first = redis.call('ZRANGE', slots, 0, 0, 'WITHSCORES')[2]
    return math.max(1, math.ceil((tonumber(first) - now) / 1000))
end

if redis.call('ZCARD', user) >= user_limit or redis.call('ZSCORE', user, ledger) then
    return {'user_busy', '', retry_after(user)}
end
local total = redis.call('ZCARD', global)
redis.call('ZREMRANGEBYSCORE', KEYS[6], '-inf', now)
redis.call('ZREMRANGEBYSCORE', KEYS[7], '-inf', now)
local slots = pool_key(pool)
-- Existing leases from a previous gateway version have no class membership.
-- Count them against either pool until they finish. Never assume they are short.
local unknown = math.max(0, total - redis.call('ZCARD', KEYS[6]) - redis.call('ZCARD', KEYS[7]))
if pool_limit < global_limit and redis.call('ZCARD', slots) + unknown >= pool_limit then
    return {'capacity', pool, retry_after(unknown > 0 and global or slots)}
end
if total >= global_limit then
    return {'capacity', '', retry_after(global)}
end

local input = balance(KEYS[4], input_rate)
local output = balance(KEYS[5], output_rate)
local input_wait = wait_seconds(input, input_rate, prompt)
local output_wait = wait_seconds(output, output_rate, 1)
if input_wait > 0 and input_wait >= output_wait then
    return {'quota', 'input', input_wait}
end
if output_wait > 0 then return {'quota', 'output', output_wait} end

-- Reserve only the prompt. Generated tokens are charged as they arrive.
charge(KEYS[4], input_rate, input, prompt)
redis.call('HSET', ledger, 'input', prompt, 'output', 0, 'pool', pool)
extend(lease_ms, pool)
return nil
"""

_UPDATE = BUCKETS + _EXTEND + """
local operation, lease_ms = ARGV[1], tonumber(ARGV[2])
local input_rate, output_rate = tonumber(ARGV[3]), tonumber(ARGV[4])
local input, output = tonumber(ARGV[5]), tonumber(ARGV[6])

for i = 1, 2 do
    local deadline = redis.call('ZSCORE', KEYS[i], ledger)
    if not deadline or tonumber(deadline) <= now then return 0 end
end
local prior = redis.call('HMGET', ledger, 'input', 'output', 'pool')
if not prior[1] or not prior[2] then return 0 end
local delta = output - tonumber(prior[2])

if operation == 'renew' then
    -- The ledger's original classification survives changes in measured token usage.
    local pool = prior[3]
    if pool ~= 'long' and pool ~= 'short' then return 0 end
    local deadline = redis.call('ZSCORE', pool_key(pool), ledger)
    if not deadline or tonumber(deadline) <= now then return 0 end
    -- Heartbeats carry cumulative counts, so replaying a sample is free.
    if delta > 0 then
        charge(KEYS[5], output_rate, balance(KEYS[5], output_rate), delta)
        redis.call('HSET', ledger, 'output', output)
    end
    extend(lease_ms, pool)
else
    -- Exact final counts may refund an overestimate or overdraw the bucket.
    charge(KEYS[4], input_rate, balance(KEYS[4], input_rate), input - tonumber(prior[1]))
    charge(KEYS[5], output_rate, balance(KEYS[5], output_rate), delta)
    redis.call('ZREM', KEYS[1], ledger)
    redis.call('ZREM', KEYS[2], ledger)
    redis.call('ZREM', KEYS[6], ledger)
    redis.call('ZREM', KEYS[7], ledger)
    redis.call('DEL', ledger)
end
return 1
"""

_ACTIVE = CLOCK + _PRUNE + """
return {redis.call('ZCARD', user), redis.call('ZCARD', global)}
"""


def _tokens(count: int) -> int:
    if type(count) is not int or count < 0:
        raise ValueError("Token counts must be nonnegative integers")
    return count


class Admission:
    def __init__(self, redis: Redis, limits: Limits, prefix: str):
        if not prefix:
            raise ValueError("Redis prefix cannot be empty")
        self.redis = redis
        self.limits = limits
        self.prefix = prefix
        self._rpm = redis.register_script(CHECK_RPM)
        self._acquire = redis.register_script(_ACQUIRE)
        self._update = redis.register_script(_UPDATE)
        self._active = redis.register_script(_ACTIVE)

    def _slots(self, owner: str) -> list[str]:
        if not owner:
            raise ValueError("Owner cannot be empty")
        return [f"{self.prefix}:user:{owner}", f"{self.prefix}:global"]

    def _keys(self, owner: str, request_id: str) -> list[str]:
        if not request_id:
            raise ValueError("Request ID cannot be empty")
        return self._slots(owner) + [
            f"{self.prefix}:lease:{len(owner)}:{owner}:{request_id}",
            f"{self.prefix}:input:{owner}",
            f"{self.prefix}:output:{owner}",
            f"{self.prefix}:pool:long",
            f"{self.prefix}:pool:short",
        ]

    async def check_rpm(self, owner: str) -> None:
        if not owner:
            raise ValueError("Owner cannot be empty")
        wait = await self._rpm(keys=[f"{self.prefix}:rpm:{owner}"], args=[self.limits.rpm])
        if wait:
            raise Rejected("quota", "rpm", wait)

    async def try_acquire(self, owner: str, request_id: str, input_tokens: int) -> None:
        cfg = self.limits
        if _tokens(input_tokens) > cfg.input_tpm:
            raise Rejected("quota", "input", 0, permanent=True)
        long = cfg.is_long(input_tokens)
        denied = await self._acquire(
            keys=self._keys(owner, request_id),
            args=[cfg.input_tpm, cfg.output_tpm, cfg.user_limit, cfg.global_limit,
                  cfg.lease_ms, input_tokens, "long" if long else "short", cfg.pool_limit(long=long)],
        )
        if denied:
            raise Rejected(*denied)

    async def renew(self, owner: str, request_id: str, output_tokens: int) -> None:
        cfg = self.limits
        live = await self._update(
            keys=self._keys(owner, request_id),
            args=["renew", cfg.lease_ms, cfg.input_tpm, cfg.output_tpm, 0, _tokens(output_tokens)],
        )
        if not live:
            raise LeaseLost

    async def release(self, owner: str, request_id: str, input_tokens: int, output_tokens: int) -> None:
        """Settle a live request once. Expired and already released IDs are harmless."""
        cfg = self.limits
        await self._update(
            keys=self._keys(owner, request_id),
            args=["release", cfg.lease_ms, cfg.input_tpm, cfg.output_tpm,
                  _tokens(input_tokens), _tokens(output_tokens)],
        )

    async def active(self, owner: str) -> tuple[int, int]:
        user_count, global_count = await self._active(keys=self._slots(owner))
        return user_count, global_count
