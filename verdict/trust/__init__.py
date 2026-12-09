"""The deterministic trust engine: policy, semantics, invariants, execution, receipts.

    policy.py       data policy (tables, columns, joins, row cap) and the SQL policy validator
    semantic.py     generated SQL against approved semantic contracts; tautologies
    invariants.py   approved result invariants, checked on returned rows
    execute.py      runs only SQL whose policy report allows it, with row caps
    receipts.py     the audit receipt (versions, hashes, checks, decision)
    engine.py       evaluate_sql: all deterministic checks for one candidate query

The decision itself (ALLOW / REVIEW / BLOCK) is verdict/engine/trust.py.
"""
