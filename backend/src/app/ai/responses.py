"""Responses transport adapter; the agent keeps one provider-neutral tool history."""

import copy
from typing import Any
from urllib.parse import urlparse

ARK_HOST = "ark.cn-beijing.volces.com"


def model_endpoint(base_url: str) -> tuple[str, bool]:
    base = base_url.strip().rstrip("/")
    url = urlparse(base)
    if (
        url.scheme not in {"https", "http"}
        or not url.hostname
        or url.username
        or url.password
        or url.query
        or url.fragment
    ):
        raise ValueError("模型地址必须为 HTTP(S) API 地址")
    if url.path.endswith("/responses"):
        return base, True
    if url.path.endswith("/chat/completions"):
        return base, False
    if url.hostname == ARK_HOST:
        return base + "/responses", True
    return base + "/chat/completions", False


def responses_payload(payload: dict[str, Any], *, ark: bool = False) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    for message in payload.get("messages", []):
        role = message["role"]
        content = message.get("content")
        if role == "tool":
            items.append(
                {
                    "type": "function_call_output",
                    "call_id": message["tool_call_id"],
                    "output": content or "",
                }
            )
            continue
        if role == "assistant" and message.get("_responseItems"):
            items.extend(copy.deepcopy(message["_responseItems"]))
            continue
        if content:
            items.append({"role": role, "content": content})
        for call in message.get("tool_calls", []):
            items.append(
                {
                    "type": "function_call",
                    "call_id": call["id"],
                    "name": call["function"]["name"],
                    "arguments": call["function"]["arguments"],
                }
            )
    result: dict[str, Any] = {"input": items, "store": False, "stream": False}
    if "response_format" in payload:
        result["text"] = {"format": payload["response_format"]}
    if "max_tokens" in payload:
        result["max_output_tokens"] = payload["max_tokens"]
    if "tools" in payload:
        result["tools"] = [{"type": "function", **tool["function"]} for tool in payload["tools"]]
    if "tool_choice" in payload:
        result["tool_choice"] = payload["tool_choice"]
    if ark:
        # Ark enables thinking by default. This app asks for short JSON/tool
        # decisions; avoid spending the output budget on reasoning tokens.
        result["thinking"] = {"type": "disabled"}
        # Some Ark models reject non-default temperature. Use model defaults.
    elif "temperature" in payload:
        result["temperature"] = payload["temperature"]
    return result


def normalize_response(response: dict[str, Any]) -> dict[str, Any]:
    status = response.get("status")
    if response.get("error") or status in {"failed", "cancelled", "queued", "in_progress"}:
        raise ValueError("模型 Responses 请求未成功完成，请检查模型配置后重试")
    incomplete = status == "incomplete"
    reason = (response.get("incomplete_details") or {}).get("reason")
    if incomplete and reason != "max_output_tokens":
        raise ValueError("模型 Responses 输出未完成，结果未执行")
    calls, text, replay = [], [], []
    for item in response.get("output") or []:
        kind = item.get("type")
        if item.get("status") in {"incomplete", "in_progress", "failed"} and not incomplete:
            raise ValueError("模型 Responses 包含未完成的输出条目，结果未执行")
        if kind == "function_call":
            calls.append(
                {
                    "id": item.get("call_id"),
                    "type": "function",
                    "function": {"name": item.get("name"), "arguments": item.get("arguments")},
                }
            )
            replay.append(copy.deepcopy(item))
        elif kind == "message" and item.get("role") == "assistant":
            for part in item.get("content") or []:
                if part.get("type") == "refusal":
                    raise ValueError("模型拒绝了本次请求，未生成可执行结果")
                if part.get("type") == "output_text":
                    text.append(part.get("text", ""))
            replay.append(copy.deepcopy(item))
        elif kind == "reasoning" and item.get("encrypted_content"):
            # Replay encrypted reasoning if a provider returns it. Never expose
            # plaintext reasoning through normalized content or diagnostics.
            replay.append(
                {
                    k: copy.deepcopy(v)
                    for k, v in item.items()
                    if k in {"id", "type", "status", "summary", "encrypted_content"}
                }
            )
    usage = response.get("usage") or {}
    return {
        "id": response.get("id"),
        "model": response.get("model"),
        "choices": [
            {
                "finish_reason": "length" if incomplete else "tool_calls" if calls else "stop",
                "message": {
                    "role": "assistant",
                    "content": "".join(text) or None,
                    "tool_calls": calls,
                    "_responseItems": replay,
                },
            }
        ],
        "usage": {
            "prompt_tokens": usage.get("input_tokens", 0),
            "completion_tokens": usage.get("output_tokens", 0),
            "total_tokens": usage.get("total_tokens", 0),
        },
    }
