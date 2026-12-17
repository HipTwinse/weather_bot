"""
Модуль исполнения биржевых сделок на Polymarket CLOB (Central Limit Order Book).
Реализует безопасное подключение, проверку балансов и автоматическую продажу по рынку (Market-Taker).
Поддерживает прокси-кошельки Polymarket (Proxy/Safe), на которых реально хранятся средства пользователей.
"""

import logging
import math
import os
import re
import time
from typing import Any, Dict, Optional, Tuple
import requests
from eth_account import Account
from py_clob_client_v2 import (
    ClobClient,
    AssetType,
    BalanceAllowanceParams,
    MarketOrderArgs,
    OrderArgs,
    OrderType,
    PartialCreateOrderOptions,
)

logger = logging.getLogger("ClobTrader")

POLYMARKET_CLOB_HOST = "https://clob.polymarket.com"
POLYGON_CHAIN_ID = 137

# Опциональный выделенный прокси для обхода геоблокировок Polymarket (задается только через ENV)
DEFAULT_CLOB_PROXY = ""
_PROXY_SETUP_DONE = False
_PROXY_DISABLED_BY_FALLBACK = False
_PROXY_DISABLED_UNTIL = 0.0
_CLOB_CONN_CACHE: Dict[str, Any] = {"ts": 0.0, "data": None}
_CLOB_CREDS_CACHE: Dict[str, Any] = {}


def _reset_clob_to_direct(reason: str) -> None:
    """Временно отключает неисправный прокси (на 5 мин) и переводит CLOB-клиент на прямое соединение с автовосстановлением."""
    global _PROXY_DISABLED_BY_FALLBACK, _PROXY_DISABLED_UNTIL, _PROXY_SETUP_DONE
    try:
        import httpx
        from py_clob_client_v2.http_helpers import helpers as _clob_helpers
        _clob_helpers._http_client = httpx.Client(timeout=30.0, follow_redirects=True)
    except Exception as e_reset:
        logger.debug(f"Не удалось сбросить HTTP-клиент CLOB на прямое соединение: {e_reset}")
    try:
        from wg_tunnel import stop_wg_tunnel
        stop_wg_tunnel()
    except Exception:
        pass
    _PROXY_DISABLED_BY_FALLBACK = True
    _PROXY_DISABLED_UNTIL = time.time() + 300.0
    _PROXY_SETUP_DONE = False
    _CLOB_CREDS_CACHE.clear()
    logger.warning(f"⚠️ Прокси CLOB временно отключен на 5 мин ({reason}) — переключено на прямое соединение.")


def ensure_clob_proxy():
    """Гарантирует подключение прокси, если он явно задан в переменных окружения (с автовосстановлением после паузы)."""
    global _PROXY_SETUP_DONE, _PROXY_DISABLED_BY_FALLBACK
    if _PROXY_DISABLED_BY_FALLBACK:
        if time.time() < _PROXY_DISABLED_UNTIL:
            return
        _PROXY_DISABLED_BY_FALLBACK = False
        _PROXY_SETUP_DONE = False
        logger.info("🔄 Повторная попытка восстановления прокси/WireGuard-туннеля после паузы...")
    if _PROXY_SETUP_DONE:
        return
    wg_proxy = ""
    try:
        from wg_tunnel import ensure_wg_socks_proxy
        wg_proxy = ensure_wg_socks_proxy()
    except Exception as e_wg:
        logger.debug(f"WireGuard-туннель не активирован: {e_wg}")

    raw_proxy = wg_proxy or os.getenv("POLYMARKET_PROXY", "").strip() or os.getenv("CLOB_PROXY", "").strip() or DEFAULT_CLOB_PROXY
    if not raw_proxy:
        _PROXY_SETUP_DONE = True
        return
    proxy_url = ""
    parts = raw_proxy.split(":")
    if len(parts) == 4 and "@" not in raw_proxy and not raw_proxy.startswith(("http", "socks")):
        ip, port, user, pwd = parts
        proto = "socks5" if port in ("6641", "1080") or "socks" in raw_proxy.lower() else "http"
        proxy_url = f"{proto}://{user}:{pwd}@{ip}:{port}"
    elif not raw_proxy.startswith(("http://", "https://", "socks5://", "socks5h://")):
        proto = "socks5" if ":6641" in raw_proxy or ":1080" in raw_proxy or "socks" in raw_proxy.lower() else "http"
        proxy_url = f"{proto}://" + raw_proxy
    else:
        proxy_url = raw_proxy

    if proxy_url:
        try:
            import httpx
            from py_clob_client_v2.http_helpers import helpers as _clob_helpers
            try:
                _custom_client = httpx.Client(proxy=proxy_url, timeout=30.0, follow_redirects=True)
            except TypeError:
                _custom_client = httpx.Client(proxies=proxy_url, timeout=30.0, follow_redirects=True)
            _clob_helpers._http_client = _custom_client
            _PROXY_SETUP_DONE = True
            logger.info(f"Polymarket CLOB успешно настроен через выделенный шлюз: {proxy_url.split('@')[-1]}")
        except Exception as e_prox:
            logger.error(f"Не удалось настроить прокси для Polymarket CLOB: {e_prox}")


# Прокси/WireGuard инициализируется лениво (после открытия порта health-check), чтобы не тормозить старт на Render.


def check_clob_connectivity(force: bool = False) -> Dict[str, Any]:
    """Проверяет доступность Polymarket CLOB и статус геоблока с кэшем на 15 минут."""
    now = time.time()
    cached = _CLOB_CONN_CACHE.get("data")
    if not force and cached is not None and (now - float(_CLOB_CONN_CACHE.get("ts", 0.0))) < 900.0:
        return dict(cached)

    ensure_clob_proxy()
    via_proxy = (not _PROXY_DISABLED_BY_FALLBACK) and bool(
        os.getenv("WG_CONFIG", "").strip()
        or os.getenv("POLYMARKET_PROXY", "").strip()
        or os.getenv("CLOB_PROXY", "").strip()
    )
    result: Dict[str, Any] = {
        "via_proxy": via_proxy,
        "clob_ok": False,
        "geoblocked": None,
        "country": "",
        "region": "",
        "error": "",
    }

    import httpx

    def _get_shared_client() -> Any:
        try:
            from py_clob_client_v2.http_helpers import helpers as _clob_helpers
            return getattr(_clob_helpers, "_http_client", None)
        except Exception:
            return None

    def _run_checks(client_obj: Any) -> None:
        errors = []
        headers = {"User-Agent": "Mozilla/5.0"}
        req_timeout = httpx.Timeout(10.0)
        try:
            g_resp = client_obj.get("https://polymarket.com/api/geoblock", headers=headers, timeout=req_timeout)
            if g_resp.status_code == 200:
                g_data = g_resp.json()
                result["geoblocked"] = bool(g_data.get("blocked", False))
                result["country"] = str(g_data.get("country") or "")
                result["region"] = str(g_data.get("region") or "")
            else:
                errors.append(f"geoblock HTTP {g_resp.status_code}")
        except Exception as e_geo:
            errors.append(f"geoblock: {e_geo}")

        try:
            c_resp = client_obj.get(f"{POLYMARKET_CLOB_HOST}/ok", headers=headers, timeout=req_timeout)
            result["clob_ok"] = (c_resp.status_code == 200)
            if c_resp.status_code != 200:
                errors.append(f"clob HTTP {c_resp.status_code}")
        except Exception as e_clob:
            errors.append(f"clob: {e_clob}")

        if errors:
            result["error"] = "; ".join(errors)

    shared_client = _get_shared_client()
    if shared_client is not None:
        _run_checks(shared_client)
    else:
        with httpx.Client(timeout=8.0, follow_redirects=True) as tmp_client:
            _run_checks(tmp_client)

    err_low = result["error"].lower()
    proxy_err_markers = ("invalid username", "password", "407", "proxy", "connect")
    if (
        via_proxy
        and not result["clob_ok"]
        and (result["geoblocked"] is None or any(m in err_low for m in proxy_err_markers))
    ):
        _reset_clob_to_direct(result["error"] or "proxy unreachable")
        result["via_proxy"] = False
        result["fallback_from_broken_proxy"] = True
        result["error"] = ""
        direct_client = _get_shared_client()
        if direct_client is not None:
            _run_checks(direct_client)
        else:
            with httpx.Client(timeout=8.0, follow_redirects=True) as tmp_client:
                _run_checks(tmp_client)

    logger.info(
        f"🌐 Polymarket CLOB check: clob_ok={result['clob_ok']}, geoblocked={result['geoblocked']}, "
        f"country={result['country']}/{result['region']}, via_proxy={result['via_proxy']}"
        + (f", err={result['error']}" if result["error"] else "")
    )

    _CLOB_CONN_CACHE["ts"] = now
    _CLOB_CONN_CACHE["data"] = dict(result)
    return result


def _derive_and_set_api_creds(client: ClobClient) -> Any:
    """Генерирует или восстанавливает API-ключи CLOB V2 и устанавливает их в клиенте."""
    ensure_clob_proxy()
    signer_addr = ""
    if hasattr(client, "signer") and hasattr(client.signer, "address"):
        signer_addr = str(client.signer.address).lower()
    elif hasattr(client, "key"):
        signer_addr = str(client.key)

    cache_key = f"{signer_addr}_{getattr(client, 'funder', '')}"
    if cache_key in _CLOB_CREDS_CACHE:
        try:
            creds = _CLOB_CREDS_CACHE[cache_key]
            client.set_api_creds(creds)
            return creds
        except Exception:
            pass

    creds = None
    # 1. Пробуем восстановить существующие ключи через create_or_derive_api_key / derive_api_key
    for fn_name in ("create_or_derive_api_key", "derive_api_key"):
        fn = getattr(client, fn_name, None)
        if fn:
            try:
                creds = fn()
                if creds:
                    break
            except Exception as e:
                logger.debug(f"Метод {fn_name} завершился с ошибкой: {e}")

    # 2. Если восстановление не удалось (например, 400 Could not derive api key на прокси-кошельке),
    # создаем активный API-ключ через create_api_key (работает гарантированно)
    if not creds and hasattr(client, "create_api_key"):
        try:
            creds = client.create_api_key()
        except Exception as e:
            logger.warning(f"Ошибка вызова create_api_key: {e}")

    if creds:
        try:
            client.set_api_creds(creds)
            _CLOB_CREDS_CACHE[cache_key] = creds
        except Exception as e:
            logger.warning(f"Ошибка set_api_creds: {e}")

    return creds

# Публичные RPC-узлы Polygon для ончейн-проверок баланса
POLYGON_RPCS = [
    "https://polygon.gateway.tenderly.co",
    "https://gateway.tenderly.co/public/polygon",
    "https://polygon.drpc.org",
]

# Контракты залоговых валют Polymarket на Polygon
COLLATERAL_TOKENS = [
    "0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB",  # PUSD (Polymarket USD)
    "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174",  # USDC.e (Bridged PoS USDC)
    "0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359",  # Native USDC
]

# Контракт условных токенов (Conditional Tokens Framework)
CTF_CONTRACT = "0x4D97DCd97eC945f40cF65F87097ACe5EA0476045"


def clean_private_key(raw_key: str) -> str:
    """Очищает приватный ключ от пробелов, кавычек и префиксов."""
    key = raw_key.strip().strip("'\"")
    if not key.startswith("0x") and len(key) == 64:
        key = "0x" + key
    return key


def resolve_polymarket_proxy(wallet_address: str) -> Optional[str]:
    """
    Запрашивает публичный профиль Polymarket для определения торгового прокси-кошелька (Proxy/Safe).
    На Polymarket средства и контракты хранятся на proxyWallet, 
    в то время как ключ из Predy/Privy является подписантом (EOA Signer).
    """
    if not wallet_address:
        return None
    for attempt in range(2):
        try:
            url = f"https://gamma-api.polymarket.com/public-profile?address={wallet_address.lower()}"
            r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
            if r.status_code == 200:
                data = r.json()
                proxy = data.get("proxyWallet")
                if proxy and proxy.startswith("0x") and len(proxy) == 42:
                    return proxy.lower()
        except Exception as e:
            logger.warning(f"Попытка {attempt+1}: Не удалось получить proxyWallet для {wallet_address}: {e}")
            if attempt == 0:
                time.sleep(0.5)
    return None


def query_onchain_collateral_balance(wallet_address: str) -> float:
    """Запрашивает ончейн баланс залоговых активов (PUSD / USDC) на Polygon."""
    if not wallet_address:
        return 0.0
    addr_clean = wallet_address[2:].lower().rjust(64, "0")
    data = "0x70a08231" + addr_clean  # balanceOf(address)
    total_bal = 0.0

    for tok in COLLATERAL_TOKENS:
        payload = {
            "jsonrpc": "2.0",
            "method": "eth_call",
            "params": [{"to": tok, "data": data}, "latest"],
            "id": 1,
        }
        for rpc in POLYGON_RPCS:
            try:
                r = requests.post(rpc, json=payload, headers={"User-Agent": "Mozilla/5.0"}, timeout=2)
                if r.status_code == 200:
                    res = r.json()
                    if "result" in res and "error" not in res:
                        raw = int(res["result"], 16)
                        total_bal += raw / 1e6
                        break
            except Exception:
                continue

    return round(total_bal, 2)


def query_onchain_token_balance(wallet_address: str, token_id: str) -> float:
    """Запрашивает ончейн количество долей (shares) исхода в контракте CTF на Polygon."""
    if not wallet_address or not token_id:
        return 0.0
    try:
        asset_int = int(token_id)
        addr_padded = wallet_address[2:].lower().rjust(64, "0")
        id_padded = hex(asset_int)[2:].rjust(64, "0")
        # balanceOf(address,uint256) selector: 0x00fdd58e
        data = "0x00fdd58e" + addr_padded + id_padded

        payload = {
            "jsonrpc": "2.0",
            "method": "eth_call",
            "params": [{"to": CTF_CONTRACT, "data": data}, "latest"],
            "id": 1,
        }
        for rpc in POLYGON_RPCS:
            try:
                r = requests.post(rpc, json=payload, headers={"User-Agent": "Mozilla/5.0"}, timeout=2)
                if r.status_code == 200:
                    res = r.json()
                    if "result" in res and "error" not in res:
                        raw = int(res["result"], 16)
                        bal = round(raw / 1e6, 4)
                        if bal > 0:
                            return bal
                        # Токены Protocol V2 / Exchange V3 могут отсутствовать на legacy CTF — переходим к Data API v2
                        break
            except Exception:
                continue
    except Exception as e:
        logger.debug(f"Ончейн запрос баланса токена {token_id} завершился с ошибкой: {e}")

    # Fallback на Polymarket Data API v2
    try:
        url = f"https://data-api.polymarket.com/v2/positions?user={wallet_address.lower()}&limit=500"
        r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=4)
        if r.status_code == 200:
            payload = r.json()
            positions = payload.get("data", []) if isinstance(payload, dict) else (payload if isinstance(payload, list) else [])
            for p in positions:
                p_token = p.get("token_id") or p.get("asset")
                if str(p_token) == str(token_id):
                    raw_size = p.get("current_size") if p.get("current_size") is not None else p.get("size", 0.0)
                    return round(float(raw_size or 0.0), 4)
    except Exception:
        pass

    return 0.0


def validate_private_key(raw_key: str) -> Tuple[bool, str, str]:
    """
    Проверяет валидность приватного ключа и способность авторизации на Polymarket CLOB.
    Возвращает (успех, публичный_адрес_подписанта, ошибка).
    """
    try:
        key = clean_private_key(raw_key)
        if not re.match(r"^0x[a-fA-F0-9]{64}$", key):
            return False, "", "Неверный формат ключа (ожидается 64 hex-символа)."

        acc = Account.from_key(key)
        address = acc.address

        # Тестовая проверка генерации API-ключей CLOB
        try:
            client = ClobClient(
                host=POLYMARKET_CLOB_HOST,
                key=key,
                chain_id=POLYGON_CHAIN_ID,
                signature_type=0,
            )
            creds = _derive_and_set_api_creds(client)
            if not creds or not creds.api_key:
                return False, address, "Не удалось сгенерировать торговые ключи Polymarket CLOB."
        except Exception as e_clob:
            logger.warning(f"Предупреждение при запросе к CLOB API (сетевая задержка): {e_clob}")

        return True, address, ""
    except Exception as e:
        logger.error(f"Ошибка валидации ключа: {e}")
        return False, "", f"Сбой проверки ключа: {str(e)}"


def get_wallet_collateral_balance(
    raw_key: str = "",
    wallet_address: str = "",
    proxy_address: str = "",
) -> float:
    """Возвращает баланс USDC/PUSD на счете Polymarket."""
    # 1. Извлекаем адрес подписанта, если передан ключ
    if raw_key and not wallet_address:
        try:
            key = clean_private_key(raw_key)
            wallet_address = Account.from_key(key).address
        except Exception:
            pass

    # 2. Если proxy_address не указан, разрешаем его через Polymarket Gamma API
    if not proxy_address and wallet_address:
        proxy_address = resolve_polymarket_proxy(wallet_address) or ""

    target_address = proxy_address if proxy_address else wallet_address
    if not target_address:
        return 0.0

    # 3. Ончейн-проверка баланса на целевом адресе (PUSD / USDC)
    bal = query_onchain_collateral_balance(target_address)
    if bal > 0:
        return bal

    # 4. Если на целевом 0 и есть EOA, проверяем также EOA
    if proxy_address and wallet_address and proxy_address.lower() != wallet_address.lower():
        eoa_bal = query_onchain_collateral_balance(wallet_address)
        if eoa_bal > 0:
            return eoa_bal

    # 5. Резервная проверка через CLOB API при наличии ключа
    if raw_key:
        try:
            key = clean_private_key(raw_key)
            sig_type = 3 if (proxy_address and proxy_address.lower() != wallet_address.lower()) else 0
            client = ClobClient(
                host=POLYMARKET_CLOB_HOST,
                key=key,
                chain_id=POLYGON_CHAIN_ID,
                signature_type=sig_type,
                funder=proxy_address if proxy_address else None,
            )
            creds = _derive_and_set_api_creds(client)
            if creds:
                params = BalanceAllowanceParams(asset_type=AssetType.COLLATERAL, signature_type=sig_type)
                res = client.get_balance_allowance(params)
                raw_bal = float(res.get("balance", 0))
                return round(raw_bal / 1e6, 2)
        except Exception as e:
            logger.warning(f"Не удалось получить баланс через CLOB: {e}")

    return 0.0


def get_token_balance(
    raw_key: str,
    token_id: str,
    proxy_address: str = "",
    signature_type: Optional[int] = None,
) -> float:
    """Возвращает количество контрактов (shares) конкретного токена на балансе."""
    if not token_id:
        return 0.0

    # 1. Определяем адреса
    wallet_address = ""
    try:
        key = clean_private_key(raw_key)
        wallet_address = Account.from_key(key).address
    except Exception:
        pass

    if not proxy_address and wallet_address:
        proxy_address = resolve_polymarket_proxy(wallet_address) or ""

    target_address = proxy_address if proxy_address else wallet_address

    # 2. Ончейн-проверка баланса долей
    if target_address:
        onchain_shares = query_onchain_token_balance(target_address, token_id)
        if onchain_shares > 0:
            return onchain_shares

    # 3. Fallback на CLOB API
    try:
        key = clean_private_key(raw_key)
        if proxy_address and wallet_address and proxy_address.lower() != wallet_address.lower():
            sig_type = signature_type if signature_type in (1, 2, 3) else 3
        else:
            sig_type = 0
        client = ClobClient(
            host=POLYMARKET_CLOB_HOST,
            key=key,
            chain_id=POLYGON_CHAIN_ID,
            signature_type=sig_type,
            funder=proxy_address if proxy_address else None,
        )
        creds = _derive_and_set_api_creds(client)
        if creds:
            params = BalanceAllowanceParams(asset_type=AssetType.CONDITIONAL, token_id=token_id, signature_type=sig_type)
            res = client.get_balance_allowance(params)
            raw_bal = float(res.get("balance", 0))
            return round(raw_bal / 1e6, 4)
    except Exception as e:
        logger.warning(f"Не удалось получить баланс токена {token_id} через CLOB: {e}")

    return 0.0


def _snap_price_down(price: float, tick_size: float) -> float:
    """Округляет цену вниз строго к сетке tick_size, исключая ошибки округления биржи."""
    t = tick_size if tick_size and tick_size > 0 else 0.01
    steps = math.floor((float(price) + 1e-9) / t)
    return round(max(t, steps * t), 4)


def _is_clob_order_success(resp: Any) -> bool:
    """Проверяет, что ответ CLOB подтверждает принятие/исполнение ордера без ошибки."""
    return isinstance(resp, dict) and bool(resp.get("success") or (resp.get("orderID") and not resp.get("errorMsg")))


def _extract_clob_error(resp: Any) -> str:
    """Извлекает текст ошибки из HTTP-200 JSON-ответа CLOB при отказе биржи."""
    if isinstance(resp, dict):
        return str(resp.get("errorMsg") or resp.get("error") or resp)
    return str(resp or "неизвестный ответ биржи")


def _get_best_bid_price(client: ClobClient, token_id: str) -> Optional[float]:
    """Читает максимальную цену покупателя (Best Bid) из стакана CLOB без падения на мусорные 1¢ биды."""
    try:
        book = client.get_order_book(token_id)
        bids = book.get("bids") if isinstance(book, dict) else getattr(book, "bids", None)
        if not bids:
            return None
        prices = []
        for b in bids:
            p = b.get("price") if isinstance(b, dict) else getattr(b, "price", None)
            if p is not None and float(p) > 0:
                prices.append(float(p))
        return max(prices) if prices else None
    except Exception:
        return None


def _is_exchange_version_hash_mismatch(err: Any) -> bool:
    """Определяет ошибку несовпадения домена подписи Exchange V2/V3 на Polymarket."""
    msg = str(err or "").lower()
    return any(
        marker in msg
        for marker in (
            "signature does not match order hash",
            "invalid poly_1271 signature",
            "invalid poly_gnosis_safe signature",
            "invalid poly_proxy signature",
        )
    )


def execute_market_sell(
    raw_key: str,
    token_id: str,
    shares: float,
    worst_price: float = 0.01,
    proxy_address: str = "",
    signature_type: int = 3,
) -> Tuple[bool, str, Dict[str, Any]]:
    """
    Выполняет продажу указанного объема контрактов по рынку (Market-Taker) по протоколу CLOB V2.
    Учитывает архитектуру Polymarket Proxy/Deposit Wallet:
    - maker: proxy_address (где хранятся токены)
    - signer: EOA address из приватного ключа
    - signatureType: 3 (Polymarket Deposit Wallet Flow / POLY_1271)
    """
    ensure_clob_proxy()
    if not token_id:
        return False, "Не указан token_id для продажи", {}

    if shares <= 0:
        return False, f"Некорректный объем продажи: {shares}", {}

    try:
        key = clean_private_key(raw_key)
        signer_acc = Account.from_key(key)
        signer_addr = signer_acc.address

        if not proxy_address:
            proxy_address = resolve_polymarket_proxy(signer_addr) or ""

        if proxy_address and proxy_address.lower() != signer_addr.lower():
            # На Polymarket для прокси/депозитных кошельков требуется signature_type = 3 (POLY_1271 - deposit wallet flow)
            sig_type = signature_type if signature_type in (2, 3) else 3
            funder_addr = proxy_address
        else:
            sig_type = 0
            funder_addr = signer_addr

        client = ClobClient(
            host=POLYMARKET_CLOB_HOST,
            key=key,
            chain_id=POLYGON_CHAIN_ID,
            signature_type=sig_type,
            funder=funder_addr,
        )
        _derive_and_set_api_creds(client)

        try:
            tick_size = float(client.get_tick_size(token_id))
        except Exception:
            tick_size = 0.01

        safe_worst_price = _snap_price_down(min(max(float(worst_price), tick_size), 1.0 - tick_size), tick_size)

        # Способ 1: Прямой рыночный ордер V2 (с расчетом лучшей цены из стакана)
        target_sell_price = safe_worst_price
        calc_sell_price: Optional[float] = None
        try:
            calc_p = client.calculate_market_price(token_id, "SELL", round(shares, 2), OrderType.FOK)
            if calc_p and float(calc_p) > 0:
                calc_sell_price = float(calc_p)
        except Exception:
            # Если глубина стакана меньше объема FOK, берём верхний Best Bid напрямую, а не нижний бид стакана
            calc_sell_price = _get_best_bid_price(client, token_id)

        if calc_sell_price is not None and calc_sell_price > 0:
            # Оставляем запас 2 тика вниз для мгновенного исполнения, выравнивая строго по tick_size
            slippage_buf = max(0.02, 2.0 * tick_size)
            floored = max(calc_sell_price - slippage_buf, safe_worst_price)
            target_sell_price = min(_snap_price_down(floored, tick_size), round(1.0 - tick_size, 4))
            target_sell_price = max(target_sell_price, safe_worst_price)

        # Все новые рынки Polymarket (Protocol V2) подписываются через position_id (Exchange V3).
        # Если рынок окажется старого образца (Exchange V2), автоматически откатываемся на token_id.
        prefer_v3 = True
        last_sub_err: Any = None

        for m_type in (OrderType.FOK, OrderType.FAK):
            for use_v3 in (prefer_v3, not prefer_v3):
                try:
                    id_kwargs = {"position_id": token_id} if use_v3 else {"token_id": token_id}
                    market_args = MarketOrderArgs(
                        **id_kwargs,
                        amount=round(shares, 2),
                        side="SELL",
                        price=target_sell_price,
                        order_type=m_type,
                    )
                    signed_order = client.create_market_order(market_args)
                    resp = client.post_order(signed_order, m_type)
                    if _is_clob_order_success(resp):
                        order_id = str(resp.get("orderID", "OK"))
                        return True, order_id, resp
                    err_msg = _extract_clob_error(resp)
                    last_sub_err = err_msg
                    logger.info(f"MarketOrder ({m_type}, v3={use_v3}) отклонен биржей: {err_msg}")
                    if use_v3 == prefer_v3 and _is_exchange_version_hash_mismatch(err_msg):
                        prefer_v3 = not prefer_v3
                        logger.info(f"Переключаю схему подписи продажи на v3={prefer_v3}...")
                        continue
                    break
                except Exception as e1:
                    logger.info(f"MarketOrder ({m_type}, v3={use_v3}) на продажу не сработал ({e1})...")
                    last_sub_err = e1
                    if use_v3 == prefer_v3 and _is_exchange_version_hash_mismatch(e1):
                        prefer_v3 = not prefer_v3
                        logger.info(f"Переключаю схему подписи продажи на v3={prefer_v3}...")
                        continue
                    break

        # Способ 2: Немедленный лимитный ордер FAK (без GTC, чтобы не помечать непроданный ордер как CLOSED)
        if shares >= 5.0:
            for o_type in (OrderType.FAK,):
                for use_v3 in (prefer_v3, not prefer_v3):
                    try:
                        id_kwargs = {"position_id": token_id} if use_v3 else {"token_id": token_id}
                        order_args = OrderArgs(
                            **id_kwargs,
                            price=target_sell_price,
                            size=round(shares, 2),
                            side="SELL",
                        )
                        resp2 = client.create_and_post_order(order_args, order_type=o_type)
                        if _is_clob_order_success(resp2):
                            order_id = str(resp2.get("orderID", "OK"))
                            return True, order_id, resp2
                        err_msg2 = _extract_clob_error(resp2)
                        last_sub_err = err_msg2
                        logger.info(f"Попытка продажи ({o_type}, v3={use_v3}) отклонена: {err_msg2}")
                        if use_v3 == prefer_v3 and _is_exchange_version_hash_mismatch(err_msg2):
                            prefer_v3 = not prefer_v3
                            logger.info(f"Переключаю схему подписи лимитной продажи на v3={prefer_v3}...")
                            continue
                        break
                    except Exception as e_sub:
                        logger.info(f"Попытка продажи ({o_type}, v3={use_v3}) завершилась: {e_sub}")
                        last_sub_err = e_sub
                        if use_v3 == prefer_v3 and _is_exchange_version_hash_mismatch(e_sub):
                            prefer_v3 = not prefer_v3
                            logger.info(f"Переключаю схему подписи лимитной продажи на v3={prefer_v3}...")
                            continue
                        break
        else:
            return False, f"Объем остатка ({shares:.2f} шт.) ниже лимита биржи (минимум 5 шт.). Продажа микро-остатка доступна через веб-интерфейс Polymarket", {}

        return False, f"Биржа отклонила сделку ({last_sub_err or 'нет ликвидности'})", {}

    except Exception as e:
        logger.error(f"Критическая ошибка исполнения автопродажи: {e}", exc_info=True)
        return False, f"Исключение при продаже: {str(e)}", {}


def execute_market_buy(
    raw_key: str,
    token_id: str,
    amount_usd: float = 1.08,
    max_price: float = 0.50,
    proxy_address: str = "",
    signature_type: int = 3,
) -> Tuple[bool, str, Dict[str, Any]]:
    """
    Выполняет покупку исхода на Polymarket CLOB V2.
    Учитывает:
    - Минимальный размер ордера на Polymarket ($1.00 - $1.05), по умолчанию $1.08.
    - Ограничение максимальной цены входа (max_price), чтобы не покупать перегретые токены.
    - signatureType: 3 (Polymarket Deposit Wallet Flow / POLY_1271)
    - Возвращает (успех, order_id_или_ошибка, детали).
    """
    ensure_clob_proxy()
    if not token_id:
        return False, "Не указан token_id для покупки", {}

    if amount_usd < 1.00:
        return False, f"Сумма покупки (${amount_usd:.2f}) ниже минимального порога Polymarket ($1.00)", {}

    try:
        key = clean_private_key(raw_key)
        signer_acc = Account.from_key(key)
        signer_addr = signer_acc.address

        if not proxy_address:
            proxy_address = resolve_polymarket_proxy(signer_addr) or ""

        if proxy_address and proxy_address.lower() != signer_addr.lower():
            # На Polymarket для прокси/депозитных кошельков требуется signature_type = 3 (POLY_1271 - deposit wallet flow)
            sig_type = signature_type if signature_type in (2, 3) else 3
            funder_addr = proxy_address
        else:
            sig_type = 0
            funder_addr = signer_addr

        client = ClobClient(
            host=POLYMARKET_CLOB_HOST,
            key=key,
            chain_id=POLYGON_CHAIN_ID,
            signature_type=sig_type,
            funder=funder_addr,
        )
        _derive_and_set_api_creds(client)

        try:
            tick_size = float(client.get_tick_size(token_id))
        except Exception:
            tick_size = 0.01

        safe_max_price = _snap_price_down(min(max(float(max_price), tick_size), 0.99), tick_size)

        shares = round(amount_usd / safe_max_price, 2)
        if shares <= 0:
            return False, f"Некорректный расчет объема: {shares}", {}

        # 1. Проверка стакана и ограничение цены жестким потолком safe_max_price
        target_market_price = safe_max_price
        try:
            calc_p = client.calculate_market_price(token_id, "BUY", round(amount_usd, 2), OrderType.FOK)
            if calc_p and float(calc_p) > safe_max_price + 1e-9:
                return (
                    False,
                    f"Цена в стакане ({float(calc_p) * 100:.0f}¢) выше лимита входа ({safe_max_price * 100:.0f}¢)",
                    {},
                )
        except Exception as e_calc:
            logger.debug(f"Динамический расчет рыночной цены покупки: {e_calc}")

        # Все новые рынки Polymarket (Protocol V2) подписываются через position_id (Exchange V3).
        # Если рынок старого образца (Exchange V2), автоматически откатываемся на token_id.
        prefer_v3 = True
        last_sub_err: Any = None

        # Пробуем рыночное исполнение FOK, затем FAK со скользящим спредом
        for m_type in (OrderType.FOK, OrderType.FAK):
            for use_v3 in (prefer_v3, not prefer_v3):
                try:
                    id_kwargs = {"position_id": token_id} if use_v3 else {"token_id": token_id}
                    market_args = MarketOrderArgs(
                        **id_kwargs,
                        amount=round(amount_usd, 2),
                        side="BUY",
                        price=target_market_price,
                        order_type=m_type,
                    )
                    signed_order = client.create_market_order(market_args)
                    resp = client.post_order(signed_order, m_type)
                    if _is_clob_order_success(resp):
                        order_id = str(resp.get("orderID", "OK"))
                        return True, order_id, resp
                    err_msg = _extract_clob_error(resp)
                    last_sub_err = err_msg
                    logger.info(f"MarketOrder ({m_type}, v3={use_v3}) на покупку отклонен: {err_msg}")
                    if use_v3 == prefer_v3 and _is_exchange_version_hash_mismatch(err_msg):
                        prefer_v3 = not prefer_v3
                        logger.info(f"Переключаю схему подписи покупки на v3={prefer_v3}...")
                        continue
                    break
                except Exception as e_mkt:
                    logger.info(f"MarketOrder ({m_type}, v3={use_v3}) на покупку не сработал: {e_mkt}")
                    last_sub_err = e_mkt
                    if use_v3 == prefer_v3 and _is_exchange_version_hash_mismatch(e_mkt):
                        prefer_v3 = not prefer_v3
                        logger.info(f"Переключаю схему подписи покупки на v3={prefer_v3}...")
                        continue
                    break

        # 2. Немедленный лимитный ордер FAK (без GTC, чтобы не записывать в БД неисполненный ордер)
        # ВАЖНО: Биржа Polymarket строго требует минимум 5 контрактов (Size >= 5) для лимитных ордеров!
        if shares >= 5.0:
            for o_type in (OrderType.FAK,):
                for use_v3 in (prefer_v3, not prefer_v3):
                    try:
                        id_kwargs = {"position_id": token_id} if use_v3 else {"token_id": token_id}
                        order_args = OrderArgs(
                            **id_kwargs,
                            price=safe_max_price,
                            size=shares,
                            side="BUY",
                        )
                        resp2 = client.create_and_post_order(order_args, order_type=o_type)
                        if _is_clob_order_success(resp2):
                            order_id = str(resp2.get("orderID", "OK"))
                            return True, order_id, resp2
                        err_msg2 = _extract_clob_error(resp2)
                        last_sub_err = err_msg2
                        logger.info(f"Попытка покупки ({o_type}, v3={use_v3}) отклонена: {err_msg2}")
                        if use_v3 == prefer_v3 and _is_exchange_version_hash_mismatch(err_msg2):
                            prefer_v3 = not prefer_v3
                            logger.info(f"Переключаю схему подписи лимитной покупки на v3={prefer_v3}...")
                            continue
                        break
                    except Exception as e_sub:
                        logger.info(f"Попытка покупки ({o_type}, v3={use_v3}) завершилась: {e_sub}")
                        last_sub_err = e_sub
                        if use_v3 == prefer_v3 and _is_exchange_version_hash_mismatch(e_sub):
                            prefer_v3 = not prefer_v3
                            logger.info(f"Переключаю схему подписи лимитной покупки на v3={prefer_v3}...")
                            continue
                        break
        else:
            min_req_usd = round(5.0 * safe_max_price, 2)
            return False, f"Объем ордера ({shares:.2f} шт.) ниже биржевого минимума Polymarket (нужно от 5 шт.). Для покупки по цене {safe_max_price*100:.0f}¢ требуется баланс от ${min_req_usd:.2f} USDC", {}

        return False, f"Биржа отклонила покупку ({last_sub_err or 'нет ликвидности'})", {}

    except Exception as e:
        logger.error(f"Критическая ошибка исполнения автопокупки: {e}", exc_info=True)
        return False, f"Исключение при покупке: {str(e)}", {}

