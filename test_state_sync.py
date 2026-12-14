import pytest
from state_sync import export_state_payload, import_state_payload
from database import init_db, add_position, get_user_positions, set_trading_mode, record_daily_action, get_daily_actions

def test_export_and_import_state_payload():
    init_db()
    test_uid = 555444333
    set_trading_mode(test_uid, "PAPER")
    
    pos_id = add_position(
        user_id=test_uid,
        icao="LTAC",
        outcomes="21°C",
        target_date="2026-10-13",
        entry_price=63.0,
        shares=2.5,
        token_id="tok12345",
        is_paper=1,
        confidence_score=92.0,
    )
    record_daily_action(test_uid, "SCAN", details={"test": "cloud_sync_ok"})
    
    payload = export_state_payload()
    assert isinstance(payload, str)
    assert len(payload) > 50
    
    count = import_state_payload(payload)
    assert count > 0
    
    positions = get_user_positions(test_uid)
    matching = next((p for p in positions if p["icao"] == "LTAC" and p["outcomes"] == "21°C"), None)
    assert matching is not None
    assert matching["entry_price"] == 63.0
    assert matching["confidence_score"] == 92.0
    assert matching["is_paper"] == 1

    actions = get_daily_actions(user_id=test_uid)
    assert any(a["action_type"] == "SCAN" for a in actions)

    # Очистка тестовых данных
    import sqlite3
    from database import DB_PATH
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("DELETE FROM user_positions WHERE user_id = ?", (test_uid,))
        conn.execute("DELETE FROM daily_actions_log WHERE user_id = ?", (test_uid,))
        conn.execute("DELETE FROM user_wallets WHERE user_id = ?", (test_uid,))
        conn.commit()


def test_export_state_payload_preserves_daily_actions_over_heavy_dynamics(tmp_path, monkeypatch):
    import sqlite3
    import database
    import state_sync

    tmp_db = tmp_path / "test_state.db"
    monkeypatch.setattr(database, "DB_PATH", tmp_db)
    monkeypatch.setattr(state_sync, "DB_PATH", tmp_db)

    init_db()
    test_uid = 555444334
    set_trading_mode(test_uid, "REAL")
    record_daily_action(
        test_uid,
        "BUY_REAL",
        "RKSI",
        "9°C",
        43.0,
        {"amount_usd": 2.15, "shares": 5.0, "metar_lag_sec": 12.0, "metar_source": "tgftp"},
    )
    with sqlite3.connect(tmp_db) as conn:
        for idx in range(45):
            conn.execute(
                """
                INSERT INTO city_daily_dynamics (target_date, time_str, icao, temp_c, rate_str, rate_val, peak_str, raw_metar)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "2099-01-01",
                    f"10:{idx:02d}",
                    "TEST",
                    10.0 + idx * 0.1,
                    "+0.5°C/h",
                    0.5,
                    "12.0°C",
                    f"METAR TEST 140030Z AUTO 23010KT 9999 FEW040 SCT100 BKN200 10/05 Q1021 RMK EXTRA_PADDING_{idx}_" + ("X" * 60),
                ),
            )
        conn.commit()

    payload = export_state_payload()
    assert len(payload) <= 3500

    with sqlite3.connect(tmp_db) as conn:
        conn.execute("DELETE FROM daily_actions_log WHERE user_id = ?", (test_uid,))
        conn.commit()

    import_state_payload(payload)
    actions = get_daily_actions(user_id=test_uid)
    assert any(a["action_type"] == "BUY_REAL" and a["icao"] == "RKSI" for a in actions)

