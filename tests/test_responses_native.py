"""Real pinned AstrBot Responses adapter with a fake SSE transport, no API spend."""

from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from plugin.responses_usage import install_responses


@pytest.mark.asyncio
@pytest.mark.parametrize("json_mode", [False, True])
@pytest.mark.parametrize("model", ["gpt-6.2-sol", "gpt-6.2-astra"])
async def test_router_json_mode_has_input_instruction_and_preserves_persona(
    monkeypatch, tmp_path, json_mode, model
):
    import copy

    from plugin.model_router import ModelRouter

    monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "vendor/AstrBot"))
    router = ModelRouter(
        NS(install_responses=lambda provider: None),
        NS(key=lambda: "sk-offline-fixture"),
    )
    original = [{"role": "user", "content": "earlier fact"}]
    untouched = copy.deepcopy(original)
    system = "Preserve L0 and approval rules. Return JSON with consistent and reason."
    try:
        provider = await router.openai_provider()
        payload, history = await provider._prepare_chat_payload(
            prompt='{"candidate":"synthetic"}',
            contexts=original,
            system_prompt=system,
            model=model,
            **({"response_format": {"type": "json_object"}} if json_mode else {}),
        )
        assert original == untouched
        assert payload["model"] == model
        assert payload["instructions"] == system
        assert history[0] == original[0]
        assert len(history) == 2
        if json_mode:
            assert payload["text"]["format"] == {"type": "json_object"}
            assert payload["input"][0] == {
                "role": "developer", "content": "Return a valid JSON object."
            }
            assert payload["input"][1]["content"] == "earlier fact"
        else:
            assert "text" not in payload
            assert len(payload["input"]) == 2
    finally:
        await router.close()


@pytest.mark.asyncio
async def test_native_provider_preserves_tool_ids_reasoning_and_pg_history(monkeypatch, tmp_path):
    monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "vendor/AstrBot"))
    from astrbot.core.provider.sources.openai_responses_source import ProviderOpenAIResponses
    from openai.types.responses import Response

    provider = ProviderOpenAIResponses(
        {
            "id": "test",
            "type": "openai_responses",
            "key": ["sk-test-placeholder"],
            "model": "gpt-6.2-sol",
            "api_base": "https://api.openai.com/v1",
            "custom_extra_body": {"reasoning": {"effort": "low"}},
        },
        {},
    )
    calls, saved = [], []
    response = Response.model_construct(
        id="resp_test",
        status="completed",
        model="gpt-6.2-sol",
        output=[
            {
                "type": "reasoning",
                "id": "rs_test",
                "summary": [],
                "encrypted_content": "opaque-test",
            },
            {
                "type": "function_call",
                "call_id": "call_fixed",
                "name": "companion_search",
                "arguments": '{"query":"历史约定"}',
            },
        ],
        usage=None,
    )

    class Stream:
        def __aiter__(self):
            async def events():
                yield NS(type="response.function_call_arguments.delta", delta='{"query":')
                yield NS(type="response.completed", response=response)

            return events()

        async def close(self):
            pass

    async def create(**kwargs):
        calls.append(kwargs)
        return Stream()

    async def get_policy():
        return {"reply_output": 12000, "safety_reserve": 32000}

    async def save(*args):
        saved.append(args)

    provider.client.responses.create = create
    recorder = NS(policy=NS(get=get_policy), resources=[], save=save)
    install_responses(recorder, provider)
    tools = NS(
        empty=lambda: False,
        openai_schema=lambda: [
            {
                "type": "function",
                "function": {
                    "name": "companion_search",
                    "description": "Read memory",
                    "parameters": {
                        "type": "object",
                        "properties": {"query": {"type": "string"}},
                        "required": ["query"],
                    },
                },
            }
        ],
    )
    original = [{"role": "user", "content": "原始历史"}]
    try:
        result = await provider.text_chat(
            prompt="记得我们的约定吗？",
            contexts=original,
            system_prompt="L0 > L1 > L2",
            func_tool=tools,
            request_max_retries=1,
        )
        assert result.tools_call_ids == ["call_fixed"]
        assert result.tools_call_args == [{"query": "历史约定"}]
        assert "opaque-test" in result.reasoning_signature
        assert calls[0]["store"] is False
        assert calls[0]["instructions"] == "L0 > L1 > L2"
        assert original == [{"role": "user", "content": "原始历史"}]
        assert len(saved) == 1
        replay = provider._convert_chat_messages_to_response_input(
            [
                {
                    "role": "assistant",
                    "content": [{"type": "think", "encrypted": result.reasoning_signature}],
                    "tool_calls": [
                        {
                            "id": "call_fixed",
                            "function": {
                                "name": "companion_search",
                                "arguments": '{"query":"历史约定"}',
                            },
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": "call_fixed", "content": "已找到约定"},
            ]
        )
        assert replay[0]["encrypted_content"] == "opaque-test"
        assert replay[-1] == {
            "type": "function_call_output",
            "call_id": "call_fixed",
            "output": "已找到约定",
        }
    finally:
        await provider.client.close()
