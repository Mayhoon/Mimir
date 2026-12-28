"""What Krea says about a job, and where the worker puts pictures.

- krea_jobs.progress: the phase, and per picture its seed, step and time.
- krea_queue.worker_out: the queue's folder on the PC, so that the page can
  name a job's folder before it is drawn.

Revision ID: 0006
"""

from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE krea_jobs ADD COLUMN progress jsonb")
    op.execute("ALTER TABLE krea_queue ADD COLUMN worker_out text")


def downgrade() -> None:
    op.execute("ALTER TABLE krea_queue DROP COLUMN worker_out")
    op.execute("ALTER TABLE krea_jobs DROP COLUMN progress")
