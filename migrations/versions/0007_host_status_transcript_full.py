"""The heartbeat's count of transcript writes refused at the event cap (O9 S9.7; log D123,
D144), apart from the writes that failed.

Additive only (DD46): the column has a default, so a write that does not name it still works,
and the previous image never writes `host_status` at all. Its CHECK is the one every host count
has; no row can break it, since the column starts at its default.

Revision ID: 0007
Revises: 0006
"""

from alembic import op

revision = "0007"
down_revision = "0006"

DDL = """
ALTER TABLE demo.host_status ADD COLUMN transcript_full integer NOT NULL DEFAULT 0;
ALTER TABLE demo.host_status
  ADD CONSTRAINT ck_host_status_transcript_full CHECK (transcript_full >= 0);
"""
# additive-exception: D144


def upgrade() -> None:
    op.execute(DDL)


def downgrade() -> None:
    raise NotImplementedError("forward-only migration: rebuild the database instead")
