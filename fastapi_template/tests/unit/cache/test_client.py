"""Unit tests for cache client (connection factory + operations)."""

from __future__ import annotations

import operator
import typing
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, ClassVar, Literal, NamedTuple, NewType, TypedDict, TypeVar
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
import typing_extensions
from pydantic import BaseModel, JsonValue, computed_field
from pydantic.dataclasses import dataclass as pydantic_dataclass
from redis.asyncio import BlockingConnectionPool, Redis
from redis.asyncio.connection import ConnectionPoolInterface

from fastapi_template.cache import client as cache_client
from fastapi_template.cache.client import (
    cache_delete,
    cache_get,
    cache_set,
    create_redis_client,
    get_redis,
)
from fastapi_template.cache.exceptions import CachePiiViolationError
from fastapi_template.core.auth import CurrentUser
from fastapi_template.core.metrics import (
    cache_errors_total,
    cache_hits_total,
    cache_misses_total,
)
from fastapi_template.models.organization import OrganizationRead
from fastapi_template.models.shared import UserInfo
from fastapi_template.models.user import User, UserRead

ORG_ID = UUID("11111111-1111-1111-1111-111111111111")


class _Sample(BaseModel):
    id: int
    name: str


class _PiiSample(BaseModel):
    pii: ClassVar[bool] = True

    id: int
    ssn: str


class _ListWrapper(BaseModel):
    users: list[UserRead]


class _DictWrapper(BaseModel):
    users: dict[str, UserRead]


class _PiiKeyWrapper(BaseModel):
    users: dict[UserRead, str]


class _OptionalWrapper(BaseModel):
    user: CurrentUser | None = None


class _TypingUnionWrapper(BaseModel):
    user: _Sample | _PiiSample


# Exercise the resolved annotation shape produced by typing.Union without
# triggering Ruff's UP007 rule on a source-level annotation. Python 3.14 merged
# typing.Union with types.UnionType, so subscribe it through operator.getitem.
_ANNOTATION_ATTRIBUTE = "annotation"
setattr(
    _TypingUnionWrapper.model_fields["user"],
    _ANNOTATION_ATTRIBUTE,
    operator.getitem(typing.Union, (_Sample, _PiiSample)),
)


class _PipeUnionWrapper(BaseModel):
    user: _Sample | _PiiSample


class _NestedPiiLeaf(BaseModel):
    record: _PiiSample


class _NestedPiiWrapper(BaseModel):
    inner: _NestedPiiLeaf


class _SelfRecursiveWrapper(BaseModel):
    child: _SelfRecursiveWrapper | None = None


class _RecursiveA(BaseModel):
    other: _RecursiveB | None = None
    users: list[UserRead]


class _RecursiveB(BaseModel):
    other: _RecursiveA | None = None


_RecursiveA.model_rebuild()
_RecursiveB.model_rebuild()


class _SafeProjection(BaseModel):
    payload: Annotated[_Sample, list[_PiiSample]]


# Declared before its target and never rebuilt by hand: the guard has to do it.
class _ForwardInner(BaseModel):
    record: _ForwardLater | None = None


class _ForwardLater(BaseModel):
    pii: ClassVar[bool] = True

    ssn: str


class _ForwardOuter(BaseModel):
    inner: _ForwardInner


class _LiteralProjection(BaseModel):
    status: Literal["active", "disabled"]


type _UserList = list[UserRead]
type _MaybeUser = CurrentUser | None
type _Mapping[T] = dict[T, UserRead]
type _RecursiveTree = list[_RecursiveTree] | _PiiSample
type _SafeTree = list[_SafeTree] | int


# The typing_extensions class is distinct from the one the ``type`` statement builds,
# and a dependency may still hand us one.
_ExtensionsAliasType = typing_extensions.TypeAliasType
_ExtensionsUserList = _ExtensionsAliasType("_ExtensionsUserList", list[UserRead])


class _ExtensionsAliasWrapper(BaseModel):
    users: _ExtensionsUserList


# Aliases that name themselves by string, the shape of pydantic.JsonValue.
type _PiiStringTree = list["_PiiStringTree"] | dict[str, "_PiiSample"]
type _SafeStringTree = list["_SafeStringTree"] | int
_PiiStringExpression = _ExtensionsAliasType("_PiiStringExpression", "list[_PiiStringExpression] | _PiiSample")


class _PiiStringTreeWrapper(BaseModel):
    tree: _PiiStringTree


class _PiiStringExpressionWrapper(BaseModel):
    tree: _PiiStringExpression


class _SafeStringTreeWrapper(BaseModel):
    tree: _SafeStringTree


class _JsonDictWrapper(BaseModel):
    data: dict[str, JsonValue]


class _JsonWrapper(BaseModel):
    x: JsonValue


class _ListAliasWrapper(BaseModel):
    users: _UserList


class _OptionalAliasWrapper(BaseModel):
    user: _MaybeUser = None


class _GenericAliasWrapper(BaseModel):
    users: _Mapping[str]


class _RecursiveAliasWrapper(BaseModel):
    tree: _RecursiveTree


class _SafeAliasWrapper(BaseModel):
    tree: _SafeTree


class _ComputedPiiWrapper(BaseModel):
    # computed_field wraps a plain method in a property itself; stacking
    # @property under it is something mypy cannot type.
    @computed_field
    def owner(self) -> _PiiSample:
        return _PiiSample(id=1, ssn="nested-secret")


class _BoundGeneric[T: _PiiSample](BaseModel):
    item: T


class _ConstrainedGeneric[T: (_Sample, _PiiSample)](BaseModel):
    item: T


class _DefaultGeneric[T = _PiiSample](BaseModel):
    item: T


class _ForwardBoundGeneric[T: "_Sample"](BaseModel):
    item: T


class _UnboundGeneric[T](BaseModel):
    item: T


@dataclass
class _PiiDataclass:
    records: list[_PiiSample]


class _PiiTypedDict(TypedDict):
    records: list[_PiiSample]


class _PiiNamedTuple(NamedTuple):
    records: list[_PiiSample]


@dataclass
class _GenericDataclass[T]:
    items: list[T]
    audit: list[_PiiSample]


@pydantic_dataclass
class _ComputedPiiDataclass:
    @computed_field
    def owner(self) -> _PiiSample:
        return _PiiSample(id=1, ssn="nested-secret")


@dataclass
class _Page[T]:
    items: list[T]


class _PiiPage(_Page[_PiiSample]):
    pass


class _DeepPiiPage(_PiiPage):
    pass


class _SafePage(_Page[_Sample]):
    pass


@pydantic_dataclass
class _PydanticPage[T]:
    items: list[T]


class _PiiPydanticPage(_PydanticPage[_PiiSample]):
    pass


# This module stringifies annotations, so pydantic resolves an inherited
# TypedDict's type variable by name: it has to be a module global.
ItemT = TypeVar("ItemT")


class _TypedPage[ItemT](TypedDict):
    items: list[ItemT]


class _PiiTypedPage(_TypedPage[_PiiSample]):
    pass


class _TuplePage[T](NamedTuple):
    items: list[T]


class _PiiTuplePage(_TuplePage[_PiiSample]):
    pass


class _MiddlePage[U](_Page[U]):
    pass


class _ForwardedPiiPage(_MiddlePage[_PiiSample]):
    pass


class _InheritedDataclassWrapper(BaseModel):
    payload: _PiiPage


class _DeepInheritedWrapper(BaseModel):
    payload: _DeepPiiPage


class _InheritedPydanticDataclassWrapper(BaseModel):
    payload: _PiiPydanticPage


class _InheritedTypedDictWrapper(BaseModel):
    payload: _PiiTypedPage


class _InheritedNamedTupleWrapper(BaseModel):
    payload: _PiiTuplePage


class _ForwardedArgumentWrapper(BaseModel):
    payload: _ForwardedPiiPage


class _InheritedSafeWrapper(BaseModel):
    payload: _SafePage


_PiiNewType = NewType("_PiiNewType", _PiiSample)


class _DataclassWrapper(BaseModel):
    payload: _PiiDataclass


class _TypedDictWrapper(BaseModel):
    payload: _PiiTypedDict


class _NamedTupleWrapper(BaseModel):
    payload: _PiiNamedTuple


class _GenericDataclassWrapper(BaseModel):
    payload: _GenericDataclass[int]


class _ComputedDataclassWrapper(BaseModel):
    payload: _ComputedPiiDataclass


class _NewTypeWrapper(BaseModel):
    payload: list[_PiiNewType]


@dataclass
class _SafeNode:
    children: list[_SafeNode]


class _SafePoint(NamedTuple):
    x: int


class _SafeOptions(TypedDict):
    label: str


class _SafeStructuredProjection(BaseModel):
    node: _SafeNode
    point: _SafePoint
    options: _SafeOptions


def _hits(resource_type: str) -> float:
    value: float = cache_hits_total.labels(resource_type=resource_type)._value.get()
    return value


def _misses(resource_type: str) -> float:
    value: float = cache_misses_total.labels(resource_type=resource_type)._value.get()
    return value


def _errors(resource_type: str, operation: str) -> float:
    value: float = cache_errors_total.labels(resource_type=resource_type, operation=operation)._value.get()
    return value


# --------------------------------------------------------------------------- #
# create_redis_client
# --------------------------------------------------------------------------- #
class TestCreateRedisClient:
    async def test_returns_none_when_url_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("fastapi_template.cache.client.settings.redis_url", None)
        from_url = MagicMock()
        monkeypatch.setattr(BlockingConnectionPool, "from_url", from_url)

        result = await create_redis_client()

        assert result is None
        from_url.assert_not_called()
        assert cache_client.redis_client is None

    async def test_returns_client_when_ping_succeeds(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("fastapi_template.cache.client.settings.redis_url", "redis://user:pw@localhost:6379/0")
        pool = object()
        monkeypatch.setattr(BlockingConnectionPool, "from_url", MagicMock(return_value=pool))
        fake_client = AsyncMock()
        from_pool = MagicMock(return_value=fake_client)
        monkeypatch.setattr("fastapi_template.cache.client.Redis.from_pool", from_pool)

        result = await create_redis_client()

        assert result is fake_client
        from_pool.assert_called_once_with(pool)
        fake_client.ping.assert_awaited_once()
        # Regression guard: get_redis()/RedisDep reads this module-level global, which
        # main.py's lifespan never assigns directly -- create_redis_client() must be the
        # single source of truth that keeps it in sync with the connection it just made.
        assert cache_client.redis_client is fake_client

    async def test_returns_none_when_ping_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("fastapi_template.cache.client.settings.redis_url", "redis://localhost:6379/0")
        pool = object()
        monkeypatch.setattr(BlockingConnectionPool, "from_url", MagicMock(return_value=pool))
        fake_client = AsyncMock()
        fake_client.ping.side_effect = ConnectionError("boom")
        from_pool = MagicMock(return_value=fake_client)
        monkeypatch.setattr("fastapi_template.cache.client.Redis.from_pool", from_pool)

        result = await create_redis_client()

        assert result is None
        from_pool.assert_called_once_with(pool)
        fake_client.aclose.assert_awaited_once()
        assert cache_client.redis_client is None

    async def test_wires_pool_timeout_into_blocking_pool(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """redis_pool_timeout must actually reach the connection pool (regression guard)."""
        monkeypatch.setattr("fastapi_template.cache.client.settings.redis_url", "redis://localhost:6379/0")
        monkeypatch.setattr("fastapi_template.cache.client.settings.redis_pool_timeout", 42)
        pool = object()
        from_url = MagicMock(return_value=pool)
        monkeypatch.setattr(BlockingConnectionPool, "from_url", from_url)
        from_pool = MagicMock(return_value=AsyncMock())
        monkeypatch.setattr("fastapi_template.cache.client.Redis.from_pool", from_pool)

        await create_redis_client()

        assert from_url.call_args.kwargs["timeout"] == 42
        from_pool.assert_called_once_with(pool)

    @pytest.mark.parametrize(
        ("redis_url", "expected_decode_responses"),
        [
            ("redis://localhost:6379/0", False),
            ("redis://localhost:6379/0?decode_responses=True", True),
        ],
    )
    async def test_uses_pool_encoder_configuration(
        self,
        redis_url: str,
        expected_decode_responses: bool,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr("fastapi_template.cache.client.settings.redis_url", redis_url)
        monkeypatch.setattr(Redis, "ping", AsyncMock(return_value=True))

        client = await create_redis_client()

        assert client is not None
        try:
            connection_pool: ConnectionPoolInterface = client.connection_pool
            decode: Callable[[bytes], str | bytes] = connection_pool.get_encoder().decode
            decoded = decode(b"payload")
            assert isinstance(decoded, str) is expected_decode_responses
        finally:
            await client.aclose()


# --------------------------------------------------------------------------- #
# cache_get
# --------------------------------------------------------------------------- #
class TestCacheGet:
    async def test_none_client_returns_none(self) -> None:
        assert await cache_get(None, "user", "1") is None

    async def test_hit_returns_value_and_counts_hit(self, redis_mock: AsyncMock) -> None:
        redis_mock.get.return_value = '{"id": 1, "name": "alice"}'
        before = _hits("user")

        result = await cache_get(redis_mock, "user", "1", _Sample, organization_id=ORG_ID)

        assert result == _Sample(id=1, name="alice")
        assert _hits("user") == before + 1

    async def test_miss_returns_none_and_counts_miss(self, redis_mock: AsyncMock) -> None:
        redis_mock.get.return_value = None
        before = _misses("user")

        result = await cache_get(redis_mock, "user", "1", _Sample)

        assert result is None
        assert _misses("user") == before + 1

    async def test_redis_error_returns_none_counts_error_not_miss(self, redis_mock: AsyncMock) -> None:
        redis_mock.get.side_effect = ConnectionError("down")
        before_errors = _errors("user", "get")
        before_misses = _misses("user")

        result = await cache_get(redis_mock, "user", "1", _Sample)

        assert result is None
        assert _errors("user", "get") == before_errors + 1
        assert _misses("user") == before_misses

    async def test_serialization_error_counts_error_not_miss(self, redis_mock: AsyncMock) -> None:
        redis_mock.get.return_value = "{not-json"
        before_errors = _errors("user", "get")
        before_misses = _misses("user")

        result = await cache_get(redis_mock, "user", "1", _Sample)

        assert result is None
        assert _errors("user", "get") == before_errors + 1
        assert _misses("user") == before_misses


# --------------------------------------------------------------------------- #
# cache_set
# --------------------------------------------------------------------------- #
class TestCacheSet:
    async def test_none_client_returns_false(self) -> None:
        assert await cache_set(None, "user", "1", _Sample(id=1, name="a")) is False

    async def test_uses_default_ttl_when_none(self, redis_mock: AsyncMock, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("fastapi_template.cache.client.settings.redis_default_ttl", 3600)

        result = await cache_set(redis_mock, "user", "1", _Sample(id=1, name="a"))

        assert result is True
        _key, _data = redis_mock.set.call_args.args
        ttl = redis_mock.set.call_args.kwargs["ex"]
        assert ttl == 3600

    async def test_explicit_ttl_overrides_default(self, redis_mock: AsyncMock) -> None:
        result = await cache_set(redis_mock, "user", "1", _Sample(id=1, name="a"), ttl=99)

        assert result is True
        _key, _data = redis_mock.set.call_args.args
        ttl = redis_mock.set.call_args.kwargs["ex"]
        assert ttl == 99

    async def test_set_error_returns_false(self, redis_mock: AsyncMock) -> None:
        redis_mock.set.side_effect = ConnectionError("down")

        result = await cache_set(redis_mock, "user", "1", _Sample(id=1, name="a"))

        assert result is False

    async def test_set_error_counts_error(self, redis_mock: AsyncMock) -> None:
        redis_mock.set.side_effect = ConnectionError("down")
        before = _errors("user", "set")

        await cache_set(redis_mock, "user", "1", _Sample(id=1, name="a"))

        assert _errors("user", "set") == before + 1


# --------------------------------------------------------------------------- #
# cache_set -- PII enforcement (ARCHITECTURE.md Invariant 10)
# --------------------------------------------------------------------------- #
class TestCacheSetPiiEnforcement:
    async def test_pii_marked_model_raises_before_redis_write(self, redis_mock: AsyncMock) -> None:
        with pytest.raises(CachePiiViolationError, match="_PiiSample"):
            await cache_set(redis_mock, "user", "1", _PiiSample(id=1, ssn="123-45-6789"))

        redis_mock.set.assert_not_called()

    async def test_pii_marked_model_raises_even_when_redis_disabled(self) -> None:
        """The check is not gated behind ``if not redis`` -- misuse surfaces in development too."""
        with pytest.raises(CachePiiViolationError):
            await cache_set(None, "user", "1", _PiiSample(id=1, ssn="123-45-6789"))

    async def test_pii_violation_not_counted_as_cache_error(self, redis_mock: AsyncMock) -> None:
        """A PII violation is a programming error, not degraded infrastructure."""
        before = _errors("user", "set")

        with pytest.raises(CachePiiViolationError):
            await cache_set(redis_mock, "user", "1", _PiiSample(id=1, ssn="123-45-6789"))

        assert _errors("user", "set") == before

    @pytest.mark.parametrize(
        "wrapper",
        [
            _ListWrapper(users=[]),
            _DictWrapper(users={}),
            _PiiKeyWrapper(users={}),
            _OptionalWrapper(user=None),
            _TypingUnionWrapper(user=_Sample(id=1, name="safe arm")),
            _PipeUnionWrapper(user=_Sample(id=2, name="safe arm")),
            _NestedPiiWrapper(inner=_NestedPiiLeaf(record=_PiiSample(id=3, ssn="nested-secret"))),
            OrganizationRead(
                id=uuid4(),
                name="Example organization",
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            ),
        ],
        ids=[
            "list",
            "dict-value",
            "dict-key",
            "optional-none",
            "typing-union",
            "pipe-union",
            "nested-models",
            "organization-read",
        ],
    )
    async def test_nested_pii_field_type_raises_before_redis_write(
        self, redis_mock: AsyncMock, wrapper: BaseModel
    ) -> None:
        before = _errors("user", "set")

        with pytest.raises(CachePiiViolationError) as raised:
            await cache_set(redis_mock, "user", "1", wrapper)

        message = str(raised.value)
        assert type(wrapper).__name__ in message
        assert "resource_type='user'" in message
        assert "nested-secret" not in message
        assert "Example organization" not in message
        assert _errors("user", "set") == before
        redis_mock.set.assert_not_called()

    async def test_nested_pii_field_type_raises_when_redis_disabled(self) -> None:
        wrapper = _ListWrapper(users=[])

        with pytest.raises(CachePiiViolationError, match="_ListWrapper"):
            await cache_set(None, "user", "1", wrapper)

    async def test_recursive_types_are_walked_without_caching_provisional_results(self, redis_mock: AsyncMock) -> None:
        safe = _SelfRecursiveWrapper(child=_SelfRecursiveWrapper())
        assert await cache_set(redis_mock, "user", "safe", safe) is True
        redis_mock.set.reset_mock()

        a_value = _RecursiveA(other=_RecursiveB(), users=[])
        with pytest.raises(CachePiiViolationError, match="_RecursiveA"):
            await cache_set(redis_mock, "user", "recursive-a", a_value)
        redis_mock.set.assert_not_called()

        b_value = _RecursiveB(other=_RecursiveA(other=None, users=[]))
        with pytest.raises(CachePiiViolationError, match="_RecursiveB"):
            await cache_set(redis_mock, "user", "recursive-b", b_value)
        redis_mock.set.assert_not_called()

    async def test_classifier_caches_completed_decisions_per_root_type(self, redis_mock: AsyncMock) -> None:
        class _FreshSafeWrapper(BaseModel):
            payload: _Sample

        class _FreshPiiWrapper(BaseModel):
            payload: _PiiSample

        before = cache_client._pii_refusal_reason.cache_info()

        for index in range(2):
            safe_value = _FreshSafeWrapper(payload=_Sample(id=index, name="safe"))
            assert await cache_set(redis_mock, "user", f"safe-{index}", safe_value) is True

        for index in range(2):
            pii_value = _FreshPiiWrapper(payload=_PiiSample(id=index, ssn="nested-secret"))
            with pytest.raises(CachePiiViolationError, match="_FreshPiiWrapper"):
                await cache_set(redis_mock, "user", f"pii-{index}", pii_value)

        after = cache_client._pii_refusal_reason.cache_info()
        assert after.misses - before.misses == 2
        assert after.hits - before.hits == 2

    async def test_incomplete_nested_model_is_rebuilt_before_the_walk(self, redis_mock: AsyncMock) -> None:
        wrapper = _ForwardOuter.model_validate({"inner": {"record": None}})
        assert not _ForwardInner.__pydantic_complete__

        with pytest.raises(CachePiiViolationError, match="reaches a model marked pii=True"):
            await cache_set(redis_mock, "user", "forward", wrapper)

        redis_mock.set.assert_not_called()

    async def test_annotation_unresolvable_from_its_own_module_is_refused(self, redis_mock: AsyncMock) -> None:
        class _LocalInner(BaseModel):
            record: _LocalLater | None = None

        class _LocalLater(BaseModel):
            pii: ClassVar[bool] = True

            ssn: str

        class _LocalOuter(BaseModel):
            inner: _LocalInner

        wrapper = _LocalOuter.model_validate({"inner": {"record": {"ssn": "nested-secret"}}})

        with pytest.raises(CachePiiViolationError, match="could not be resolved") as raised:
            await cache_set(redis_mock, "user", "local", wrapper)

        assert "_LocalOuter" in str(raised.value)
        assert "nested-secret" not in str(raised.value)
        redis_mock.set.assert_not_called()

    async def test_literal_string_arguments_are_not_forward_references(self, redis_mock: AsyncMock) -> None:
        assert await cache_set(redis_mock, "user", "literal", _LiteralProjection(status="active")) is True

    @pytest.mark.parametrize(
        "wrapper",
        [
            _ListAliasWrapper(users=[]),
            _OptionalAliasWrapper(),
            _GenericAliasWrapper(users={}),
            _RecursiveAliasWrapper(tree=[]),
            _ExtensionsAliasWrapper(users=[]),
        ],
        ids=["list-alias", "optional-alias", "generic-alias", "recursive-alias", "typing-extensions-alias"],
    )
    async def test_type_alias_to_pii_model_is_refused(self, redis_mock: AsyncMock, wrapper: BaseModel) -> None:
        with pytest.raises(CachePiiViolationError, match="reaches a model marked pii=True"):
            await cache_set(redis_mock, "user", "alias", wrapper)

        redis_mock.set.assert_not_called()

    async def test_recursive_safe_type_alias_caches_normally(self, redis_mock: AsyncMock) -> None:
        assert await cache_set(redis_mock, "user", "tree", _SafeAliasWrapper(tree=[[1]])) is True

    @pytest.mark.parametrize(
        "wrapper",
        [_PiiStringTreeWrapper(tree=[]), _PiiStringExpressionWrapper(tree=[])],
        ids=["string-reference", "string-expression"],
    )
    async def test_string_recursive_alias_reaching_pii_model_is_refused(
        self, redis_mock: AsyncMock, wrapper: BaseModel
    ) -> None:
        with pytest.raises(CachePiiViolationError, match="reaches a model marked pii=True"):
            await cache_set(redis_mock, "user", "string-alias", wrapper)

        redis_mock.set.assert_not_called()

    @pytest.mark.parametrize(
        "wrapper",
        [
            _JsonDictWrapper(data={"a": [1, {"b": None}]}),
            _JsonWrapper(x={"a": "b"}),
            _SafeStringTreeWrapper(tree=[[1]]),
        ],
        ids=["json-value-dict", "json-value", "string-recursive"],
    )
    async def test_string_recursive_safe_alias_caches_normally(
        self, redis_mock: AsyncMock, wrapper: BaseModel
    ) -> None:
        assert await cache_set(redis_mock, "user", "json", wrapper) is True

    async def test_alias_reference_outside_its_module_is_refused(self, redis_mock: AsyncMock) -> None:
        class _LocalLeaf(BaseModel):
            value: int

        local_alias = _ExtensionsAliasType("local_alias", list["_LocalLeaf"])

        class _LocalAliasWrapper(BaseModel):
            items: local_alias

        _LocalAliasWrapper.model_rebuild(_types_namespace={"local_alias": local_alias, "_LocalLeaf": _LocalLeaf})

        with pytest.raises(CachePiiViolationError, match="could not be resolved"):
            await cache_set(redis_mock, "user", "local-alias", _LocalAliasWrapper(items=[]))

        redis_mock.set.assert_not_called()

    async def test_computed_field_returning_pii_model_is_refused(self, redis_mock: AsyncMock) -> None:
        with pytest.raises(CachePiiViolationError, match="reaches a model marked pii=True"):
            await cache_set(redis_mock, "user", "computed", _ComputedPiiWrapper())

        redis_mock.set.assert_not_called()

    @pytest.mark.parametrize(
        "wrapper",
        [
            _BoundGeneric.model_validate({"item": {"id": 1, "ssn": "nested-secret"}}),
            _ConstrainedGeneric.model_validate({"item": {"id": 1, "name": "safe arm"}}),
            _DefaultGeneric.model_validate({"item": {"id": 1, "ssn": "nested-secret"}}),
        ],
        ids=["bound", "constraints", "default"],
    )
    async def test_type_variable_naming_pii_model_is_refused(self, redis_mock: AsyncMock, wrapper: BaseModel) -> None:
        with pytest.raises(CachePiiViolationError, match="reaches a model marked pii=True"):
            await cache_set(redis_mock, "user", "typevar", wrapper)

        redis_mock.set.assert_not_called()

    async def test_string_type_variable_bound_is_refused_as_unresolved(self, redis_mock: AsyncMock) -> None:
        wrapper: BaseModel = _ForwardBoundGeneric.model_validate({"item": {"id": 1, "name": "a"}})

        with pytest.raises(CachePiiViolationError, match="could not be resolved"):
            await cache_set(redis_mock, "user", "forward-bound", wrapper)

        redis_mock.set.assert_not_called()

    async def test_unbound_type_variable_caches_normally(self, redis_mock: AsyncMock) -> None:
        assert await cache_set(redis_mock, "user", "unbound", _UnboundGeneric(item=1)) is True

    @pytest.mark.parametrize(
        "wrapper",
        [
            _DataclassWrapper.model_validate({"payload": {"records": []}}),
            _TypedDictWrapper.model_validate({"payload": {"records": []}}),
            _NamedTupleWrapper.model_validate({"payload": {"records": []}}),
            _GenericDataclassWrapper.model_validate({"payload": {"items": [], "audit": []}}),
            _ComputedDataclassWrapper.model_validate({"payload": {}}),
            _NewTypeWrapper(payload=[]),
        ],
        ids=["dataclass", "typed-dict", "named-tuple", "generic-dataclass", "computed-dataclass", "new-type"],
    )
    async def test_pii_model_inside_a_structured_type_is_refused(
        self, redis_mock: AsyncMock, wrapper: BaseModel
    ) -> None:
        with pytest.raises(CachePiiViolationError, match="reaches a model marked pii=True"):
            await cache_set(redis_mock, "user", "structured", wrapper)

        redis_mock.set.assert_not_called()

    @pytest.mark.parametrize(
        "wrapper",
        [
            _InheritedDataclassWrapper.model_validate({"payload": {"items": []}}),
            _DeepInheritedWrapper.model_validate({"payload": {"items": []}}),
            _InheritedPydanticDataclassWrapper.model_validate({"payload": {"items": []}}),
            _InheritedTypedDictWrapper.model_validate({"payload": {"items": []}}),
            _InheritedNamedTupleWrapper.model_validate({"payload": [[]]}),
            _ForwardedArgumentWrapper.model_validate({"payload": {"items": []}}),
        ],
        ids=["dataclass", "multi-level", "pydantic-dataclass", "typed-dict", "named-tuple", "forwarded-argument"],
    )
    async def test_inherited_generic_argument_naming_pii_model_is_refused(
        self, redis_mock: AsyncMock, wrapper: BaseModel
    ) -> None:
        with pytest.raises(CachePiiViolationError, match="reaches a model marked pii=True"):
            await cache_set(redis_mock, "user", "inherited", wrapper)

        redis_mock.set.assert_not_called()

    async def test_inherited_safe_generic_argument_caches_normally(self, redis_mock: AsyncMock) -> None:
        wrapper = _InheritedSafeWrapper.model_validate({"payload": {"items": []}})

        assert await cache_set(redis_mock, "user", "inherited-safe", wrapper) is True

    async def test_unresolvable_dataclass_hint_is_refused(self, redis_mock: AsyncMock) -> None:
        class _LocalRecord(BaseModel):
            value: int

        @dataclass
        class _LocalDataclass:
            record: _LocalRecord

        class _LocalWrapper(BaseModel):
            payload: _LocalDataclass

        wrapper = _LocalWrapper.model_validate({"payload": {"record": {"value": 1}}})

        with pytest.raises(CachePiiViolationError, match="could not be resolved"):
            await cache_set(redis_mock, "user", "local-dataclass", wrapper)

        redis_mock.set.assert_not_called()

    async def test_safe_structured_types_cache_normally(self, redis_mock: AsyncMock) -> None:
        projection = _SafeStructuredProjection.model_validate(
            {"node": {"children": [{"children": []}]}, "point": [1], "options": {"label": "a"}}
        )

        assert await cache_set(redis_mock, "user", "structured-safe", projection) is True

    async def test_nested_annotated_metadata_is_not_walked(self, redis_mock: AsyncMock) -> None:
        # Pydantic strips a field's own Annotated, so only a nested one reaches the guard.
        class _ListProjection(BaseModel):
            payload: list[Annotated[_Sample, list[_PiiSample]]]

        assert await cache_set(redis_mock, "user", "annotated", _ListProjection(payload=[])) is True

    async def test_unmarked_nested_projection_caches_normally(self, redis_mock: AsyncMock) -> None:
        projection = _SafeProjection(payload=_Sample(id=4, name="redacted"))

        result = await cache_set(redis_mock, "user", "projection", projection)

        assert result is True
        redis_mock.set.assert_awaited_once()

    async def test_unmarked_model_still_caches_normally(self, redis_mock: AsyncMock) -> None:
        result = await cache_set(redis_mock, "user", "1", _Sample(id=1, name="a"))

        assert result is True
        redis_mock.set.assert_awaited_once()

    async def test_real_user_model_raises_via_cache_set(self, redis_mock: AsyncMock) -> None:
        user = User(email="pii@example.com", name="PII Test", kratos_identity_id=None)

        with pytest.raises(CachePiiViolationError, match="User"):
            await cache_set(redis_mock, "user", "1", user)

        redis_mock.set.assert_not_called()

    async def test_real_user_read_model_raises_via_cache_set(self, redis_mock: AsyncMock) -> None:
        read = UserRead(
            id=uuid4(),
            email="pii@example.com",
            name="PII Test",
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        )

        with pytest.raises(CachePiiViolationError, match="UserRead"):
            await cache_set(redis_mock, "user", "1", read)

        redis_mock.set.assert_not_called()

    async def test_real_current_user_model_raises_via_cache_set(self, redis_mock: AsyncMock) -> None:
        current_user = CurrentUser(id=uuid4(), email="pii@example.com")

        with pytest.raises(CachePiiViolationError, match="CurrentUser"):
            await cache_set(redis_mock, "user", "1", current_user)

        redis_mock.set.assert_not_called()

    async def test_real_user_info_model_raises_via_cache_set(self, redis_mock: AsyncMock) -> None:
        info = UserInfo(
            id=uuid4(),
            email="pii@example.com",
            name="PII Test",
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        )

        with pytest.raises(CachePiiViolationError, match="UserInfo"):
            await cache_set(redis_mock, "user", "1", info)

        redis_mock.set.assert_not_called()


# --------------------------------------------------------------------------- #
# cache_delete
# --------------------------------------------------------------------------- #
class TestCacheDelete:
    async def test_none_client_returns_false(self) -> None:
        assert await cache_delete(None, "user", "1") is False

    async def test_success_returns_true(self, redis_mock: AsyncMock) -> None:
        result = await cache_delete(redis_mock, "user", "1", organization_id=ORG_ID)

        assert result is True
        redis_mock.delete.assert_awaited_once()

    async def test_delete_error_returns_false(self, redis_mock: AsyncMock) -> None:
        redis_mock.delete.side_effect = ConnectionError("down")

        result = await cache_delete(redis_mock, "user", "1")

        assert result is False

    async def test_delete_error_counts_error(self, redis_mock: AsyncMock) -> None:
        redis_mock.delete.side_effect = ConnectionError("down")
        before = _errors("user", "delete")

        await cache_delete(redis_mock, "user", "1")

        assert _errors("user", "delete") == before + 1


# --------------------------------------------------------------------------- #
# get_redis / RedisDep
# --------------------------------------------------------------------------- #
class TestGetRedis:
    async def test_yields_module_global(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sentinel = AsyncMock()
        monkeypatch.setattr(cache_client, "redis_client", sentinel)

        gen = get_redis()
        yielded = await gen.__anext__()

        assert yielded is sentinel

    async def test_yields_none_when_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(cache_client, "redis_client", None)

        gen = get_redis()
        yielded = await gen.__anext__()

        assert yielded is None
