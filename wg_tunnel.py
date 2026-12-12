"""
Лёгкий userspace WireGuard-туннель (wireproxy) для обхода геоблока Polymarket на Render.
Запускается только при наличии переменной окружения WG_CONFIG (текст .conf или base64).
"""

import atexit
import base64
import io
import logging
import os
import pathlib
import platform
import re
import socket
import subprocess
import tarfile
import tempfile
import time
from typing import Optional

logger = logging.getLogger("WgTunnel")

WIREPROXY_VERSION = "v1.1.3"
_BASE_URL = f"https://github.com/windtf/wireproxy/releases/download/{WIREPROXY_VERSION}"
_DEFAULT_PORT = 10808

_WG_PROC: Optional[subprocess.Popen] = None
_ACTIVE_PROXY_URL: str = ""


def _decode_wg_config(raw: str) -> str:
    """Декодирует WG_CONFIG из обычного текста, экранированных \\n или base64."""
    text = (raw or "").strip()
    if not text:
        return ""
    if "[Interface]" not in text:
        if "\\n" in text:
            unescaped = text.replace("\\r\\n", "\n").replace("\\n", "\n").strip()
            if "[Interface]" in unescaped:
                text = unescaped
        if "[Interface]" not in text:
            try:
                decoded = base64.b64decode(text).decode("utf-8", errors="replace").strip()
                if "[Interface]" in decoded:
                    text = decoded
            except Exception:
                pass
    if "[Interface]" not in text or "[Peer]" not in text:
        return ""

    # Заменяем внутренний DNS туннеля на 1.1.1.1, чтобы не ловить таймауты на холодном старте
    lines = []
    for line in text.splitlines():
        if re.match(r"^\s*DNS\s*=", line, flags=re.IGNORECASE):
            lines.append("DNS = 1.1.1.1")
        else:
            lines.append(line)
    normalized = "\n".join(lines).strip()
    if "[Socks5]" not in normalized:
        normalized += f"\n\n[Socks5]\nBindAddress = 127.0.0.1:{_DEFAULT_PORT}\n"
    return normalized


def _is_port_open(host: str, port: int, timeout: float = 0.5) -> bool:
    """Проверяет, слушает ли локальный порт SOCKS5."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _ensure_wireproxy_binary(cache_dir: pathlib.Path) -> pathlib.Path:
    """Скачивает бинарник wireproxy для текущей ОС, если его ещё нет в кэше."""
    sys_name = platform.system().lower()
    is_win = sys_name == "windows"
    bin_name = "wireproxy.exe" if is_win else "wireproxy"
    bin_path = cache_dir / bin_name
    if bin_path.exists() and bin_path.stat().st_size > 100_000:
        return bin_path

    asset = "wireproxy_windows_amd64.tar.gz" if is_win else "wireproxy_linux_amd64.tar.gz"
    url = f"{_BASE_URL}/{asset}"
    cache_dir.mkdir(parents=True, exist_ok=True)

    import httpx

    logger.info(f"Скачиваю wireproxy ({asset})...")
    resp = httpx.get(url, follow_redirects=True, timeout=30.0)
    resp.raise_for_status()
    with tarfile.open(fileobj=io.BytesIO(resp.content), mode="r:gz") as tf:
        tf.extractall(cache_dir)

    if not is_win and bin_path.exists():
        os.chmod(bin_path, 0o755)
    return bin_path


def stop_wg_tunnel() -> None:
    """Останавливает дочерний процесс wireproxy при завершении приложения."""
    global _WG_PROC, _ACTIVE_PROXY_URL
    if _WG_PROC is not None:
        try:
            _WG_PROC.terminate()
            _WG_PROC.wait(timeout=3)
        except Exception:
            try:
                _WG_PROC.kill()
            except Exception:
                pass
        _WG_PROC = None
    _ACTIVE_PROXY_URL = ""


atexit.register(stop_wg_tunnel)


def ensure_wg_socks_proxy() -> str:
    """
    Запускает локальный SOCKS5-прокси поверх WireGuard, если задан WG_CONFIG.
    Возвращает URL прокси (например, socks5h://127.0.0.1:10808) или пустую строку.
    """
    global _WG_PROC, _ACTIVE_PROXY_URL

    raw_cfg = os.getenv("WG_CONFIG", "").strip()
    if not raw_cfg:
        return ""

    if _ACTIVE_PROXY_URL and _is_port_open("127.0.0.1", _DEFAULT_PORT):
        return _ACTIVE_PROXY_URL

    cfg_text = _decode_wg_config(raw_cfg)
    if not cfg_text:
        logger.error("WG_CONFIG задан, но не удалось распознать валидный формат WireGuard (.conf или base64).")
        return ""

    try:
        cache_dir = pathlib.Path(tempfile.gettempdir()) / "weather_bot_wg"
        cache_dir.mkdir(parents=True, exist_ok=True)
        bin_path = _ensure_wireproxy_binary(cache_dir)
        conf_path = cache_dir / "wg_tunnel.conf"
        conf_path.write_text(cfg_text, encoding="utf-8")

        if _WG_PROC is None or _WG_PROC.poll() is not None:
            _WG_PROC = subprocess.Popen(
                [str(bin_path), "-c", str(conf_path)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            if _is_port_open("127.0.0.1", _DEFAULT_PORT, timeout=0.3):
                _ACTIVE_PROXY_URL = f"socks5h://127.0.0.1:{_DEFAULT_PORT}"
                logger.info(f"WireGuard-туннель успешно поднят: {_ACTIVE_PROXY_URL}")
                return _ACTIVE_PROXY_URL
            if _WG_PROC.poll() is not None:
                logger.error(f"wireproxy завершился с кодом {_WG_PROC.returncode}")
                return ""
            time.sleep(0.2)

        logger.error("Таймаут ожидания локального SOCKS5-порта WireGuard.")
        stop_wg_tunnel()
        return ""
    except Exception as e:
        logger.error(f"Ошибка запуска WireGuard-туннеля: {e}")
        return ""
