"""What the agents may see for one question.

``build_context`` is the only way the pipeline gets its inputs, and it is
where permissions are applied, before any model sees anything:

* tables and columns: only what the org's data policy lets the caller's
  roles read (restricted columns are not even shown);
* contracts: only **approved** rows of the caller's org, re-validated, and
  only those whose every column is in an allowed table (a contract must not
  reveal a table the caller cannot see);
* passages: the caller passes results of ``VectorStore.search(principal, ...)``
  for the same principal, which already applies org and ACL filters.

The context is frozen: no agent can change what another agent sees.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace

from verdict.engine.contracts import (
    ContractError,
    SemanticContract,
    schema_problems,
    validate_contract,
)
from verdict.store.vectors import Passage, Principal
from verdict.trust.engine import TrustInputs
from verdict.trust.grain import UniqueKeys
from verdict.trust.policy import DataPolicy, Permissions


@dataclass(frozen=True)
class TableInfo:
    name: str
    columns: tuple[str, ...]


@dataclass(frozen=True)
class ContractRef:
    """An approved contract and the version it was approved as."""

    contract: SemanticContract
    version: int


@dataclass(frozen=True)
class AgentContext:
    question: str
    database_id: str
    dialect: str                        # "sqlite" or "postgres": the SQL the agents write
    principal: Principal
    tables: tuple[TableInfo, ...]
    contracts: tuple[ContractRef, ...] = ()
    passages: tuple[Passage, ...] = ()
    #: contracts left out, and why (for the receipt; never shown to the agents)
    dropped_contracts: tuple[str, ...] = field(default=())
    #: inputs of the deterministic checks: the whole schema, permissions, joins,
    #: row cap (never shown to the agents)
    trust: TrustInputs | None = None
    #: the data policy applied, as JSON (for the receipt)
    policy: Mapping = field(default_factory=dict)

    @property
    def table_names(self) -> frozenset[str]:
        return frozenset(t.name.lower() for t in self.tables)

    @property
    def metric_ids(self) -> frozenset[str]:
        return frozenset(c.contract.metric_id for c in self.contracts)


def build_context(
    *,
    question: str,
    database_id: str,
    dialect: str,
    principal: Principal,
    tables: Mapping[str, Iterable[str]],
    contract_rows: Iterable[Mapping] = (),
    passages: Iterable[Passage] = (),
    policy: DataPolicy | None = None,
    relationships: Iterable[str] = (),
    allowed_tables: Iterable[str] | None = None,
    unique_keys: UniqueKeys | None = None,
) -> AgentContext:
    """``tables``: the database's schema ({table: columns}). ``contract_rows``:
    rows from ``Store.approved_contracts`` (anything not approved is dropped).
    ``policy``: the org's data policy for this database (default: everything
    readable); applied with the principal's roles, it decides which tables and
    columns the agents see and the SQL may read. ``relationships``: known
    joins ("a.x = b.y"), used when the policy approves none. ``allowed_tables``:
    a further cut to these tables (tests, narrow tools). ``unique_keys``: the
    tables' primary keys and unique constraints, for the grain check (None: not
    known). Contracts are read in ``dialect``."""
    question = question.strip()
    if not question:
        raise ValueError("the question is empty")
    policy = policy or DataPolicy()
    perms = policy.resolve(principal.roles, tables)
    if allowed_tables is not None:
        keep = {t.lower() for t in allowed_tables}
        perms = Permissions({t: cs for t, cs in perms.tables.items() if t in keep})
    visible = perms.visible_schema(tables)

    kept: list[ContractRef] = []
    dropped: list[str] = []
    for row in contract_rows:
        mid = (row.get("contract") or {}).get("metric_id", "?")
        if row.get("status") != "approved":
            dropped.append(f"{mid}: not approved")
            continue
        try:
            c = validate_contract(row["contract"], dialect=dialect)
        except ContractError as e:
            dropped.append(f"{mid}: invalid ({e.problems[0]})")
            continue
        if schema_problems(c, visible):
            dropped.append(f"{mid}: uses a table or column this caller cannot query")
            continue
        kept.append(ContractRef(c, int(row.get("version") or 0)))

    kept.sort(key=lambda r: r.contract.metric_id)
    trust = TrustInputs.from_policy({t: tuple(cols) for t, cols in tables.items()}, policy, principal.roles,
                                    [r.contract for r in kept], dialect, relationships, unique_keys)
    return AgentContext(
        question=question,
        database_id=database_id,
        dialect=dialect,
        principal=principal,
        tables=tuple(TableInfo(t, tuple(cs)) for t, cs in sorted(visible.items())),
        contracts=tuple(kept),
        passages=tuple(passages),
        dropped_contracts=tuple(dropped),
        trust=replace(trust, permissions=perms),
        policy=policy.model_dump(),
    )
