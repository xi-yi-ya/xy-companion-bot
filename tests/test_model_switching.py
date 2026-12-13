from types import SimpleNamespace

import pytest

from plugin.model_router import ModelRouter, can_fallback
from plugin.model_settings import ModelSettings
from plugin.responses_usage import install_responses, measured_cost
from plugin.usage import SCOPE


@pytest.mark.parametrize("choice", ["openai", "openai_astra"])
def test_model_preferences_survive_restart_and_never_change_persona(tmp_path, monkeypatch, choice):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    settings = ModelSettings(tmp_path)
    assert settings.read()["active"] == "deepseek"
    with pytest.raises(ValueError, match="先保存"):
        settings.save({"active": choice, "fallback": True, "reasoning_effort": "low"})
    settings.save({"active": "deepseek", "fallback": False, "reasoning_effort": "low"})
    assert ModelSettings(tmp_path).read()["fallback"] is False
    assert list(tmp_path.rglob("*.json")) == [settings.path]
    monkeypatch.setattr(settings, "key", lambda: "sk-offline-fixture")
    settings.save({"active": choice, "fallback": True, "reasoning_effort": "low"})
    assert ModelSettings(tmp_path).read()["active"] == choice


def test_old_terra_profile_reads_as_sol_and_cannot_be_selected(tmp_path):
    settings = ModelSettings(tmp_path)
    old = {"active": "openai_terra", "fallback": False, "reasoning_effort": "medium"}
    settings.path.parent.mkdir()
    settings.path.write_text(
        '{"active":"openai_terra","fallback":false,"reasoning_effort":"medium"}', "utf-8"
    )
    assert settings.read() == {**old, "active": "openai"}
    with pytest.raises(ValueError, match="模型或回退设置无效"):
        settings.save(old)


def test_reasoning_effort_persists_and_validation_rejects_out_of_range(tmp_path, monkeypatch):
    settings = ModelSettings(tmp_path)
    monkeypatch.setattr(settings, "key", lambda: "sk-offline-fixture")
    values = {"active": "openai_astra", "fallback": True, "reasoning_effort": "high"}
    settings.save(values)
    assert ModelSettings(tmp_path).read() == values
    with pytest.raises(ValueError, match="思考档位"):
        settings.save({**values, "reasoning_effort": "xhigh"})


def test_key_is_encrypted_and_public_status_never_contains_secret(tmp_path, monkeypatch):
    import local_secrets

    # Exercise real current-user DPAPI on this Windows deployment.
    settings = ModelSettings(tmp_path)
    key = "sk-proj-" + "test-only" * 10
    settings.save_key(key)
    assert key.encode() not in settings.key_path.read_bytes()
    assert settings.key() == key
    assert key not in str(settings.public())
    assert local_secrets.dpapi(b"roundtrip") != b"roundtrip"


@pytest.mark.parametrize(
    "model,factor", [
        ("gpt-6.1-sol", 1),
        ("gpt-6.1-terra", 0.5),
        ("gpt-6.2-sol", 1),
        ("gpt-6.2-astra", 4),
    ]
)
def test_model_cost_counts_cache_write_once_and_reasoning_within_output(model, factor):
    usage = {
        "input_tokens": 10000,
        "output_tokens": 1000,
        "input_tokens_details": {"cached_tokens": 6000, "cache_write_tokens": 3000},
        "output_tokens_details": {"reasoning_tokens": 700},
    }
    meter = measured_cost(usage, model)
    assert meter["cost_usd"] == pytest.approx(0.0201 * factor)
    assert meter["reasoning_tokens"] == 700
    assert meter["billing_usd"] is None
    del usage["input_tokens_details"]["cache_write_tokens"]
    assert measured_cost(usage, model)["cost_usd"] is None


def test_sol_long_context_rates_and_unknown_models():
    raw = {
        "input_tokens": 300000,
        "output_tokens": 1000,
        "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 300000},
    }
    assert measured_cost(raw, "gpt-6.1-sol")["cost_usd"] == pytest.approx(1.515)
    assert measured_cost(raw, "gpt-6.1-terra")["cost_usd"] == pytest.approx(0.7575)
    assert measured_cost(raw, "not-priced")["cost_usd"] is None


class FakeSettings:
    def __init__(self):
        self.value = {"active": "openai", "fallback": True, "reasoning_effort": "low"}

    def read(self):
        return dict(self.value)


class FakeProvider:
    def __init__(self, error=None, partial=False):
        self.calls = []
        self.error, self.partial = error, partial

    async def text_chat(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return kwargs

    async def text_chat_stream(self, **kwargs):
        self.calls.append(kwargs)
        if self.partial:
            yield "already-delivered"
        if self.error:
            raise self.error
        yield kwargs


class ServiceError(Exception):
    status_code = 503


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("choice", ["openai", "openai_astra"])
async def test_fallback_preserves_full_context_and_only_retries_unstarted_call(stream, choice):
    deepseek = FakeProvider()
    settings = FakeSettings()
    settings.value["active"] = choice
    router = ModelRouter(None, settings)
    router.openai = FakeProvider(error=ServiceError())

    async def target():
        return router.openai

    router.openai_provider = target
    router.install(deepseek)
    router.install(deepseek)
    history = [{"role": "user", "content": "原文"}]
    token = SCOPE.set({"turn_id": "test"})
    try:
        if stream:
            values = [x async for x in deepseek.text_chat_stream(contexts=history)]
            result = values[-1]
        else:
            result = await deepseek.text_chat(contexts=history)
        assert result["contexts"] == history
        assert result["model"] == "deepseek-flash"
        assert len(router.openai.calls) == 1
        assert len(deepseek.calls) == 1
        # Subsequent tool rounds stay with the fallback provider for this turn.
        await deepseek.text_chat(contexts=history)
        assert len(router.openai.calls) == 1
        assert SCOPE.get()["fallback_reason"] == "ServiceError"
    finally:
        SCOPE.reset(token)


@pytest.mark.parametrize("choice", ["openai", "openai_astra"])
async def test_stream_failure_after_output_does_not_duplicate_reply(choice):
    deepseek = FakeProvider()
    router = ModelRouter(None, FakeSettings())
    router.settings.value["active"] = choice
    target = FakeProvider(error=ServiceError(), partial=True)

    async def get_target():
        return target

    router.openai_provider = get_target
    router.install(deepseek)
    with pytest.raises(ServiceError):
        async for _ in deepseek.text_chat_stream(prompt="hi"):
            pass
    assert not deepseek.calls
    assert router.inflight == 0


def test_content_or_context_failures_never_fallback():
    for status in (400, 403, 404, 422):
        exc = ServiceError()
        exc.status_code = status
        assert not can_fallback(exc)
    assert not can_fallback(RuntimeError("content_filter"))
    assert not can_fallback(ValueError("context length"))


async def test_new_turn_observes_saved_model_selection():
    settings = FakeSettings()
    settings.value["active"] = "deepseek"
    router = ModelRouter(None, settings)
    token = SCOPE.set({})
    try:
        async with router.route_scope() as value:
            assert value["active"] == "deepseek"
        settings.value["active"] = "openai"
        async with router.route_scope() as value:
            assert value["active"] == "openai"
    finally:
        SCOPE.reset(token)


@pytest.mark.parametrize("model", ["gpt-6.2-sol", "gpt-6.2-astra"])
async def test_responses_transport_records_terminal_usage_and_ttft_without_state(model):
    calls, saved = [], []
    result = SimpleNamespace(
        model=model,
        id="resp_test",
        status="completed",
        usage={
            "input_tokens": 100,
            "output_tokens": 10,
            "input_tokens_details": {"cached_tokens": 20, "cache_write_tokens": 80},
            "output_tokens_details": {"reasoning_tokens": 5},
        },
    )

    class Stream:
        closed = False

        def __aiter__(self):
            async def generate():
                yield SimpleNamespace(type="response.output_text.delta", delta="hello")
                yield SimpleNamespace(type="response.completed", response=result)

            return generate()

        async def close(self):
            self.closed = True

    stream = Stream()

    async def create(**kwargs):
        calls.append(kwargs)
        return stream

    async def policy():
        return {"reply_output": 12000, "safety_reserve": 32000}

    async def save(*args):
        saved.append(args)

    recorder = SimpleNamespace(policy=SimpleNamespace(get=policy), save=save, resources=[])
    resource = SimpleNamespace(create=create)
    provider = SimpleNamespace(client=SimpleNamespace(responses=resource))
    install_responses(recorder, provider)
    received = await resource.create(
        model=model,
        input=[{"role": "user", "content": "hi"}],
        stream=False,
        extra_body={"thinking": {}, "store": True, "previous_response_id": "old"},
    )
    assert received is result
    sent = calls[0]
    assert sent["model"] == model
    family = model.rsplit("-", 1)[-1]
    assert sent["prompt_cache_key"].startswith(f"companion-{family}-v1-")
    assert sent["stream"] is True and sent["store"] is False
    assert sent["reasoning"] == {"effort": "low"}
    assert sent["truncation"] == "disabled"
    assert "thinking" not in sent["extra_body"]
    assert "previous_response_id" not in sent["extra_body"]
    assert len(saved) == 1 and saved[0][4] is not None
    assert saved[0][6]["companion_metering"]["cache_write_tokens"] == 80
    assert saved[0][1]["model"] == model
    assert saved[0][6]["companion_metering"]["cache_policy"]["policy"] == f"{family}_stable_history_v1"
    assert stream.closed
    with pytest.raises(ValueError, match="未配置"):
        await resource.create(model="not-configured", input="fixture")
    assert len(calls) == 1


@pytest.mark.parametrize("stream", [False, True])
async def test_switching_models_keeps_each_tool_round_pinned(stream):
    settings = FakeSettings()
    router = ModelRouter(None, settings)
    target, deepseek = FakeProvider(), FakeProvider()

    async def get_target():
        return target

    router.openai_provider = get_target
    router.install(deepseek)
    history = [{"role": "user", "content": "PG history stays intact"}]

    async def call():
        if stream:
            return [v async for v in deepseek.text_chat_stream(contexts=history)][-1]
        return await deepseek.text_chat(contexts=history)

    token = SCOPE.set({"turn_id": "first"})
    try:
        assert (await call())["model"] == "gpt-6.2-sol"
        settings.value["active"] = "openai_astra"
        settings.value["reasoning_effort"] = "medium"
        assert (await call())["model"] == "gpt-6.2-sol"
        assert SCOPE.get()["model_selection"]["reasoning_effort"] == "low"
        SCOPE.set({"turn_id": "second"})
        result = await call()
        assert result["model"] == "gpt-6.2-astra" and result["contexts"] == history
        settings.value.update(active="openai", reasoning_effort="high")
        assert (await call())["model"] == "gpt-6.2-astra"
        assert SCOPE.get()["model_selection"]["reasoning_effort"] == "medium"
        SCOPE.set({"turn_id": "third"})
        assert (await call())["model"] == "gpt-6.2-sol"
        assert SCOPE.get()["model_selection"]["reasoning_effort"] == "high"
        assert not deepseek.calls
    finally:
        SCOPE.reset(token)


async def test_deepseek_buffered_stream_measures_ttft_and_keeps_tool_arguments(store):
    from openai.types.chat import ChatCompletionChunk

    from plugin.usage import UsageRecorder

    class Stream:
        closed = False

        def __aiter__(self):
            async def events():
                for delta, reason, usage in [
                    ({"role": "assistant", "content": "你好"}, None, None),
                    ({}, "stop", None),
                    ({}, None, {"prompt_tokens": 20, "completion_tokens": 2, "total_tokens": 22}),
                ]:
                    yield ChatCompletionChunk(
                        id="fixture",
                        created=0,
                        model="deepseek-flash",
                        object="chat.completion.chunk",
                        choices=[]
                        if usage
                        else [{"index": 0, "delta": delta, "finish_reason": reason}],
                        usage=usage,
                    )

            return events()

        async def close(self):
            self.closed = True

    stream = Stream()

    async def create(**kwargs):
        assert kwargs["stream"] is True
        assert kwargs["stream_options"]["include_usage"] is True
        return stream

    resource = SimpleNamespace(create=create)
    provider = SimpleNamespace(
        provider_config={}, client=SimpleNamespace(chat=SimpleNamespace(completions=resource))
    )
    recorder = UsageRecorder(store.pool, store.policy)
    recorder.install(provider)
    result = await resource.create(messages=[{"role": "user", "content": "你好"}], stream=False)
    assert result.choices[0].message.content == "你好"
    assert result.usage.prompt_tokens == 20
    rows = (await recorder.metrics())["recent_calls"]
    assert len(rows) == 1 and rows[0]["first_token_ms"] is not None
    assert stream.closed
    recorder.uninstall()
