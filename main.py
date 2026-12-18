"""
Точка входа Telegram-бота Weather Alpha Engine v7.1.

Архитектура:
1. Запуск легковесного HTTP Health-Check сервера на порту 10000 (эндпоинты / и /healthz)
   для предотвращения засыпания бесплатного инстанса на Render.
2. Инициализация базы данных SQLite (positions.db).
3. Интерактивный Telegram-интерфейс (aiogram 3.x) с поддержкой команд /start, /scan, /positions, /cities, /help.
4. Запуск оптимизированного легковесного фонового автосканера (auto_scanner.py).
5. Память рекордов суточного максимума (daily_max_records).
"""

import asyncio
from datetime import datetime
import logging
import os
import sys
import time
from typing import Dict

import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.types import BotCommand

import config
from auto_scanner import run_auto_scanner
from database import init_db
from handlers import router
from middlewares import ThrottlingMiddleware

from collections import deque

class MemoryLogHandler(logging.Handler):
    """Кольцевой буфер последних логов для удаленной диагностики и эндпоинта /logs."""
    def __init__(self, capacity: int = 250):
        super().__init__()
        self.buffer = deque(maxlen=capacity)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            self.buffer.append(msg)
        except Exception:
            pass

_MEM_LOG_HANDLER = MemoryLogHandler(250)
_MEM_LOG_HANDLER.setFormatter(logging.Formatter("%(asctime)s - [%(levelname)s] - %(name)s - %(message)s"))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - [%(levelname)s] - %(name)s - %(message)s",
    handlers=[logging.StreamHandler(sys.stdout), _MEM_LOG_HANDLER],
)
logger = logging.getLogger("WeatherBotMain")

# Глобальная ссылка на инстанс бота для HTTP-эндпоинтов
_GLOBAL_BOT: Optional[Bot] = None

# Память суточных рекордов температурного максимума: ключ 'ICAO_YYYY-MM-DD' -> max_temp_float
daily_max_records: Dict[str, float] = {}
_START_TIME = 0.0
_SUPERVISOR_RESTARTS = 0


async def setup_bot_commands(bot: Bot) -> None:
    """Регистрирует полное синхронизированное меню команд Telegram."""
    commands = [
        BotCommand(command="start", description="🚀 Главное меню и кнопки управления"),
        BotCommand(command="digest", description="🔄 Свежий сводный дайджест по городам"),
        BotCommand(command="standby", description="🧭 Почему вне рынка? Разбор ожидания"),
        BotCommand(command="positions", description="📌 Мои открытые сделки и автопилот"),
        BotCommand(command="stats", description="📊 Статистика торговли и винрейт"),
        BotCommand(command="ai", description="🤖 AI-анализ погоды (Gemini)"),
        BotCommand(command="cities", description="🌍 Избранные города (4 модели + METAR)"),
        BotCommand(command="scan", description="🔍 Сканировать маркет (Preddy / Polymarket)"),
        BotCommand(command="wallet", description="👛 Мой кошелек и баланс Polymarket"),
        BotCommand(command="deposit", description="💰 Управление депозитом и банкроллом"),
        BotCommand(command="mode", description="⚡/🧪 Переключить режим (Боевой / Тест)"),
        BotCommand(command="report", description="📄 Скачать аудиторский отчет за день"),
        BotCommand(command="sync", description="🔄 Синхронизировать сделки с Polymarket"),
        BotCommand(command="open", description="➕ Добавить сделку на автопилот"),
        BotCommand(command="status", description="🩺 Статус системы и сканера 24/7"),
        BotCommand(command="help", description="📖 Справка по всем командам и кнопкам"),
    ]
    try:
        await bot.set_my_commands(commands)
        logger.info("📋 Интерактивное меню команд зарегистрировано.")
    except Exception as error:
        logger.warning(f"⚠️ Ошибка регистрации команд: {error}")


async def run_health_check_server() -> None:
    """
    Запускает HTTP Health-Check сервер на порту 10000.
    Критически важен для удержания бесплатного контейнера Render от засыпания.
    Предоставляет расширенный JSON-статус на /status и /diag для удаленного мониторинга.
    """
    async def handle_ping(request: web.Request) -> web.Response:
        return web.Response(text="OK: Weather Alpha Bot v8.2 is running 24/7", status=200)

    async def handle_status(request: web.Request) -> web.Response:
        try:
            from database import get_bot_state, get_all_subscribers, get_all_active_positions
            from auto_scanner import KHV_TZ, get_next_sleep_seconds, get_current_digest_slot
            now_khv = datetime.now(KHV_TZ)
            sleep_secs, next_target, _ = get_next_sleep_seconds(now_khv)
            uptime = int(time.time() - _START_TIME) if _START_TIME > 0 else 0
            try:
                subs = len(get_all_subscribers())
            except Exception:
                subs = 0
            try:
                open_pos = len(get_all_active_positions())
            except Exception:
                open_pos = 0
            admin_id = getattr(config, "ADMIN_CHAT_ID", None)
            w_info = {"admin_id": admin_id, "has_pk": False, "eoa": "", "proxy": "", "balance": 0.0}
            if admin_id:
                try:
                    from database import get_user_wallet
                    from clob_trader import get_wallet_collateral_balance
                    w = get_user_wallet(int(admin_id))
                    if w:
                        w_info["has_pk"] = bool(w.get("private_key"))
                        w_info["eoa"] = w.get("wallet_address", "")
                        w_info["proxy"] = w.get("proxy_address", "")
                        w_info["balance"] = await asyncio.wait_for(
                            asyncio.to_thread(
                                get_wallet_collateral_balance,
                                raw_key=w.get("private_key", ""),
                                wallet_address=w.get("wallet_address", ""),
                                proxy_address=w.get("proxy_address", ""),
                            ),
                            timeout=6.0,
                        )
                except Exception as e_w:
                    w_info["error"] = f"{type(e_w).__name__}: {e_w}"

            try:
                import clob_trader
                cached_clob = clob_trader._CLOB_CONN_CACHE.get("data")
                cached_ts = float(clob_trader._CLOB_CONN_CACHE.get("ts", 0.0))
                if cached_clob is not None and (time.time() - cached_ts) < 900.0:
                    clob_info = dict(cached_clob)
                else:
                    clob_info = await asyncio.wait_for(
                        asyncio.to_thread(clob_trader.check_clob_connectivity),
                        timeout=6.0,
                    )
            except Exception as e_clob:
                clob_info = {"error": f"{type(e_clob).__name__}: {e_clob}"}

            sniper_info = {}
            try:
                import auto_scanner as _as_mod
                sniper_info = dict(getattr(_as_mod, "_SNIPER_STATE", {}))
            except Exception:
                sniper_info = {}

            paper_info = {}
            if admin_id:
                try:
                    from database import get_trading_stats, get_user_positions_split
                    uid = int(admin_id)
                    t_stats = get_trading_stats(uid)
                    real_open, paper_open = get_user_positions_split(uid)
                    paper_info = {
                        "balance": t_stats.get("paper_balance", {}),
                        "metrics": t_stats.get("paper", {}),
                        "real_metrics": t_stats.get("real", {}),
                        "open_real_count": len(real_open),
                        "open_paper_count": len(paper_open),
                        "open_paper": [
                            {
                                "icao": p.get("icao"),
                                "outcomes": p.get("outcomes"),
                                "target_date": p.get("target_date"),
                                "entry_price": p.get("entry_price"),
                                "shares": p.get("shares"),
                                "created_at": p.get("created_at"),
                            }
                            for p in paper_open[:10]
                        ],
                        "recent_closed": [
                            {
                                "icao": r.get("icao"),
                                "outcomes": r.get("outcomes"),
                                "target_date": r.get("target_date"),
                                "entry_price": r.get("entry_price"),
                                "exit_price": r.get("exit_price"),
                                "pnl_cents": r.get("pnl_cents"),
                                "pnl_percent": r.get("pnl_percent"),
                                "shares": r.get("shares"),
                                "exit_reason": r.get("exit_reason"),
                                "is_paper": bool(r.get("is_paper")),
                                "time_khv": r.get("local_khv_time"),
                            }
                            for r in t_stats.get("recent", [])[:10]
                        ],
                    }
                except Exception as e_paper:
                    paper_info = {"error": f"{type(e_paper).__name__}: {e_paper}"}

            diag = {
                "status": "online",
                "version": "v8.3-sniper",
                "uptime_seconds": uptime,
                "uptime_human": f"{uptime // 3600}h {(uptime % 3600) // 60}m {uptime % 60}s",
                "khv_time": now_khv.strftime("%Y-%m-%d %H:%M:%S"),
                "current_time_slot": get_current_digest_slot(now_khv),
                "last_digest_slot": get_bot_state("last_sent_digest_slot") or "none",
                "last_eu_report": get_bot_state("last_eu_report_date") or "none",
                "last_us_report": get_bot_state("last_us_report_date") or "none",
                "next_digest_target": next_target.strftime("%H:%M:%S"),
                "sleep_remaining_seconds": round(sleep_secs, 1),
                "subscribers_count": subs,
                "open_positions": open_pos,
                "supervisor_restarts": _SUPERVISOR_RESTARTS,
                "wallet": w_info,
                "clob": clob_info,
                "sniper": sniper_info,
                "paper": paper_info,
                "recent_logs": list(_MEM_LOG_HANDLER.buffer)[-35:],
            }
            return web.json_response(diag)
        except Exception as e:
            return web.json_response({"status": "error", "error": str(e)}, status=200)

    async def handle_logs_plain(request: web.Request) -> web.Response:
        """Эндпоинт /logs для мгновенного просмотра последних логов в браузере."""
        log_lines = list(_MEM_LOG_HANDLER.buffer)
        body = "\n".join(log_lines) if log_lines else "Логи пока пусты."
        return web.Response(text=body, content_type="text/plain", charset="utf-8")

    async def handle_trigger_scan(request: web.Request) -> web.Response:
        """Эндпоинт /trigger_scan для ручного запуска и проверки доставки дайджеста."""
        if not _GLOBAL_BOT:
            return web.json_response({"status": "error", "message": "Бот еще не инициализирован"}, status=503)
        try:
            from auto_scanner import TARGET_CITIES, collect_city_metrics, send_consolidated_digest, KHV_TZ
            from polymarket_service import get_all_active_weather_events
            try:
                await asyncio.wait_for(get_all_active_weather_events(), timeout=5.0)
            except Exception:
                pass
            now_khv = datetime.now(KHV_TZ)
            fetch_results = await asyncio.gather(*(collect_city_metrics(c) for c in TARGET_CITIES.keys()))
            cities_metrics = [cm for cm in fetch_results if cm]
            asyncio.create_task(send_consolidated_digest(_GLOBAL_BOT, cities_metrics, False, now_khv))
            return web.json_response({
                "status": "ok",
                "digest_dispatched": True,
                "cities_collected": len(cities_metrics),
                "khv_time": now_khv.strftime("%Y-%m-%d %H:%M:%S"),
            })
        except Exception as err:
            logger.error(f"Ошибка при вызове /trigger_scan: {err}", exc_info=True)
            return web.json_response({"status": "error", "error": str(err)}, status=500)

    app = web.Application()
    for path in ["/", "/healthz", "/health", "/ping", "/cron"]:
        app.router.add_route("*", path, handle_ping)
    app.router.add_get("/status", handle_status)
    app.router.add_get("/diag", handle_status)
    app.router.add_get("/logs", handle_logs_plain)
    app.router.add_get("/trigger_scan", handle_trigger_scan)

    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", 10000))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logger.info(f"🌐 Health-Check сервер запущен на порту {port}.")


async def render_keepalive_loop() -> None:
    """
    Периодически пингует внешний URL сервиса на Render каждые 2 минуты (120 сек).
    Предотвращает засыпание бесплатного инстанса Render (15-минутный таймаут).
    """
    external_url = (
        os.getenv("RENDER_EXTERNAL_URL")
        or os.getenv("RENDER_URL")
        or (f"https://{os.getenv('RENDER_EXTERNAL_HOSTNAME')}" if os.getenv("RENDER_EXTERNAL_HOSTNAME") else None)
        or "https://weather-bot-3xim.onrender.com"
    )

    health_url = f"{external_url.rstrip('/')}/healthz"
    local_url = "http://127.0.0.1:10000/healthz"
    logger.info(f"🔄 Запущен Keep-Alive пингер для Render: {health_url} (интервал 2 мин).")

    await asyncio.sleep(20)
    headers = {"User-Agent": "RenderKeepAlive/2.0 (24/7 Sentinel)"}
    while True:
        ext_failures = 0
        async with aiohttp.ClientSession(headers=headers) as session:
            while True:
                # 1. Пинг внешнего URL (для edge router Render)
                try:
                    async with session.get(health_url, timeout=aiohttp.ClientTimeout(total=20)) as resp:
                        logger.info(f"🏓 Self-Ping Render Keep-Alive: HTTP {resp.status}")
                        ext_failures = 0
                except Exception as e:
                    ext_failures += 1
                    logger.warning(f"⚠️ Ошибка внешнего Self-Ping ({ext_failures}/3): {e}")

                # 2. Пинг локального сервера
                try:
                    async with session.get(local_url, timeout=aiohttp.ClientTimeout(total=5)) as resp_local:
                        if resp_local.status != 200:
                            logger.warning(f"⚠️ Локальный healthz вернул HTTP {resp_local.status}")
                except Exception:
                    pass

                if ext_failures >= 3:
                    logger.warning("🔄 Self-Ping: 3 сбоя подряд, пересоздаем HTTP-сессию...")
                    break

                await asyncio.sleep(120)  # 2 минуты


async def auto_scanner_supervisor(bot: Bot) -> None:
    """
    Неубиваемый супервизор фонового сканера.
    Непрерывно следит за состоянием задачи автосканера.
    Если задача завершилась (сбой сети, непредвиденная ошибка, таймаут) —
    немедленно перезапускает её с логированием причины.
    """
    global _SUPERVISOR_RESTARTS
    logger.info("🛡️ Супервизор фонового автосканера запущен.")
    while True:
        task = None
        try:
            task = asyncio.create_task(run_auto_scanner(bot))
            await task
        except asyncio.CancelledError:
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
            logger.info("🛑 Супервизор автосканера штатно остановлен.")
            break
        except Exception as e:
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
            _SUPERVISOR_RESTARTS += 1
            logger.error(
                f"💥 Фоновый автосканер непредвиденно завершил работу: {e}. Перезапуск через 5 сек...",
                exc_info=True,
            )
            await asyncio.sleep(5)


def _create_bot() -> Bot:
    """Создает свежий экземпляр Bot с новой сетевой сессией."""
    session = AiohttpSession(proxy=config.PROXY_URL) if config.PROXY_URL else AiohttpSession()
    return Bot(
        token=config.BOT_TOKEN,
        session=session,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )


async def _telegram_session_watchdog(bot: Bot, polling_task: asyncio.Task, restart_event: asyncio.Event) -> None:
    """Проверяет живость соединения с Telegram API и сбрасывает зависшую сессию при 3 таймаутах подряд."""
    fail_count = 0
    await asyncio.sleep(60)
    while not polling_task.done():
        try:
            await asyncio.wait_for(bot.get_me(), timeout=12.0)
            fail_count = 0
        except asyncio.CancelledError:
            break
        except Exception as e:
            fail_count += 1
            logger.warning(f"⚠️ Watchdog Telegram API ({fail_count}/3): {e}")
            if fail_count >= 3:
                logger.error("🩺 Watchdog: связь с Telegram залипла (3 сбоя подряд), перезапускаем сетевую сессию...")
                restart_event.set()
                polling_task.cancel()
                break
        await asyncio.sleep(90)


async def start_bot_with_retry(dp: Dispatcher) -> None:
    """Запускает опрос Telegram API и фоновый сканер с автоматическим пересозданием сессии при залипании."""
    global _GLOBAL_BOT
    attempt = 0
    while True:
        attempt += 1
        bot = _create_bot()
        _GLOBAL_BOT = bot
        scanner_task = None
        keepalive_task = None
        polling_task = None
        watchdog_task = None
        restart_event = asyncio.Event()
        try:
            logger.info(f"🔄 Подключение к Telegram API (попытка {attempt})...")
            await bot.delete_webhook(drop_pending_updates=True)
            await setup_bot_commands(bot)

            # Восстановление базы данных и активных сделок из облачного сейфа Telegram
            try:
                from state_sync import restore_state_from_telegram
                restored = await restore_state_from_telegram(bot)
                if restored:
                    logger.info("💾 Состояние успешно восстановлено из облачного сейфа Telegram.")
                else:
                    logger.warning("ℹ️ Сейф Telegram не был восстановлен при старте. Перезапись сейфа отменена для защиты открытых позиций.")
            except Exception as e_safe:
                logger.warning(f"Ошибка инициализации облачного сейфа: {e_safe}")

            # Запуск неубиваемого супервизора автосканера и Keep-Alive пингера Render
            scanner_task = asyncio.create_task(auto_scanner_supervisor(bot))
            keepalive_task = asyncio.create_task(render_keepalive_loop())
            try:
                from clob_trader import check_clob_connectivity
                asyncio.create_task(asyncio.to_thread(check_clob_connectivity, True))
            except Exception:
                pass

            logger.info("🚀 УСПЕШНО! Weather Alpha Engine v8.0 запущен и слушает команды.")
            polling_task = asyncio.create_task(dp.start_polling(bot, handle_signals=False))
            watchdog_task = asyncio.create_task(_telegram_session_watchdog(bot, polling_task, restart_event))
            await polling_task
            logger.warning("⚠️ dp.start_polling завершился, перезапуск сессии...")
        except asyncio.CancelledError:
            if not restart_event.is_set():
                raise
            logger.warning("⚠️ Сетевая сессия Telegram отменена watchdog-ом, пересоздаем подключение...")
        except Exception as error:
            logger.warning(f"⚠️ Сбой связи с Telegram API (попытка {attempt}): {error}")
        finally:
            tasks_to_stop = [
                t for t in (watchdog_task, polling_task, scanner_task, keepalive_task)
                if t and not t.done()
            ]
            for t in tasks_to_stop:
                t.cancel()
            if tasks_to_stop:
                try:
                    await asyncio.wait_for(asyncio.gather(*tasks_to_stop, return_exceptions=True), timeout=10.0)
                except Exception:
                    pass
            try:
                await bot.session.close()
            except Exception:
                pass

        backoff = min(30.0, 3.0 * (1.3 ** min(attempt, 6)))
        await asyncio.sleep(backoff)


async def main() -> None:
    """Главная функция инициализации компонентов бота."""
    if not config.BOT_TOKEN:
        logger.critical("❌ КРИТИЧЕСКАЯ ОШИБКА: BOT_TOKEN не обнаружен в .env!")
        return

    # 0. Настройка пула потоков для параллельного опроса NOAA и Open-Meteo (сбалансировано под 512 МБ RAM)
    import concurrent.futures
    try:
        loop = asyncio.get_running_loop()
        loop.set_default_executor(concurrent.futures.ThreadPoolExecutor(max_workers=6, thread_name_prefix="WeatherWorker"))
    except Exception as e_pool:
        logger.debug(f"Не удалось переопределить default_executor: {e_pool}")

    # 1. Инициализация базы данных SQLite
    global _START_TIME
    import time as _t
    _START_TIME = _t.time()
    init_db()
    logger.info("🗄️ База данных SQLite (positions.db) инициализирована.")

    # 2. Запуск HTTP Health-Check сервера (Render)
    await run_health_check_server()

    # 3. Настройка диспетчера, маршрутов и запуск с автопереподключением
    dp = Dispatcher()

    # 4. Регистрация Rate Limiter и маршрутов
    dp.message.middleware(ThrottlingMiddleware())
    dp.include_router(router)

    try:
        await start_bot_with_retry(dp)
    finally:
        if _GLOBAL_BOT is not None:
            try:
                await _GLOBAL_BOT.session.close()
            except Exception:
                pass
        logger.info("🛑 Сессия Telegram-бота закрыта.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("👋 Бот штатно остановлен.")