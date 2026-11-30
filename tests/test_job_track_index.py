from sqlalchemy import create_engine, inspect, text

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


def test_legacy_release_inventory_schema_gets_compatibility_columns(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
    try:
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE track (id INTEGER PRIMARY KEY)"))
            connection.execute(text(
                "CREATE TABLE incompletealbum (id INTEGER PRIMARY KEY)"
            ))

        _migrate(engine)

        assert {
            "mb_release_track_id",
        } <= {column["name"] for column in inspect(engine).get_columns("track")}
        assert {
            "release_tracks_json", "inventory_complete", "stale",
        } <= {
            column["name"]
            for column in inspect(engine).get_columns("incompletealbum")
        }
        with engine.connect() as connection:
            connection.execute(text("INSERT INTO incompletealbum DEFAULT VALUES"))
            defaults = connection.execute(text(
                "SELECT release_tracks_json, inventory_complete, stale "
                "FROM incompletealbum"
            )).one()
        assert defaults == ("[]", 0, 1)
    finally:
        engine.dispose()
