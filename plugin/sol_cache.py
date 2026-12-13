"""Sol-only wire cache policy; never owns memory, history or compaction."""

from copy import deepcopy
from hashlib import sha256

POLICY = "sol_stable_history_v1"
OPTIONS = {"mode": "explicit", "ttl": "30m"}
CHECKPOINT_USERS = 8


def accounting_key(scope):
    """Stable, opaque accounting group; never include message IDs or timestamps."""
    group = f"{scope.get('person_id', 'local')}:{scope.get('category', 'other')}"
    return "companion-sol-v1-" + sha256(group.encode()).hexdigest()[:24]


def prepare_input(items):
    """Mark stable input text without changing roles, text or item order.

    PG rebuilds completed user messages with historical timestamps and omits
    temporary retrieval material. Cache completed history, not the current user
    message. Companion puts runtime system messages after that history; stop at
    the first such message. Use fixed eight-user history segments rather than a
    moving final boundary. Retain old markers as history grows; the newest small
    segment is processed normally until it reaches its next fixed checkpoint.
    The API writes only the latest four explicit endpoints and looks up earlier
    endpoints according to its documented bounded lookup window.

    Background calls with only a current prompt get no history breakpoint. In
    explicit mode, unmarked suffixes incur ordinary input cost, not cache writes.
    """
    result = deepcopy(items)
    marked = []
    if not isinstance(result, list):
        return result, {"policy": POLICY, "breakpoint_items": marked}

    # Keep the wire representation stable. Switching old text between scalar and block form
    # can invalidate a cache prefix even though the visible words are unchanged.
    for item in result:
        content = item.get("content")
        if item.get("role") in {"system", "developer", "user"} and isinstance(content, str):
            item["content"] = [{"type": "input_text", "text": content}]

    users = [i for i, item in enumerate(result) if item.get("role") == "user"]
    cutoff = users[-1] if users else 0
    if users:
        cutoff = next(
            (
                i
                for i in range(users[0] + 1, cutoff)
                if result[i].get("role") in {"system", "developer"}
            ),
            cutoff,
        )
    completed = [i for i in users if i < cutoff]
    candidates = [i for n, i in enumerate(completed, 1) if n == 1 or n % CHECKPOINT_USERS == 0]
    if result and result[0].get("role") in {"system", "developer"}:
        candidates.insert(0, 0)

    for i in candidates:
        item = result[i]
        content = item.get("content")
        # Do not relocate images, documents, reasoning or function-call items.
        # A preceding text block is still a safe (if shorter) cache endpoint.
        if isinstance(content, list):
            block = next((b for b in reversed(content) if b.get("type") == "input_text"), None)
            if block is not None:
                block["prompt_cache_breakpoint"] = {"mode": "explicit"}
                marked.append(i)

    return result, {
        "policy": POLICY,
        "checkpoint_users": CHECKPOINT_USERS,
        "breakpoint_items": marked,
    }
