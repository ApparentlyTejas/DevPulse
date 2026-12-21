"""JSON serializer for arq jobs and results.

arq defaults to pickle, and unpickling bytes from Redis runs arbitrary code in the
worker. JSON can only ever produce plain data, so a reachable Redis can no longer
execute anything. Job arguments and return values must therefore be JSON-safe
(strings, numbers, booleans, lists, dicts).
"""

from __future__ import annotations

import json
from typing import Any


def job_serializer(data: dict[str, Any]) -> bytes:
    return json.dumps(data).encode()


def job_deserializer(raw: bytes) -> dict[str, Any]:
    """Decode a job. Anything that is not UTF-8 JSON (pickle included) raises ValueError."""
    decoded = json.loads(raw)  # JSONDecodeError and UnicodeDecodeError are ValueErrors
    if not isinstance(decoded, dict):
        raise ValueError("job payload must be a JSON object")
    return decoded
