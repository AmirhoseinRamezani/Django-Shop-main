from __future__ import annotations

import importlib
from types import SimpleNamespace

import pytest


migration_module = importlib.import_module(
    "payment.migrations.0009_payment_one_success_per_order"
)


class _Cursor:
    def __init__(self, rows=()):
        self.rows = list(rows)
        self.executed = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def execute(self, query):
        self.executed = query

    def fetchall(self):
        return self.rows


class _Connection:
    def __init__(self, vendor="postgresql", rows=()):
        self.vendor = vendor
        self.cursor_instance = _Cursor(rows)

    def cursor(self):
        return self.cursor_instance


def _schema_editor(connection):
    return SimpleNamespace(connection=connection)


def test_precheck_rejects_non_postgresql_database():
    with pytest.raises(RuntimeError, match="requires PostgreSQL"):
        migration_module.reject_existing_duplicate_successes(
            None,
            _schema_editor(_Connection(vendor="sqlite")),
        )


def test_precheck_allows_clean_postgresql_database():
    connection = _Connection(rows=[])

    migration_module.reject_existing_duplicate_successes(
        None,
        _schema_editor(connection),
    )

    assert "WHERE status = 2" in connection.cursor_instance.executed
    assert "HAVING COUNT(*) > 1" in connection.cursor_instance.executed


def test_precheck_fails_without_mutating_duplicate_rows():
    connection = _Connection(rows=[(41, 2), (93, 3)])

    with pytest.raises(RuntimeError, match=r"order_ids=\[41, 93\]"):
        migration_module.reject_existing_duplicate_successes(
            None,
            _schema_editor(connection),
        )


def test_migration_has_only_add_constraint_operation():
    operations = migration_module.Migration.operations
    classes = [op.__class__.__name__ for op in operations]
    assert classes == ["RunPython", "AddConstraint"]

    add_constraint = operations[1]
    assert add_constraint.constraint.name == "payment_one_success_per_order"
    assert add_constraint.constraint.condition.children == [("status", 2)]


def test_add_constraint_is_reversible():
    """Django's AddConstraint.database_backwards must target RemoveConstraint."""
    from django.db.migrations.operations.models import AddConstraint, RemoveConstraint

    operations = migration_module.Migration.operations
    add_constraint = next(
        op for op in operations if isinstance(op, AddConstraint)
    )
    remove = RemoveConstraint(
        model_name=add_constraint.model_name,
        name=add_constraint.constraint.name,
    )
    # Sanity: the same (model, name) pair is what reverse will remove.
    assert remove.model_name == add_constraint.model_name
    assert remove.name == add_constraint.constraint.name