"""Validate generated worker event models, then publish them through Redis."""

from __future__ import annotations

import argparse
import asyncio
import importlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Protocol, cast
from uuid import UUID

from pydantic import BaseModel, ValidationError

from fastapi_template.realtime.contracts import (
    TaskCompletedEvent as ApiTaskCompletedEvent,
)
from fastapi_template.realtime.contracts import (
    TaskFailedEvent as ApiTaskFailedEvent,
)
from fastapi_template.realtime.contracts import (
    TaskProgressEvent as ApiTaskProgressEvent,
)
from fastapi_template.realtime.contracts import (
    TaskStatusEvent as ApiTaskStatusEvent,
)

API_EVENT_MODELS: dict[str, type[BaseModel]] = {
    "task_status_changed": ApiTaskStatusEvent,
    "task_progress": ApiTaskProgressEvent,
    "task_completed": ApiTaskCompletedEvent,
    "task_failed": ApiTaskFailedEvent,
}
# Everything else constrains or shapes a payload, so it takes part in the comparison.
METADATA_KEYS = frozenset({"title", "description", "examples"})
CATALOG_SCHEMA = "RealtimeEventCatalogResponse"
REFERENCE_PREFIXES = ("#/components/schemas/", "#/$defs/")
UNORDERED_KEYS = frozenset({"anyOf", "oneOf", "enum", "required"})


class WorkerEmitter(Protocol):
    """Emitter functions loaded from the generated worker project."""

    async def init_emitter(self, redis_url: str) -> None: ...

    async def emit_task_event(self, tenant_id: UUID, event: str, data: BaseModel) -> None: ...

    async def close_emitter(self) -> None: ...


def _mapping(value: object, *, where: str) -> dict[str, object]:
    assert isinstance(value, dict), f"Expected an object at {where}"
    assert not any(not isinstance(key, str) for key in value), f"Expected string keys at {where}"
    return {key: item for key, item in value.items() if isinstance(key, str)}


def _normalize_schema(value: object, schemas: Mapping[str, object]) -> object:
    if isinstance(value, list):
        return [_normalize_schema(item, schemas) for item in value]
    if not isinstance(value, dict):
        return value
    reference = value.get("$ref")
    if isinstance(reference, str):
        assert reference.startswith(REFERENCE_PREFIXES), f"Unsupported schema reference: {reference}"
        name = reference.rsplit("/", maxsplit=1)[-1]
        assert name in schemas, f"Schema reference is missing: {reference}"
        siblings = {key: item for key, item in value.items() if key != "$ref"}
        return _normalize_schema({**_mapping(schemas[name], where=reference), **siblings}, schemas)

    normalized: dict[str, object] = {}
    for key, item in value.items():
        # FastAPI's exported OpenAPI omits null defaults; Pydantic keeps them.
        if key in METADATA_KEYS or key == "$defs" or (key == "default" and item is None):
            continue
        if key == "properties":
            # Keys here are field names, so a field called "title" must survive.
            fields = _mapping(item, where="properties")
            normalized[key] = {name: _normalize_schema(field, schemas) for name, field in fields.items()}
        elif key in {"default", "const"}:
            normalized[key] = item
        elif key in UNORDERED_KEYS and isinstance(item, list):
            normalized[key] = sorted(
                (_normalize_schema(child, schemas) for child in item),
                key=lambda child: json.dumps(child, sort_keys=True),
            )
        else:
            normalized[key] = _normalize_schema(item, schemas)
    return normalized


def _assert_catalog_matches_worker(openapi_path: Path, worker_module: object, worker_package: str) -> None:
    openapi_value: object = json.loads(openapi_path.read_text(encoding="utf-8"))
    openapi = _mapping(openapi_value, where="OpenAPI")
    components = _mapping(openapi.get("components", {}), where="OpenAPI.components")
    schemas = _mapping(components.get("schemas", {}), where="OpenAPI.components.schemas")
    catalog = _mapping(schemas.get(CATALOG_SCHEMA), where=f"OpenAPI.{CATALOG_SCHEMA}")
    references = _mapping(catalog.get("properties"), where=f"OpenAPI.{CATALOG_SCHEMA}.properties")
    assert set(references) == set(API_EVENT_MODELS), (
        f"Event catalog names drifted from the contract: {sorted(references)}"
    )
    for event_name, reference_value in references.items():
        reference = _mapping(reference_value, where=f"catalog.{event_name}").get("$ref")
        assert isinstance(reference, str), f"Catalog field {event_name} does not reference a model"
        model_name = reference.rsplit("/", maxsplit=1)[-1]
        worker_model = cast(type[BaseModel] | None, getattr(worker_module, model_name, None))
        assert worker_model is not None, f"{worker_package} has no {model_name} for {event_name}"
        api_shape = _normalize_schema(reference_value, schemas)
        worker_schema = worker_model.model_json_schema()
        worker_definitions = _mapping(worker_schema.get("$defs", {}), where=f"{worker_package}.$defs")
        worker_shape = _normalize_schema(worker_schema, worker_definitions)
        assert api_shape == worker_shape, (
            f"Worker schema drift for {event_name}: API={api_shape!r}, worker={worker_shape!r}"
        )


def _event_values(event_name: str, task_id: UUID, tenant_id: UUID) -> dict[str, object]:
    common: dict[str, object] = {"type": event_name, "task_id": str(task_id)}
    if event_name == "task_status_changed":
        return {
            **common,
            "task_name": "stack-contract-task",
            "status": "completed",
            "total_steps": 1,
            "completed_steps": 1,
            "status_message": "stack contract test",
            "error_detail": None,
            "tenant_id": str(tenant_id),
        }
    if event_name == "task_progress":
        return {
            **common,
            "completed_steps": 1,
            "total_steps": 1,
            "status_message": "stack contract test",
        }
    if event_name == "task_completed":
        return {
            **common,
            "task_name": "stack-contract-task",
            "result_url": "https://example.invalid/results/stack-contract",
            "tenant_id": str(tenant_id),
        }
    if event_name == "task_failed":
        return {
            **common,
            "task_name": "stack-contract-task",
            "error_detail": "stack contract test failure payload",
            "tenant_id": str(tenant_id),
        }
    raise KeyError(event_name)


def _validate_payloads(
    worker_module: object,
    worker_package: str,
    tenants: tuple[tuple[UUID, UUID], ...],
) -> list[tuple[UUID, str, BaseModel]]:
    emissions: list[tuple[UUID, str, BaseModel]] = []
    for tenant_id, task_id in tenants:
        for event_name, api_model in API_EVENT_MODELS.items():
            worker_model_type = cast(type[BaseModel], getattr(worker_module, api_model.__name__))
            worker_model = worker_model_type.model_validate(_event_values(event_name, task_id, tenant_id))
            payload = worker_model.model_dump(mode="json")
            api_model.model_validate(payload)
            for invalid_payload in (
                {key: value for key, value in payload.items() if key != "type"},
                {**payload, "type": "incorrect_event_name"},
            ):
                rejected = False
                try:
                    api_model.model_validate(invalid_payload)
                except ValidationError:
                    rejected = True
                assert rejected, f"API accepted an invalid {event_name} discriminator"
            emissions.append((tenant_id, event_name, worker_model))
    assert len(emissions) == len(tenants) * len(API_EVENT_MODELS), (
        f"{worker_package} did not construct every realtime event"
    )
    return emissions


async def _publish_events(worker_package: str, redis_url: str, emissions: list[tuple[UUID, str, BaseModel]]) -> None:
    emitter = importlib.import_module(f"{worker_package}.realtime.emitter")
    worker_emitter = cast(WorkerEmitter, emitter)
    await worker_emitter.init_emitter(redis_url)
    try:
        for tenant_id, event_name, model in emissions:
            await worker_emitter.emit_task_event(tenant_id, event_name, model)
    finally:
        await worker_emitter.close_emitter()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker-package", default="worker_template")
    parser.add_argument("--openapi-path", type=Path, required=True)
    parser.add_argument("--redis-url", required=True)
    parser.add_argument("--org-a", type=UUID, required=True)
    parser.add_argument("--org-b", type=UUID, required=True)
    parser.add_argument("--task-a", type=UUID, required=True)
    parser.add_argument("--task-b", type=UUID, required=True)
    args = parser.parse_args()

    worker_module = importlib.import_module(f"{args.worker_package}.realtime.contracts")
    _assert_catalog_matches_worker(args.openapi_path, worker_module, args.worker_package)
    emissions = _validate_payloads(
        worker_module,
        args.worker_package,
        ((args.org_a, args.task_a), (args.org_b, args.task_b)),
    )
    asyncio.run(_publish_events(args.worker_package, args.redis_url, emissions))
    print(f"STACK_EVENTS_PUBLISHED={len(emissions)}")


if __name__ == "__main__":
    main()
