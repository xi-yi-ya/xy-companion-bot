"""Real SDK and loopback HTTP: packet boundaries must not discard success."""

import asyncio
import json
from types import SimpleNamespace as NS

import httpx2
import pytest
from openai import AsyncOpenAI

from plugin.model_router import ModelRouter
from plugin.responses_usage import input_budget, install_responses
from plugin.usage import SCOPE


def test_budget_treats_base64_as_image_tokens_without_altering_payload():
    encoded = "data:image/png;base64," + "A" * 1_200_000
    image = {"type": "input_image", "image_url": encoded, "detail": "auto"}
    payload = [{"role": "user", "content": [{"type": "input_text", "text": "看图"}, image]}]
    measured = input_budget(payload, "描述图片", [])
    assert 12288 < measured < 13000
    assert image["image_url"] == encoded
    payload[0]["content"][0]["text"] = "文" * 350_000
    assert input_budget(payload, "描述图片", []) > 1050000


@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize(
    "choice,model,effort",
    [
        ("openai", "gpt-6.2-sol", "low"),
        ("openai", "gpt-6.2-sol", "medium"),
        ("openai", "gpt-6.2-sol", "high"),
        ("openai_astra", "gpt-6.2-astra", "low"),
        ("openai_astra", "gpt-6.2-astra", "medium"),
        ("openai_astra", "gpt-6.2-astra", "high"),
    ],
)
async def test_terminal_packet_never_causes_fallback(split, streaming, choice, model, effort):
    saved, fallback_calls, wire, handlers = [], [], [], set()
    terminal = {
        "type": "response.completed",
        "response": {
            "id": "resp_local",
            "model": model,
            "status": "completed",
            "output": [],
            "usage": {
                "input_tokens": 100,
                "output_tokens": 1,
                "total_tokens": 101,
                "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 100},
                "output_tokens_details": {"reasoning_tokens": 0},
            },
        },
    }

    async def serve(reader, writer):
        handlers.add(asyncio.current_task())
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            size = next(
                int(x.split(b":")[1])
                for x in headers.split(b"\r\n")
                if x.lower().startswith(b"content-length:")
            )
            wire.append(json.loads(await reader.readexactly(size)))
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                b"Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
            )
            body = ("event: response.completed\ndata: " + json.dumps(terminal) + "\n\n").encode()
            tail = b"data: [DONE]\n\n"

            def chunk(value):
                return f"{len(value):x}\r\n".encode() + value + b"\r\n"

            if split:
                writer.write(chunk(body))
                await writer.drain()
                await asyncio.sleep(0.05)
                writer.write(chunk(tail) + b"0\r\n\r\n")
            else:
                writer.write(chunk(body + tail) + b"0\r\n\r\n")
            await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()
            handlers.discard(asyncio.current_task())

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    client = AsyncOpenAI(
        api_key="sk-offline-fixture",
        base_url=f"http://127.0.0.1:{port}/v1",
        max_retries=0,
        http_client=httpx2.AsyncClient(trust_env=False),
    )

    async def policy():
        return {"reply_output": 100, "safety_reserve": 100}

    async def save(*args):
        saved.append(args)

    install_responses(NS(policy=NS(get=policy), save=save, resources=[]), NS(client=client))

    async def chat(**kwargs):
        assert kwargs["model"] == model
        return await client.responses.create(model=kwargs["model"], input="fixture", stream=False)

    async def stream(**kwargs):
        async for event in await client.responses.create(
            model=kwargs["model"], input="fixture", stream=True
        ):
            yield event

    async def fallback(**kwargs):
        fallback_calls.append(kwargs)
        return "fallback"

    async def fallback_stream(**kwargs):
        fallback_calls.append(kwargs)
        yield "fallback"

    router = ModelRouter(
        None, NS(read=lambda: {"active": choice, "fallback": True, "reasoning_effort": effort})
    )
    target = NS(text_chat=chat, text_chat_stream=stream)

    async def get_target():
        return target

    router.openai_provider = get_target
    provider = NS(text_chat=fallback, text_chat_stream=fallback_stream)
    router.install(provider)
    token = SCOPE.set({})
    try:
        if streaming:
            events = [x async for x in provider.text_chat_stream()]
            assert events[-1].response.status == "completed"
        else:
            assert (await provider.text_chat()).status == "completed"
        assert not fallback_calls and router.last_fallback is None
        assert len(saved) == 1 and saved[0][7] is None
        assert saved[0][6]["input_tokens"] == 100
        assert wire[0]["model"] == model
        assert wire[0]["reasoning"] == {"effort": effort}
        assert saved[0][6]["companion_metering"]["reasoning_effort"] == effort
        cache_namespace = "astra" if choice == "openai_astra" else "sol"
        assert wire[0]["prompt_cache_key"].startswith(f"companion-{cache_namespace}-")
    finally:
        SCOPE.reset(token)
        await router.close()
        await client.close()
        server.close()
        await server.wait_closed()
        if handlers:
            await asyncio.gather(*handlers)


@pytest.mark.parametrize("terminal", [True, False])
async def test_cleanup_failure_is_recorded_without_masking_result_or_primary_error(terminal):
    saved = []

    class Stream:
        async def __aiter__(self):
            if terminal:
                yield NS(
                    type="response.completed",
                    response=NS(model="gpt-6.2-sol", status="completed", usage={}),
                )
                raise AssertionError("Read after terminal")
            raise ValueError("primary failure")

        async def close(self):
            raise OSError("cleanup failure")

    async def create(**kwargs):
        return Stream()

    async def policy():
        return {"reply_output": 100, "safety_reserve": 100}

    async def save(*args):
        saved.append(args)

    resource = NS(create=create)
    install_responses(
        NS(policy=NS(get=policy), save=save, resources=[]), NS(client=NS(responses=resource))
    )
    if terminal:
        assert (await resource.create(input="fixture")).status == "completed"
    else:
        with pytest.raises(ValueError, match="primary failure"):
            await resource.create(input="fixture")
    assert len(saved) == 1
    assert saved[0][7] == (None if terminal else "ValueError")
    assert saved[0][6]["companion_metering"]["cleanup_error"] == "OSError"
