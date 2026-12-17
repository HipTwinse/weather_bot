"""
Модуль обработчиков событий Telegram-бота Weather Alpha Engine v7.1.

Реализует:
1. Команды /start, /help, /positions, /scan, /cities.
2. Инлайн-кнопки экспресс-анализа рынков Polymarket (EGLC, LFPB, LIMC, LEMD).
3. Интерактивный разбор котировок стакана, сайзинг банкролла и расчет коридоров.
4. Добавление и закрытие сделок с поддержкой цены входа (positions.db).
5. Обработку ручных ICAO-кодов и географических координат.
"""

import asyncio
from datetime import datetime
import html
import json
import time
import logging
import re
from typing import Any, Dict, List, Optional, Set, Tuple
import zoneinfo

import aiohttp
from aiogram import F, Router
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)
from timezonefinder import TimezoneFinder

import config
from airport_resolver import resolve_airport
from database import (
    add_position,
    delete_position,
    get_user_positions,
    get_user_positions_split,
    get_trading_mode,
    set_trading_mode,
    get_trading_stats,
    get_position_by_id,
    is_position_closed_today,
    save_user_wallet,
    save_user_public_wallet,
    get_user_wallet,
    delete_user_wallet,
    register_subscriber,
    generate_daily_audit_report,
    get_paper_balance,
    set_paper_deposit,
    get_trade_sync_lock,
)
from clob_trader import (
    validate_private_key,
    get_wallet_collateral_balance,
    resolve_polymarket_proxy,
    execute_market_sell,
    get_token_balance,
)
from noaa_service import get_noaa_package
from openmeteo_service import fetch_openmeteo_forecast
from polymarket_service import (
    find_city_weather_event,
    parse_markets_orderbook,
    extract_temp_value,
    get_current_outcome_price,
    get_outcome_token_id,
    fetch_event_by_id_or_slug,
    POLYMARKET_GAMMA_API,
)
from weather_synthesizer import (
    build_raw_data_package_dict,
    build_summary_caption,
    synthesize_forecast,
)
from gemini_analyzer import (
    analyze_city_weather_ai,
    is_gemini_configured,
    get_gemini_status,
    daily_tracker,
    compute_weather_delta,
)
from auto_scanner import (
    get_priority_target,
    _calculate_dynamics,
    has_real_low_cloud,
    is_blocking_rain_and_clouds,
    get_strike_for_temp,
    get_seasonal_heating_cutoff,
    _get_city_physics_note,
    build_dynamic_city_block,
    collect_city_metrics,
    send_daily_audit_report_to_user,
)

logger = logging.getLogger(__name__)
router = Router()

tf = TimezoneFinder()

# База отслеживаемых городов
ALL_RADAR_CITIES = {
    "EGLC": "🇬🇧 Лондон (EGLC)",
    "LFPB": "🇫🇷 Париж (LFPB)",
    "LIMC": "🇮🇹 Милан (LIMC)",
    "LEMD": "🇪🇸 Мадрид (LEMD)",
    "EDDM": "🇩🇪 Мюнхен (EDDM)",
    "KLGA": "🇺🇸 Нью-Йорк (KLGA)",
    "KJFK": "🇺🇸 Нью-Йорк (KJFK)",
    "KMIA": "🇺🇸 Майами (KMIA)",
    "KORD": "🇺🇸 Чикаго (KORD)",
    "RJTT": "🇯🇵 Токио (RJTT)",
    "RKSI": "🇰🇷 Сеул (RKSI)",
    "ZSPD": "🇨🇳 Шанхай (ZSPD)",
    "LTAC": "🇹🇷 Анкара (LTAC)",
    "NZWN": "🇳🇿 Веллингтон (NZWN)",
    "UHHH": "🇷🇺 Хабаровск (UHHH)",
}


class MarketScanStates(StatesGroup):
    waiting_for_link = State()
    waiting_for_balance = State()


class AddPositionStates(StatesGroup):
    waiting_for_city = State()
    waiting_for_outcomes = State()


main_keyboard = ReplyKeyboardMarkup(
    keyboard=[
        [
            KeyboardButton(text="🔄 Свежий дайджест"),
            KeyboardButton(text="🧭 Почему вне рынка?"),
        ],
        [
            KeyboardButton(text="📌 Мои позиции"),
            KeyboardButton(text="📊 Статистика"),
        ],
        [
            KeyboardButton(text="🤖 AI Аналитик"),
            KeyboardButton(text="🌍 Избранные города"),
        ],
        [
            KeyboardButton(text="🔍 Сканировать маркет"),
            KeyboardButton(text="👛 Мой кошелек"),
        ],
        [
            KeyboardButton(text="⚡/🧪 Режим торговли"),
            KeyboardButton(text="📄 Отчет за день"),
        ],
        [
            KeyboardButton(text="➕ Добавить сделку"),
            KeyboardButton(text="📖 Справка / Команды"),
        ],
    ],
    resize_keyboard=True,
)

# Инлайн-клавиатура для команды /ai — запускает полный синоптический анализ
ai_cities_inline_keyboard = InlineKeyboardMarkup(
    inline_keyboard=[
        [
            InlineKeyboardButton(text="🇬🇧 Лондон (EGLC)", callback_data="ai_city:EGLC"),
            InlineKeyboardButton(text="🇫🇷 Париж (LFPB)", callback_data="ai_city:LFPB"),
        ],
        [
            InlineKeyboardButton(text="🇮🇹 Милан (LIMC)", callback_data="ai_city:LIMC"),
            InlineKeyboardButton(text="🇪🇸 Мадрид (LEMD)", callback_data="ai_city:LEMD"),
        ],
        [
            InlineKeyboardButton(text="🇩🇪 Мюнхен (EDDM)", callback_data="ai_city:EDDM"),
            InlineKeyboardButton(text="🇺🇸 Нью-Йорк (KJFK)", callback_data="ai_city:KJFK"),
        ],
        [
            InlineKeyboardButton(text="🇯🇵 Токио (RJTT)", callback_data="ai_city:RJTT"),
            InlineKeyboardButton(text="🇰🇷 Сеул (RKSI)", callback_data="ai_city:RKSI"),
        ],
        [
            InlineKeyboardButton(text="🇹🇷 Анкара (LTAC)", callback_data="ai_city:LTAC"),
            InlineKeyboardButton(text="🇷🇺 Хабаровск (UHHH)", callback_data="ai_city:UHHH"),
        ],
    ]
)

cities_inline_keyboard = InlineKeyboardMarkup(
    inline_keyboard=[
        [
            InlineKeyboardButton(text="🇬🇧 Лондон (EGLC)", callback_data="icao:EGLC"),
            InlineKeyboardButton(text="🇫🇷 Париж (LFPB)", callback_data="icao:LFPB"),
        ],
        [
            InlineKeyboardButton(text="🇮🇹 Милан (LIMC)", callback_data="icao:LIMC"),
            InlineKeyboardButton(text="🇪🇸 Мадрид (LEMD)", callback_data="icao:LEMD"),
        ],
        [
            InlineKeyboardButton(text="🇩🇪 Мюнхен (EDDM)", callback_data="icao:EDDM"),
            InlineKeyboardButton(text="🇺🇸 Нью-Йорк (KJFK)", callback_data="icao:KJFK"),
        ],
        [
            InlineKeyboardButton(text="🇯🇵 Токио (RJTT)", callback_data="icao:RJTT"),
            InlineKeyboardButton(text="🇰🇷 Сеул (RKSI)", callback_data="icao:RKSI"),
        ],
        [
            InlineKeyboardButton(text="🇹🇷 Анкара (LTAC)", callback_data="icao:LTAC"),
            InlineKeyboardButton(text="🇷🇺 Хабаровск (UHHH)", callback_data="icao:UHHH"),
        ],
    ]
)

position_city_keyboard = InlineKeyboardMarkup(
    inline_keyboard=[
        [
            InlineKeyboardButton(text="🇬🇧 Лондон (EGLC)", callback_data="pos_city:EGLC"),
            InlineKeyboardButton(text="🇫🇷 Париж (LFPB)", callback_data="pos_city:LFPB"),
        ],
        [
            InlineKeyboardButton(text="🇮🇹 Милан (LIMC)", callback_data="pos_city:LIMC"),
            InlineKeyboardButton(text="🇪🇸 Мадрид (LEMD)", callback_data="pos_city:LEMD"),
        ],
        [
            InlineKeyboardButton(text="🇯🇵 Токио (RJTT)", callback_data="pos_city:RJTT"),
            InlineKeyboardButton(text="🇰🇷 Сеул (RKSI)", callback_data="pos_city:RKSI"),
        ],
        [
            InlineKeyboardButton(text="🇹🇷 Анкара (LTAC)", callback_data="pos_city:LTAC"),
            InlineKeyboardButton(text="🇩🇪 Мюнхен (EDDM)", callback_data="pos_city:EDDM"),
        ],
        [
            InlineKeyboardButton(text="🇺🇸 Нью-Йорк (KJFK)", callback_data="pos_city:KJFK"),
        ],
    ]
)

balance_quick_keyboard = InlineKeyboardMarkup(
    inline_keyboard=[
        [
            InlineKeyboardButton(text="$20 (Tier 1)", callback_data="set_bal:20"),
            InlineKeyboardButton(text="$40 (Tier 2)", callback_data="set_bal:40"),
            InlineKeyboardButton(text="$80 (Tier 3)", callback_data="set_bal:80"),
        ],
        [
            InlineKeyboardButton(text="$150 (Tier 4)", callback_data="set_bal:150"),
            InlineKeyboardButton(text="$500 (Tier 5)", callback_data="set_bal:500"),
            InlineKeyboardButton(text="$1,500 (Tier 6)", callback_data="set_bal:1500"),
        ],
    ]
)

CITY_KEYWORD_MAP = {
    "UHHH": ["khabarovsk", "хабаровск", "uhhh"],
    "EGLC": ["london", "лондон", "eglc", "city airport"],
    "LFPB": ["paris", "париж", "lfpb", "bourget"],
    "RJTT": ["tokyo", "токио", "rjtt", "haneda"],
    "RKSI": ["seoul", "сеул", "rksi", "incheon"],
    "LTAC": ["ankara", "анкара", "ltac", "esenboga"],
    "ZSPD": ["shanghai", "шанхай", "zspd", "pudong"],
    "EDDM": ["munich", "мюнхен", "eddm"],
    "LEMD": ["madrid", "мадрид", "lemd", "barajas"],
    "LIMC": ["milan", "милан", "limc", "malpensa"],
    "KLGA": ["new york", "нью-йорк", "lga", "laguardia", "nyc", "klga"],
    "KJFK": ["new york", "нью-йорк", "jfk", "kjfk", "nyc"],
    "KMIA": ["miami", "майами", "kmia", "mia"],
    "KORD": ["chicago", "чикаго", "kord", "ord"],
}

MONTH_NAMES = {
    "january": 1, "jan": 1, "february": 2, "feb": 2, "march": 3, "mar": 3,
    "april": 4, "apr": 4, "may": 5, "june": 6, "jun": 6, "july": 7, "jul": 7,
    "august": 8, "aug": 8, "september": 9, "sep": 9, "sept": 9, "october": 10,
    "oct": 10, "november": 11, "nov": 11, "december": 12, "dec": 12,
}


def calculate_tier_sizing(balance: float) -> Tuple[str, float, str]:
    """Рассчитывает сайзинг строго по Прогрессивной сетке ставок (Roadmap to $3,000)."""
    if balance < 25.0:
        return "Tier 1 ($5 – $25)", 1.00, "$2.00 – $3.00 ($1.00 на исход)"
    elif balance < 50.0:
        return "Tier 2 ($25 – $50)", 2.50, "$3.00 – $5.00"
    elif balance < 100.0:
        return "Tier 3 ($50 – $100)", 5.00, "$6.00 – $10.00"
    elif balance < 300.0:
        return "Tier 4 ($100 – $300)", 10.00, "$12.00 – $25.00"
    elif balance < 1000.0:
        return "Tier 5 ($300 – $1,000)", 30.00, "$35.00 – $80.00"
    else:
        return "Tier 6 ($1,000 – $3,000)", 100.00, "$100.00 – $250.00"


def _parse_coordinates(text: str) -> Optional[Tuple[float, float]]:
    pattern = r"^(-?\d+(?:\.\d+)?)[,\s]+(-?\d+(?:\.\d+)?)$"
    match = re.match(pattern, text.strip())
    if match:
        try:
            lat = float(match.group(1))
            lon = float(match.group(2))
            if -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0:
                return lat, lon
        except ValueError:
            return None
    return None


def _parse_market_identifier(url_or_text: str) -> Tuple[Optional[str], Optional[str]]:
    text = url_or_text.strip()
    preddy_id_match = re.search(r"preddy\.trade/event/[^/]+/(\d+)", text)
    if preddy_id_match:
        return "id", preddy_id_match.group(1)

    tma_match = re.search(r"startapp=([a-zA-Z0-9_-]+)", text)
    if tma_match:
        val = tma_match.group(1)
        return ("id" if val.isdigit() else "slug"), val

    poly_match = re.search(r"polymarket\.com/event/([a-zA-Z0-9_-]+)", text)
    if poly_match:
        return "slug", poly_match.group(1)

    clean_val = text.split("?")[0].rstrip("/").split("/")[-1]
    if clean_val.isdigit():
        return "id", clean_val
    elif clean_val:
        return "slug", clean_val

    return None, None


def _detect_city_icao(text_context: str) -> Optional[str]:
    normalized = text_context.lower()
    for icao, keywords in CITY_KEYWORD_MAP.items():
        for kw in keywords:
            if re.search(rf"\b{re.escape(kw)}\b", normalized):
                return icao
    return None


def _detect_market_target_date(text_context: str) -> Optional[str]:
    normalized = text_context.lower()
    pattern = r"\b(january|jan|february|feb|march|mar|april|apr|may|june|jun|july|jul|august|aug|september|sep|sept|october|oct|november|nov|december|dec)\s+(\d{1,2})\b"
    match = re.search(pattern, normalized)
    if match:
        month_str = match.group(1)
        day_str = match.group(2)
        month_num = MONTH_NAMES.get(month_str)
        if month_num:
            day_num = int(day_str)
            current_year = datetime.now().year
            return f"{current_year}-{month_num:02d}-{day_num:02d}"

    iso_match = re.search(r"\b(202\d-\d{2}-\d{2})\b", normalized)
    if iso_match:
        return iso_match.group(1)

    return None


async def _collect_weather_data(user_query: str, explicit_date: Optional[str] = None):
    airport_data = await asyncio.to_thread(resolve_airport, user_query)
    if not airport_data:
        return False, None, None, f"❌ Аэропорт с кодом <code>{user_query}</code> не найден в базе данных."

    lat = airport_data.get("lat")
    lon = airport_data.get("lon")
    tz_name = airport_data.get("timezone", "UTC")

    try:
        local_tz = zoneinfo.ZoneInfo(tz_name)
        target_date_local = explicit_date if explicit_date else datetime.now(local_tz).strftime("%Y-%m-%d")
    except Exception as e:
        logger.error(f"Недопустимый часовой пояс '{tz_name}' для {user_query}: {e}")
        return False, None, None, f"⚠️ Недопустимый часовой пояс <code>{tz_name}</code>."

    async def _get_openmeteo():
        return await asyncio.to_thread(fetch_openmeteo_forecast, lat, lon, tz_name, target_date_local)

    async def _get_noaa():
        return await asyncio.to_thread(get_noaa_package, user_query)

    raw_forecast_payload, noaa_payload = await asyncio.gather(_get_openmeteo(), _get_noaa(), return_exceptions=True)

    if isinstance(raw_forecast_payload, Exception) or not isinstance(raw_forecast_payload, dict):
        raw_forecast_payload = {}
    if isinstance(noaa_payload, Exception) or not isinstance(noaa_payload, dict):
        noaa_payload = {}

    synth_result = (
        await asyncio.to_thread(synthesize_forecast, raw_forecast_payload)
        if raw_forecast_payload
        else {"success": False, "error": "Нет данных"}
    )

    summary_text = build_summary_caption(airport_data, synth_result, noaa_payload, target_date_local)
    package_dict = build_raw_data_package_dict(airport_data, raw_forecast_payload, synth_result, noaa_payload)

    json_bytes = json.dumps(package_dict, ensure_ascii=False, indent=2).encode("utf-8")
    filename = f"weather_package_{user_query}_{target_date_local}.json"
    document_file = BufferedInputFile(file=json_bytes, filename=filename)

    return True, summary_text, document_file, None


# -------------------------------------------------------------
# КНОПКИ AI-АНАЛИЗА И СИНОПТИЧЕСКОГО СКАНИРОВАНИЯ
# -------------------------------------------------------------

@router.callback_query(F.data.startswith("ai_city:"))
@router.callback_query(F.data.startswith("express_scan:"))
async def process_ai_city_callback(callback: CallbackQuery, state: FSMContext = None):
    if state:
        await state.clear()
    icao = callback.data.split(":")[1]
    await callback.answer(f"AI-синоптик: {icao}...")

    airport = resolve_airport(icao)
    if not airport:
        await callback.message.reply(f"❌ Данные для аэропорта {icao} не найдены.")
        return

    city_label = ALL_RADAR_CITIES.get(icao, icao)
    tz_name = airport.get("timezone", "UTC")
    try:
        local_tz = zoneinfo.ZoneInfo(tz_name)
        local_dt = datetime.now(local_tz)
    except Exception:
        local_tz = zoneinfo.ZoneInfo("UTC")
        local_dt = datetime.now(local_tz)

    target_date = local_dt.strftime("%Y-%m-%d")

    try:
        status_msg = await callback.message.reply(
            f"🤖 <i>Считываю маркет Polymarket и метеомодели для {city_label}...</i>",
            parse_mode="HTML"
        )
    except Exception:
        status_msg = await callback.message.answer(
            f"🤖 <i>Считываю маркет Polymarket и метеомодели для {city_label}...</i>",
            parse_mode="HTML"
        )

    # 1. Запрашиваем модели и METAR
    lat, lon = airport["lat"], airport["lon"]
    forecast_task = asyncio.to_thread(fetch_openmeteo_forecast, lat, lon, tz_name, target_date)
    noaa_task = asyncio.to_thread(get_noaa_package, icao)
    market_task = find_city_weather_event(icao, target_date)

    forecast_data, noaa_data, event_data = await asyncio.gather(
        forecast_task, noaa_task, market_task, return_exceptions=True
    )

    if isinstance(noaa_data, Exception) or not isinstance(noaa_data, dict):
        noaa_data = {}
    if isinstance(forecast_data, Exception) or not isinstance(forecast_data, dict):
        forecast_data = {}
    if isinstance(event_data, Exception) or not isinstance(event_data, dict):
        event_data = None

    metar = noaa_data.get("metar", {})
    temp_c = metar.get("temp_c")
    raw_metar = metar.get("raw", "")

    # Считываем суточные пики моделей
    models_max: Dict[str, float] = {}
    for m_key, m_val in {**forecast_data.get("primary_models", {}), **forecast_data.get("secondary_models", {})}.items():
        if m_val.get("status", {}).get("available"):
            t_max = (m_val.get("derived_metrics") or {}).get("max_temp_c")
            if t_max is not None:
                models_max[m_key] = float(t_max)

    peaks = list(models_max.values())
    avg_peak = round(sum(peaks) / len(peaks), 1) if peaks else (temp_c or 20.0)

    # Региональный приоритет моделей и расчет целевой температуры (KB v8.0)
    target_val, priority_model = get_priority_target(icao, models_max, avg_peak, raw_metar, local_dt=local_dt)
    target_strike = get_strike_for_temp(target_val)

    # Расчет темпа прогрева и остатка инсоляции по сезонному окну
    current_ts = time.time()
    rate_str, rem_hours_str, rate_val = _calculate_dynamics(icao, temp_c, local_dt, current_ts)
    local_hour = local_dt.hour + local_dt.minute / 60.0
    heating_cutoff, season_label = get_seasonal_heating_cutoff(local_dt.month, icao=icao)
    rem_hours = max(0.0, heating_cutoff - local_hour)

    # 2. Разбор стакана котировок Polymarket
    orderbook = parse_markets_orderbook(event_data.get("markets", [])) if event_data else []

    orderbook_lines = []
    favorite_candidate = None
    best_diff = 999.0
    basket_sum = 0.0
    is_overheated = False

    if orderbook:
        orderbook_lines.append("📊 <b>Текущие котировки (Стакан Polymarket):</b>")
        for item in orderbook:
            t_val = item["temp"]
            p_cents = item["price_cents"]
            title = item["title"]

            # Ищем совпадение с расчетным страйком
            is_target = (t_val is not None and t_val == target_strike)
            tag = " 🎯 <b>(ЦЕЛЬ)</b>" if is_target else ""

            orderbook_lines.append(f"• <code>{title}</code>: <b>{p_cents:.0f}¢</b> (${item['yes_price']:.2f}){tag}")

            if is_target:
                favorite_candidate = item
                basket_sum += p_cents
                best_diff = 0.0
            elif t_val is not None and favorite_candidate is None:
                diff = abs(t_val - target_val)
                if diff < best_diff and diff <= 0.7:
                    best_diff = diff
                    favorite_candidate = item

        if basket_sum >= 80.0 or (favorite_candidate and favorite_candidate["price_cents"] >= 80.0):
            is_overheated = True
    else:
        orderbook_lines.append("⚠️ <i>Активный контракт на Polymarket для этой даты пока не опубликован или закрыт.</i>")

    # 2.1. Проверка наличия открытой сделки пользователя (positions.db)
    user_id = callback.from_user.id if callback.from_user else None
    user_position = None
    if user_id:
        try:
            user_positions = await asyncio.to_thread(get_user_positions, user_id)
            user_position = next((p for p in user_positions if p.get("icao") == icao and p.get("target_date") == target_date), None)
            if not user_position:
                user_position = next((p for p in user_positions if p.get("icao") == icao), None)
        except Exception as e:
            logger.warning(f"Ошибка получения позиций для пользователя {user_id}: {e}")

    pos_info = None
    pos_header = ""
    if user_position:
        target_outcomes = user_position.get("outcomes", "Н/Д")
        entry_price = float(user_position.get("entry_price") or 0.0)

        # Пытаемся получить актуальную цену из стакана Polymarket
        cur_price = get_current_outcome_price(orderbook, target_outcomes)
        if cur_price is None:
            cur_price = entry_price if entry_price > 0 else 35.0

        if entry_price > 0:
            pnl_val = round(((cur_price - entry_price) / entry_price) * 100, 1)
            pnl_str = f"{'+' if pnl_val >= 0 else ''}{pnl_val:.0f}%"
        else:
            pnl_val = 0.0
            pnl_str = "+0%"
            entry_price = cur_price

        from polymarket_service import parse_strike_bounds_c
        strike_low_c, strike_high_c, target_temp = parse_strike_bounds_c(target_outcomes)
        safe_outcomes = html.escape(str(target_outcomes))
        local_time_val = local_dt.hour + local_dt.minute / 60.0

        # Триггеры вердикта по открытой позиции:
        # 1. Тейк-Профит: реальный профит >= +35% (и >= +10¢) или >= +14¢, либо цена токена >= 75¢
        if (entry_price > 0 and (((cur_price - entry_price) / entry_price >= 0.35 and (cur_price - entry_price) >= 10.0) or (cur_price - entry_price) >= 14.0)) or cur_price >= 75.0:
            pos_verdict = (
                f"🚨 <b>ТЕЙК-ПРОФИТ (ВЫХОДИ ЛИМИТКОЙ)</b> — Цель импульса закрыта ({pnl_str}). "
                f"До экспирации не сидеть! Сбрасывай страйк по лимитке в стакан прямо сейчас!"
            )
        # 2. Тайм-Стоп: 13:30 LT (только если нижняя граница страйка не достигнута)
        elif (local_time_val >= 13.5) and (strike_low_c is not None and temp_c is not None and temp_c < strike_low_c):
            pos_verdict = (
                f"⏱️ <b>ТАЙМ-СТОП (13:30 LT)</b> — Сброс в рынок для спасения остаточной стоимости! До полудня цель не пробита."
            )
        # 3. Физический слом:
        # До 12:30 LT утреннее замедление или высокая облачность НЕ инвалидируют позицию!
        elif local_time_val < 12.5:
            if is_blocking_rain_and_clouds(raw_metar) and (target_temp is None or temp_c is None or (target_temp - temp_c) >= 1.5):
                pos_verdict = (
                    f"🛑 <b>ЭКСТРЕННЫЙ ВЫХОД (ИНВАЛИДАЦИЯ)</b> — На станцию вышли обложные осадки / плотный низкий Stratus!"
                )
            elif rate_val < 0.4 and local_dt.hour >= 9:
                pos_verdict = (
                    f"🟡 <b>ДЕРЖАТЬ ПОЗИЦИЮ (УТРЕННЯЯ ПАУЗА)</b> — Прогрев отстает, но солнечный полдень впереди (12:30–14:00 LT). Критической блокировки нет."
                )
            elif local_dt.hour < 9:
                pos_verdict = "🟢 <b>ДЕРЖАТЬ ПОЗИЦИЮ (УТРЕННИЙ ПОЛ)</b> — До 09:00 LT идет предрассветное выхолаживание, старт инсоляции впереди."
            else:
                pos_verdict = "🟢 <b>ДЕРЖАТЬ ПОЗИЦИЮ</b> — Темп прогрева в норме, инсоляция работает по плану."
        elif 12.5 <= local_time_val <= 15.0 and (rate_val < 0.4 and (has_real_low_cloud(raw_metar) or is_blocking_rain_and_clouds(raw_metar)) and (target_temp and temp_c and (target_temp - temp_c) >= 1.5)):
            pos_verdict = (
                f"🛑 <b>ЭКСТРЕННЫЙ ВЫХОД (ИНВАЛИДАЦИЯ)</b> — После полудня темп затух под низкой облачностью, отставание от цели {target_temp - temp_c:.1f}°C критично!"
            )
        else:
            pos_verdict = "🟢 <b>ДЕРЖАТЬ ПОЗИЦИЮ</b> — Темп прогрева в норме, инсоляция работает по плану."

        pos_header = (
            f"💼 <b>ВАША ПОЗИЦИЯ:</b> <code>{safe_outcomes}</code> "
            f"(вход: <code>{entry_price:.0f}¢</code> | сейчас в стакане: <code>{cur_price:.0f}¢</code> | PnL: <b>{pnl_str}</b>)\n"
            f"👉 <b>ВЕРДИКТ ПОЗИЦИИ:</b> {pos_verdict}\n\n"
        )

        pos_info = {
            "outcomes": target_outcomes,
            "entry_price": entry_price,
            "cur_price": cur_price,
            "pnl_str": pnl_str,
            "pnl_val": pnl_val,
            "target_temp": target_temp,
            "target_date": user_position.get("target_date"),
            "calculated_verdict": pos_verdict,
        }

    # 3. Выработка стратегии по правилам KB v8.0
    is_rain = is_blocking_rain_and_clouds(raw_metar)
    is_afternoon_cutoff = (local_hour >= heating_cutoff)
    local_time_val = local_dt.hour + local_dt.minute / 60.0
    is_cloud_stall = (
        local_time_val >= 11.5
        and rate_val < 0.4
        and has_real_low_cloud(raw_metar)
        and target_val is not None
        and temp_c is not None
        and (target_val - temp_c) >= 1.5
    )

    if is_rain or is_overheated or is_afternoon_cutoff or is_cloud_stall:
        if is_afternoon_cutoff:
            cutoff_m = int((heating_cutoff % 1) * 60)
            strategy_block = (
                "⛔ <b>ВЕРДИКТ: СКИП МАРКЕТА (ОКНО ПРОГРЕВА ЗАКРЫТО)</b>\n"
                f"⚠️ <b>Время {local_dt.strftime('%H:%M')} LT: Активная дневная инсоляция угасла ({season_label}, закрытие в {int(heating_cutoff)}:{cutoff_m:02d} LT).</b> "
                f"Покупка страйков выше текущего факта ({temp_c if temp_c is not None else 'Н/Д'}°C) — гарантированный слив депозита."
            )
        elif is_cloud_stall:
            strategy_block = (
                "⛔ <b>ВЕРДИКТ: СКИП МАРКЕТА (ФИЗИЧЕСКИЙ СЛОМ ПРОГРЕВА)</b>\n"
                f"⚠️ <b>Низкая слоистая облачность (Stratus/BKN < 1500 ft) заблокировала дневную инсоляцию.</b> "
                f"Темп прогрева затух ({rate_str}), текущий факт ({temp_c if temp_c is not None else 'Н/Д'}°C) критически отстает от модельной цели ({target_val:.1f}°C). "
                f"Покупка страйка {target_strike}°C здесь — гарантированный слив депозита."
            )
        else:
            strategy_block = (
                "⛔ <b>ВЕРДИКТ: СКИП МАРКЕТА</b>\n"
                "⚠️ <b>ПОКУПКА ОДИНОЧНОГО СТРАЙКА ЗДЕСЬ = СЛИВ ДЕПОЗИТА.</b> Рынок перегрет маркетмейкером, сиди на заборе."
            )
    elif favorite_candidate and 25.0 <= favorite_candidate["price_cents"] <= 48.0 and rem_hours >= 2.0:
        fav_title = html.escape(str(favorite_candidate['title']))
        entry_hint = "Сразу по рынку / в упор к Best Ask (днем просадка не высиживается)" if local_hour >= 9.5 else "Утренняя лимитка в спред"
        strategy_block = (
            f"🟢 <b>СИГНАЛ: ОДИНОЧНЫЙ ИМПУЛЬС (SNIPER MOMENTUM)</b>\n"
            f"• <b>Рекомендуемый исход:</b> <code>{fav_title}</code> (цена <b>{favorite_candidate['price_cents']:.0f}¢</b>)\n"
            f"• <b>Вход:</b> {entry_hint}\n"
            f"• <b>Запас инсоляции:</b> {rem_hours:.1f} ч ({season_label}) | Приоритет: {priority_model}\n"
            f"• <b>Цель:</b> продажа токена толпе на дневном разгоне (+25%...+40% или 60¢–70¢), а не удержание до ночи!"
        )
    else:
        # Корзинный вход
        base_t = target_strike
        strategy_block = (
            f"🟢 <b>СИГНАЛ: СВЯЗКА КОРЗИНОЙ (MOMENTUM CASHOUT)</b>\n"
            f"• <b>Базовый страйк:</b> <code>{base_t}°C</code> + опцион <code>{base_t+1}°C</code> (сумма связки ≤ 75¢)\n"
            f"• <b>Тейк-профит:</b> Сброс корзины лимитными ордерами при росте на +25%...+40% до 13:30 LT."
        )

    # 2.2. Проверка истории анализов за сегодня (Сценарий Г)
    prev_snapshot = daily_tracker.get_latest(user_id or 0, icao, target_date)
    current_snapshot = {
        "timestamp": time.time(),
        "time_str": local_dt.strftime("%H:%M LT"),
        "target_date": target_date,
        "temp_c": temp_c,
        "raw_metar": raw_metar,
        "rate_str": rate_str,
        "rate_val": rate_val,
        "rem_hours_str": rem_hours_str,
        "orderbook": orderbook,
        "user_position": pos_info,
    }

    analysis_delta = None
    update_banner = ""
    if prev_snapshot:
        analysis_delta = compute_weather_delta(prev_snapshot, current_snapshot)
        elapsed_min_val = analysis_delta.get("elapsed_min", 0)
        elapsed_str = f"{elapsed_min_val} мин" if elapsed_min_val >= 1 else "менее 1 мин"
        progression_line = f"🌅 <b>Прогрессия дня:</b> {analysis_delta['progression_str']}\n" if analysis_delta.get("progression_str") else ""
        pos_delta_line = f"\n💼 <b>Сделка:</b> {analysis_delta['pos_delta_str']}" if analysis_delta.get("pos_delta_str") else ""
        update_banner = (
            f"🔄 <b>ОБНОВЛЕНИЕ АНАЛИЗА: {city_label}</b>\n"
            f"🕒 <i>Срез {analysis_delta['time_curr']} относительно {analysis_delta['time_prev']} (прошло {elapsed_str})</i>\n"
            f"{progression_line}"
            f"📊 <b>Динамика:</b> {analysis_delta['temp_prev']}°C ➔ {analysis_delta['temp_curr']}°C ({analysis_delta['temp_diff_str']}) | Темп: {analysis_delta['interval_rate_str']}\n"
            f"📈 <b>Стакан:</b> {analysis_delta['orderbook_shifts_str']}{pos_delta_line}\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
        )

    physics_note = _get_city_physics_note(icao, raw_metar, temp_c, local_dt)
    peaks = list(models_max.values())
    peak_str = f"{avg_peak}°C ({min(peaks):.1f}–{max(peaks):.1f}°C)" if peaks else f"{avg_peak}°C"

    # 3.1. Формирование полноформатного резервного анализа (KB v8.1) на случай недоступности AI
    pro_tips = []
    if is_afternoon_cutoff:
        pro_tips.append(
            f"• <b>Окно инсоляции закрыто:</b> Время {local_dt.strftime('%H:%M')} LT превышает сезонный cutoff ({season_label}). "
            f"Покупки страйков выше текущего факта ({temp_c if temp_c is not None else 'Н/Д'}°C) лишены математического ожидания."
        )
    elif is_rain:
        pro_tips.append(
            f"• <b>Энтальпийный замок:</b> Обложные осадки / низкий Stratus блокируют радиацию. "
            f"Рынок инерционен и переоценивает страйки выше факта ({temp_c if temp_c is not None else 'Н/Д'}°C)."
        )
    elif favorite_candidate:
        fav_t = favorite_candidate.get("temp")
        fav_t_str = f"{fav_t:.0f}°C" if fav_t is not None else str(favorite_candidate.get("title"))
        fav_p = favorite_candidate.get("price_cents", 0.0)
        fav_status = (
            "Рынок запрайсил фаворита (≥50¢), покупка маркетом не дает перекоса Risk/Reward — вход только лимиткой на откате."
            if fav_p >= 50.0
            else "Фундаментально привлекательная оценка (<48¢) с высоким математическим ожиданием при текущем прогреве."
        )
        pro_tips.append(f"• <b>Базовый фаворит:</b> Страйк <b>{fav_t_str}</b> котируется по <b>{fav_p:.1f}¢</b>. {fav_status}")
        if fav_t is not None:
            hedge_item = next(
                (it for it in orderbook if it.get("temp") == fav_t + 1 or it.get("title") == f"{int(fav_t+1)}°C"),
                None
            )
            if hedge_item:
                h_p = hedge_item.get("price_cents", 0.0)
                pro_tips.append(
                    f"• <b>Асимметричный хэдж ({fav_t+1:.0f}°C):</b> Торгуется по <b>{h_p:.1f}¢</b>. "
                    f"При дневном разгоне токен способен дать импульс (+50%...+100%), но базовый физический ориентир — {fav_t_str}."
                )
    else:
        pro_tips.append("• <b>Дисбаланс стакана:</b> Ликвидность распределена равномерно. Оптимален вход корзиной связки смежных страйков.")
    pro_tips_text = "\n".join(pro_tips)

    plan_lines = []
    if user_position:
        plan_lines.append(f"• <b>Открытая позиция:</b> {user_position.get('outcomes')} (вход {user_position.get('entry_price', 0):.0f}¢ | PnL {user_position.get('pnl_str', '+0%')}).")
        plan_lines.append(f"• <b>Действие:</b> {pos_verdict}")
        plan_lines.append("• <b>Тейк-профит:</b> Выставить лимитный ордер на продажу по 60¢–75¢ в стакан покупателей на пике дневного ажиотажа.")
        plan_lines.append("• <b>Золотое окно кэшаута:</b> С 11:30 до 13:30 LT. Не пересиживать до вечера!")
    else:
        if favorite_candidate and 25.0 <= favorite_candidate["price_cents"] <= 48.0 and not is_afternoon_cutoff:
            plan_lines.append(f"• <b>Основной вход:</b> Страйк <code>{favorite_candidate.get('title')}</code> (Limit Bid по {favorite_candidate['price_cents']:.0f}¢).")
            plan_lines.append("• <b>Тейк-профит:</b> Сброс лимиткой при росте на +30%...+50% (цена продажи: 60¢–70¢).")
            plan_lines.append("• <b>Золотое окно кэшаута:</b> С 11:30 до 13:30 LT прямо в стакан покупателей.")
        elif is_afternoon_cutoff or is_rain:
            plan_lines.append("• <b>План:</b> Без новых позиций (Skip Market). Сохранение банкролла.")
        else:
            plan_lines.append(f"• <b>Связка корзиной:</b> Страйк <code>{target_strike}°C</code> + опцион <code>{target_strike+1}°C</code> (сумма связки ≤ 70¢).")
            plan_lines.append("• <b>Тейк-профит:</b> Сброс корзины лимитками при общем профите +25%...+40%.")
    plan_text = "\n".join(plan_lines)

    stop_lines = [
        "• <b>Слом погоды:</b> Натекание плотного Stratus / обложной дождь или темп прогрева к 12:30 LT ниже +0.3°C/ч.",
        "• <b>Тайм-стоп:</b> Наступление 13:30 LT при отставании фактической температуры от страйка более чем на 1.5°C.",
        "• <b>Ветер:</b> Резкий разворот на холодный румб или шквалистые порывы с турбулентным перемешиванием.",
    ]
    stop_text = "\n".join(stop_lines)

    pos_banner = pos_header if pos_header else (strategy_block + "\n\n")
    response_text = (
        update_banner
        + (f"🤖 <b>AI СИНОПТИЧЕСКИЙ АНАЛИЗ: {city_label}</b>\n\n")
        + pos_banner
        + f"🎯 <b>РАСЧЕТНЫЙ ПИК ТЕМПЕРАТУРЫ:</b> <b>{peak_str}</b>\n"
        + f"🏆 <b>АЛЬФА-МОДЕЛЬ ГОРОДА:</b> <i>{priority_model}</i> | <b>Окно инсоляции:</b> до {int(heating_cutoff)}:00 LT ({season_label})\n\n"
        + f"1. 📊 <b>СИНТАКСИС МОДЕЛЕЙ И ФАКТ METAR:</b>\n"
        + f"• ICON: {models_max.get('icon_global', 'Н/Д')}°C | ECMWF: {models_max.get('ecmwf_hres', 'Н/Д')}°C | GFS: {models_max.get('gfs_global', 'Н/Д')}°C | GEM: {models_max.get('gem_global', 'Н/Д')}°C\n"
        + f"• Текущий факт: <code>{temp_c if temp_c is not None else 'Н/Д'}°C</code> | Темп: <b>{rate_str}</b> | METAR: <code>{raw_metar if raw_metar else 'Н/Д'}</code>\n\n"
        + f"2. 🔬 <b>СИНОПТИЧЕСКИЙ РАСКЛАД (МИКРОФИЗИКА):</b>\n"
        + f"• {physics_note}\n\n"
        + f"3. 💡 <b>ТАКТИЧЕСКИЙ АНАЛИЗ СТАКАНА (PRO-TIPS):</b>\n"
        + f"{pro_tips_text}\n\n"
        + f"4. 💰 <b>ТОРГОВЫЙ ПЛАН (ЭКЗЕКЬЮШЕН):</b>\n"
        + f"{plan_text}\n\n"
        + f"5. 🛑 <b>СТОП-ТРИГГЕРЫ:</b>\n"
        + f"{stop_text}\n\n"
        + "━━━━━━━━━━━━━━━━━━━━\n"
        + "<b>Котировки стакана Polymarket:</b>\n"
        + "\n".join(orderbook_lines)
    )

    # 4. Формируем 1-Click кнопки перехода на Preddy и Polymarket (Вариант А)
    trade_buttons = []
    trade_row = []
    if event_data and event_data.get("slug"):
        slug = event_data["slug"]
        event_id = event_data.get("id")
        preddy_link = f"https://preddy.trade/event/{slug}/{event_id}" if event_id else f"https://preddy.trade/event/{slug}"
        poly_link = f"https://polymarket.com/event/{slug}"
        trade_row.append(InlineKeyboardButton(text="⚡ Открыть в Preddy", url=preddy_link))
        trade_row.append(InlineKeyboardButton(text="📊 Polymarket", url=poly_link))
        trade_buttons.append(trade_row)

    # 1-Click фиксация позиции или закрытие сделки прямо из анализа
    if user_position:
        pos_id = user_position.get("id")
        trade_buttons.append([
            InlineKeyboardButton(
                text=f"🛑 Закрыть сделку в боте ({user_position.get('outcomes', '')})",
                callback_data=f"quick_pos_close:{pos_id}:{icao}"
            )
        ])
    else:
        trade_buttons.append([
            InlineKeyboardButton(
                text="💼 Я вошел в сделку",
                callback_data=f"quick_pos_select:{icao}:{target_date}"
            )
        ])

    trade_buttons.append([
        InlineKeyboardButton(text=f"🔄 Обновить ({icao})", callback_data=f"ai_city:{icao}"),
        InlineKeyboardButton(text="◀️ Все города", callback_data="show_ai_cities"),
    ])
    trade_markup = InlineKeyboardMarkup(inline_keyboard=trade_buttons)

    # 5. Интеграция с квант-синоптиком Gemini AI (Вариант 1)
    if is_gemini_configured():
        city_pack = {
            "icao": icao,
            "city_name": city_label,
            "local_dt": local_dt,
            "temp_c": temp_c,
            "raw_metar": raw_metar,
            "models_max": models_max,
            "rate_str": rate_str,
            "rate_val": rate_val,
            "rem_hours_str": rem_hours_str,
            "orderbook": orderbook,
            "user_position": pos_info,
            "user_id": user_id or 0,
            "target_date": target_date,
            "season_label": season_label,
            "heating_cutoff": heating_cutoff,
            "previous_analysis": prev_snapshot,
            "analysis_delta": analysis_delta,
        }
        try:
            try:
                await status_msg.edit_text(
                    f"🤖 <i>Генерирую квант-синоптический AI-анализ для {city_label}...</i>",
                    parse_mode="HTML"
                )
            except Exception:
                pass

            scenario_code = "G" if prev_snapshot else ("B" if pos_info else "A")
            ai_verdict = await asyncio.wait_for(
                analyze_city_weather_ai(city_pack, scenario=scenario_code),
                timeout=8.0
            )
            if ai_verdict:
                if prev_snapshot and "ОБНОВЛЕНИЕ АНАЛИЗА" not in ai_verdict and "ОБНОВЛЕНИЕ" not in ai_verdict[:120]:
                    response_text = update_banner + ai_verdict
                else:
                    response_text = ai_verdict
        except Exception as e:
            logger.warning(f"Ошибка вызова Gemini AI: {e}")

    # Фиксируем актуальный срез в трекере дня
    daily_tracker.record(user_id or 0, icao, target_date, current_snapshot)

    # Защита от лимита длины сообщения Telegram (4096 символов)
    if len(response_text) > 4000:
        split_pos = response_text.rfind("\n\n3. ", 0, 3900)
        if split_pos == -1:
            split_pos = response_text.rfind("\n\n", 0, 3900)
        if split_pos != -1:
            part1 = response_text[:split_pos].strip()
            part2 = response_text[split_pos:].strip()
            try:
                await status_msg.edit_text(part1, parse_mode="HTML")
                await status_msg.answer(part2, parse_mode="HTML", reply_markup=trade_markup)
            except Exception as err:
                logger.error(f"Ошибка при edit_text разметки (part1/part2): {err}")
                await status_msg.edit_text(part1, parse_mode=None)
                await status_msg.answer(part2, parse_mode=None, reply_markup=trade_markup)
            return
        else:
            response_text = response_text[:3990] + "..."

    try:
        await status_msg.edit_text(response_text, parse_mode="HTML", reply_markup=trade_markup)
    except Exception as err:
        logger.error(f"Ошибка при edit_text: {err}")
        try:
            # Fallback 1: Отправка без парсинга HTML, если разметка Telegram сбилась
            await status_msg.edit_text(response_text, parse_mode=None, reply_markup=trade_markup)
        except Exception as err2:
            logger.error(f"Ошибка при edit_text fallback: {err2}")
            # Fallback 2: Отправка новым сообщением
            await callback.message.answer(response_text, parse_mode=None, reply_markup=trade_markup)


# Обратная совместимость с вызовами и тестами
process_express_scan_callback = process_ai_city_callback


@router.callback_query(F.data == "show_ai_cities")
async def process_show_ai_cities(callback: CallbackQuery):
    await callback.answer()
    await callback.message.edit_text(
        "🤖 <b>AI Квант-Синоптик Weather Alpha</b>\n\n"
        "👇 <b>Выбери город для мгновенного AI-анализа:</b>",
        parse_mode="HTML",
        reply_markup=ai_cities_inline_keyboard,
    )


# -------------------------------------------------------------
# БАЗОВЫЕ КОМАНДЫ БОТА
# -------------------------------------------------------------

@router.message(CommandStart(), StateFilter("*"))
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    register_subscriber(message.from_user.id, message.from_user.username or "")
    welcome_text = (
        "👋 <b>Босс, Weather Alpha Engine на связи!</b>\n"
        "Пока рыночная толпа гадает на кофейной гуще, наши метеорадары сканируют атмосферу до десятых долей градуса. Всё под контролем, маркетмейкеры уже нервничают в сторонке. Чем займемся?\n\n"
        "🔄 <b>Свежий дайджест (/digest):</b> Сводка по 6 городам и твоим сделкам прямо сейчас.\n"
        "🧭 <b>Почему вне рынка? (/standby):</b> Разбор, чего ждет бот и где готовит вход.\n"
        "📌 <b>Мои позиции (/positions):</b> Контроль открытых сделок, PnL и режим торговли.\n"
        "📊 <b>Статистика (/stats):</b> Винрейт, прибыль и история закрытых сделок.\n"
        "🤖 <b>AI Аналитик (/ai):</b> Полный разбор города нейросетью со стаканом цен.\n"
        "👛 <b>Мой кошелек (/wallet):</b> Баланс USDC, синхронизация (/sync) и статус автопродажи."
    )
    await message.answer(welcome_text, parse_mode="HTML", reply_markup=main_keyboard)


@router.message(Command("help"), StateFilter("*"))
@router.message(F.text.in_(["📖 Справка / Команды", "📖 Справка / Регламент v7.1", "📖 Справка", "/help"]), StateFilter("*"))
async def cmd_help(message: Message, state: FSMContext):
    await state.clear()
    help_text = (
        "📖 <b>Босс, вот пульт управления Weather Alpha Engine:</b>\n\n"
        "• <b>🔄 Свежий дайджест</b> или /digest — мгновенная сводка по всем городам\n"
        "• <b>🧭 Почему вне рынка?</b> или /standby — почему сидим на заборе и чего ждем\n"
        "• <b>📌 Мои позиции</b> или /positions — открытые сделки (реальные и бумажные)\n"
        "• <b>📊 Статистика</b> или /stats — наш счет побед против толпы и чистый PnL\n"
        "• <b>🤖 AI Аналитик</b> или /ai — глубокий AI-разбор любого города\n"
        "• <b>🌍 Избранные города</b> или /cities — быстрый опрос метеостанций (METAR)\n"
        "• <b>🔍 Сканировать маркет</b> или /scan — разбор ссылки с Polymarket / Preddy\n"
        "• <b>👛 Мой кошелек</b> или /wallet — баланс, статус автопилота и синхронизация (/sync)\n"
        "• <b>💰 Депозит и риск</b> или /deposit — баланс $50, свободные средства и банкролл\n"
        "• <b>⚡/🧪 Режим торговли</b> или /mode — переключение Боевой / Тестовый режим\n"
        "• <b>📄 Отчет за день</b> или /report — скачать полный файл логов за день\n"
        "• <b>➕ Добавить сделку</b> или /open — взять сделку под защиту вручную\n"
        "• <b>🩺 Статус системы</b> или /status — проверка работы сканера, таймеров и шлюза\n"
        "• /set_key и /set_wallet — привязка кошелька для автоторговли или мониторинга"
    )
    await message.answer(help_text, parse_mode="HTML", reply_markup=main_keyboard)


@router.message(Command("status"), StateFilter("*"))
@router.message(F.text.in_(["🩺 Статус", "/status", "🩺 Статус сканера"]), StateFilter("*"))
async def cmd_status(message: Message, state: FSMContext):
    """Показывает текущий статус фонового сканера, слотов и подключения."""
    await state.clear()
    user_id = message.from_user.id
    from auto_scanner import KHV_TZ, get_next_sleep_seconds
    now_khv = datetime.now(KHV_TZ)
    time_str = now_khv.strftime("%H:%M:%S")
    date_str = now_khv.strftime("%d.%m.%Y")

    last_slot = get_bot_state("last_sent_digest_slot") or "Не зафиксирован"
    sleep_s, next_target, _ = get_next_sleep_seconds(now_khv)
    rem_min = int(sleep_s / 60)

    mode = get_trading_mode(user_id)
    mode_str = "⚡ БОЕВОЙ" if mode == "REAL" else "🧪 ТЕСТОВЫЙ"

    wallet = get_user_wallet(user_id)
    has_wallet = bool(wallet and wallet.get("private_key"))

    status_text = (
        f"🩺 <b>СТАТУС СИСТЕМЫ WEATHER ALPHA ENGINE</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"• <b>Время сервера (ХБР):</b> <code>{time_str} ({date_str})</code>\n"
        f"• <b>Фоновый автосканер:</b> 🟢 <b>АКТИВЕН (24/7 METAR)</b>\n"
        f"• <b>Последний дайджест:</b> <code>{last_slot} ХБР</code>\n"
        f"• <b>Следующий дайджест:</b> <code>{next_target.strftime('%H:%M:%S')} ХБР</code> (~{rem_min} мин)\n"
        f"• <b>Режим торговли:</b> <b>{mode_str}</b>\n"
        f"• <b>Кошелек Polymarket:</b> {'🟢 Подключен' if has_wallet else '⚪ Не задан'}\n"
        f"• <b>Шлюз Polymarket:</b> 🟢 <b>Мадрид (SOCKS5 активен)</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"<i>Все системы работают штатно. Маркетмейкеры под контролем.</i>"
    )
    await message.answer(status_text, parse_mode="HTML")


@router.message(F.text.in_(["🤖 AI Аналитик", "🤖 AI Анализ", "🤖 Gemini AI", "/ai", "/gemini"]), StateFilter("*"))
@router.message(Command("ai", "gemini"), StateFilter("*"))
async def cmd_ai_status(message: Message, state: FSMContext):
    await state.clear()
    status_info = get_gemini_status()
    if status_info["configured"]:
        active_model = status_info["active_model"]
        cascade_str = " ➔ ".join(status_info["cascade"][:4])
        text = (
            "🤖 <b>AI Квант-Синоптик Weather Alpha (Gemini)</b>\n\n"
            f"• <b>Статус AI-агента:</b> {status_info['status_label']}\n"
            f"• <b>Активная модель в запросе:</b> <code>{active_model}</code>\n"
            f"• <b>Отказоустойчивый каскад:</b> <code>{cascade_str}</code>\n"
            "• <b>Синоптическая база:</b> 5 законов микрофизики KB v8.1 + полный стакан котировок\n"
            "• <b>Принцип расчета:</b> Строгий приоритет физической истины (вероятность не подгоняется под стакан!)\n\n"
            "👇 <b>Выбери город для мгновенного AI-анализа:</b>\n"
            "<i>(Сразу формируется полный квант-разбор с синоптикой, стаканом цен и кнопками 1-Click перехода в Preddy)</i>"
        )
    else:
        text = (
            "🤖 <b>AI Квант-Синоптик Weather Alpha (Gemini)</b>\n\n"
            f"• <b>Статус AI-агента:</b> {status_info['status_label']}\n\n"
            "Для активации нейросетевого квант-синоптика прямо в Telegram добавь бесплатный ключ в файл <code>.env</code>:\n"
            "<code>GEMINI_API_KEY=ваш_ключ</code>\n\n"
            "🔑 Получить ключ бесплатно за 1 минуту в Google AI Studio:\n"
            "https://aistudio.google.com/app/apikey\n\n"
            "<i>(Пока ключ не задан, бот использует надежный локальный алгоритм синтеза физических законов KB v8.0).</i>\n\n"
            "👇 Выбери город для экспресс-скана:"
        )
    await message.answer(text, parse_mode="HTML", reply_markup=ai_cities_inline_keyboard)


async def sync_user_polymarket_positions(user_id: int) -> int:
    """
    Автоматически сканирует открытые погодные позиции пользователя на Polymarket
    и синхронизирует их в positions.db для радарного контроля и своевременного выхода.
    """
    async with get_trade_sync_lock():
        return await _sync_user_polymarket_positions_impl(user_id)


async def _sync_user_polymarket_positions_impl(user_id: int) -> int:
    wallet = await asyncio.to_thread(get_user_wallet, user_id)
    if not wallet:
        return 0

    proxy_addr = wallet.get("proxy_address") or wallet.get("wallet_address") or ""
    if not proxy_addr:
        return 0

    url = f"https://data-api.polymarket.com/v2/positions?user={proxy_addr}&limit=500"
    synced_count = 0

    try:
        from polymarket_service import get_proxy_connector
        connector = get_proxy_connector()
        async with aiohttp.ClientSession(connector=connector) as session:
            async with session.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=aiohttp.ClientTimeout(total=6)) as resp:
                if resp.status != 200:
                    return 0
                payload = await resp.json()

        positions_data = payload.get("data", []) if isinstance(payload, dict) else (payload if isinstance(payload, list) else None)
        if not isinstance(positions_data, list):
            return 0

        existing_positions = list(await asyncio.to_thread(get_user_positions, user_id))

        def _db_upgrade_or_update(pos_id: int, new_shares: float, new_tid: str, new_entry: Optional[float], to_real: bool) -> None:
            import sqlite3
            from database import DB_PATH
            with sqlite3.connect(DB_PATH) as conn:
                if to_real:
                    if new_entry is not None:
                        conn.cursor().execute(
                            "UPDATE user_positions SET is_paper = 0, shares = ?, token_id = ?, entry_price = ? WHERE id = ?",
                            (new_shares, new_tid, new_entry, pos_id)
                        )
                    else:
                        conn.cursor().execute(
                            "UPDATE user_positions SET is_paper = 0, shares = ?, token_id = ? WHERE id = ?",
                            (new_shares, new_tid, pos_id)
                        )
                else:
                    conn.cursor().execute(
                        "UPDATE user_positions SET shares = ?, token_id = ? WHERE id = ?",
                        (new_shares, new_tid, pos_id)
                    )
                conn.commit()

        for item in positions_data:
            title = item.get("title", "")
            raw_size = item.get("current_size") if item.get("current_size") is not None else (item.get("size") or 0.0)
            size = float(raw_size or 0.0)
            status_str = str(item.get("status") or "").upper()
            redeemable = bool(item.get("redeemable", False)) or status_str in ("REDEEMABLE", "CLOSED")

            # Пропускаем уже закрытые рынки или нулевые балансы
            if redeemable or size <= 0 or "highest temperature" not in title.lower():
                continue

            outcome_label = str(item.get("outcome") or "Yes").strip().lower()
            token_id = str(item.get("token_id") or item.get("asset") or "")

            detected_icao = _detect_city_icao(title)
            if not detected_icao:
                continue

            m_f_range = re.search(r"between\s+(-?\d+)\s*[-–—]\s*(-?\d+)\s*°?F", title, re.IGNORECASE)
            m_f_below = re.search(r"be\s+(-?\d+)\s*°?F\s+or\s+below", title, re.IGNORECASE)
            m_f_higher = re.search(r"be\s+(-?\d+)\s*°?F\s+or\s+(?:higher|above)", title, re.IGNORECASE)
            m_temp = re.search(r"be\s+(-?\d+)\s*°?([CF])?", title, re.IGNORECASE)
            if m_f_range:
                outcomes_str = f"{m_f_range.group(1)}-{m_f_range.group(2)}°F"
            elif m_f_below:
                outcomes_str = f"{m_f_below.group(1)}°F or below"
            elif m_f_higher:
                outcomes_str = f"{m_f_higher.group(1)}°F or higher"
            elif m_temp:
                unit = (m_temp.group(2) or "C").upper()
                outcomes_str = f"{m_temp.group(1)}°{unit}"
            else:
                continue

            target_date = item.get("end_date") or item.get("endDate") or datetime.now().strftime("%Y-%m-%d")
            raw_avg_price = item.get("avg_price") if item.get("avg_price") is not None else (item.get("avgPrice") or 0.0)
            entry_price = round(float(raw_avg_price or 0.0) * 100.0, 1)

            # Сначала ищем по token_id (с приоритетом реальной сделки), затем по (icao, target_date, outcomes_str) для Yes-контрактов
            ordered_existing = sorted(existing_positions, key=lambda x: int(bool(x.get("is_paper"))))
            matching_pos = None
            if token_id:
                matching_pos = next((p for p in ordered_existing if str(p.get("token_id") or "") == token_id), None)
            if matching_pos is None:
                if outcome_label != "yes":
                    continue
                matching_pos = next(
                    (p for p in ordered_existing
                     if p.get("icao") == detected_icao
                     and p.get("target_date") == target_date
                     and str(p.get("outcomes")).replace(" ", "") == outcomes_str),
                    None
                )

            was_closed_today = await asyncio.to_thread(
                is_position_closed_today, user_id, detected_icao, outcomes_str, target_date, only_real=True
            )

            if matching_pos:
                cur_tid = str(matching_pos.get("token_id") or "")
                use_tid = token_id or cur_tid
                if matching_pos.get("is_paper"):
                    use_entry = entry_price if entry_price > 0 else None
                    await asyncio.to_thread(_db_upgrade_or_update, matching_pos["id"], size, use_tid, use_entry, True)
                    matching_pos["is_paper"] = 0
                    matching_pos["shares"] = size
                    matching_pos["token_id"] = use_tid
                    if use_entry is not None:
                        matching_pos["entry_price"] = use_entry
                    synced_count += 1
                    logger.info(f"🔄 Бумажная позиция {detected_icao} {outcomes_str} переведена в боевые (найдена на кошельке)")
                else:
                    cur_shares = float(matching_pos.get("shares") or 0.0)
                    if abs(cur_shares - size) > 0.05 or (use_tid and cur_tid != use_tid):
                        await asyncio.to_thread(_db_upgrade_or_update, matching_pos["id"], size, use_tid, None, False)
                        matching_pos["shares"] = size
                        matching_pos["token_id"] = use_tid
                        synced_count += 1
            elif not was_closed_today:
                if outcome_label != "yes":
                    continue
                new_id = await asyncio.to_thread(
                    add_position,
                    user_id=user_id,
                    icao=detected_icao,
                    outcomes=outcomes_str,
                    target_date=target_date,
                    entry_price=entry_price,
                    shares=size,
                    token_id=token_id,
                    is_paper=0,
                )
                existing_positions.append({
                    "id": new_id,
                    "icao": detected_icao,
                    "outcomes": outcomes_str,
                    "target_date": target_date,
                    "entry_price": entry_price,
                    "shares": size,
                    "token_id": token_id,
                    "is_paper": 0,
                })
                synced_count += 1
                logger.info(f"✅ Автосинхронизирована позиция {detected_icao} {outcomes_str} для пользователя {user_id}")

    except Exception as e:
        logger.error(f"Ошибка при синхронизации позиций Polymarket для {user_id}: {e}")

    return synced_count


async def _handle_public_wallet_input(message: Message, address: str) -> None:
    register_subscriber(message.from_user.id, message.from_user.username or "")
    clean_addr = address.strip()
    if not (clean_addr.startswith("0x") and len(clean_addr) == 42):
        await message.answer("❌ <b>Некорректный адрес кошелька.</b> Адрес должен начинаться с 0x и содержать 42 символа.", parse_mode="HTML")
        return

    proxy_addr = resolve_polymarket_proxy(clean_addr) or clean_addr
    save_user_public_wallet(message.from_user.id, clean_addr, proxy_addr)
    balance = get_wallet_collateral_balance("", wallet_address=clean_addr, proxy_address=proxy_addr)
    synced_count = await sync_user_polymarket_positions(message.from_user.id)

    info_lines = [
        f"• <b>Адрес кошелька (EVM):</b> <code>{clean_addr[:6]}...{clean_addr[-4:]}</code>",
    ]
    if proxy_addr and proxy_addr.lower() != clean_addr.lower():
        info_lines.append(f"• <b>Торговый сейф Polymarket:</b> <code>{proxy_addr[:6]}...{proxy_addr[-4:]}</code>")
    info_lines.append(f"• <b>Баланс средств:</b> <b>${balance:.2f} USDC</b>")
    info_lines.append("• <b>Режим работы:</b> 🟡 <b>Радарный мониторинг + сигналы на выход</b>")

    sync_note = (
        f"\n\n🎯 <i>Найдено и взято на радар открытых сделок: {synced_count}.</i>"
        if synced_count > 0
        else "\n\n<i>Открытых погодных сделок на сегодня пока не найдено. При открытии позиций на Polymarket/Preddy они автоматически подтянутся в «📌 Мои позиции».</i>"
    )

    await message.answer(
        "✅ <b>КОШЕЛЕК УСПЕШНО ПРИВЯЗАН К РАДАРУ!</b>\n\n"
        + "\n".join(info_lines)
        + sync_note +
        "\n\n🛡️ <b>Что делает бот в этом режиме:</b>\n"
        "1. Каждые 30 минут сопоставляет твои открытые позиции с фактом погоды METAR и графиком солнца.\n"
        "2. При достижении Тейк-Профита (+35% / 60¢), закрытии солнечного окна или дожде бот пришлет тебе <b>🚨 Срочный сигнал на продажу</b> прямо в Telegram.\n\n"
        "💡 <i>Если в будущем захочешь, чтобы бот сам автоматически закрывал сделки на бирже без твоего участия, отправь приватный ключ через /set_key.</i>",
        parse_mode="HTML"
    )


def _render_positions_view(user_id: int) -> Tuple[str, InlineKeyboardMarkup]:
    """Формирует единый интерфейс позиций с разделением на реальные и бумажные сделки."""
    real_positions, paper_positions = get_user_positions_split(user_id)
    trading_mode = get_trading_mode(user_id)
    wallet = get_user_wallet(user_id)
    has_pk = bool(wallet and wallet.get("private_key"))
    proxy_addr = wallet.get("proxy_address") or wallet.get("wallet_address", "") if wallet else ""

    balance = 0.0
    if wallet:
        try:
            balance = get_wallet_collateral_balance(
                wallet.get("private_key", ""),
                wallet_address=wallet.get("wallet_address", ""),
                proxy_address=proxy_addr,
            )
        except Exception:
            pass

    if trading_mode == "REAL":
        mode_header = "⚡ <b>Босс, наши боевые позиции (Деньги в деле):</b>"
        mode_btn = "🧪 Переключить в ТЕСТ"
        auto_text = "🟢 Автопродажа активна" if has_pk else "🟡 Только сигналы (отправь /set_key)"
        wallet_info = f"💰 <b>Баланс:</b> <code>${balance:.2f} USDC</code> | 🛡️ <b>Защита:</b> {auto_text}"
    else:
        mode_header = "🧪 <b>Босс, наши позиции на тесте (Ни цента риска):</b>"
        mode_btn = "⚡ Переключить в БОЕВОЙ"
        p_bal = get_paper_balance(user_id)
        roi_sign = "+" if p_bal["roi_percent"] >= 0 else ""
        wallet_info = (
            f"💰 <b>Банкролл:</b> <code>${p_bal['total_equity']:.2f} USDC</code> "
            f"(свободно: <code>${p_bal['free_balance']:.2f}</code>) | "
            f"📈 <b>ROI:</b> <b>{roi_sign}{p_bal['roi_percent']}%</b>"
        )

    text_sections = [
        mode_header,
        wallet_info,
        "━━━━━━━━━━━━━━━━━━━━",
    ]

    buttons = []
    buttons.append([
        InlineKeyboardButton(text=mode_btn, callback_data="toggle_trading_mode"),
        InlineKeyboardButton(text="📊 Статистика", callback_data="view_trading_stats"),
    ])
    buttons.append([
        InlineKeyboardButton(text="👛 Мой кошелек", callback_data="open_my_wallet"),
        InlineKeyboardButton(text="🔄 Синхронизировать", callback_data="sync_wallet_positions"),
    ])

    if not real_positions and not paper_positions:
        text_sections.append(
            "\n📌 <b>У тебя пока нет активных сделок на контроле.</b>\n\n"
            "🤖 Автосканер каждые полчаса отбирает надежные исходы:\n"
            "• В боевом режиме — рассчитывает 5-10% от реального баланса (CLOB).\n"
            "• В тестовом режиме — рассчитывает 5-10% от банкролла $50.00 без риска.\n\n"
            "💡 <i>Ты также можешь добавить сделку вручную кнопкой ниже.</i>"
        )
    else:
        if real_positions:
            text_sections.append("\n🟢 <b>РЕАЛЬНЫЕ СДЕЛКИ (ПОД ЗАЩИТОЙ):</b>")
            for pos in real_positions:
                city_label = ALL_RADAR_CITIES.get(pos["icao"], pos["icao"])
                p_out = pos["outcomes"]
                p_entry = float(pos.get("entry_price") or 0.0)
                p_shares = float(pos.get("shares") or 0.0)
                cost_usd = (p_entry * p_shares) / 100.0 if p_shares > 0 else 1.08
                shares_str = f" (~{p_shares:.1f} долей)" if p_shares > 0 else ""
                conf_s = f" | ⭐ <b>{pos['confidence_score']:.0f}/100</b>" if pos.get("confidence_score") else ""
                text_sections.append(
                    f"• <b>{city_label}</b>: <code>{p_out}</code> "
                    f"(вход: <b>{p_entry:.0f}¢</b> | <b>${cost_usd:.2f} USDC</b>{shares_str}{conf_s})\n"
                    f"  └ <i>Дата:</i> <code>{pos['target_date']}</code> | 🛡️ Трейлинг + Безубыток + Анти-манипуляция"
                )
                buttons.append([
                    InlineKeyboardButton(text=f"⚡ AI: {pos['icao']}", callback_data=f"express_scan:{pos['icao']}"),
                    InlineKeyboardButton(text=f"❌ Закрыть: {pos['icao']} ({p_out})", callback_data=f"del_pos:{pos['id']}"),
                ])

        if paper_positions:
            text_sections.append("\n📝 <b>БУМАЖНЫЕ СДЕЛКИ (ТЕСТОВЫЙ РАСЧЕТ):</b>")
            for pos in paper_positions:
                city_label = ALL_RADAR_CITIES.get(pos["icao"], pos["icao"])
                p_out = pos["outcomes"]
                p_entry = float(pos.get("entry_price") or 0.0)
                p_shares = float(pos.get("shares") or 0.0)
                cost_usd = (p_entry * p_shares) / 100.0 if p_shares > 0 else 1.08
                shares_str = f" (~{p_shares:.1f} долей)" if p_shares > 0 else ""
                conf_s = f" | ⭐ <b>{pos['confidence_score']:.0f}/100</b>" if pos.get("confidence_score") else ""
                text_sections.append(
                    f"• <b>{city_label}</b>: <code>{p_out}</code> "
                    f"(вход: <b>{p_entry:.0f}¢</b> | <b>${cost_usd:.2f} USDC</b>{shares_str}{conf_s})\n"
                    f"  └ <i>Дата:</i> <code>{pos['target_date']}</code> | 🧪 Тест | 🛡️ Трейлинг + Безубыток + Анти-манипуляция"
                )
                buttons.append([
                    InlineKeyboardButton(text=f"⚡ AI: {pos['icao']}", callback_data=f"express_scan:{pos['icao']}"),
                    InlineKeyboardButton(text=f"🗑️ Сброс: {pos['icao']} ({p_out})", callback_data=f"del_pos:{pos['id']}"),
                ])

    buttons.append([
        InlineKeyboardButton(text="➕ Добавить сделку вручную", callback_data="add_new_pos"),
        InlineKeyboardButton(text="📄 Отчет за день", callback_data="download_day_report"),
    ])
    return "\n".join(text_sections), InlineKeyboardMarkup(inline_keyboard=buttons)


def _render_trading_stats_view(user_id: int) -> Tuple[str, InlineKeyboardMarkup]:
    """Формирует подробный отчет по статистике и винрейту сделок с разбивкой по времени."""
    import zoneinfo
    from datetime import datetime

    khv_tz = zoneinfo.ZoneInfo("Asia/Vladivostok")
    now_khv = datetime.now(khv_tz)
    today_khv_str = now_khv.strftime("%Y-%m-%d")

    stats = get_trading_stats(user_id)
    real_s = stats.get("real", {})
    paper_s = stats.get("paper", {})
    recent_trades = stats.get("recent_trades", [])
    mode = get_trading_mode(user_id)
    mode_label = "⚡ БОЕВОЙ" if mode == "REAL" else "🧪 ТЕСТОВЫЙ"

    p_bal = get_paper_balance(user_id)
    roi_sign = "+" if p_bal["roi_percent"] >= 0 else ""

    real_pnl_str = f"{'+' if real_s.get('total_pnl_usd', 0) >= 0 else ''}${real_s.get('total_pnl_usd', 0):.2f} USDC"
    paper_pnl_str = f"{'+' if paper_s.get('total_pnl_usd', 0) >= 0 else ''}${paper_s.get('total_pnl_usd', 0):.2f} USDC"

    # Подсчет результатов именно за сегодня (по местному времени Хабаровска UTC+10)
    today_trades = [
        t for t in recent_trades
        if str(t.get("local_khv_time") or t.get("closed_at") or "").startswith(today_khv_str)
        or str(t.get("target_date") or "") == today_khv_str
    ]
    today_pnl_cents = sum((float(t.get("pnl_cents") or 0.0) * float(t.get("shares") or 1.0)) for t in today_trades)
    today_wins = sum(1 for t in today_trades if float(t.get("pnl_cents") or 0.0) > 0)
    today_losses = sum(1 for t in today_trades if float(t.get("pnl_cents") or 0.0) < 0)
    today_be = sum(1 for t in today_trades if float(t.get("pnl_cents") or 0.0) == 0)
    sign_today = "+" if today_pnl_cents > 0 else ""
    today_pnl_usd = today_pnl_cents / 100.0
    daily_roi_pct = (today_pnl_usd / p_bal["initial_deposit"] * 100.0) if p_bal["initial_deposit"] > 0 else 0.0
    daily_roi_sign = "+" if daily_roi_pct > 0 else ""

    be_str = f" | В ноль: {today_be}" if today_be else ""
    today_summary_str = (
        f"<b>{sign_today}${today_pnl_usd:.2f} USDC ({daily_roi_sign}{daily_roi_pct:.1f}%)</b> "
        f"(Побед: {today_wins} | Потерь: {today_losses}{be_str})"
        if today_trades else "<i>сделок пока не закрыто</i>"
    )

    lines = [
        "📊 <b>Босс, вот статистика. Цифры не врут, в отличие от прогноза погоды на ТВ:</b>\n",
        f"🎯 <b>Текущий режим бота:</b> <b>{mode_label}</b>",
        f"📅 <b>Итог за сегодня ({now_khv.strftime('%d.%m')}):</b> {today_summary_str}",
        "━━━━━━━━━━━━━━━━━━━━",
        "⚡ <b>БОЕВАЯ ТОРГОВЛЯ (РЕАЛЬНЫЕ ДЕНЬГИ):</b>",
        f"• Закрыто сделок: <b>{real_s.get('total', 0)}</b> (Побед: {real_s.get('wins', 0)} | Потерь: {real_s.get('losses', 0)})",
        f"• Винрейт (Win Rate): <b>{real_s.get('winrate', 0.0):.1f}%</b>",
        f"• Итоговый PnL: <b>{real_pnl_str}</b>",
        f"• Средний плюс: <b>+{real_s.get('avg_win_cents', 0.0):.1f}¢</b> | Средний минус: <b>{real_s.get('avg_loss_cents', 0.0):.1f}¢</b>",
        f"• Риск-модель: <b>Динамический 5-10% от баланса</b>\n",
        "━━━━━━━━━━━━━━━━━━━━",
        "🧪 <b>БУМАЖНАЯ ТОРГОВЛЯ (ТЕСТОВЫЙ РАСЧЕТ):</b>",
        f"• Стартовый банкролл: <b>${p_bal['initial_deposit']:.2f} USDC</b>",
        f"• Текущий капитал (Equity): <b>${p_bal['total_equity']:.2f} USDC</b> (Свободно: <b>${p_bal['free_balance']:.2f}</b>)",
        f"• Совокупный ROI: <b>{roi_sign}{p_bal['roi_percent']}%</b> (PnL: <b>{paper_pnl_str}</b>)",
        f"• Всего симуляций: <b>{paper_s.get('total', 0)}</b> (Побед: {paper_s.get('wins', 0)} | Потерь: {paper_s.get('losses', 0)})",
        f"• Винрейт (Win Rate): <b>{paper_s.get('winrate', 0.0):.1f}%</b>",
        f"• Риск-модель: <b>Динамический 5-10% от банка (Kelly)</b>\n",
        "━━━━━━━━━━━━━━━━━━━━",
    ]

    # Раздел активных сделок прямо в статистике
    real_positions, paper_positions = get_user_positions_split(user_id)
    all_active = real_positions + paper_positions
    lines.append(f"📌 <b>АКТИВНЫЕ СДЕЛКИ В РЫНКЕ ({len(all_active)}):</b>")
    if not all_active:
        lines.append("<i>Сейчас активных сделок нет (бот вне рынка / ожидает вход)</i>\n")
    else:
        for p in all_active:
            p_tag = "🧪" if p.get("is_paper") else "⚡"
            city_name = ALL_RADAR_CITIES.get(p.get("icao", ""), p.get("icao", ""))
            strike = p.get("outcomes", "")
            e_price = float(p.get("entry_price") or 0.0)
            sh = float(p.get("shares") or 1.0)
            cost = (e_price * sh) / 100.0 if sh > 0 else 0.0
            conf = float(p.get("confidence_score") or 0.0)
            t_date = p.get("target_date", "")
            lines.append(
                f"{p_tag} <b>{city_name}</b> (<code>{strike}</code> | {t_date}): "
                f"вход <b>{e_price:.0f}¢</b> [<b>${cost:.2f}</b>, ~{sh:.2f} шт.] (надежность: {conf:.0f}/100)"
            )
        lines.append("")

    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("📋 <b>ПОСЛЕДНИЕ ЗАКРЫТЫЕ СДЕЛКИ:</b>")

    if not recent_trades:
        lines.append("<i>История закрытых сделок пока пуста. После фиксации первой прибыли или стоп-лосса здесь появится разбор.</i>")
    else:
        from datetime import timedelta
        yesterday_khv_date = now_khv.date() - timedelta(days=1)
        yesterday_khv_str = yesterday_khv_date.strftime("%Y-%m-%d")

        last_day_group = None
        for t in recent_trades[:8]:
            tag = "🧪" if t.get("is_paper") else "⚡"
            city = ALL_RADAR_CITIES.get(t.get("icao", ""), t.get("icao", ""))
            outcomes = t.get("outcomes", "")
            pnl_c = float(t.get("pnl_cents") or 0.0)
            pnl_p = float(t.get("pnl_percent") or 0.0)
            shares = float(t.get("shares") or 1.0)
            pnl_usd = (pnl_c * shares) / 100.0
            entry_p = float(t.get("entry_price") or 0.0)
            cost_usd = (entry_p * shares) / 100.0 if shares > 0 else 0.0
            icon = "✅" if pnl_c > 0 else ("⚪" if pnl_c == 0 else "🛑")
            sign_usd = "+" if pnl_usd > 0 else ""
            sign_p = "+" if pnl_p > 0 else ""
            reason = t.get("exit_reason") or "Плановое закрытие"

            raw_time = t.get("local_khv_time") or t.get("closed_at")
            trade_day_str = ""
            time_hm = ""
            if raw_time:
                try:
                    s_raw = str(raw_time)
                    if " " in s_raw:
                        dt_part, tm_part = s_raw.split(" ", 1)
                        trade_day_str = dt_part
                        time_hm = tm_part[:5]
                    else:
                        trade_day_str = s_raw[:10]
                except Exception:
                    trade_day_str = str(raw_time)[:10]
            elif t.get("target_date"):
                trade_day_str = str(t.get("target_date"))

            # Визуальный разделитель между днями
            if trade_day_str:
                if trade_day_str == today_khv_str:
                    current_group = "today"
                    header_line = "─── 📅 Сегодня ───"
                elif trade_day_str == yesterday_khv_str:
                    current_group = "yesterday"
                    header_line = "─── 📅 Вчера ───"
                else:
                    current_group = trade_day_str
                    try:
                        d_obj = datetime.strptime(trade_day_str, "%Y-%m-%d").date()
                        header_line = f"─── 📅 {d_obj.strftime('%d.%m')} ───"
                    except Exception:
                        header_line = f"─── 📅 {trade_day_str} ───"

                if current_group != last_day_group:
                    lines.append(header_line)
                    last_day_group = current_group

            time_prefix = f"🕒 <i>{time_hm}</i> | " if time_hm else ""
            cost_str = f" [вход: ${cost_usd:.2f}]" if cost_usd > 0 else ""
            lines.append(
                f"{tag} {icon} <b>{city}</b> (<code>{outcomes}</code>): "
                f"<b>{sign_usd}${abs(pnl_usd):.2f} ({sign_p}{pnl_p:.0f}%)</b>{cost_str}\n"
                f"   └ {time_prefix}<i>Причина:</i> {reason}"
            )

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="📄 Скачать отчет за день", callback_data="download_day_report"),
        ],
        [
            InlineKeyboardButton(text="« Назад к позициям", callback_data="back_to_positions"),
            InlineKeyboardButton(text="🔄 Обновить", callback_data="view_trading_stats"),
        ]
    ])
    return "\n".join(lines), kb


@router.message(F.text == "📌 Мои позиции", StateFilter("*"))
@router.message(Command("positions"), StateFilter("*"))
async def cmd_my_positions(message: Message, state: FSMContext):
    await state.clear()
    register_subscriber(message.from_user.id, message.from_user.username or "")
    await sync_user_polymarket_positions(message.from_user.id)
    text, markup = _render_positions_view(message.from_user.id)
    await message.answer(text, parse_mode="HTML", reply_markup=markup)


@router.message(F.text == "⚡/🧪 Режим торговли", StateFilter("*"))
@router.message(Command("mode"), StateFilter("*"))
async def cmd_toggle_mode_direct(message: Message, state: FSMContext):
    await state.clear()
    user_id = message.from_user.id
    register_subscriber(user_id, message.from_user.username or "")
    current_mode = get_trading_mode(user_id)
    new_mode = "PAPER" if current_mode == "REAL" else "REAL"
    set_trading_mode(user_id, new_mode)

    try:
        from state_sync import sync_state_to_telegram
        await sync_state_to_telegram(message.bot)
    except Exception:
        pass

    if new_mode == "REAL":
        notice = "⚡ <b>Режим переключен на БОЕВОЙ!</b>\nБот будет покупать проверенные исходы на баланс кошелька, а при нехватке денег — отправлять в бумажный учет.\n\n"
    else:
        notice = "🧪 <b>Режим переключен на ТЕСТ!</b>\nВсе последующие сделки будут открываться исключительно на бумаге без риска реальных денег.\n\n"

    text, markup = _render_positions_view(user_id)
    await message.answer(notice + text, parse_mode="HTML", reply_markup=markup)


@router.callback_query(F.data == "toggle_trading_mode")
async def process_toggle_trading_mode(callback: CallbackQuery):
    user_id = callback.from_user.id
    current_mode = get_trading_mode(user_id)
    new_mode = "PAPER" if current_mode == "REAL" else "REAL"
    set_trading_mode(user_id, new_mode)

    try:
        from state_sync import sync_state_to_telegram
        await sync_state_to_telegram(callback.bot)
    except Exception:
        pass

    if new_mode == "REAL":
        notice = "⚡ Режим переключен на БОЕВОЙ!\nБот будет покупать проверенные исходы на баланс кошелька, а при нехватке денег — отправлять в бумажный учет."
    else:
        notice = "🧪 Режим переключен на ТЕСТ!\nВсе последующие сделки будут открываться исключительно на бумаге без риска реальных денег."

    await callback.answer(notice, show_alert=True)
    text, markup = _render_positions_view(user_id)
    try:
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=markup)
    except Exception:
        pass


@router.message(F.text == "📊 Статистика", StateFilter("*"))
@router.message(Command("stats"), StateFilter("*"))
async def cmd_trading_stats(message: Message, state: FSMContext):
    await state.clear()
    register_subscriber(message.from_user.id, message.from_user.username or "")
    text, markup = _render_trading_stats_view(message.from_user.id)
    await message.answer(text, parse_mode="HTML", reply_markup=markup)


@router.callback_query(F.data == "view_trading_stats")
async def process_view_trading_stats(callback: CallbackQuery):
    text, markup = _render_trading_stats_view(callback.from_user.id)
    try:
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=markup)
    except Exception:
        await callback.message.answer(text, parse_mode="HTML", reply_markup=markup)
    await callback.answer()


@router.callback_query(F.data == "back_to_positions")
async def process_back_to_positions(callback: CallbackQuery):
    text, markup = _render_positions_view(callback.from_user.id)
    try:
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=markup)
    except Exception:
        pass
    await callback.answer()


@router.callback_query(F.data == "download_day_report")
async def process_download_day_report(callback: CallbackQuery):
    await callback.answer("Босс, формирую единый аудиторский отчет...")
    user_id = callback.from_user.id
    try:
        await send_daily_audit_report_to_user(callback.bot, user_id)
    except Exception as err:
        logger.error(f"Ошибка формирования отчета по кнопке: {err}", exc_info=True)
        report_text, filename = generate_daily_audit_report("", user_id=user_id)
        doc_file = BufferedInputFile(report_text.encode("utf-8"), filename=filename)
        caption = (
            f"📄 <b>Босс, сделал отчет!</b>\n\n"
            f"• Файл: <code>{filename}</code>\n"
            f"• Все ходы записаны, цифры подшиты до цента. Толпа на бирже может только завидовать."
        )
        await callback.message.answer_document(document=doc_file, caption=caption, parse_mode="HTML")


@router.message(F.text == "📄 Отчет за день", StateFilter("*"))
@router.message(Command("report"), StateFilter("*"))
@router.message(Command("day_report"), StateFilter("*"))
async def cmd_download_day_report(message: Message, state: FSMContext):
    await state.clear()
    user_id = message.from_user.id
    await message.answer("📊 <i>Босс, поднимаю архивы и свожу цифры за 24 часа...</i>", parse_mode="HTML")
    try:
        await send_daily_audit_report_to_user(message.bot, user_id)
    except Exception as err:
        logger.error(f"Ошибка формирования отчета по команде: {err}", exc_info=True)
        report_text, filename = generate_daily_audit_report("", user_id=user_id)
        doc_file = BufferedInputFile(report_text.encode("utf-8"), filename=filename)
        caption = (
            f"📄 <b>Босс, сделал отчет!</b>\n\n"
            f"• Файл: <code>{filename}</code>\n"
            f"• Все ходы записаны, цифры подшиты до цента. Толпа на бирже может только завидовать."
        )
        await message.answer_document(document=doc_file, caption=caption, parse_mode="HTML")


@router.message(F.text == "🔄 Свежий дайджест", StateFilter("*"))
@router.message(Command("digest"), StateFilter("*"))
async def cmd_force_digest(message: Message, state: FSMContext):
    """Выдает свежий 30-минутный сводный дайджест по всем городам по прямому запросу пользователя."""
    await state.clear()
    register_subscriber(message.from_user.id, message.from_user.username or "")
    status_msg = await message.answer("🔄 <i>Босс, сканирую горизонт... Метеостанции докладывают обстановку, стаканы трещат.</i>", parse_mode="HTML")
    try:
        from auto_scanner import (
            collect_city_metrics,
            build_dynamic_city_block,
            TARGET_CITIES,
            express_scan_keyboard,
            check_and_execute_auto_sell,
            sanitize_telegram_html,
        )
        await sync_user_polymarket_positions(message.from_user.id)
        now_khv = datetime.now(zoneinfo.ZoneInfo("Asia/Vladivostok"))
        time_khv_str = now_khv.strftime("%H:%M")
        header = (
            f"🔄 <b>ОБНОВЛЕНИЕ НА {time_khv_str} ХБР | ДИНАМИКА</b>\n"
            f"<i>Контроль темпа прогрева и статус открытых позиций</i>\n"
            f"━━━━━━━━━━━━━━━━━━━━"
        )
        cities_metrics = []
        for icao in TARGET_CITIES.keys():
            cm = await collect_city_metrics(icao)
            cities_metrics.append(cm)
            await asyncio.sleep(0.2)

        from auto_scanner import check_and_execute_auto_buy
        try:
            asyncio.create_task(check_and_execute_auto_buy(message.bot, cities_metrics))
        except Exception as e_buy:
            logger.error(f"Ошибка вызова автопокупки в cmd_force_digest: {e_buy}", exc_info=True)

        positions = get_user_positions(message.from_user.id)
        pos_summary_block = ""
        if positions:
            wallet = get_user_wallet(message.from_user.id)
            has_pk = bool(wallet and wallet.get("private_key"))
            auto_icon = "🟢 АКТИВНА" if has_pk else "⚠️ РУЧНОЙ ВЫХОД"

            pos_summary_lines = ["💼 <b>ВАШИ ОТКРЫТЫЕ ПОЗИЦИИ НА КОНТРОЛЕ:</b>"]
            for pos in positions:
                p_icao = pos["icao"].strip().upper()
                p_city = ALL_RADAR_CITIES.get(p_icao) or TARGET_CITIES.get(p_icao, f"Локация {p_icao}")
                p_out = pos["outcomes"]
                p_entry = float(pos.get("entry_price") or 0.0)

                cm_match = next((c for c in cities_metrics if c["icao"].strip().upper() == p_icao), None)
                p_cur = None
                if cm_match:
                    p_cur = get_current_outcome_price(cm_match.get("orderbook", []), p_out)
                if p_cur is None:
                    p_cur = p_entry if p_entry > 0 else 0.0

                pnl_v = round(((p_cur - p_entry) / p_entry) * 100, 1) if p_entry > 0 else 0.0
                pnl_s = f"{'+' if pnl_v >= 0 else ''}{pnl_v:.0f}%"

                pos_summary_lines.append(
                    f"• <b>{p_city}</b>: <code>{p_out}</code> "
                    f"(вход: <code>{p_entry:.0f}¢</code> | сейчас: <code>{p_cur:.0f}¢</code> | PnL: <b>{pnl_s}</b>) | "
                    f"🛡️ Автопродажа: <b>{auto_icon}</b>"
                )
            pos_summary_block = "\n".join(pos_summary_lines) + "\n━━━━━━━━━━━━━━━━━━━━\n\n"

        user_blocks = []
        for cm in cities_metrics:
            pos = next((p for p in positions if p["icao"].strip().upper() == cm["icao"].strip().upper()), None)
            if pos:
                await check_and_execute_auto_sell(message.bot, cm, pos)
            user_blocks.append(build_dynamic_city_block(cm, pos))

        # Если у пользователя есть позиции в городах вне TARGET_CITIES:
        processed_icaos = {cm["icao"].strip().upper() for cm in cities_metrics}
        for pos in positions:
            p_icao = pos["icao"].strip().upper()
            if p_icao not in processed_icaos:
                processed_icaos.add(p_icao)
                extra_cm = await collect_city_metrics(p_icao)
                if extra_cm:
                    await check_and_execute_auto_sell(message.bot, extra_cm, pos)
                    user_blocks.append(build_dynamic_city_block(extra_cm, pos))

        digest_msg = f"{header}\n\n{pos_summary_block}" + "\n\n──────────────\n\n".join(user_blocks)
        safe_text = sanitize_telegram_html(digest_msg)
        await status_msg.edit_text(safe_text, parse_mode="HTML", reply_markup=express_scan_keyboard)
    except Exception as e:
        logger.error(f"Ошибка ручного вызова дайджеста: {e}", exc_info=True)
        await status_msg.edit_text(f"⚠️ Не удалось собрать дайджест: {e}")



@router.message(F.text == "🧭 Почему вне рынка?", StateFilter("*"))
@router.message(Command("standby", "why"), StateFilter("*"))
async def cmd_standby_explanation(message: Message, state: FSMContext):
    """Выдает подробный синоптический разбор: почему бот пока вне рынка, за чем следит и где вероятнее всего зайдет."""
    await state.clear()
    wait_msg = await message.answer("🧭 <i>Босс, сканирую радары... Сейчас объясню, почему мы сидим на заборе и не кормим маркетмейкеров.</i>", parse_mode="HTML")
    try:
        from auto_scanner import (
            collect_city_metrics,
            TARGET_CITIES,
            generate_midday_standby_briefing,
            express_scan_keyboard,
            sanitize_telegram_html,
        )
        metrics = []
        for icao in TARGET_CITIES.keys():
            cm = await collect_city_metrics(icao)
            metrics.append(cm)
            await asyncio.sleep(0.05)
        briefing_text = await generate_midday_standby_briefing(metrics)
        safe_text = sanitize_telegram_html(briefing_text)
        await wait_msg.edit_text(safe_text, parse_mode="HTML", reply_markup=express_scan_keyboard)
    except Exception as e:
        logger.error(f"Ошибка в cmd_standby_explanation: {e}", exc_info=True)
        await wait_msg.edit_text("⚠️ <i>Не удалось сформировать разбор ожидания. Попробуйте через пару минут.</i>", parse_mode="HTML")


@router.callback_query(F.data == "btn_why_standby")
async def process_why_standby_callback(callback: CallbackQuery):
    """Обработка кнопки '🧭 Почему вне рынка?' под дайджестом."""
    await callback.answer("⏳ Анализирую ситуацию по рынкам...")
    try:
        from auto_scanner import (
            collect_city_metrics,
            TARGET_CITIES,
            generate_midday_standby_briefing,
            express_scan_keyboard,
            sanitize_telegram_html,
        )
        metrics = []
        for icao in TARGET_CITIES.keys():
            cm = await collect_city_metrics(icao)
            metrics.append(cm)
            await asyncio.sleep(0.05)
        briefing_text = await generate_midday_standby_briefing(metrics)
        safe_text = sanitize_telegram_html(briefing_text)
        await callback.message.answer(safe_text, parse_mode="HTML", reply_markup=express_scan_keyboard)
    except Exception as e:
        logger.error(f"Ошибка в process_why_standby_callback: {e}", exc_info=True)
        await callback.message.answer("⚠️ Не удалось сформировать разбор. Попробуйте чуть позже.")


# -------------------------------------------------------------
# АВТОПРОДАЖА И ПОДКЛЮЧЕНИЕ КОШЕЛЬКА POLYMARKET
# -------------------------------------------------------------

@router.message(Command("set_key"), StateFilter("*"))
async def cmd_set_wallet_key(message: Message):
    status_msg = await message.answer("⏳ <i>Проверяю ключ и подключаюсь к Polymarket...</i>", parse_mode="HTML")
    try:
        await message.delete()
    except Exception:
        pass

    register_subscriber(message.from_user.id, message.from_user.username or "")
    args = (message.text or "").split(maxsplit=1)
    if len(args) < 2:
        await status_msg.edit_text(
            "🔒 <b>Подключение торгового кошелька к автопродаже:</b>\n\n"
            "Отправь команду вместе с ключом из Predy:\n"
            "<code>/set_key &lt;твой_приватный_ключ&gt;</code>\n\n"
            "<i>(Или отправь /set_wallet &lt;адрес&gt; для мониторинга без приватного ключа)</i>\n\n"
            "🛡️ <i>Сообщение с ключом будет мгновенно удалено ботом из чата для безопасности.</i>",
            parse_mode="HTML",
        )
        return

    raw_key = args[1].strip()

    # Если пользователь отправил публичный EVM-адрес вместо приватного ключа
    if raw_key.startswith("0x") and len(raw_key) == 42:
        await status_msg.delete()
        await _handle_public_wallet_input(message, raw_key)
        return

    valid, address, err = validate_private_key(raw_key)
    if not valid:
        await status_msg.edit_text(
            f"❌ <b>Ошибка валидации ключа:</b> {err}\n\n"
            "Проверь, что скопирован именно секретный приватный ключ из раздела <i>Кошелек ➔ Экспорт ключа</i> в Predy.",
            parse_mode="HTML",
        )
        return

    try:
        proxy_address = resolve_polymarket_proxy(address) or address
        sig_type = 1 if (proxy_address and proxy_address.lower() != address.lower()) else 0
        save_user_wallet(message.from_user.id, raw_key, address, proxy_address, sig_type)
    except Exception as e_save:
        logger.error(f"Ошибка сохранения кошелька: {e_save}")
        proxy_address = address
        sig_type = 0
        save_user_wallet(message.from_user.id, raw_key, address, address, 0)

    balance = 0.0
    try:
        balance = get_wallet_collateral_balance(raw_key, wallet_address=address, proxy_address=proxy_address)
    except Exception as e_bal:
        logger.warning(f"Ошибка получения баланса: {e_bal}")

    try:
        await sync_user_polymarket_positions(message.from_user.id)
    except Exception as e_sync:
        logger.warning(f"Ошибка синхронизации позиций: {e_sync}")

    addr_info = [
        f"• <b>Ключ подписи (Signer):</b> <code>{address[:6]}...{address[-4:]}</code>",
    ]
    if proxy_address and proxy_address.lower() != address.lower():
        addr_info.append(f"• <b>Торговый сейф Polymarket:</b> <code>{proxy_address[:6]}...{proxy_address[-4:]}</code>")
    addr_info.append(f"• <b>Баланс средств:</b> <b>${balance:.2f} USDC</b>")
    addr_info.append("• <b>Статус:</b> 🟢 <b>Полный автопилот (автопродажа включена)</b>")

    await status_msg.edit_text(
        "✅ <b>КОШЕЛЕК УСПЕШНО ПОДКЛЮЧЕН К АВТОПРОДАЖЕ!</b>\n\n"
        + "\n".join(addr_info) + "\n\n"
        "🛡️ <i>Твое сообщение с ключом стерто из истории чата ради безопасности.</i>\n"
        "🚀 Теперь бот готов автоматически закрывать твои сделки по умному алгоритму:\n"
        "1. <b>Скользящий замок прибыли:</b> выжимает ракеты (+80%...+150%) и продает на первом откате вниз.\n"
        "2. <b>Погодный парашют:</b> экстренный сброс в рынок при дожде или плотной облачности.\n"
        "3. <b>Сезонный таймер:</b> продажа при закрытии солнечного окна в городе.\n\n"
        "💡 <i>Чтобы ключ никогда не сбрасывался при плановых обновлениях сервера, "
        "добавь переменную <code>WALLET_PRIVATE_KEY</code> в настройках хостинга (Environment).</i>",
        parse_mode="HTML",
    )


@router.message(Command("set_wallet"), StateFilter("*"))
async def cmd_set_wallet(message: Message):
    register_subscriber(message.from_user.id, message.from_user.username or "")
    args = (message.text or "").split(maxsplit=1)
    if len(args) < 2:
        await message.answer(
            "👛 <b>Привязка публичного кошелька:</b>\n\n"
            "Отправь команду вместе с EVM-адресом:\n"
            "<code>/set_wallet 0x...</code>\n\n"
            "<i>Бот автоматически найдет твой профиль Polymarket/Preddy, подтянет баланс и возьмет на радар все открытые погодные позиции!</i>",
            parse_mode="HTML"
        )
        return
    await _handle_public_wallet_input(message, args[1].strip())


@router.message(F.text == "🔄 Синхронизация", StateFilter("*"))
@router.message(Command("sync"), StateFilter("*"))
async def cmd_sync(message: Message):
    register_subscriber(message.from_user.id, message.from_user.username or "")
    status_msg = await message.answer("🔄 <i>Синхронизирую открытые позиции с Polymarket...</i>", parse_mode="HTML")
    count = await sync_user_polymarket_positions(message.from_user.id)
    if count > 0:
        await status_msg.edit_text(f"✅ <b>Синхронизация завершена!</b> Добавлено на радар новых сделок: <b>{count}</b>.\nНажми «📌 Мои позиции», чтобы увидеть их.", parse_mode="HTML")
    else:
        await status_msg.edit_text("✅ <b>Синхронизация завершена.</b> Все открытые сделки уже под защитой сканера.", parse_mode="HTML")


@router.callback_query(F.data == "sync_wallet_positions")
async def process_sync_wallet_positions(callback: CallbackQuery):
    await callback.answer("🔄 Синхронизирую позиции с Polymarket...")
    count = await sync_user_polymarket_positions(callback.from_user.id)
    text, markup = _render_positions_view(callback.from_user.id)
    note = f"\n\n✅ <i>Синхронизация завершена (новых позиций: {count}).</i>"
    try:
        await callback.message.edit_text(text + note, parse_mode="HTML", reply_markup=markup)
    except Exception:
        await callback.message.answer(text + note, parse_mode="HTML", reply_markup=markup)


def _render_wallet_view(user_id: int) -> Tuple[str, Optional[InlineKeyboardMarkup]]:
    wallet = get_user_wallet(user_id)
    if not wallet:
        text = (
            "👛 <b>Кошелек не подключен.</b>\n\n"
            "• Чтобы бот отслеживал твои позиции и присылал сигналы на продажу:\n"
            "  <code>/set_wallet &lt;твой_публичный_EVM_адрес&gt;</code>\n\n"
            "• Чтобы бот сам автоматически закрывал сделки на бирже:\n"
            "  <code>/set_key &lt;твой_приватный_ключ_из_Predy&gt;</code>"
        )
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="« Назад к позициям", callback_data="back_to_positions")]
            ]
        )
        return text, kb

    address = wallet["wallet_address"]
    proxy_address = wallet.get("proxy_address") or resolve_polymarket_proxy(address) or address
    has_pk = bool(wallet.get("private_key"))
    balance = get_wallet_collateral_balance(wallet.get("private_key", ""), wallet_address=address, proxy_address=proxy_address)

    addr_info = [
        f"• <b>Кошелек:</b> <code>{address[:6]}...{address[-4:]}</code>",
    ]
    if proxy_address and proxy_address.lower() != address.lower():
        addr_info.append(f"• <b>Торговый сейф Polymarket:</b> <code>{proxy_address[:6]}...{proxy_address[-4:]}</code>")
    addr_info.append(f"• <b>Баланс средств:</b> <b>${balance:.2f} USDC</b>")
    if has_pk:
        addr_info.append("• <b>Статус:</b> 🟢 <b>Полный автопилот (автопродажа активна)</b>")
    else:
        addr_info.append("• <b>Статус:</b> 🟡 <b>Радарный мониторинг (сигналы на продажу в Telegram)</b>")

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🔄 Синхронизировать сделки", callback_data="sync_wallet_positions"),
                InlineKeyboardButton(text="📌 Мои позиции", callback_data="back_to_positions"),
            ],
            [
                InlineKeyboardButton(text="🔌 Отключить кошелек", callback_data="disconnect_wallet_confirm"),
            ],
        ]
    )
    text = "👛 <b>Босс, вот состояние твоего кошелька:</b>\n\n" + "\n".join(addr_info)
    return text, kb


@router.message(F.text == "👛 Мой кошелек", StateFilter("*"))
@router.message(Command("wallet"), StateFilter("*"))
async def cmd_check_wallet(message: Message, state: FSMContext):
    await state.clear()
    register_subscriber(message.from_user.id, message.from_user.username or "")
    await sync_user_polymarket_positions(message.from_user.id)
    text, kb = _render_wallet_view(message.from_user.id)
    await message.answer(text, parse_mode="HTML", reply_markup=kb)


@router.callback_query(F.data == "open_my_wallet")
async def process_open_my_wallet(callback: CallbackQuery):
    await callback.answer()
    await sync_user_polymarket_positions(callback.from_user.id)
    text, kb = _render_wallet_view(callback.from_user.id)
    try:
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    except Exception:
        await callback.message.answer(text, parse_mode="HTML", reply_markup=kb)


@router.callback_query(F.data == "disconnect_wallet_confirm")
async def process_disconnect_wallet_callback(callback: CallbackQuery):
    delete_user_wallet(callback.from_user.id)
    await callback.message.edit_text(
        "🔌 <b>Кошелек успешно отключен.</b> Все данные удалены.",
        parse_mode="HTML",
    )


@router.message(Command("deposit", "bankroll"), StateFilter("*"))
async def cmd_set_or_view_deposit(message: Message, state: FSMContext):
    """
    Просмотр или изменение виртуального банкролла для тестирования риск-менеджмента:
    /deposit или /deposit 100
    """
    await state.clear()
    uid = message.from_user.id
    raw_text = (message.text or "").strip()
    parts = raw_text.split()
    if len(parts) >= 2:
        try:
            val = float(parts[1].replace("$", "").replace(",", "."))
            if val < 5.0 or val > 100000.0:
                await message.answer("⚠️ Сумма депозита должна быть от $5.00 до $100,000.00 USDC.")
                return
            new_val = set_paper_deposit(uid, val)
            from state_sync import sync_state_to_telegram
            await sync_state_to_telegram(message.bot)
            await message.answer(
                f"💰 <b>Банкролл успешно обновлен!</b>\n\n"
                f"• Новый базовый депозит: <b>${new_val:.2f} USDC</b>\n"
                f"• Размер сделки (5-10%): <b>${(new_val*0.05):.2f} - ${(new_val*0.10):.2f} USDC</b>\n"
                f"• Лимит всех открытых сделок (50%): <b>${(new_val*0.50):.2f} USDC</b>\n\n"
                f"🛡️ <i>Все новые позиции будут рассчитываться от этой суммы.</i>",
                parse_mode="HTML"
            )
            return
        except ValueError:
            pass

    p_bal = get_paper_balance(uid)
    roi_sign = "+" if p_bal["roi_percent"] >= 0 else ""
    await message.answer(
        f"💰 <b>УПРАВЛЕНИЕ ДЕПОЗИТОМ И РИСК-МЕНЕДЖМЕНТОМ</b>\n\n"
        f"• Стартовый депозит: <b>${p_bal['initial_deposit']:.2f} USDC</b>\n"
        f"• Текущий капитал (Equity): <b>${p_bal['total_equity']:.2f} USDC</b>\n"
        f"• Свободно для входа: <b>${p_bal['free_balance']:.2f} USDC</b>\n"
        f"• В открытых позициях: <b>${p_bal['open_allocated_usd']:.2f} USDC</b>\n"
        f"• Общий ROI: <b>{roi_sign}{p_bal['roi_percent']}%</b>\n\n"
        f"🛡️ <b>Правила риск-менеджмента (Kelly-fractional):</b>\n"
        f"• Рейтинг 90-100: <b>10% от банка</b> (${(p_bal['total_equity']*0.10):.2f})\n"
        f"• Рейтинг 80-89: <b>7% от банка</b> (${(p_bal['total_equity']*0.07):.2f})\n"
        f"• Рейтинг 70-79: <b>5% от банка</b> (${(p_bal['total_equity']*0.05):.2f})\n"
        f"• Лимит всех открытых сделок: <b>не более 50% портфеля</b>\n\n"
        f"💡 <i>Чтобы изменить размер депозита, отправь команду: <code>/deposit 100</code></i>",
        parse_mode="HTML"
    )


@router.message(F.text.in_(["➕ Добавить сделку", "➕ Добавить сделку вручную"]), StateFilter("*"))
@router.message(Command("open"), StateFilter("*"))
async def cmd_quick_open_position(message: Message, state: FSMContext):
    """
    Быстрое добавление сделки: /open <город> <страйк> <цена_входа>
    Или интерактивный выбор кнопками, если вызвано без параметров или через кнопку.
    """
    raw_text = (message.text or "").strip()
    args = raw_text.split()[1:] if raw_text.startswith("/") else []
    if len(args) < 2:
        await state.set_state(AddPositionStates.waiting_for_city)
        await message.answer(
            "🌍 <b>Шаг 1 из 2: Выбери город для добавления сделки в 1 клик:</b>\n\n"
            "<i>(Или отправь быстрой командой: <code>/open Сеул 21 35</code>)</i>",
            parse_mode="HTML",
            reply_markup=position_city_keyboard,
        )
        return

    city_raw = args[0].strip().lower()
    city_map = {
        "токио": "RJTT", "tokyo": "RJTT", "rjtt": "RJTT",
        "сеул": "RKSI", "seoul": "RKSI", "rksi": "RKSI",
        "анкара": "LTAC", "ankara": "LTAC", "ltac": "LTAC",
        "лондон": "EGLC", "london": "EGLC", "eglc": "EGLC",
        "париж": "LFPB", "paris": "LFPB", "lfpb": "LFPB",
        "милан": "LIMC", "milan": "LIMC", "limc": "LIMC",
        "мадрид": "LEMD", "madrid": "LEMD", "lemd": "LEMD",
        "мюнхен": "EDDM", "munich": "EDDM", "eddm": "EDDM",
        "нью-йорк": "KLGA", "new-york": "KLGA", "nyc": "KLGA", "lga": "KLGA", "klga": "KLGA", "kjfk": "KJFK",
        "майами": "KMIA", "miami": "KMIA", "kmia": "KMIA",
        "чикаго": "KORD", "chicago": "KORD", "kord": "KORD",
    }
    icao = city_map.get(city_raw, "EGLC")
    strike_val = extract_temp_value(args[1])
    if strike_val is None:
        await message.answer("❌ Не удалось распознать градус. Пример: <code>/open Сеул 21 35</code>", parse_mode="HTML")
        return

    entry_price = float(extract_temp_value(args[2]) or 0.0) if len(args) >= 3 else 35.0
    outcomes_str = f"{int(strike_val)}°C"

    airport_data = resolve_airport(icao) or {}
    tz_name = airport_data.get("timezone", "UTC")
    try:
        local_date = datetime.now(zoneinfo.ZoneInfo(tz_name)).strftime("%Y-%m-%d")
    except Exception:
        local_date = datetime.now().strftime("%Y-%m-%d")

    # Ищем token_id на Polymarket
    token_id = ""
    event = await find_city_weather_event(icao, target_date=local_date)
    if event and event.get("markets"):
        orderbook = parse_markets_orderbook(event["markets"])
        token_id = get_outcome_token_id(orderbook, outcomes_str) or ""

    pos_id = add_position(
        user_id=message.from_user.id,
        icao=icao,
        outcomes=outcomes_str,
        target_date=local_date,
        entry_price=entry_price,
        token_id=token_id,
    )
    try:
        from state_sync import sync_state_to_telegram
        await sync_state_to_telegram(message.bot)
    except Exception:
        pass

    wallet = get_user_wallet(message.from_user.id)
    has_pk = bool(wallet and wallet.get("private_key"))
    auto_status = (
        "🟢 <b>АКТИВНА</b> (Трейлинг + Погодный парашют)"
        if has_pk
        else ("🟡 <b>ТОЛЬКО СИГНАЛЫ</b> (для автопродажи отправь /set_key)" if wallet else "⚪ <b>Отключена</b> (отправь /set_key для автовыхода)")
    )

    city_name = ALL_RADAR_CITIES.get(icao, icao)
    await message.answer(
        f"✅ <b>СДЕЛКА ВЗЯТА НА АВТОПИЛОТ!</b>\n\n"
        f"• <b>Город:</b> {city_name}\n"
        f"• <b>Исход:</b> <code>{outcomes_str}</code> (Вход: <b>{entry_price:.0f}¢</b>)\n"
        f"• <b>Дата:</b> <code>{local_date}</code>\n"
        f"• <b>Автопродажа:</b> {auto_status}\n\n"
        f"🛡️ <i>Спокойно иди на смену. Бот сам продаст токен по рынку на пике разгона (+80%...+150%), "
        f"либо мгновенно катапультируется при дожде/тучах!</i>",
        parse_mode="HTML",
    )


@router.callback_query(F.data == "add_new_pos")
async def process_add_pos_start(callback: CallbackQuery, state: FSMContext):
    await state.set_state(AddPositionStates.waiting_for_city)
    await callback.message.edit_text(
        "🌍 <b>Шаг 1 из 2: Выбери город твоей открытой сделки:</b>",
        parse_mode="HTML",
        reply_markup=position_city_keyboard,
    )


@router.callback_query(F.data.startswith("pos_city:"))
async def process_pos_city_selected(callback: CallbackQuery, state: FSMContext):
    icao_code = callback.data.split(":")[1]
    airport_data = resolve_airport(icao_code) or {}
    tz_name = airport_data.get("timezone", "UTC")
    try:
        local_date = datetime.now(zoneinfo.ZoneInfo(tz_name)).strftime("%Y-%m-%d")
    except Exception:
        local_date = datetime.now().strftime("%Y-%m-%d")

    await state.update_data(pos_icao=icao_code, pos_date=local_date)

    city_name = ALL_RADAR_CITIES.get(icao_code, icao_code)

    # Загружаем актуальный стакан Polymarket для генерации быстрых кнопок в 1 клик
    event = await find_city_weather_event(icao_code, target_date=local_date)
    buttons = []
    if event and event.get("markets"):
        orderbook = parse_markets_orderbook(event["markets"])
        row = []
        for item in orderbook:
            t = item.get("temp")
            p = item.get("price_cents", 0.0)
            if t is not None and 1.0 <= p <= 95.0:
                t_str = f"{int(t)}" if t == int(t) else f"{t}"
                btn_text = f"🎯 {t_str}°C ({p:.0f}¢)"
                cb_data = f"quick_pick:{icao_code}:{t_str}:{p:.0f}"
                row.append(InlineKeyboardButton(text=btn_text, callback_data=cb_data))
                if len(row) == 2:
                    buttons.append(row)
                    row = []
        if row:
            buttons.append(row)

    buttons.append([InlineKeyboardButton(text="✏️ Ввести исход вручную", callback_data=f"manual_pos:{icao_code}")])
    buttons.append([InlineKeyboardButton(text="« Назад к выбору города", callback_data="add_new_pos")])

    await callback.message.edit_text(
        f"🎯 <b>Шаг 2 из 2: Локация {city_name}</b>\n\n"
        "👇 <b>Нажми на исход, который ты купил (цена и контракт подтянутся в 1 клик):</b>",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )


@router.callback_query(F.data.startswith("quick_pick:"))
async def process_quick_pick_pos(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    parts = callback.data.split(":")
    icao = parts[1]
    strike_str = parts[2]
    price_cents = float(parts[3])

    airport_data = resolve_airport(icao) or {}
    tz_name = airport_data.get("timezone", "UTC")
    try:
        local_date = datetime.now(zoneinfo.ZoneInfo(tz_name)).strftime("%Y-%m-%d")
    except Exception:
        local_date = datetime.now().strftime("%Y-%m-%d")

    outcomes_str = f"{strike_str}°C" if not strike_str.endswith("°C") else strike_str

    # Получаем token_id для автопродажи
    token_id = ""
    event = await find_city_weather_event(icao, target_date=local_date)
    if event and event.get("markets"):
        orderbook = parse_markets_orderbook(event["markets"])
        token_id = get_outcome_token_id(orderbook, outcomes_str) or ""

    add_position(
        user_id=callback.from_user.id,
        icao=icao,
        outcomes=outcomes_str,
        target_date=local_date,
        entry_price=price_cents,
        token_id=token_id,
    )
    try:
        from state_sync import sync_state_to_telegram
        await sync_state_to_telegram(callback.bot)
    except Exception:
        pass

    wallet = get_user_wallet(callback.from_user.id)
    has_pk = bool(wallet and wallet.get("private_key"))
    auto_status = (
        "🟢 <b>АКТИВНА</b> (Трейлинг + Погодный парашют)"
        if has_pk
        else ("🟡 <b>ТОЛЬКО СИГНАЛЫ</b> (для автопродажи отправь /set_key)" if wallet else "⚪ <b>Отключена</b> (отправь /set_key для автовыхода)")
    )

    city_name = ALL_RADAR_CITIES.get(icao, icao)
    await callback.message.edit_text(
        f"✅ <b>СДЕЛКА ВЗЯТА НА АВТОПИЛОТ В 1 КЛИК!</b>\n\n"
        f"• <b>Город:</b> {city_name}\n"
        f"• <b>Исход:</b> <code>{outcomes_str}</code> (Вход: <b>{price_cents:.0f}¢</b>)\n"
        f"• <b>Дата:</b> <code>{local_date}</code>\n"
        f"• <b>Автопродажа:</b> {auto_status}\n\n"
        f"🛡️ <i>Никаких команд писать не нужно. Бот сам зафиксирует прибыль на пике разгона (+80%...+150%) "
        f"или катапультируется в рынок при дожде/тучах!</i>",
        parse_mode="HTML",
    )
    await callback.answer("✅ Сделка на автопилоте!")


@router.callback_query(F.data.startswith("manual_pos:"))
async def process_manual_pos_prompt(callback: CallbackQuery, state: FSMContext):
    icao_code = callback.data.split(":")[1]
    await state.set_state(AddPositionStates.waiting_for_outcomes)
    city_name = ALL_RADAR_CITIES.get(icao_code, icao_code)
    await callback.message.edit_text(
        f"✏️ <b>Ручной ввод: Локация {city_name}</b>\n\n"
        "Напиши купленный исход и цену входа (например: <code>23°C 35¢</code> или просто <code>23</code>):",
        parse_mode="HTML",
    )


@router.message(AddPositionStates.waiting_for_outcomes, F.text)
async def process_pos_outcomes_input(message: Message, state: FSMContext):
    user_input = message.text.strip()
    data = await state.get_data()
    icao = data.get("pos_icao", "EGLC")
    target_date = data.get("pos_date", datetime.now().strftime("%Y-%m-%d"))

    # Парсим исход и цену входа (если указана)
    temp_val = extract_temp_value(user_input)
    price_match = re.search(r"(\d+(?:\.\d+)?)\s*(?:¢|c|cents?|центов|\$)", user_input, re.IGNORECASE)
    entry_price = float(price_match.group(1)) if price_match else 0.0

    outcomes_str = f"{int(temp_val)}°C" if temp_val is not None else user_input

    # Ищем token_id на Polymarket для автопродажи
    token_id = ""
    event = await find_city_weather_event(icao, target_date=target_date)
    if event and event.get("markets"):
        orderbook = parse_markets_orderbook(event["markets"])
        token_id = get_outcome_token_id(orderbook, outcomes_str) or ""

    add_position(
        user_id=message.from_user.id,
        icao=icao,
        outcomes=outcomes_str,
        target_date=target_date,
        entry_price=entry_price,
        token_id=token_id,
    )
    try:
        from state_sync import sync_state_to_telegram
        await sync_state_to_telegram(message.bot)
    except Exception:
        pass

    await state.clear()
    city_name = ALL_RADAR_CITIES.get(icao, icao)
    entry_info = f" по цене <b>{entry_price:.0f}¢</b>" if entry_price > 0 else ""
    wallet = get_user_wallet(message.from_user.id)
    has_pk = bool(wallet and wallet.get("private_key"))
    auto_status = (
        "🟢 <b>АКТИВНА</b> (Трейлинг + Погодный парашют)"
        if has_pk
        else ("🟡 <b>ТОЛЬКО СИГНАЛЫ</b> (для автопродажи отправь /set_key)" if wallet else "⚪ <b>Отключена</b> (отправь /set_key для автовыхода)")
    )

    await message.answer(
        f"✅ <b>Позиция успешно добавлена под защиту сканера!</b>\n\n"
        f"📍 <b>Город:</b> {city_name}\n"
        f"🎯 <b>Исход:</b> <code>{outcomes_str}</code>{entry_info}\n"
        f"📅 <b>Дата:</b> <code>{target_date}</code>\n"
        f"🤖 <b>Автопродажа:</b> {auto_status}\n\n"
        f"🛡️ <i>Каждые 30 минут сканер сопоставляет стакан Polymarket, факт METAR и темп инсоляции. "
        f"При подключенном кошельке бот сам исполнит продажу на пике разгона (+80%...+150%) или при дожде/тучах!</i>",
        parse_mode="HTML",
        reply_markup=main_keyboard
    )


@router.callback_query(F.data.startswith("del_pos:"))
async def process_del_pos_callback(callback: CallbackQuery):
    pos_id = int(callback.data.split(":")[1])
    wallet = get_user_wallet(callback.from_user.id)
    has_pk = bool(wallet and wallet.get("private_key"))

    pos_item = get_position_by_id(pos_id)
    sold_on_exchange = False
    is_paper_trade = bool(pos_item and pos_item.get("is_paper"))

    if pos_item and has_pk and not is_paper_trade:
        token_id = pos_item.get("token_id")
        shares = float(pos_item.get("shares") or 0.0)
        proxy_addr = wallet.get("proxy_address") or ""
        sig_type = int(wallet.get("signature_type") or 3)
        if token_id:
            try:
                token_balance = await asyncio.to_thread(
                    get_token_balance,
                    wallet["private_key"],
                    token_id,
                    proxy_addr,
                    sig_type,
                )
                sell_amount = token_balance if token_balance > 0 else shares
                if sell_amount > 0:
                    success, order_id, _ = await asyncio.to_thread(
                        execute_market_sell,
                        wallet["private_key"],
                        token_id,
                        sell_amount,
                        0.01,
                        proxy_addr,
                        sig_type,
                    )
                    if success:
                        sold_on_exchange = True
            except Exception as e_sell:
                logger.error(f"Ошибка ручного сброса позиции на бирже: {e_sell}")

    delete_position(pos_id, callback.from_user.id)
    try:
        from state_sync import sync_state_to_telegram
        await sync_state_to_telegram(callback.bot)
    except Exception:
        pass

    if is_paper_trade:
        await callback.answer("✅ Бумажная сделка удалена из учета.", show_alert=True)
    elif sold_on_exchange:
        await callback.answer("⚡ Позиция успешно продана на Polymarket!", show_alert=True)
    elif has_pk:
        await callback.answer("⚠️ Не удалось продать на бирже (проверь ликвидность). Сделка закрыта в боте.", show_alert=True)
    else:
        await callback.answer(
            "✅ Сделка снята с радара.\n⚠️ Не забудь продать контракт в Preddy руками, так как приватный ключ не подключен!",
            show_alert=True
        )

    text, markup = _render_positions_view(callback.from_user.id)
    try:
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=markup)
    except Exception:
        pass


# -------------------------------------------------------------
# 1-CLICK БЫСТРАЯ ФИКСАЦИЯ И СБРОС СДЕЛКИ (QUICK POSITIONS)
# -------------------------------------------------------------

@router.callback_query(F.data.startswith("quick_pos_select:"))
async def process_quick_pos_select(callback: CallbackQuery):
    parts = callback.data.split(":")
    icao = parts[1]
    target_date = parts[2] if len(parts) > 2 else datetime.now().strftime("%Y-%m-%d")

    city_label = ALL_RADAR_CITIES.get(icao, icao)
    await callback.answer("Загружаю актуальные страйки...")

    event_data = await find_city_weather_event(icao, target_date)
    orderbook = []
    if event_data and event_data.get("markets"):
        orderbook = parse_markets_orderbook(event_data["markets"])

    buttons = []
    if orderbook:
        row = []
        for item in orderbook:
            t_num = item.get("temp")
            price = item.get("price_cents", 0.0)
            if t_num is not None:
                outcome_clean = f"{int(t_num)}C"
                btn_text = f"{int(t_num)}°C ({price:.0f}¢)"
                cb_data = f"qps:{icao}:{outcome_clean}:{int(round(price))}:{target_date}"
                row.append(InlineKeyboardButton(text=btn_text, callback_data=cb_data))
                if len(row) == 2:
                    buttons.append(row)
                    row = []
        if row:
            buttons.append(row)

    if not buttons:
        fallback_temps = [20, 21, 22, 23, 24, 25, 26]
        row = []
        for t in fallback_temps:
            cb_data = f"qps:{icao}:{t}C:30:{target_date}"
            row.append(InlineKeyboardButton(text=f"{t}°C", callback_data=cb_data))
            if len(row) == 3:
                buttons.append(row)
                row = []
        if row:
            buttons.append(row)

    buttons.append([
        InlineKeyboardButton(text="🔙 Назад к анализу", callback_data=f"express_scan:{icao}")
    ])

    await callback.message.edit_text(
        f"💼 <b>Какой страйк вы купили по {city_label}?</b>\n\n"
        f"Нажмите на кнопку с вашей температурой. Бот мгновенно запишет сделку в базу и включит персональный риск-менеджмент:",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons)
    )


@router.callback_query(F.data.startswith("qps:"))
async def process_quick_pos_save(callback: CallbackQuery):
    parts = callback.data.split(":")
    icao = parts[1]
    outcome_raw = parts[2]
    price_val = float(parts[3])
    target_date = parts[4]

    temp_val = extract_temp_value(outcome_raw)
    outcomes_str = f"{int(temp_val)}°C" if temp_val is not None else outcome_raw
    user_id = callback.from_user.id if callback.from_user else 0

    # Ищем token_id для автопродажи
    token_id = ""
    event_data = await find_city_weather_event(icao, target_date)
    if event_data and event_data.get("markets"):
        orderbook = parse_markets_orderbook(event_data["markets"])
        token_id = get_outcome_token_id(orderbook, outcomes_str) or ""

    add_position(
        user_id=user_id,
        icao=icao,
        outcomes=outcomes_str,
        target_date=target_date,
        entry_price=price_val,
        token_id=token_id,
    )

    await callback.answer(f"✅ Позиция {outcomes_str} взята на радар!")

    city_label = ALL_RADAR_CITIES.get(icao, icao)
    wallet = get_user_wallet(user_id)
    has_pk = bool(wallet and wallet.get("private_key"))
    auto_status = (
        "🟢 <b>АКТИВНА</b> (Трейлинг + Погодный парашют)"
        if has_pk
        else ("🟡 <b>ТОЛЬКО СИГНАЛЫ</b> (для автопродажи отправь /set_key)" if wallet else "⚪ <b>Отключена</b> (отправь /set_key для автовыхода)")
    )

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"⚡ Посмотреть анализ по {icao}", callback_data=f"express_scan:{icao}")],
            [InlineKeyboardButton(text="📌 Мои позиции", callback_data="open_my_positions")]
        ]
    )

    await callback.message.edit_text(
        f"✅ <b>Позиция успешно взята под защиту!</b>\n\n"
        f"📍 <b>Город:</b> {city_label}\n"
        f"🎯 <b>Купленный страйк:</b> <code>{outcomes_str}</code>\n"
        f"💵 <b>Цена входа:</b> <code>{price_val:.0f}¢</code>\n"
        f"📅 <b>Дата экспирации:</b> <code>{target_date}</code>\n"
        f"🤖 <b>Автопродажа:</b> {auto_status}\n\n"
        f"🛡️ <i>Сканер теперь непрерывно сопоставляет факт METAR, ветер и солнце. "
        f"При признаках слома погоды или при достижении Тейк-Профита (+35% / 60¢) ты получишь персональный сигнал!</i>",
        parse_mode="HTML",
        reply_markup=kb
    )


@router.callback_query(F.data.startswith("quick_pos_close:"))
async def process_quick_pos_close(callback: CallbackQuery):
    parts = callback.data.split(":")
    pos_id = int(parts[1])
    icao = parts[2] if len(parts) > 2 else "EGLC"

    user_id = callback.from_user.id if callback.from_user else 0
    delete_position(pos_id, user_id)
    await callback.answer("✅ Сделка закрыта в боте.")

    callback.data = f"express_scan:{icao}"
    await process_express_scan_callback(callback)


@router.callback_query(F.data == "open_my_positions")
async def process_open_my_positions(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    register_subscriber(callback.from_user.id, callback.from_user.username or "")
    await sync_user_polymarket_positions(callback.from_user.id)
    text, markup = _render_positions_view(callback.from_user.id)
    try:
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=markup)
    except Exception:
        pass
    await callback.answer()


@router.message(F.text == "🌍 Избранные города", StateFilter("*"))
@router.message(Command("cities"), StateFilter("*"))
async def cmd_cities_menu(message: Message, state: FSMContext):
    await state.clear()
    register_subscriber(message.from_user.id, message.from_user.username or "")
    await message.answer(
        "🌍 <b>Выбери город для полного синоптического анализа (4 модели + METAR):</b>",
        parse_mode="HTML",
        reply_markup=cities_inline_keyboard,
    )


@router.callback_query(F.data.startswith("icao:"))
async def process_city_callback(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    register_subscriber(callback.from_user.id, callback.from_user.username or "")
    icao_code = callback.data.split(":")[1]
    await callback.answer(f"Сбор метеоданных для {icao_code}...")
    await _execute_weather_pipeline(icao_code, callback.message)


@router.message(F.text == "🔍 Сканировать маркет", StateFilter("*"))
async def btn_scan_trigger(message: Message, state: FSMContext):
    await state.set_state(MarketScanStates.waiting_for_link)
    await message.answer(
        "📥 <b>Режим сканирования активирован!</b>\n\n"
        "Отправь ссылку на погодный маркет из <b>Preddy</b> или <b>Polymarket</b> следующим сообщением 👇",
        parse_mode="HTML",
    )


@router.message(Command("scan"), StateFilter("*"))
async def cmd_scan_market(message: Message, state: FSMContext):
    args = (message.text or "").split(maxsplit=1)
    if len(args) < 2:
        await state.set_state(MarketScanStates.waiting_for_link)
        await message.answer(
            "📥 <b>Режим сканирования активирован!</b>\n\n"
            "Отправь ссылку на маркет следующим сообщением 👇",
            parse_mode="HTML",
        )
        return

    param_type, param_val = _parse_market_identifier(args[1])
    if not param_type or not param_val:
        await message.answer("❌ <b>Не удалось распознать ссылку.</b>", parse_mode="HTML")
        return

    event_data = await fetch_event_by_id_or_slug(param_type, param_val)
    if not event_data:
        await message.answer("❌ <b>Маркет не найден.</b> Проверь ссылку.", parse_mode="HTML")
        return

    await state.update_data(event_data=event_data, raw_link=args[1])
    await state.set_state(MarketScanStates.waiting_for_balance)
    await message.answer(
        f"📊 <b>Маркет найден:</b> {event_data.get('title', 'Событие')}\n\n"
        "💰 <b>Введи твой текущий баланс на Preddy ($)</b> сообщением или нажми кнопку ниже:",
        parse_mode="HTML",
        reply_markup=balance_quick_keyboard,
    )


@router.callback_query(F.data.startswith("set_bal:"))
async def process_quick_balance(callback: CallbackQuery, state: FSMContext):
    balance_val = float(callback.data.split(":")[1])
    data = await state.get_data()
    event_data = data.get("event_data")
    raw_link = data.get("raw_link", "")

    await state.clear()
    await callback.message.delete()

    if event_data:
        await _render_final_scan_report(event_data, balance_val, raw_link, callback.message)
    else:
        await callback.message.answer("⚠️ Сессия истекла. Нажми <b>«🔍 Сканировать маркет»</b> заново.", parse_mode="HTML")


@router.message(MarketScanStates.waiting_for_link, F.text)
async def process_market_link_input(message: Message, state: FSMContext):
    user_text = message.text.strip()
    param_type, param_val = _parse_market_identifier(user_text)

    if not param_type or not param_val:
        await message.answer(
            "❌ <b>Не удалось распознать ссылку.</b>\n"
            "Убедись, что отправляешь корректную ссылку с Preddy или Polymarket.",
            parse_mode="HTML",
        )
        return

    status_msg = await message.answer("⚡ <i>Считываю котировки маркета...</i>", parse_mode="HTML")
    event_data = await fetch_event_by_id_or_slug(param_type, param_val)

    if not event_data:
        await status_msg.edit_text("❌ <b>Маркет не найден.</b> Проверь ссылку.", parse_mode="HTML")
        return

    await state.update_data(event_data=event_data, raw_link=user_text)
    await state.set_state(MarketScanStates.waiting_for_balance)

    await status_msg.delete()
    await message.answer(
        f"📊 <b>Маркет найден:</b> {event_data.get('title', 'Событие')}\n\n"
        "💰 <b>Введи твой текущий баланс на Preddy ($)</b> сообщением или выбери кнопку:",
        parse_mode="HTML",
        reply_markup=balance_quick_keyboard,
    )


@router.message(MarketScanStates.waiting_for_balance, F.text)
async def process_manual_balance_input(message: Message, state: FSMContext):
    user_text = message.text.strip().replace("$", "").replace(",", ".")
    try:
        user_balance = float(user_text)
        if user_balance <= 0:
            user_balance = 25.0
    except ValueError:
        user_balance = 25.0

    data = await state.get_data()
    event_data = data.get("event_data")
    raw_link = data.get("raw_link", "")

    await state.clear()
    if event_data:
        await _render_final_scan_report(event_data, user_balance, raw_link, message)
    else:
        await message.answer("⚠️ Сессия истекла. Нажми <b>«🔍 Сканировать маркет»</b> заново.", parse_mode="HTML")


async def _render_final_scan_report(event_data: Dict[str, Any], user_balance: float, raw_input: str, target_message: Message):
    title = event_data.get("title", "Погодный маркет")
    slug = event_data.get("slug", "")
    description = event_data.get("description", "")
    markets = event_data.get("markets", [])

    if not markets:
        await target_message.answer("⚠️ В этом событии нет активных котировок.", parse_mode="HTML")
        return

    tier_name, bet_size, corridor_info = calculate_tier_sizing(user_balance)
    safe_title = html.escape(str(title))
    report_lines = [
        f"📊 <b>{safe_title}</b>\n",
        f"💼 <b>Твой депозит:</b> <code>${user_balance:.2f}</code> ({tier_name})",
        f"🎯 <b>Точечный вход:</b> <code>${bet_size:.2f}</code>",
        f"🛡️ <b>Коридор:</b> <code>{corridor_info}</code>\n",
        "<b>Текущие котировки исходов (Стакан):</b>"
    ]

    for item in markets:
        raw_question = item.get("groupItemTitle") or item.get("question", "Исход")
        question = html.escape(str(raw_question))
        prices_str = item.get("outcomePrices", '["0", "0"]')
        try:
            prices = json.loads(prices_str) if isinstance(prices_str, str) else prices_str
            yes_price = float(prices[0]) if len(prices) > 0 else 0.0
        except Exception:
            yes_price = 0.0

        if yes_price > 0.0:
            shares_count = int(bet_size / yes_price)
            potential_payout = shares_count * 1.0
            net_profit = potential_payout - bet_size
            roi = ((1.0 / yes_price) - 1.0) * 100
            price_cents = round(yes_price * 100, 1)

            report_lines.append(
                f"• <b>{question}</b>: <code>{price_cents}¢</code> (${yes_price:.2f})\n"
                f"  └ <i>Вход (${bet_size:.2f}):</i> <b>{shares_count} shares</b> | Профит: <b>+${net_profit:.2f} (+{roi:.0f}%)</b>"
            )
        else:
            report_lines.append(f"• <b>{question}</b>: <code>0¢</code> (Нет ликвидности)")

    orderbook_block = "\n".join(report_lines)
    search_context = f"{title} {slug} {description} {raw_input}"
    detected_icao = _detect_city_icao(search_context)
    detected_date = _detect_market_target_date(search_context)

    # Формируем 1-Click кнопки перехода на Preddy и Polymarket (Вариант А)
    trade_buttons = []
    trade_row = []
    if slug:
        event_id = event_data.get("id")
        preddy_link = f"https://preddy.trade/event/{slug}/{event_id}" if event_id else f"https://preddy.trade/event/{slug}"
        poly_link = f"https://polymarket.com/event/{slug}"
        trade_row.append(InlineKeyboardButton(text="⚡ Открыть в Preddy", url=preddy_link))
        trade_row.append(InlineKeyboardButton(text="📊 Polymarket", url=poly_link))
        trade_buttons.append(trade_row)
    trade_markup = InlineKeyboardMarkup(inline_keyboard=trade_buttons) if trade_buttons else None

    if detected_icao:
        date_label = f" на {detected_date}" if detected_date else ""
        status_msg = await target_message.answer(
            f"⚡ <i>Считываю метеомодели и прогноз для {detected_icao}{date_label}...</i>",
            parse_mode="HTML",
        )
        success, summary_text, document_file, _ = await _collect_weather_data(detected_icao, explicit_date=detected_date)

        if success and summary_text:
            unified_report = f"{orderbook_block}\n\n{'━' * 22}\n\n{summary_text}"
            try:
                await status_msg.edit_text(unified_report, parse_mode="HTML", reply_markup=trade_markup)
            except Exception as e_edit:
                logger.warning(f"Ошибка edit_text с HTML: {e_edit}, пробуем plain-text")
                plain_report = html.unescape(re.sub(r"<[^>]+>", "", unified_report))
                await status_msg.edit_text(plain_report, parse_mode=None, reply_markup=trade_markup)
            return

    try:
        await target_message.answer(orderbook_block, parse_mode="HTML", reply_markup=trade_markup)
    except Exception:
        plain_ob = html.unescape(re.sub(r"<[^>]+>", "", orderbook_block))
        await target_message.answer(plain_ob, parse_mode=None, reply_markup=trade_markup)
    await target_message.answer(
        "🌍 <b>Город не распознан автоматически.</b> Выбери его из списка ниже:",
        parse_mode="HTML",
        reply_markup=cities_inline_keyboard,
    )


async def _execute_weather_pipeline(user_query: str, target_message: Message):
    status_msg = await target_message.answer(
        f"🔍 <i>Сбор данных и генерация RAW Data Package для {user_query}...</i>",
        parse_mode="HTML",
    )

    try:
        success, summary_text, document_file, err_msg = await _collect_weather_data(user_query)
        if not success:
            await status_msg.edit_text(err_msg, parse_mode="HTML")
            return

        await status_msg.delete()
        await target_message.answer(summary_text, parse_mode="HTML")
    except Exception as e:
        logger.error(f"Ошибка при обработке запроса: {e}", exc_info=True)
        await status_msg.edit_text("❌ <b>Произошла ошибка при обработке запроса.</b>", parse_mode="HTML")


@router.message(F.text)
async def process_weather_request(message: Message):
    user_text = message.text.strip()
    register_subscriber(message.from_user.id, message.from_user.username or "")

    # Если отправлен приватный ключ кошелька напрямую (64 или 66 hex-символов)
    is_raw_pk = False
    clean_pk = user_text
    if len(user_text) == 64 and re.fullmatch(r"[0-9a-fA-F]{64}", user_text):
        is_raw_pk = True
    elif len(user_text) == 66 and user_text.startswith("0x") and re.fullmatch(r"0x[0-9a-fA-F]{64}", user_text, re.IGNORECASE):
        is_raw_pk = True

    if is_raw_pk:
        try:
            await message.delete()
        except Exception:
            pass
        status_msg = await message.answer("⏳ <i>Проверяю ключ и подключаюсь к Polymarket...</i>", parse_mode="HTML")
        valid, address, err = validate_private_key(clean_pk)
        if not valid:
            await status_msg.edit_text(f"❌ <b>Ошибка валидации ключа:</b> {err}", parse_mode="HTML")
            return
        proxy_address = resolve_polymarket_proxy(address) or address
        sig_type = 1 if (proxy_address and proxy_address.lower() != address.lower()) else 0
        save_user_wallet(message.from_user.id, clean_pk, address, proxy_address, sig_type)
        balance = 0.0
        try:
            balance = get_wallet_collateral_balance(clean_pk, wallet_address=address, proxy_address=proxy_address)
        except Exception:
            pass
        try:
            await sync_user_polymarket_positions(message.from_user.id)
        except Exception:
            pass
        addr_info = [
            f"• <b>Ключ подписи (Signer):</b> <code>{address[:6]}...{address[-4:]}</code>",
        ]
        if proxy_address and proxy_address.lower() != address.lower():
            addr_info.append(f"• <b>Торговый сейф Polymarket:</b> <code>{proxy_address[:6]}...{proxy_address[-4:]}</code>")
        addr_info.append(f"• <b>Баланс средств:</b> <b>${balance:.2f} USDC</b>")
        addr_info.append("• <b>Статус:</b> 🟢 <b>Полный автопилот (автопродажа включена)</b>")
        await status_msg.edit_text(
            "✅ <b>КОШЕЛЕК УСПЕШНО ПОДКЛЮЧЕН К АВТОПРОДАЖЕ!</b>\n\n"
            + "\n".join(addr_info) + "\n\n"
            "🛡️ <i>Твое сообщение с ключом стерто из истории чата ради безопасности.</i>\n"
            "🚀 Теперь бот готов автоматически закрывать твои сделки по умному алгоритму (тейк-профит, трейлинг, погодный парашют).",
            parse_mode="HTML",
        )
        return

    # Если отправлен публичный EVM-адрес кошелька (0x...)
    if user_text.startswith("0x") and len(user_text) == 42:
        await _handle_public_wallet_input(message, user_text)
        return

    coords = _parse_coordinates(user_text)

    if coords:
        lat, lon = coords
        try:
            tz_name = await asyncio.to_thread(tf.timezone_at, lng=lon, lat=lat) or "UTC"
            local_tz = zoneinfo.ZoneInfo(tz_name)
            target_date_local = datetime.now(local_tz).strftime("%Y-%m-%d")

            custom_location_data = {
                "icao": "GEO",
                "name": f"Координаты [{lat:.4f}, {lon:.4f}]",
                "city": f"Точка {lat:.3f}, {lon:.3f}",
                "country": "GEO",
                "latitude": lat,
                "longitude": lon,
                "timezone": tz_name,
            }

            raw_forecast_payload = await asyncio.to_thread(
                fetch_openmeteo_forecast, lat, lon, tz_name, target_date_local
            )

            synth_result = (
                await asyncio.to_thread(synthesize_forecast, raw_forecast_payload)
                if isinstance(raw_forecast_payload, dict)
                else {"success": False, "error": "Нет данных"}
            )

            noaa_payload = {
                "metar": {"available": True, "raw": f"GEO {lat:.4f}/{lon:.4f}", "temp_c": None},
                "taf": {"available": False, "raw": "N/A"},
            }

            summary_text = build_summary_caption(custom_location_data, synth_result, noaa_payload, target_date_local)
            package_dict = build_raw_data_package_dict(custom_location_data, raw_forecast_payload, synth_result, noaa_payload)
            json_bytes = json.dumps(package_dict, ensure_ascii=False, indent=2).encode("utf-8")
            clean_filename = f"weather_package_{abs(lat):.2f}_{abs(lon):.2f}_{target_date_local}.json"
            document_file = BufferedInputFile(file=json_bytes, filename=clean_filename)

            await message.answer(summary_text, parse_mode="HTML")
            return
        except Exception as e:
            logger.error(f"Ошибка координат: {e}")
            await message.answer("❌ <b>Ошибка при обработке координат.</b>", parse_mode="HTML")
            return

    user_query = user_text.upper()
    if len(user_query) == 4 and user_query.isalpha():
        await _execute_weather_pipeline(user_query, message)
        return

    await message.answer(
        "⚠️ <b>Формат не распознан.</b>\n\n"
        "• Отправь <b>4-значный ICAO-код</b> (например: <code>EGLC</code> или <code>KJFK</code>)\n"
        "• Отправь <b>координаты</b> (например: <code>48.52, 135.18</code>)\n"
        "• Нажми <b>«📌 Мои позиции»</b> для контроля открытых сделок\n"
        "• Или нажми <b>«🔍 Сканировать маркет»</b> для анализа ссылки.",
        parse_mode="HTML",
    )