"""Redis connection factory, dependency injection, and cache operations.

This module owns both the Redis connection lifecycle (``create_redis_client`` /
``get_redis`` / ``RedisDep`` / the module-level ``redis_client``) and the
high-level cache operations (``cache_get`` / ``cache_set`` / ``cache_delete``).
Cache writes reject models whose declared field types contain a PII-marked
model, or cannot be resolved; the schema decision is reused per concrete model
type.

Graceful degradation is the guiding principle: a ``None`` client (Redis unset
or unreachable) turns every operation into a silent no-op, and any error from
Redis itself is logged and swallowed rather than propagated into the request
path -- mirroring the "REDIS_URL absent -> feature disabled" convention that
``realtime/server.py`` already uses for Socket.IO.
"""

from __future__ import annotations

import logging
import sys
import time
from collections import deque
from collections.abc import AsyncGenerator
from dataclasses import is_dataclass
from functools import cache
from types import get_original_bases
from typing import (
    TYPE_CHECKING,
    Annotated,
    ForwardRef,
    Literal,
    NewType,
    TypeAliasType,
    TypeVar,
    get_args,
    get_origin,
    get_type_hints,
)
from uuid import UUID

import typing_extensions
from fastapi import Depends
from pydantic import BaseModel, JsonValue
from pydantic.dataclasses import is_pydantic_dataclass
from redis.asyncio import BlockingConnectionPool, Redis

from fastapi_template.cache.exceptions import CachePiiViolationError, CacheSerializationError
from fastapi_template.cache.keys import build_cache_key
from fastapi_template.cache.serialization import deserialize, serialize
from fastapi_template.core.config import Settings, settings
from fastapi_template.core.metrics import (
    cache_errors_total,
    cache_hits_total,
    cache_misses_total,
    cache_operation_duration_seconds,
)

if TYPE_CHECKING:
    from fastapi_template.core.tenants import TenantContext

logger = logging.getLogger(__name__)

# Module-level Redis client for application-wide access.
# Set by create_redis_client() as a side effect (mirrors realtime/server.py's
# own `global _sio, _sio_app` convention for init_sio()). For new code, prefer
# the RedisDep dependency; this global supports fire-and-forget usage without
# request context.
redis_client: Redis | None = None


def _log_cache_failure(operation: str, resource_type: str, identifier: str, exc: Exception) -> None:
    logger.warning("Cache %s failed for %s:%s - %s", operation, resource_type, identifier, exc)


async def create_redis_client(configuration: Settings | None = None) -> Redis | None:
    """Create a Redis client with a connection pool, or None if disabled.

    Follows the same enablement convention as ``realtime.server.init_sio``:
    an unset ``REDIS_URL`` means the feature is disabled (returns ``None``).
    A connection failure is logged and also yields ``None`` (graceful
    degradation) -- this function never raises into its caller.

    As a side effect, updates the module-level ``redis_client`` global so that
    ``get_redis()``/``RedisDep`` reflect the current connection state -- this
    is the single source of truth for the DI path, regardless of what the
    caller (e.g. main.py's lifespan) also stores on ``app.state``.

    Returns:
        A connected Redis client, or None if Redis is unset/unreachable.
    """
    global redis_client  # noqa: PLW0603 - mirrors realtime/server.py's init_sio() convention

    selected = configuration if configuration is not None else settings
    if not selected.redis_url:
        logger.warning("Redis caching disabled (REDIS_URL not set) - cache operations will be no-ops")
        redis_client = None
        return None

    client: Redis | None = None
    try:
        pool = BlockingConnectionPool.from_url(
            selected.redis_url,
            max_connections=selected.redis_pool_size,
            timeout=selected.redis_pool_timeout,
            socket_connect_timeout=selected.redis_socket_connect_timeout,
            socket_timeout=selected.redis_socket_timeout,
        )
        client = Redis.from_pool(pool)
        await client.ping()
    except Exception:
        logger.exception("Failed to connect to Redis - caching disabled")
        if client is not None:
            await client.aclose()
        redis_client = None
        return None

    # Redact credentials from URL before logging.
    safe_url = selected.redis_url.split("@")[-1]
    logger.info("Redis connection successful: %s", safe_url)
    redis_client = client
    return client


async def get_redis() -> AsyncGenerator[Redis | None]:
    """Dependency injection for the Redis client.

    Yields the module-level ``redis_client`` set during lifespan, or ``None``
    when Redis is unavailable (graceful degradation).
    """
    yield redis_client


RedisDep = Annotated[Redis | None, Depends(get_redis)]


_PII_REFUSAL = "a declared field type reaches a model marked pii=True"
_UNRESOLVED_REFUSAL = (
    "a declared field type could not be resolved, so it cannot be shown to be free of models marked pii=True"
)


# typing_extensions ships its own class, distinct from typing's on some Pythons.
_TYPE_ALIASES = (TypeAliasType, typing_extensions.TypeAliasType)


class _UnresolvedAnnotationError(Exception):
    """A declared type that cannot be inspected, so cannot be shown to be safe."""


def _model_annotations(model_class: type[BaseModel]) -> list[object]:
    # An incomplete model still holds ForwardRefs. Depth 0 stops Pydantic
    # resolving those names against this function's local variables.
    if not model_class.__pydantic_complete__ and not model_class.model_rebuild(
        raise_errors=False, _parent_namespace_depth=0
    ):
        raise _UnresolvedAnnotationError
    return [
        *(field.annotation for field in model_class.model_fields.values()),
        *(computed.return_type for computed in model_class.model_computed_fields.values()),
    ]


def _class_annotations(cls: type) -> list[object]:
    """Return the field types of a model, dataclass, TypedDict or NamedTuple.

    For all but models, the original bases are included too: an inherited
    hint keeps the bare type variable, and only a base such as ``Page[X]``
    names the argument. Pydantic models substitute it into their fields.
    """
    if issubclass(cls, BaseModel):
        return _model_annotations(cls)
    is_named_tuple = issubclass(cls, tuple) and hasattr(cls, "_fields")
    if not (is_named_tuple or is_dataclass(cls) or typing_extensions.is_typeddict(cls)):
        return []
    annotations: list[object] = list(get_type_hints(cls, include_extras=True).values())
    annotations.extend(get_original_bases(cls))
    if is_pydantic_dataclass(cls):
        computed_fields = cls.__pydantic_decorators__.computed_fields.values()
        annotations.extend(computed.info.return_type for computed in computed_fields)
    return annotations


def _form_annotations(annotation: object) -> list[object]:
    """Return the types named by a typing form such as ``list[X]`` or ``X | None``."""
    origin = get_origin(annotation)
    args = get_args(annotation)
    if origin is Literal:
        return []
    if origin is Annotated:
        return [args[0]]
    # The origin matters for subscripted generics such as a type alias ``M[int]``.
    return list(args) if origin is None else [origin, *args]


def _child_annotations(annotation: object) -> list[object]:
    """Return the types one declared type refers to."""
    if isinstance(annotation, str | ForwardRef):
        raise _UnresolvedAnnotationError
    children: list[object]
    if isinstance(annotation, type):
        children = _class_annotations(annotation)
    elif isinstance(annotation, TypeVar):
        # An unparametrized generic serializes through whichever of these is set.
        children = [annotation.__bound__, *annotation.__constraints__, annotation.__default__]
    elif isinstance(annotation, _TYPE_ALIASES):
        children = [annotation.__value__]
    elif isinstance(annotation, NewType):
        children = [annotation.__supertype__]
    else:
        children = _form_annotations(annotation)
    return children


def _resolve_alias_reference(reference: str | ForwardRef, module_name: str) -> object:
    """Evaluate a name or expression written as a string inside a type alias value.

    Recursive aliases such as ``pydantic.JsonValue`` can only refer to
    themselves this way. Only the alias's own module namespace is used.
    """

    def holder() -> None: ...

    text = reference.__forward_arg__ if isinstance(reference, ForwardRef) else reference
    holder.__annotations__ = {"return": text}
    try:
        namespace = vars(sys.modules[module_name])
        return get_type_hints(holder, globalns=namespace, include_extras=True)["return"]
    except Exception as exc:  # evaluating an expression can raise anything
        raise _UnresolvedAnnotationError from exc


def _reference_module(annotation: object, inherited: str | None) -> str | None:
    """Return the module that string references under ``annotation`` belong to."""
    if isinstance(annotation, _TYPE_ALIASES):
        return annotation.__module__
    if isinstance(annotation, (type, TypeVar, NewType)):
        return None
    return inherited


def _is_marked(annotation: object) -> bool:
    return isinstance(annotation, type) and issubclass(annotation, BaseModel) and getattr(annotation, "pii", False)


@cache
def _pii_refusal_reason(model_class: type[BaseModel]) -> str | None:
    """Return why a model's declared field types make it uncacheable, if they do.

    This walks schema annotations rather than field values, so empty or
    inactive fields still count. It follows field and computed field types of
    models and pydantic dataclasses, field types of dataclasses, TypedDicts and
    NamedTuples (including generic arguments inherited from their bases),
    containers and unions, type aliases, ``NewType`` and type variable bounds,
    constraints and defaults. Strings inside a type alias value are resolved
    against the alias's module; elsewhere, including a string type variable
    bound or constraint, they are unresolved. An annotation that cannot be
    resolved is a refusal, never a pass. Each root result is cached only after its complete
    walk, which keeps recursive schemas from publishing provisional results
    for other model types.
    """
    # Each entry carries the module for string references, set inside alias values.
    pending: deque[tuple[object, str | None]] = deque([(model_class, None)])
    visited: set[object] = set()

    while pending:
        annotation, module_name = pending.popleft()
        if module_name is not None and isinstance(annotation, str | ForwardRef):
            try:
                annotation = _resolve_alias_reference(annotation, module_name)
            except _UnresolvedAnnotationError:
                return _UNRESOLVED_REFUSAL
        # Classes, type variables and type aliases can recur; expand each once.
        if isinstance(annotation, (type, TypeVar, *_TYPE_ALIASES)):
            if annotation in visited:
                continue
            visited.add(annotation)
            if _is_marked(annotation):
                return _PII_REFUSAL
        try:
            children = _child_annotations(annotation)
        except (_UnresolvedAnnotationError, NameError, AttributeError):
            return _UNRESOLVED_REFUSAL
        child_module = _reference_module(annotation, module_name)
        pending.extend((child, child_module) for child in children)

    return None


async def cache_get[T: "BaseModel"](  # noqa: PLR0913 - explicit tenant threading (tenant + organization_id) per R1
    redis: Redis | None,
    resource_type: str,
    identifier: str,
    model_class: type[T] | None = None,
    *,
    tenant: TenantContext | None = None,
    organization_id: UUID | str | None = None,
) -> T | JsonValue | None:
    """Get a value from cache with graceful degradation.

    Returns ``None`` on cache miss, deserialization failure, Redis error, or a
    ``None`` client. Tenant scoping is threaded explicitly via ``tenant`` /
    ``organization_id``. A genuine miss counts toward ``cache_misses_total``;
    Redis and deserialization failures count toward ``cache_errors_total``
    instead, so the hit rate is not skewed by a degraded backend.

    Args:
        redis: Redis client (``None`` if disabled).
        resource_type: Entity type (user, organization, ...).
        identifier: Resource identifier.
        model_class: Optional Pydantic model class for typed deserialization.
        tenant: Tenant context for key scoping.
        organization_id: Explicit organization id for key scoping.

    Returns:
        The cached value (model or JSON-compatible value) or ``None``.
    """
    if not redis:
        return None

    key = build_cache_key(resource_type, identifier, tenant=tenant, organization_id=organization_id)

    start = time.perf_counter()
    try:
        data = await redis.get(key)
    except Exception as exc:
        cache_operation_duration_seconds.labels(operation="get").observe(time.perf_counter() - start)
        _log_cache_failure("get", resource_type, identifier, exc)
        cache_errors_total.labels(resource_type=resource_type, operation="get").inc()
        return None
    cache_operation_duration_seconds.labels(operation="get").observe(time.perf_counter() - start)

    if not data:
        cache_misses_total.labels(resource_type=resource_type).inc()
        return None

    try:
        result = deserialize(data, model_class)
    except CacheSerializationError as exc:
        _log_cache_failure("deserialize", resource_type, identifier, exc)
        cache_errors_total.labels(resource_type=resource_type, operation="get").inc()
        return None
    else:
        cache_hits_total.labels(resource_type=resource_type).inc()
        return result


async def cache_set(  # noqa: PLR0913 - explicit tenant threading (tenant + organization_id) per R1
    redis: Redis | None,
    resource_type: str,
    identifier: str,
    value: BaseModel,
    ttl: int | None = None,
    *,
    tenant: TenantContext | None = None,
    organization_id: UUID | str | None = None,
) -> bool:
    """Set a value in cache with a TTL.

    Args:
        redis: Redis client (``None`` if disabled).
        resource_type: Entity type (user, organization, ...).
        identifier: Resource identifier.
        value: Value to cache (Pydantic model).
        ttl: Time-to-live in seconds (``None`` uses ``redis_default_ttl``).
        tenant: Tenant context for key scoping.
        organization_id: Explicit organization id for key scoping.

    Returns:
        ``True`` on success, ``False`` on a ``None`` client or any Redis /
        serialization failure (graceful degradation).

    Raises:
        CachePiiViolationError: ``value``'s class declares
            ``pii: ClassVar[bool] = True``, a declared field type reaches a
            model with that marker, or a declared field type cannot be
            resolved (ARCHITECTURE.md Invariant 10). The schema decision is
            cached per model type. Checked before the ``None``-
            client short-circuit and outside the error-swallowing block, so it
            fires even with Redis disabled and is never counted in
            ``cache_errors_total``.
    """
    if getattr(value, "pii", False):
        msg = (
            f"Refusing to cache {type(value).__name__!r} (resource_type={resource_type!r}): "
            "model is marked pii=True. Caching is not a data-classification boundary "
            "(ARCHITECTURE.md Invariant 10) -- cache a redacted projection instead."
        )
        raise CachePiiViolationError(msg)

    if reason := _pii_refusal_reason(type(value)):
        msg = (
            f"Refusing to cache {type(value).__name__!r} (resource_type={resource_type!r}): "
            f"{reason}. Caching is not a data-classification boundary "
            "(ARCHITECTURE.md Invariant 10) -- cache a redacted projection instead."
        )
        raise CachePiiViolationError(msg)

    if not redis:
        return False

    key = build_cache_key(resource_type, identifier, tenant=tenant, organization_id=organization_id)
    ttl = ttl or settings.redis_default_ttl

    start = time.perf_counter()
    try:
        data = serialize(value)
        await redis.set(key, data, ex=ttl)
    except Exception as exc:
        cache_operation_duration_seconds.labels(operation="set").observe(time.perf_counter() - start)
        _log_cache_failure("set", resource_type, identifier, exc)
        cache_errors_total.labels(resource_type=resource_type, operation="set").inc()
        return False
    else:
        cache_operation_duration_seconds.labels(operation="set").observe(time.perf_counter() - start)
        return True


async def cache_delete(
    redis: Redis | None,
    resource_type: str,
    identifier: str,
    *,
    tenant: TenantContext | None = None,
    organization_id: UUID | str | None = None,
) -> bool:
    """Delete a value from cache (used for invalidation on writes).

    Args:
        redis: Redis client (``None`` if disabled).
        resource_type: Entity type (user, organization, ...).
        identifier: Resource identifier.
        tenant: Tenant context for key scoping.
        organization_id: Explicit organization id for key scoping.

    Returns:
        ``True`` on success, ``False`` otherwise (never raises).
    """
    if not redis:
        return False

    key = build_cache_key(resource_type, identifier, tenant=tenant, organization_id=organization_id)

    start = time.perf_counter()
    try:
        await redis.delete(key)
    except Exception as exc:
        cache_operation_duration_seconds.labels(operation="delete").observe(time.perf_counter() - start)
        _log_cache_failure("delete", resource_type, identifier, exc)
        cache_errors_total.labels(resource_type=resource_type, operation="delete").inc()
        return False
    else:
        cache_operation_duration_seconds.labels(operation="delete").observe(time.perf_counter() - start)
        return True
