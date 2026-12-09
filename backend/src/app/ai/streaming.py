"""Read model SSE without exposing reasoning or executing unfinished tool calls."""

import json
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import httpx

from app.ai.responses import normalize_response

TextSink = Callable[[str], Awaitable[None]]


async def sse_data(response: httpx.Response) -> AsyncIterator[str]:
    lines: list[str] = []
    async for line in response.aiter_lines():
        if not line:
            if lines:
                yield "\n".join(lines)
                lines = []
        elif line.startswith("data:"):
            lines.append(line[5:].lstrip(" "))
    if lines:
        yield "\n".join(lines)


async def read_stream(
    response: httpx.Response, responses: bool, on_text: TextSink
) -> dict[str, Any]:
    if "text/event-stream" not in response.headers.get("content-type", ""):
        raise ValueError("模型服务没有返回流式响应，请检查所选模型和 API 是否支持 SSE")
    text = ""
    calls: dict[int, dict[str, Any]] = {}
    items: dict[int, dict[str, Any]] = {}
    finish = None
    final = None
    observed = False
    try:
        async for data in sse_data(response):
            if data == "[DONE]":
                break
            observed = True
            event = json.loads(data)
            if event.get("error") or event.get("type") in {"error", "response.failed"}:
                raise ValueError("模型流式请求失败，已停止本轮处理")
            if responses:
                kind = event.get("type")
                if kind == "response.output_text.delta":
                    text += event.get("delta", "")
                    await on_text(text)
                elif kind == "response.output_item.done":
                    items[event["output_index"]] = event["item"]
                elif kind in {"response.completed", "response.incomplete"}:
                    final = dict(event["response"])
                    if not final.get("output") and items:
                        final["output"] = [items[i] for i in sorted(items)]
                    break
                continue
            for choice in event.get("choices") or []:
                if choice.get("index", 0) != 0:
                    continue
                delta = choice.get("delta") or {}
                if delta.get("refusal"):
                    raise ValueError("模型拒绝了本次请求")
                if delta.get("content"):
                    text += delta["content"]
                    await on_text(text)
                for fragment in delta.get("tool_calls") or []:
                    index = fragment.get("index", 0)
                    call = calls.setdefault(
                        index,
                        {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
                    )
                    if fragment.get("id"):
                        call["id"] = fragment["id"]
                    for key in ("name", "arguments"):
                        call["function"][key] += (fragment.get("function") or {}).get(key, "")
                if choice.get("finish_reason"):
                    finish = choice["finish_reason"]
    except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
        if observed:
            # Retrying after any streamed event could duplicate visible output
            # or mix two sets of tool arguments. The user can explicitly retry.
            raise ValueError("模型流式输出中断，已保留收到的文字；请重试") from exc
        raise
    if responses:
        if final is None:
            raise ValueError("模型流式输出中断，未收到完成标记，未执行工具")
        return normalize_response(final)
    if finish not in {"stop", "tool_calls", "length"}:
        raise ValueError("模型流式输出中断，未收到完成标记，未执行工具")
    return {
        "choices": [
            {
                "finish_reason": finish,
                "message": {
                    "role": "assistant",
                    "content": text or None,
                    "tool_calls": [calls[i] for i in sorted(calls)],
                },
            }
        ]
    }
