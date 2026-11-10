"""Parity tests: the Pydantic models generated from packages/events must accept and reject
exactly the same fixtures as the TypeScript side (packages/events/test/events.test.ts)."""

import json
import typing
from pathlib import Path
from typing import Any

import pytest
from pydantic import TypeAdapter, ValidationError

from atalaya_agent.events.schema import AtalayaEvent

EVENTS_PKG = Path(__file__).resolve().parents[3] / "packages" / "events"
SCHEMA = json.loads((EVENTS_PKG / "schema" / "atalaya-event.v1.json").read_text("utf-8"))
VALID: list[dict[str, Any]] = json.loads(
    (EVENTS_PKG / "fixtures" / "valid-events.json").read_text("utf-8")
)
INVALID: list[dict[str, Any]] = json.loads(
    (EVENTS_PKG / "fixtures" / "invalid-events.json").read_text("utf-8")
)
ADAPTER: TypeAdapter[AtalayaEvent] = TypeAdapter(AtalayaEvent)


def _schema_types() -> set[str]:
    return {
        d["properties"]["type"]["const"]
        for d in SCHEMA["$defs"].values()
        if "properties" in d and "const" in d["properties"].get("type", {})
    }


def _model_types() -> set[str]:
    union = typing.get_args(AtalayaEvent.model_fields["root"].annotation)
    types: set[str] = set()
    for model in union:
        (literal,) = typing.get_args(model.model_fields["type"].annotation)
        types.add(literal)
    return types


def test_schema_and_models_define_the_same_types() -> None:
    assert len(_schema_types()) == 23
    assert _model_types() == _schema_types()


def test_valid_fixtures_cover_every_type() -> None:
    assert {e["type"] for e in VALID} == _schema_types()


@pytest.mark.parametrize("event", VALID, ids=[e["type"] for e in VALID])
def test_accepts_valid_event(event: dict[str, Any]) -> None:
    parsed = ADAPTER.validate_json(json.dumps(event))
    assert parsed.root.type == event["type"]
    # Round trip: what Python emits must be accepted again (it is what the SPA will receive).
    again = ADAPTER.validate_json(parsed.model_dump_json(exclude_none=True, by_alias=True))
    assert again == parsed


@pytest.mark.parametrize("case", INVALID, ids=[c["why"] for c in INVALID])
def test_rejects_invalid_event(case: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        ADAPTER.validate_json(json.dumps(case["event"]))
