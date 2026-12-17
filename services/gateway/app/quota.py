"""One-minute token buckets shared by every gateway via Redis."""
from dataclasses import dataclass


@dataclass(frozen=True)
class Limits:
    rpm: int = 30
    input_tpm: int = 12000
    output_tpm: int = 2000
    user_limit: int = 1
    global_limit: int = 4
    lease_ms: int = 15000
    long_prompt_tokens: int = 1024
    long_limit: int = 1
    short_reserve: int = 1
    dedicated_long_slots: int = 0

    def __post_init__(self):
        for name, value in vars(self).items():
            if name == "dedicated_long_slots":
                if type(value) is not int or not 0 <= value < self.global_limit:
                    raise ValueError("dedicated_long_slots must leave capacity for short requests")
                continue
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        if self.short_reserve > max(1, self.global_limit - 1):
            raise ValueError("short_reserve must leave capacity for long requests")
        if self.short_reserve > self.global_limit - self.dedicated_long_slots:
            raise ValueError("short_reserve exceeds the size of the short pool")

    def is_long(self, input_tokens: int) -> bool:
        """Classify the actual templated prompt, including retained history."""
        return input_tokens >= self.long_prompt_tokens

    def pool_limit(self, *, long: bool) -> int:
        if not long:
            # Short requests can fill a shared model, but cannot use a separate long model.
            return self.global_limit - self.dedicated_long_slots
        # A one-slot model must time-share its only slot.
        available = self.dedicated_long_slots or max(1, self.global_limit - self.short_reserve)
        return min(self.long_limit, available)


class Rejected(Exception):
    def __init__(self, reason: str, bucket: str | None, retry_after: int, *, permanent=False):
        super().__init__(reason)
        self.reason = reason
        self.bucket = bucket or None
        self.retry_after = retry_after
        self.permanent = permanent


CLOCK = """
local clock = redis.call('TIME')
local now = clock[1] * 1000 + math.floor(clock[2] / 1000)
"""

# Fixed-point units retain partial token refills across many small charges.
# Every millisecond adds 'rate' units. A token costs 60,000 units. A missing
# key means full, so even an overdrawn bucket lives until its debt is repaid.
BUCKETS = CLOCK + """
local unit = 60000

local function balance(key, rate)
    local row = redis.call('HMGET', key, 'units', 'at')
    local capacity = rate * unit
    if not row[1] then return capacity end
    local elapsed = math.max(0, now - tonumber(row[2]))
    return math.min(capacity, tonumber(row[1]) + elapsed * rate)
end

local function wait_seconds(units, rate, cost)
    return math.ceil((cost * unit - units) / rate / 1000)
end

local function charge(key, rate, units, cost)
    if cost == 0 then return end
    local remaining = units - cost * unit
    local until_full = math.ceil((rate * unit - remaining) / rate)
    if until_full <= 0 then
        redis.call('DEL', key)
    else
        redis.call('HSET', key, 'units', remaining, 'at', now)
        redis.call('PEXPIRE', key, until_full)
    end
end
"""

# A valid attempt spends an RPM token even if later admission fails.
CHECK_RPM = BUCKETS + """
local rate = tonumber(ARGV[1])
local units = balance(KEYS[1], rate)
local wait = wait_seconds(units, rate, 1)
if wait > 0 then return wait end
charge(KEYS[1], rate, units, 1)
return 0
"""
