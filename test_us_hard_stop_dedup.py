import asyncio
import time
import zoneinfo
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest

import auto_scanner
from auto_scanner import (
    _POSITION_DROP_TRACKER,
    _POSITION_HARD_DROP_TRACKER,
    _calc_raw_priority_target,
    get_priority_target,
    _check_and_execute_auto_sell_impl,
)
from polymarket_service import get_current_outcome_price, parse_markets_orderbook


def test_us_cities_use_gfs_ecmwf_icon_median_and_block_cloudy_ramp():
    """США используют медиану GFS/ECMWF/ICON, а облачный утренний скачок в Майами не разгоняет цель до 31°C."""
    models = {"gfs_global": 28.8, "ecmwf_hres": 29.0, "icon_global": 30.8}
    raw_metar = "METAR KMIA 141553Z 17013G24KT 10SM SCT018 BKN034 BKN250 29/24 A2992"
    val, reason = _calc_raw_priority_target("KMIA", models, 29.5, raw_metar)
    assert val == 29.0
    assert "US Медиана" in reason

    local_dt = datetime(2026, 12, 14, 10, 53, tzinfo=zoneinfo.ZoneInfo("America/New_York"))
    target_val, target_reason = get_priority_target(
        "KMIA",
        models=models,
        avg_peak=29.5,
        raw_metar=raw_metar,
        local_dt=local_dt,
        current_temp=28.5,
        rate_val=2.2,
        heating_cutoff=15.0,
    )
    # Низкая облачность BKN034 блокирует утренний разгон -> цель остается 29.0°C, не 31°C+
    assert target_val == 29.0
    assert "Утренний разгон" not in target_reason


def test_us_fahrenheit_bin_matching_uses_token_id_and_closest_temp():
    """Для американских страйков °F цена ищется сначала по token_id, затем по ближайшей температуре."""
    markets = [
        {"groupItemTitle": "86-87°F", "outcomePrices": '["0.38", "0.62"]', "clobTokenIds": '["tok_86_87", "no1"]'},
        {"groupItemTitle": "88-89°F", "outcomePrices": '["0.04", "0.96"]', "clobTokenIds": '["tok_88_89", "no2"]'},
    ]
    ob = parse_markets_orderbook(markets)
    # По token_id всегда возвращается точная цена выбранного бина
    assert get_current_outcome_price(ob, "31°C", token_id="tok_86_87") == 38.0
    assert get_current_outcome_price(ob, "31°C", token_id="tok_88_89") == 4.0
    # Без token_id выбирается ближайший бин к 31°C (31.4°C ближе чем 30.3°C)
    assert get_current_outcome_price(ob, "31°C") == 4.0


def test_hard_emergency_stop_loss_triggers_on_45pct_drop_after_45s():
    """Жесткий аварийный стоп-лосс (-45%+) срабатывает через 45с даже при ясном небе (CAVOK)."""
    pos_id = 99901
    _POSITION_DROP_TRACKER.pop(pos_id, None)
    _POSITION_HARD_DROP_TRACKER.pop(pos_id, None)

    pos = {
        "id": pos_id,
        "user_id": 123,
        "icao": "LEMD",
        "outcomes": "12°C",
        "entry_price": 22.0,
        "peak_price": 22.0,
        "trailing_active": 0,
        "shares": 6.5,
        "token_id": "tok_madrid_12",
        "is_paper": 1,
        "status": "OPEN",
    }
    city_data = {
        "icao": "LEMD",
        "city_name": "Мадрид",
        "temp_c": 11.0,
        "rate_val": 0.5,  # погода все еще отличная
        "rem_hours_str": "2.0ч",
        "raw_metar": "METAR LEMD 141230Z VRB01KT CAVOK 11/04 Q1030 NOSIG",
        "local_dt": datetime(2026, 12, 14, 13, 30, tzinfo=zoneinfo.ZoneInfo("Europe/Madrid")),
        "orderbook": [{"title": "12°C", "temp": 12.0, "price_cents": 11.0, "token_id": "tok_madrid_12"}],
    }

    async def _run():
        bot = AsyncMock()
        with patch.object(auto_scanner, "get_position_by_id", return_value=pos), \
             patch.object(auto_scanner, "get_user_wallet", return_value=None), \
             patch.object(auto_scanner, "update_position_trailing"), \
             patch.object(auto_scanner, "close_position_with_exit") as mock_close, \
             patch.object(auto_scanner, "get_paper_balance", return_value={"total_equity": 50.0, "free_balance": 50.0, "roi_percent": 0.0}), \
             patch.object(auto_scanner, "record_daily_action"):

            # 1-я проверка (0с): не должно сработать мгновенно (дебаунс 45с)
            res1 = await _check_and_execute_auto_sell_impl(bot, city_data, pos)
            assert res1 is None
            assert mock_close.call_count == 0

            # Эмулируем, что просадка >= 45% держится 46 секунд
            _POSITION_HARD_DROP_TRACKER[pos_id] = time.time() - 46.0
            res2 = await _check_and_execute_auto_sell_impl(bot, city_data, pos)
            assert res2 is not None
            assert "ЖЁСТКИЙ АВАРИЙНЫЙ СТОП-ЛОСС" in res2
            assert mock_close.call_count == 1

    asyncio.run(_run())
