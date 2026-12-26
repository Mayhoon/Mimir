"""The Krea queue: prompts for the picture generator on the owner's PC.

- krea_jobs: one prompt each, with its settings and, once drawn, the files.
- krea_queue: one row. The start/stop switch, and what the worker on the PC
  last said about itself.

Revision ID: 0005
"""

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

UP = [
    """CREATE TABLE krea_jobs (
        id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        seq         bigint GENERATED ALWAYS AS IDENTITY,
        project_id  uuid NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        batch       text NOT NULL,
        name        text NOT NULL,
        prompt      text NOT NULL,
        width       int NOT NULL,
        height      int NOT NULL,
        seed        bigint NOT NULL,
        count       int NOT NULL,
        init_image  text,
        strength    real,
        pixel_lora  boolean NOT NULL DEFAULT false,
        priority    text NOT NULL DEFAULT 'normal' CHECK (priority IN ('low', 'normal', 'high')),
        status      text NOT NULL DEFAULT 'queued'
                    CHECK (status IN ('queued', 'running', 'done', 'failed', 'cancelled')),
        attempts    int NOT NULL DEFAULT 0,
        created_by  uuid REFERENCES clients(id),
        created_at  timestamptz NOT NULL DEFAULT now(),
        started_at  timestamptz,
        beat_at     timestamptz,
        finished_at timestamptz,
        seconds     real,
        files       text[] NOT NULL DEFAULT '{}',
        error       text
    )""",
    "CREATE INDEX krea_jobs_open ON krea_jobs (seq) WHERE status IN ('queued', 'running')",
    "CREATE INDEX krea_jobs_batch ON krea_jobs (project_id, batch)",
    """CREATE TABLE krea_queue (
        id             boolean PRIMARY KEY DEFAULT true CHECK (id),
        running        boolean NOT NULL DEFAULT false,
        stop_at        timestamptz,
        changed_by     uuid REFERENCES clients(id),
        changed_at     timestamptz NOT NULL DEFAULT now(),
        note           text NOT NULL DEFAULT '',
        worker_host    text,
        worker_note    text NOT NULL DEFAULT '',
        worker_seen_at timestamptz
    )""",
    "INSERT INTO krea_queue DEFAULT VALUES",
]

DOWN = ["DROP TABLE krea_queue", "DROP TABLE krea_jobs"]


def upgrade() -> None:
    for stmt in UP:
        op.execute(stmt)


def downgrade() -> None:
    for stmt in DOWN:
        op.execute(stmt)
