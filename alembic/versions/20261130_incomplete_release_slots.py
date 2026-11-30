"""store exact MusicBrainz release slots in health snapshots

Revision ID: 20261130_release_slots
Revises: 20261129_job_track_index
Create Date: 2026-11-30
"""
from alembic import op
from sqlalchemy import inspect

revision = "20261130_release_slots"
down_revision = "20261129_job_track_index"
branch_labels = None
depends_on = None


def upgrade() -> None:
    columns = {
        table: {column["name"] for column in inspect(op.get_bind()).get_columns(table)}
        for table in ("track", "incompletealbum")
    }
    for table, name, ddl in (
        ("track", "mb_release_track_id", "VARCHAR"),
        ("incompletealbum", "release_tracks_json", "JSON NOT NULL DEFAULT '[]'"),
        ("incompletealbum", "inventory_complete", "BOOLEAN NOT NULL DEFAULT 0"),
        ("incompletealbum", "stale", "BOOLEAN NOT NULL DEFAULT 1"),
    ):
        if name not in columns[table]:
            op.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")


def downgrade() -> None:
    columns = {
        table: {column["name"] for column in inspect(op.get_bind()).get_columns(table)}
        for table in ("track", "incompletealbum")
    }
    for table, name in (
        ("incompletealbum", "stale"),
        ("incompletealbum", "inventory_complete"),
        ("incompletealbum", "release_tracks_json"),
        ("track", "mb_release_track_id"),
    ):
        if name in columns[table]:
            op.execute(f"ALTER TABLE {table} DROP COLUMN {name}")
