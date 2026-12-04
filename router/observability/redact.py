"""Log redaction for request bodies (issue #225).

Lives in ``observability/`` — not in ``forwarding/domain`` — because the
event-log helpers need it and ``observability/`` must never import the
forwarding kernel (``tests/test_architecture.py``).
"""
from __future__ import annotations

import json


def redact_for_log(body) -> str:
    """Decode a request body for logging, dropping ``messages`` for privacy
    while keeping tools, mcp servers, and all other options (issue #225)."""
    try:
        text = body.decode("utf-8") if body else ""
    except (UnicodeDecodeError, AttributeError):
        return repr(body)[:2000]
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return text[:5000]
    if isinstance(data, dict):
        data.pop("messages", None)
        text = json.dumps(data, ensure_ascii=False)
    return text[:5000]
