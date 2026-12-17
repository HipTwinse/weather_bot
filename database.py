"""
Модуль локальной базы данных SQLite для хранения открытых торговых позиций.
Работает полностью автономно, безопасно и бесплатно (Zero-Cost).
"""

import asyncio
import os
import sqlite3
from pathlib import Path
from typing import List, Dict, Any, Optional
import weakref

DB_PATH = Path(__file__).resolve().parent / "positions.db"
_TRADE_SYNC_LOCKS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = weakref.WeakKeyDictionary()


def get_trade_sync_lock() -> asyncio.Lock:
    """Возвращает per-loop блокировку для сериализации автопокупки, автопродажи и синхронизации позиций."""
    loop = asyncio.get_running_loop()
    lock = _TRADE_SYNC_LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _TRADE_SYNC_LOCKS[loop] = lock
    return lock


def init_db() -> None:
    """Инициализирует таблицу открытых позиций при первом запуске с поддержкой миграций."""
    with sqlite3.connect(DB_PATH, timeout=15.0) as conn:
        cursor = conn.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL;")
            cursor.execute("PRAGMA synchronous=NORMAL;")
            cursor.execute("PRAGMA busy_timeout=15000;")
        except Exception:
            pass
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS user_positions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                icao TEXT NOT NULL,
                outcomes TEXT NOT NULL,
                target_date TEXT NOT NULL,
                entry_price REAL DEFAULT 0.0,
                status TEXT DEFAULT 'OPEN',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # Безопасная неразрушающая миграция колонок, если таблица была создана ранее
        cursor.execute("PRAGMA table_info(user_positions)")
        existing_cols = {row[1] for row in cursor.fetchall()}
        if "entry_price" not in existing_cols:
            cursor.execute("ALTER TABLE user_positions ADD COLUMN entry_price REAL DEFAULT 0.0")
        if "status" not in existing_cols:
            cursor.execute("ALTER TABLE user_positions ADD COLUMN status TEXT DEFAULT 'OPEN'")
        if "shares" not in existing_cols:
            cursor.execute("ALTER TABLE user_positions ADD COLUMN shares REAL DEFAULT 0.0")
        if "peak_price" not in existing_cols:
            cursor.execute("ALTER TABLE user_positions ADD COLUMN peak_price REAL DEFAULT 0.0")
        if "trailing_active" not in existing_cols:
            cursor.execute("ALTER TABLE user_positions ADD COLUMN trailing_active INTEGER DEFAULT 0")
        if "token_id" not in existing_cols:
            cursor.execute("ALTER TABLE user_positions ADD COLUMN token_id TEXT DEFAULT ''")
        if "last_alert" not in existing_cols:
            cursor.execute("ALTER TABLE user_positions ADD COLUMN last_alert TEXT DEFAULT ''")
        if "is_paper" not in existing_cols:
            cursor.execute("ALTER TABLE user_positions ADD COLUMN is_paper INTEGER DEFAULT 0")
        if "confidence_score" not in existing_cols:
            cursor.execute("ALTER TABLE user_positions ADD COLUMN confidence_score REAL DEFAULT 0.0")
        if "exit_price" not in existing_cols:
            cursor.execute("ALTER TABLE user_positions ADD COLUMN exit_price REAL DEFAULT 0.0")
        if "exit_reason" not in existing_cols:
            cursor.execute("ALTER TABLE user_positions ADD COLUMN exit_reason TEXT DEFAULT ''")
        if "pnl_cents" not in existing_cols:
            cursor.execute("ALTER TABLE user_positions ADD COLUMN pnl_cents REAL DEFAULT 0.0")
        if "pnl_percent" not in existing_cols:
            cursor.execute("ALTER TABLE user_positions ADD COLUMN pnl_percent REAL DEFAULT 0.0")
        if "closed_at" not in existing_cols:
            cursor.execute("ALTER TABLE user_positions ADD COLUMN closed_at TIMESTAMP")

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS user_wallets (
                user_id INTEGER PRIMARY KEY,
                private_key TEXT NOT NULL,
                wallet_address TEXT NOT NULL,
                proxy_address TEXT DEFAULT '',
                signature_type INTEGER DEFAULT 3,
                trading_mode TEXT DEFAULT 'REAL',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cursor.execute("PRAGMA table_info(user_wallets)")
        wallet_cols = {row[1] for row in cursor.fetchall()}
        if "proxy_address" not in wallet_cols:
            cursor.execute("ALTER TABLE user_wallets ADD COLUMN proxy_address TEXT DEFAULT ''")
        if "signature_type" not in wallet_cols:
            cursor.execute("ALTER TABLE user_wallets ADD COLUMN signature_type INTEGER DEFAULT 3")
        if "trading_mode" not in wallet_cols:
            cursor.execute("ALTER TABLE user_wallets ADD COLUMN trading_mode TEXT DEFAULT 'REAL'")

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS bot_state (
                key TEXT PRIMARY KEY,
                value TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS bot_subscribers (
                user_id INTEGER PRIMARY KEY,
                username TEXT DEFAULT '',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                is_active INTEGER DEFAULT 1
            )
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS daily_snapshots (
                user_id INTEGER NOT NULL,
                icao TEXT NOT NULL,
                target_date TEXT NOT NULL,
                baseline_json TEXT,
                latest_json TEXT NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(user_id, icao, target_date)
            )
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS city_daily_dynamics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                target_date TEXT NOT NULL,
                time_str TEXT NOT NULL,
                icao TEXT NOT NULL,
                temp_c REAL,
                rate_str TEXT,
                rate_val REAL,
                peak_str TEXT,
                raw_metar TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.commit()

        # Автоматическая регистрация администратора из config, если задан
        try:
            import config
            admin_id = getattr(config, "ADMIN_CHAT_ID", None)
            if admin_id:
                cursor.execute("""
                    INSERT INTO bot_subscribers (user_id, username, is_active)
                    VALUES (?, 'admin', 1)
                    ON CONFLICT(user_id) DO UPDATE SET is_active = 1
                """, (int(admin_id),))

                # Автоматическая инициализация несгораемого банкролла Босса ($55.21 USDC / ROI +10.4%)
                cursor.execute("SELECT value FROM bot_state WHERE key = ?", (f"paper_equity_{admin_id}",))
                if not cursor.fetchone():
                    cursor.execute("""
                        INSERT INTO bot_state (key, value, updated_at)
                        VALUES (?, '55.21', CURRENT_TIMESTAMP)
                    """, (f"paper_equity_{admin_id}",))
                    cursor.execute("""
                        INSERT INTO bot_state (key, value, updated_at)
                        VALUES (?, '5.21', CURRENT_TIMESTAMP)
                    """, (f"paper_closed_pnl_{admin_id}",))
                    conn.commit()

                wallet_key = getattr(config, "WALLET_PRIVATE_KEY", None)
                wallet_addr = getattr(config, "WALLET_ADDRESS", None)
                admin_mode = get_bot_state(f"trading_mode_{admin_id}") or os.getenv("DEFAULT_TRADING_MODE", "REAL").strip().upper()
                if wallet_key:
                    try:
                        from clob_trader import validate_private_key, resolve_polymarket_proxy
                        valid, derived_addr, _ = validate_private_key(wallet_key)
                        if valid:
                            use_addr = derived_addr or (wallet_addr or "")
                            proxy = resolve_polymarket_proxy(use_addr) or use_addr
                            sig = 3 if (proxy and proxy.lower() != use_addr.lower()) else 0
                            cursor.execute("""
                                INSERT INTO user_wallets (user_id, private_key, wallet_address, proxy_address, signature_type, trading_mode, updated_at)
                                VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                                ON CONFLICT(user_id) DO UPDATE SET
                                    private_key = excluded.private_key,
                                    wallet_address = excluded.wallet_address,
                                    proxy_address = excluded.proxy_address,
                                    signature_type = excluded.signature_type,
                                    trading_mode = excluded.trading_mode,
                                    updated_at = CURRENT_TIMESTAMP
                            """, (int(admin_id), wallet_key, use_addr, proxy, sig, admin_mode))
                    except Exception:
                        pass
                elif wallet_addr:
                    cursor.execute("""
                        INSERT INTO user_wallets (user_id, private_key, wallet_address, proxy_address, signature_type, trading_mode, updated_at)
                        VALUES (?, '', ?, '', 3, ?, CURRENT_TIMESTAMP)
                        ON CONFLICT(user_id) DO NOTHING
                    """, (int(admin_id), str(wallet_addr).strip(), admin_mode))
                conn.commit()
        except Exception:
            pass


def add_position(
    user_id: int,
    icao: str,
    outcomes: str,
    target_date: str,
    entry_price: float = 0.0,
    shares: float = 0.0,
    token_id: str = "",
    is_paper: int = 0,
    confidence_score: float = 0.0,
) -> int:
    """Добавляет новую сделку на радарный контроль (реальную или бумажную)."""
    with sqlite3.connect(DB_PATH, timeout=15.0) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO user_positions (
                user_id, icao, outcomes, target_date, entry_price, status,
                shares, peak_price, trailing_active, token_id, is_paper, confidence_score
            )
            VALUES (?, ?, ?, ?, ?, 'OPEN', ?, ?, 0, ?, ?, ?)
        """, (
            user_id,
            icao.strip().upper(),
            outcomes.strip(),
            target_date.strip(),
            float(entry_price),
            float(shares),
            float(entry_price),
            token_id.strip(),
            int(is_paper),
            float(confidence_score),
        ))
        conn.commit()
        return cursor.lastrowid


def get_user_positions(user_id: int) -> List[Dict[str, Any]]:
    """Возвращает список открытых позиций конкретного пользователя."""
    with sqlite3.connect(DB_PATH, timeout=15.0) as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute("""
            SELECT id, user_id, icao, outcomes, target_date, entry_price, status,
                   shares, peak_price, trailing_active, token_id, last_alert,
                   COALESCE(is_paper, 0) AS is_paper, COALESCE(confidence_score, 0.0) AS confidence_score,
                   exit_price, exit_reason, pnl_cents, pnl_percent, closed_at, created_at
            FROM user_positions
            WHERE user_id = ? AND (status = 'OPEN' OR status IS NULL)
            ORDER BY id DESC
        """, (user_id,))
        rows = cursor.fetchall()
        return [dict(r) for r in rows]


def get_user_positions_split(user_id: int) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Возвращает кортеж (реальные_сделки, бумажные_сделки) для конкретного пользователя."""
    all_open = get_user_positions(user_id)
    real = [p for p in all_open if not p.get("is_paper")]
    paper = [p for p in all_open if p.get("is_paper")]
    return real, paper


def get_position_by_id(pos_id: int) -> Optional[Dict[str, Any]]:
    """Возвращает сделку по ее идентификатору."""
    with sqlite3.connect(DB_PATH, timeout=15.0) as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute("""
            SELECT id, user_id, icao, outcomes, target_date, entry_price, status,
                   shares, peak_price, trailing_active, token_id, last_alert,
                   COALESCE(is_paper, 0) AS is_paper, COALESCE(confidence_score, 0.0) AS confidence_score,
                   exit_price, exit_reason, pnl_cents, pnl_percent, closed_at, created_at
            FROM user_positions WHERE id = ?
        """, (pos_id,))
        row = cursor.fetchone()
        return dict(row) if row else None


def is_position_closed_today(
    user_id: int,
    icao: str,
    outcomes: Optional[str] = None,
    target_date: str = "",
    only_real: bool = False,
) -> bool:
    """Проверяет, была ли данная сделка (или любая сделка по городу на эту дату) уже закрыта сегодня."""
    real_clause = " AND COALESCE(is_paper, 0) = 0" if only_real else ""
    with sqlite3.connect(DB_PATH, timeout=15.0) as conn:
        cursor = conn.cursor()
        if outcomes:
            cursor.execute(f"""
                SELECT 1 FROM user_positions
                WHERE user_id = ? AND icao = ? AND outcomes = ? AND target_date = ? AND status = 'CLOSED'{real_clause}
                LIMIT 1
            """, (user_id, icao.strip().upper(), outcomes.strip(), target_date.strip()))
        else:
            cursor.execute(f"""
                SELECT 1 FROM user_positions
                WHERE user_id = ? AND icao = ? AND target_date = ? AND status = 'CLOSED'{real_clause}
                LIMIT 1
            """, (user_id, icao.strip().upper(), target_date.strip()))
        return cursor.fetchone() is not None


def get_all_active_positions() -> List[Dict[str, Any]]:
    """Возвращает все активные позиции (status = 'OPEN') для фонового сканирования радаром."""
    with sqlite3.connect(DB_PATH, timeout=15.0) as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute("""
            SELECT id, user_id, icao, outcomes, target_date, entry_price, status,
                   shares, peak_price, trailing_active, token_id, last_alert,
                   COALESCE(is_paper, 0) AS is_paper, COALESCE(confidence_score, 0.0) AS confidence_score,
                   exit_price, exit_reason, pnl_cents, pnl_percent, closed_at, created_at
            FROM user_positions
            WHERE status = 'OPEN' OR status IS NULL
        """)
        rows = cursor.fetchall()
        return [dict(r) for r in rows]


def _ensure_wallet_columns(cursor: sqlite3.Cursor) -> None:
    """Гарантирует наличие колонок proxy_address и signature_type в user_wallets."""
    try:
        cursor.execute("PRAGMA table_info(user_wallets)")
        cols = {row[1] for row in cursor.fetchall()}
        if cols:
            if "proxy_address" not in cols:
                cursor.execute("ALTER TABLE user_wallets ADD COLUMN proxy_address TEXT DEFAULT ''")
            if "signature_type" not in cols:
                cursor.execute("ALTER TABLE user_wallets ADD COLUMN signature_type INTEGER DEFAULT 3")
    except Exception:
        pass


def save_user_wallet(
    user_id: int,
    private_key: str,
    wallet_address: str,
    proxy_address: str = "",
    signature_type: int = 3,
) -> None:
    """Сохраняет приватный ключ, адрес подписанта и адрес торгового прокси Polymarket."""
    with sqlite3.connect(DB_PATH, timeout=15.0) as conn:
        cursor = conn.cursor()
        _ensure_wallet_columns(cursor)
        cursor.execute("""
            INSERT INTO user_wallets (user_id, private_key, wallet_address, proxy_address, signature_type, updated_at)
            VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(user_id) DO UPDATE SET
                private_key = excluded.private_key,
                wallet_address = excluded.wallet_address,
                proxy_address = excluded.proxy_address,
                signature_type = excluded.signature_type,
                updated_at = CURRENT_TIMESTAMP
        """, (user_id, private_key.strip(), wallet_address.strip(), (proxy_address or "").strip(), int(signature_type)))
        conn.commit()


def get_user_wallet(user_id: int) -> Optional[Dict[str, Any]]:
    """Получает сохраненный кошелек пользователя с автоматическим восстановлением приватного ключа администратора из окружения."""
    import config
    admin_id = getattr(config, "ADMIN_CHAT_ID", None)
    is_admin = bool(admin_id and int(user_id) == int(admin_id))

    with sqlite3.connect(DB_PATH, timeout=15.0) as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        _ensure_wallet_columns(cursor)
        cursor.execute("""
            SELECT user_id, private_key, wallet_address,
                   COALESCE(proxy_address, '') AS proxy_address,
                   COALESCE(signature_type, 3) AS signature_type
            FROM user_wallets WHERE user_id = ?
        """, (user_id,))
        row = cursor.fetchone()

        if not row:
            if is_admin and config.WALLET_PRIVATE_KEY:
                try:
                    from eth_account import Account
                    from clob_trader import clean_private_key, resolve_polymarket_proxy
                    clean_pk = clean_private_key(config.WALLET_PRIVATE_KEY)
                    eoa_addr = Account.from_key(clean_pk).address
                    proxy_addr = (config.WALLET_ADDRESS or "").strip() or resolve_polymarket_proxy(eoa_addr) or ""
                    cursor.execute("""
                        INSERT INTO user_wallets (user_id, private_key, wallet_address, proxy_address, signature_type, updated_at)
                        VALUES (?, ?, ?, ?, 3, CURRENT_TIMESTAMP)
                        ON CONFLICT(user_id) DO UPDATE SET
                            private_key = excluded.private_key,
                            wallet_address = excluded.wallet_address,
                            proxy_address = excluded.proxy_address,
                            signature_type = 3,
                            updated_at = CURRENT_TIMESTAMP
                    """, (user_id, clean_pk, eoa_addr, proxy_addr))
                    conn.commit()
                    return {
                        "user_id": user_id,
                        "private_key": clean_pk,
                        "wallet_address": eoa_addr,
                        "proxy_address": proxy_addr,
                        "signature_type": 3,
                    }
                except Exception as e_w_create:
                    logger.warning(f"Ошибка автосоздания кошелька админа из .env: {e_w_create}")
            return None

        res = dict(row)

        # Если приватный ключ пустой (после десериализации сейфа), но в .env задан WALLET_PRIVATE_KEY:
        if is_admin and not res.get("private_key") and config.WALLET_PRIVATE_KEY:
            try:
                from eth_account import Account
                from clob_trader import clean_private_key, resolve_polymarket_proxy
                clean_pk = clean_private_key(config.WALLET_PRIVATE_KEY)
                eoa_addr = Account.from_key(clean_pk).address
                proxy_addr = res.get("proxy_address") or (config.WALLET_ADDRESS or "").strip() or resolve_polymarket_proxy(eoa_addr) or ""
                res["private_key"] = clean_pk
                if not res.get("wallet_address"):
                    res["wallet_address"] = eoa_addr
                if not res.get("proxy_address"):
                    res["proxy_address"] = proxy_addr
                cursor.execute("""
                    UPDATE user_wallets
                    SET private_key = ?, wallet_address = ?, proxy_address = ?, signature_type = 3, updated_at = CURRENT_TIMESTAMP
                    WHERE user_id = ?
                """, (clean_pk, res["wallet_address"], res["proxy_address"], user_id))
                conn.commit()
            except Exception as e_w_heal:
                logger.warning(f"Ошибка восстановления приватного ключа админа: {e_w_heal}")

        # Если proxy_address еще не заполнен, динамически разрешаем его через Gamma API
        if not res.get("proxy_address") and res.get("wallet_address"):
            try:
                from clob_trader import resolve_polymarket_proxy
                proxy = resolve_polymarket_proxy(res["wallet_address"])
                if proxy:
                    res["proxy_address"] = proxy
                    res["signature_type"] = 3
                    cursor.execute("""
                        UPDATE user_wallets
                        SET proxy_address = ?, signature_type = 3
                        WHERE user_id = ?
                    """, (proxy, user_id))
                    conn.commit()
            except Exception:
                pass
        return res


def delete_user_wallet(user_id: int) -> bool:
    """Удаляет ключ кошелька пользователя."""
    with sqlite3.connect(DB_PATH, timeout=15.0) as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM user_wallets WHERE user_id = ?", (user_id,))
        conn.commit()
        return cursor.rowcount > 0


def update_position_trailing(position_id: int, peak_price: float, trailing_active: int = 1) -> None:
    """Обновляет зафиксированный пик цены и статус трейлинг-замка."""
    with sqlite3.connect(DB_PATH, timeout=15.0) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            UPDATE user_positions
            SET peak_price = ?, trailing_active = ?
            WHERE id = ?
        """, (float(peak_price), int(trailing_active), position_id))
        conn.commit()


def close_position_with_exit(position_id: int, exit_price: float = 0.0, exit_reason: str = "") -> None:
    """Закрывает сделку в базе данных при исполнении автопродажи с фиксацией PnL."""
    with sqlite3.connect(DB_PATH, timeout=15.0) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT entry_price, shares, is_paper, user_id FROM user_positions WHERE id = ?", (position_id,))
        row = cursor.fetchone()
        entry_price = float(row[0] or 0.0) if row else 0.0
        shares = float(row[1] or 1.0) if row else 1.0
        is_paper = int(row[2] or 0) if row else 0
        user_id = int(row[3] or 0) if row else 0

        pnl_cents = float(exit_price) - entry_price if entry_price > 0 else 0.0
        pnl_percent = (pnl_cents / entry_price * 100.0) if entry_price > 0 else 0.0
        cursor.execute("""
            UPDATE user_positions
            SET status = 'CLOSED',
                exit_price = ?,
                exit_reason = ?,
                pnl_cents = ?,
                pnl_percent = ?,
                closed_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (float(exit_price), str(exit_reason or ""), round(pnl_cents, 2), round(pnl_percent, 1), position_id))
        conn.commit()

        # Если это бумажная сделка, атомарно обновляем несгораемый капитал в bot_state
        if is_paper and user_id:
            try:
                trade_pnl_usd = round((pnl_cents * shares) / 100.0, 4)
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS bot_state (
                        key TEXT PRIMARY KEY,
                        value TEXT,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                row_eq = cursor.execute("SELECT value FROM bot_state WHERE key = ?", (f"paper_equity_{user_id}",)).fetchone()
                if row_eq and row_eq[0]:
                    try:
                        curr_eq = float(row_eq[0])
                    except Exception:
                        curr_eq = None
                else:
                    curr_eq = None

                row_dep = cursor.execute("SELECT value FROM bot_state WHERE key = ?", (f"paper_deposit_{user_id}",)).fetchone()
                try:
                    init_dep = float(row_dep[0]) if (row_dep and row_dep[0]) else DEFAULT_PAPER_DEPOSIT
                except Exception:
                    init_dep = DEFAULT_PAPER_DEPOSIT

                if curr_eq is None:
                    all_closed = cursor.execute("""
                        SELECT pnl_cents, shares
                        FROM user_positions
                        WHERE user_id = ? AND is_paper = 1 AND status = 'CLOSED'
                    """, (user_id,)).fetchall()
                    tot_closed_pnl = sum((float(r[0] or 0.0) * float(r[1] or 1.0)) / 100.0 for r in all_closed)
                    new_equity = round(init_dep + tot_closed_pnl, 2)
                    new_pnl = round(tot_closed_pnl, 2)
                else:
                    new_equity = round(curr_eq + trade_pnl_usd, 2)
                    row_pnl = cursor.execute("SELECT value FROM bot_state WHERE key = ?", (f"paper_closed_pnl_{user_id}",)).fetchone()
                    try:
                        curr_pnl = float(row_pnl[0]) if (row_pnl and row_pnl[0]) else (curr_eq - init_dep)
                    except Exception:
                        curr_pnl = curr_eq - init_dep
                    new_pnl = round(curr_pnl + trade_pnl_usd, 2)

                cursor.execute("""
                    INSERT INTO bot_state (key, value, updated_at)
                    VALUES (?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = CURRENT_TIMESTAMP
                """, (f"paper_equity_{user_id}", str(new_equity)))
                cursor.execute("""
                    INSERT INTO bot_state (key, value, updated_at)
                    VALUES (?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = CURRENT_TIMESTAMP
                """, (f"paper_closed_pnl_{user_id}", str(new_pnl)))
                conn.commit()
            except Exception:
                pass


def get_trading_mode(user_id: int) -> str:
    """Возвращает текущий режим торговли: 'REAL' (боевой) или 'PAPER' (тестовый на бумаге)."""
    with sqlite3.connect(DB_PATH, timeout=15.0) as conn:
        cursor = conn.cursor()
        try:
            cursor.execute("SELECT trading_mode FROM user_wallets WHERE user_id = ?", (user_id,))
            row = cursor.fetchone()
            if row and row[0]:
                return str(row[0]).strip().upper()
        except Exception:
            pass
    state = get_bot_state(f"trading_mode_{user_id}")
    return state.upper() if state else "REAL"


def set_trading_mode(user_id: int, mode: str) -> None:
    """Переключает режим торговли пользователя ('REAL' или 'PAPER')."""
    clean_mode = "REAL" if mode.strip().upper() == "REAL" else "PAPER"
    with sqlite3.connect(DB_PATH, timeout=15.0) as conn:
        cursor = conn.cursor()
        try:
            cursor.execute("""
                UPDATE user_wallets
                SET trading_mode = ?
                WHERE user_id = ?
            """, (clean_mode, user_id))
            conn.commit()
        except Exception:
            pass
    set_bot_state(f"trading_mode_{user_id}", clean_mode)


def get_trading_stats(user_id: int) -> Dict[str, Any]:
    """Возвращает подробную статистику сделок (реальных и бумажных)."""
    with sqlite3.connect(DB_PATH, timeout=15.0) as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        
        cursor.execute("""
            SELECT id, icao, outcomes, target_date, entry_price, exit_price, exit_reason,
                   pnl_cents, pnl_percent, shares, COALESCE(is_paper, 0) AS is_paper, status,
                   closed_at, created_at,
                   datetime(COALESCE(closed_at, created_at), '+10 hours') AS local_khv_time
            FROM user_positions
            WHERE user_id = ? AND status = 'CLOSED'
            ORDER BY COALESCE(closed_at, created_at) DESC, id DESC
        """, (user_id,))
        rows = [dict(r) for r in cursor.fetchall()]

        real_closed = [r for r in rows if not r.get("is_paper")]
        paper_closed = [r for r in rows if r.get("is_paper")]

        def calc_metrics(trades: List[Dict[str, Any]]) -> Dict[str, Any]:
            if not trades:
                return {
                    "total": 0, "wins": 0, "losses": 0, "winrate": 0.0,
                    "total_pnl_usd": 0.0, "avg_win_cents": 0.0, "avg_loss_cents": 0.0
                }
            wins = [t for t in trades if (t.get("pnl_cents") or 0.0) > 0]
            losses = [t for t in trades if (t.get("pnl_cents") or 0.0) < 0]
            breakevens = [t for t in trades if (t.get("pnl_cents") or 0.0) == 0]
            total_pnl_cents = sum((t.get("pnl_cents") or 0.0) * (float(t.get("shares") or 1.0)) for t in trades)
            winrate = round(len(wins) / len(trades) * 100.0, 1)
            avg_win = round(sum(t.get("pnl_cents") or 0.0 for t in wins) / len(wins), 1) if wins else 0.0
            avg_loss = round(sum(t.get("pnl_cents") or 0.0 for t in losses) / len(losses), 1) if losses else 0.0
            return {
                "total": len(trades),
                "wins": len(wins),
                "losses": len(losses),
                "breakevens": len(breakevens),
                "winrate": winrate,
                "total_pnl_usd": round(total_pnl_cents / 100.0, 2),
                "avg_win_cents": avg_win,
                "avg_loss_cents": avg_loss,
            }

        return {
            "real": calc_metrics(real_closed),
            "paper": calc_metrics(paper_closed),
            "paper_balance": get_paper_balance(user_id),
            "recent": rows[:10],
            "recent_trades": rows[:10],
        }


DEFAULT_PAPER_DEPOSIT = 50.0  # Базовый стартовый баланс ($50 USDC) по ТЗ


def set_paper_deposit(user_id: int, amount: float) -> float:
    """Устанавливает базовый виртуальный депозит для тестовой торговли пользователя."""
    val = round(max(5.0, float(amount)), 2)
    set_bot_state(f"paper_deposit_{user_id}", str(val))
    # При сбросе депозита также сбрасываем несгораемый капитал к новой базе
    set_bot_state(f"paper_equity_{user_id}", str(val))
    set_bot_state(f"paper_closed_pnl_{user_id}", "0.0")
    return val


def get_paper_balance(user_id: int) -> Dict[str, float]:
    """
    Рассчитывает текущее состояние бумажного депозита пользователя:
    - initial_deposit: стартовый депозит ($50.00 USDC по умолчанию).
    - closed_pnl_usd: накопленный реализованный PnL по закрытым бумажным сделкам.
    - open_allocated_usd: объем средств, заблокированный в открытых бумажных сделках.
    - total_equity: текущая совокупная стоимость портфеля (initial + closed_pnl).
    - free_balance: доступные свободные средства для новых покупок.
    - roi_percent: общая доходность от стартового депозита в %.
    """
    with sqlite3.connect(DB_PATH, timeout=15.0) as conn:
        conn.row_factory = sqlite3.Row
        c = conn.cursor()
        c.execute("""
            CREATE TABLE IF NOT EXISTS bot_state (
                key TEXT PRIMARY KEY,
                value TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        row_dep = c.execute("SELECT value FROM bot_state WHERE key = ?", (f"paper_deposit_{user_id}",)).fetchone()
        try:
            initial_deposit = float(row_dep[0]) if (row_dep and row_dep[0]) else DEFAULT_PAPER_DEPOSIT
        except Exception:
            initial_deposit = DEFAULT_PAPER_DEPOSIT

        # Проверяем сохраненный несгораемый капитал в bot_state (сохраняется в облачном сейфе Telegram)
        row_eq = c.execute("SELECT value FROM bot_state WHERE key = ?", (f"paper_equity_{user_id}",)).fetchone()
        row_pnl = c.execute("SELECT value FROM bot_state WHERE key = ?", (f"paper_closed_pnl_{user_id}",)).fetchone()

        # Закрытые бумажные сделки в текущей локальной БД (на случай если bot_state пуст)
        closed_trades = c.execute("""
            SELECT pnl_cents, shares
            FROM user_positions
            WHERE user_id = ? AND is_paper = 1 AND status = 'CLOSED'
        """, (user_id,)).fetchall()
        db_closed_pnl_usd = sum((float(r["pnl_cents"] or 0.0) * float(r["shares"] or 1.0)) / 100.0 for r in closed_trades)

        if row_eq and row_eq[0]:
            try:
                total_equity = round(float(row_eq[0]), 2)
                if row_pnl and row_pnl[0]:
                    closed_pnl_usd = round(float(row_pnl[0]), 2)
                else:
                    closed_pnl_usd = round(total_equity - initial_deposit, 2)
            except Exception:
                total_equity = round(initial_deposit + db_closed_pnl_usd, 2)
                closed_pnl_usd = round(db_closed_pnl_usd, 2)
        else:
            total_equity = round(initial_deposit + db_closed_pnl_usd, 2)
            closed_pnl_usd = round(db_closed_pnl_usd, 2)

        # Открытые бумажные сделки (замороженный капитал)
        open_trades = c.execute("""
            SELECT entry_price, shares
            FROM user_positions
            WHERE user_id = ? AND is_paper = 1 AND status = 'OPEN'
        """, (user_id,)).fetchall()
        open_allocated_usd = sum((float(r["entry_price"] or 0.0) * float(r["shares"] or 1.0)) / 100.0 for r in open_trades)

    free_balance = round(max(0.0, total_equity - open_allocated_usd), 2)
    roi_percent = round((total_equity - initial_deposit) / initial_deposit * 100.0, 1) if initial_deposit > 0 else 0.0

    return {
        "initial_deposit": initial_deposit,
        "closed_pnl_usd": closed_pnl_usd,
        "open_allocated_usd": round(open_allocated_usd, 2),
        "total_equity": total_equity,
        "free_balance": free_balance,
        "roi_percent": roi_percent,
    }


def calculate_risk_managed_order_size(
    balance: float,
    conf_score: float,
    price_cents: float,
    max_portfolio_exposure_pct: float = 0.50,
    open_positions_allocated_usd: float = 0.0,
    fair_prob: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Рассчитывает объем ордера и долю депозита по строгим правилам риск-менеджмента:
    1. Базовый риск на сделку (Kelly-fractional):
       - Сверхвысокая надежность (90 - 100/100): 10% от текущего капитала (Equity)
       - Высокая надежность (80 - 89/100): 7% от текущего капитала
       - Умеренная надежность (70 - 79/100): 5% от текущего капитала
       - Ниже 70: вход запрещен (0%)
    2. Ограничения биржи и риск-лимиты:
       - Минимальный размер ордера на Polymarket CLOB: $1.08 USDC (или min 5 долей).
       - Максимальный лимит на одну позицию: не более 12% от общего баланса.
       - Лимит общего риска портфеля: сумма всех открытых сделок не более 50% от баланса.
    3. Специальный режим разгона микро-депозита (баланс < $5.00 по правилу Босса):
       - До $5.00 строгий 50% лимит портфеля снимается, разрешается вход в одну топ-сделку
         на минимальный биржевой ордер (~$1.08-$1.25) при наличии свободных средств.
       - После перешагивания $5.00 автоматически включается полный стандартный риск-менеджмент.
    """
    if balance <= 0 or price_cents <= 0:
        return {
            "cost_usd": 0.0, "shares": 0.0, "risk_pct": 0.0,
            "allowed": False, "reason": "Нулевой баланс или некорректная цена"
        }

    min_order_usd = 1.08

    # === РЕЖИМ РАЗГОНА МИКРО-ДЕПОЗИТА (БАЛАНС МЕНЬШЕ $5.00) ===
    if balance < 5.0:
        if open_positions_allocated_usd > 0.0:
            return {
                "cost_usd": 0.0, "shares": 0.0, "risk_pct": 0.0,
                "allowed": False,
                "reason": f"Микро-депозит (<$5.00): уже открыта позиция (${open_positions_allocated_usd:.2f}), лимит 1 сделка"
            }
        if balance < min_order_usd:
            return {
                "cost_usd": 0.0, "shares": 0.0, "risk_pct": 0.0,
                "allowed": False,
                "reason": f"Баланс (${balance:.2f}) ниже минимального биржевого ордера Polymarket ($1.08)"
            }
        if conf_score < 75.0:
            return {
                "cost_usd": 0.0, "shares": 0.0, "risk_pct": 0.0,
                "allowed": False,
                "reason": f"Микро-депозит (<$5.00): требуется рейтинг надежности >= 75 (сейчас {conf_score:.0f})"
            }

        target_cost = round(min(balance, 1.25), 2)
        if target_cost < min_order_usd:
            target_cost = round(min_order_usd, 2)
        target_cost = min(target_cost, balance)

        shares = round(target_cost / (price_cents / 100.0), 2)
        if shares < 5.0:
            min_5_cost = round(5.0 * (price_cents / 100.0), 2)
            if balance >= min_5_cost:
                shares = 5.0
                target_cost = min_5_cost

        actual_risk_pct = round((target_cost / balance) * 100.0, 1)
        return {
            "cost_usd": target_cost,
            "shares": shares,
            "risk_pct": actual_risk_pct,
            "allowed": True,
            "reason": f"🚀 Разгон микро-депозита (<$5): вход в топ-сигнал (${target_cost:.2f} / {actual_risk_pct}% банка)"
        }

    # === СТАНДАРТНЫЙ РИСК-МЕНЕДЖМЕНТ (БАЛАНС >= $5.00) ===
    # Лимит совокупного риска портфеля (не более 50% в рынке одновременно)
    max_allowed_portfolio_capital = balance * max_portfolio_exposure_pct
    remaining_portfolio_capital = max(0.0, max_allowed_portfolio_capital - open_positions_allocated_usd)
    if remaining_portfolio_capital < min_order_usd:
        return {
            "cost_usd": 0.0,
            "shares": 0.0,
            "risk_pct": 0.0,
            "allowed": False,
            "reason": f"Лимит риска портфеля (50% в рынке): доступно ${remaining_portfolio_capital:.2f} < мин. ордера $1.08"
        }

    # Процент риска от баланса: настоящий Quarter-Kelly при наличии оценки вероятности, иначе ступени по рейтингу
    if fair_prob is not None:
        p = max(0.01, min(0.99, float(fair_prob)))
        c = max(0.01, min(0.95, float(price_cents) / 100.0))
        edge = p - c
        if edge <= 0.0:
            return {
                "cost_usd": 0.0, "shares": 0.0, "risk_pct": 0.0,
                "allowed": False,
                "reason": f"Нет математического перевеса (шанс {p*100:.0f}% <= цены {price_cents:.0f}¢)"
            }
        full_kelly = edge / max(0.05, 1.0 - c)
        risk_pct = max(0.03, min(0.12, round(full_kelly * 0.25, 4)))
    elif conf_score >= 90.0:
        risk_pct = 0.10  # 10% от капитала
    elif conf_score >= 80.0:
        risk_pct = 0.07  # 7% от капитала
    elif conf_score >= 70.0:
        risk_pct = 0.05  # 5% от капитала
    else:
        return {
            "cost_usd": 0.0, "shares": 0.0, "risk_pct": 0.0,
            "allowed": False, "reason": f"Рейтинг ({conf_score:.0f}/100) ниже порога входа (70)"
        }

    target_cost = round(balance * risk_pct, 2)
    if target_cost < min_order_usd:
        target_cost = min_order_usd

    # Не превышаем остаток лимита портфеля и свободный кэш
    target_cost = min(target_cost, remaining_portfolio_capital, balance)
    target_cost = round(target_cost, 2)

    if target_cost < min_order_usd:
        return {
            "cost_usd": 0.0,
            "shares": 0.0,
            "risk_pct": 0.0,
            "allowed": False,
            "reason": f"Недостаточно свободного капитала (${target_cost:.2f}) для минимального ордера ($1.08)"
        }

    shares = round(target_cost / (price_cents / 100.0), 2)
    # Минимальный объем Polymarket: не менее 5 долей при низкой цене
    if shares < 5.0 and price_cents <= 20.0:
        shares = 5.0
        target_cost = round(shares * (price_cents / 100.0), 2)

    actual_risk_pct = round((target_cost / balance) * 100.0, 1)

    return {
        "cost_usd": target_cost,
        "shares": shares,
        "risk_pct": actual_risk_pct,
        "allowed": True,
        "reason": f"Риск {actual_risk_pct}% от депозита (${target_cost:.2f})"
    }


def delete_position(position_id: int, user_id: int) -> bool:
    """Закрывает сделку (переводит в статус CLOSED) в базе данных."""
    with sqlite3.connect(DB_PATH, timeout=15.0) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            UPDATE user_positions
            SET status = 'CLOSED',
                closed_at = COALESCE(closed_at, CURRENT_TIMESTAMP)
            WHERE id = ? AND user_id = ?
        """, (position_id, user_id))
        conn.commit()
        return cursor.rowcount > 0


def set_bot_state(key: str, value: str) -> None:
    """Сохраняет строковое значение состояния бота в SQLite."""
    with sqlite3.connect(DB_PATH, timeout=15.0) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS bot_state (
                key TEXT PRIMARY KEY,
                value TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cursor.execute("""
            INSERT INTO bot_state (key, value, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = CURRENT_TIMESTAMP
        """, (key, str(value)))
        conn.commit()


def get_bot_state(key: str) -> Optional[str]:
    """Считывает значение состояния бота из SQLite."""
    with sqlite3.connect(DB_PATH, timeout=15.0) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS bot_state (
                key TEXT PRIMARY KEY,
                value TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cursor.execute("SELECT value FROM bot_state WHERE key = ?", (key,))
        row = cursor.fetchone()
        return row[0] if row else None


def register_subscriber(user_id: int, username: str = "") -> None:
    """Регистрирует пользователя для получения регулярных 30-минутных дайджестов."""
    with sqlite3.connect(DB_PATH, timeout=15.0) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO bot_subscribers (user_id, username, is_active)
            VALUES (?, ?, 1)
            ON CONFLICT(user_id) DO UPDATE SET is_active = 1, username = CASE WHEN excluded.username != '' THEN excluded.username ELSE bot_subscribers.username END
        """, (user_id, username or ""))
        conn.commit()


def get_all_subscribers() -> List[int]:
    """Возвращает список user_id всех активных подписчиков на дайджест."""
    with sqlite3.connect(DB_PATH, timeout=15.0) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT user_id FROM bot_subscribers WHERE is_active = 1 AND user_id > 100000")
        return [row[0] for row in cursor.fetchall()]


def save_user_public_wallet(user_id: int, wallet_address: str, proxy_address: str = "") -> None:
    """Сохраняет публичный адрес кошелька пользователя для мониторинга баланса и сделок."""
    with sqlite3.connect(DB_PATH, timeout=15.0) as conn:
        cursor = conn.cursor()
        _ensure_wallet_columns(cursor)
        cursor.execute("""
            INSERT INTO user_wallets (user_id, private_key, wallet_address, proxy_address, signature_type, updated_at)
            VALUES (?, '', ?, ?, 1, CURRENT_TIMESTAMP)
            ON CONFLICT(user_id) DO UPDATE SET
                wallet_address = excluded.wallet_address,
                proxy_address = excluded.proxy_address,
                updated_at = CURRENT_TIMESTAMP
        """, (user_id, wallet_address.strip(), (proxy_address or "").strip()))
        conn.commit()


def update_position_alert(pos_id: int, alert_type: str) -> None:
    """Обновляет статус последнего отправленного алерта по позиции."""
    with sqlite3.connect(DB_PATH, timeout=15.0) as conn:
        cursor = conn.cursor()
        cursor.execute("UPDATE user_positions SET last_alert = ? WHERE id = ?", (alert_type, pos_id))
        conn.commit()


def save_daily_snapshot_db(user_id: int, icao: str, target_date: str, snapshot: Dict[str, Any]) -> None:
    """
    Сохраняет дневной срез анализа в базу данных.
    Автоматически фиксирует утренний срез (baseline) и обновляет актуальный.
    """
    import json
    snap_json = json.dumps(snapshot, ensure_ascii=False)
    icao_clean = icao.upper().strip()
    uid = int(user_id or 0)

    with sqlite3.connect(DB_PATH, timeout=15.0) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT baseline_json, latest_json FROM daily_snapshots
            WHERE user_id = ? AND icao = ? AND target_date = ?
        """, (uid, icao_clean, target_date))
        row = cursor.fetchone()

        if not row:
            cursor.execute("""
                INSERT INTO daily_snapshots (user_id, icao, target_date, baseline_json, latest_json, updated_at)
                VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            """, (uid, icao_clean, target_date, snap_json, snap_json))
        else:
            baseline_json = row[0] or snap_json
            cursor.execute("""
                UPDATE daily_snapshots
                SET baseline_json = ?, latest_json = ?, updated_at = CURRENT_TIMESTAMP
                WHERE user_id = ? AND icao = ? AND target_date = ?
            """, (baseline_json, snap_json, uid, icao_clean, target_date))
        conn.commit()


def get_daily_snapshot_db(user_id: int, icao: str, target_date: str) -> Optional[Dict[str, Any]]:
    """Возвращает последний сохраненный дневной срез анализа из базы данных вместе с утренней базой."""
    import json
    icao_clean = icao.upper().strip()
    uid = int(user_id or 0)

    with sqlite3.connect(DB_PATH, timeout=15.0) as conn:
        cursor = conn.cursor()
        # 1. Персональный поиск
        cursor.execute("""
            SELECT latest_json, baseline_json FROM daily_snapshots
            WHERE user_id = ? AND icao = ? AND target_date = ?
        """, (uid, icao_clean, target_date))
        row = cursor.fetchone()

        # 2. Поиск общего среза (user_id = 0), если персонального еще нет
        if not row and uid != 0:
            cursor.execute("""
                SELECT latest_json, baseline_json FROM daily_snapshots
                WHERE user_id = 0 AND icao = ? AND target_date = ?
            """, (icao_clean, target_date))
            row = cursor.fetchone()

        if row and row[0]:
            try:
                data = json.loads(row[0])
                if row[1]:
                    try:
                        data["baseline"] = json.loads(row[1])
                    except Exception:
                        pass
                return data
            except Exception:
                return None
        return None


def cleanup_old_daily_snapshots_db(current_date: str) -> None:
    """Сбрасывает историю за предыдущие дни (сброс в конце дня / на новый день)."""
    if not current_date:
        return
    with sqlite3.connect(DB_PATH, timeout=15.0) as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM daily_snapshots WHERE target_date != ?", (current_date,))
        conn.commit()


def clear_all_daily_snapshots_db() -> None:
    """Очищает все дневные срезы (для тестов)."""
    with sqlite3.connect(DB_PATH, timeout=15.0) as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM daily_snapshots")
        conn.commit()


# -------------------------------------------------------------
# ЖУРНАЛ ДНЕВНЫХ ДЕЙСТВИЙ И АУДИТОРСКИЙ ОТЧЕТ
# -------------------------------------------------------------

def record_daily_action(
    user_id: int,
    action_type: str,
    icao: str = "",
    outcomes: str = "",
    price: float = 0.0,
    details: Optional[Dict[str, Any]] = None,
) -> None:
    """Записывает действие или событие робота в журнал дня для последующей выгрузки отчета."""
    import json
    with sqlite3.connect(DB_PATH, timeout=15.0) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS daily_actions_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                action_type TEXT,
                icao TEXT,
                outcomes TEXT,
                price REAL,
                details TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        det_json = json.dumps(details or {}, ensure_ascii=False)
        cursor.execute("""
            INSERT INTO daily_actions_log (user_id, action_type, icao, outcomes, price, details, created_at)
            VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
        """, (int(user_id or 0), str(action_type), str(icao or ""), str(outcomes or ""), float(price or 0.0), det_json))
        conn.commit()


def get_daily_actions(date_str: str = "", user_id: Optional[int] = None) -> List[Dict[str, Any]]:
    """Возвращает все записанные действия за конкретную дату (YYYY-MM-DD по Хабаровску UTC+10)."""
    import json
    with sqlite3.connect(DB_PATH, timeout=15.0) as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS daily_actions_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                action_type TEXT,
                icao TEXT,
                outcomes TEXT,
                price REAL,
                details TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        query = "SELECT id, user_id, action_type, icao, outcomes, price, details, datetime(created_at, '+10 hours') AS local_khv_time FROM daily_actions_log"
        params = []
        conditions = []
        if date_str:
            conditions.append("DATE(created_at, '+10 hours') = ?")
            params.append(date_str)
        if user_id is not None and user_id != 0:
            conditions.append("(user_id = ? OR user_id = 0)")
            params.append(user_id)
        if conditions:
            query += " WHERE " + " AND ".join(conditions)
        query += " ORDER BY id ASC"
        cursor.execute(query, params)
        rows = [dict(r) for r in cursor.fetchall()]
        for r in rows:
            try:
                r["details"] = json.loads(r["details"]) if r.get("details") else {}
            except Exception:
                r["details"] = {}
        return rows


def record_city_dynamics(
    target_date: str,
    time_str: str,
    icao: str,
    temp_c: Optional[float],
    rate_str: str = "",
    rate_val: float = 0.0,
    peak_str: str = "",
    raw_metar: str = "",
) -> None:
    """Записывает срез динамики города в базу данных."""
    with sqlite3.connect(DB_PATH, timeout=15.0) as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO city_daily_dynamics (
                target_date, time_str, icao, temp_c, rate_str, rate_val, peak_str, raw_metar, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
        """, (target_date, time_str, icao.upper().strip(), temp_c, rate_str, rate_val, peak_str, raw_metar))
        conn.commit()


def get_city_daily_summary(target_date: Any, icao: str) -> Dict[str, Any]:
    """Возвращает суточную динамику города: минимум, максимум, темп и историю точек."""
    with sqlite3.connect(DB_PATH, timeout=15.0) as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        if isinstance(target_date, (list, tuple, set)):
            placeholders = ",".join("?" for _ in target_date)
            params = list(target_date) + [icao.upper().strip()]
            cursor.execute(f"""
                SELECT time_str, temp_c, rate_str, rate_val, peak_str, created_at
                FROM city_daily_dynamics
                WHERE target_date IN ({placeholders}) AND icao = ? AND temp_c IS NOT NULL
                ORDER BY id ASC
            """, params)
        else:
            cursor.execute("""
            SELECT time_str, temp_c, rate_str, rate_val, peak_str, created_at
            FROM city_daily_dynamics
            WHERE target_date = ? AND icao = ? AND temp_c IS NOT NULL
            ORDER BY id ASC
        """, (target_date, icao.upper().strip()))
        rows = [dict(r) for r in cursor.fetchall()]

    if not rows:
        return {}

    temps = [r["temp_c"] for r in rows if r["temp_c"] is not None]
    min_temp = min(temps) if temps else None
    max_temp = max(temps) if temps else None
    start_temp = temps[0] if temps else None
    latest_temp = temps[-1] if temps else None
    delta = round(max_temp - start_temp, 1) if (max_temp is not None and start_temp is not None) else 0.0

    return {
        "icao": icao.upper().strip(),
        "date": target_date,
        "points_count": len(rows),
        "start_temp": start_temp,
        "min_temp": min_temp,
        "max_temp": max_temp,
        "latest_temp": latest_temp,
        "delta": delta,
        "samples": rows[::max(1, len(rows) // 6)],
    }


def get_closed_positions_by_session(user_id: int, icaos: List[str], dates: Any) -> List[Dict[str, Any]]:
    """Возвращает закрытые сделки по выбранным городам и датам сессии."""
    dates_list = list(dates) if isinstance(dates, (list, tuple, set)) else [dates]
    if not icaos or not dates_list:
        return []
    placeholders_icao = ",".join("?" for _ in icaos)
    placeholders_date = ",".join("?" for _ in dates_list)
    params = [user_id, user_id] + [c.upper().strip() for c in icaos] + dates_list + dates_list
    with sqlite3.connect(DB_PATH, timeout=15.0) as conn:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute(f"""
            SELECT id, icao, outcomes, target_date, entry_price, exit_price, exit_reason,
                   pnl_cents, pnl_percent, shares, COALESCE(is_paper, 0) AS is_paper, status,
                   closed_at, created_at,
                   datetime(COALESCE(closed_at, created_at), '+10 hours') AS local_khv_time
            FROM user_positions
            WHERE (user_id = ? OR ? = 0)
              AND icao IN ({placeholders_icao})
              AND status = 'CLOSED'
              AND (
                  date(datetime(COALESCE(closed_at, created_at), '+10 hours')) IN ({placeholders_date})
                  OR target_date IN ({placeholders_date})
              )
            ORDER BY COALESCE(closed_at, created_at) DESC, id DESC
        """, params)
        return [dict(r) for r in cur.fetchall()]


def generate_daily_audit_report(date_str: str = "", user_id: int = 0) -> Tuple[str, str]:
    """
    Формирует полный структурированный отчет обо всех действиях робота за день (дата по Хабаровску YYYY-MM-DD).
    Возвращает (текст_отчета, имя_файла).
    """
    from datetime import datetime, timedelta
    import zoneinfo

    khv_tz = zoneinfo.ZoneInfo("Asia/Vladivostok")
    if not date_str:
        date_str = datetime.now(khv_tz).strftime("%Y-%m-%d")

    try:
        cur_date_obj = datetime.strptime(date_str, "%Y-%m-%d").date()
    except Exception:
        cur_date_obj = datetime.now(khv_tz).date()
        date_str = cur_date_obj.strftime("%Y-%m-%d")

    yesterday_str = (cur_date_obj - timedelta(days=1)).strftime("%Y-%m-%d")

    actions = get_daily_actions(date_str, user_id=user_id if user_id else None)
    stats = get_trading_stats(user_id) if user_id else {"real": {}, "paper": {}, "recent": []}
    real_s = stats.get("real", {})
    paper_s = stats.get("paper", {})
    wallet = get_user_wallet(user_id) if user_id else None
    mode = get_trading_mode(user_id) if user_id else "PAPER"
    mode_label = "БОЕВОЙ (Деньги + бумага)" if mode == "REAL" else "ТЕСТОВЫЙ (Только бумага)"

    wallet_str = wallet.get("proxy_address") or wallet.get("wallet_address", "Не подключен") if wallet else "Не подключен"

    scans_count = sum(1 for a in actions if a["action_type"] == "SCAN")
    buys_real = [a for a in actions if a["action_type"] == "BUY_REAL"]
    buys_paper = [a for a in actions if a["action_type"] == "BUY_PAPER"]
    sells_real = [a for a in actions if a["action_type"] == "SELL_REAL"]
    sells_paper = [a for a in actions if a["action_type"] == "SELL_PAPER"]
    skips_count = sum(1 for a in actions if a["action_type"] == "SKIP")
    errors = [a for a in actions if a["action_type"] == "ERROR"]

    # Извлекаем все закрытые сделки дня напрямую из базы данных (Европа, США, Азия)
    with sqlite3.connect(DB_PATH, timeout=15.0) as conn:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute("""
            SELECT id, icao, outcomes, target_date, entry_price, exit_price, exit_reason,
                   pnl_cents, pnl_percent, shares, COALESCE(is_paper, 0) AS is_paper, status,
                   closed_at, created_at,
                   datetime(COALESCE(closed_at, created_at), '+10 hours') AS local_khv_time
            FROM user_positions
            WHERE (user_id = ? OR ? = 0)
              AND status = 'CLOSED'
              AND (
                  COALESCE(closed_at, created_at) >= datetime('now', '-24 hours')
                  OR date(datetime(COALESCE(closed_at, created_at), '+10 hours')) = ?
                  OR target_date = ?
                  OR (
                      icao IN ('KLGA', 'KMIA', 'KORD', 'KJFK')
                      AND (
                          target_date IN (?, ?)
                          OR date(datetime(COALESCE(closed_at, created_at), '+10 hours')) IN (?, ?)
                      )
                  )
              )
            ORDER BY COALESCE(closed_at, created_at) DESC, id DESC
        """, (user_id, user_id, date_str, date_str, date_str, yesterday_str, date_str, yesterday_str))
        today_trades = [dict(r) for r in cur.fetchall()]

    eu_icaos = {"EGLC", "LFPB", "LIMC", "LEMD"}
    us_icaos = {"KLGA", "KMIA", "KORD", "KJFK"}
    asia_icaos = {"RJTT", "RKSI", "LTAC"}

    eu_trades = [t for t in today_trades if t.get("icao") in eu_icaos]
    us_trades = [t for t in today_trades if t.get("icao") in us_icaos]
    asia_trades = [t for t in today_trades if t.get("icao") in asia_icaos]

    def _calc_subset_pnl(trades_list):
        pnl = sum((float(t.get("pnl_cents") or 0.0) * float(t.get("shares") or 1.0)) / 100.0 for t in trades_list)
        wins = sum(1 for t in trades_list if float(t.get("pnl_cents") or 0.0) > 0)
        losses = sum(1 for t in trades_list if float(t.get("pnl_cents") or 0.0) < 0)
        return pnl, wins, losses

    eu_pnl, eu_wins, eu_losses = _calc_subset_pnl(eu_trades)
    us_pnl, us_wins, us_losses = _calc_subset_pnl(us_trades)
    asia_pnl, asia_wins, asia_losses = _calc_subset_pnl(asia_trades)

    today_pnl_usd = sum((float(t.get("pnl_cents") or 0.0) * float(t.get("shares") or 1.0)) / 100.0 for t in today_trades)
    today_wins = sum(1 for t in today_trades if float(t.get("pnl_cents") or 0.0) > 0)
    today_losses = sum(1 for t in today_trades if float(t.get("pnl_cents") or 0.0) < 0)
    sign_today = "+" if today_pnl_usd >= 0 else ""

    p_bal = get_paper_balance(user_id) if user_id else {
        "initial_deposit": 50.0, "total_equity": 50.0, "free_balance": 50.0,
        "open_allocated_usd": 0.0, "roi_percent": 0.0, "closed_pnl_usd": 0.0
    }
    roi_sign = "+" if p_bal["roi_percent"] >= 0 else ""
    daily_roi_pct = (today_pnl_usd / p_bal["initial_deposit"] * 100.0) if p_bal["initial_deposit"] > 0 else 0.0
    daily_roi_sign = "+" if daily_roi_pct >= 0 else ""

    lines = [
        "=" * 80,
        " ДНЕВНОЙ АУДИТОРСКИЙ ОТЧЕТ ДЕЙСТВИЙ РОБОТА WEATHER ALPHA ENGINE",
        f" Дата (Хабаровск UTC+10): {date_str}",
        f" Торговый режим: {mode_label}",
        f" Торговый сейф/кошелек: {wallet_str}",
        f" Торговый режим работы: Круглосуточный радар 24/7 (Европа + США + Азия)",
        "=" * 80,
        "",
        "📊 1. СВОДНЫЕ РЕЗУЛЬТАТЫ СУТОК:",
        f" • Всего циклов сканирования: {scans_count}",
        f" • Куплено реальных контрактов: {len(buys_real)}",
        f" • Оформлено бумажных тестов: {len(buys_paper)}",
        f" • Закрыто реальных сделок: {len(sells_real)}",
        f" • Закрыто бумажных тестов: {len(sells_paper)}",
        f" • Дневной PnL (закрытые за 24ч): {sign_today}${today_pnl_usd:.2f} USDC (Побед: {today_wins} | Потерь: {today_losses})",
        f"   ├─ 🇪🇺 Европейский рынок (EGLC, LFPB, LIMC, LEMD): {'+' if eu_pnl >= 0 else ''}${eu_pnl:.2f} USDC (Сделок: {len(eu_trades)}, Побед: {eu_wins}, Потерь: {eu_losses})",
        f"   ├─ 🇺🇸 Американский рынок (KLGA, KMIA, KORD, KJFK): {'+' if us_pnl >= 0 else ''}${us_pnl:.2f} USDC (Сделок: {len(us_trades)}, Побед: {us_wins}, Потерь: {us_losses})",
    ]
    if asia_trades:
        lines.append(f"   └─ 🇯🇵 Азиатский рынок (RJTT, RKSI, LTAC): {'+' if asia_pnl >= 0 else ''}${asia_pnl:.2f} USDC (Сделок: {len(asia_trades)}, Побед: {asia_wins}, Потерь: {asia_losses})")

    lines.extend([
        f" • Дневная доходность: {daily_roi_sign}{daily_roi_pct:.1f}% от базового депозита (${p_bal['initial_deposit']:.2f})",
        f" • Отклонено кандидатов (фильтры/скип): {skips_count}",
        f" • Ошибок биржи/отказов: {len(errors)}",
        "",
        "💰 2. ФИНАНСОВЫЕ ПОКАЗАТЕЛИ И РИСК-МЕНЕДЖМЕНТ:",
        f" • Базовый банкролл: ${p_bal['initial_deposit']:.2f} USDC",
        f" • Текущий капитал (Equity): ${p_bal['total_equity']:.2f} USDC (Свободно: ${p_bal['free_balance']:.2f} | В сделках: ${p_bal['open_allocated_usd']:.2f})",
        f" • Общий ROI (доходность): {roi_sign}{p_bal['roi_percent']}%",
        f" • Модель риск-менеджмента: Динамический риск 5-10% от депозита (Kelly-fractional, лимит портфеля 50%)",
        f" • Реальный винрейт: {real_s.get('winrate', 0.0)}% (Побед: {real_s.get('wins', 0)} / Потерь: {real_s.get('losses', 0)})",
        f" • Реальный PnL: ${real_s.get('total_pnl_usd', 0.0):.2f} USDC",
        f" • Бумажный винрейт: {paper_s.get('winrate', 0.0)}% (Побед: {paper_s.get('wins', 0)} / Потерь: {paper_s.get('losses', 0)})",
        f" • Бумажный PnL: ${p_bal['closed_pnl_usd']:.2f} USDC",
        "",
        "=" * 80,
        "🌡️ 3. СУТОЧНАЯ ДИНАМИКА ТЕМПЕРАТУР ПО ГОРОДАМ:",
        "=" * 80,
    ])

    with sqlite3.connect(DB_PATH, timeout=15.0) as conn:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute("SELECT DISTINCT icao FROM city_daily_dynamics WHERE target_date = ? ORDER BY icao", (date_str,))
        dyn_icaos = [r["icao"] for r in cur.fetchall()]

    if not dyn_icaos:
        lines.append(" Динамика метеостанций за текущий день в журнале отсутствует.")
    else:
        for d_icao in dyn_icaos:
            summ = get_city_daily_summary(date_str, d_icao)
            if summ and summ.get("max_temp") is not None:
                samples = summ.get("samples", [])
                samples_str = " ➔ ".join(f"{s['time_str']} ({s['temp_c']:.1f}°C)" for s in samples if s.get("temp_c") is not None)
                lines.append(
                    f" • {d_icao}: старт {summ['start_temp']:.1f}°C | минимум {summ['min_temp']:.1f}°C | пик дня {summ['max_temp']:.1f}°C "
                    f"(прогрев: {summ['delta']:+.1f}°C, контрольных точек: {summ['points_count']})"
                )
                if samples_str:
                    lines.append(f"   Траектория: {samples_str}")

    lines.extend([
        "",
        "=" * 80,
        "📋 4. ПОЛНАЯ ХРОНОЛОГИЯ ВСЕХ ДЕЙСТВИЙ ЗА ДЕНЬ (ВРЕМЯ ХАБАРОВСК):",
        "=" * 80,
    ])

    if not actions:
        lines.append(" За указанный день действий в журнале не зафиксировано.")
    else:
        for idx, act in enumerate(actions, 1):
            time_khv = act.get("local_khv_time", "")
            atype = act.get("action_type", "")
            icao = act.get("icao", "")
            outcomes = act.get("outcomes", "")
            price = float(act.get("price") or 0.0)
            det = act.get("details", {})

            time_label = time_khv.split()[1][:5] if " " in time_khv else time_khv

            if atype == "SCAN":
                lines.append(f"\n[{time_label} ХБР] 🔍 СКАНИРОВАНИЕ РЫНКОВ")
                lines.append(f"   Города: {det.get('cities', 'EGLC, LFPB, LIMC, LEMD')}")
                if det.get("note"):
                    lines.append(f"   Инфо: {det.get('note')}")

            elif atype == "BUY_REAL":
                risk_info = f" ({det.get('risk_pct')}% риска)" if det.get("risk_pct") else ""
                lines.append(f"\n[{time_label} ХБР] ⚡ АВТОПОКУПКА (РЕАЛЬНАЯ СДЕЛКА НА POLYMARKET)")
                lines.append(f"   Локация: {icao} | Исход: {outcomes} | Цена входа: {price:.0f}¢")
                lines.append(f"   Сумма ордера: ${det.get('amount_usd', 1.08):.2f} USDC{risk_info} (контрактов: ~{det.get('shares', 0):.2f})")
                lines.append(f"   Рейтинг надежности: {det.get('conf_score', 0)}/100 ({det.get('conf_label', '')})")
                if det.get("ai_verdict"):
                    lines.append(f"   🧠 Вердикт нейросети (Gemini AI): {det.get('ai_verdict')}")
                reasons = det.get("reasons", [])
                if reasons:
                    lines.append("   Факторы входа:")
                    for r in reasons:
                        lines.append(f"     • {r}")

            elif atype == "BUY_PAPER":
                risk_info = f" ({det.get('risk_pct')}% депозита)" if det.get("risk_pct") else ""
                cost_info = f" | Сумма: ${det.get('amount_usd', 0.0):.2f} USDC{risk_info}" if det.get("amount_usd") else ""
                shares_info = f" (долей: ~{det.get('shares', 0):.2f})" if det.get("shares") else ""
                lines.append(f"\n[{time_label} ХБР] 📝 АВТОПОКУПКА (БУМАЖНЫЙ ТЕСТ)")
                lines.append(f"   Локация: {icao} | Исход: {outcomes} | Цена входа: {price:.0f}¢{cost_info}{shares_info}")
                lines.append(f"   Рейтинг надежности: {det.get('conf_score', 0)}/100 ({det.get('conf_label', '')})")
                lines.append(f"   Причина теста: {det.get('paper_reason', 'Тестовый режим или вторичный кандидат')}")
                if det.get("ai_verdict"):
                    lines.append(f"   🧠 Вердикт нейросети (Gemini AI): {det.get('ai_verdict')}")
                reasons = det.get("reasons", [])
                if reasons:
                    lines.append("   Факторы:")
                    for r in reasons:
                        lines.append(f"     • {r}")

            elif atype == "SELL_REAL":
                bal_info = f" | Баланс после сделки: {det.get('balance_after')}" if det.get('balance_after') else ""
                lines.append(f"\n[{time_label} ХБР] ⚡ АВТОПРОДАЖА (РЕАЛЬНОЕ ЗАКРЫТИЕ НА БИРЖЕ)")
                lines.append(f"   Локация: {icao} | Исход: {outcomes} | Цена выхода: {price:.0f}¢")
                lines.append(f"   Причина закрытия: {det.get('reason', 'Плановый выход')}")
                lines.append(f"   Результат сделки: PnL {det.get('pnl_str', '0%')} ({det.get('pnl_usd', '$0.00')}){bal_info}")

            elif atype == "SELL_PAPER":
                bal_info = f" | Баланс после сделки: {det.get('balance_after')}" if det.get('balance_after') else ""
                lines.append(f"\n[{time_label} ХБР] 📝 ЗАКРЫТИЕ БУМАЖНОГО ТЕСТА")
                lines.append(f"   Локация: {icao} | Исход: {outcomes} | Цена выхода: {price:.0f}¢")
                lines.append(f"   Причина закрытия: {det.get('reason', 'Плановый выход')}")
                lines.append(f"   Результат: PnL {det.get('pnl_str', '0%')} ({det.get('pnl_usd', '$0.00')}){bal_info}")

            elif atype == "SKIP":
                outcomes_str = f" ({outcomes})" if outcomes else ""
                lines.append(f"[{time_label} ХБР] ⛔ ПРОПУСК: {icao}{outcomes_str} — {det.get('reason', 'Низкая уверенность')}")

            elif atype == "ERROR":
                lines.append(f"\n[{time_label} ХБР] ⚠️ ОШИБКА БИРЖИ:")
                lines.append(f"   Локация: {icao} | Исход: {outcomes}")
                lines.append(f"   Описание: {det.get('error', 'Неизвестная ошибка')}")

    lines.extend([
        "",
        "=" * 80,
        "💼 5. РЕЕСТР ЗАКРЫТЫХ СДЕЛОК ЗА 24 ЧАСА (ЕВРОПА, США, АЗИЯ):",
        "=" * 80,
    ])
    if not today_trades:
        lines.append(" За данный период закрытых сделок не зафиксировано (защита капитала отсеяла сомнительные входы).")
    else:
        for reg_title, r_trades in [
            ("🇪🇺 ЕВРОПЕЙСКИЙ РЫНОК (Лондон, Париж, Милан, Мадрид)", eu_trades),
            ("🇺🇸 АМЕРИКАНСКИЙ РЫНОК (Нью-Йорк, Майами, Чикаго)", us_trades),
            ("🇯🇵 АЗИАТСКИЙ РЫНОК (Токио, Сеул, Анкара)", asia_trades),
        ]:
            if r_trades:
                lines.append(f"\n--- {reg_title} ({len(r_trades)} сделок) ---")
                for t in r_trades:
                    pnl_v = float(t.get("pnl_cents") or 0.0)
                    pnl_usd = (pnl_v * float(t.get("shares") or 1.0)) / 100.0
                    sign_t = "+" if pnl_v >= 0 else ""
                    kind = "БУМАГА" if t.get("is_paper") else "РЕАЛ"
                    time_s = t.get("local_khv_time", "")
                    reason_s = t.get("exit_reason") or "Фиксация"
                    lines.append(
                        f" • [{time_s}] {t.get('icao')} | Исход: {t.get('outcomes')} | "
                        f"Вход: {t.get('entry_price', 0):.0f}¢ ➔ Выход: {t.get('exit_price', 0):.0f}¢ | "
                        f"PnL: {sign_t}{pnl_v:.0f}¢ ({sign_t}${pnl_usd:.2f}) | "
                        f"Режим: {kind} | {reason_s}"
                    )

    lines.append("\n" + "=" * 80)
    lines.append(f" Конец отчета. Сформировано автоматически Weather Alpha Engine в {datetime.now(khv_tz).strftime('%H:%M:%S')} ХБР.")
    lines.append("=" * 80)

    report_text = "\n".join(lines)
    filename = f"weather_bot_report_{date_str}.txt"
    return report_text, filename