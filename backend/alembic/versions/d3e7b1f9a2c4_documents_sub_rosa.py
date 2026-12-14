"""documents: how long an outside vendor's sub rosas were

Revision ID: d3e7b1f9a2c4
Revises: c8d4f1a7e2b6
Create Date: 2026-12-11 16:00:00.000000

For a record an outside vendor reviews, the uploader may type how long its sub rosa recordings
were (Levon, 2026-12-11), at upload (`POST /api/documents/combine`), in Edit upload and on the
billing sheet; the sheet's Sub-rosa box prints it (`app/services/billing_sheet.py`):

- `sub_rosa`: as typed - a number, with ":" or "," as the uploader writes it.

Nullable, NO backfill: every record before this has none, and its sheet says "None" as before.
Downgrade drops it.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d3e7b1f9a2c4"
down_revision: Union[str, Sequence[str], None] = "c8d4f1a7e2b6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("documents", sa.Column("sub_rosa", sa.String(length=255), nullable=True))


def downgrade() -> None:
    op.drop_column("documents", "sub_rosa")
