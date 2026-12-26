"""arq jobs travel as JSON; anything else (pickle) is refused."""

from __future__ import annotations

import pickle
from typing import Any

import pytest

from app.workers.serialization import job_deserializer, job_serializer


def test_round_trip() -> None:
    data: dict[str, Any] = {"t": 1, "f": "index_incident_job", "a": ["abc"], "k": {}, "et": 1700}
    raw = job_serializer(data)
    assert isinstance(raw, bytes)
    assert job_deserializer(raw) == data


def test_serializer_rejects_values_json_cannot_hold() -> None:
    with pytest.raises(TypeError):
        job_serializer({"a": [object()]})


def test_deserializer_rejects_pickle() -> None:
    with pytest.raises(ValueError):
        job_deserializer(pickle.dumps({"f": "index_incident_job"}))


def test_round_trip_with_request_id_argument() -> None:
    data: dict[str, Any] = {
        "t": 1,
        "f": "index_incident_job",
        "a": ["abc", "0123456789abcdef"],
        "k": {},
        "et": 1700,
    }
    assert job_deserializer(job_serializer(data)) == data
