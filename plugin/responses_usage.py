"""Responses transport metering. Unknown usage stays unknown, never zero cost."""

import asyncio
import json
import time
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

from . import sol_cache
from .model_settings import DEFAULTS, MODELS, OPENAI_MODELS

STANDARD_RATES = {
    "gpt-6.1-sol": (2, 0.1, 2.5, 10),
    "gpt-6.1-terra": (1, 0.05, 1.25, 5),
    "gpt-6.2-sol": (2, 0.1, 2.5, 10),
    "gpt-6.2-astra": (8, 0.4, 10, 40),
}


def input_budget(input_items, instructions, tools):
    # Responses embeds local pictures as base64. Image tokens depend on the
    # decoded picture, so reserve image tokens without counting encoded bytes.
    images = 0
    if isinstance(input_items, list):
        budget_items = []
        for item in input_items:
            content = item.get("content") if isinstance(item, dict) else None
            if isinstance(content, list):
                parts = []
                for part in content:
                    if isinstance(part, dict) and part.get("type") == "input_image":
                        images += 1
                        parts.append({k: v for k, v in part.items() if k != "image_url"})
                    else:
                        parts.append(part)
                item = {**item, "content": parts}
            budget_items.append(item)
        input_items = budget_items
    return 12288 * images + len(
        json.dumps(
            {"input": input_items, "instructions": instructions, "tools": tools},
            ensure_ascii=False,
        ).encode()
    )


def measured_cost(raw, model):
    """Standard model prices, 30m cache; API usage is not a billing settlement."""
    details = raw.get("input_tokens_details") or {}
    output_details = raw.get("output_tokens_details") or {}
    inp, out = raw.get("input_tokens"), raw.get("output_tokens")
    read, write = details.get("cached_tokens"), details.get("cache_write_tokens")
    result = {
        "cache_read_tokens": read,
        "cache_write_tokens": write,
        "reasoning_tokens": output_details.get("reasoning_tokens"),
        "cost_usd": None,
        "cost_basis": "usage_incomplete",
        "billing_usd": None,
        "price_date": "2026-11-06",
        "cache_ttl": "30m",
    }
    rate_model = next(
        (name for name in STANDARD_RATES if model == name or model.startswith(name + "-")),
        None,
    )
    if rate_model is None:
        result["cost_basis"] = "unknown_model_price"
        return result
    if rate_model in OPENAI_MODELS:
        result["price_date"] = "2026-12-09"
    if any(type(n) is not int or n < 0 for n in (inp, out, read, write)) or read + write > inp:
        return result
    long = inp > 272000
    input_rate, read_rate, write_rate, output_rate = STANDARD_RATES[rate_model]
    result["cost_usd"] = ((inp - read - write) * input_rate + read * read_rate + write * write_rate) * (
        2 if long else 1
    ) / 1e6 + out * output_rate * (1.5 if long else 1) / 1e6
    result["cost_basis"] = "api_usage_standard_price"
    result["long_context"] = long
    return result


def install_responses(recorder, provider):
    from .usage import SCOPE

    resource = provider.client.responses
    if getattr(resource, "_companion_usage_recorder", None) is recorder:
        return
    original = getattr(resource, "_companion_original_create", resource.create)

    async def create(*args, **kwargs):
        policy = await recorder.policy.get()
        scope = dict(SCOPE.get())
        model = kwargs.get("model", MODELS["openai"])
        if model not in OPENAI_MODELS:
            raise ValueError("未配置的 OpenAI Responses 模型")
        effort = scope.get("model_selection", {}).get(
            "reasoning_effort", DEFAULTS["reasoning_effort"]
        )
        scope.update(provider="openai_responses", model=model, reasoning_effort=effort)
        extra = dict(kwargs.pop("extra_body", None) or {})
        diagnostic_options = (
            kwargs.get("prompt_cache_options") or extra.get("prompt_cache_options") or {}
        )
        # Enforce stateless ownership: PG remains the conversation authority.
        for k in (
            "thinking",
            "max_tokens",
            "previous_response_id",
            "conversation",
            "store",
            "truncation",
            "reasoning",
            "model",
            "max_output_tokens",
            "prompt_cache_retention",
            "prompt_cache_options",
        ):
            extra.pop(k, None)
            kwargs.pop(k, None)
        maximum = min(scope.get("max_output", policy["reply_output"]), 128000)
        kwargs.update(
            model=model,
            reasoning={"effort": effort},
            store=False,
            truncation="disabled",
            max_output_tokens=maximum,
        )
        kwargs["input"], cache_policy = sol_cache.prepare_input(kwargs.get("input"))
        kwargs["prompt_cache_key"] = sol_cache.accounting_key(scope)
        if model == MODELS["openai_astra"]:
            kwargs["prompt_cache_key"] = kwargs["prompt_cache_key"].replace("-sol-", "-astra-")
            cache_policy["policy"] = "astra_stable_history_v1"
        extra["prompt_cache_options"] = dict(sol_cache.OPTIONS)
        if isinstance(diagnostic_options, dict) and diagnostic_options.get(
            "comparison_response_id"
        ):
            extra["prompt_cache_options"]["comparison_response_id"] = diagnostic_options[
                "comparison_response_id"
            ]
        kwargs["extra_body"] = extra
        if kwargs.get("tools"):
            scope["offered_tools"] = [t.get("name", "") for t in kwargs["tools"]]
        # The existing DeepSeek counter is retained for memory segmentation.
        planned = await asyncio.to_thread(
            input_budget, kwargs.get("input"), kwargs.get("instructions"), kwargs.get("tools")
        )
        scope["input_budget_method"] = "utf8_bytes_with_image_reserve"
        uid, start, clock = uuid.uuid4(), datetime.now(UTC), time.monotonic()
        final, first, error, stream = None, None, None, None
        cleanup_error, cause_type = None, None
        closed = False
        recorded = False
        wanted_stream = kwargs.get("stream", False)
        kwargs["stream"] = True  # Measure TTFT even when the caller wants a complete reply.

        async def save():
            nonlocal recorded
            if recorded:
                return
            recorded = True
            active = getattr(resource, "_companion_usage_recorder", None)
            if active is None:
                return
            usage = getattr(final, "usage", None)
            raw = usage.model_dump() if hasattr(usage, "model_dump") else dict(usage or {})
            meter = measured_cost(raw, getattr(final, "model", model))
            meter.update(
                provider="openai_responses",
                turn_id=scope.get("turn_id"),
                fallback_reason=scope.get("fallback_reason"),
                reasoning_effort=effort,
                cache_policy=cache_policy,
                cleanup_error=cleanup_error,
                error_cause=cause_type,
            )
            diagnostics = getattr(final, "prompt_cache_diagnostics", None)
            if diagnostics is not None:
                meter["cache_diagnostics"] = (
                    diagnostics.model_dump() if hasattr(diagnostics, "model_dump") else diagnostics
                )
            raw["companion_metering"] = meter
            raw["prompt_tokens"] = raw.get("input_tokens")
            raw["completion_tokens"] = raw.get("output_tokens")
            raw["prompt_cache_hit_tokens"] = meter["cache_read_tokens"]
            raw["prompt_cache_miss_tokens"] = (
                None
                if raw.get("input_tokens") is None or meter["cache_read_tokens"] is None
                else raw["input_tokens"] - meter["cache_read_tokens"]
            )
            result = SimpleNamespace(
                model=getattr(final, "model", model),
                id=getattr(final, "id", None),
                choices=[SimpleNamespace(finish_reason=getattr(final, "status", None))],
            )
            try:
                await active.save(
                    uid, scope, start, time.monotonic() - clock, first, result, raw, error, planned
                )
            except Exception:
                import logging

                logging.getLogger(__name__).warning(
                    "Responses usage persistence failed; response preserved"
                )

        async def close_stream():
            nonlocal closed, cleanup_error
            if stream is None or closed:
                return
            closed = True
            try:
                await stream.close()
            except Exception as exc:
                # Cleanup cannot invalidate an already received terminal result
                # or mask the original transport exception before completion.
                cleanup_error = type(exc).__name__

        async def events():
            nonlocal final, first, error, stream, cause_type
            try:
                if planned + maximum + policy["safety_reserve"] > 1050000:
                    raise ValueError("OpenAI 完整输入超过保守上下文预算；未裁剪历史")
                stream = await original(*args, **kwargs)
                terminal = False
                async for event in stream:
                    kind = getattr(event, "type", "")
                    if (
                        first is None
                        and kind
                        in {
                            "response.output_text.delta",
                            "response.function_call_arguments.delta",
                            "response.reasoning_text.delta",
                            "response.reasoning_summary_text.delta",
                        }
                        and getattr(event, "delta", None)
                    ):
                        first = time.monotonic() - clock
                    if kind in {"response.completed", "response.incomplete", "response.failed"}:
                        terminal = True
                        final = event.response
                        if kind != "response.completed":
                            error = kind
                        # Terminal is authoritative. Never read the closed HTTP
                        # stream again (the [DONE] packet may arrive separately).
                        await close_stream()
                        await save()
                        yield event
                        return
                    yield event
                if not terminal:
                    raise RuntimeError("Responses stream ended without terminal usage")
            except BaseException as exc:
                error = type(exc).__name__
                cause_type = type(exc.__cause__).__name__ if exc.__cause__ else None
                raise
            finally:
                try:
                    await close_stream()
                finally:
                    await save()

        if wanted_stream:
            return events()
        async for _ in events():
            pass
        return final

    resource.create = create
    resource._companion_original_create = original
    resource._companion_usage_recorder = recorder
    recorder.resources.append((resource, create, original))
