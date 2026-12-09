"""Reading SQL out of model text.

Shared by the product (verdict.engine.generate) and the training code
(verdict.train.reward), so both read a model's answer the same way. It lives
here, not in verdict.train, so the runtime never imports the training package.
"""

from __future__ import annotations

import re

_SQL_BLOCK = re.compile(r"```(?:sql)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)


def extract_sql(text: str) -> str:
    """Return the SQL from a model completion.

    Uses the last fenced code block, since models often draft a query and then
    restate the final answer at the end. Without a fence, the whole completion
    is treated as SQL.
    """
    blocks = _SQL_BLOCK.findall(text or "")
    if blocks:
        return blocks[-1].strip()
    return (text or "").strip()


def _sql_parse_errors() -> tuple[type[BaseException], ...]:
    from sqlglot.errors import SqlglotError

    # ParseError and TokenError are SqlglotErrors; an unknown dialect is a ValueError;
    # RecursionError guards very deep nesting.
    return (SqlglotError, ValueError, RecursionError)


#: What sqlglot raises for SQL it cannot read. Catch this, not Exception.
SQL_PARSE_ERRORS: tuple[type[BaseException], ...] = _sql_parse_errors()
