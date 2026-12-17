"""
Модуль единого автоматического сканера метеоданных и динамики рынков (Auto Scanner v7.1).

Регламент работы:
1. Синхронизация с METAR (строго 2 раза в час):
   Европейские и азиатские станции выпускают сводки в :00 и :30 (в NOAA гарантированно поступают к :07 и :37).
   Дайджест отправляется строго в :07 и :37 минут каждого часа (ХБР / UTC).
   Никакого спама при перезапусках: сон точно рассчитывается до ближайшей точки :07 или :37.
2. Тайм-фильтр:
   Активен строго с 10:00 до 00:00 по времени Хабаровска (UTC+10).
   В ночные часы (00:00–10:00 ХБР) сканер спит до 10:07.
3. Устранение ложного СКИПа из-за ночного выхолаживания:
   - Если местное время станции LT < 09:00: расчет темпа и триггер физического слома
     НЕ переводят рынок в СКИП. Фиксируется только утренняя база (Morning Floor),
     а статус рынка стабилен: 🟡 ПОТЕНЦИАЛ ВХОДА (Ожидание старта инсоляции).
   - Триггер физического слома прогрева (темп < +0.4°C/ч при BKN/OVC) активируется
     СТРОГО в окне активной дневной инсоляции: с 10:30 LT до 15:00 LT.
4. Единый дайджест:
   Все избранные города объединяются в ОДИН пост.
   - Первое сообщение дня (10:07 ХБР): «🌅 НОВЫЙ ТОРГОВЫЙ ДЕНЬ | БАЗОВЫЙ ПРОГНОЗ ([ДАТА])».
   - Последующие (каждые :07 и :37): «🔄 ОБНОВЛЕНИЕ НА HH:MM ХБР | ДИНАМИКА».
5. Персонализация позиций (positions.db):
   При наличии открытой сделки блок города дополняется PnL, триггерами Тейк-Профита (>= +35% / >= 60¢),
   Тайм-Стопа (13:30 LT) и дневного физического слома. Без сделки слово «CASHOUT» не используется.
"""

import asyncio
import ctypes
from datetime import datetime, timedelta, timezone
import gc
import html
import logging
import math
import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple
import zoneinfo

from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, BufferedInputFile

import config
from airport_resolver import resolve_airport
from database import (
    get_all_active_positions,
    get_all_subscribers,
    set_bot_state,
    get_bot_state,
    get_user_wallet,
    update_position_trailing,
    update_position_alert,
    close_position_with_exit,
    add_position,
    get_trading_mode,
    get_user_positions,
    get_user_positions_split,
    get_position_by_id,
    get_trading_stats,
    is_position_closed_today,
    record_daily_action,
    generate_daily_audit_report,
    calculate_risk_managed_order_size,
    get_paper_balance,
    get_city_daily_summary,
    get_closed_positions_by_session,
    get_trade_sync_lock,
)
from noaa_service import get_noaa_package, get_metar_batch
from openmeteo_service import fetch_openmeteo_forecast
from polymarket_service import (
    find_city_weather_event,
    parse_markets_orderbook,
    get_current_outcome_price,
    extract_temp_value,
    get_outcome_token_id,
    fetch_clob_token_price,
)
from clob_trader import (
    execute_market_sell,
    execute_market_buy,
    get_token_balance,
    get_wallet_collateral_balance,
)

logger = logging.getLogger("AutoScanner")

try:
    KHV_TZ = zoneinfo.ZoneInfo("Asia/Vladivostok")  # Хабаровск UTC+10
except Exception:
    from datetime import timezone
    KHV_TZ = timezone(timedelta(hours=10))

TARGET_CITIES = {
    "EGLC": "🇬🇧 Лондон (EGLC)",
    "LFPB": "🇫🇷 Париж (LFPB)",
    "LIMC": "🇮🇹 Милан (LIMC)",
    "LEMD": "🇪🇸 Мадрид (LEMD)",
    "RJTT": "🇯🇵 Токио (RJTT)",
    "KLGA": "🇺🇸 Нью-Йорк (KLGA)",
    "KMIA": "🇺🇸 Майами (KMIA)",
    "KORD": "🇺🇸 Чикаго (KORD)",
}

# Резервные города фонового радара автопокупки (проверяются на наличие ликвидного стакана и сильного сигнала)
STANDBY_AUTO_BUY_CITIES = {
    "RKSI": "🇰🇷 Сеул (RKSI)",
    "LTAC": "🇹🇷 Анкара (LTAC)",
}

# Хранилище утренней базы прогрева: icao -> {"date": "YYYY-MM-DD", "temp": float, "timestamp": float}
_MORNING_BASELINES: Dict[str, dict] = {}
_LAST_MORNING_DIGEST_DATE: Optional[str] = None
_LAST_SENT_SLOT: Optional[str] = None
_LAST_AUDIT_REPORT_DATE: Optional[str] = None
_LAST_1900_BRIEFING_DATE: Optional[str] = None
_LAST_EUROPEAN_REPORT_DATE: Optional[str] = None
_LAST_AMERICAN_REPORT_DATE: Optional[str] = None

# Инлайн-кнопки быстрого анализа под сводным сообщением
express_scan_keyboard = InlineKeyboardMarkup(
    inline_keyboard=[
        [
            InlineKeyboardButton(text="🇬🇧 Лондон EGLC", callback_data="express_scan:EGLC"),
            InlineKeyboardButton(text="🇫🇷 Париж LFPB", callback_data="express_scan:LFPB"),
        ],
        [
            InlineKeyboardButton(text="🇮🇹 Милан LIMC", callback_data="express_scan:LIMC"),
            InlineKeyboardButton(text="🇪🇸 Мадрид LEMD", callback_data="express_scan:LEMD"),
        ],
        [
            InlineKeyboardButton(text="🇯🇵 Токио RJTT", callback_data="express_scan:RJTT"),
            InlineKeyboardButton(text="🇺🇸 Нью-Йорк KLGA", callback_data="express_scan:KLGA"),
        ],
        [
            InlineKeyboardButton(text="🇺🇸 Майами KMIA", callback_data="express_scan:KMIA"),
            InlineKeyboardButton(text="🇺🇸 Чикаго KORD", callback_data="express_scan:KORD"),
        ],
        [
            InlineKeyboardButton(text="🧭 Почему вне рынка?", callback_data="btn_why_standby"),
            InlineKeyboardButton(text="📌 Мои позиции", callback_data="open_my_positions"),
        ],
        [
            InlineKeyboardButton(text="📊 Статистика", callback_data="view_trading_stats"),
        ],
    ]
)


def sanitize_telegram_html(text: str) -> str:
    """
    Экранирует недопустимые символы <, > и & для Telegram HTML-парсера,
    сохраняя при этом валидные поддерживаемые теги (<b>, <i>, <code>, <a>, <pre>, <u>, <s>, <blockquote>).
    """
    if not text:
        return ""
    # 1. Экранируем &, если это не валидная сущность (&amp;, &lt;, &gt;, &quot;)
    text = re.sub(r"&(?!(?:amp|lt|gt|quot);)", "&amp;", text)
    # 2. Экранируем <, если это не открывающий или закрывающий валидный тег Telegram
    valid_tags_pattern = r"<(?!/?(?:b|i|u|s|code|pre|a|strong|em|ins|strike|del|span|blockquote|tg-spoiler)(?:\s+[^>]*)?>)"
    text = re.sub(valid_tags_pattern, "&lt;", text, flags=re.IGNORECASE)
    return text


def is_khv_active_hours() -> bool:
    """Круглосуточный режим 24/7 без ночной спячки."""
    return True


def get_current_digest_slot(now_khv: datetime) -> Optional[str]:
    """
    Определяет текущий актуальный 30-минутный слот (:07 или :37) в круглосуточном режиме 24/7.
    Покрывает непрерывный диапазон времени, исключая пропуски из-за сетевых задержек или перезапусков сервера.
    """
    if 7 <= now_khv.minute < 37:
        return f"{now_khv.strftime('%Y-%m-%d %H')}:07"
    elif now_khv.minute >= 37:
        return f"{now_khv.strftime('%Y-%m-%d %H')}:37"
    else:
        # До 07 минут текущего часа актуальным слотом является :37 предыдущего часа
        prev_hour = now_khv - timedelta(hours=1)
        return f"{prev_hour.strftime('%Y-%m-%d %H')}:37"


def get_next_sleep_seconds(now: datetime) -> Tuple[float, datetime, str]:
    """
    Рассчитывает целевое время следующей контрольной точки (:07 или :37)
    и точное количество секунд сна до неё в круглосуточном режиме 24/7.
    С буфером в 2 секунды (:07:02 / :37:02) для гарантированного получения самых свежих данных NOAA METAR.
    """
    if now.minute < 7 or (now.minute == 7 and now.second < 2):
        target = now.replace(minute=7, second=2, microsecond=0)
    elif now.minute < 37 or (now.minute == 37 and now.second < 2):
        target = now.replace(minute=37, second=2, microsecond=0)
    else:
        next_hour = now + timedelta(hours=1)
        target = next_hour.replace(minute=7, second=2, microsecond=0)

    sleep_secs = (target - now).total_seconds()
    if sleep_secs <= 0.1:
        if now.minute < 37:
            target = now.replace(minute=37, second=2, microsecond=0)
        else:
            next_hour = now + timedelta(hours=1)
            target = next_hour.replace(minute=7, second=2, microsecond=0)
        sleep_secs = max(1.0, (target - now).total_seconds())

    slot_key = target.strftime("%Y-%m-%d %H:%M")
    return sleep_secs, target, slot_key


async def send_daily_audit_report_to_user(bot: Bot, user_id: int, date_str: str = "") -> None:
    """
    Формирует и отправляет Единый суточный аудиторский отчет конкретному пользователю.
    Включает сделки по ВСЕМ секторам (Европа, США, Азия) и прикрепляет файл аудита.
    """
    now_khv = datetime.now(KHV_TZ)
    if not date_str:
        date_str = now_khv.strftime("%Y-%m-%d")

    yesterday_str = (now_khv - timedelta(days=1)).strftime("%Y-%m-%d")
    dates_scope = [yesterday_str, date_str]

    eu_icaos = ["EGLC", "LFPB", "LIMC", "LEMD"]
    us_icaos = ["KLGA", "KMIA", "KORD", "KJFK"]
    asia_icaos = ["RJTT", "RKSI", "LTAC"]

    # 1. Сводка суточного прогрева ключевых метеостанций
    dyn_blocks = []
    for reg_label, icaos_group in [
        ("🇪🇺 Европа", ["EGLC", "LFPB", "LIMC", "LEMD"]),
        ("🇺🇸 США", ["KLGA", "KMIA", "KORD"]),
        ("🇯🇵 Азия", ["RJTT"]),
    ]:
        lines = []
        for c_icao in icaos_group:
            try:
                s = await asyncio.to_thread(get_city_daily_summary, dates_scope, c_icao)
                lbl = ALL_RADAR_CITIES_MAP.get(c_icao, c_icao)
                if s and s.get("max_temp") is not None and s.get("start_temp") is not None:
                    delta_sign = "+" if s["delta"] >= 0 else ""
                    lines.append(
                        f"• <b>{lbl}</b>: старт <code>{s['start_temp']:.1f}°C</code> ➔ пик <b>{s['max_temp']:.1f}°C</b> ({delta_sign}{s['delta']:.1f}°C)"
                    )
            except Exception:
                pass
        if lines:
            dyn_blocks.append(f"<b>{reg_label}:</b>\n" + "\n".join(lines))

    dyn_text = "\n\n".join(dyn_blocks) if dyn_blocks else "• Метеоданные станций зафиксированы и синхронизированы."

    # 2. Сделки пользователя по секторам
    eu_trades = await asyncio.to_thread(get_closed_positions_by_session, user_id, eu_icaos, dates_scope)
    us_trades = await asyncio.to_thread(get_closed_positions_by_session, user_id, us_icaos, dates_scope)
    asia_trades = await asyncio.to_thread(get_closed_positions_by_session, user_id, asia_icaos, dates_scope)

    def summarize_trades(trades_list):
        pnl = sum((float(t.get("pnl_cents") or 0.0) * float(t.get("shares") or 1.0)) / 100.0 for t in trades_list)
        wins = sum(1 for t in trades_list if float(t.get("pnl_cents") or 0.0) > 0)
        losses = sum(1 for t in trades_list if float(t.get("pnl_cents") or 0.0) < 0)
        return pnl, wins, losses

    eu_pnl, eu_wins, eu_losses = summarize_trades(eu_trades)
    us_pnl, us_wins, us_losses = summarize_trades(us_trades)
    asia_pnl, asia_wins, asia_losses = summarize_trades(asia_trades)

    all_trades = eu_trades + us_trades + asia_trades
    total_pnl = eu_pnl + us_pnl + asia_pnl
    total_wins = eu_wins + us_wins + asia_wins
    total_losses = eu_losses + us_losses + asia_losses
    total_trades_count = len(all_trades)
    winrate = (total_wins / total_trades_count * 100.0) if total_trades_count > 0 else 0.0

    # Блок Европы
    if eu_trades:
        eu_lines = []
        for t in eu_trades[:4]:
            pnl_v = float(t.get("pnl_cents") or 0.0)
            pnl_s = f"{'+' if pnl_v >= 0 else ''}{pnl_v:.0f}¢"
            c_name = ALL_RADAR_CITIES_MAP.get(t["icao"], t["icao"])
            eu_lines.append(f"• <b>{c_name}</b>: <code>{t['outcomes']}</code> | PnL: <b>{pnl_s}</b> ({t.get('exit_reason', 'Фиксация')})")
        if len(eu_trades) > 4:
            eu_lines.append(f"<i>...и еще {len(eu_trades)-4} сделок в прикрепленном файле</i>")
        eu_block = f"Суммарный PnL: <b>{'+' if eu_pnl >= 0 else ''}${eu_pnl:.2f} USDC</b> (Побед: {eu_wins} | Потерь: {eu_losses})\n" + "\n".join(eu_lines)
    else:
        eu_block = "🛡️ <i>Защита депозита: сомнительные европейские сетапы отсеяны, капитал сохранен.</i>"

    # Блок США
    if us_trades:
        us_lines = []
        for t in us_trades[:4]:
            pnl_v = float(t.get("pnl_cents") or 0.0)
            pnl_s = f"{'+' if pnl_v >= 0 else ''}{pnl_v:.0f}¢"
            c_name = ALL_RADAR_CITIES_MAP.get(t["icao"], t["icao"])
            us_lines.append(f"• <b>{c_name}</b>: <code>{t['outcomes']}</code> | PnL: <b>{pnl_s}</b> ({t.get('exit_reason', 'Фиксация')})")
        if len(us_trades) > 4:
            us_lines.append(f"<i>...и еще {len(us_trades)-4} сделок в прикрепленном файле</i>")
        us_block = f"Суммарный PnL: <b>{'+' if us_pnl >= 0 else ''}${us_pnl:.2f} USDC</b> (Побед: {us_wins} | Потерь: {us_losses})\n" + "\n".join(us_lines)
    else:
        us_block = "🛡️ <i>Защита депозита: ночные сетапы США строго фильтровались, капитал сохранен.</i>"

    mode = await asyncio.to_thread(get_trading_mode, user_id)

    report_msg = (
        f"📊 <b>ЕДИНЫЙ СУТОЧНЫЙ АУДИТОРСКИЙ ОТЧЕТ ({date_str})</b>\n"
        f"<i>Все рынки и сессии за 24 часа (Европа, США, Азия)</i>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n\n"
        f"🌡️ <b>ТЕМПЕРАТУРНЫЙ ПРОГРЕВ ГОРОДОВ:</b>\n"
        f"{dyn_text}\n\n"
        f"🇪🇺 <b>ЕВРОПЕЙСКИЙ РЫНОК (EGLC, LFPB, LIMC, LEMD):</b>\n"
        f"{eu_block}\n\n"
        f"🇺🇸 <b>АМЕРИКАНСКИЙ РЫНОК (KLGA, KMIA, KORD, KJFK):</b>\n"
        f"{us_block}\n\n"
    )

    if asia_trades:
        report_msg += (
            f"🇯🇵 <b>АЗИАТСКИЙ РЫНОК (RJTT, RKSI, LTAC):</b>\n"
            f"Суммарный PnL: <b>{'+' if asia_pnl >= 0 else ''}${asia_pnl:.2f} USDC</b> (Сделок: {len(asia_trades)})\n\n"
        )

    report_msg += (
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"💰 <b>ИТОГИ СУТОК:</b>\n"
        f"• Всего закрытых сделок: <b>{total_trades_count}</b>\n"
        f"• Суммарный PnL: <b>{'+' if total_pnl >= 0 else ''}${total_pnl:.2f} USDC</b>\n"
        f"• Винрейт: <b>{winrate:.1f}%</b> ({total_wins} побед / {total_losses} потерь)\n"
        f"• Режим торговли: <b>{'БОЕВОЙ (Polymarket)' if mode == 'REAL' else 'ТЕСТОВЫЙ (Бумажный)'}</b>\n"
        f"• Радар: <b>Круглосуточный мониторинг 24/7</b>"
    )

    safe_text = sanitize_telegram_html(report_msg)
    await bot.send_message(user_id, text=safe_text, parse_mode="HTML")

    # Отправка подробного аудиторского файла
    try:
        report_text, filename = await asyncio.to_thread(generate_daily_audit_report, date_str, user_id=user_id)
        doc_file = BufferedInputFile(report_text.encode("utf-8"), filename=filename)
        caption = (
            f"📄 <b>АУДИТОРСКИЙ ЖУРНАЛ ЗА СУТКИ ({date_str})</b>\n\n"
            f"Босс, полный журнал всех проверок, сделок (США + Европа) и балансов подшит в файле выше."
        )
        await bot.send_document(user_id, document=doc_file, caption=caption, parse_mode="HTML")
    except Exception as doc_err:
        logger.debug(f"Не удалось отправить файл аудита для {user_id}: {doc_err}")


async def send_daily_audit_report(bot: Bot, date_str: str = "") -> None:
    """
    Рассылает единый суточный аудиторский отчет всем подписчикам и администратору.
    """
    subscribers = await asyncio.to_thread(get_all_subscribers)
    admin_id = getattr(config, "ADMIN_CHAT_ID", None)
    all_uids = {uid for uid in subscribers if isinstance(uid, int) and uid > 100000}
    if admin_id:
        try:
            adm_int = int(admin_id)
            if adm_int > 100000:
                all_uids.add(adm_int)
        except (ValueError, TypeError):
            pass

    for uid in all_uids:
        try:
            await send_daily_audit_report_to_user(bot, uid, date_str)
            logger.info(f"Единый суточный отчет успешно доставлен пользователю {uid}.")
        except Exception as err:
            logger.error(f"Не удалось отправить единый суточный отчет пользователю {uid}: {err}")


async def send_european_session_report(bot: Bot, date_str: str = "") -> None:
    """Сохранено для обратной совместимости."""
    await send_daily_audit_report(bot, date_str)


async def send_american_session_report(bot: Bot, date_str: str = "") -> None:
    """Сохранено для обратной совместимости."""
    await send_daily_audit_report(bot, date_str)


async def send_daily_audit_file(bot: Bot, date_str: str = "") -> None:
    """Сохранено для обратной совместимости."""
    await send_daily_audit_report(bot, date_str)


def get_seasonal_heating_cutoff(month: int, icao: str = "") -> Tuple[float, str]:
    """
    Возвращает час закрытия активного солнечного прогрева (cutoff LT)
    и название сезона с учетом высоты стояния солнца, долготы города и термического лага.
    Откалибровано на основе эмпирического анализа архива Open-Meteo за 1367 дней (2023-2026):
    - Мадрид (LEMD): из-за западного сдвига долготы относительно часового пояса (UTC+1/UTC+2) 
      и высоты плато Месета (>600м) суточный пик наступает в 16:00-17:00 круглый год.
    - Лондон (EGLC): на меридиане Гринвича, пик наступает рано (зима 12:30-13:30, лето 15:30-16:30).
    - Милан (LIMC): котловина реки По, зимой застойный воздух и ранний закат за Альпы (14:00).
    - Париж (LFPB): умеренный переходный режим (зима 13:30-14:00, лето 16:30).
    """
    icao_upper = icao.strip().upper() if icao else ""

    if icao_upper == "LEMD":
        # Мадрид: стабильный пик 16:00-17:00 даже поздней осенью
        if month in (12, 1, 2):
            return 15.5, "Зима (Мадрид)"
        elif month in (10, 11):
            return 16.0, "Глубокая осень (Мадрид)"
        elif month in (9, 3):
            return 16.5, "Осень/Весна (Мадрид)"
        else:
            return 17.5, "Лето (Мадрид)"

    elif icao_upper == "LIMC":
        # Милан: зимний застой и альпийский ранний закат
        if month in (11, 12, 1):
            return 14.0, "Зима (Милан)"
        elif month in (2, 3, 10):
            return 14.5, "Осень/Весна (Милан)"
        elif month in (4, 5):
            return 15.5, "Весна (Милан)"
        else:
            return 16.0, "Лето (Милан)"

    elif icao_upper == "EGLC":
        # Лондон: Гринвичский меридиан, ранний астрономический полдень
        if month in (12, 1):
            return 13.0, "Зима (Лондон)"
        elif month in (2, 11):
            return 13.5, "Зима/Поздняя осень (Лондон)"
        elif month in (10, 9, 3):
            return 14.5, "Осень/Весна (Лондон)"
        elif month in (4, 5):
            return 15.5, "Весна (Лондон)"
        else:
            return 16.5, "Лето (Лондон)"

    elif icao_upper == "LTAC":
        # Анкара: высокое Анатолийское плато (~950 м), сухой воздух греется до 15:00-16:00 LT
        if month in (12, 1, 2):
            return 14.5, "Зима (Анкара)"
        elif month in (10, 11, 3):
            return 15.0, "Осень/Весна (Анкара)"
        else:
            return 16.5, "Лето (Анкара)"

    elif icao_upper in ("RJTT", "RKSI"):
        # Токио / Сеул: восточноазиатский муссонно-прибрежный профиль
        city_tag = "Токио" if icao_upper == "RJTT" else "Сеул"
        if month in (12, 1, 2):
            return 14.0, f"Зима ({city_tag})"
        elif month in (10, 11):
            return 14.5, f"Осень ({city_tag})"
        elif month in (9, 3):
            return 15.0, f"Осень/Весна ({city_tag})"
        else:
            return 16.0, f"Лето ({city_tag})"

    elif icao_upper in ("KMIA", "MIA"):
        # Майами: субтропическая инсоляция, прогрев до 15:00-15:30 зимой и 16:30 летом
        if month in (12, 1, 2):
            return 15.0, "Зима (Майами)"
        elif month in (10, 11, 3):
            return 15.5, "Осень/Весна (Майами)"
        else:
            return 16.5, "Лето (Майами)"

    elif icao_upper in ("KORD", "ORD"):
        # Чикаго: континентальный режим Великих озер, пик 14:30 зимой, 16:00 летом
        if month in (12, 1, 2):
            return 14.5, "Зима (Чикаго)"
        elif month in (10, 11, 3):
            return 15.0, "Осень/Весна (Чикаго)"
        else:
            return 16.0, "Лето (Чикаго)"

    elif icao_upper in ("KLGA", "KJFK", "NYC", "LGA", "JFK"):
        # Нью-Йорк: умеренно-морской прогрев, пик 14:30 зимой, 16:00 летом
        if month in (12, 1, 2):
            return 14.5, "Зима (Нью-Йорк)"
        elif month in (10, 11, 3):
            return 15.0, "Осень/Весна (Нью-Йорк)"
        else:
            return 16.0, "Лето (Нью-Йорк)"

    # Базовый дефолтный профиль (Париж и общие европейские координаты)
    if month in (12, 1, 2):
        return 13.5, "Зима"
    elif month in (10, 11):
        return 14.0, "Глубокая осень"
    elif month in (9, 3):
        return 14.5, "Осень/Весна"
    elif month in (4, 5):
        return 15.5, "Весна"
    else:  # 6, 7, 8
        return 16.5, "Лето"



def _calculate_dynamics(
    icao: str,
    current_temp: Optional[float],
    local_dt: datetime,
    current_ts: float,
) -> Tuple[str, str, float]:
    """
    Рассчитывает темп прогрева (°C/час), остаток инсоляции и числовой темп.
    До 09:00 местного времени фиксируется только утренний пол (выхолаживание),
    а числовой темп блокируется от ложных отрицательных скачков.
    Остаток прогрева рассчитывается по астрономическому сезонному окну (Seasonal Insolation Curve).
    """
    if current_temp is None:
        return "Н/Д", "Н/Д", 0.0

    today_str = local_dt.strftime("%Y-%m-%d")
    baseline = _MORNING_BASELINES.get(icao)

    if not baseline or baseline.get("date") != today_str:
        _MORNING_BASELINES[icao] = {
            "date": today_str,
            "temp": current_temp,
            "timestamp": current_ts,
        }
        baseline = _MORNING_BASELINES[icao]
    elif local_dt.hour < 9:
        # До 09:00 LT идет предрассветное выхолаживание: фиксируем минимальный утренний пол
        if current_temp < baseline["temp"]:
            baseline["temp"] = current_temp
            baseline["timestamp"] = current_ts

    # До 09:00 LT солнце еще не прогревает станцию, темп не считается за слом
    if local_dt.hour < 9:
        rate_val = 0.0
        rate_str = "Утренний пол (выхолаживание)"
    else:
        time_diff_hours = (current_ts - baseline["timestamp"]) / 3600.0
        temp_diff = current_temp - baseline["temp"]

        if time_diff_hours >= 0.4:
            rate_val = round(temp_diff / time_diff_hours, 2)
            rate_str = f"{'+' if rate_val >= 0 else ''}{rate_val:.1f}°C/ч"
        else:
            rate_val = 0.0
            rate_str = "База зафиксирована"

    local_hour = local_dt.hour + local_dt.minute / 60.0
    heating_cutoff, season_label = get_seasonal_heating_cutoff(local_dt.month, icao=icao)
    rem_hours = max(0.0, heating_cutoff - local_hour)
    if rem_hours > 0:
        cutoff_m = int((heating_cutoff % 1) * 60)
        rem_hours_str = f"{rem_hours:.1f} ч (окно до {int(heating_cutoff)}:{cutoff_m:02d} LT, {season_label})"
    else:
        rem_hours_str = f"Окно закрыто (спад инсоляции, {season_label})"

    return rate_str, rem_hours_str, rate_val


def get_cloud_ceiling_ft(raw_metar: str) -> Optional[int]:
    """
    Извлекает высоту нижней кромки сплошной/значительной облачности (BKN, OVC, VV) в футах.
    Возвращает None, если сплошной облачности нет.
    """
    matches = re.findall(r"\b(?:OVC|BKN|VV)(\d{3})\b", raw_metar)
    if not matches:
        return None
    return min(int(m) * 100 for m in matches)


def has_real_low_cloud(raw_metar: str) -> bool:
    """
    Проверяет наличие реальной низкоярусной облачности (Stratus / Low Cloud <= 3000 ft),
    которая эффективно блокирует прямую солнечную радиацию.
    """
    if "VV0" in raw_metar or " FG " in f" {raw_metar} ":
        return True
    ceiling = get_cloud_ceiling_ft(raw_metar)
    return ceiling is not None and ceiling <= 3000


def is_blocking_rain_and_clouds(raw_metar: str) -> bool:
    """
    Определяет, присутствуют ли настоящие обложные блокирующие осадки / плотный Stratus,
    убивающие дневной радиационный прогрев.
    - Высокая облачность (OVC100+ / 10 000+ ft) и кратковременная морось (-DZ / -RA) НЕ являются блокирующими.
    - Блокирующими являются:
      1) Плотный туман / вертикальная видимость (FG, VV001-003)
      2) Сильный дождь (+RA, +DZ, +SN, TSRA)
      3) Осадки (RA, DZ, SN) в сочетании с низкой слоистой облачностью (потолок <= 3500 ft)
      4) Сплошной низкий Stratus (OVC <= 2000 ft) без просветов
    """
    ceiling = get_cloud_ceiling_ft(raw_metar)

    if " FG " in f" {raw_metar} " or (ceiling is not None and ceiling <= 300):
        return True

    if any(s in raw_metar for s in ["+RA", "+DZ", "+SN", "TSRA", "+TSRA"]):
        return True

    has_precip = any(s in raw_metar for s in [" RA", " DZ", " SN", " -RA", " -DZ"])
    if has_precip and (ceiling is not None and ceiling <= 3500):
        return True

    ovc_matches = re.findall(r"\bOVC(\d{3})\b", raw_metar)
    if ovc_matches:
        min_ovc = min(int(m) * 100 for m in ovc_matches)
        if min_ovc <= 2000:
            return True

    return False


def check_weather_deterioration(
    raw_metar: str,
    temp_c: Optional[float],
    target_temp: Optional[float],
    rate_val: float,
    local_time_val: float,
    heating_cutoff: float,
) -> Tuple[bool, str]:
    """
    Проверяет, подтверждается ли просадка стакана реальным ухудшением погоды.
    Используется умным стоп-лоссом: стакан сигнализирует о возможном риске,
    но финальный вердикт на выход выносится ТОЛЬКО при реальной деградации метеоусловий.

    Если погода солнечная, прогрев идет нормальным темпом и осадков нет —
    просадка цены считается манипуляцией маркетмейкера или нехваткой ликвидности,
    и бот удерживает позицию.
    """
    # 1. Блокирующие осадки (дождь, морось, снег) или плотный туман
    if is_blocking_rain_and_clouds(raw_metar):
        return True, "блокирующие осадки или плотный туман"

    # 2. Низкая плотная облачность (Stratus <= 3000 ft) при затухающем темпе прогрева
    if has_real_low_cloud(raw_metar) and rate_val < 0.4:
        return True, "низкая плотная облачность при слабом прогреве"

    if target_temp is not None and temp_c is not None:
        gap = target_temp - temp_c
        # 3. Полная остановка или спад прогрева в дневное время при отставании от страйка
        if gap >= 1.0 and local_time_val >= 11.5 and rate_val <= 0.1:
            return True, f"прогрев остановился ({rate_val:+.1f}°C/ч при отставании {gap:.1f}°C)"

        # 4. Вторая половина дня: времени до заката мало, а разрыв непреодолим
        rem_hours = max(0.0, heating_cutoff - local_time_val)
        if rem_hours <= 1.5 and gap > 1.5 and rate_val < 0.5:
            return True, f"нехватка времени до конца окна (осталось {rem_hours:.1f}ч, отставание {gap:.1f}°C)"

    return False, ""


def get_strike_for_temp(target_val: float) -> int:
    """
    Определяет целочисленный страйк Polymarket для непрерывной целевой температуры.
    На метеостанциях (METAR) температура округляется по математическим правилам:
    значения до .5 включительно (например, 19.0..19.5) чаще закрываются в нижний страйк (19°C),
    а переход в верхний страйк (20°C) требует уверенного пробоя 19.6°C+.
    Поэтому:
    - если дробная часть < 0.6 (например, 19.0, 19.3, 19.4, 19.5) -> страйк 19°C
    - если дробная часть >= 0.6 (например, 19.6..19.9) -> страйк 20°C
    Использует math.floor для корректной работы и с отрицательными температурами.
    """
    base = math.floor(target_val)
    fraction = target_val - base
    if fraction >= 0.6:
        return base + 1
    return base


def _get_city_physics_note(icao: str, raw_metar: str, temp_c: Optional[float], local_dt: datetime) -> str:
    """Возвращает актуальную синоптическую заметку на базе квант-законов KB v8.0."""
    wind_match = re.search(r"\b(\d{3})(\d{2,3})(?:G\d{2,3})?KT\b", raw_metar)
    wdir = int(wind_match.group(1)) if wind_match else None
    wspd = int(wind_match.group(2)) if wind_match else None

    has_low_cloud = has_real_low_cloud(raw_metar)
    has_cirrus = any(c in raw_metar for c in ["CI", "CS", "FEW2", "SCT2", "FEW3", "SCT3", "NCD", "CAVOK", "CLR", "SKC"])
    blocking_rain = is_blocking_rain_and_clouds(raw_metar)

    if blocking_rain:
        return "Обложные осадки / плотный Stratus: скрытое тепло испарения блокирует подъем температуры."

    if icao == "EGLC":
        if wdir is not None and 50 <= wdir <= 120:
            return "Восточный ветер (050°-120°): холодный воздух с эстуария Темзы гасит UHI. ВЕТО на GFS! Рулит ICON (MAE 0.34°C)."
        elif wdir is not None and 190 <= wdir <= 280:
            if wspd and wspd >= 20:
                return "Шквалистый SW-ветер (≥20 kt): тепловой шлейф Лондона пробивает полосу транзитом (+1.2°C)."
            if wspd and wspd >= 8 and (9 <= local_dt.hour < 18):
                return "SW-ветер несет городской остров тепла центра Лондона (UHI активен, опора на ICON+GFS)."
            return "Слабый SW-ветер: UHI локализован, опора строго на лидер ICON."
        return "Лондон: стабильный радиационный прогрев при прозрачной атмосфере (лидер ICON)."

    elif icao == "LFPB":
        calm_str = " (Штиль ≤4 kt: ламинарный перегрев +0.4°C)" if (wspd and wspd <= 4) else ""
        if has_cirrus and not has_low_cloud:
            return f"Париж: перистые/высокие облака не блокируют солнечную радиацию (пропускание свыше 85%). Лидер ICON.{calm_str}"
        return f"Париж: приоритет ICON (MAE 0.40°C). Холодный дефект ECMWF (-1.04°C) игнорируется.{calm_str}"

    elif icao == "LIMC":
        calm_str = " (Штиль: ламинарный слой долины По +0.4°C)" if (wspd and wspd <= 4) else ""
        if has_cirrus and not has_low_cloud:
            return f"Милан: перистые облака удерживают тепло купола По. Опора строго на ICON (MAE 0.46°C).{calm_str}"
        return f"Милан: термический купол долины реки По. Абсолютный лидер ICON (ECMWF занижает на 1.0°C).{calm_str}"

    elif icao == "LEMD":
        return "Мадрид: сухое плато Месета (более 600 м). СТРОГОЕ ВЕТО на GFS (-1.01°C занижение!). Опора на ICON+0.4°C."

    elif icao == "EDDM":
        return "Мюнхен: при южном ветре (150°-210°) работает Альпийский фён (+1.2°C...+2.0°C к консенсусу)."

    elif icao == "RJTT":
        if wdir is not None and 80 <= wdir <= 160 and wspd and wspd >= 8:
            return "Токио (Ханеда): дневной морской бриз с Токийского залива (E/SE) ограничивает пик прогрева. Приоритет ICON/ECMWF."
        return "Токио (Ханеда): мощный городской остров тепла Токийской агломерации. Опора на консенсус ICON и ECMWF."

    elif icao == "RKSI":
        if wdir is not None and 220 <= wdir <= 310 and wspd and wspd >= 8:
            return "Сеул (Инчхон): морской вынос с Желтого моря (W/SW) сглаживает дневной максимум на островной станции."
        return "Сеул (Инчхон): континентальный прогрев при восточном/слабом ветре. Опора на консенсус ICON/ECMWF."

    elif icao == "LTAC":
        return "Анкара (Эсенбога): сухое Анатолийское плато (~950 м). Сильная дневная амплитуда инсоляции (аналог Мадрида), приоритет ICON+ECMWF."

    elif icao == "KJFK":
        if wdir is not None and 130 <= wdir <= 220 and wspd and wspd >= 8:
            return "Нью-Йорк (JFK): морской бриз Атлантики (SE/S) сдерживает прогрев полосы. Опора строго на ICON/ECMWF."
        if wdir is not None and 270 <= wdir <= 340 and wspd and wspd >= 10:
            return "Нью-Йорк (JFK): континентальный вынос с материка (NW/W) несет тепловой шлейф мегаполиса (+0.8°C к моделям)."
        return "Нью-Йорк (JFK): стабильный прибрежный радиационный прогрев. Приоритет консенсуса ICON и ECMWF."

    elif icao == "KMIA":
        if has_cirrus and not has_low_cloud:
            return "Майами: субтропическое солнце Флориды пробивает верхний ярус, стабильный подъем. Опора на ECMWF+ICON."
        return "Майами: морской пассатный режим Атлантики, высокая влажность сглаживает скачки. Опора на консенсус."

    elif icao == "KORD":
        if wdir is not None and 30 <= wdir <= 110 and wspd and wspd >= 7:
            return "Чикаго (О'Хара): холодный озерный бриз с оз. Мичиган (NE/E) резко режет прогрев полосы (-1.0°C)."
        if wdir is not None and 230 <= wdir <= 300:
            return "Чикаго (О'Хара): континентальный юго-западный ветер с прерий разгоняет дневной максимум (UHI активен)."
        return "Чикаго (О'Хара): классический континентальный прогрев Среднего Запада. Лидер ICON/ECMWF."

    return "Синтез эмпирических физических законов KB v8.0."


ALL_RADAR_CITIES_MAP = {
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
    "LTAC": "🇹🇷 Анкара (LTAC)",
    "UHHH": "🇷🇺 Хабаровск (UHHH)",
}


# Раздельные кэши: модели Open-Meteo (45 мин) и NOAA METAR (120 сек)
_FORECAST_CACHE: Dict[str, Dict[str, Any]] = {}  # icao -> {"ts": float, "data": dict}
_NOAA_CACHE: Dict[str, Dict[str, Any]] = {}      # icao -> {"ts": float, "data": dict}
_WEATHER_METRICS_CACHE: Dict[str, Dict[str, Any]] = {}

# Таймеры дебаунса для защиты от выбивания стопов маркетмейкером: pos_id -> timestamp_начала_падения
_POSITION_DROP_TRACKER: Dict[int, float] = {}
_POSITION_HARD_DROP_TRACKER: Dict[int, float] = {}
# Интрадей-память фактического максимума дня по каждой станции: icao -> {"date": YYYY-MM-DD, "max_temp_c": float}
_OBSERVED_DAILY_MAX: Dict[str, Dict[str, Any]] = {}


def _update_and_get_observed_daily_max(
    icao: str,
    temp_c: Optional[float],
    local_dt: datetime,
) -> Optional[float]:
    """
    Обновляет и возвращает фактический дневной максимум (T_max) по станции за текущий локальный день.
    Хранится в памяти и синхронизируется с bot_state при обновлении рекорда дня,
    чтобы переживать перезапуски контейнера на Render.
    """
    today_str = local_dt.strftime("%Y-%m-%d")
    state_key = f"obs_max_{icao}_{today_str}"
    entry = _OBSERVED_DAILY_MAX.get(icao)

    if not entry or entry.get("date") != today_str:
        restored_max: Optional[float] = None
        try:
            saved_val = get_bot_state(state_key)
            if saved_val is not None:
                restored_max = float(saved_val)
        except Exception:
            restored_max = None
        entry = {"date": today_str, "max_temp_c": restored_max}
        _OBSERVED_DAILY_MAX[icao] = entry

    cur_max = entry.get("max_temp_c")
    if temp_c is not None:
        temp_f = float(temp_c)
        if cur_max is None or temp_f > cur_max:
            entry["max_temp_c"] = temp_f
            cur_max = temp_f
            try:
                set_bot_state(state_key, f"{temp_f:.2f}")
            except Exception:
                pass
    return cur_max


def _cleanup_memory_after_cycle() -> None:
    """Освобождает устаревшие кэши и возвращает неиспользуемую память ОС после цикла сканирования."""
    now_ts = time.time()
    for cache_dict, ttl in (
        (_NOAA_CACHE, 600.0),
        (_WEATHER_METRICS_CACHE, 2700.0),
        (_FORECAST_CACHE, 3600.0),
    ):
        stale_keys = [k for k, v in cache_dict.items() if now_ts - float(v.get("ts", 0.0)) >= ttl]
        for k in stale_keys:
            cache_dict.pop(k, None)

    # Очистка устаревших трекеров падения и утренних баз для экономии RAM на 512 МБ Render
    for tracker in (_POSITION_DROP_TRACKER, _POSITION_HARD_DROP_TRACKER):
        stale_ids = [pid for pid, ts_val in list(tracker.items()) if now_ts - float(ts_val) > 3600.0]
        for pid in stale_ids:
            tracker.pop(pid, None)
    try:
        today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        yesterday_str = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
        for mb_key in [k for k in list(_MORNING_BASELINES.keys()) if not (k.endswith(today_str) or k.endswith(yesterday_str))]:
            _MORNING_BASELINES.pop(mb_key, None)
    except Exception:
        pass
    try:
        if len(_SNIPER_LAST_OBS) > 32:
            _SNIPER_LAST_OBS.clear()
    except Exception:
        pass

    try:
        from polymarket_service import prune_expired_caches
        prune_expired_caches(force_events=True)
    except Exception:
        pass

    gc.collect()
    if os.name == "posix":
        try:
            ctypes.CDLL("libc.so.6").malloc_trim(0)
        except Exception:
            pass


async def collect_city_metrics(
    icao: str,
    force_metar: bool = False,
    prefetched_metar: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Собирает полный набор метеометрик и моделей по одному городу с раздельным отказоустойчивым кэшированием."""
    airport = resolve_airport(icao)
    if not airport:
        return {}

    lat, lon = airport["lat"], airport["lon"]
    tz_name = airport.get("timezone", "UTC")
    try:
        local_tz = zoneinfo.ZoneInfo(tz_name)
    except Exception:
        local_tz = zoneinfo.ZoneInfo("UTC")

    local_dt = datetime.now(local_tz)
    target_date_local = local_dt.strftime("%Y-%m-%d")
    current_ts = time.time()

    # 1. Прогнозные модели Open-Meteo: кэш 45 минут (модели обновляются метеоцентрами раз в 6 часов)
    cached_f = _FORECAST_CACHE.get(icao)
    if cached_f and (current_ts - cached_f["ts"] < 2700.0) and cached_f.get("data"):
        forecast_data = cached_f["data"]
    else:
        try:
            forecast_data = await asyncio.wait_for(
                asyncio.to_thread(fetch_openmeteo_forecast, lat, lon, tz_name, target_date_local),
                timeout=7.0
            )
            if isinstance(forecast_data, dict) and forecast_data:
                _FORECAST_CACHE[icao] = {"ts": current_ts, "data": forecast_data}
            elif cached_f:
                forecast_data = cached_f["data"]
            else:
                forecast_data = {}
        except Exception as e_f:
            logger.debug(f"Open-Meteo для {icao} взят из резерва/кэша: {e_f}")
            forecast_data = cached_f["data"] if cached_f else {}

    # 2. Фактические данные NOAA METAR: поддержка снайперской подмены или кэш 120 секунд
    cached_n = _NOAA_CACHE.get(icao)
    if prefetched_metar and prefetched_metar.get("available"):
        prev_taf = (cached_n.get("data", {}).get("taf", {}) if cached_n else {})
        noaa_data = {"icao": icao, "metar": prefetched_metar, "taf": prev_taf}
        _NOAA_CACHE[icao] = {"ts": current_ts, "data": noaa_data}
    elif (not force_metar) and cached_n and (current_ts - cached_n["ts"] < 120.0) and cached_n.get("data"):
        noaa_data = cached_n["data"]
    else:
        try:
            noaa_data = await asyncio.wait_for(
                asyncio.to_thread(get_noaa_package, icao),
                timeout=12.0
            )
            if isinstance(noaa_data, dict) and noaa_data:
                _NOAA_CACHE[icao] = {"ts": current_ts, "data": noaa_data}
            elif cached_n:
                noaa_data = cached_n["data"]
            else:
                noaa_data = {}
        except Exception as e_n:
            logger.debug(f"NOAA METAR для {icao} взят из резерва/кэша: {e_n}")
            noaa_data = cached_n["data"] if cached_n else {}

    # Обратная совместимость для кэша _WEATHER_METRICS_CACHE
    _WEATHER_METRICS_CACHE[icao] = {
        "ts": current_ts,
        "forecast_data": forecast_data,
        "noaa_data": noaa_data,
    }

    metar = noaa_data.get("metar", {})
    temp_c = metar.get("temp_c")
    raw_metar = metar.get("raw", "")
    observed_max_c = _update_and_get_observed_daily_max(icao, temp_c, local_dt)

    models_max: Dict[str, float] = {}
    for m_key, m_val in {**forecast_data.get("primary_models", {}), **forecast_data.get("secondary_models", {})}.items():
        if m_val.get("status", {}).get("available"):
            t_max = (m_val.get("derived_metrics") or {}).get("max_temp_c")
            if t_max is not None:
                models_max[m_key] = float(t_max)

    rate_str, rem_hours_str, rate_val = _calculate_dynamics(icao, temp_c, local_dt, current_ts)
    physics_note = _get_city_physics_note(icao, raw_metar, temp_c, local_dt)

    # Расчет целевого пика (T_max)
    peaks = list(models_max.values())
    if peaks:
        avg_peak = round(sum(peaks) / len(peaks), 1)
        peak_str = f"{avg_peak}°C ({min(peaks):.1f}–{max(peaks):.1f}°C)"
    else:
        avg_peak = temp_c or 20.0
        peak_str = f"{avg_peak}°C"

    # 3. Получение текущего стакана Polymarket для сопоставления цен (с таймаутом 6.0 сек)
    orderbook = []
    poly_event = None
    try:
        poly_event = await asyncio.wait_for(
            find_city_weather_event(icao, target_date_local),
            timeout=6.0
        )
        if poly_event:
            orderbook = parse_markets_orderbook(poly_event.get("markets", []))
    except Exception:
        orderbook = []

    city_label = ALL_RADAR_CITIES_MAP.get(icao) or TARGET_CITIES.get(icao, f"Локация {icao}")

    return {
        "icao": icao,
        "city_name": city_label,
        "local_dt": local_dt,
        "temp_c": temp_c,
        "observed_max_c": observed_max_c,
        "raw_metar": raw_metar,
        "models_max": models_max,
        "rate_str": rate_str,
        "rate_val": rate_val,
        "rem_hours_str": rem_hours_str,
        "physics_note": physics_note,
        "peak_str": peak_str,
        "avg_peak": avg_peak,
        "orderbook": orderbook,
        "event": poly_event,
        "metar_obs_utc": metar.get("observation_time_utc"),
        "metar_lag_sec": metar.get("metar_lag_sec"),
        "metar_source": metar.get("source", "awc"),
    }


def _calc_raw_priority_target(
    icao: str,
    models: Dict[str, float],
    avg_peak: float,
    raw_metar: str = "",
    local_dt: Optional[datetime] = None,
) -> Tuple[float, str]:
    """
    Определяет приоритетный целевой пик температуры на базе физических законов KB v8.0.
    Учитывает:
    1. Абсолютное лидерство ICON (MAE 0.34-0.60°C по Европе).
    2. Холодный дефект ECMWF в Париже (-1.04°C) и Милане (-1.01°C).
    3. Дефект занижения GFS в Мадриде (-1.01°C).
    4. Ветровую адвекцию Лондона (E/NE барьер Темзы vs SW/W UHI).
    5. Ламинарный перегрев при штиле (<=4 kt: +0.4...+0.6°C) vs турбулентный сдув при порывах.
    6. Перистые облака (Cirrus): прозрачность для солнца (>85%) и парниковое удержание тепла (+0.3...+0.5°C).
    """
    wind_match = re.search(r"\b(\d{3})(\d{2,3})(?:G\d{2,3})?KT\b", raw_metar)
    wdir = int(wind_match.group(1)) if wind_match else None
    wspd = int(wind_match.group(2)) if wind_match else None

    has_low_cloud = has_real_low_cloud(raw_metar)
    has_cirrus = any(c in raw_metar for c in ["CI", "CS", "FEW2", "SCT2", "FEW3", "SCT3", "NCD", "CAVOK", "CLR", "SKC"])
    is_calm = wspd is not None and wspd <= 4
    local_hour = local_dt.hour if local_dt else 12

    icon_val = models.get("icon_global")
    gfs_val = models.get("gfs_global")
    ecm_val = models.get("ecmwf_hres")

    if icao == "EGLC":
        # Лондон
        if wdir is not None and 50 <= wdir <= 120:
            # Холодный эстуарий Темзы: UHI выключен. Строгое вето на GFS!
            val = icon_val if icon_val is not None else (ecm_val if ecm_val is not None else avg_peak)
            return val, f"ICON ({val:.1f}°C, Барьер Темзы)"
        elif wdir is not None and 190 <= wdir <= 280:
            # SW ветер несет городской остров тепла (UHI)
            if wspd and wspd >= 20:
                base = icon_val or avg_peak
                return round(base + 1.0, 1), f"ICON+UHI ({base+1.0:.1f}°C, Шквал SW)"
            # Ночью (< 09:00 LT) или при слабом ветре (< 8 kt) дневной UHI не активен!
            if wspd and wspd >= 8 and (9 <= local_hour < 18):
                if icon_val is not None and gfs_val is not None:
                    val = round((icon_val + gfs_val) / 2.0, 1)
                    return val, f"ICON+GFS ({val:.1f}°C, UHI активен)"
            val = icon_val if icon_val is not None else avg_peak
            return val, f"ICON ({val:.1f}°C, Умеренный SW)"
        else:
            val = icon_val if icon_val is not None else avg_peak
            return val, f"ICON ({val:.1f}°C, Лидер точности)"

    elif icao == "LFPB":
        # Париж (Ле Бурже): Лидер ICON (MAE 0.40°C), вето на ECMWF (-1.04°C)
        base = icon_val if icon_val is not None else (gfs_val if gfs_val is not None else avg_peak)
        add = 0.0
        reason = f"ICON ({base:.1f}°C)"
        if is_calm:
            add += 0.4
            reason = f"ICON+0.4°C ({base+add:.1f}°C, Штиль/Ламинар)"
        elif has_cirrus and not has_low_cloud:
            add += 0.3
            reason = f"ICON+0.3°C ({base+add:.1f}°C, Cirrus)"
        return round(base + add, 1), reason

    elif icao == "LIMC":
        # Милан (Мальпенса): Лидер ICON (MAE 0.46°C), вето на ECMWF (-1.01°C)
        base = icon_val if icon_val is not None else avg_peak
        add = 0.0
        reason = f"ICON ({base:.1f}°C)"
        if is_calm:
            add += 0.4
            reason = f"ICON+0.4°C ({base+add:.1f}°C, Купол По)"
        elif has_cirrus and not has_low_cloud:
            add += 0.3
            reason = f"ICON+0.3°C ({base+add:.1f}°C, Cirrus)"
        return round(base + add, 1), reason

    elif icao == "LEMD":
        # Мадрид (Барахас): Плато Месета (>600 м). Строгое ВЕТО на GFS (-1.01°C занижение!)
        if icon_val is not None:
            val = round(icon_val + 0.4, 1)
            return val, f"ICON+0.4°C ({val:.1f}°C, Месета)"
        elif ecm_val is not None:
            return ecm_val, f"ECMWF ({ecm_val:.1f}°C, Месета)"
        return avg_peak, f"Консенсус ({avg_peak:.1f}°C)"

    elif icao == "EDDM":
        # Мюнхен: Альпийский фён при южном ветре
        if wdir is not None and 150 <= wdir <= 210:
            val = round(avg_peak + 1.2, 1)
            return val, f"Альпийский фён ({val:.1f}°C)"
        val = icon_val if icon_val is not None else avg_peak
        return val, f"ICON ({val:.1f}°C)"

    elif icao == "RJTT":
        # Токио (Ханеда): Морской бриз с залива или городской прогрев
        if icon_val is not None and ecm_val is not None:
            if abs(icon_val - ecm_val) >= 1.5:
                vals = sorted(
                    v for k, v in models.items()
                    if v is not None and k in ("icon_global", "ecmwf_hres", "gfs_global", "gem_global")
                )
                if len(vals) >= 3:
                    mid = len(vals) // 2
                    base = round((vals[mid - 1] + vals[mid]) / 2.0, 1) if len(vals) % 2 == 0 else round(vals[mid], 1)
                else:
                    base = round((icon_val + ecm_val) / 2.0, 1)
            else:
                base = round((icon_val + ecm_val) / 2.0, 1)
        else:
            base = icon_val if icon_val is not None else (ecm_val if ecm_val is not None else avg_peak)
        if wdir is not None and 80 <= wdir <= 160 and wspd and wspd >= 8:
            return base, f"ICON+ECMWF ({base:.1f}°C, Бриз залива)"
        if wdir is not None and 180 <= wdir <= 240 and wspd and wspd >= 12:
            boost = 1.0 if (wspd >= 16 or (raw_metar and "G" in raw_metar)) else 0.6
            val = round(base + boost, 1)
            return val, f"ICON+ECMWF+{boost:.1f}°C ({val:.1f}°C, Южная адвекция {wspd}kt)"
        if any(c in raw_metar for c in ["CAVOK", "CLR", "SKC"]):
            # Ясное солнце в Ханеде без охлаждающего морского бриза перегревает полосу на +0.8°C к шельфовым моделям
            val = round(base + 0.8, 1)
            return val, f"ICON+ECMWF+0.8°C ({val:.1f}°C, Солнце Ханеда)"
        if is_calm:
            return round(base + 0.3, 1), f"ICON+ECMWF+0.3°C ({base+0.3:.1f}°C, Токио UHI)"
        return base, f"ICON+ECMWF ({base:.1f}°C, Токио)"

    elif icao == "RKSI":
        # Сеул (Инчхон): островной аэропорт в Желтом море
        if icon_val is not None and ecm_val is not None:
            if abs(icon_val - ecm_val) >= 1.5:
                vals = sorted(
                    v for k, v in models.items()
                    if v is not None and k in ("icon_global", "ecmwf_hres", "gfs_global", "gem_global")
                )
                if len(vals) >= 3:
                    mid = len(vals) // 2
                    base = round((vals[mid - 1] + vals[mid]) / 2.0, 1) if len(vals) % 2 == 0 else round(vals[mid], 1)
                else:
                    base = round((icon_val + ecm_val) / 2.0, 1)
            else:
                base = round((icon_val + ecm_val) / 2.0, 1)
        else:
            base = icon_val if icon_val is not None else avg_peak

        # 1. Морской бриз Желтого моря (запад/северо-запад 240-340°): холодная вода сдерживает прогрев
        if wdir is not None and 240 <= wdir <= 340 and wspd and wspd >= 6:
            return base, f"ICON+ECMWF ({base:.1f}°C, Бриз Желтого моря)"

        # 2. Материковый вынос с Корейского полуострова (север/восток/юго-восток 010-130°):
        # При ясной погоде (CAVOK/CLR/Cirrus без низких облаков) морской эффект выключен,
        # остров прогревается как суша (+1.5...+2.0°C выше морских моделей)
        if wdir is not None and 10 <= wdir <= 130 and (has_cirrus or "CAVOK" in raw_metar) and not has_low_cloud:
            boost = 2.0 if ("CAVOK" in raw_metar or "CLR" in raw_metar) else 1.5
            val = round(base + boost, 1)
            return val, f"ICON+ECMWF+{boost:.1f}°C ({val:.1f}°C, Материковый вынос Сеул)"

        if is_calm:
            return round(base + 0.4, 1), f"ICON+ECMWF+0.4°C ({base+0.4:.1f}°C, Штиль/Ламинар Инчхон)"

        return base, f"ICON+ECMWF ({base:.1f}°C, Инчхон)"

    elif icao == "LTAC":
        # Анкара (Эсенбога): Анатолийское плато (~950 м), схоже с Мадридом
        if icon_val is not None:
            val = round(icon_val + 0.3, 1)
            return val, f"ICON+0.3°C ({val:.1f}°C, Плато Анкара)"
        elif ecm_val is not None:
            return ecm_val, f"ECMWF ({ecm_val:.1f}°C, Анкара)"
        return avg_peak, f"Консенсус ({avg_peak:.1f}°C)"

    elif icao in ("KLGA", "KMIA", "KORD", "KJFK"):
        # США: приоритет 3-км почасовым мезомасштабным моделям (HRRR + NBM) в связке с GFS/ECMWF/ICON
        hrrr_val = models.get("hrrr_conus")
        nbm_val = models.get("nbm_conus")
        meso_vals = [v for v in (hrrr_val, nbm_val) if v is not None]
        global_vals = [v for v in (gfs_val, ecm_val, icon_val) if v is not None]
        if meso_vals:
            # Взвешенная медиана: мезомасштабные 3-км модели получают двойной вес
            weighted_pool = sorted(meso_vals * 2 + global_vals)
            mid_idx = len(weighted_pool) // 2
            val = (
                round((weighted_pool[mid_idx - 1] + weighted_pool[mid_idx]) / 2.0, 1)
                if len(weighted_pool) % 2 == 0
                else round(weighted_pool[mid_idx], 1)
            )
            meso_tag = "+".join(
                name for name, v in (("HRRR", hrrr_val), ("NBM", nbm_val)) if v is not None
            )
            return val, f"US 3km {meso_tag} + Консенсус ({val:.1f}°C)"

        us_vals = sorted(global_vals)
        if len(us_vals) == 3:
            val = round(us_vals[1], 1)
            return val, f"US Медиана GFS/ECMWF/ICON ({val:.1f}°C)"
        elif len(us_vals) == 2:
            val = round(sum(us_vals) / 2.0, 1)
            return val, f"US Консенсус ({val:.1f}°C)"
        val = us_vals[0] if us_vals else avg_peak
        return val, f"US Консенсус ({val:.1f}°C)"

    else:
        val = icon_val if icon_val is not None else avg_peak
        return val, f"ICON/Консенсус ({val:.1f}°C)"


def get_priority_target(
    icao: str,
    models: Dict[str, float],
    avg_peak: float,
    raw_metar: str = "",
    local_dt: Optional[datetime] = None,
    current_temp: Optional[float] = None,
    rate_val: float = 0.0,
    heating_cutoff: Optional[float] = None,
) -> Tuple[float, str]:
    """
    Определяет приоритетный целевой пик температуры на базе физических законов KB v8.0.
    Включает динамическую привязку к термометру метеостанции: фактический максимум дня
    не может быть ниже уже зафиксированной на станции температуры.
    Если город греется быстрее моделей, цель автоматически подтягивается по текущей динамике.
    """
    val, reason = _calc_raw_priority_target(icao, models, avg_peak, raw_metar, local_dt)

    if current_temp is not None:
        local_time_val = (local_dt.hour + local_dt.minute / 60.0) if local_dt else 12.0
        cutoff = heating_cutoff if heating_cutoff is not None else 14.5
        rem_h = max(0.0, cutoff - local_time_val)
        if current_temp > val:
            if rate_val > 0.2 and rem_h >= 0.5:
                additional_boost = min(1.5, round(rate_val * min(rem_h, 1.5), 1))
                val = round(current_temp + additional_boost, 1)
                reason = f"Факт+Динамика ({val:.1f}°C, факт {current_temp:.1f}°C перегнал модели)"
            else:
                val = round(current_temp, 1)
                reason = f"Факт дня ({val:.1f}°C, модели занизили)"
        elif (
            rate_val >= 0.6
            and rem_h >= 1.5
            and not is_blocking_rain_and_clouds(raw_metar)
            and not has_real_low_cloud(raw_metar)
            and not ((get_cloud_ceiling_ft(raw_metar) or 99999) <= 6500)
        ):
            # Утренний разгон: текущая температура еще чуть ниже модели,
            # но сильный утренний темп при отсутствии плотной низкой облачности выносит пик выше базовой цели.
            # Ограничиваем экстраполяцию (+2.5°C от факта и не более +2.0°C выше моделей), чтобы избежать галлюцинаций.
            projected_rise = min(2.5, rate_val * min(rem_h, 2.5) * 0.7)
            projected_peak = min(round(current_temp + projected_rise, 1), round(val + 2.0, 1))
            if projected_peak >= val + 0.6:
                val = projected_peak
                reason = f"Утренний разгон ({val:.1f}°C, темп +{rate_val:.1f}°C/ч выносит выше моделей)"

    return val, reason


_get_priority_target = get_priority_target


def build_morning_city_block(city_data: Dict[str, Any], user_position: Optional[Dict[str, Any]] = None) -> str:
    """Формирует блок города для утреннего базового прогноза (10:02 ХБР)."""
    icao = city_data.get("icao", "UNKNOWN")
    city_name = city_data.get("city_name", icao)
    local_dt = city_data.get("local_dt") or datetime.now()
    temp_c = city_data.get("temp_c")
    models = city_data.get("models_max", {})
    peak_str = city_data.get("peak_str", f"{temp_c or 20.0}°C")
    avg_peak = city_data.get("avg_peak", 20.0)
    physics_note = city_data.get("physics_note", "")
    raw_metar = city_data.get("raw_metar", "")
    orderbook = city_data.get("orderbook", [])

    ecmwf_s = f"{models.get('ecmwf_hres', 'Н/Д')}°C"
    gfs_s = f"{models.get('gfs_global', 'Н/Д')}°C"
    icon_s = f"{models.get('icon_global', 'Н/Д')}°C"
    gem_s = f"{models.get('gem_global', 'Н/Д')}°C"

    target_val, priority_name = _get_priority_target(icao, models, avg_peak, raw_metar, local_dt=local_dt)
    target_strike = get_strike_for_temp(target_val)

    # Проверка стакана на Sniper Momentum и Анти-Скип
    favorite_candidate = city_data.get("favorite_candidate")
    best_diff = 999.0
    is_overheated = False
    if orderbook and not favorite_candidate:
        for item in orderbook:
            t_num = item.get("temp")
            if t_num is None:
                continue
            diff = abs(t_num - target_val)
            if t_num == target_strike or abs(t_num - target_strike) <= 0.5:
                favorite_candidate = item
                best_diff = 0.0
            elif diff < best_diff and diff <= 0.7 and favorite_candidate is None:
                best_diff = diff
                favorite_candidate = item

        if favorite_candidate and favorite_candidate.get("price_cents", 0.0) >= 80.0:
            is_overheated = True

    cand_conf = 0.0
    if favorite_candidate:
        cand_conf, _, _ = calculate_candidate_confidence(
            icao=icao,
            models=models,
            raw_metar=raw_metar,
            target_strike=target_strike,
            cand_price_cents=float(favorite_candidate.get("price_cents", 0.0)),
            rate_val=float(city_data.get("rate_val", 0.0)),
            local_hour=local_dt.hour + local_dt.minute / 60.0,
        )

    is_rain = is_blocking_rain_and_clouds(raw_metar)
    if is_rain:
        status_line = "⛔ <b>СТАТУС: ВНЕ РЫНКА (СКИП)</b> — Обложные осадки глушат дневную радиацию."
    elif is_overheated:
        status_line = (
            "⛔ <b>СТАТУС: ВНЕ РЫНКА (СКИП)</b>\n"
            "⚠️ <b>ПОКУПКА ОДИНОЧНОГО СТРАЙКА ЗДЕСЬ = СЛИВ ДЕПОЗИТА.</b> Рынок перегрет маркетмейкером, сиди на заборе."
        )
    elif favorite_candidate and 20.0 <= favorite_candidate["price_cents"] <= 55.0 and cand_conf >= 70.0:
        fav_title = html.escape(str(favorite_candidate["title"]))
        local_hour_val = local_dt.hour + local_dt.minute / 60.0
        entry_hint = "Сразу по рынку / в упор к Best Ask" if local_hour_val >= 9.5 else "Утренняя лимитка в спред"
        status_line = f"🟢 <b>СИГНАЛ:</b> <code>{fav_title}</code> по <b>{favorite_candidate['price_cents']:.0f}¢</b> ({entry_hint} | надежность: <b>{cand_conf:.0f}/100</b>)"
    else:
        status_line = "🟡 <b>ОЖИДАНИЕ:</b> Радар на контроле (старт инсоляции)"

    lines = [
        f"📍 <b>{city_name}</b> (<code>{local_dt.strftime('%H:%M')} LT</code>)",
        f"• Факт: <b>{temp_c if temp_c is not None else 'Н/Д'}°C</b> | Ожидаемый пик: <b>{peak_str}</b>",
    ]

    if user_position:
        target_outcomes = user_position.get("outcomes", "Н/Д")
        entry_price = float(user_position.get("entry_price") or 0.0)
        cur_price = get_current_outcome_price(orderbook, target_outcomes)
        if cur_price is None:
            cur_price = entry_price if entry_price > 0 else 35.0
        pnl_val = round(((cur_price - entry_price) / entry_price) * 100, 1) if entry_price > 0 else 0.0
        pnl_str = f"{'+' if pnl_val >= 0 else ''}{pnl_val:.0f}%"
        safe_outcomes = html.escape(str(target_outcomes))
        lines.append(f"• 💼 <b>Позиция:</b> <code>{safe_outcomes}</code> (вход: <code>{entry_price:.0f}¢</code> | стакан: <code>{cur_price:.0f}¢</code> | PnL: <b>{pnl_str}</b>)")
        lines.append("• 👉 <b>Вердикт:</b> 🟢 <b>ДЕРЖАТЬ</b> (утренний план в силе)")
    else:
        lines.append(f"• {status_line}")

    return "\n".join(lines)


def build_dynamic_city_block(city_data: Dict[str, Any], user_position: Optional[Dict[str, Any]]) -> str:
    """Формирует компактный блок города для регулярного обновления динамики (:07 и :37)."""
    icao = city_data.get("icao", "UNKNOWN")
    city_name = city_data.get("city_name", icao)
    local_dt = city_data.get("local_dt") or datetime.now()
    temp_c = city_data.get("temp_c")
    models = city_data.get("models_max", {})
    rate_str = city_data.get("rate_str", "0.0°C/ч")
    rate_val = float(city_data.get("rate_val", 0.0) or 0.0)
    rem_hours = city_data.get("rem_hours_str", "Н/Д")
    peak_str = city_data.get("peak_str", f"{temp_c or 20.0}°C")
    avg_peak = city_data.get("avg_peak", 20.0)
    raw_metar = city_data.get("raw_metar", "")
    orderbook = city_data.get("orderbook", [])

    local_hour = local_dt.hour
    local_min = local_dt.minute
    local_time_val = local_hour + local_min / 60.0
    heating_cutoff, season_label = get_seasonal_heating_cutoff(local_dt.month, icao=icao)

    lines = [
        f"📍 <b>{city_name}</b> (<code>{local_dt.strftime('%H:%M')} LT</code> | {rem_hours})",
        f"• Факт: <b>{temp_c if temp_c is not None else 'Н/Д'}°C</b> (темп: <b>{rate_str}</b>) | Ожидаемый пик: <b>{peak_str}</b>",
    ]

    # СЦЕНАРИЙ 1: У пользователя есть открытая сделка по этому городу
    if user_position:
        target_outcomes = user_position.get("outcomes", "Н/Д")
        entry_price = float(user_position.get("entry_price") or 0.0)

        cur_price = get_current_outcome_price(orderbook, target_outcomes)
        if cur_price is None:
            cur_price = entry_price if entry_price > 0 else 35.0

        if entry_price > 0:
            pnl_val = round(((cur_price - entry_price) / entry_price) * 100, 1)
            pnl_str = f"{'+' if pnl_val >= 0 else ''}{pnl_val:.0f}%"
        else:
            pnl_str = "+0%"
            entry_price = cur_price

        safe_outcomes = html.escape(str(target_outcomes))
        lines.append(
            f"• 💼 <b>Позиция:</b> <code>{safe_outcomes}</code> "
            f"(вход: <code>{entry_price:.0f}¢</code> | сейчас: <code>{cur_price:.0f}¢</code> | PnL: <b>{pnl_str}</b>)"
        )

        target_temp = extract_temp_value(target_outcomes)
        peak_price = max(float(user_position.get("peak_price") or entry_price), cur_price)
        trailing_active = int(user_position.get("trailing_active") or 0)

        # Компактные вердикты для сделки
        if cur_price >= 75.0:
            verdict = f"🚨 <b>ТЕЙК-ПРОФИТ ({cur_price:.0f}¢, {pnl_str})</b> — Выходи лимиткой в стакан!"
        elif trailing_active and (peak_price - cur_price) >= 5.0 and cur_price > entry_price:
            verdict = f"🎉 <b>ТРЕЙЛИНГ-ЗАМОК ({cur_price:.0f}¢, {pnl_str})</b> — Фиксация прибыли на откате!"
        elif trailing_active and cur_price <= entry_price:
            verdict = f"🛡️ <b>БЕЗУБЫТОК</b> — Цена вернулась к {entry_price:.0f}¢, сброс в ноль"
        elif target_temp is not None and temp_c is not None and temp_c >= target_temp and local_time_val <= 13.5 and rate_val >= 0.2:
            verdict = f"☀️ <b>РАННИЙ ПЕРЕГРЕВ ({temp_c:.1f}°C)</b> — Страйк пробивается до 13:30, сброс на пике"
        elif target_temp is not None and temp_c is not None and temp_c > target_temp:
            verdict = f"🛑 <b>ЦЕЛЬ ПРОБИТА ({temp_c:.1f}°C > {target_temp:.0f}°C)</b> — Страйк сгорел"
        elif (local_time_val >= heating_cutoff or "Окно закрыто" in rem_hours) and (target_temp and temp_c and temp_c < target_temp):
            verdict = f"⏱️ <b>ТАЙМ-СТОП</b> — Окно закрыто, цель не взята, сброс в рынок"
        elif is_blocking_rain_and_clouds(raw_metar) and (target_temp is None or temp_c is None or (target_temp - temp_c) >= 1.5):
            verdict = f"🛑 <b>ЭКСТРЕННЫЙ ВЫХОД (ИНВАЛИДАЦИЯ)</b> — Осадки / низкий Stratus гасят прогрев"
        elif local_time_val < 12.5 and rate_val < 0.4 and local_dt.hour >= 9:
            verdict = f"🟡 <b>ДЕРЖАТЬ ПОЗИЦИЮ (УТРЕННЯЯ ПАУЗА)</b> — Прогрев отстает, но солнечный полдень впереди (12:30–14:00 LT). Критической блокировки нет"
        elif 12.5 <= local_time_val <= heating_cutoff and (rate_val < 0.4 and has_real_low_cloud(raw_metar) and (target_temp and temp_c and (target_temp - temp_c) >= 1.5)):
            verdict = f"🛑 <b>ЭКСТРЕННЫЙ ВЫХОД (ИНВАЛИДАЦИЯ)</b> — Темп затух под низкой облачностью"
        elif entry_price > 0 and (entry_price - cur_price) >= 8.0 and local_time_val >= 10.5:
            drop_cents = entry_price - cur_price
            verdict = f"⚠️ <b>ТРЕВОГА (ПАДЕНИЕ СТАКАНА: -{drop_cents:.0f}¢)</b> — Рынок прайсит радар (adverse selection), готовься к выходу"
        else:
            verdict = f"🟢 <b>ДЕРЖАТЬ ПОЗИЦИЮ</b> — Темп в норме, инсоляция работает по плану"

        lines.append(f"• 👉 <b>Вердикт:</b> {verdict}")

    # СЦЕНАРИЙ 2: Позиции нет — оцениваем общий статус рынка
    else:
        has_blocking_weather = is_blocking_rain_and_clouds(raw_metar)

        target_val, priority_name = _get_priority_target(
            icao, models, avg_peak, raw_metar,
            local_dt=local_dt, current_temp=temp_c, rate_val=rate_val, heating_cutoff=heating_cutoff
        )
        target_strike = get_strike_for_temp(target_val)
        fav_candidate = None
        best_diff = 999.0
        is_overheated = False
        if orderbook:
            for item in orderbook:
                t_num = item.get("temp")
                if t_num is None:
                    continue
                diff = abs(t_num - target_val)
                if t_num == target_strike or abs(t_num - target_strike) <= 0.5:
                    fav_candidate = item
                    best_diff = 0.0
                elif diff < best_diff and diff <= 0.7 and fav_candidate is None:
                    best_diff = diff
                    fav_candidate = item

            if fav_candidate and fav_candidate.get("price_cents", 0.0) >= 80.0:
                is_overheated = True

        cand_conf = 0.0
        if fav_candidate:
            cand_conf, _, _ = calculate_candidate_confidence(
                icao=icao,
                models=models,
                raw_metar=raw_metar,
                target_strike=target_strike,
                cand_price_cents=float(fav_candidate.get("price_cents", 0.0)),
                rate_val=rate_val,
                local_hour=local_time_val,
            )

        # Компактный статус рынка
        if local_hour < 9:
            if has_blocking_weather:
                status_desc = "⛔ <b>Вне рынка:</b> Обложные осадки глушат утреннюю радиацию"
            else:
                status_desc = "🟡 <b>Ожидание:</b> Предрассветный пол (старт инсоляции впереди)"

        elif "Окно закрыто" in rem_hours or local_time_val >= heating_cutoff:
            status_desc = "⛔ <b>Вне рынка:</b> Дневной пик прогрева пройден"

        elif 10.5 <= local_time_val < heating_cutoff:
            if has_blocking_weather:
                status_desc = "⛔ <b>Вне рынка:</b> Осадки / плотный Stratus блокируют прогрев"
            elif local_time_val >= 12.5 and rate_val < 0.4 and has_real_low_cloud(raw_metar):
                status_desc = "⛔ <b>Вне рынка:</b> Темп затух (<+0.4°/ч) под слоистой облачностью"
            elif is_overheated:
                status_desc = "⛔ <b>Вне рынка:</b> Рынок перегрет маркетмейкером"
            elif fav_candidate and 20.0 <= fav_candidate["price_cents"] <= 55.0 and cand_conf >= 70.0:
                cand_title = html.escape(str(fav_candidate['title']))
                status_desc = f"🟢 <b>СИГНАЛ:</b> <code>{cand_title}</code> по <b>{fav_candidate['price_cents']:.0f}¢</b> (надежность: <b>{cand_conf:.0f}/100</b>)"
            elif rate_val >= 0.5:
                status_desc = "🟡 <b>Потенциал входа:</b> Импульсный дневной прогрев"
            else:
                status_desc = "🟡 <b>Мониторинг:</b> Фоновый контроль динамики"

        else:
            if has_blocking_weather:
                status_desc = "⛔ <b>Вне рынка:</b> Осадки блокируют утренний прогрев"
            elif is_overheated:
                status_desc = "⛔ <b>Вне рынка:</b> Рынок перегрет маркетмейкером"
            elif fav_candidate and 20.0 <= fav_candidate["price_cents"] <= 55.0 and cand_conf >= 70.0:
                cand_title = html.escape(str(fav_candidate['title']))
                status_desc = f"🟢 <b>СИГНАЛ:</b> <code>{cand_title}</code> по <b>{fav_candidate['price_cents']:.0f}¢</b> (надежность: <b>{cand_conf:.0f}/100</b>)"
            else:
                status_desc = "🟡 <b>Ожидание:</b> Утренний разгон инсоляции"

        lines.append(f"• {status_desc}")

    return "\n".join(lines)


# Словарь для отслеживания ID последнего отправленного дайджеста для каждого чата
_LAST_DIGEST_MESSAGE_IDS: Dict[int, int] = {}


async def _safe_send_digest(
    bot: Bot,
    chat_id: int,
    message_html: str,
    reply_markup=None,
    delete_previous: bool = True
) -> bool:
    """
    Надёжная отправка дайджеста с автоматической санитизацией HTML,
    удалением предыдущего 30-минутного сообщения дайджеста
    и аварийным fallback на Plain-Text без потери данных.
    """
    safe_text = sanitize_telegram_html(message_html)

    # 1. Извлекаем ID предыдущего сообщения дайджеста для этого чата
    prev_msg_id = _LAST_DIGEST_MESSAGE_IDS.get(chat_id)
    if not prev_msg_id:
        try:
            stored = get_bot_state(f"last_digest_msg_{chat_id}")
            if stored and stored.isdigit():
                prev_msg_id = int(stored)
        except Exception:
            pass

    sent_msg = None
    send_success = False
    try:
        sent_msg = await bot.send_message(
            chat_id=chat_id,
            text=safe_text,
            parse_mode="HTML",
            reply_markup=reply_markup,
            disable_notification=False,
        )
        send_success = True
    except Exception as html_err:
        err_msg = str(html_err).lower()
        if any(term in err_msg for term in ["chat not found", "bot was blocked", "user is deactivated"]):
            logger.warning(f"⚠️ Чат {chat_id} недоступен в Telegram ({html_err}), пропускаем отправку.")
            return False
        logger.warning(
            f"⚠️ Ошибка отправки HTML-дайджеста в чат {chat_id}: {html_err}. "
            "Переключаемся на аварийную Plain-Text отправку..."
        )
        try:
            plain_text = re.sub(r"<[^>]+>", "", message_html)
            plain_text = html.unescape(plain_text)
            sent_msg = await bot.send_message(
                chat_id=chat_id,
                text=plain_text,
                parse_mode=None,
                reply_markup=reply_markup,
                disable_notification=False,
            )
            logger.info(f"✅ Дайджест успешно доставлен в чат {chat_id} через Plain-Text fallback.")
            send_success = True
        except Exception as plain_err:
            logger.error(f"❌ Критический сбой отправки дайджеста в чат {chat_id}: {plain_err}")
            return False

    if send_success:
        # 2. Если новый дайджест успешно доставлен — удаляем старый, чтобы не захламлять чат
        if delete_previous and prev_msg_id:
            try:
                await bot.delete_message(chat_id=chat_id, message_id=prev_msg_id)
                logger.info(f"🗑️ Предыдущий дайджест (ID: {prev_msg_id}) удален в чате {chat_id}.")
            except Exception as del_err:
                logger.debug(f"Не удалось удалить старое сообщение дайджеста {prev_msg_id} в чате {chat_id}: {del_err}")

        # 3. Фиксируем ID нового отправленного дайджеста
        if sent_msg is not None:
            msg_id = getattr(sent_msg, "message_id", None)
            if isinstance(msg_id, int):
                _LAST_DIGEST_MESSAGE_IDS[chat_id] = msg_id
                try:
                    set_bot_state(f"last_digest_msg_{chat_id}", str(msg_id))
                except Exception as db_err:
                    logger.warning(f"Не удалось сохранить ID дайджеста в SQLite: {db_err}")

        return True

    return False


async def check_and_execute_auto_sell(
    bot: Bot,
    city_data: Dict[str, Any],
    pos: Dict[str, Any],
) -> Optional[str]:
    """
    Проверяет триггеры умного выхода (Трейлинг-тейк, Погодный парашют, Тайм-стоп)
    и при их срабатывании автоматически исполняет продажу на Polymarket CLOB.
    """
    async with get_trade_sync_lock():
        return await _check_and_execute_auto_sell_impl(bot, city_data, pos)


async def _check_and_execute_auto_sell_impl(
    bot: Bot,
    city_data: Dict[str, Any],
    pos: Dict[str, Any],
) -> Optional[str]:
    user_id = pos.get("user_id")
    if not user_id:
        return None

    # Повторно проверяем статус в БД после захвата блокировки, чтобы исключить двойную продажу
    pos_id = pos.get("id")
    if pos_id is not None:
        fresh_pos = await asyncio.to_thread(get_position_by_id, pos_id)
        if fresh_pos is not None and fresh_pos.get("status") != "OPEN":
            return None

    wallet = await asyncio.to_thread(get_user_wallet, user_id)

    orderbook = city_data.get("orderbook", [])
    target_outcomes = pos.get("outcomes", "")
    cur_price = get_current_outcome_price(orderbook, target_outcomes, token_id=pos.get("token_id"))
    token_id = pos.get("token_id") or get_outcome_token_id(orderbook, target_outcomes)

    # Приоритет живой цене продажи (Best Bid) напрямую из стакана CLOB вместо кэшированной витринной цены Gamma
    if token_id:
        try:
            clob_bid = await fetch_clob_token_price(token_id)
            if clob_bid is not None and clob_bid > 0:
                cur_price = clob_bid
        except Exception:
            pass

    if cur_price is None or cur_price <= 0:
        return None

    pos_id = pos["id"]
    entry_price = float(pos.get("entry_price") or 0.0)
    peak_price = max(float(pos.get("peak_price") or entry_price), cur_price)
    trailing_active = int(pos.get("trailing_active") or 0)
    icao = city_data["icao"]
    city_name = city_data["city_name"]
    temp_c = city_data["temp_c"]
    observed_max_c = city_data.get("observed_max_c")
    valid_temps = [float(v) for v in (temp_c, observed_max_c) if v is not None]
    effective_high_c = max(valid_temps) if valid_temps else None
    rate_val = city_data["rate_val"]
    rem_hours = city_data["rem_hours_str"]
    raw_metar = city_data["raw_metar"]
    local_dt = city_data["local_dt"]
    local_time_val = local_dt.hour + local_dt.minute / 60.0
    heating_cutoff, _ = get_seasonal_heating_cutoff(local_dt.month, icao=icao)
    from polymarket_service import parse_strike_bounds_c
    strike_low_c, strike_high_c, target_temp = parse_strike_bounds_c(target_outcomes)

    # 1. Активация антишумового трейлинга: при уверенном профите (+25% и >= +9¢, либо прирост >= +14¢)
    if not trailing_active:
        if entry_price > 0 and (
            ((cur_price - entry_price) / entry_price >= 0.25 and (cur_price - entry_price) >= 9.0)
            or (cur_price - entry_price) >= 14.0
        ):
            trailing_active = 1
            await asyncio.to_thread(update_position_trailing, pos_id, peak_price, 1)

    if peak_price > float(pos.get("peak_price") or 0.0):
        await asyncio.to_thread(update_position_trailing, pos_id, peak_price, trailing_active)

    trigger_reason = None

    # Дебаунс падения стакана для защиты от выбивания маркетмейкером (>= 45 секунд)
    is_drop_condition = (
        entry_price > 0
        and cur_price < entry_price
        and ((entry_price - cur_price) >= 12.0 or ((entry_price - cur_price) / entry_price) >= 0.25)
    )
    if is_drop_condition:
        first_drop = _POSITION_DROP_TRACKER.setdefault(pos_id, time.time())
        drop_duration = time.time() - first_drop
    else:
        _POSITION_DROP_TRACKER.pop(pos_id, None)
        first_drop = None
        drop_duration = 0.0

    # Дебаунс критического обвала стакана (>= 45% от цены входа, держится >= 45 секунд)
    is_hard_drop_condition = (
        entry_price > 0
        and cur_price > 0
        and cur_price < entry_price
        and ((entry_price - cur_price) / entry_price) >= 0.45
    )
    if is_hard_drop_condition:
        first_hard_drop = _POSITION_HARD_DROP_TRACKER.setdefault(pos_id, time.time())
        hard_drop_duration = time.time() - first_hard_drop
    else:
        _POSITION_HARD_DROP_TRACKER.pop(pos_id, None)
        hard_drop_duration = 0.0

    # Умный тейк-профит: если максимум дня уже в границах выигрышного страйка и окно прогрева почти закрыто,
    # НЕ отдаем маркетмейкерам легкие последние +25¢ на 75¢ — держим до 92¢/экспирации!
    is_locked_winner = (
        strike_low_c is not None
        and effective_high_c is not None
        and effective_high_c >= strike_low_c
        and (strike_high_c is None or effective_high_c < strike_high_c)
        and (local_time_val >= (heating_cutoff - 1.0) or strike_high_c is None or rate_val <= 0.15)
    )
    trail_pullback = max(8.0, round(peak_price * 0.14, 1))

    # Триггер А-0: Умный Тейк-Профит (92¢+ всегда, либо 75¢+ если исход еще не зафиксирован)
    if cur_price >= 92.0:
        trigger_reason = f"🚨 ФИНАЛЬНЫЙ ТЕЙК-ПРОФИТ ({cur_price:.0f}¢): Почти потолок 100¢, забираем чистую прибыль без риска"
    elif cur_price >= 75.0 and not is_locked_winner:
        trigger_reason = f"🚨 ТЕЙК-ПРОФИТ (ЦЕЛЬ ВЫШЕ 75¢): Цена в стакане {cur_price:.0f}¢, фиксация сверхприбыли"

    # Триггер А-1: Антишумовой трейлинг-выход (откат >= max(8¢, 14% от пика), строго в плюсе относительно входа)
    elif trailing_active and (peak_price - cur_price) >= trail_pullback and cur_price > entry_price and cur_price > 0:
        trigger_reason = f"🎉 ТРЕЙЛИНГ-ТЕЙК (ЗАМОК ПРИБЫЛИ): Пик был {peak_price:.0f}¢, выход на откате {trail_pullback:.0f}¢ по {cur_price:.0f}¢"

    # Триггер А-2: Безубыток после трейлинга (Breakeven Lock: возврат к цене входа или ниже после активации трейлинга)
    elif trailing_active and cur_price <= entry_price and cur_price > 0:
        trigger_reason = f"🛡️ БЕЗУБЫТОК ПОСЛЕ ТРЕЙЛИНГА (BREAKEVEN LOCK): Возврат к цене входа {entry_price:.0f}¢ (пик был {peak_price:.0f}¢), защита капитала"

    # Триггер Б-1: Ранний перегрев страйка (до 13:30 LT станция уже на цели, овершут неизбежен прогревом солнца)
    # Не применяется к верхним хвостовым страйкам ('or higher'), у которых нет верхнего потолка (strike_high_c is None).
    elif (
        strike_high_c is not None
        and target_temp is not None
        and effective_high_c is not None
        and effective_high_c >= target_temp
        and local_time_val <= 13.5
        and rate_val >= 0.2
    ):
        trigger_reason = (
            f"☀️ РАННИЙ ПЕРЕГРЕВ СТРАЙКА ({effective_high_c:.1f}°C при цели {target_outcomes} в {local_dt.strftime('%H:%M')} LT): "
            f"Пик солнца впереди (+{rate_val:.1f}°C/ч), фиксация прибыли перед овершутом"
        )

    # Триггер Б-2: Превышение температуры (строго с учетом округления Polymarket: >= 22.5°C для 22°C или >= high_c для °F)
    elif strike_high_c is not None and effective_high_c is not None and effective_high_c >= strike_high_c:
        trigger_reason = (
            f"🛑 ЦЕЛЬ ПРОБИТА ВВЕРХ ({effective_high_c:.1f}°C >= {strike_high_c:.1f}°C): "
            f"Страйк {target_outcomes} сгорел, спасение остатка"
        )

    # Триггер В: Сезонный тайм-стоп (окно инсоляции закрыто, а дневной максимум так и не дотянул до нижней границы страйка)
    elif (
        (local_time_val >= heating_cutoff or "Окно закрыто" in rem_hours)
        and strike_low_c is not None
        and effective_high_c is not None
        and effective_high_c < strike_low_c
    ):
        cutoff_m = int((heating_cutoff % 1) * 60)
        trigger_reason = f"⏱️ СЕЗОННЫЙ ТАЙМ-СТОП ({int(heating_cutoff)}:{cutoff_m:02d} LT): Окно инсоляции завершено"

    # Триггер Г: Погодный парашют (обложные осадки / плотный Stratus при отставании от цели >= 1.5°C в единой шкале °C)
    elif is_blocking_rain_and_clouds(raw_metar) and (
        target_temp is None or effective_high_c is None or (target_temp - effective_high_c) >= 1.5
    ):
        trigger_reason = "🛑 ПОГОДНЫЙ ПАРАШЮТ: Обложные осадки блокируют дневной прогрев"
    elif 12.5 <= local_time_val <= heating_cutoff and (
        rate_val < 0.4
        and has_real_low_cloud(raw_metar)
        and (target_temp is not None and effective_high_c is not None and (target_temp - effective_high_c) >= 1.5)
    ):
        trigger_reason = "🛑 ПОГОДНЫЙ ПАРАШЮТ: Затухание темпа под плотной облачностью"

    # Триггер Д-0: Жесткий аварийный стоп-лосс (обвал >= 45% от входа держится >= 45 сек)
    # Защищает депозит от катастрофического слива (-70%..-90%), даже если сводка METAR еще не успела обновиться.
    elif is_hard_drop_condition and hard_drop_duration >= 45.0:
        drop_cents = entry_price - cur_price
        drop_pct = (drop_cents / entry_price) * 100
        trigger_reason = (
            f"🛑 ЖЁСТКИЙ АВАРИЙНЫЙ СТОП-ЛОСС (-{drop_cents:.0f}¢ / -{drop_pct:.0f}% держится {int(hard_drop_duration)}с): "
            f"Защита капитала от глубокого обвала стакана"
        )

    # Триггер Д: Умный стоп-лосс (сигнал стакана >= 12¢ или >= 25% держится >= 45 сек + МЕТЕО-ВЕРИФИКАЦИЯ)
    # Стакан используется как ранний сигнал тревоги, но финальный вердикт выносит только реальная погода.
    elif is_drop_condition and drop_duration >= 45.0:
        is_bad_weather, bad_weather_reason = check_weather_deterioration(
            raw_metar=raw_metar,
            temp_c=effective_high_c,
            target_temp=target_temp,
            rate_val=rate_val,
            local_time_val=local_time_val,
            heating_cutoff=heating_cutoff,
        )
        if is_bad_weather:
            drop_cents = entry_price - cur_price
            drop_pct = (drop_cents / entry_price) * 100
            trigger_reason = (
                f"🛑 СТОП-ЛОСС ПО СИГНАЛУ СТАКАНА + ПОГОДА (-{drop_cents:.0f}¢ / -{drop_pct:.0f}% держится {int(drop_duration)}с): "
                f"Обвал стакана подтвержден погодой ({bad_weather_reason}), спасение депозита"
            )
        else:
            # Погода отличная (солнце, прогрев в темпе, осадков нет).
            # Защита от маркетмейкера: игнорируем ложную просадку стакана!
            pass

    if not trigger_reason:
        return None

    _POSITION_DROP_TRACKER.pop(pos_id, None)
    _POSITION_HARD_DROP_TRACKER.pop(pos_id, None)

    is_paper = int(pos.get("is_paper") or 0)
    if is_paper:
        await asyncio.to_thread(close_position_with_exit, pos_id, cur_price, trigger_reason)
        pnl_val = round(((cur_price - entry_price) / entry_price) * 100, 1) if entry_price > 0 else 0.0
        pnl_str = f"{'+' if pnl_val >= 0 else ''}{pnl_val:.0f}%"
        profit_usd = (cur_price - entry_price) * float(pos.get("shares") or 2.5) / 100.0
        profit_str = f"{'+' if profit_usd >= 0 else ''}${profit_usd:.2f}"

        p_bal = await asyncio.to_thread(get_paper_balance, user_id)
        roi_sign = "+" if p_bal["roi_percent"] >= 0 else ""

        await asyncio.to_thread(
            record_daily_action,
            user_id, "SELL_PAPER", icao, target_outcomes, cur_price,
            {
                "reason": trigger_reason,
                "pnl_str": pnl_str,
                "pnl_usd": profit_str,
                "balance_after": f"${p_bal['total_equity']:.2f} USDC",
            }
        )

        paper_notify = (
            f"📝 <b>Босс, закрыл сделку, всё сделано как положено!</b>\n\n"
            f"• <b>Причина:</b> {trigger_reason}\n"
            f"• <b>Локация:</b> {city_name}\n"
            f"• <b>Исход:</b> <code>{target_outcomes}</code>\n"
            f"• <b>Вход:</b> <code>{entry_price:.0f}¢</code> | <b>Выход:</b> <b>{cur_price:.0f}¢</b>\n"
            f"• <b>Результат:</b> <b>{pnl_str}</b> (Виртуальный PnL: <b>{profit_str}</b>)\n"
            f"• <b>Итоговый банкролл:</b> <b>${p_bal['total_equity']:.2f} USDC</b> (свободно: <code>${p_bal['free_balance']:.2f}</code> | ROI: <b>{roi_sign}{p_bal['roi_percent']}%</b>)\n\n"
            f"📊 <i>Сделка зафиксирована в базе. Статистика не врет, в отличие от рыночной толпы.</i>"
        )
        try:
            await bot.send_message(user_id, paper_notify, parse_mode="HTML")
        except Exception as e:
            logger.error(f"Не удалось отправить уведомление о закрытии бумажной сделки: {e}")

        try:
            from state_sync import sync_state_to_telegram
            await sync_state_to_telegram(bot)
        except Exception:
            pass

        return trigger_reason

    # Проверяем наличие приватного ключа
    has_private_key = bool(wallet and wallet.get("private_key"))
    last_alert = str(pos.get("last_alert") or "")

    # Если приватного ключа нет — отправляем ЭКСТРЕННЫЙ сигнал на ручной выход
    if not has_private_key:
        if last_alert != trigger_reason:
            pnl_val = round(((cur_price - entry_price) / entry_price) * 100, 1) if entry_price > 0 else 0.0
            pnl_str = f"{'+' if pnl_val >= 0 else ''}{pnl_val:.0f}%"
            urgent_msg = (
                f"🚨 <b>СРОЧНЫЙ СИГНАЛ НА ВЫХОД ИЗ СДЕЛКИ!</b>\n\n"
                f"• <b>Причина:</b> {trigger_reason}\n"
                f"• <b>Локация:</b> {city_name}\n"
                f"• <b>Исход:</b> <code>{target_outcomes}</code>\n"
                f"• <b>Текущая цена в стакане:</b> <b>{cur_price:.0f}¢</b> (Вход: <code>{entry_price:.0f}¢</code> | Результат: <b>{pnl_str}</b>)\n\n"
                f"⚠️ <i>Приватный ключ не подключен — бот не может продать за тебя. "
                f"Срочно открой Polymarket или Predy и сбрось позицию по рынку прямо сейчас!</i>"
            )
            try:
                await bot.send_message(user_id, urgent_msg, parse_mode="HTML")
                await asyncio.to_thread(update_position_alert, pos_id, trigger_reason)
            except Exception as e:
                logger.error(f"Не удалось отправить ручной алерт выхода: {e}")
        return trigger_reason

    # Исполнение сделки
    token_id = pos.get("token_id") or get_outcome_token_id(orderbook, target_outcomes)
    if not token_id:
        logger.warning(f"Не найден token_id для {target_outcomes} в {icao}, автопродажа невозможна.")
        return None

    proxy_addr = wallet.get("proxy_address") or ""
    sig_type = int(wallet.get("signature_type") or 3)

    # Определяем доступный объем контрактов
    shares = await asyncio.to_thread(
        get_token_balance,
        wallet["private_key"],
        token_id,
        proxy_addr,
        sig_type,
    )
    if shares <= 0:
        shares = float(pos.get("shares") or 5.0)

    # Выполняем продажу
    success, order_id, details = await asyncio.to_thread(
        execute_market_sell,
        wallet["private_key"],
        token_id,
        shares,
        worst_price=0.01,
        proxy_address=proxy_addr,
        signature_type=sig_type,
    )

    if success:
        await asyncio.to_thread(close_position_with_exit, pos_id, cur_price, trigger_reason)
        pnl_val = round(((cur_price - entry_price) / entry_price) * 100, 1) if entry_price > 0 else 0.0
        pnl_str = f"{'+' if pnl_val >= 0 else ''}{pnl_val:.0f}%"
        profit_usd = (cur_price - entry_price) * shares / 100.0
        profit_str = f"{'+' if profit_usd >= 0 else ''}${profit_usd:.2f}"

        real_bal_line = ""
        bal_val_str = ""
        try:
            from clob_trader import get_wallet_collateral_balance
            real_bal = await asyncio.to_thread(
                get_wallet_collateral_balance,
                wallet.get("private_key", ""),
                wallet_address=wallet.get("wallet_address", ""),
                proxy_address=proxy_addr,
            )
            real_bal_line = f"• <b>Итоговый баланс:</b> <b>${real_bal:.2f} USDC</b>\n"
            bal_val_str = f"${real_bal:.2f} USDC"
        except Exception:
            pass

        await asyncio.to_thread(
            record_daily_action,
            user_id, "SELL_REAL", icao, target_outcomes, cur_price,
            {
                "reason": trigger_reason,
                "pnl_str": pnl_str,
                "pnl_usd": profit_str,
                "shares": shares,
                "balance_after": bal_val_str,
            }
        )

        notify_text = (
            f"⚡ <b>Босс, автопродажа исполнена, всё сделано как положено!</b>\n\n"
            f"• <b>Причина:</b> {trigger_reason}\n"
            f"• <b>Локация:</b> {city_name}\n"
            f"• <b>Исход:</b> <code>{target_outcomes}</code>\n"
            f"• <b>Объем:</b> <code>{shares:.2f} контрактов</code>\n"
            f"• <b>Цена выхода:</b> <b>{cur_price:.0f}¢</b> (Вход: <code>{entry_price:.0f}¢</code> | Результат: <b>{pnl_str}</b> | PnL: <b>{profit_str}</b>)\n"
            f"{real_bal_line}\n"
            f"💰 <i>Прибыль на базе. Пока остальные гадают по облакам, мы считаем USDC.</i>"
        )
        try:
            await bot.send_message(user_id, notify_text, parse_mode="HTML")
        except Exception as e:
            logger.error(f"Не удалось отправить уведомление об автопродаже: {e}")

        try:
            from state_sync import sync_state_to_telegram
            await sync_state_to_telegram(bot)
        except Exception:
            pass

        return trigger_reason
    else:
        err_msg = str(order_id)
        logger.error(f"Сбой исполнения автопродажи для позиции {pos_id}: {err_msg}")
        last_alert = str(pos.get("last_alert") or "")
        if f"SELL_FAIL_{err_msg}" != last_alert:
            await asyncio.to_thread(
                record_daily_action,
                user_id, "ERROR", icao, target_outcomes, cur_price,
                {
                    "error": f"Сбой автопродажи CLOB: {err_msg}",
                    "reason": trigger_reason,
                }
            )
            diag_text = (
                f"⚠️ <b>ВНИМАНИЕ: СБОЙ АВТОПРОДАЖИ НА БИРЖЕ!</b>\n\n"
                f"• <b>Локация:</b> {city_name} (<code>{target_outcomes}</code>)\n"
                f"• <b>Причина срабатывания:</b> {trigger_reason}\n"
                f"• <b>Ошибка биржи:</b> <code>{err_msg}</code>\n"
                f"• <b>Текущая цена:</b> <b>{cur_price:.0f}¢</b>\n\n"
                f"🚨 <i>Срочно сбрось позицию вручную на Polymarket / Predy и скопируй это сообщение разработчику для исправления!</i>"
            )
            try:
                await bot.send_message(user_id, diag_text, parse_mode="HTML")
                await asyncio.to_thread(update_position_alert, pos_id, f"SELL_FAIL_{err_msg}")
            except Exception:
                pass
        return None


def estimate_strike_probability(
    target_val: float,
    models: Dict[str, float],
    strike_low_c: Optional[float],
    strike_high_c: Optional[float],
    rem_hours: float = 3.0,
    observed_max_c: Optional[float] = None,
    raw_metar: str = "",
) -> float:
    """
    Оценивает честную вероятность попадания дневного максимума в границы страйка [strike_low_c, strike_high_c)
    через нормальное распределение (Gaussian CDF) с динамическим разбросом sigma:
    учитывает разброс моделей, оставшееся время прогрева, облачность и уже зафиксированный максимум дня.
    """
    if strike_high_c is not None and observed_max_c is not None and observed_max_c >= strike_high_c:
        return 0.01

    def _norm_cdf(x: float, mu: float, sigma: float) -> float:
        return 0.5 * (1.0 + math.erf((x - mu) / (sigma * math.sqrt(2.0))))

    vals = [float(v) for v in models.values() if v is not None]
    if len(vals) >= 2:
        mean_v = sum(vals) / len(vals)
        model_std = math.sqrt(sum((v - mean_v) ** 2 for v in vals) / len(vals))
    else:
        model_std = 0.65

    # Базовая неопределенность зависит от оставшихся часов до пика и ясности неба
    time_sigma = 0.35 + 0.12 * max(0.0, min(rem_hours, 6.0))
    sky_factor = 0.90 if any(c in raw_metar for c in ("CAVOK", "CLR", "SKC")) else (1.15 if has_real_low_cloud(raw_metar) else 1.0)
    sigma = max(0.45, min(2.0, math.hypot(model_std, time_sigma) * sky_factor))

    mu = float(target_val)
    if observed_max_c is not None and observed_max_c > mu:
        mu = float(observed_max_c)

    p_upper = 1.0 if strike_high_c is None else _norm_cdf(strike_high_c, mu, sigma)
    p_lower = 0.0 if strike_low_c is None else _norm_cdf(strike_low_c, mu, sigma)

    # Если наблюдаемый максимум уже внутри выигрышного страйка, нижний барьер уже преодолен
    if strike_low_c is not None and observed_max_c is not None and observed_max_c >= strike_low_c:
        p_lower = 0.0

    prob = max(0.01, min(0.99, p_upper - p_lower))
    return round(prob, 4)


def calculate_candidate_confidence(
    icao: str,
    models: Dict[str, float],
    raw_metar: str,
    target_strike: int,
    cand_price_cents: float,
    rate_val: float = 0.0,
    local_hour: float = 12.0,
) -> Tuple[float, str, List[str]]:
    """
    Рассчитывает рейтинг надежности кандидата (0..100) и текстовую метку:
    🟢 ВЫСОКАЯ УВЕРЕННОСТЬ (>= 75)
    🟡 СРЕДНЯЯ УВЕРЕННОСТЬ (50..74)
    ⛔ СКИП (< 50)
    """
    score = 50.0
    reasons = []

    # 1. Проверка блокирующих факторов погоды
    if is_blocking_rain_and_clouds(raw_metar):
        return 0.0, "⛔ СКИП (Осадки/Туман)", ["Обложные осадки блокируют дневной прогрев"]

    # 2. Согласованность ведущих моделей (ICON, GFS, ECMWF)
    vals = [v for k, v in models.items() if v is not None and k in ("icon_global", "gfs_global", "ecmwf_hres")]
    if len(vals) >= 2:
        spread = max(vals) - min(vals)
        if spread <= 0.6:
            score += 25.0
            reasons.append(f"Консенсус моделей: разброс всего {spread:.1f}°C")
        elif spread <= 1.0:
            score += 15.0
            reasons.append(f"Умеренный разброс моделей ({spread:.1f}°C)")
        elif spread > 1.8:
            score -= 25.0
            reasons.append(f"Высокий рассинхрон моделей ({spread:.1f}°C)")
    elif vals:
        score += 10.0

    # 3. Ценовой диапазон токена в стакане
    if 25.0 <= cand_price_cents <= 50.0:
        score += 20.0
        reasons.append(f"Оптимальный диапазон входа ({cand_price_cents:.0f}¢)")
    elif 50.0 < cand_price_cents <= 55.0:
        score += 12.0
        reasons.append(f"Высокая рыночная вероятность победы ({cand_price_cents:.0f}¢)")
    elif 18.0 <= cand_price_cents < 25.0:
        score += 10.0
        reasons.append(f"Дешевый токен с высоким плечом ({cand_price_cents:.0f}¢)")
    elif cand_price_cents > 55.0:
        score -= 25.0
        reasons.append(f"Рынок перегрет маркетмейкером ({cand_price_cents:.0f}¢)")
    elif cand_price_cents < 15.0:
        score -= 20.0
        reasons.append(f"Слишком низкая рыночная вероятность ({cand_price_cents:.0f}¢)")

    # 4. Облачность и синоптические драйверы
    if any(c in raw_metar for c in ["CAVOK", "CLR", "SKC"]):
        score += 10.0
        reasons.append("Чистое небо: максимальная инсоляция")
    elif has_real_low_cloud(raw_metar):
        score -= 15.0
        reasons.append("Низкая слоистая облачность на полосе")

    score = max(0.0, min(100.0, round(score, 1)))
    if score >= 75.0:
        label = "🟢 ВЫСОКАЯ УВЕРЕННОСТЬ"
    elif score >= 50.0:
        label = "🟡 СРЕДНЯЯ УВЕРЕННОСТЬ"
    else:
        label = "⛔ СКИП (Недостаточно надежности)"

    return score, label, reasons


async def check_and_execute_auto_buy(
    bot: Bot,
    cities_metrics: List[Dict[str, Any]],
    include_standby: bool = False,
) -> None:
    """
    Автоматически анализирует кандидатов дня и совершает покупки (реальные или бумажные)
    с учетом режима пользователя, баланса кошелька, солнечной инсоляции и рейтинга надежности.
    При include_standby=True дополнительно опрашивает резервные города (Сеул RKSI, Анкара LTAC)
    и включает их в отбор, если на Polymarket есть активный стакан котировок.
    """
    async with get_trade_sync_lock():
        await _check_and_execute_auto_buy_impl(bot, cities_metrics, include_standby=include_standby)


async def _check_and_execute_auto_buy_impl(
    bot: Bot,
    cities_metrics: List[Dict[str, Any]],
    include_standby: bool = False,
) -> None:
    # Круглосуточный режим: каждая метеостанция фильтруется по собственному местному солнечному окну (LT)

    all_metrics = list(cities_metrics)
    if include_standby:
        existing_icaos = {str(cm.get("icao", "")).strip().upper() for cm in all_metrics if cm}
        standby_needed = [s for s in STANDBY_AUTO_BUY_CITIES.keys() if s not in existing_icaos]
        if standby_needed:
            async def _safe_standby(s_icao: str):
                try:
                    return await asyncio.wait_for(collect_city_metrics(s_icao), timeout=12.0)
                except Exception as e_s:
                    logger.debug(f"Не удалось опросить резервный город {s_icao}: {e_s}")
                    return None
            st_res = await asyncio.gather(*(_safe_standby(s) for s in standby_needed))
            for st_cm in st_res:
                if st_cm and st_cm.get("orderbook"):
                    all_metrics.append(st_cm)

    subscribers = await asyncio.to_thread(get_all_subscribers)
    admin_id = getattr(config, "ADMIN_CHAT_ID", None)
    all_uids = set(subscribers)
    if admin_id:
        try:
            all_uids.add(int(admin_id))
        except (ValueError, TypeError):
            pass

    for uid in all_uids:
        wallet = await asyncio.to_thread(get_user_wallet, uid)
        mode = await asyncio.to_thread(get_trading_mode, uid)
        existing_positions = await asyncio.to_thread(get_user_positions, uid)

        candidates = []
        seen_city_dates = set()
        for cm in all_metrics:
            if not cm:
                continue
            icao = cm["icao"]
            orderbook = cm.get("orderbook", [])
            models = cm.get("models_max", {})
            raw_metar = cm.get("raw_metar", "")
            rate_val = cm.get("rate_val", 0.0)
            local_dt = cm.get("local_dt")
            local_hour = local_dt.hour if local_dt else 12
            local_time_val = (local_dt.hour + local_dt.minute / 60.0) if local_dt else 12.0
            target_date = local_dt.strftime("%Y-%m-%d") if local_dt else datetime.now().strftime("%Y-%m-%d")
            if (icao, target_date) in seen_city_dates:
                continue
            seen_city_dates.add((icao, target_date))
            heating_cutoff, _ = get_seasonal_heating_cutoff(local_dt.month if local_dt else 10, icao=icao)
            rem_hours_str = cm.get("rem_hours_str", "")
            temp_c = cm.get("temp_c")

            # В боевом режиме бумажные тестовые заглушки не должны блокировать реальную сделку по городу
            already_has_pos = any(
                p.get("icao") == icao
                and p.get("target_date") == target_date
                and (mode != "REAL" or not p.get("is_paper"))
                for p in existing_positions
            )
            if already_has_pos:
                continue

            closed_today = await asyncio.to_thread(
                is_position_closed_today, uid, icao, None, target_date, only_real=(mode == "REAL")
            )
            if closed_today:
                await asyncio.to_thread(
                    record_daily_action,
                    uid, "SKIP", icao, "", 0.0,
                    {"reason": f"По городу {icao} сегодня уже была закрыта сделка (защита от повторного входа)"}
                )
                continue

            # Фильтр солнечной инсоляции: исключаем утро до старта и вечер после пика прогрева
            if local_time_val < 8.5:
                await asyncio.to_thread(
                    record_daily_action,
                    uid, "SKIP", icao, "", 0.0,
                    {"reason": f"Раннее утро ({local_dt.strftime('%H:%M LT')}), прогрев еще не стартовал"}
                )
                continue

            if local_time_val >= (heating_cutoff - 0.5) or "Окно закрыто" in rem_hours_str:
                await asyncio.to_thread(
                    record_daily_action,
                    uid, "SKIP", icao, "", 0.0,
                    {"reason": f"Пик инсоляции пройден ({local_dt.strftime('%H:%M LT')} / окно {heating_cutoff:.1f} LT)"}
                )
                continue

            target_val, priority_name = _get_priority_target(
                icao, models, cm.get("avg_peak", 20.0), raw_metar,
                local_dt=local_dt, current_temp=temp_c, rate_val=rate_val, heating_cutoff=heating_cutoff
            )
            target_strike = get_strike_for_temp(target_val)
            strike_str = f"{target_strike}°C"

            # Проверка текущей и максимальной дневной температуры против страйка
            observed_max_c = cm.get("observed_max_c")
            valid_entry_temps = [float(v) for v in (temp_c, observed_max_c) if v is not None]
            effective_high_entry = max(valid_entry_temps) if valid_entry_temps else None
            if effective_high_entry is not None and effective_high_entry >= target_strike:
                if rate_val <= 0.2 or local_time_val >= (heating_cutoff - 1.0):
                    reason_msg = f"Фактический пик дня уже сформирован ({effective_high_entry:.1f}°C), дневной прогрев завершен"
                else:
                    reason_msg = f"Дневной максимум уже {effective_high_entry:.1f}°C (цель {target_strike}°C взята)"
                await asyncio.to_thread(
                    record_daily_action,
                    uid, "SKIP", icao, strike_str, 0.0,
                    {"reason": reason_msg}
                )
                continue

            # Защита от утренней ловушки овершута:
            # Если до закрытия окна прогрева еще более 1.5 часов (rem_h >= 1.5),
            # а до целевого страйка остался слишком маленький зазор для текущего темпа прогрева:
            # 1. Жесткий барьер: gap <= 0.7°C при темпе >= 0.7°C/ч
            # 2. Динамический барьер утреннего перегрева: при темпе >= 1.2°C/ч и rem_h >= 2.0ч
            #    минимально ожидаемый прирост (rate_val * min(rem_h, 2.0) * 0.5) превышает gap.
            rem_h_entry = max(0.0, heating_cutoff - local_time_val)
            if temp_c is not None and rem_h_entry >= 1.5 and rate_val >= 0.7:
                gap = target_strike - temp_c
                min_projected_rise = rate_val * min(rem_h_entry, 2.0) * 0.5
                is_dynamic_overshoot = (rem_h_entry >= 2.0 and rate_val >= 1.2 and gap < min_projected_rise)
                if gap <= 0.7 or is_dynamic_overshoot:
                    await asyncio.to_thread(
                        record_daily_action,
                        uid, "SKIP", icao, strike_str, 0.0,
                        {"reason": f"Ловушка овершута: до страйка {strike_str} всего {gap:.1f}°C при темпе +{rate_val:.1f}°C/ч и {rem_h_entry:.1f}ч солнца впереди"}
                    )
                    continue

            # Максимально допустимый разрыв прогрева до цели:
            # При ясном солнце (CAVOK/CLR) или для Мадрида/Анкары (LEMD/LTAC) дневной прогрев на плато достигает 9-11°C
            is_clear_sky = any(c in raw_metar for c in ["CAVOK", "CLR", "SKC"])
            max_allowed_gap = 9.5 if (is_clear_sky or icao in ("LEMD", "LTAC")) else 5.0

            if temp_c is not None and (target_strike - temp_c) > max_allowed_gap:
                await asyncio.to_thread(
                    record_daily_action,
                    uid, "SKIP", icao, strike_str, 0.0,
                    {"reason": f"Слишком большой разрыв до цели ({target_strike - temp_c:.1f}°C прогрева, лимит {max_allowed_gap:.1f}°C)"}
                )
                continue

            matched_item = None
            best_temp_diff = 0.81
            for item in orderbook:
                t_val = item.get("temp")
                if t_val is not None:
                    # Для американских °F-диапазонов (шириной 2°F ≈ 1.1°C) сравниваем с точным непрерывным прогнозом target_val,
                    # не теряя точность на предварительном округлении до целого °C.
                    match_ref = target_val if item.get("is_fahrenheit") else target_strike
                    diff = abs(t_val - match_ref)
                    if diff < best_temp_diff:
                        best_temp_diff = diff
                        matched_item = item

            if not matched_item:
                await asyncio.to_thread(
                    record_daily_action,
                    uid, "SKIP", icao, strike_str, 0.0,
                    {"reason": f"Страйк {strike_str} отсутствует в биржевом стакане"}
                )
                continue

            price_cents = matched_item.get("price_cents", 0.0)
            token_id = matched_item.get("token_id", "")
            title = matched_item.get("title", strike_str)

            # Проверяем живой биржевой стакан (Best Ask и спред), чтобы не переплачивать на широком спреде
            if token_id:
                try:
                    from polymarket_service import fetch_clob_best_prices
                    live_book = await fetch_clob_best_prices(token_id)
                    if live_book.get("ask_cents") is not None and live_book["ask_cents"] > 0:
                        price_cents = live_book["ask_cents"]
                    spread_c = live_book.get("spread_cents")
                    if spread_c is not None and spread_c > 14.0:
                        await asyncio.to_thread(
                            record_daily_action,
                            uid, "SKIP", icao, title, price_cents,
                            {"reason": f"Слишком широкий спред в стакане ({spread_c:.0f}¢ > 14¢)"}
                        )
                        continue
                except Exception:
                    pass

            # Честная оценка вероятности и математического перевеса (EV) вместо слепого коридора 20-55¢
            from polymarket_service import parse_strike_bounds_c
            s_low_c, s_high_c, _ = parse_strike_bounds_c(title)
            fair_prob = estimate_strike_probability(
                target_val=target_val,
                models=models,
                strike_low_c=s_low_c,
                strike_high_c=s_high_c,
                rem_hours=rem_h_entry,
                observed_max_c=observed_max_c,
                raw_metar=raw_metar,
            )
            edge_cents = round(fair_prob * 100.0 - price_cents, 1)

            # Рабочий EV-коридор: 15-72¢, но дороже 55¢ — только верняки (шанс >= 72% и перевес >= +12¢)
            if price_cents < 15.0 or price_cents > 72.0:
                await asyncio.to_thread(
                    record_daily_action,
                    uid, "SKIP", icao, title, price_cents,
                    {
                        "reason": f"Цена вне рабочего EV-диапазона 15-72¢ ({price_cents:.0f}¢)",
                        "metar_obs_utc": cm.get("metar_obs_utc"),
                        "metar_lag_sec": cm.get("metar_lag_sec"),
                        "metar_source": cm.get("metar_source"),
                    }
                )
                continue

            if price_cents > 55.0 and (fair_prob < 0.72 or edge_cents < 12.0):
                await asyncio.to_thread(
                    record_daily_action,
                    uid, "SKIP", icao, title, price_cents,
                    {
                        "reason": f"Дорогой вход ({price_cents:.0f}¢) без достаточного перевеса (шанс {fair_prob*100:.0f}%, перевес {edge_cents:+.0f}¢)",
                        "metar_obs_utc": cm.get("metar_obs_utc"),
                        "metar_lag_sec": cm.get("metar_lag_sec"),
                        "metar_source": cm.get("metar_source"),
                    }
                )
                continue

            if edge_cents < 8.0:
                await asyncio.to_thread(
                    record_daily_action,
                    uid, "SKIP", icao, title, price_cents,
                    {
                        "reason": f"Недостаточный математический перевес (шанс {fair_prob*100:.0f}% vs цена {price_cents:.0f}¢, перевес {edge_cents:+.0f}¢ < +8¢)",
                        "metar_obs_utc": cm.get("metar_obs_utc"),
                        "metar_lag_sec": cm.get("metar_lag_sec"),
                        "metar_source": cm.get("metar_source"),
                    }
                )
                continue

            conf_score, conf_label, conf_reasons = calculate_candidate_confidence(
                icao, models, raw_metar, target_strike, price_cents, rate_val, local_hour
            )
            # Бонус рейтинга за подтвержденный высокий EV-перевес при цене > 55¢
            if price_cents > 55.0 and edge_cents >= 12.0 and fair_prob >= 0.72:
                conf_score = min(100.0, conf_score + 20.0)
            conf_reasons = list(conf_reasons) + [
                f"Мат. перевес: шанс {fair_prob*100:.0f}% vs рынок {price_cents:.0f}¢ (+{edge_cents:.0f}¢ EV)"
            ]

            # Кандидат принимается к покупке только если уверенность >= 70
            if conf_score < 70.0:
                await asyncio.to_thread(
                    record_daily_action,
                    uid, "SKIP", icao, title, price_cents,
                    {
                        "reason": f"Низкий рейтинг надежности ({conf_score:.0f}/100)",
                        "reasons": conf_reasons,
                        "metar_obs_utc": cm.get("metar_obs_utc"),
                        "metar_lag_sec": cm.get("metar_lag_sec"),
                        "metar_source": cm.get("metar_source"),
                    }
                )
                continue

            candidates.append({
                "icao": icao,
                "city_name": cm.get("city_name", icao),
                "outcomes": title if matched_item.get("is_fahrenheit") else strike_str,
                "target_date": target_date,
                "token_id": token_id,
                "price_cents": price_cents,
                "fair_prob": fair_prob,
                "edge_cents": edge_cents,
                "conf_score": conf_score,
                "conf_label": conf_label,
                "conf_reasons": conf_reasons,
                "title": title,
                "models": models,
                "raw_metar": raw_metar,
                "rate_str": cm.get("rate_str", "Н/Д"),
                "rem_hours_str": rem_hours_str,
                "metar_obs_utc": cm.get("metar_obs_utc"),
                "metar_lag_sec": cm.get("metar_lag_sec"),
                "metar_source": cm.get("metar_source"),
            })

        if not candidates:
            continue

        # Сортируем кандидатов по рейтингу надежности (от высшего к низшему)
        candidates.sort(key=lambda x: x["conf_score"], reverse=True)

        has_pk = bool(wallet and wallet.get("private_key"))
        proxy_addr = wallet.get("proxy_address") if wallet else ""
        sig_type = int(wallet.get("signature_type") or 3) if wallet else 3

        # Бумажный банк ВСЕГДА считается независимо от реального микро-депозита
        p_bal = await asyncio.to_thread(get_paper_balance, uid)
        paper_equity = float(p_bal["total_equity"])
        paper_open_allocated = float(p_bal["open_allocated_usd"])
        paper_free_cash = float(p_bal["free_balance"])

        # Расчет базового баланса и лимитов риска в зависимости от режима торговли
        if mode == "REAL":
            pk_val = wallet.get("private_key", "") if wallet else ""
            wallet_addr = wallet.get("wallet_address", "") if wallet else ""
            real_cash = await asyncio.to_thread(
                get_wallet_collateral_balance,
                raw_key=pk_val,
                wallet_address=wallet_addr,
                proxy_address=proxy_addr,
            )
            open_real_positions = [p for p in existing_positions if not p.get("is_paper") and p.get("status") == "OPEN"]
            open_real_allocated = sum((float(p.get("entry_price") or 0.0) * float(p.get("shares") or 1.0)) / 100.0 for p in open_real_positions)
            effective_balance = max(real_cash + open_real_allocated, real_cash)
            open_allocated = open_real_allocated
            free_cash = real_cash
        else:
            effective_balance = paper_equity
            open_allocated = paper_open_allocated
            free_cash = paper_free_cash

        opened_real_keys = {
            (p.get("icao"), p.get("target_date"))
            for p in existing_positions
            if not p.get("is_paper") and p.get("status") == "OPEN"
        }
        opened_paper_keys = {
            (p.get("icao"), p.get("target_date"))
            for p in existing_positions
            if p.get("is_paper") and p.get("status") == "OPEN"
        }

        async def _can_open_paper(cand_icao: str, cand_date: str) -> bool:
            if (cand_icao, cand_date) in opened_paper_keys:
                return False
            closed_paper = await asyncio.to_thread(
                is_position_closed_today, uid, cand_icao, None, cand_date, only_real=False
            )
            return not closed_paper

        async def _open_paper_trade(
            cand_item: Dict[str, Any],
            reason_note: str,
            is_ai_approved_flag: bool = True,
            ai_reason_str: str = "",
            send_notify: bool = True,
            show_ai_line: bool = False,
        ) -> Optional[Dict[str, Any]]:
            nonlocal paper_open_allocated, paper_free_cash
            if not await _can_open_paper(cand_item["icao"], cand_item["target_date"]):
                return None
            p_sizing = calculate_risk_managed_order_size(
                balance=paper_equity,
                conf_score=cand_item["conf_score"],
                price_cents=cand_item["price_cents"],
                max_portfolio_exposure_pct=0.50,
                open_positions_allocated_usd=paper_open_allocated,
                fair_prob=cand_item.get("fair_prob"),
            )
            if not p_sizing["allowed"] or paper_free_cash < p_sizing["cost_usd"]:
                return None
            p_cost = p_sizing["cost_usd"]
            p_shares = p_sizing["shares"]
            p_risk_pct = p_sizing["risk_pct"]
            await asyncio.to_thread(
                add_position,
                uid,
                cand_item["icao"],
                cand_item["outcomes"],
                cand_item["target_date"],
                cand_item["price_cents"],
                p_shares,
                cand_item["token_id"],
                1,  # is_paper = 1
                cand_item["conf_score"],
            )
            opened_paper_keys.add((cand_item["icao"], cand_item["target_date"]))
            paper_open_allocated += p_cost
            paper_free_cash = max(0.0, paper_equity - paper_open_allocated)
            await asyncio.to_thread(
                record_daily_action,
                uid, "BUY_PAPER", cand_item["icao"], cand_item["outcomes"], cand_item["price_cents"],
                {
                    "amount_usd": p_cost,
                    "shares": p_shares,
                    "risk_pct": p_risk_pct,
                    "conf_score": cand_item["conf_score"],
                    "conf_label": cand_item["conf_label"],
                    "paper_reason": reason_note,
                    "reasons": cand_item["conf_reasons"],
                    "ai_verdict": ai_reason_str,
                }
            )
            if send_notify:
                reasons_str_p = "\n".join(f"• {r}" for r in cand_item["conf_reasons"])
                ai_paper_line_p = (
                    f"• <b>AI-валидация:</b> {'🟢 ОДОБРЕНО' if is_ai_approved_flag else '🛑 ВЕТО'} (<i>{ai_reason_str}</i>)\n"
                    if show_ai_line else ""
                )
                paper_msg_p = (
                    f"📝 <b>Босс, взял новую бумажную цель, всё сделано как положено!</b>\n\n"
                    f"• <b>Локация:</b> {cand_item['city_name']}\n"
                    f"• <b>Исход:</b> <code>{cand_item['outcomes']}</code>\n"
                    f"• <b>Виртуальная цена входа:</b> <b>{cand_item['price_cents']:.0f}¢</b>\n"
                    f"• <b>Виртуальный баланс:</b> <b>${paper_equity:.2f} USDC</b> (свободно: <b>${paper_free_cash:.2f} USDC</b>)\n"
                    f"• <b>Сайз позиции:</b> <b>${p_cost:.2f} USDC</b> (доля: <b>{p_risk_pct}%</b> от депозита | ~{p_shares:.2f} шт.)\n"
                    f"• <b>Рейтинг надежности:</b> {cand_item['conf_label']} (<b>{cand_item['conf_score']:.0f}/100</b>)\n"
                    f"{ai_paper_line_p}"
                    f"• <b>Причина виртуального входа:</b> <i>{reason_note}</i>\n"
                    f"<b>Факторы выбора:</b>\n{reasons_str_p}\n\n"
                    f"📊 <i>Бот ведет позицию. Маркетмейкерам приготовиться.</i>"
                )
                try:
                    await bot.send_message(uid, paper_msg_p, parse_mode="HTML")
                except Exception as err_p:
                    logger.debug(f"Не удалось отправить уведомление о бумажной сделке: {err_p}")
            return p_sizing

        for idx, cand in enumerate(candidates):
            # При разгоне реального микро-депозита (< $5.00) реальный капитал идет в топ-1,
            # но бумажный тест НЕ блокируется — тестируем остальные сильные города на бумажном банке!
            if mode == "REAL" and effective_balance < 5.0 and idx > 0:
                opened_p = await _open_paper_trade(
                    cand,
                    "Режим реального микро-депозита (<$5.00): независимый бумажный тест",
                    send_notify=True,
                )
                if not opened_p:
                    await asyncio.to_thread(
                        record_daily_action,
                        uid, "SKIP", cand["icao"], cand["outcomes"], cand["price_cents"],
                        {"reason": "Микро-депозит (<$5.00): капитал сконцентрирован в топ-1 сделке", "conf_score": cand["conf_score"]}
                    )
                continue

            # Проверяем мани-менеджмент и допустимый размер позиции (с настоящим Quarter-Kelly по fair_prob)
            sizing = calculate_risk_managed_order_size(
                balance=effective_balance,
                conf_score=cand["conf_score"],
                price_cents=cand["price_cents"],
                max_portfolio_exposure_pct=0.50,
                open_positions_allocated_usd=open_allocated,
                fair_prob=cand.get("fair_prob"),
            )

            if not sizing["allowed"]:
                # Если в режиме REAL реальный кошелек занят/мал, не душим бумажный тест
                if mode == "REAL":
                    opened_p = await _open_paper_trade(
                        cand,
                        f"Лимит реального кошелька ({sizing['reason']}): независимый бумажный тест",
                        send_notify=True,
                    )
                    if opened_p:
                        continue
                await asyncio.to_thread(
                    record_daily_action,
                    uid, "SKIP", cand["icao"], cand["outcomes"], cand["price_cents"],
                    {"reason": sizing["reason"], "conf_score": cand["conf_score"]}
                )
                continue

            trade_cost = sizing["cost_usd"]
            shares = sizing["shares"]
            risk_pct = sizing["risk_pct"]

            # В реальную сделку допускается топ-кандидат с рейтингом >= 75.0 (при микро-балансе <$5) или >= 80.0
            min_conf_thresh = 75.0 if effective_balance < 5.0 else 80.0
            is_top_pick = (cand["conf_score"] >= min_conf_thresh and free_cash >= trade_cost)

            # === AI-ВАЛИДАЦИЯ НЕЙРОСЕТЬЮ (GEMINI RISK VALIDATION) ===
            from gemini_analyzer import validate_candidate_ai
            is_ai_approved = True
            ai_reason = "Подтверждено по математическому алгоритму"

            if (mode == "REAL" and is_top_pick and has_pk) or (mode == "PAPER" and idx == 0 and cand["conf_score"] >= 75.0):
                try:
                    is_ai_approved, ai_reason = await asyncio.wait_for(
                        validate_candidate_ai(
                            icao=cand["icao"],
                            city_name=cand["city_name"],
                            target_outcomes=cand["outcomes"],
                            price_cents=cand["price_cents"],
                            models=cand.get("models", {}),
                            raw_metar=cand.get("raw_metar", ""),
                            rate_str=cand.get("rate_str", "Н/Д"),
                            rem_hours_str=cand.get("rem_hours_str", "Н/Д"),
                            conf_score=cand["conf_score"],
                            conf_reasons=cand["conf_reasons"],
                        ),
                        timeout=15.0,
                    )
                except Exception as e_ai:
                    logger.warning(f"Ошибка AI-валидации: {e_ai}")
                    is_ai_approved = True
                    ai_reason = "AI-валидация временно недоступна, допущено по математике"

            # Если нейросеть НАЛОЖИЛА ВЕТО на реальную сделку — спасаем деньги!
            if mode == "REAL" and is_top_pick and has_pk and not is_ai_approved:
                await asyncio.to_thread(
                    record_daily_action,
                    uid, "SKIP", cand["icao"], cand["outcomes"], cand["price_cents"],
                    {"reason": f"AI-вето нейросети: {ai_reason}", "conf_score": cand["conf_score"]}
                )
                veto_paper = await _open_paper_trade(
                    cand,
                    f"🛡️ ВЕТО НЕЙРОСЕТИ (Защита депозита): {ai_reason}",
                    is_ai_approved_flag=False,
                    ai_reason_str=ai_reason,
                    send_notify=False,
                )
                v_cost = veto_paper["cost_usd"] if veto_paper else trade_cost
                v_shares = veto_paper["shares"] if veto_paper else shares
                v_risk = veto_paper["risk_pct"] if veto_paper else risk_pct
                veto_msg = (
                    f"🛡️ <b>НЕЙРОСЕТЬ ОТКЛОНИЛА СДЕЛКУ (ЗАЩИТА ДЕПОЗИТА)</b>\n\n"
                    f"• <b>Локация:</b> {cand['city_name']}\n"
                    f"• <b>Исход:</b> <code>{cand['outcomes']}</code> (цена: <b>{cand['price_cents']:.0f}¢</b>)\n"
                    f"• <b>Баланс кошелька:</b> <b>${effective_balance:.2f} USDC</b> (свободно: <b>${free_cash:.2f} USDC</b>)\n"
                    f"• <b>Сайз бумажного теста:</b> <b>${v_cost:.2f} USDC</b> (доля: <b>{v_risk}%</b> от бумажного банка | ~{v_shares:.2f} шт.)\n"
                    f"• <b>Рейтинг формулы:</b> {cand['conf_score']:.0f}/100 (математический фильтр был пройден)\n"
                    f"• <b>Вердикт AI-синоптика:</b> 🛑 <i>{ai_reason}</i>\n\n"
                    f"💡 <i>Реальная покупка отменена для защиты баланса! Исход переведен в бумажный тест (${v_cost:.2f} USDC) для проверки точности нейросети.</i>"
                )
                try:
                    await bot.send_message(uid, veto_msg, parse_mode="HTML")
                except Exception:
                    pass
                continue

            # 1. Реальная сделка на Polymarket CLOB
            if mode == "REAL" and is_top_pick and has_pk and is_ai_approved:
                # Строгая защита от дублирования реальной сделки по тому же городу и дате
                if (cand["icao"], cand["target_date"]) in opened_real_keys:
                    continue
                already_closed_real = await asyncio.to_thread(
                    is_position_closed_today, uid, cand["icao"], None, cand["target_date"], only_real=True
                )
                if already_closed_real:
                    continue
                buy_max_price = round(min(0.66, (cand["price_cents"] + 4.0) / 100.0), 2)
                min_5_with_slippage = round(math.ceil(5.0 * buy_max_price * 100.0) / 100.0, 2)
                exec_amount_usd = trade_cost
                can_bump_to_5 = free_cash >= min_5_with_slippage and (
                    effective_balance < 5.0 or (open_allocated + min_5_with_slippage) <= (effective_balance * 0.50 + 1e-6)
                )
                if exec_amount_usd < min_5_with_slippage and can_bump_to_5:
                    exec_amount_usd = min_5_with_slippage

                success, order_id, resp = await asyncio.to_thread(
                    execute_market_buy,
                    wallet["private_key"],
                    cand["token_id"],
                    amount_usd=exec_amount_usd,
                    max_price=buy_max_price,
                    proxy_address=proxy_addr,
                    signature_type=sig_type,
                )
                if success:
                    recorded_shares = (
                        max(shares, round(exec_amount_usd / buy_max_price, 2))
                        if exec_amount_usd > trade_cost
                        else shares
                    )
                    recorded_cost = (
                        round(recorded_shares * (cand["price_cents"] / 100.0), 2)
                        if exec_amount_usd > trade_cost
                        else trade_cost
                    )
                    await asyncio.to_thread(
                        add_position,
                        uid,
                        cand["icao"],
                        cand["outcomes"],
                        cand["target_date"],
                        cand["price_cents"],
                        recorded_shares,
                        cand["token_id"],
                        0,  # is_paper = 0
                        cand["conf_score"],
                    )
                    opened_real_keys.add((cand["icao"], cand["target_date"]))
                    open_allocated += recorded_cost
                    free_cash = max(0.0, free_cash - recorded_cost)
                    await asyncio.to_thread(
                        record_daily_action,
                        uid, "BUY_REAL", cand["icao"], cand["outcomes"], cand["price_cents"],
                        {
                            "amount_usd": recorded_cost,
                            "shares": recorded_shares,
                            "risk_pct": risk_pct,
                            "conf_score": cand["conf_score"],
                            "conf_label": cand["conf_label"],
                            "reasons": cand["conf_reasons"],
                            "ai_verdict": ai_reason,
                            "metar_obs_utc": cand.get("metar_obs_utc"),
                            "metar_lag_sec": cand.get("metar_lag_sec"),
                            "metar_source": cand.get("metar_source"),
                        }
                    )
                    reasons_str = "\n".join(f"• {r}" for r in cand["conf_reasons"])
                    lag_sec = cand.get("metar_lag_sec")
                    lag_src = str(cand.get("metar_source") or "awc").upper()
                    lag_line = f"• <b>Реакция на сводку:</b> <b>{lag_sec:.0f}с</b> ({lag_src})\n" if lag_sec is not None else ""
                    buy_msg = (
                        f"⚡ <b>Босс, ордер исполнен! Вошли в рынок на опережение толпы:</b>\n\n"
                        f"• <b>Локация:</b> {cand['city_name']}\n"
                        f"• <b>Выбранный исход:</b> <code>{cand['outcomes']}</code>\n"
                        f"• <b>Цена входа:</b> <b>{cand['price_cents']:.0f}¢</b>\n"
                        f"{lag_line}"
                        f"• <b>Баланс кошелька:</b> <b>${effective_balance:.2f} USDC</b> (свободно: <b>${free_cash:.2f} USDC</b>)\n"
                        f"• <b>Сайз позиции:</b> <b>${recorded_cost:.2f} USDC</b> (доля: <b>{risk_pct}%</b> от баланса | ~{recorded_shares:.2f} шт.)\n"
                        f"• <b>Рейтинг надежности:</b> {cand['conf_label']} (<b>{cand['conf_score']:.0f}/100</b>)\n"
                        f"• <b>AI-валидация:</b> 🟢 <b>ОДОБРЕНО НЕЙРОСЕТЬЮ</b> (<i>{ai_reason}</i>)\n\n"
                        f"<b>Факторы выбора:</b>\n{reasons_str}\n\n"
                        f"🛡️ <i>Сделка на радарной защите: если маркетмейкер дернется — встретит наш стоп или тейк.</i>"
                    )
                    try:
                        await bot.send_message(uid, buy_msg, parse_mode="HTML")
                    except Exception as err:
                        logger.error(f"Не удалось отправить уведомление о покупке: {err}")
                else:
                    err_text = str(order_id)
                    await asyncio.to_thread(
                        record_daily_action,
                        uid, "ERROR", cand["icao"], cand["outcomes"], cand["price_cents"],
                        {"error": f"Сбой покупки CLOB: {err_text}"}
                    )
                    fail_msg = (
                        f"⚠️ <b>ВНИМАНИЕ: СБОЙ АВТОПОКУПКИ НА БИРЖЕ!</b>\n\n"
                        f"• <b>Локация:</b> {cand['city_name']} (<code>{cand['outcomes']}</code>)\n"
                        f"• <b>Причина отказа:</b> <code>{err_text}</code>\n"
                        f"• <b>Баланс кошелька:</b> ${free_cash:.2f} USDC\n\n"
                        f"💡 <i>Перевожу этот исход в режим «Бумажная сделка», чтобы не терять тест! Скопируй это сообщение разработчику для исправления.</i>"
                    )
                    try:
                        await bot.send_message(uid, fail_msg, parse_mode="HTML")
                    except Exception:
                        pass
                    await _open_paper_trade(
                        cand,
                        f"Отказ биржи: {err_text}",
                        is_ai_approved_flag=is_ai_approved,
                        ai_reason_str=ai_reason,
                        send_notify=False,
                    )
            # 2. Бумажная сделка (считается строго от бумажного банка)
            else:
                if mode == "PAPER":
                    reason_note = f"Режим бота: 🧪 ТЕСТ (риск от бумажного банка)"
                elif not has_pk:
                    reason_note = "Приватный ключ не подключен (демо-тест)"
                elif free_cash < trade_cost:
                    reason_note = f"Реального баланса (${free_cash:.2f}) не хватает для ордера ${trade_cost:.2f}"
                elif cand["conf_score"] < min_conf_thresh:
                    reason_note = f"Уверенность ({cand['conf_score']:.0f}/100) ниже порога боевого входа ({min_conf_thresh:.0f})"
                else:
                    reason_note = "Вторичный сигнал (реальный капитал распределен в топ-1)"

                await _open_paper_trade(
                    cand,
                    reason_note,
                    is_ai_approved_flag=is_ai_approved,
                    ai_reason_str=ai_reason,
                    send_notify=True,
                    show_ai_line=(idx == 0 and cand["conf_score"] >= 75.0),
                )
                if mode == "PAPER":
                    open_allocated = paper_open_allocated
                    free_cash = paper_free_cash

        try:
            from state_sync import sync_state_to_telegram
            await sync_state_to_telegram(bot)
        except Exception:
            pass


async def sync_all_subscribers_polymarket_positions() -> None:
    """Синхронизирует открытые сделки с Polymarket для всех пользователей с кошельками."""
    try:
        from handlers import sync_user_polymarket_positions
        subscribers = await asyncio.to_thread(get_all_subscribers)
        admin_id = getattr(config, "ADMIN_CHAT_ID", None)
        all_uids = set(subscribers)
        if admin_id:
            try:
                all_uids.add(int(admin_id))
            except (ValueError, TypeError):
                pass
        for uid in all_uids:
            wallet = await asyncio.to_thread(get_user_wallet, uid)
            if wallet and (wallet.get("proxy_address") or wallet.get("wallet_address")):
                try:
                    await sync_user_polymarket_positions(uid)
                except Exception as e:
                    logger.debug(f"Ошибка синхронизации Polymarket для {uid}: {e}")
    except Exception as err:
        logger.warning(f"Ошибка в sync_all_subscribers_polymarket_positions: {err}")


async def run_position_monitor(bot: Bot) -> None:
    """
    Высокочастотный фоновый мониторинг открытых позиций (интервал: 15 сек при открытых сделках).
    Обеспечивает мгновенную реакцию автопродажи (Take-Profit, Trailing, Time-Stop, Weather Shock)
    без ожидания 30-минутного планового дайджеста.
    """
    logger.info("🛡️ Фоновый монитор открытых сделок и автопродажи запущен (интервал: 15 сек).")
    last_wallet_sync_ts = 0.0
    while True:
        try:
            current_ts = time.time()
            # 1. Фоновая автосинхронизация с Polymarket (раз в минуту подхватывает новые сделки)
            if current_ts - last_wallet_sync_ts >= 60.0:
                await sync_all_subscribers_polymarket_positions()
                last_wallet_sync_ts = current_ts

            # 2. Получаем все открытые позиции
            active_positions = await asyncio.to_thread(get_all_active_positions)
            if active_positions:
                for pos in active_positions:
                    icao = (pos.get("icao") or "").strip().upper()
                    if not icao:
                        continue

                    # Проверяем локальное время станции для корректного срока жизни сделки
                    airport = resolve_airport(icao)
                    tz_name = airport.get("timezone", "UTC") if airport else "UTC"
                    try:
                        local_tz = zoneinfo.ZoneInfo(tz_name)
                    except Exception:
                        local_tz = zoneinfo.ZoneInfo("UTC")
                    local_dt = datetime.now(local_tz)
                    local_date_str = local_dt.strftime("%Y-%m-%d")

                    target_date = str(pos.get("target_date") or "").strip()
                    # Закрываем сделку как архивную ТОЛЬКО если дата станции строго опережает target_date
                    # (например, в Мадриде уже наступил следующий календарный день) — с честной проверкой итога!
                    if target_date and target_date < local_date_str:
                        exit_p = 0.0
                        exit_reason = "Рынок завершен (экспирация)"
                        try:
                            poly_ev = await find_city_weather_event(icao, target_date)
                            if poly_ev and poly_ev.get("markets"):
                                ob_exp = parse_markets_orderbook(poly_ev.get("markets", []))
                                resolved_p = get_current_outcome_price(
                                    ob_exp,
                                    str(pos.get("outcomes") or ""),
                                    token_id=str(pos.get("token_id") or "") or None,
                                )
                                if resolved_p is not None:
                                    if resolved_p >= 90.0:
                                        exit_p = 100.0
                                        exit_reason = "Рынок завершен: исход выиграл (экспирация 100¢)"
                                    elif resolved_p <= 10.0:
                                        exit_p = 0.0
                                        exit_reason = "Рынок завершен: исход проиграл (экспирация 0¢)"
                                    else:
                                        # Если только что наступила полночь (до 02:00) и рынок еще не рассчитался — даем дорассчитаться
                                        if local_dt.hour < 2:
                                            continue
                                        exit_p = round(float(resolved_p), 1)
                                        exit_reason = f"Рынок завершен: расчет по последней цене ({exit_p:.1f}¢)"
                            elif float(pos.get("peak_price") or 0.0) >= 85.0:
                                exit_p = 100.0
                                exit_reason = "Рынок завершен: исход подтвержден пиком >=85¢ (экспирация)"
                        except Exception as err_exp:
                            logger.warning(f"Не удалось проверить итог экспирации {icao} ({target_date}): {err_exp}")
                            if float(pos.get("peak_price") or 0.0) >= 85.0:
                                exit_p = 100.0
                                exit_reason = "Рынок завершен: исход подтвержден пиком >=85¢ (экспирация)"

                        await asyncio.to_thread(
                            close_position_with_exit,
                            pos["id"],
                            exit_p,
                            exit_reason,
                        )
                        try:
                            from state_sync import sync_state_to_telegram
                            await sync_state_to_telegram(bot)
                        except Exception:
                            pass
                        continue

                    try:
                        cm = await collect_city_metrics(icao)
                        if cm:
                            # Если дата позиции отличается от локальной даты сегодня, подтягиваем рынок нужной даты
                            if target_date and target_date != cm.get("local_dt", local_dt).strftime("%Y-%m-%d"):
                                poly_event = await find_city_weather_event(icao, target_date)
                                if poly_event:
                                    cm = dict(cm)
                                    cm["orderbook"] = parse_markets_orderbook(poly_event.get("markets", []))
                            await check_and_execute_auto_sell(bot, cm, pos)
                    except Exception as err:
                        logger.warning(f"Ошибка проверки позиции {pos.get('id')} ({icao}): {err}")
                    await asyncio.sleep(0.3)

                # При наличии активных сделок проверяем каждые 15 секунд (сверхбыстрая реакция на откат)
                await asyncio.sleep(15)
            else:
                # Если сделок нет — спокойный дежурный режим (30 секунд)
                await asyncio.sleep(30)

        except asyncio.CancelledError:
            logger.info("🛑 Фоновый монитор открытых сделок остановлен.")
            break
        except Exception as e:
            logger.error(f"Сбой в цикле монитора сделок: {e}", exc_info=True)
            await asyncio.sleep(15)


async def generate_midday_standby_briefing(
    cities_metrics: Optional[List[Dict[str, Any]]] = None,
) -> str:
    """
    Формирует понятный синоптический отчет ожидания на 19:00 ХБР (почему бот пока вне рынка):
    - По каждому рынку: местное время, температура, цель, цена, рейтинг надежности,
      почему бот осторожничает, за чем следит прямо сейчас.
    - Итог: где вероятнее всего зайдет бот при подтверждении условий, либо вердикт о защите капитала.
    """
    if not cities_metrics:
        cities_metrics = []
        for icao in TARGET_CITIES.keys():
            try:
                cm = await collect_city_metrics(icao)
                cities_metrics.append(cm)
            except Exception as e_c:
                logger.debug(f"Не удалось собрать метрики для {icao} в брифинге: {e_c}")
            await asyncio.sleep(0.05)

    city_records: List[Dict[str, Any]] = []

    for cm in cities_metrics:
        if not cm or not isinstance(cm, dict):
            continue
        icao = cm.get("icao", "").strip().upper()
        if not icao:
            continue
        city_name = cm.get("city_name") or TARGET_CITIES.get(icao, f"Локация {icao}")
        temp_c = cm.get("temp_c")
        local_dt = cm.get("local_dt")
        time_str = local_dt.strftime("%H:%M") if local_dt else "утро"
        raw_metar = cm.get("raw_metar", "")
        rate_val = cm.get("rate_val", 0.0)
        models = cm.get("models_max", {})
        avg_peak = cm.get("avg_peak", 20.0)
        orderbook = cm.get("orderbook", [])

        heating_cutoff, _ = get_seasonal_heating_cutoff(local_dt.month, icao=icao) if local_dt else (14.5, "")
        target_val, priority_name = _get_priority_target(
            icao, models, avg_peak, raw_metar,
            local_dt=local_dt, current_temp=temp_c, rate_val=rate_val, heating_cutoff=heating_cutoff
        )
        target_strike = get_strike_for_temp(target_val)
        strike_str = f"{target_strike}°C"

        matched_item = next(
            (item for item in orderbook if item.get("temp") is not None and (item["temp"] == target_strike or abs(item["temp"] - target_strike) <= 0.6)),
            None
        )
        price_cents = float(matched_item.get("price_cents", 0.0)) if matched_item else 0.0
        price_str = f"{price_cents:.0f} центов" if price_cents > 0 else "нет в стакане"

        local_hour = (local_dt.hour + (local_dt.minute / 60.0)) if local_dt else 12.0
        conf_score, conf_label, conf_reasons = calculate_candidate_confidence(
            icao, models, raw_metar, target_strike, price_cents, rate_val, local_hour
        )

        has_rain = is_blocking_rain_and_clouds(raw_metar) or any(
            w in raw_metar for w in ["-RA", " RA", "+RA", "-DZ", " DZ", "+DZ", "SHRA", "TSRA"]
        )
        has_stratus = has_real_low_cloud(raw_metar)

        valid_model_vals = [float(v) for v in models.values() if isinstance(v, (int, float))]
        model_spread = (max(valid_model_vals) - min(valid_model_vals)) if len(valid_model_vals) >= 2 else 0.0

        is_clear = any(c in raw_metar for c in ["CAVOK", "CLR", "SKC"])
        max_allowed_gap = 9.5 if (is_clear or icao == "LEMD") else 5.0
        temp_gap = (target_strike - temp_c) if temp_c is not None else 0.0

        if has_rain:
            obstacle = "В утренней сводке зафиксированы осадки (дождь/морось). Испарение влаги с поверхности охлаждает приземный воздух и блокирует прогрев."
            watching = "Прекратятся ли осадки к полудню и начнет ли подсыхать полоса для старта прогрева."
            watching_short = "прекратятся осадки"
        elif has_stratus:
            obstacle = "Низкая плотная облачность (Stratus, потолок ниже 2500 ft). Облака экранируют прямое солнце и срезают дневной максимум."
            watching = "Рассеется ли нижний ярус облаков к полудню."
            watching_short = "рассеется облачность"
        elif model_spread >= 2.0:
            min_m = min(valid_model_vals)
            max_m = max(valid_model_vals)
            obstacle = f"Погодные модели устроили жесткий спор: разброс прогнозов целых {model_spread:.1f}°C (от {min_m:.1f}°C до {max_m:.1f}°C). Входить в сделку при таком рассинхроне — чистая рулетка."
            watching = "К какому модельному сценарию склонится реальный тренд температуры к 12:00-13:00 местного времени."
            watching_short = "разрешится спор моделей"
        elif 0 < price_cents < 20.0:
            obstacle = f"Нужный исход на бирже стоит всего {price_cents:.0f}¢ (дешевле минимального порога 20¢). Сама биржа пока почти не верит в этот прогрев, ликвидность слабая."
            watching = "Появится ли реальный покупательский спрос в стакане по мере потепления."
            watching_short = "подтянется спрос в стакане"
        elif price_cents > 55.0:
            obstacle = f"Контракт уже перегрет ({price_cents:.0f}¢, выше потолка 55¢). Потенциал прибыли мал, а риск отката при паузе прогрева слишком велик."
            watching = "Возможный откат цены в стакане для безопасного входа или возможность взять соседний страйк."
            watching_short = "скорректируется цена"
        elif temp_c is not None and temp_gap > max_allowed_gap:
            obstacle = f"Утром еще прохладно (дистанция до цели целых {temp_gap:.1f}°C при допустимом лимите {max_allowed_gap:.1f}°C). Бот выжидает, чтобы не ловить нож."
            watching = "Набор устойчивого темпа прогрева в часы максимальной инсоляции (11:30–13:30 LT)."
            watching_short = "ускорится дневной прогрев"
        elif rate_val < 0.3 and temp_gap > 2.0:
            obstacle = f"Утренний темп прогрева пока слабый ({rate_val:+.1f}°C/ч). Воздух греется медленнее расчетного графика."
            watching = "Пойдет ли ускорение прироста температуры в следующих метеосводках."
            watching_short = "ускорится темп прогрева"
        elif conf_score < 70.0:
            obstacle = f"Рейтинг надежности {conf_score:.0f} из 100 — немного не дотягивает до нашего строгого порога 70."
            watching = "Ближайшие замеры, чтобы убедиться, что утренний темп солнца реально пошел вверх, а не застрял."
            watching_short = "подтвердится стабильность прогрева"
        elif temp_c is not None and temp_c >= target_strike:
            obstacle = f"Целевая планка {target_strike}°C уже взята ({temp_c:.1f}°C), время раннего входа завершено."
            watching = "Фиксацию дневного максимума."
            watching_short = "зафиксируется максимум"
        else:
            obstacle = "Бот перепроверяет синоптическую устойчивость перед открытием сделки."
            watching = "Подтверждение условий."
            watching_short = "подтвердятся условия"

        city_records.append({
            "icao": icao,
            "city_name": city_name,
            "time_str": time_str,
            "temp_c": temp_c,
            "target_strike": target_strike,
            "price_cents": price_cents,
            "price_str": price_str,
            "conf_score": conf_score,
            "obstacle": obstacle,
            "watching": watching,
            "watching_short": watching_short,
            "has_rain": has_rain,
            "has_stratus": has_stratus,
        })

    if not city_records:
        return "🧭 <b>СТАТУС ПО ТОРГАМ НА 19:00 ХБР</b>\n\n<i>Нет доступных данных по метеостанциям.</i>"

    lines = [
        "🧭 <b>СТАТУС ПО ТОРГАМ НА 19:00 ХБР | ПОЧЕМУ БОТ ПОКА ВНЕ РЫНКА</b>\n",
        "<i>К 19:00 по Хабаровску бот защищает депозит и пока не открыл сделок, так как ни один рынок не удовлетворил строгому порогу надежности (70/100). Разбор ситуации по рынкам:</i>\n",
    ]

    for rec in city_records:
        temp_display = f"{rec['temp_c']:.1f}°C" if rec['temp_c'] is not None else "Н/Д"
        lines.append(
            f"<b>{rec['city_name']}</b> (сейчас {rec['time_str']}, {temp_display}):\n"
            f"• <b>Цель:</b> {rec['target_strike']}°C | <b>Цена в стакане:</b> {rec['price_str']}\n"
            f"• <b>Рейтинг надежности:</b> {rec['conf_score']:.0f} из 100\n"
            f"• <b>Почему бот осторожничает:</b> {rec['obstacle']}\n"
            f"• <b>За чем следит:</b> {rec['watching']}\n"
        )

    lines.append("━━━━━━━━━━━━━━━━━━━━")

    clean_cands = [r for r in city_records if not r["has_rain"] and not r["has_stratus"]]
    eval_cands = clean_cands if clean_cands else city_records
    best_cand = max(eval_cands, key=lambda x: x["conf_score"])

    if best_cand["conf_score"] >= 45 and not best_cand["has_rain"]:
        lines.append(
            f"🎯 <b>Наиболее вероятная точка входа:</b>\n"
            f"<b>{best_cand['city_name']}</b> — наивысшая надежность среди рынков: <b>{best_cand['conf_score']:.0f}/100</b> "
            f"(цель: <code>{best_cand['target_strike']}°C</code> по <code>{best_cand['price_cents']:.0f}¢</code>).\n"
            f"<i>Если в ближайшие 1-2 часа {best_cand['watching_short']}, бот рассмотрит открытие позиции.</i>"
        )
    else:
        lines.append(
            "🎯 <b>Наиболее вероятная точка входа:</b>\n"
            "<i>На данный момент условия на всех рынках остаются высокорискованными (спор моделей, облачность или осадки). "
            "Бот сохраняет депозит и ждет идеального сетапа.</i>"
        )

    deterministic_text = "\n".join(lines)

    try:
        from gemini_analyzer import ask_gemini_model, is_gemini_configured
        if is_gemini_configured():
            prompt = (
                "Ты — Weather Alpha Bot: робот погодных рынков. На часах 19:00 по Хабаровску. "
                "За утреннюю сессию ты не открыл сделок, защищая депозит трейдера от рисков.\n"
                "Сформируй для трейдера в Telegram разбор ситуации ПРОСТЫМ ЧЕЛОВЕЧЕСКИМ ЯЗЫКОМ БЕЗ КОДА И ЖАРГОНА.\n"
                "Структура:\n"
                "🧭 <b>СТАТУС ПО ТОРГАМ НА 19:00 ХБР | ПОЧЕМУ БОТ ПОКА ВНЕ РЫНКА</b>\n"
                "Краткое введение (1 предложение: бот сохраняет депозит, ждет надежности).\n"
                "По каждому городу:\n"
                "Флаг Город (местное время, температура):\n"
                "• Цель X°C | Цена: Y центов | Рейтинг: Z из 100\n"
                "• Почему осторожничает: (объясни человеческим языком причину)\n"
                "• За чем следит: (что выжидает прямо сейчас)\n\n"
                "В конце блок:\n"
                "🎯 <b>Наиболее вероятная точка входа:</b> (город-фаворит, условия входа или защита депозита).\n\n"
                f"ФАКТИЧЕСКИЕ ДАННЫЕ:\n{deterministic_text}"
            )
            ai_resp = await asyncio.wait_for(ask_gemini_model(prompt, scenario="БРИФИНГ_ОЖИДАНИЯ"), timeout=5.0)
            if ai_resp and len(ai_resp.strip()) > 150:
                return sanitize_telegram_html(ai_resp.strip())
    except Exception as ai_err:
        logger.debug(f"Gemini briefing fallback: {ai_err}")

    return sanitize_telegram_html(deterministic_text)


async def send_consolidated_digest(
    bot: Bot,
    cities_metrics: List[Dict[str, Any]],
    is_morning_base: bool,
    now_khv: datetime,
) -> bool:
    """Собирает все города в единый пост с персональным блоком открытых позиций для каждого трейдера. Возвращает True, если отправлено хотя бы одному получателю."""
    today_khv_str = now_khv.strftime("%d.%m.%Y")
    time_khv_str = now_khv.strftime("%H:%M")

    # Записываем действие планового сканирования в дневной аудиторский лог
    try:
        await asyncio.to_thread(
            record_daily_action,
            0,
            "SCAN",
            "ALL",
            "",
            0.0,
            {
                "cities": ", ".join(TARGET_CITIES.keys()),
                "note": f"Плановый METAR-цикл ({time_khv_str} ХБР)",
            },
        )
    except Exception as e_scan_log:
        logger.debug(f"Не удалось зафиксировать SCAN в daily_actions_log: {e_scan_log}")

    # Экспресс-синхронизация открытых позиций с лимитом 3 сек
    try:
        await asyncio.wait_for(sync_all_subscribers_polymarket_positions(), timeout=3.0)
    except Exception as e_sync:
        logger.debug(f"Синхронизация Polymarket будет продолжена в фоне: {e_sync}")
        asyncio.create_task(sync_all_subscribers_polymarket_positions())

    # Фоновый запуск автопокупки (не блокирует моментальную доставку дайджеста подписчикам)
    asyncio.create_task(check_and_execute_auto_buy(bot, cities_metrics, include_standby=True))

    if is_morning_base:
        header = (
            f"🌅 <b>НОВЫЙ ТОРГОВЫЙ ДЕНЬ | БАЗОВЫЙ ПРОГНОЗ ({today_khv_str})</b>\n"
            f"<i>Региональный синоптический срез моделей (Время ХБР: {time_khv_str})</i>\n"
            f"━━━━━━━━━━━━━━━━━━━━"
        )
        body_blocks = []
        for cm in cities_metrics:
            if not cm:
                continue
            try:
                body_blocks.append(build_morning_city_block(cm))
            except Exception as e_b:
                logger.warning(f"Ошибка формирования утреннего блока {cm.get('icao')}: {e_b}")
        default_msg = f"{header}\n\n" + "\n──────────────\n".join(body_blocks)
    else:
        header = (
            f"🔄 <b>ОБНОВЛЕНИЕ НА {time_khv_str} ХБР | ДИНАМИКА</b>\n"
            f"<i>Контроль темпа прогрева и статус открытых позиций</i>\n"
            f"━━━━━━━━━━━━━━━━━━━━"
        )
        default_blocks = []
        for cm in cities_metrics:
            if not cm:
                continue
            try:
                default_blocks.append(build_dynamic_city_block(cm, None))
            except Exception as e_b:
                logger.warning(f"Ошибка формирования динамического блока {cm.get('icao')}: {e_b}")
        default_msg = f"{header}\n\n" + "\n──────────────\n".join(default_blocks)

    # Получаем всех подписчиков и открытые позиции
    subscribers = await asyncio.to_thread(get_all_subscribers)
    active_positions = await asyncio.to_thread(get_all_active_positions)
    admin_id = getattr(config, "ADMIN_CHAT_ID", None)

    recipients = {uid for uid in subscribers if isinstance(uid, int) and uid > 100000}
    if admin_id:
        try:
            adm_int = int(admin_id)
            if adm_int > 100000:
                recipients.add(adm_int)
        except (ValueError, TypeError):
            pass
    for p in active_positions:
        p_uid = p.get("user_id")
        if isinstance(p_uid, int) and p_uid > 100000:
            recipients.add(p_uid)

    briefing_text_1900: Optional[str] = None
    if now_khv.hour == 19 and now_khv.minute in (2, 3):
        try:
            briefing_text_1900 = await generate_midday_standby_briefing(cities_metrics)
        except Exception as e_br:
            logger.error(f"Не удалось подготовить брифинг ожидания на 19:00 ХБР: {e_br}")

    sent_count = 0
    for uid in recipients:
        try:
            user_pos_list = [p for p in active_positions if p.get("user_id") == uid]
            if not user_pos_list:
                msg_to_send = briefing_text_1900 if briefing_text_1900 else default_msg
                ok = await _safe_send_digest(bot, uid, msg_to_send, express_scan_keyboard)
                if ok:
                    sent_count += 1
            else:
                wallet = await asyncio.to_thread(get_user_wallet, uid)
                has_pk = bool(wallet and wallet.get("private_key"))
                auto_icon = "🟢 АКТИВНА" if has_pk else "⚠️ РУЧНОЙ ВЫХОД"

                pos_summary_lines = ["💼 <b>ВАШИ ОТКРЫТЫЕ ПОЗИЦИИ НА КОНТРОЛЕ:</b>"]
                for pos in user_pos_list:
                    p_icao = pos["icao"].strip().upper()
                    p_city = ALL_RADAR_CITIES_MAP.get(p_icao) or TARGET_CITIES.get(p_icao, f"Локация {p_icao}")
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

                # Формируем блоки городов с учетом сделок
                user_blocks = []
                for cm in cities_metrics:
                    pos = next((p for p in user_pos_list if p["icao"].strip().upper() == cm["icao"].strip().upper()), None)
                    if pos:
                        try:
                            await check_and_execute_auto_sell(bot, cm, pos)
                        except Exception as e_sell:
                            logger.error(f"Ошибка проверки автопродажи {cm.get('icao')}: {e_sell}")
                    try:
                        if is_morning_base:
                            user_blocks.append(build_morning_city_block(cm, pos))
                        else:
                            user_blocks.append(build_dynamic_city_block(cm, pos))
                    except Exception as e_ub:
                        logger.warning(f"Ошибка формирования пользовательского блока {cm.get('icao')}: {e_ub}")

                # Если у пользователя есть позиции в городах вне TARGET_CITIES (например, LFPG, KJFK, RKSI):
                processed_icaos = {cm["icao"].strip().upper() for cm in cities_metrics}
                for pos in user_pos_list:
                    p_icao = pos["icao"].strip().upper()
                    if p_icao not in processed_icaos:
                        processed_icaos.add(p_icao)
                        try:
                            extra_cm = await asyncio.wait_for(collect_city_metrics(p_icao), timeout=25.0)
                        except Exception as extra_err:
                            logger.warning(f"Не удалось получить extra_cm для {p_icao}: {extra_err}")
                            extra_cm = None
                        if extra_cm:
                            await check_and_execute_auto_sell(bot, extra_cm, pos)
                            if is_morning_base:
                                user_blocks.append(build_morning_city_block(extra_cm, pos))
                            else:
                                user_blocks.append(build_dynamic_city_block(extra_cm, pos))

                custom_msg = f"{header}\n\n{pos_summary_block}" + "\n──────────────\n".join(user_blocks)
                ok = await _safe_send_digest(bot, uid, custom_msg, express_scan_keyboard)
                if ok:
                    sent_count += 1
        except Exception as u_err:
            logger.error(f"❌ Ошибка отправки дайджеста пользователю {uid}: {u_err}", exc_info=True)

    return sent_count > 0


_SNIPER_LAST_OBS: Dict[str, str] = {}
_SNIPER_STATE: Dict[str, Any] = {
    "enabled": True,
    "last_tick_utc": "",
    "catches_count": 0,
    "last_catch": None,
}


def is_sniper_hot_minute(minute: int) -> bool:
    """
    Возвращает True в горячие минуты выхода METAR по Европе, Азии и США:
    - :50..:59 (США :51-:55, Лондон :50)
    - :00..:08 (Европа/Азия :00 + задержка доставки)
    - :19..:27 (Лондон :20 + задержка)
    - :29..:38 (Европа/Азия :30 + задержка)
    """
    return (
        50 <= minute <= 59
        or 0 <= minute <= 8
        or 19 <= minute <= 27
        or 29 <= minute <= 38
    )


async def run_metar_sniper(bot: Bot) -> None:
    """
    Высокочастотный снайпер свежих METAR-сводок.
    Не дублирует 30-минутный дайджест в Telegram, а мгновенно запускает
    оценку и покупку по городу в первые 15-20 секунд после выхода новой сводки.
    """
    logger.info("🎯 METAR-снайпер запущен (20с в горячие окна, 60с в фоне + первичный NOAA TGFTP).")
    all_icaos = list(dict.fromkeys(list(TARGET_CITIES.keys()) + list(STANDBY_AUTO_BUY_CITIES.keys())))
    warmed_up = False

    while True:
        try:
            now_utc = datetime.now(zoneinfo.ZoneInfo("UTC"))
            hot = is_sniper_hot_minute(now_utc.minute)
            batch = await asyncio.wait_for(
                asyncio.to_thread(get_metar_batch, all_icaos, hot),
                timeout=15.0,
            )
            _SNIPER_STATE["last_tick_utc"] = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")

            if not warmed_up:
                for icao, m_data in batch.items():
                    obs_utc = m_data.get("observation_time_utc")
                    if obs_utc:
                        _SNIPER_LAST_OBS[icao] = str(obs_utc)
                warmed_up = True
                logger.info(f"🎯 METAR-снайпер прогрет: отслеживается {len(_SNIPER_LAST_OBS)}/{len(all_icaos)} станций.")
            else:
                fresh_cities: List[Tuple[str, Dict[str, Any]]] = []
                for icao, m_data in batch.items():
                    obs_utc = str(m_data.get("observation_time_utc") or "")
                    if not obs_utc:
                        continue
                    prev_obs = _SNIPER_LAST_OBS.get(icao, "")
                    if prev_obs and obs_utc > prev_obs:
                        _SNIPER_LAST_OBS[icao] = obs_utc
                        fresh_cities.append((icao, m_data))
                    elif not prev_obs:
                        _SNIPER_LAST_OBS[icao] = obs_utc

                if fresh_cities:
                    # Прогреваем каталог событий Polymarket один раз перед проверкой свежих городов
                    try:
                        from polymarket_service import get_all_active_weather_events
                        await asyncio.wait_for(get_all_active_weather_events(), timeout=5.0)
                    except Exception:
                        pass

                    for icao, m_data in fresh_cities:
                        obs_utc = m_data.get("observation_time_utc", "")
                        lag_sec = m_data.get("metar_lag_sec")
                        src = str(m_data.get("source") or "awc").upper()
                        _SNIPER_STATE["catches_count"] = int(_SNIPER_STATE.get("catches_count", 0)) + 1
                        _SNIPER_STATE["last_catch"] = {
                            "icao": icao,
                            "obs_utc": obs_utc,
                            "lag_sec": lag_sec,
                            "source": src,
                            "caught_utc": datetime.now(zoneinfo.ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        }
                        logger.info(
                            f"🎯 [SNIPER] Поймана свежая сводка {icao}: {obs_utc} "
                            f"(лаг: {lag_sec}с, источник: {src}, T={m_data.get('temp_c')}°C)"
                        )
                        try:
                            cm = await asyncio.wait_for(
                                collect_city_metrics(icao, force_metar=True, prefetched_metar=m_data),
                                timeout=20.0,
                            )
                            if cm and cm.get("orderbook"):
                                await check_and_execute_auto_buy(bot, [cm], include_standby=False)
                        except Exception as sn_err:
                            logger.warning(f"⚠️ [SNIPER] Ошибка обработки {icao}: {sn_err}")

            sleep_sec = 20 if hot else 60
            await asyncio.sleep(sleep_sec)
        except asyncio.CancelledError:
            logger.info("🛑 METAR-снайпер остановлен.")
            break
        except Exception as e_sn:
            logger.debug(f"METAR-снайпер ошибка тика: {e_sn}")
            await asyncio.sleep(20)


async def run_auto_scanner(bot: Bot) -> None:
    """
    Основной цикл автоматического сканера.
    Синхронизирован со сводками METAR строго 2 раза в час: ровно в :07 и :37 минут.
    Работает круглосуточно 24/7 (с учетом местного светового дня каждой станции).
    В 23:37 формирует и рассылает дневной аудиторский отчет.
    """
    global _LAST_MORNING_DIGEST_DATE, _LAST_SENT_SLOT, _LAST_AUDIT_REPORT_DATE, _LAST_1900_BRIEFING_DATE, _LAST_EUROPEAN_REPORT_DATE, _LAST_AMERICAN_REPORT_DATE
    logger.info("🚀 Консолидированный автосканер запущен (Круглосуточный режим 24/7, METAR: :07 и :37).")

    # Инициализация последнего отправленного слота и дат отчетов из постоянного хранилища SQLite
    if not _LAST_SENT_SLOT:
        try:
            saved_slot = get_bot_state("last_sent_digest_slot")
            if saved_slot:
                _LAST_SENT_SLOT = saved_slot
                logger.info(f"💾 Восстановлен последний отправленный слот дайджеста: {_LAST_SENT_SLOT}")
        except Exception:
            pass
    if not _LAST_EUROPEAN_REPORT_DATE:
        try:
            _LAST_EUROPEAN_REPORT_DATE = get_bot_state("last_eu_report_date")
            if _LAST_EUROPEAN_REPORT_DATE:
                logger.info(f"💾 Восстановлена дата европейского отчета: {_LAST_EUROPEAN_REPORT_DATE}")
        except Exception:
            pass
    if not _LAST_AMERICAN_REPORT_DATE:
        try:
            _LAST_AMERICAN_REPORT_DATE = get_bot_state("last_us_report_date")
            if _LAST_AMERICAN_REPORT_DATE:
                logger.info(f"💾 Восстановлена дата американского отчета: {_LAST_AMERICAN_REPORT_DATE}")
        except Exception:
            pass

    # Запускаем непрерывный высокочастотный мониторинг позиций (каждые 15 сек при наличии сделок)
    monitor_task = asyncio.create_task(run_position_monitor(bot))
    # Запускаем METAR-снайпер для мгновенной реакции на выход свежих сводок
    sniper_task = asyncio.create_task(run_metar_sniper(bot))

    slot_retry_count = 0
    try:
        while True:
            try:
                now_khv = datetime.now(KHV_TZ)

                # 1. Определяем текущий непрерывный 30-минутный слот (:07 или :37)
                current_checkpoint_slot = get_current_digest_slot(now_khv)

                # 2. Если слот активен И дайджест для этого слота еще не отправлялся — отправляем!
                if current_checkpoint_slot and current_checkpoint_slot != _LAST_SENT_SLOT:
                    today_khv_str = now_khv.strftime("%Y-%m-%d")

                    # Утренний базовый пост отправляется на первом слоте 10:00 ХБР (10:07)
                    is_morning_base = False
                    if now_khv.hour == 10 and current_checkpoint_slot.endswith(":07") and _LAST_MORNING_DIGEST_DATE != today_khv_str:
                        is_morning_base = True
                        _LAST_MORNING_DIGEST_DATE = today_khv_str
                        logger.info("🌅 Формирование утреннего базового прогноза (10:07 ХБР)...")
                    else:
                        logger.info(f"🔄 Сбор планового METAR-обновления ({current_checkpoint_slot} ХБР)...")

                    # Предварительный прогрев общего каталога Polymarket ОДНИМ запросом для всех городов
                    try:
                        from polymarket_service import get_all_active_weather_events
                        await asyncio.wait_for(get_all_active_weather_events(), timeout=6.0)
                    except Exception as e_pw:
                        logger.debug(f"Предварительный прогрев каталога Polymarket: {e_pw}")

                    # Параллельный сбор метрик городов с ограничением конкурентности и отказоустойчивой защитой
                    city_sem = asyncio.Semaphore(3)

                    async def fetch_city_safe(c_icao: str) -> Optional[Dict[str, Any]]:
                        try:
                            async with city_sem:
                                return await asyncio.wait_for(collect_city_metrics(c_icao), timeout=35.0)
                        except asyncio.TimeoutError:
                            logger.warning(f"⏱️ Таймаут (35 сек) при сборе метрик для {c_icao}, формируем резервную сводку...")
                            cached_f = _FORECAST_CACHE.get(c_icao, {}).get("data", {})
                            cached_n = _NOAA_CACHE.get(c_icao, {}).get("data", {})
                            metar = cached_n.get("metar", {})
                            temp_c = metar.get("temp_c")
                            airport = resolve_airport(c_icao) or {}
                            tz_n = airport.get("timezone", "UTC")
                            try:
                                l_tz = zoneinfo.ZoneInfo(tz_n)
                            except Exception:
                                l_tz = zoneinfo.ZoneInfo("UTC")
                            l_dt = datetime.now(l_tz)
                            city_label = ALL_RADAR_CITIES_MAP.get(c_icao) or TARGET_CITIES.get(c_icao, f"Локация {c_icao}")
                            return {
                                "icao": c_icao,
                                "city_name": city_label,
                                "local_dt": l_dt,
                                "temp_c": temp_c if temp_c is not None else 20.0,
                                "raw_metar": metar.get("raw", ""),
                                "models_max": {},
                                "rate_str": "Н/Д",
                                "rate_val": 0.0,
                                "rem_hours_str": "Н/Д",
                                "physics_note": "• Сводка сформирована из резервного кэша",
                                "peak_str": f"{temp_c:.1f}°C" if temp_c is not None else "Н/Д",
                                "avg_peak": temp_c if temp_c is not None else 20.0,
                                "orderbook": [],
                                "event": None,
                            }
                        except Exception as c_err:
                            logger.error(f"⚠️ Ошибка при сборе метрик для {c_icao}: {c_err}")
                            return None

                    fetch_results = await asyncio.gather(*(fetch_city_safe(c_icao) for c_icao in TARGET_CITIES.keys()))
                    cities_metrics = [cm for cm in fetch_results if cm]

                    for cm in cities_metrics:
                        cm_icao = cm.get("icao", "")
                        try:
                            from database import record_city_dynamics
                            cm_dt = cm.get("local_dt")
                            if cm_dt and cm.get("temp_c") is not None:
                                record_city_dynamics(
                                    target_date=today_khv_str,
                                    time_str=cm_dt.strftime("%H:%M LT"),
                                    icao=cm_icao,
                                    temp_c=cm.get("temp_c"),
                                    rate_str=cm.get("rate_str", ""),
                                    rate_val=cm.get("rate_val", 0.0),
                                    peak_str=cm.get("peak_str", ""),
                                    raw_metar=cm.get("raw_metar", ""),
                                )
                        except Exception as dyn_err:
                            logger.debug(f"Не удалось записать срез {cm_icao} в city_daily_dynamics: {dyn_err}")

                        try:
                            from gemini_analyzer import daily_tracker
                            cm_dt = cm.get("local_dt")
                            if cm_dt:
                                cm_date = cm_dt.strftime("%Y-%m-%d")
                                daily_tracker.record(
                                    0,
                                    cm_icao,
                                    cm_date,
                                    {
                                        "timestamp": time.time(),
                                        "time_str": cm_dt.strftime("%H:%M LT"),
                                        "target_date": cm_date,
                                        "temp_c": cm.get("temp_c"),
                                        "raw_metar": cm.get("raw_metar", ""),
                                        "rate_str": cm.get("rate_str", "Н/Д"),
                                        "rate_val": cm.get("rate_val", 0.0),
                                        "rem_hours_str": cm.get("rem_hours_str", "Н/Д"),
                                        "orderbook": cm.get("orderbook", []),
                                        "user_position": None,
                                    },
                                )
                        except Exception as trk_err:
                            logger.debug(f"Не удалось зафиксировать срез в daily_tracker: {trk_err}")

                    # Отправка дайджеста с расширенной защитой по таймауту (120 сек)
                    digest_sent = False
                    try:
                        digest_sent = await asyncio.wait_for(
                            send_consolidated_digest(bot, cities_metrics, is_morning_base, now_khv),
                            timeout=120.0,
                        )
                    except asyncio.TimeoutError:
                        logger.error(f"⏱️ Таймаут (120 сек) при отправке дайджеста ({current_checkpoint_slot} ХБР).")
                    except Exception as digest_err:
                        logger.error(f"⚠️ Ошибка отправки дайджеста ({current_checkpoint_slot} ХБР): {digest_err}", exc_info=True)

                    if digest_sent:
                        # Защита от повторной отправки в этом же слоте + фиксация в хранилище
                        slot_retry_count = 0
                        _LAST_SENT_SLOT = current_checkpoint_slot
                        try:
                            set_bot_state("last_sent_digest_slot", current_checkpoint_slot)
                        except Exception:
                            pass
                        logger.info(f"✅ Цикл дайджеста {current_checkpoint_slot} ХБР успешно доставлен.")
                    else:
                        slot_retry_count += 1
                        logger.warning(
                            f"⚠️ Дайджест {current_checkpoint_slot} ХБР не был доставлен (попытка {slot_retry_count}/4)."
                        )
                        if slot_retry_count >= 4:
                            logger.error(
                                f"❌ Дайджест {current_checkpoint_slot} ХБР пропущен после {slot_retry_count} неудачных попыток. "
                                "Фиксируем слот для перехода к следующему циклу."
                            )
                            _LAST_SENT_SLOT = current_checkpoint_slot
                            try:
                                set_bot_state("last_sent_digest_slot", current_checkpoint_slot)
                            except Exception:
                                pass
                            slot_retry_count = 0

                    # 3. Единый суточный аудиторский отчет за 24 часа (Европа + США + Азия) в 23:37 ХБР
                    if now_khv.hour == 23 and _LAST_AUDIT_REPORT_DATE != today_khv_str:
                        _LAST_AUDIT_REPORT_DATE = today_khv_str
                        logger.info("🌙 Формирование и отправка единого суточного аудиторского отчета (23:37 ХБР)...")
                        try:
                            await asyncio.wait_for(send_daily_audit_report(bot, today_khv_str), timeout=120.0)
                            set_bot_state("last_audit_report_date", today_khv_str)
                        except asyncio.TimeoutError:
                            logger.error("⏱️ Таймаут (120 сек) при отправке единого суточного отчета (23:37 ХБР).")
                        except Exception as audit_err:
                            logger.error(f"Ошибка отправки единого суточного отчета: {audit_err}", exc_info=True)

                # 4. Расчет точного сна: если дайджест успешно доставлен — спим до следующего слота, иначе быстрый повтор через 15 сек
                if not current_checkpoint_slot or current_checkpoint_slot == _LAST_SENT_SLOT:
                    _cleanup_memory_after_cycle()
                    now_after = datetime.now(KHV_TZ)
                    sleep_secs, next_target, next_slot_str = get_next_sleep_seconds(now_after)
                    logger.info(
                        f"⏳ Следующий плановый дайджест в {next_target.strftime('%H:%M:%S')} ХБР "
                        f"(сон: {int(sleep_secs)} сек / {sleep_secs/60:.1f} мин)."
                    )
                    await asyncio.sleep(sleep_secs)
                else:
                    logger.warning(f"⚠️ Дайджест {current_checkpoint_slot} ХБР требует повторной попытки. Пауза 15 сек...")
                    await asyncio.sleep(15)

            except asyncio.CancelledError:
                logger.info("🛑 Автосканер остановлен.")
                break
            except Exception as loop_err:
                logger.error(f"⚠️ Сбой в основном цикле автосканера: {loop_err}", exc_info=True)
                if current_checkpoint_slot:
                    _LAST_SENT_SLOT = current_checkpoint_slot
                await asyncio.sleep(15)

    finally:
        for bg_task in (monitor_task, sniper_task):
            if bg_task and not bg_task.done():
                bg_task.cancel()
                try:
                    await bg_task
                except (asyncio.CancelledError, Exception):
                    pass
