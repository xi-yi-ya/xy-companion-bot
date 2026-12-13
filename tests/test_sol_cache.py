import copy
import json

from plugin.sol_cache import accounting_key, prepare_input


def plain(items):
    """Ignore wire-only text-block shape and cache metadata, not text/roles."""
    items = copy.deepcopy(items)
    for item in items:
        content = item.get("content")
        if isinstance(content, list):
            for block in content:
                block.pop("prompt_cache_breakpoint", None)
            if len(content) == 1 and content[0].get("type") == "input_text":
                item["content"] = content[0]["text"]
    return items


def history(n):
    return [
        {"role": role, "content": f"{role} historical turn {i}"}
        for i in range(n)
        for role in ("user", "assistant")
    ]


def request(n, state):
    return [
        {"role": "system", "content": "L0 > approved L1 > reference L2"},
        {"role": "system", "content": "Unchanged PG continuity summary"},
        *history(n),
        {"role": "system", "content": f"Per-turn trusted state {state}"},
        {"role": "user", "content": f"Current prompt and temporary retrieval {state}"},
    ]


def prefixes(items, meta):
    items = copy.deepcopy(items)
    for item in items:
        if isinstance(item.get("content"), list):
            for block in item["content"]:
                block.pop("prompt_cache_breakpoint", None)
    return {json.dumps(items[: i + 1]) for i in meta["breakpoint_items"]}


def test_growing_history_reuses_previous_checkpoint_without_caching_dynamic_suffix():
    original = request(30, "A")
    untouched = copy.deepcopy(original)
    first, meta = prepare_input(original)
    assert original == untouched and plain(first) == original
    assert len(meta["breakpoint_items"]) == 5
    assert all(i < len(first) - 2 for i in meta["breakpoint_items"])
    longest = max(prefixes(first, meta), key=len)
    for growth in (1, 2, 10):
        second, next_meta = prepare_input(request(30 + growth, "B"))
        assert longest in prefixes(second, next_meta)
        # Cache markers themselves remain append-only inside the shared prefix.
        end = meta["breakpoint_items"][-1] + 1
        assert first[:end] == second[:end]


def test_current_prompt_and_tool_results_are_not_mistaken_for_pg_history():
    items = request(5, "A") + [
        {"type": "reasoning", "id": "rs", "encrypted_content": "opaque"},
        {"type": "function_call", "call_id": "call-1", "name": "read", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "call-1", "output": "result"},
    ]
    result, meta = prepare_input(items)
    assert plain(result) == items
    assert result[-3:] == items[-3:]
    assert all(i < len(items) - 5 for i in meta["breakpoint_items"])


def test_single_prompt_has_no_unreusable_cache_write():
    for items in ("single prompt", [{"role": "user", "content": "single prompt"}]):
        result, meta = prepare_input(items)
        assert result == items if isinstance(items, str) else plain(result) == items
        assert meta["breakpoint_items"] == []


def test_multimodal_order_and_roles_stay_exact_and_images_are_not_rewritten():
    items = [
        {"role": "system", "content": "fixed rules"},
        {
            "role": "user",
            "content": [
                {"type": "input_text", "text": "historical attachment"},
                {"type": "input_image", "image_url": "data:image/png;base64,fixture"},
            ],
        },
        {"role": "assistant", "content": "historical description"},
        {"role": "user", "content": "current"},
    ]
    result, _ = prepare_input(items)
    assert plain(result) == items
    assert result[1]["content"][1] == items[1]["content"][1]


def test_compaction_boundary_never_replays_old_content():
    original = request(30, "A")
    prepare_input(original)
    compacted = request(2, "B")
    compacted[1]["content"] = "New summary chosen by existing PG compactor"
    result, _ = prepare_input(compacted)
    assert plain(result) == compacted


def test_cache_accounting_group_is_stable_across_turns_and_opaque():
    a = {"person_id": "private-owner", "category": "chat", "message_id": 1}
    b = {**a, "message_id": 2, "turn_id": "different"}
    assert accounting_key(a) == accounting_key(b)
    assert accounting_key(a) != accounting_key({**a, "person_id": "group-1"})
    assert accounting_key(a) != accounting_key({**a, "category": "summary"})
    assert "private-owner" not in accounting_key(a)
