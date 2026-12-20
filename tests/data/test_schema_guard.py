from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.data import schema_guard


def _settings(**overrides):
    base = {
        "control_plane_backend": "postgres",
        "sweep_state_backend": "firestore",
        "schema_check_mode": "warn",
    }
    base.update(overrides)
    return SimpleNamespace(**base)


class _FakeCursor:
    def __init__(self, rows_by_query):
        self._rows_by_query = rows_by_query
        self._rows = []

    def execute(self, sql):
        if "information_schema.columns" in sql:
            key = "columns"
        elif "pg_indexes" in sql:
            key = "indexes"
        else:
            key = "tables"
        self._rows = list(self._rows_by_query.get(key, []))

    def fetchall(self):
        return list(self._rows)

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class _FakeConn:
    def __init__(self, *, tables, indexes, columns):
        self._rows_by_query = {
            "tables": [(name,) for name in tables],
            "indexes": [(name,) for name in indexes],
            "columns": [
                (table, column)
                for table, table_columns in columns.items()
                for column in table_columns
            ],
        }

    def cursor(self):
        return _FakeCursor(self._rows_by_query)

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


def _required_columns():
    return {
        table: set(columns)
        for table, columns in schema_guard._REQUIRED_COLUMNS.items()
    }


def _patch_schema_probe(monkeypatch, *, tables, indexes, columns=None):
    monkeypatch.setattr(schema_guard, "get_control_plane_dsn", lambda _settings: "dsn")
    monkeypatch.setattr(
        schema_guard,
        "connect_with_retry",
        lambda *_args, **_kwargs: _FakeConn(
            tables=tables,
            indexes=indexes,
            columns=columns or _required_columns(),
        ),
    )


def test_schema_guard_warn_mode_does_not_raise_on_connect_error(monkeypatch):
    monkeypatch.setattr(schema_guard, "get_control_plane_dsn", lambda _settings: "dsn")
    monkeypatch.setattr(
        schema_guard,
        "connect_with_retry",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("connect failed")),
    )
    result = schema_guard.check_startup_schema(settings=_settings(), mode="warn")
    assert "broker_accounts" in set(result.missing_tables)


def test_schema_guard_strict_mode_raises_on_connect_error(monkeypatch):
    monkeypatch.setattr(schema_guard, "get_control_plane_dsn", lambda _settings: "dsn")
    monkeypatch.setattr(
        schema_guard,
        "connect_with_retry",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("connect failed")),
    )
    with pytest.raises(RuntimeError, match="Schema guard failed"):
        schema_guard.check_startup_schema(settings=_settings(schema_check_mode="strict"), mode="strict")


def test_schema_guard_reports_missing_strategy_config_candidates(monkeypatch):
    tables = schema_guard._required_tables(_settings()) - {"strategy_config_candidates"}
    indexes = set(schema_guard._REQUIRED_INDEXES) - {
        "idx_strategy_config_candidates_cfg_status",
        "idx_strategy_config_candidates_created_at",
    }
    _patch_schema_probe(monkeypatch, tables=tables, indexes=indexes)

    result = schema_guard.check_startup_schema(settings=_settings(), mode="warn")

    assert "strategy_config_candidates" in result.missing_tables
    assert "idx_strategy_config_candidates_cfg_status" in result.missing_indexes
    assert "idx_strategy_config_candidates_created_at" in result.missing_indexes


def test_schema_guard_reports_missing_kill_switch_block_exits_column(monkeypatch):
    columns = _required_columns()
    columns["kill_switch_state"] = columns["kill_switch_state"] - {"block_exits"}
    _patch_schema_probe(
        monkeypatch,
        tables=schema_guard._required_tables(_settings()),
        indexes=set(schema_guard._REQUIRED_INDEXES),
        columns=columns,
    )

    result = schema_guard.check_startup_schema(settings=_settings(), mode="warn")

    assert "kill_switch_state.block_exits" in result.missing_columns


def test_schema_guard_strict_mode_rejects_missing_kill_switch_block_exits_column(monkeypatch):
    columns = _required_columns()
    columns["kill_switch_state"] = columns["kill_switch_state"] - {"block_exits"}
    _patch_schema_probe(
        monkeypatch,
        tables=schema_guard._required_tables(_settings()),
        indexes=set(schema_guard._REQUIRED_INDEXES),
        columns=columns,
    )

    with pytest.raises(RuntimeError, match="kill_switch_state.block_exits"):
        schema_guard.check_startup_schema(
            settings=_settings(schema_check_mode="strict"),
            mode="strict",
        )


def test_schema_guard_requires_profit_lock_observation_for_postgres(monkeypatch):
    settings = _settings(sweep_state_backend="postgres")
    columns = _required_columns()
    columns["profit_lock_state"].remove("peak_observed")
    _patch_schema_probe(
        monkeypatch, tables=schema_guard._required_tables(settings),
        indexes=set(schema_guard._REQUIRED_INDEXES), columns=columns,
    )
    with pytest.raises(RuntimeError, match=r"profit_lock_state\.peak_observed"):
        schema_guard.check_startup_schema(settings=settings, mode="strict")


def test_schema_guard_strict_mode_requires_execution_mode_revision(monkeypatch):
    columns = _required_columns()
    columns["execution_mode_checkpoints"] = columns["execution_mode_checkpoints"] - {"revision"}
    _patch_schema_probe(
        monkeypatch,
        tables=schema_guard._required_tables(_settings()),
        indexes=set(schema_guard._REQUIRED_INDEXES),
        columns=columns,
    )
    with pytest.raises(RuntimeError, match=r"execution_mode_checkpoints\.revision"):
        schema_guard.check_startup_schema(settings=_settings(), mode="strict")


def test_schema_guard_strict_mode_rejects_missing_strategy_config_candidates(monkeypatch):
    tables = schema_guard._required_tables(_settings()) - {"strategy_config_candidates"}
    indexes = set(schema_guard._REQUIRED_INDEXES)
    _patch_schema_probe(monkeypatch, tables=tables, indexes=indexes)

    with pytest.raises(RuntimeError, match="strategy_config_candidates"):
        schema_guard.check_startup_schema(
            settings=_settings(schema_check_mode="strict"),
            mode="strict",
        )
