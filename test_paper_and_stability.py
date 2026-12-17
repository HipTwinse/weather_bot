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


def test_parse_strike_bounds_eu_and_us():
    from polymarket_service import parse_strike_bounds_c

    low, high, mid = parse_strike_bounds_c("22°C")
    assert (low, high, mid) == (21.5, 22.5, 22.0)

    low_f, high_f, mid_f = parse_strike_bounds_c("86-87°F")
    assert 29.5 < low_f < 30.0
    assert 30.0 < mid_f < 30.5
    assert 30.7 < high_f < 31.0

    low_hi, high_hi, _ = parse_strike_bounds_c("70°F or higher")
    assert low_hi is not None and high_hi is None

    low_lo, high_lo, _ = parse_strike_bounds_c("51°F or below")
    assert low_lo is None and high_lo is not None


def test_get_strike_for_temp_positive_and_negative():
    import auto_scanner

    assert auto_scanner.get_strike_for_temp(19.5) == 19
    assert auto_scanner.get_strike_for_temp(19.6) == 20
    assert auto_scanner.get_strike_for_temp(-1.8) == -2
    assert auto_scanner.get_strike_for_temp(-1.3) == -1


def test_observed_daily_max_floor_persists_across_memory_reset(tmp_path, monkeypatch):
    from datetime import datetime
    import auto_scanner

    test_db = tmp_path / "test_obs_max.db"
    monkeypatch.setattr(database, "DB_PATH", test_db)
    database.init_db()
    auto_scanner._OBSERVED_DAILY_MAX.clear()

    dt = datetime(2026, 12, 18, 13, 0)
    assert auto_scanner._update_and_get_observed_daily_max("LEMD", 24.0, dt) == 24.0
    # Похолодало до 23.2 — максимум дня остается 24.0
    assert auto_scanner._update_and_get_observed_daily_max("LEMD", 23.2, dt) == 24.0

    # Симулируем рестарт контейнера (очистка оперативной памяти)
    auto_scanner._OBSERVED_DAILY_MAX.clear()
    assert auto_scanner._update_and_get_observed_daily_max("LEMD", 22.8, dt) == 24.0


def test_estimate_strike_probability_and_kelly_sizing():
    import auto_scanner

    # Центрированный прогноз с плотным консенсусом моделей -> высокая вероятность
    p_good = auto_scanner.estimate_strike_probability(
        target_val=22.0,
        models={"icon_global": 22.0, "ecmwf_hres": 22.1, "gfs_global": 21.9},
        strike_low_c=21.5,
        strike_high_c=22.5,
        rem_hours=1.5,
        observed_max_c=21.0,
        raw_metar="LEMD 181200Z 00000KT CAVOK 21/05 Q1020",
    )
    assert p_good >= 0.65

    # Страйк уже пробит вверх фактическим максимумом -> вероятность 0.01
    p_busted = auto_scanner.estimate_strike_probability(
        target_val=22.0,
        models={"icon_global": 22.0},
        strike_low_c=21.5,
        strike_high_c=22.5,
        rem_hours=1.0,
        observed_max_c=22.6,
        raw_metar="LEMD 181300Z 00000KT CAVOK 22/05 Q1020",
    )
    assert p_busted == 0.01

    # Отрицательный EV отклоняется Келли
    neg_ev = database.calculate_risk_managed_order_size(
        balance=55.0,
        conf_score=85.0,
        price_cents=48.0,
        fair_prob=0.35,
    )
    assert neg_ev["allowed"] is False

    # Положительный EV дает корректный Quarter-Kelly сайз (3%..12% банка)
    pos_ev = database.calculate_risk_managed_order_size(
        balance=55.0,
        conf_score=85.0,
        price_cents=40.0,
        fair_prob=0.75,
    )
    assert pos_ev["allowed"] is True
    assert 3.0 <= pos_ev["risk_pct"] <= 12.0


def test_us_mesoscale_hrrr_nbm_priority_target():
    import auto_scanner

    val, label = auto_scanner._calc_raw_priority_target(
        "KLGA",
        {
            "hrrr_conus": 14.0,
            "nbm_conus": 14.2,
            "gfs_global": 16.5,
            "ecmwf_hres": 16.0,
            "icon_global": 15.8,
        },
        avg_peak=15.3,
        raw_metar="KLGA 181200Z 18008KT BKN040 12/05 Q1015",
    )
    assert "HRRR" in label and "NBM" in label
    assert 14.0 <= val <= 14.5
