"""Create the migration baseline.

Revision ID: 0001_baseline
Revises:
Create Date: 2026-12-07
"""

revision = "0001_baseline"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Domain tables begin in Phase 2 after tenant/identity rules are confirmed.
    pass


def downgrade() -> None:
    pass
