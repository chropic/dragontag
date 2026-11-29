"""index job track references

Revision ID: 20261129_job_track_index
Revises: 20260809_release_readiness
Create Date: 2026-11-29
"""
from alembic import op

revision = "20261129_job_track_index"
down_revision = "20260809_release_readiness"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE INDEX IF NOT EXISTS ix_job_track_id ON job (track_id)")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_job_track_id")
