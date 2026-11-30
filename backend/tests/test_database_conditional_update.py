from __future__ import annotations

from types import SimpleNamespace

from app.services.database import Database


class Query:
    def __init__(self, rows):
        self.rows = rows
        self.filters = []
        self.selected = None

    def update(self, changes):
        self.changes = changes
        return self

    def eq(self, column, value):
        self.filters.append((column, value))
        return self

    def select(self, columns):
        self.selected = columns
        return self

    def execute(self):
        return SimpleNamespace(data=self.rows)


class Table:
    def __init__(self, query):
        self.query = query

    def update(self, changes):
        return self.query.update(changes)


class Client:
    def __init__(self, rows):
        self.query = Query(rows)
        self.table_name = None

    def table(self, name):
        self.table_name = name
        return Table(self.query)


def database_with_rows(rows):
    db = object.__new__(Database)
    db._client = Client(rows)
    db.init_error = None
    return db


def test_update_if_returns_true_only_for_matching_pending_row():
    db = database_with_rows([{"id": "s1"}])

    changed = db.update_if(
        "signals", "s1", {"approval": "approved"}, {"approval": "pending"})

    assert changed is True
    assert db._client.table_name == "signals"
    assert db._client.query.changes == {"approval": "approved"}
    assert db._client.query.filters == [("id", "s1"), ("approval", "pending")]
    assert db._client.query.selected == "id"


def test_update_if_returns_false_when_no_row_matched():
    db = database_with_rows([])
    assert db.update_if(
        "signals", "s1", {"approval": "rejected"}, {"approval": "pending"}) is False
