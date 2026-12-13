import re
import requests
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, Any, List, Optional
from datetime import datetime, timezone

NOAA_METAR_URL = "https://aviationweather.gov/api/data/metar"
NOAA_TAF_URL = "https://aviationweather.gov/api/data/taf"
NOAA_TGFTP_METAR_URL = "https://tgftp.nws.noaa.gov/data/observations/metar/stations/{icao}.TXT"
REQUEST_TIMEOUT = 6  # Оптимизированный таймаут для быстрого ответа
TGFTP_TIMEOUT = 4    # Быстрый таймаут для первичного текстового сервера NOAA TGFTP
MAX_RETRIES = 1      # 1 повторная попытка при сбоях (всего 2 попытки)
RETRY_DELAY = 0.5    # Пауза 500мс между попытками


def _parse_utc_epoch(iso_str: Optional[str]) -> float:
    """Преобразует ISO UTC строку в Unix timestamp (0.0 при ошибке)."""
    if not iso_str:
        return 0.0
    try:
        dt = datetime.fromisoformat(str(iso_str).strip().replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc).timestamp()
    except Exception:
        return 0.0


def _compute_metar_lag_sec(obs_time_utc: Optional[str]) -> Optional[float]:
    """Вычисляет задержку (в секундах) между временем выпуска METAR и текущим моментом."""
    epoch = _parse_utc_epoch(obs_time_utc)
    if epoch <= 0.0:
        return None
    return round(max(0.0, time.time() - epoch), 1)


def _parse_tgftp_metar(text: str, icao_code: str) -> Optional[Dict[str, Any]]:
    """
    Парсит 2-строчный ответ первичного сервера NOAA TGFTP:
      Строка 1: '2026/12/13 02:20' (UTC)
      Строка 2: 'EGLC 130220Z AUTO 25010KT ... 11/10 Q1013 ...'
    """
    if not text:
        return None
    lines = [ln.strip() for ln in text.strip().splitlines() if ln.strip()]
    if len(lines) < 2:
        return None

    date_line, raw_line = lines[0], lines[1]
    obs_time_utc: Optional[str] = None
    try:
        dt = datetime.strptime(date_line, "%Y/%m/%d %H:%M").replace(tzinfo=timezone.utc)
        obs_time_utc = dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        return None

    # Температура и точка росы: сначала ищем высокоточную группу RMK T02330144 (0.1°C)
    temp_c: Optional[float] = None
    dewpoint_c: Optional[float] = None
    m_rmk = re.search(r"\bT([01])(\d{3})([01])(\d{3})\b", raw_line)
    if m_rmk:
        t_sign = -1.0 if m_rmk.group(1) == "1" else 1.0
        d_sign = -1.0 if m_rmk.group(3) == "1" else 1.0
        temp_c = round(t_sign * int(m_rmk.group(2)) / 10.0, 1)
        dewpoint_c = round(d_sign * int(m_rmk.group(4)) / 10.0, 1)
    else:
        m_td = re.search(r"\b(M?\d{2})/(M?\d{2})\b", raw_line)
        if m_td:
            t_raw, d_raw = m_td.group(1), m_td.group(2)
            temp_c = float(-int(t_raw[1:]) if t_raw.startswith("M") else int(t_raw))
            dewpoint_c = float(-int(d_raw[1:]) if d_raw.startswith("M") else int(d_raw))

    wind_dir: Optional[Any] = None
    wind_spd: Optional[int] = None
    m_wind = re.search(r"\b(\d{3}|VRB)(\d{2,3})(?:G\d{2,3})?KT\b", raw_line)
    if m_wind:
        wind_dir = "VRB" if m_wind.group(1) == "VRB" else int(m_wind.group(1))
        wind_spd = int(m_wind.group(2))

    raw_full = raw_line if raw_line.startswith(("METAR ", "SPECI ")) else f"METAR {raw_line}"
    return {
        "available": True,
        "error": None,
        "raw": raw_full,
        "observation_time_utc": obs_time_utc,
        "temp_c": temp_c,
        "dewpoint_c": dewpoint_c,
        "wind_dir_degrees": wind_dir,
        "wind_speed_kts": wind_spd,
        "source": "tgftp",
        "metar_lag_sec": _compute_metar_lag_sec(obs_time_utc),
    }


def get_metar_tgftp(icao_code: str) -> Optional[Dict[str, Any]]:
    """Быстрый прямой запрос METAR с первичного текстового сервера NOAA TGFTP."""
    cleaned = (icao_code or "").strip().upper()
    if not cleaned:
        return None
    url = NOAA_TGFTP_METAR_URL.format(icao=cleaned)
    try:
        resp = requests.get(url, timeout=TGFTP_TIMEOUT)
        if resp.status_code != 200:
            return None
        return _parse_tgftp_metar(resp.text, cleaned)
    except Exception:
        return None


def _format_utc_timestamp(timestamp_val: Optional[Any]) -> Optional[str]:
    """Вспомогательная функция для безопасного приведения меток времени к UTC ISO 8601."""
    if not timestamp_val:
        return None
    try:
        if isinstance(timestamp_val, (int, float)):
            dt = datetime.fromtimestamp(timestamp_val, tz=timezone.utc)
            return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        elif isinstance(timestamp_val, str):
            clean_str = timestamp_val.strip()
            if clean_str.endswith("Z"):
                return clean_str
            dt = datetime.fromisoformat(clean_str.replace("Z", "+00:00"))
            return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        return str(timestamp_val)
    return None


def _fetch_with_retry(url: str) -> tuple[Optional[requests.Response], Optional[str]]:
    """
    Вспомогательная функция выполняет HTTP GET запрос с retry-механикой
    для временных Timeout и HTTP 5xx ошибок.
    """
    last_error = None
    for attempt in range(1 + MAX_RETRIES):
        try:
            response = requests.get(url, timeout=REQUEST_TIMEOUT)
            
            # Если 5xx серверная ошибка — пробуем еще раз
            if 500 <= response.status_code < 600:
                last_error = f"NOAA HTTP Error {response.status_code}"
                if attempt < MAX_RETRIES:
                    time.sleep(RETRY_DELAY)
                    continue
            
            return response, None

        except requests.exceptions.Timeout:
            last_error = "NOAA Request Timeout (10s limit exceeded)"
            if attempt < MAX_RETRIES:
                time.sleep(RETRY_DELAY)
                continue
        except Exception as e:
            return None, f"Unexpected error: {str(e)}"

    return None, last_error


def get_metar(icao_code: str) -> Dict[str, Any]:
    """
    Запрашивает METAR данные с сервера NOAA для указанного ICAO кода.
    Использует retry-механику при сбоях.
    """
    url = f"{NOAA_METAR_URL}?ids={icao_code}&format=json"
    response, error = _fetch_with_retry(url)

    if error:
        return {
            "available": False,
            "error": error,
            "raw": None,
            "observation_time_utc": None,
            "temp_c": None,
            "dewpoint_c": None,
            "wind_dir_degrees": None,
            "wind_speed_kts": None
        }

    if response is None:
        return {
            "available": False,
            "error": "No response from NOAA",
            "raw": None,
            "observation_time_utc": None,
            "temp_c": None,
            "dewpoint_c": None,
            "wind_dir_degrees": None,
            "wind_speed_kts": None
        }

    # HTTP 204 означает, что сервер штатно обработал запрос, но данных по ICAO нет
    if response.status_code == 204:
        return {
            "available": False,
            "error": "No METAR data found for given ICAO",
            "raw": None,
            "observation_time_utc": None,
            "temp_c": None,
            "dewpoint_c": None,
            "wind_dir_degrees": None,
            "wind_speed_kts": None
        }

    if response.status_code != 200:
        return {
            "available": False,
            "error": f"NOAA HTTP Error {response.status_code}",
            "raw": None,
            "observation_time_utc": None,
            "temp_c": None,
            "dewpoint_c": None,
            "wind_dir_degrees": None,
            "wind_speed_kts": None
        }

    data = response.json()
    if not data or not isinstance(data, list):
        return {
            "available": False,
            "error": "No METAR data found for given ICAO",
            "raw": None,
            "observation_time_utc": None,
            "temp_c": None,
            "dewpoint_c": None,
            "wind_dir_degrees": None,
            "wind_speed_kts": None
        }

    metar_item = data[0]
    
    # Приоритет: obsTime (точный момент наблюдения) -> reportTime (fallback)
    obs_time_raw = metar_item.get("obsTime") or metar_item.get("reportTime")
    obs_time_utc = _format_utc_timestamp(obs_time_raw)

    return {
        "available": True,
        "error": None,
        "raw": metar_item.get("rawOb", ""),
        "observation_time_utc": obs_time_utc,
        "temp_c": metar_item.get("temp"),
        "dewpoint_c": metar_item.get("dewp"),
        "wind_dir_degrees": metar_item.get("wdir"),
        "wind_speed_kts": metar_item.get("wspd"),
        "source": "awc",
        "metar_lag_sec": _compute_metar_lag_sec(obs_time_utc),
    }


def get_metar_fastest(icao_code: str) -> Dict[str, Any]:
    """
    Параллельно запрашивает METAR из двух источников (AWC JSON и первичный NOAA TGFTP)
    и возвращает самую свежую сводку по времени наблюдения (obsTime).
    """
    cleaned = (icao_code or "").strip().upper()
    pool = ThreadPoolExecutor(max_workers=2)
    try:
        f_awc = pool.submit(get_metar, cleaned)
        f_tg = pool.submit(get_metar_tgftp, cleaned)
        try:
            awc_res = f_awc.result(timeout=8.0)
        except Exception as e:
            awc_res = {"available": False, "error": str(e), "raw": None, "observation_time_utc": None, "temp_c": None}
        try:
            tg_res = f_tg.result(timeout=5.0)
        except Exception:
            tg_res = None
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    if tg_res and tg_res.get("available"):
        if not (awc_res and awc_res.get("available")):
            return tg_res
        tg_ts = _parse_utc_epoch(tg_res.get("observation_time_utc"))
        awc_ts = _parse_utc_epoch(awc_res.get("observation_time_utc"))
        # Если первичный TGFTP строго свежее — берём его (даже на 1 минуту раньше!)
        if tg_ts > awc_ts:
            return tg_res
    return awc_res


def get_metar_batch(icao_codes: List[str], race_tgftp: bool = False) -> Dict[str, Dict[str, Any]]:
    """
    Получает свежие METAR-сводки сразу по списку станций одним пакетным HTTP-запросом к AWC.
    При race_tgftp=True дополнительно параллельно сверяет первичный NOAA TGFTP и оставляет
    самую свежую версию для каждой станции.
    """
    cleaned = [c.strip().upper() for c in (icao_codes or []) if c and c.strip()]
    if not cleaned:
        return {}

    results: Dict[str, Dict[str, Any]] = {}
    url = f"{NOAA_METAR_URL}?ids={','.join(cleaned)}&format=json"
    try:
        resp = requests.get(url, timeout=REQUEST_TIMEOUT)
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, list):
                for item in data:
                    icao = str(item.get("icaoId") or "").strip().upper()
                    if not icao:
                        continue
                    obs_raw = item.get("obsTime") or item.get("reportTime")
                    obs_utc = _format_utc_timestamp(obs_raw)
                    cand = {
                        "available": True,
                        "error": None,
                        "raw": item.get("rawOb", ""),
                        "observation_time_utc": obs_utc,
                        "temp_c": item.get("temp"),
                        "dewpoint_c": item.get("dewp"),
                        "wind_dir_degrees": item.get("wdir"),
                        "wind_speed_kts": item.get("wspd"),
                        "source": "awc",
                        "metar_lag_sec": _compute_metar_lag_sec(obs_utc),
                    }
                    prev = results.get(icao)
                    if not prev or _parse_utc_epoch(obs_utc) >= _parse_utc_epoch(prev.get("observation_time_utc")):
                        results[icao] = cand
    except Exception:
        pass

    if race_tgftp:
        pool = ThreadPoolExecutor(max_workers=min(8, len(cleaned)))
        try:
            futures = {icao: pool.submit(get_metar_tgftp, icao) for icao in cleaned}
            for icao, fut in futures.items():
                try:
                    tg_res = fut.result(timeout=4.5)
                except Exception:
                    tg_res = None
                if tg_res and tg_res.get("available"):
                    prev = results.get(icao)
                    if not prev or _parse_utc_epoch(tg_res.get("observation_time_utc")) > _parse_utc_epoch(
                        prev.get("observation_time_utc")
                    ):
                        results[icao] = tg_res
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    return results


def get_taf(icao_code: str) -> Dict[str, Any]:
    """
    Запрашивает RAW TAF и базовые временные метки с сервера NOAA.
    Использует retry-механику при сбоях.
    """
    url = f"{NOAA_TAF_URL}?ids={icao_code}&format=json"
    response, error = _fetch_with_retry(url)

    if error:
        return {
            "available": False,
            "error": error,
            "raw": None,
            "issue_time_utc": None,
            "valid_from_utc": None,
            "valid_to_utc": None
        }

    if response is None:
        return {
            "available": False,
            "error": "No response from NOAA",
            "raw": None,
            "issue_time_utc": None,
            "valid_from_utc": None,
            "valid_to_utc": None
        }

    # HTTP 204 означает, что TAF для данного ICAO отсутствует
    if response.status_code == 204:
        return {
            "available": False,
            "error": "No TAF data found for given ICAO",
            "raw": None,
            "issue_time_utc": None,
            "valid_from_utc": None,
            "valid_to_utc": None
        }

    if response.status_code != 200:
        return {
            "available": False,
            "error": f"NOAA HTTP Error {response.status_code}",
            "raw": None,
            "issue_time_utc": None,
            "valid_from_utc": None,
            "valid_to_utc": None
        }

    data = response.json()
    if not data or not isinstance(data, list):
        return {
            "available": False,
            "error": "No TAF data found for given ICAO",
            "raw": None,
            "issue_time_utc": None,
            "valid_from_utc": None,
            "valid_to_utc": None
        }

    taf_item = data[0]

    return {
        "available": True,
        "error": None,
        "raw": taf_item.get("rawTAF", ""),
        "issue_time_utc": _format_utc_timestamp(taf_item.get("issueTime")),
        "valid_from_utc": _format_utc_timestamp(taf_item.get("validTimeFrom")),
        "valid_to_utc": _format_utc_timestamp(taf_item.get("validTimeTo"))
    }


def get_noaa_package(icao_code: str) -> Dict[str, Any]:
    """Объединенная функция для параллельного получения пакета METAR + TAF по ICAO."""
    cleaned_icao = icao_code.strip().upper() if icao_code else ""
    pool = ThreadPoolExecutor(max_workers=2)
    try:
        metar_future = pool.submit(get_metar_fastest, cleaned_icao)
        taf_future = pool.submit(get_taf, cleaned_icao)
        try:
            metar_data = metar_future.result(timeout=10.0)
        except Exception as e:
            metar_data = {"available": False, "error": str(e), "raw": None, "temp_c": None}
        try:
            taf_data = taf_future.result(timeout=10.0)
        except Exception as e:
            taf_data = {"available": False, "error": str(e), "raw": None}
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return {
        "icao": cleaned_icao,
        "metar": metar_data,
        "taf": taf_data,
    }


if __name__ == "__main__":
    import json
    
    test_codes = ["KJFK", "UHHH", "XXXX"]
    print("=== ЗАПУСК ТЕСТОВ NOAA SERVICE (С RETRY) ===\n")
    
    for code in test_codes:
        result = get_noaa_package(code)
        print(f"--- Результат для {code} ---")
        print(json.dumps(result, indent=2, ensure_ascii=False))
        print("\n" + "="*50 + "\n")