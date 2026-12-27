"""In-memory stand-in for the operator's database sessions.

Unit tests drive the gateway policy services through this double with no
Postgres. It keeps committed rows, gives each transaction its own copy, rolls
back on error, and enforces the unique, cascade and intent-transition rules the
services rely on. It interprets only the statement shapes those services issue
and raises on anything else. SQL semantics, locking and the operator role
checks stay covered by the integration-marked gateway tests.
"""

from __future__ import annotations

import contextlib
import copy
from collections.abc import AsyncGenerator, Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4

from sqlalchemy import Select, Table, UniqueConstraint
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import (
    BinaryExpression,
    BindParameter,
    BooleanClauseList,
    ColumnClause,
    False_,
    Grouping,
    Null,
    TextClause,
    True_,
    UnaryExpression,
)
from sqlalchemy.sql.functions import FunctionElement
from sqlmodel import SQLModel

from fastapi_template.models.activity_log import ActivityLog
from fastapi_template.models.gateway_policy import (
    INTENT_TRANSITIONS,
    GatewayDeny,
    GatewayRemoteIntent,
    GatewayService,
    GatewaySubject,
)
from fastapi_template.models.user import User

OPERATOR_HEX = "8f14e45fceea467f9a1d3b2c6e5d4a10"
EMAIL_LOOKUP_SQL = "lower(invited_email) = lower(:email)"
IDENTITY_QUERY_MARKER = "session_user::text"
ADVISORY_LOCK_MARKER = "pg_advisory_xact_lock"
MODELS: dict[str, type[SQLModel]] = {
    str(model.__tablename__): model
    for model in (ActivityLog, GatewayDeny, GatewayRemoteIntent, GatewayService, GatewaySubject, User)
}
COMPARISONS: dict[object, Callable[[Any, Any], bool]] = {
    operators.eq: lambda left, right: left == right,
    operators.ne: lambda left, right: left != right,
    operators.gt: lambda left, right: left > right,
    operators.ge: lambda left, right: left >= right,
    operators.lt: lambda left, right: left < right,
    operators.le: lambda left, right: left <= right,
    operators.in_op: lambda left, right: left in right,
}

Values = dict[str, Any]
Tables = dict[str, dict[UUID, Values]]
# One joined row: the stored values of each table taking part, by table name.
Row = dict[str, Values]


def operator_principal(login: str = f"gateway_op_{OPERATOR_HEX}") -> tuple[object, ...]:
    """The identity query row of a correctly provisioned operator login."""
    return (login, login, f"scram-sha-256:{login}", True, False, False, False, False, False, True)


class MemoryIntegrityError(RuntimeError):
    """A write broke a constraint the real schema enforces."""


@dataclass
class MemoryDatabase:
    """Committed rows plus the authenticated principal every session reports."""

    tables: Tables = field(default_factory=lambda: {name: {} for name in MODELS})
    principal: tuple[object, ...] | None = field(default_factory=operator_principal)
    principal_error: Exception | None = None
    created: int = 0

    def session(self) -> MemorySession:
        return MemorySession(self)

    def maker(self) -> async_sessionmaker[AsyncSession]:
        return cast(async_sessionmaker[AsyncSession], self.session)

    def rows[Model: SQLModel](self, model: type[Model], **where: object) -> list[Model]:
        """Detached copies of committed rows matching the given column values."""
        stored = self.tables[str(model.__tablename__)].values()
        matching = [values for values in stored if all(values[key] == value for key, value in where.items())]
        ordered = sorted(matching, key=lambda values: values["created_at"])
        return [model(**copy.deepcopy(values)) for values in ordered]

    def one[Model: SQLModel](self, model: type[Model], **where: object) -> Model:
        found = self.rows(model, **where)
        assert len(found) == 1, f"expected one {model.__name__} for {where}, found {len(found)}"
        return found[0]

    def change(self, model: type[SQLModel], record_id: UUID | None, **values: object) -> None:
        """Arrange state directly, as time passing or another actor would."""
        assert record_id is not None
        self.tables[str(model.__tablename__)][record_id].update(values)

    def add(self, record: SQLModel) -> UUID:
        """Commit one arranged row outside any service call."""
        session = MemorySession(self)
        session.add(record)
        session.commit()
        return cast(UUID, record.__dict__["id"])


class MemoryScalars:
    def __init__(self, values: list[Any]) -> None:
        self._values = values

    def all(self) -> list[Any]:
        return self._values

    def __iter__(self) -> Iterator[Any]:
        return iter(self._values)


class MemoryResult:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self._rows = rows

    def one_or_none(self) -> tuple[Any, ...] | None:
        return self._rows[0] if self._rows else None

    def __iter__(self) -> Iterator[tuple[Any, ...]]:
        return iter(self._rows)


class MemorySession:
    """One unit of work: autoflush before reads, commit or discard at the end."""

    def __init__(self, database: MemoryDatabase) -> None:
        self.database = database
        self.identity: dict[tuple[str, UUID], SQLModel] = {}
        self.pending: list[SQLModel] = []
        self.writes: dict[tuple[str, UUID], Values | None] = {}

    async def __aenter__(self) -> MemorySession:
        return self

    async def __aexit__(self, *_: object) -> None:
        self.identity.clear()

    @contextlib.asynccontextmanager
    async def begin(self) -> AsyncGenerator[None]:
        try:
            yield
        except BaseException:
            self.pending.clear()
            self.writes.clear()
            raise
        self.commit()

    def add(self, record: SQLModel) -> None:
        self.pending.append(record)

    async def delete(self, record: SQLModel) -> None:
        self._flush()
        self._delete(str(type(record).__tablename__), record.__dict__["id"])

    async def flush(self) -> None:
        self._flush()

    async def scalar(self, statement: object) -> object:
        rows = self._select(cast(Select[Any], statement))
        return rows[0][0] if rows else None

    async def scalars(self, statement: object) -> MemoryScalars:
        return MemoryScalars([row[0] for row in self._select(cast(Select[Any], statement))])

    async def execute(self, statement: object, parameters: object = None) -> MemoryResult:
        if not isinstance(statement, TextClause):
            return MemoryResult(self._select(cast(Select[Any], statement)))
        if ADVISORY_LOCK_MARKER in statement.text:
            return MemoryResult([])
        assert IDENTITY_QUERY_MARKER in statement.text, statement.text
        assert parameters is not None
        if self.database.principal_error is not None:
            raise self.database.principal_error
        return MemoryResult([] if self.database.principal is None else [self.database.principal])

    def commit(self) -> None:
        self._flush()
        for (table, key), values in self.writes.items():
            if values is None:
                self.database.tables[table].pop(key, None)
            else:
                self.database.tables[table][key] = values
        self.writes.clear()

    def _visible(self, table: str) -> dict[UUID, Values]:
        rows = dict(self.database.tables[table])
        for (name, key), values in self.writes.items():
            if name != table:
                continue
            if values is None:
                rows.pop(key, None)
            else:
                rows[key] = values
        return rows

    def _flush(self) -> None:
        for record in self.pending:
            table = str(type(record).__tablename__)
            self.database.created += 1
            stamp = datetime.now(UTC) + timedelta(microseconds=self.database.created)
            for name, value in (("id", uuid4()), ("created_at", stamp), ("updated_at", stamp)):
                if getattr(record, name) is None:
                    setattr(record, name, value)
            key = record.__dict__["id"]
            self.identity[table, key] = record
        self.pending.clear()
        for (table, key), record in self.identity.items():
            columns = MODELS[table].__dict__["__table__"].columns
            values = {column.key: copy.deepcopy(getattr(record, column.key)) for column in columns}
            stored = self._visible(table).get(key)
            if values != stored:
                self._check(table, key, values, stored)
                self.writes[table, key] = values

    def _check(self, table: str, key: UUID, values: Values, stored: Values | None) -> None:
        if table == str(GatewayRemoteIntent.__tablename__) and stored is not None:
            old, new = stored["status"], values["status"]
            if old != new and new not in INTENT_TRANSITIONS.get(old, frozenset()):
                msg = f"gateway intent cannot move from {old} to {new}"
                raise MemoryIntegrityError(msg)
        schema: Table = MODELS[table].__dict__["__table__"]
        unique = [
            [column.key for column in constraint.columns]
            for constraint in schema.constraints
            if isinstance(constraint, UniqueConstraint)
        ]
        unique.extend([column.key for column in index.columns] for index in schema.indexes if index.unique)
        others = [row for other, row in self._visible(table).items() if other != key]
        for columns in unique:
            wanted = [values[name] for name in columns]
            if None not in wanted and any([row[name] for name in columns] == wanted for row in others):
                msg = f"duplicate {table} {columns}"
                raise MemoryIntegrityError(msg)

    def _delete(self, table: str, key: UUID) -> None:
        self.identity.pop((table, key), None)
        self.writes[table, key] = None
        for name, model in MODELS.items():
            schema: Table = model.__dict__["__table__"]
            for foreign_key in schema.foreign_keys:
                if foreign_key.column.table.name != table or foreign_key.ondelete != "CASCADE":
                    continue
                for child, values in self._visible(name).items():
                    if values[foreign_key.parent.key] == key:
                        self._delete(name, child)

    def _load(self, table: str, values: Values) -> SQLModel:
        key = values["id"]
        if (table, key) not in self.identity:
            self.identity[table, key] = MODELS[table](**copy.deepcopy(values))
        return self.identity[table, key]

    def _select(self, statement: Select[Any]) -> list[tuple[Any, ...]]:
        self._flush()
        rows: list[Row] = [{}]
        joins = [(cast(Table, target), on) for target, on, _left, _flags in statement._setup_joins]
        joined = {target.name for target, _on in joins}
        primary = [name for name in _tables_of(statement.selected_columns) if name not in joined]
        for name in primary:
            rows = [{**row, name: values} for row in rows for values in self._visible(name).values()]
        for target, on in joins:
            rows = [
                candidate
                for row in rows
                for values in self._visible(target.name).values()
                if _evaluate(on, candidate := {**row, target.name: values})
            ]
        if statement.whereclause is not None:
            rows = [row for row in rows if _evaluate(statement.whereclause, row)]
        for clause in reversed(statement._order_by_clauses):
            descending = isinstance(clause, UnaryExpression) and clause.modifier is operators.desc_op
            expression = clause.element if isinstance(clause, UnaryExpression) else clause
            rows.sort(key=lambda row: cast("Any", _evaluate(expression, row)), reverse=descending)
        if statement._limit_clause is not None:
            rows = rows[: statement._limit_clause.value]
        return self._project(statement, rows)

    def _project(self, statement: Select[Any], rows: list[Row]) -> list[tuple[Any, ...]]:
        selected: list[Any] = []
        for description in statement.column_descriptions:
            entity = description["type"]
            if isinstance(entity, type) and issubclass(entity, SQLModel):
                selected.append(str(entity.__tablename__))
                continue
            expression = description["expr"]
            clause = expression.__clause_element__() if hasattr(expression, "__clause_element__") else expression
            if isinstance(clause, FunctionElement) and clause.name == "max":
                argument = next(iter(clause.clauses))
                present = [cast("Any", value) for row in rows if (value := _evaluate(argument, row)) is not None]
                return [(max(present, default=None),)]
            selected.append(clause)
        return [
            tuple(
                self._load(item, row[item]) if isinstance(item, str) else copy.deepcopy(_evaluate(item, row))
                for item in selected
            )
            for row in rows
        ]


def _tables_of(columns: Iterable[Any]) -> list[str]:
    names: list[str] = []
    pending = list(columns)
    while pending:
        element = pending.pop(0)
        if isinstance(element, ColumnClause) and element.table is not None:
            names.append(cast(Table, element.table).name)
        else:
            pending.extend(element.get_children())
    return list(dict.fromkeys(names))


def _evaluate(clause: object, row: Row) -> object:
    for kind, evaluate in EVALUATORS:
        if isinstance(clause, kind):
            return evaluate(clause, row)
    msg = f"unsupported clause {type(clause).__name__}: {clause}"
    raise NotImplementedError(msg)


def _column(clause: ColumnClause[Any], row: Row) -> object:
    assert isinstance(clause.table, Table)
    return row[clause.table.name][clause.key]


def _boolean(clause: BooleanClauseList, row: Row) -> bool:
    results = (bool(_evaluate(part, row)) for part in clause.clauses)
    if clause.operator is operators.and_:
        return all(results)
    assert clause.operator is operators.or_, clause.operator
    return any(results)


def _email_lookup(clause: TextClause, row: Row) -> bool:
    assert clause.text == EMAIL_LOOKUP_SQL, clause.text
    wanted = clause._bindparams["email"].effective_value
    return str(row[str(GatewaySubject.__tablename__)]["invited_email"]).lower() == str(wanted).lower()


def _lower(clause: FunctionElement[Any], row: Row) -> str | None:
    assert clause.name == "lower", clause.name
    value = _evaluate(next(iter(clause.clauses)), row)
    return None if value is None else str(value).lower()


def _compare(clause: BinaryExpression[Any], row: Row) -> object:
    left, right = _evaluate(clause.left, row), _evaluate(clause.right, row)
    if clause.operator is operators.json_getitem_op:
        assert isinstance(left, dict)
        return left.get(right)
    if clause.operator is operators.is_:
        return left is right
    # SQL comparisons with NULL are never true.
    if left is None or right is None:
        return False
    return COMPARISONS[clause.operator](left, right)


EVALUATORS: tuple[tuple[type, Callable[[Any, Row], object]], ...] = (
    (BindParameter, lambda clause, _row: clause.effective_value),
    (ColumnClause, _column),
    (Grouping, lambda clause, row: _evaluate(clause.element, row)),
    (True_, lambda _clause, _row: True),
    (False_, lambda _clause, _row: False),
    (Null, lambda _clause, _row: None),
    (BooleanClauseList, _boolean),
    (TextClause, _email_lookup),
    (FunctionElement, _lower),
    (BinaryExpression, _compare),
)
