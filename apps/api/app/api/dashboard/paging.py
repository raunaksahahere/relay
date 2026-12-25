"""Opaque keyset cursors: (sort value, row id)."""

import base64
import json
from typing import Any
from uuid import UUID

from app.core.errors import bad_request


def encode_cursor(value: Any, row_id: UUID) -> str:
    raw = json.dumps([value, str(row_id)]).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[Any, UUID]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        value, row_id = json.loads(base64.urlsafe_b64decode(padded))
        return value, UUID(row_id)
    except (ValueError, TypeError, AttributeError):
        raise bad_request("Invalid cursor", param="cursor") from None
