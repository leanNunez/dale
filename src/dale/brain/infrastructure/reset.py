"""Empties one company's `brain` rows (B21, B24). `erp_sim` reseed owns only `erp` and may not
reach these tables, so whoever resets a run (the eval harness) resets the brain through this."""

from uuid import UUID

import sqlalchemy as sa

from dale.brain.infrastructure import tables as t


def reset_brain(bind: sa.Engine | sa.Connection, company_id: UUID) -> None:
    """Deletes conversations, proposals, proposal lines and handoffs of `company_id`, children
    first, in one transaction: its own on an engine, the caller's on a connection. Other
    companies keep their rows."""
    if isinstance(bind, sa.Engine):
        with bind.begin() as conn:
            return reset_brain(conn, company_id)
    for table in reversed(t.METADATA.sorted_tables):
        bind.execute(sa.delete(table).where(table.c.company_id == company_id))
