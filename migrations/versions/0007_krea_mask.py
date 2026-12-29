"""A mask for a Krea job: Krea draws only where it is white and keeps the rest of the start picture.

Revision ID: 0007
"""

from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE krea_jobs ADD COLUMN mask_image text")


def downgrade() -> None:
    op.execute("ALTER TABLE krea_jobs DROP COLUMN mask_image")
