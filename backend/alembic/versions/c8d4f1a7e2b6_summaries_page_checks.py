"""summaries: what the pages behind an entry say about it

Revision ID: c8d4f1a7e2b6
Revises: a9c4e7b2d815
Create Date: 2026-12-09 15:00:00.000000

The senior reviewer (2026-12-09): a generic "Needs a look" flag on the Summaries tab, for the manual
check and for entries whose pages are hard to read or seem to miss pages.

- `page_checks`: a JSON list of "hard_to_read" and "pages_missing" (`services/summary_checks.py`),
  set when a summarize run ends. NULL on every row written before - not checked, never inferred.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c8d4f1a7e2b6"
down_revision: Union[str, Sequence[str], None] = "a9c4e7b2d815"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("summaries", sa.Column("page_checks", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("summaries", "page_checks")
