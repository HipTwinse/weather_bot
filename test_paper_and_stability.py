import sqlite3
import time
from unittest.mock import patch

import clob_trader
import database


def test_db_wal_mode_enabled(tmp_path, monkeypatch):
    test_db = tmp_path / "test_wal.db"
    monkeypatch.setattr(database, "DB_PATH", test_db)
    database.init_db()
    with sqlite3.connect(test_db) as conn:
        mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
    assert str(mode).lower() == "wal"


def test_clob_proxy_recovers_after_cooldown(monkeypatch):
    monkeypatch.setattr(clob_trader, "_PROXY_DISABLED_BY_FALLBACK", False)
    monkeypatch.setattr(clob_trader, "_PROXY_DISABLED_UNTIL", 0.0)
    monkeypatch.setattr(clob_trader, "_PROXY_SETUP_DONE", True)

    clob_trader._reset_clob_to_direct("test transient failure")
    assert clob_trader._PROXY_DISABLED_BY_FALLBACK is True
    assert clob_trader._PROXY_DISABLED_UNTIL > time.time()

    # Still within cooldown -> stays disabled
    clob_trader.ensure_clob_proxy()
    assert clob_trader._PROXY_DISABLED_BY_FALLBACK is True

    # Simulate cooldown expiry -> re-attempts setup
    monkeypatch.setattr(clob_trader, "_PROXY_DISABLED_UNTIL", time.time() - 1.0)
    with patch("wg_tunnel.ensure_wg_socks_proxy", return_value=""):
        monkeypatch.delenv("POLYMARKET_PROXY", raising=False)
        monkeypatch.delenv("CLOB_PROXY", raising=False)
        clob_trader.ensure_clob_proxy()
    assert clob_trader._PROXY_DISABLED_BY_FALLBACK is False
    assert clob_trader._PROXY_SETUP_DONE is True


def test_paper_sizing_uses_paper_bankroll_not_real_micro_deposit():
    # Real micro-deposit ($1.12) vs paper bankroll ($55.21)
    real_s = database.calculate_risk_managed_order_size(
        balance=1.12,
        conf_score=85.0,
        price_cents=40.0,
        max_portfolio_exposure_pct=0.50,
        open_positions_allocated_usd=1.10,
    )
    assert real_s["allowed"] is False

    paper_s = database.calculate_risk_managed_order_size(
        balance=55.21,
        conf_score=85.0,
        price_cents=40.0,
        max_portfolio_exposure_pct=0.50,
        open_positions_allocated_usd=0.0,
    )
    assert paper_s["allowed"] is True
    assert paper_s["cost_usd"] >= 3.0
