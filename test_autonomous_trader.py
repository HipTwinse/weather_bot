"""
Тесты полноценного автономного торгового робота:
1. Расчет рейтинга уверенности кандидатов (calculate_candidate_confidence).
2. Разделение сделок на Реальные и Бумажные (get_user_positions_split).
3. Переключение режимов торговли (REAL <-> PAPER).
4. Расчет детальной статистики и винрейта (get_trading_stats).
5. Автосинхронизация кошелька и апгрейд бумажных сделок в реальные.
"""

import asyncio
import os
import sqlite3
import unittest.mock as mock
from datetime import datetime
import pytest

from auto_scanner import calculate_candidate_confidence
from database import (
    DB_PATH,
    add_position,
    delete_position,
    get_user_positions,
    get_user_positions_split,
    get_trading_mode,
    set_trading_mode,
    close_position_with_exit,
    get_trading_stats,
    save_user_wallet,
    delete_user_wallet,
)


def test_calculate_candidate_confidence_scoring():
    # 1. Сильный консенсус моделей, идеальная цена (35 центов), утро
    models = {
        "icon_global": 22.1,
        "gfs_global": 22.3,
        "ecmwf_hres": 22.0,
    }
    raw_metar = "EGLC 120800Z 24008KT CAVOK 17/10 Q1018"
    score, label, reasons = calculate_candidate_confidence(
        icao="EGLC",
        models=models,
        raw_metar=raw_metar,
        target_strike=22,
        cand_price_cents=35.0,
        rate_val=0.6,
        local_hour=9,
    )
    assert score >= 75.0
    assert "ВЫСОКАЯ УВЕРЕННОСТЬ" in label
    assert any("Консенсус моделей" in r for r in reasons)
    assert any("Оптимальный диапазон" in r for r in reasons)

    # 2. Блокирующий дождь -> резкий штраф к уверенности
    rain_metar = "EGLC 120800Z 24008KT +RA BKN008 15/14 Q1018"
    score_rain, label_rain, reasons_rain = calculate_candidate_confidence(
        icao="EGLC",
        models=models,
        raw_metar=rain_metar,
        target_strike=22,
        cand_price_cents=35.0,
        rate_val=0.1,
        local_hour=11,
    )
    assert score_rain < 50.0
    assert "СКИП" in label_rain
    assert any("осадки" in r.lower() for r in reasons_rain)


def test_trading_mode_switch():
    test_uid = 888123001
    delete_user_wallet(test_uid)

    # Проверяем переключение
    set_trading_mode(test_uid, "REAL")
    assert get_trading_mode(test_uid) == "REAL"

    set_trading_mode(test_uid, "PAPER")
    assert get_trading_mode(test_uid) == "PAPER"


def test_user_positions_split_and_stats():
    test_uid = 888123002
    delete_user_wallet(test_uid)

    # Очищаем старые тестовые позиции
    with sqlite3.connect(DB_PATH) as conn:
        conn.cursor().execute("DELETE FROM user_positions WHERE user_id = ?", (test_uid,))
        conn.commit()

    # 1. Добавляем реальную сделку
    id_real = add_position(
        user_id=test_uid,
        icao="EGLC",
        outcomes="22°C",
        target_date="2026-10-12",
        entry_price=35.0,
        shares=3.1,
        token_id="tok_real_1",
        is_paper=0,
        confidence_score=85.0,
    )

    # 2. Добавляем бумажную сделку
    id_paper = add_position(
        user_id=test_uid,
        icao="LIMC",
        outcomes="24°C",
        target_date="2026-10-12",
        entry_price=28.0,
        shares=3.8,
        token_id="tok_paper_1",
        is_paper=1,
        confidence_score=78.0,
    )

    real_list, paper_list = get_user_positions_split(test_uid)
    assert len(real_list) == 1
    assert real_list[0]["id"] == id_real
    assert real_list[0]["is_paper"] == 0

    assert len(paper_list) == 1
    assert paper_list[0]["id"] == id_paper
    assert paper_list[0]["is_paper"] == 1

    # 3. Закрываем реальную сделку в плюс (Тейк-профит)
    close_position_with_exit(id_real, exit_price=60.0, exit_reason="Тейк-профит разгона")

    # 4. Закрываем бумажную сделку в минус (Инвалидация)
    close_position_with_exit(id_paper, exit_price=15.0, exit_reason="Энтальпийный замок")

    # 5. Проверяем расчет статистики
    stats = get_trading_stats(test_uid)
    assert stats["real"]["total"] == 1
    assert stats["real"]["wins"] == 1
    assert stats["real"]["losses"] == 0
    assert stats["real"]["winrate"] == 100.0
    assert stats["real"]["total_pnl_usd"] > 0

    assert stats["paper"]["total"] == 1
    assert stats["paper"]["wins"] == 0
    assert stats["paper"]["losses"] == 1
    assert stats["paper"]["winrate"] == 0.0

    assert len(stats["recent_trades"]) == 2

    # Очистка
    with sqlite3.connect(DB_PATH) as conn:
        conn.cursor().execute("DELETE FROM user_positions WHERE user_id = ?", (test_uid,))
        conn.commit()


def test_wallet_sync_upgrades_paper_to_real():
    from handlers import sync_user_polymarket_positions

    test_uid = 888123003
    save_user_wallet(test_uid, "dummy_key", "0x1111111111111111111111111111111111111111", "0x2222222222222222222222222222222222222222")

    # Создаем бумажную позицию по EGLC 20°C
    with sqlite3.connect(DB_PATH) as conn:
        conn.cursor().execute("DELETE FROM user_positions WHERE user_id = ?", (test_uid,))
        conn.commit()

    pos_id = add_position(
        user_id=test_uid,
        icao="EGLC",
        outcomes="20°C",
        target_date="2026-10-12",
        entry_price=30.0,
        shares=3.0,
        token_id="tok_mock_20",
        is_paper=1,
    )

    real_pos, paper_pos = get_user_positions_split(test_uid)
    assert len(real_pos) == 0
    assert len(paper_pos) == 1

    # Симулируем ответ от data-api.polymarket.com/v2/positions, будто на кошельке обнаружена купленная позиция
    fake_v2_payload = {
        "data": [
            {
                "title": "Will London highest temperature be 20°C on October 12?",
                "current_size": 5.0,
                "redeemable": False,
                "status": "OPEN",
                "end_date": "2026-10-12",
                "avg_price": 0.32,
                "token_id": "tok_mock_20",
            }
        ],
        "pagination": {"limit": 500, "offset": 0, "has_more": False, "next_cursor": None},
    }

    async def run_sync():
        with mock.patch("aiohttp.ClientSession.get") as mock_get:
            mock_resp = mock.AsyncMock()
            mock_resp.status = 200
            mock_resp.json = mock.AsyncMock(return_value=fake_v2_payload)
            mock_get.return_value.__aenter__.return_value = mock_resp

            await sync_user_polymarket_positions(test_uid)
            called_url = mock_get.call_args[0][0]
            assert "/v2/positions" in called_url

    asyncio.run(run_sync())

    # Проверяем: сделка должна стать РЕАЛЬНОЙ (is_paper = 0), объем обновлен до 5.0
    real_pos_after, paper_pos_after = get_user_positions_split(test_uid)
    assert len(real_pos_after) == 1
    assert len(paper_pos_after) == 0
    assert real_pos_after[0]["id"] == pos_id
    assert real_pos_after[0]["shares"] == 5.0
    assert real_pos_after[0]["is_paper"] == 0

    # Очистка
    delete_user_wallet(test_uid)
    with sqlite3.connect(DB_PATH) as conn:
        conn.cursor().execute("DELETE FROM user_positions WHERE user_id = ?", (test_uid,))
        conn.commit()


def test_query_onchain_token_balance_v2_fallback():
    from clob_trader import query_onchain_token_balance

    fake_resp = mock.MagicMock()
    fake_resp.status_code = 200
    fake_resp.json.return_value = {
        "data": [{"token_id": "12345", "current_size": 7.25}],
        "pagination": {"limit": 500, "offset": 0, "has_more": False, "next_cursor": None},
    }

    with mock.patch("clob_trader.requests.post", side_effect=RuntimeError("rpc down")), \
         mock.patch("clob_trader.requests.get", return_value=fake_resp) as mock_get:
        bal = query_onchain_token_balance("0x1111111111111111111111111111111111111111", "12345")

    assert bal == 7.25
    assert "/v2/positions" in mock_get.call_args[0][0]


def test_auto_scanner_supervisor_and_monitor_cancellation():
    import auto_scanner
    import main

    async def scenario():
        # 1. Отмена auto_scanner_supervisor должна отменять вложенную задачу run_auto_scanner
        scanner_started = asyncio.Event()
        scanner_cancelled = False

        async def fake_scanner(_bot):
            nonlocal scanner_cancelled
            scanner_started.set()
            try:
                await asyncio.get_running_loop().create_future()
            except asyncio.CancelledError:
                scanner_cancelled = True
                raise

        with mock.patch.object(main, "run_auto_scanner", side_effect=fake_scanner):
            sup_task = asyncio.create_task(main.auto_scanner_supervisor(mock.MagicMock()))
            await asyncio.wait_for(scanner_started.wait(), timeout=2.0)
            sup_task.cancel()
            await asyncio.wait_for(sup_task, timeout=2.0)

        assert scanner_cancelled is True

        # 2. Отмена run_auto_scanner должна отменять дочернюю задачу run_position_monitor
        monitor_started = asyncio.Event()
        monitor_cancelled = False

        async def fake_monitor(_bot):
            nonlocal monitor_cancelled
            monitor_started.set()
            try:
                await asyncio.get_running_loop().create_future()
            except asyncio.CancelledError:
                monitor_cancelled = True
                raise

        with mock.patch.object(auto_scanner, "run_position_monitor", side_effect=fake_monitor), \
             mock.patch.object(auto_scanner, "get_current_digest_slot", return_value=None), \
             mock.patch.object(auto_scanner, "get_next_sleep_seconds", return_value=(60.0, datetime.now(), "13:07")):
            run_task = asyncio.create_task(auto_scanner.run_auto_scanner(mock.MagicMock()))
            await asyncio.wait_for(monitor_started.wait(), timeout=2.0)
            await asyncio.sleep(0.05)
            run_task.cancel()
            try:
                await asyncio.wait_for(run_task, timeout=2.0)
            except asyncio.CancelledError:
                pass

        assert monitor_cancelled is True

    asyncio.run(scenario())


def test_clob_proxy_disabled_by_default():
    import clob_trader

    assert clob_trader.DEFAULT_CLOB_PROXY == ""
    with mock.patch.dict(os.environ, {}, clear=False):
        os.environ.pop("POLYMARKET_PROXY", None)
        os.environ.pop("CLOB_PROXY", None)
        clob_trader._PROXY_SETUP_DONE = False
        clob_trader.ensure_clob_proxy()
        assert clob_trader._PROXY_SETUP_DONE is True


def test_openmeteo_429_large_retry_after_does_not_sleep():
    import openmeteo_service

    openmeteo_service.clear_forecast_cache()
    openmeteo_service.clear_model_updates_cache()

    resp_429 = mock.MagicMock()
    resp_429.status_code = 429
    resp_429.headers = {"Retry-After": "3600"}

    with mock.patch("openmeteo_service.requests.get", return_value=resp_429), \
         mock.patch("openmeteo_service.time.sleep") as mock_sleep:
        res = openmeteo_service.fetch_openmeteo_forecast(
            51.5, 0.05, "Europe/London", "2026-12-12", use_cache=False
        )

    assert isinstance(res, dict)
    mock_sleep.assert_not_called()
    openmeteo_service.clear_forecast_cache()


def test_clob_connectivity_auto_fallback_from_broken_proxy():
    import httpx
    import clob_trader
    from py_clob_client_v2.http_helpers import helpers as _clob_helpers

    broken_client = mock.MagicMock()
    broken_client.get.side_effect = RuntimeError("Invalid username/password")

    direct_geo = mock.MagicMock()
    direct_geo.status_code = 200
    direct_geo.json.return_value = {"blocked": False, "country": "SG", "region": "01"}

    direct_ok = mock.MagicMock()
    direct_ok.status_code = 200

    direct_client = mock.MagicMock()
    direct_client.get.side_effect = [direct_geo, direct_ok]

    orig_client = _clob_helpers._http_client
    orig_done = clob_trader._PROXY_SETUP_DONE
    orig_disabled = clob_trader._PROXY_DISABLED_BY_FALLBACK
    orig_cache = dict(clob_trader._CLOB_CONN_CACHE)

    try:
        clob_trader._PROXY_SETUP_DONE = True
        clob_trader._PROXY_DISABLED_BY_FALLBACK = False
        _clob_helpers._http_client = broken_client

        with mock.patch.dict(os.environ, {"POLYMARKET_PROXY": "socks5://bad:bad@127.0.0.1:6641"}), \
             mock.patch.object(httpx, "Client", return_value=direct_client):
            res = clob_trader.check_clob_connectivity(force=True)

        assert res["via_proxy"] is False
        assert res["clob_ok"] is True
        assert res["geoblocked"] is False
        assert res["country"] == "SG"
        assert res.get("fallback_from_broken_proxy") is True
        assert clob_trader._PROXY_DISABLED_BY_FALLBACK is True
    finally:
        _clob_helpers._http_client = orig_client
        clob_trader._PROXY_SETUP_DONE = orig_done
        clob_trader._PROXY_DISABLED_BY_FALLBACK = orig_disabled
        clob_trader._CLOB_CONN_CACHE.clear()
        clob_trader._CLOB_CONN_CACHE.update(orig_cache)
