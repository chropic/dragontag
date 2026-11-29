from sqlalchemy import create_engine, text

from dragontag.app.db import _migrate


def test_legacy_job_track_reference_gets_an_index(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
    try:
        with engine.begin() as connection:
            connection.execute(text(
                "CREATE TABLE job (id INTEGER PRIMARY KEY, track_id INTEGER)"
            ))

        _migrate(engine)

        with engine.connect() as connection:
            indexes = connection.execute(text("PRAGMA index_list(job)")).all()
        assert any(row[1] == "ix_job_track_id" for row in indexes)
    finally:
        engine.dispose()
