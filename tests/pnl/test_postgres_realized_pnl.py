"""Regression coverage for the realized-only profit guard in issue #402."""

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.core.clock import SimulatedClock
from app.pnl.pnl_engine import PnLEngine
from app.pnl.state_store import PostgresPnLStateStore
from app.pnl.types import TradeEvent
from app.risk.profit_engine import ProfitEngine


MIGRATIONS = Path(__file__).resolve().parents[2] / "migrations"
SCOPE = ("test-tenant", "test-account", "ema20_strategy")


@pytest.fixture
def postgres_dsn(monkeypatch):
    base_dsn = os.getenv("PHOENIX_TEST_POSTGRES_DSN")
    if not base_dsn:
        pytest.skip("Requires an isolated PostgreSQL test database")
    psycopg = pytest.importorskip("psycopg")
    from psycopg import sql
    from psycopg.conninfo import make_conninfo

    schema = sql.Identifier(f"pnl_regression_{uuid4().hex}")
    with psycopg.connect(base_dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        try:
            options = f"-csearch_path={schema.as_string()}"
            monkeypatch.setenv("POSTGRES_CONNECT_OPTIONS", options)
            yield make_conninfo(base_dsn, options=options)
        finally:
            admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema))


def _fill(engine, clock, qty, price, *, symbol="SHORT_CE", fees=0.0):
    engine.on_trade(TradeEvent(*SCOPE, symbol, qty, price, clock.now_utc(), fees))


def _can_enter(engine):
    tenant, account, strategy = SCOPE
    return ProfitEngine(engine).check_order_allowed(
        tenant_id=tenant, broker_account_id=account, strategy_id=strategy
    ).allowed


def test_profit_guard_uses_closed_fills_after_postgres_reload(postgres_dsn, monkeypatch):
    settings = SimpleNamespace(
        enable_profit_checks=True,
        profit_enable_daily_target=True,
        profit_daily_target=5000.0,
        profit_block_new_orders_on_target=True,
    )
    monkeypatch.setattr("app.risk.profit_engine.get_runtime_settings", lambda **_: settings)
    monkeypatch.setattr("app.pnl.pnl_engine.insert_daily_pnl_snapshot", lambda *_: None)
    clock = SimulatedClock(datetime(2026, 11, 27, 6, tzinfo=timezone.utc))
    engine = PnLEngine(PostgresPnLStateStore(dsn=postgres_dsn), clock)
    _fill(engine, clock, -100, 150.0)
    snapshot = engine.get_snapshot(*SCOPE)
    assert snapshot.cash_flow == 15000.0
    assert snapshot.realized_pnl == 0.0
    assert _can_enter(engine)

    # Mark-only writes must preserve both the cash ledger and the opening basis.
    engine.update_unrealized_and_exposure(*SCOPE, 6000.0, 9000.0)
    assert _can_enter(engine)
    engine = PnLEngine(PostgresPnLStateStore(dsn=postgres_dsn), clock)
    snapshot = engine.get_snapshot(*SCOPE)
    assert snapshot.cash_flow == 15000.0
    assert snapshot.realized_pnl == 0.0
    assert snapshot.unrealized_pnl == 6000.0
    assert snapshot.open_positions["SHORT_CE"].qty == -100

    _fill(engine, clock, 40, 125.0, fees=10.0)
    snapshot = engine.get_snapshot(*SCOPE)
    assert snapshot.realized_pnl == 990.0
    assert snapshot.open_positions["SHORT_CE"].qty == -60
    assert _can_enter(engine)

    # A second symbol in the same strategy uses its own opening basis.
    _fill(engine, clock, -100, 100.0, symbol="OTHER_CE")
    _fill(engine, clock, 60, 125.0)
    assert engine.get_snapshot(*SCOPE).realized_pnl == 2490.0
    _fill(engine, clock, 100, 70.0, symbol="OTHER_CE")
    assert engine.get_snapshot(*SCOPE).realized_pnl == 5490.0
    assert not _can_enter(engine)


def test_migration_recovers_legacy_open_basis_and_closed_profit(postgres_dsn, monkeypatch):
    import psycopg

    monkeypatch.setattr("app.pnl.pnl_engine.insert_daily_pnl_snapshot", lambda *_: None)
    with psycopg.connect(postgres_dsn) as db:
        for name in (
            "001_order_submission_outbox.sql",
            "009_internal_position_records.sql",
            "013_runtime_state_tables_ext.sql",
            "016_trades_table.sql",
        ):
            db.execute((MIGRATIONS / name).read_text(encoding="utf-8").replace("public.", ""))
        db.execute("""
            INSERT INTO pnl_snapshots (
                tenant_id, broker_account_id, strategy_id, realized_pnl, session_date
            ) VALUES ('test-tenant', 'test-account', 'ema20_strategy', 16000, '2026-11-27')
        """)
        db.execute("""
            INSERT INTO trades (
                trade_id, tenant_id, broker_account_id, strategy_id, symbol, side, qty,
                price, trade_time, realized_pnl
            ) VALUES
                ('open', 'test-tenant', 'test-account', 'ema20_strategy', 'SHORT_CE',
                 'SELL', 100, 150, '2026-11-27 06:00+00', 0),
                ('prior-close', 'test-tenant', 'test-account', 'ema20_strategy', 'OTHER_CE',
                 'BUY', 100, 125, '2026-11-27 06:00+00', 1000)
        """)
        db.execute("""
            INSERT INTO internal_position_records (
                scope_key, position_id, tenant_id, account_id, strategy_id,
                contract_key, net_qty, avg_open_price, position_state, opened_by_order_id
            ) VALUES ('scope', 'position', 'test-tenant', 'test-account', 'ema20_strategy',
                '(''TEST'', ''2026-12-01'', ''100'', ''CE'', ''INTRADAY'')',
                -100, 150, 'OPEN', 'open')
        """)
        db.execute("""
            INSERT INTO profit_lock_state (
                tenant_id, broker_account_id, last_reset_date, target_reached, peak_total_pnl
            ) VALUES ('test-tenant', 'test-account', '2026-11-27', TRUE, 16000)
        """)
        migration = (MIGRATIONS / "026_realized_pnl_accounting.sql").read_text(encoding="utf-8")
        db.execute(migration)
        assert db.execute("SELECT target_reached, peak_total_pnl FROM profit_lock_state").fetchone() == (False, 0)
        db.execute(migration)

    clock = SimulatedClock(datetime(2026, 11, 27, 6, tzinfo=timezone.utc))
    engine = PnLEngine(PostgresPnLStateStore(dsn=postgres_dsn), clock)
    snapshot = engine.get_snapshot(*SCOPE)
    assert snapshot.cash_flow == 16000.0
    assert snapshot.realized_pnl == 1000.0
    assert snapshot.open_positions["SHORT_CE"].average_price == 150.0

    # Open basis survives a session reset. Today's realized P&L starts fresh.
    clock.advance(timedelta(days=1))
    _fill(engine, clock, 100, 125.0)
    snapshot = engine.get_snapshot(*SCOPE)
    assert snapshot.realized_pnl == 2500.0
    assert snapshot.cash_flow == -12500.0
    assert snapshot.open_positions == {}
