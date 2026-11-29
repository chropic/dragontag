"""Database timestamps follow the project's naive-UTC storage convention."""

from sqlalchemy import DateTime
from sqlmodel import SQLModel

from dragontag.app import models as _models  # noqa: F401 — register table models


def test_all_model_datetime_columns_are_naive():
    datetime_columns = [
        column
        for table in SQLModel.metadata.tables.values()
        for column in table.columns
        if isinstance(column.type, DateTime)
    ]

    assert datetime_columns
    assert all(column.type.timezone is False for column in datetime_columns)
