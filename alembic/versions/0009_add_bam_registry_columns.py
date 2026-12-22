"""0009_add_bam_registry_columns: ACELA source-tracking columns (ticket C1)

Revision ID: 0009_add_bam_registry_columns
Revises: 0008_cmo_sample_name_index
Create Date: 2026-12-21

Spec C1 (Projects/Syzygy/Factory/BAM_REGISTRY_TICKETS.md, the
ACELA_BAMS_ALL live feed, Shape A). Two nullable ``samples`` columns
carry the ACELA source state the bam-registry ingest needs:

    source_active  BOOLEAN NULL — the ACELA ``active`` flag. NULL =
                   legacy/active (the column postdates the rows);
                   ``false`` = source deletion: keep the row, but never
                   pair it (excluded from new-pairing candidates;
                   existing pairings untouched — mirrors ``redacted``
                   semantics; supersedes the 2026-11-20 DMP_ACELA_ENVELOPE
                   "active is store-only" decision; the exclusion itself
                   lands with ticket C5).
    change_seq     BIGINT NULL — the ACELA monotonic change counter.
                   Per-row compare-and-skip write guard: stored value
                   present AND incoming <= stored -> skip the write;
                   missing stored -> accept. The backfill MUST stamp it
                   (the export SQL does not select it today) or the
                   guard is blind on backfilled rows.

The writer side (translator mapping, ``handle_bam_registry``) lands
with tickets C2/C3; this revision only adds the columns.

Idempotency contract (mirrors 0004/0005): a column that already exists
is skipped — ``create_all`` on a fresh database already creates it (the
model is the source of truth for fresh-DB state), and a database that
was migrated by an earlier hand-rolled state is only missing what this
revision adds. So stamping ``0001_baseline`` on a fully migrated
database and then ``alembic upgrade head`` is safe, and a fresh
database passes through this revision unchanged.

downgrade is destructive: the columns (and with them the ACELA source
state) are dropped.
"""
from typing import Sequence, Union

from alembic import op
from sqlalchemy import text

# revision identifiers, used by Alembic.
revision: str = "0009_add_bam_registry_columns"
down_revision: Union[str, None] = "0008_cmo_sample_name_index"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

#: column name -> DDL type expression (spec C1 field mapping).
BAM_REGISTRY_COLUMNS: dict = {
    "source_active": "BOOLEAN",
    "change_seq": "BIGINT",
}


def _columns(conn, table: str) -> set:
    rows = conn.execute(
        text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = :t"
        ),
        {"t": table},
    ).all()
    return {r[0] for r in rows}


def upgrade() -> None:
    conn = op.get_bind()
    cols = _columns(conn, "samples")
    if not cols:
        # samples table not present — nothing to do (defensive: the
        # baseline revision creates it on a fresh database).
        return
    for name, ddl in BAM_REGISTRY_COLUMNS.items():
        if name not in cols:
            op.execute(f"ALTER TABLE samples ADD COLUMN {name} {ddl}")
    # Fresh planner statistics for the new columns.
    op.execute("ANALYZE samples")


def downgrade() -> None:
    # Destructive: the BAM-registry columns (and with them the ACELA
    # source state) are dropped.
    for name in BAM_REGISTRY_COLUMNS:
        op.execute(f"ALTER TABLE samples DROP COLUMN IF EXISTS {name}")