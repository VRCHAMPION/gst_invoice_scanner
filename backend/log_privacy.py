"""Fail-closed structured logging: never render arbitrary invoice content."""
import re
import uuid

_ALLOWED = {"event", "level", "timestamp", "request_id", "job_id", "error_type",
            "error_code", "attempt", "wait_seconds", "status_code", "version", "status"}
_GSTIN = re.compile(r"(?i)\b[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][A-Z0-9]{3}\b")
_SAFE = re.compile(r"^[a-zA-Z0-9_.:-]{1,80}$")


def mask_gstin(value):
    return _GSTIN.sub(lambda m: m[0][:6] + "*" * 6 + m[0][-3:], str(value))


def redact_event(logger, method_name, event_dict):
    result = {}
    for key, value in event_dict.items():
        if key not in _ALLOWED:
            continue
        if isinstance(value, (int, float)):
            result[key] = value
        elif isinstance(value, (str, uuid.UUID)):
            value = mask_gstin(value)
            if _SAFE.fullmatch(value):
                result[key] = value
    result.setdefault("event", "redacted_event")
    return result
