"""Normalize native tool responses without confusing parallel proposals with errors."""

import json
from typing import Any


class ToolResponseError(ValueError):
    def __init__(self, message: str, diagnostics: list[dict[str, Any]]) -> None:
        super().__init__(message)
        self.diagnostics = diagnostics


def response_diagnostic(response: dict[str, Any]) -> dict[str, Any]:
    choices = response.get("choices") or []
    choice = choices[0] if choices else {}
    message = choice.get("message") or {}
    calls = message.get("tool_calls") or []
    # Credentials and reasoning traces are never part of diagnostics.
    return {
        "responseId": response.get("id"),
        "model": response.get("model"),
        "finishReason": choice.get("finish_reason"),
        "toolCount": len(calls),
        "message": {
            "content": (message.get("content") or "")[:2000],
            "tool_calls": calls,
        },
        "usage": response.get("usage") or {},
    }


def normalize_decision(response: dict[str, Any], model: str) -> dict[str, Any]:
    choices = response.get("choices") or []
    if not choices:
        raise ValueError("模型响应中没有生成结果")
    choice = choices[0]
    if choice.get("finish_reason") == "length":
        raise ValueError("工具参数生成被输出长度上限截断")
    message = choice.get("message") or {}
    calls = message.get("tool_calls") or []
    if not calls:
        raise ValueError("模型返回了普通文本或空结果，未返回搜索工具调用")
    if any(
        not isinstance(call, dict)
        or call.get("type") != "function"
        or not isinstance(call.get("id"), str)
        or not call["id"]
        or not isinstance(call.get("function"), dict)
        for call in calls
    ) or len({call["id"] for call in calls}) != len(calls):
        raise ValueError("模型返回的工具调用标识或格式无效")
    parsed = []
    for call in calls:
        function = call["function"]
        try:
            arguments = json.loads(function["arguments"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("模型工具参数不是完整JSON对象") from exc
        if not isinstance(arguments, dict) or not isinstance(function.get("name"), str):
            raise ValueError("模型工具名称或参数格式无效")
        parsed.append(arguments)
    # Execute one batch, and explicitly acknowledge the other proposals as
    # deferred so the next model decision can use the latest quotas and results.
    call = calls[0]
    function = call["function"]
    arguments = parsed[0]
    return {
        "name": function["name"],
        "arguments": arguments,
        "selectedToolCallId": call["id"],
        "message": {
            "role": "assistant",
            "content": message.get("content"),
            "tool_calls": calls,
            **(
                {"_responseItems": message["_responseItems"]}
                if message.get("_responseItems")
                else {}
            ),
        },
        "usage": response.get("usage") or {},
        "model": response.get("model", model),
    }


def trim_tool_history(history: list[dict[str, Any]], turns: int = 4) -> list[dict[str, Any]]:
    # An assistant tool-call message and ALL its tool replies are one atomic turn.
    starts = [i for i, row in enumerate(history) if row.get("role") == "assistant"]
    return history[starts[-turns] :] if len(starts) > turns else history
