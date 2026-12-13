"""Route existing AstrBot calls without changing persona, memory or context builders."""

import asyncio
import copy
from contextlib import asynccontextmanager

from .model_settings import MODELS, ModelSettings
from .usage import SCOPE


def can_fallback(exc):
    # Safety refusals, bad requests, context errors and partial responses never
    # trigger another model. A fallback is for availability, not content policy.
    code = getattr(exc, "status_code", None)
    return code in {401, 429, 500, 502, 503, 504} or type(exc).__name__ in {
        "APIConnectionError",
        "APITimeoutError",
        "MissingOpenAIKey",
    }


class MissingOpenAIKey(RuntimeError):
    pass


class ModelRouter:
    def __init__(self, usage, settings=None):
        self.settings = settings or ModelSettings()
        self.usage = usage
        self.bindings = []
        self.openai = None
        self.inflight = 0
        self.last_fallback = None
        self.lock = asyncio.Lock()

    @property
    def model(self):
        return MODELS[self.settings.read()["active"]]

    async def openai_provider(self):
        async with self.lock:
            if self.openai is None:
                key = self.settings.key()
                if not key:
                    raise MissingOpenAIKey("尚未配置 OpenAI 密钥")
                from astrbot.core.provider.sources.openai_responses_source import (
                    ProviderOpenAIResponses,
                )

                self.openai = ProviderOpenAIResponses(
                    {
                        "id": "companion_openai_responses",
                        "type": "openai_responses",
                        "provider": "openai",
                        "key": [key],
                        "model": MODELS["openai"],
                        "api_base": "https://api.openai.com/v1",
                        "timeout": 180,
                        "modalities": ["text", "image", "tool_use"],
                        "max_context_tokens": 1050000,
                    },
                    {},
                )

                async def no_context_rewrite(exc, *args, **kwargs):
                    raise exc

                self.openai._handle_api_error = no_context_rewrite
                prepare = self.openai._prepare_chat_payload

                async def prepare_with_format(*args, **kwargs):
                    payload, history = await prepare(*args, **kwargs)
                    fmt = kwargs.get("response_format")
                    if isinstance(fmt, dict) and fmt.get("type") == "json_object":
                        payload["text"] = {"format": {"type": "json_object"}}
                        # Responses validates JSON-mode instructions in `input`;
                        # the top-level `instructions` field does not satisfy
                        # that check. Keep the original persona/rules untouched.
                        payload["input"].insert(
                            0,
                            {
                                "role": "developer",
                                "content": "Return a valid JSON object.",
                            },
                        )
                    return payload, history

                self.openai._prepare_chat_payload = prepare_with_format
                self.usage.install_responses(self.openai)
            return self.openai

    def install(self, provider):
        for name in ("text_chat", "text_chat_stream"):
            current = getattr(provider, name)
            if getattr(current, "_companion_router", None) is self:
                continue
            original = getattr(current, "_companion_original", current)
            if name == "text_chat":

                async def routed(*args, _original=original, **kwargs):
                    async with self.route_scope() as choice:
                        if choice["active"] == "deepseek":
                            return await _original(*args, **{**kwargs, "model": MODELS["deepseek"]})
                        try:
                            target = await self.openai_provider()
                            return await target.text_chat(
                                *args,
                                **{**kwargs, "model": MODELS[choice["active"]], "request_max_retries": 1},
                            )
                        except Exception as exc:
                            if not choice["fallback"] or not can_fallback(exc):
                                raise
                            self.note_fallback(exc)
                            return await _original(*args, **{**kwargs, "model": MODELS["deepseek"]})
            else:

                async def routed(*args, _original=original, **kwargs):
                    async with self.route_scope() as choice:
                        emitted = False
                        if choice["active"] != "deepseek":
                            try:
                                target = await self.openai_provider()
                                async for part in target.text_chat_stream(
                                    *args,
                                    **{
                                        **kwargs,
                                        "model": MODELS[choice["active"]],
                                        "request_max_retries": 1,
                                    },
                                ):
                                    emitted = True
                                    yield part
                                return
                            except Exception as exc:
                                if emitted or not choice["fallback"] or not can_fallback(exc):
                                    raise
                                self.note_fallback(exc)
                        async for part in _original(
                            *args, **{**kwargs, "model": MODELS["deepseek"]}
                        ):
                            yield part

            routed._companion_router = self
            routed._companion_original = original
            setattr(provider, name, routed)
            self.bindings.append((provider, name, routed, original))

    @asynccontextmanager
    async def route_scope(self):
        scope = SCOPE.get()
        token = None
        if not scope.get("turn_id"):
            import uuid

            scope = {**scope, "turn_id": uuid.uuid4().hex}
            token = SCOPE.set(scope)
        choice = scope.setdefault("model_selection", copy.deepcopy(self.settings.read()))
        self.inflight += 1
        try:
            yield choice
        finally:
            self.inflight -= 1
            if token is not None:
                SCOPE.reset(token)

    def note_fallback(self, exc):
        from datetime import UTC, datetime

        self.last_fallback = {"at": datetime.now(UTC).isoformat(), "reason": type(exc).__name__}
        SCOPE.get()["fallback_reason"] = type(exc).__name__
        SCOPE.get()["model_selection"]["active"] = "deepseek"

    async def close(self):
        for provider, name, wrapper, original in self.bindings:
            if getattr(provider, name) is wrapper:
                setattr(provider, name, original)
        if self.openai:
            await self.openai.client.close()
            self.openai = None
