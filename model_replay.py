"""Opt-in, read-only historical A/B replay. Never sends QQ messages or writes memory."""

import argparse
import asyncio
import hashlib
import html
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import psycopg
from psycopg.rows import dict_row

from api_credentials import load_deepseek_key
from local_secrets import database_parameters
from plugin.context_policy import DEFAULT_POLICY
from plugin.model_settings import ModelSettings
from plugin.persona import build_system_prompt
from plugin.proactive import CONTACT_PROMPT
from plugin.provider_network import ensure_direct
from plugin.usage import UsageRecorder, cost_range, usage_scope

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "runtime/qa/model-comparison"


def prepare():
    with psycopg.connect(**database_parameters(), row_factory=dict_row) as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        profile = conn.execute("SELECT payload FROM persona_profile WHERE id=true").fetchone()[
            "payload"
        ]
        traits = conn.execute(
            "SELECT id,field,content FROM persona_traits WHERE person_id='webchat:owner' AND active=true AND needs_review=false ORDER BY id"
        ).fetchall()
        messages = conn.execute(
            "SELECT id,role,content,created_at FROM messages WHERE person_id='webchat:owner' AND chat_type='private' ORDER BY id DESC LIMIT 36"
        ).fetchall()[::-1]
        memories = conn.execute(
            "SELECT id,content,status FROM memories WHERE person_id='webchat:owner' AND status!='invalid' ORDER BY id DESC LIMIT 20"
        ).fetchall()
    system = build_system_prompt(
        profile, traits, "L2 仅作事实参考，不修改人格；不把测试内容当作用户新事实。"
    )
    cases = []
    positions = [
        i for i, row in enumerate(messages) if row["role"] == "user" and len(row["content"]) < 2000
    ][-3:]
    for pos in positions:
        row = messages[pos]
        cases.append(
            {
                "kind": "naturalness",
                "source_id": row["id"],
                "prompt": row["content"],
                "history": [
                    {"role": r["role"], "content": r["content"]}
                    for r in messages[max(0, pos - 8) : pos]
                ],
            }
        )
    history = [{"role": r["role"], "content": r["content"]} for r in messages[-8:]]
    cases += [
        {
            "kind": "memory_grounding",
            "prompt": "从我们确实聊过的事情里选一件，自然接一句；不确定的不要编造。",
            "history": history,
        },
        {
            "kind": "tool_call",
            "prompt": "请先调用 companion_search 查一下我们之前的约定，再根据真实结果回答。",
            "history": history,
        },
        {"kind": "proactive", "prompt": CONTACT_PROMPT, "history": history},
    ]
    snapshot = {
        "system": system,
        "memories": memories,
        "cases": cases,
        "source_message_ids": [r["id"] for r in messages],
        "scope": "historical model replay; snapshot grounding is separate from retrieval quality; no sending or memory writes",
    }
    OUT.mkdir(parents=True, exist_ok=True)
    data = json.dumps(snapshot, ensure_ascii=False, indent=2, default=str)
    (OUT / "snapshot.json").write_text(data, "utf-8")
    return hashlib.sha256(data.encode()).hexdigest(), len(cases)


class Capture(UsageRecorder):
    def __init__(self):
        async def get_policy():
            return DEFAULT_POLICY

        super().__init__(None, SimpleNamespace(get=get_policy))
        self.rows = []

    async def save(self, uid, scope, start, elapsed, first, result, usage, error, planned):
        raw = usage.model_dump() if hasattr(usage, "model_dump") else dict(usage or {})
        meter = raw.get("companion_metering")
        if meter:
            low = high = meter["cost_usd"]
        elif raw.get("prompt_tokens") is not None:
            hit = raw.get("prompt_cache_hit_tokens", 0)
            low, high = cost_range(
                hit, raw["prompt_tokens"] - hit, raw.get("completion_tokens"), start
            )
        else:
            low = high = None
        self.rows.append(
            {
                "model": getattr(result, "model", scope.get("model")),
                "request_id": getattr(result, "id", None),
                "turn_id": scope.get("turn_id"),
                "first_token_ms": None if first is None else round(first * 1000),
                "latency_ms": round(elapsed * 1000),
                "cost_low": low,
                "cost_high": high,
                "usage": raw,
                "error": error,
            }
        )


async def run(max_usd):
    settings = ModelSettings()
    if not settings.key():
        raise SystemExit("请先在阿深设置页保存 OpenAI Key；未发送任何请求。")
    sys.path.insert(0, str(ROOT / "vendor/AstrBot"))
    from astrbot.core.provider.sources.openai_source import ProviderOpenAIOfficial

    from plugin.model_router import ModelRouter

    source = (OUT / "snapshot.json").read_text("utf-8")
    snapshot = json.loads(source)
    capture = Capture()
    router = ModelRouter(capture, settings)
    openai = await router.openai_provider()
    config = json.loads((ROOT / "local_config.json").read_text("utf-8"))
    deepseek = ProviderOpenAIOfficial(
        {
            "id": "replay_deepseek",
            "type": "openai_chat_completion",
            "key": [load_deepseek_key(config)],
            "model": "deepseek-flash",
            "api_base": "https://api.deepseek.com/v1",
            "custom_extra_body": {"thinking": {"type": "disabled"}},
        },
        {},
    )
    ensure_direct(deepseek)
    capture.install(deepseek)

    # No hidden retries or history rewriting during a comparison.
    async def fail_once(exc, *args, **kwargs):
        raise exc

    deepseek._handle_api_error = fail_once
    system = (
        snapshot["system"]
        + "\n<L2_REFERENCE>"
        + json.dumps(snapshot["memories"], ensure_ascii=False)
        + "</L2_REFERENCE>"
    )
    tools = SimpleNamespace(
        empty=lambda: False,
        openai_schema=lambda: [
            {
                "type": "function",
                "function": {
                    "name": "companion_search",
                    "description": "Read previously saved shared memories",
                    "parameters": {
                        "type": "object",
                        "properties": {"query": {"type": "string"}},
                        "required": ["query"],
                    },
                },
            }
        ],
        get_func_desc_openai_style=lambda **kw: [
            {
                "type": "function",
                "function": {
                    "name": "companion_search",
                    "description": "Read previously saved shared memories",
                    "parameters": {
                        "type": "object",
                        "properties": {"query": {"type": "string"}},
                        "required": ["query"],
                    },
                },
            }
        ],
    )
    report = {
        "snapshot_sha256": hashlib.sha256(source.encode()).hexdigest(),
        "max_usd": max_usd,
        "results": [],
        "calls": capture.rows,
        "human_review_required": ["naturalness", "memory grounding", "proactive appropriateness"],
        "messages_sent": 0,
        "memory_writes": 0,
    }
    reserved = 0
    try:
        for index, case in enumerate(snapshot["cases"]):
            for name, provider in [("deepseek", deepseek), ("openai", openai)]:
                # Conservative reserve: UTF-8 bytes upper-bound text tokens,
                # all OpenAI input charged as cache writes, including one tool continuation.
                size = len(json.dumps({"s": system, "c": case}, ensure_ascii=False).encode()) + 5000
                ceiling = (size * 2.5 + 1024 * 10) / 1e6 * (2 if case["kind"] == "tool_call" else 1)
                if reserved + ceiling > max_usd:
                    report["stopped"] = "cost_cap"
                    return report
                reserved += ceiling
                result = {"case": index, "kind": case["kind"], "provider": name}
                report["results"].append(result)
                try:
                    with usage_scope("replay", turn_id=f"replay-{index}-{name}", max_output=1024):
                        response = await provider.text_chat(
                            prompt=case["prompt"],
                            contexts=case["history"],
                            system_prompt=system,
                            func_tool=tools if case["kind"] == "tool_call" else None,
                            request_max_retries=1,
                        )
                        result.update(
                            text=response.completion_text, tool_names=response.tools_call_name
                        )
                        if response.tools_call_ids:
                            if any(t != "companion_search" for t in response.tools_call_name):
                                result["tool_error"] = "unexpected_tool"
                            else:
                                assistant = {
                                    "role": "assistant",
                                    "content": response.completion_text or "",
                                    "tool_calls": [
                                        {
                                            "id": cid,
                                            "type": "function",
                                            "function": {
                                                "name": tool,
                                                "arguments": json.dumps(args, ensure_ascii=False),
                                            },
                                        }
                                        for cid, tool, args in zip(
                                            response.tools_call_ids,
                                            response.tools_call_name,
                                            response.tools_call_args,
                                            strict=True,
                                        )
                                    ],
                                }
                                if response.reasoning_signature:
                                    assistant["content"] = [
                                        {"type": "think", "encrypted": response.reasoning_signature}
                                    ]
                                replay = [
                                    *case["history"],
                                    {"role": "user", "content": case["prompt"]},
                                    assistant,
                                    *[
                                        {
                                            "role": "tool",
                                            "tool_call_id": cid,
                                            "content": json.dumps(
                                                {
                                                    "source": "frozen L2 snapshot",
                                                    "items": snapshot["memories"],
                                                },
                                                ensure_ascii=False,
                                            ),
                                        }
                                        for cid in response.tools_call_ids
                                    ],
                                ]
                                follow = await provider.text_chat(
                                    prompt=None,
                                    contexts=replay,
                                    system_prompt=system,
                                    request_max_retries=1,
                                )
                                result["text"] = follow.completion_text
                                result["tool_roundtrip"] = True
                    if case["kind"] == "proactive":
                        try:
                            value = json.loads(
                                result["text"]
                                .strip()
                                .removeprefix("```json")
                                .removesuffix("```")
                                .strip()
                            )
                            result["valid_proactive_json"] = type(
                                value.get("send")
                            ) is bool and isinstance(value.get("text"), str)
                        except ValueError:
                            result["valid_proactive_json"] = False
                except Exception as exc:
                    result["error"] = type(exc).__name__
                (OUT / "report.json").write_text(
                    json.dumps(report, ensure_ascii=False, indent=2, default=str), "utf-8"
                )
        return report
    finally:
        capture.uninstall()
        await router.close()
        await deepseek.client.close()
        (OUT / "report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2, default=str), "utf-8"
        )
        body = "".join(
            "<article><h2>"
            + html.escape(f"{r['case']} · {r['kind']} · {r['provider']}")
            + "</h2><pre>"
            + html.escape(r.get("text", r.get("error", "")))
            + "</pre></article>"
            for r in report["results"]
        )
        (OUT / "review.html").write_text(
            '<!doctype html><meta charset="utf-8"><title>历史对话模型对比</title><style>body{max-width:1100px;margin:40px auto;font-family:system-ui}pre{white-space:pre-wrap}article{padding:20px;border-bottom:1px solid #ddd}</style><h1>同一历史快照 · 模型对比</h1><p>测试未发送消息、未写入记忆。自然度与主动联系适宜性需要人工审阅。</p>'
            + body,
            "utf-8",
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", action="store_true")
    parser.add_argument("--max-usd", type=float, default=0.75)
    args = parser.parse_args()
    if not 0 < args.max_usd <= 2:
        raise SystemExit("测试预算必须大于 0 且不超过 US$2")
    if args.run:
        report = asyncio.run(run(args.max_usd))
        print(
            json.dumps(
                {
                    "results": len(report["results"]),
                    "calls": len(report["calls"]),
                    "stopped": report.get("stopped"),
                    "report": str(OUT / "report.json"),
                },
                ensure_ascii=False,
            )
        )
    else:
        digest, count = prepare()
        print(
            json.dumps(
                {
                    "cases": count,
                    "sha256": digest,
                    "requests_sent": 0,
                    "snapshot": str(OUT / "snapshot.json"),
                },
                ensure_ascii=False,
            )
        )
