"""Durable diagnostic payloads. Never collect browser storage or model credentials."""

import re
import traceback
from typing import Any

from pydantic import ValidationError

SECRET_KEYS = {
    "apikey",
    "encryptedkey",
    "authorization",
    "cookie",
    "cookies",
    "setcookie",
    "password",
    "secret",
    "token",
    "accesstoken",
    "refreshtoken",
    "storagestate",
}


def redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            str(key): "[redacted]"
            if re.sub(r"[^a-z]", "", str(key).lower()) in SECRET_KEYS
            else redact(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact(item) for item in value]
    if isinstance(value, str):
        value = re.sub(r"(?i)Bearer\s+[^\s\"']+", "Bearer [redacted]", value)
        value = re.sub(r"\bsk-[A-Za-z0-9_-]{12,}", "[redacted]", value)
        return re.sub(
            r"(?i)([?&](?:token|access_token|api_key|key|password|secret)=)[^&#\s]+",
            r"\1[redacted]",
            value,
        )
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return str(value)


def error_details(exc: BaseException) -> dict[str, Any]:
    result: dict[str, Any] = {
        "exceptionType": type(exc).__name__,
        "message": str(exc),
        "traceback": "".join(traceback.format_exception(exc)),
    }
    if isinstance(exc, ValidationError):
        # The original payload is recorded separately; Pydantic otherwise
        # embeds arbitrary input and non-JSON exception objects in errors.
        result["validationErrors"] = exc.errors(
            include_input=False, include_context=False, include_url=False
        )
        result["schema"] = exc.title
    return redact(result)
