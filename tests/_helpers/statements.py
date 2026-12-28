"""Record the SQL statements a block runs, to prove a gated-off path runs none."""

from __future__ import annotations

import contextvars
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import Any

import sqlalchemy as sa

from omnigent.db.utils import get_or_create_engine


@contextmanager
def recorded_statements(
    db_uri: str | None = None, *, engines: Sequence[sa.Engine] = (), own_work_only: bool = False
) -> Iterator[list[str]]:
    """Record the selected pools, optionally excluding tasks predating this block."""
    statements: list[str] = []
    # New tasks and asyncio.to_thread inherit this context, unlike existing lifespan workers.
    active = contextvars.ContextVar("recording_active", default=False)
    selected = list(dict.fromkeys([*engines, *([get_or_create_engine(db_uri)] if db_uri else [])]))
    if not selected:
        raise ValueError("a database URI or an engine is required")

    def record(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if own_work_only and not active.get():
            return
        statements.append(statement)

    for engine in selected:
        sa.event.listen(engine, "before_cursor_execute", record)
    token = active.set(True)
    try:
        yield statements
    finally:
        active.reset(token)
        for engine in selected:
            sa.event.remove(engine, "before_cursor_execute", record)
