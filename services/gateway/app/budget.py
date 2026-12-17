"""Measure prompts with the same GGUF tokenizer and Jinja template as generation."""
import httpx


class BudgetExceeded(Exception):
    """Even the system message and current question exceed the slot budget."""


class TokenizerUnavailable(Exception):
    """The inference server did not return a usable template or token list."""


def thinking_budget(max_tokens: int, enabled: bool, cap: int, answer_reserve: int) -> int:
    """Leave space inside the requested total, including the model's closing delimiters."""
    if cap < 0 or answer_reserve < 1:
        raise ValueError("Expected a nonnegative thinking cap and positive answer reserve")
    if not enabled:
        return 0
    # A tiny allowance for reasoning is less useful than answering directly.
    allowance = min(cap, max_tokens // 3, max_tokens - answer_reserve - 8)
    return allowance if allowance >= 16 else 0


def answer_guidance(max_tokens: int, budget: int) -> str:
    """Give short, budgeted turns a length target. Only the backend enforces token counts."""
    if not budget or max_tokens > 512:
        return ""
    words = max(8, (max_tokens - budget - 8) // 3)
    return (f"\nKeep the final answer under {words} words or the equivalent in the user's language. "
            "Start with the answer, use short sentences and finish within this limit.")


async def _post(client, base_url, route, payload):
    try:
        response = await client.post(base_url.rstrip("/") + route, json=payload, timeout=5.0)
        response.raise_for_status()
        data = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise TokenizerUnavailable from exc
    if not isinstance(data, dict):
        raise TokenizerUnavailable
    return data


async def _count(client, base_url, text, *, parse_special):
    if not text:
        return 0
    data = await _post(client, base_url, "/tokenize", {
        "content": text, "add_special": False, "parse_special": parse_special,
    })
    ids = data.get("tokens")
    if not isinstance(ids, list) or not ids or any(type(i) is not int or i < 0 for i in ids):
        raise TokenizerUnavailable
    return len(ids)


async def count_output(client: httpx.AsyncClient, base_url: str, text: str) -> int:
    """Estimate cumulative generated tokens when final model usage is unavailable."""
    return await _count(client, base_url, text, parse_special=False)


async def prepare_prompt(
    client: httpx.AsyncClient, base_url: str, messages: list[dict],
    max_tokens: int, context_limit: int, enable_thinking: bool,
) -> tuple[list[dict], int]:
    """Keep the longest suffix of complete turns that leaves room for generation.

    The gateway provides [system, (user, assistant)*, current user]. Only the
    generation copy is trimmed. The stored conversation remains intact.
    """
    available = context_limit - max_tokens
    if available <= 0:
        raise BudgetExceeded
    turns = (len(messages) - 2) // 2
    # One template/tokenize pair for ordinary short chats. Grow the window
    # geometrically to avoid sending an entire long archive to the tokenizer.
    low, high = -1, turns + 1
    keep = min(8, turns)
    best = None
    while high - low > 1:
        candidate = messages[:1] + messages[-(2 * keep + 1):]
        data = await _post(client, base_url, "/apply-template", {
            "messages": candidate,
            "chat_template_kwargs": {"enable_thinking": enable_thinking},
        })
        prompt = data.get("prompt")
        if not isinstance(prompt, str) or not prompt:
            raise TokenizerUnavailable
        count = await _count(client, base_url, prompt, parse_special=True)
        if count <= available:
            low = keep
            best = candidate, count
        else:
            high = keep
        keep = min(turns, keep * 2) if high > turns else (low + high) // 2
    if best is None:
        raise BudgetExceeded
    return best


async def plan_generation(client, base_url, system, history, question, max_tokens, context_limit, budget):
    """Fit the exact template sent to generation. Only retry the tokenizer, never generation."""
    for allowance in ([budget, 0] if budget else [0]):
        messages = [{"role": "system", "content": system + answer_guidance(max_tokens, allowance)},
                    *history, question]
        try:
            fitted, count = await prepare_prompt(client, base_url, messages, max_tokens,
                                                 context_limit, allowance > 0)
        except BudgetExceeded:
            if not allowance:
                raise
            # A length hint must not disqualify an otherwise valid current question.
            continue
        return fitted, count, allowance
