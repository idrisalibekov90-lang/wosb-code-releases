# -*- coding: utf-8 -*-
"""Автоматическое обновление WOSB Code Desktop (гибрид P2P + HTTPS).

Схема:
  1. Проверка манифеста (version / sha256 / size / magnet / direct_url)
     через 10 секунд после старта и далее каждые 2 часа (настраивается).
  2. P2P-этап: libtorrent -> aria2c -> встроенный WebSeed-загрузчик (ws= из
     magnet). Watchdog следит за скоростью: если за 15 секунд P2P не стартовал
     или не набрал скорость, загрузка отменяется и включается HTTPS-фолбэк.
  3. HTTPS-фолбэк: потоковая загрузка по direct_url с докачкой (Range) в
     %TEMP%\\wosb_updates\\<file>.http.part.
  4. Обязательная проверка SHA-256. При несовпадении файл удаляется, а
     обновление прерывается (защита от битых/подменённых P2P-чанков).
  5. Фоновое сидирование проверенного установщика, пока открыт WOSB Code.
"""

import errno
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.parse
from pathlib import Path

import requests

DEFAULT_MANIFEST_URL = "https://ai.wosb-chat.us.ci/static/downloads/wosb-code-latest.json"

# Резервное зеркало манифеста и торрента: raw-файлы ПУБЛИЧНОГО репозитория релизов
# (idrisalibekov90-lang/wosb-code-releases). raw.githubusercontent приватного rkf без
# токена отдаёт 404 — зеркало обязано жить в публичном репозитории.
# Используется автоматически, если основной сайт (ai.wosb-chat.us.ci) не отвечает
# из-за сбоя DNS (NameResolutionError), таймаута, сброса соединения или HTTP 5xx.
GITHUB_RAW_OWNER = "idrisalibekov90-lang"
GITHUB_RAW_REPO = "wosb-code-releases"
GITHUB_RAW_BRANCH = "main"
GITHUB_RAW_BASE = (
    f"https://raw.githubusercontent.com/{GITHUB_RAW_OWNER}/{GITHUB_RAW_REPO}"
    f"/{GITHUB_RAW_BRANCH}"
)
FALLBACK_MANIFEST_URLS = [
    DEFAULT_MANIFEST_URL,
    f"{GITHUB_RAW_BASE}/wosb-code-latest.json",
    f"{GITHUB_RAW_BASE}/releases/wosb-code-latest.json",
]
FALLBACK_TORRENT_NAMES = ("wosb-code-latest.torrent",)
DEFAULT_VERSION = "0.1.0"
CONFIG_PATH = Path.home() / ".wosb_universal_cli.json"

# Таймаут старта/скорости P2P (сек), минимальная средняя скорость (байт/сек)
# и минимальный объём, который должен быть скачан за это время.
DEFAULT_P2P_TIMEOUT = 15.0
DEFAULT_P2P_MIN_SPEED = 20 * 1024
DEFAULT_P2P_MIN_BYTES = 32 * 1024
DEFAULT_INITIAL_DELAY = 10.0
DEFAULT_INTERVAL = 2 * 60 * 60  # 2 часа

# Зеркало сайта: резерв при сбое DNS основного хоста манифеста/установщика.
SITE_DOWNLOADS = "https://ai.wosb-chat.us.ci/static/downloads"

STATUS_IDLE = "idle"
STATUS_CHECKING = "checking"
STATUS_P2P = "downloading_p2p"
STATUS_HTTP = "downloading_http"
STATUS_READY = "ready"
STATUS_ERROR = "error"

# Сообщения для статуса idle (не являются ошибкой).
MSG_NO_UPDATES = "Обновлений пока нет"
MSG_UP_TO_DATE = "Установлена последняя версия"


# ----------------------------------------------------------------------
# Вспомогательные функции
# ----------------------------------------------------------------------
def parse_version(value):
    parts = re.findall(r"\d+", str(value or ""))
    return tuple(int(x) for x in parts[:4]) if parts else (0,)


def is_newer_version(candidate, current):
    a = parse_version(candidate)
    b = parse_version(current)
    n = max(len(a), len(b))
    a = a + (0,) * (n - len(a))
    b = b + (0,) * (n - len(b))
    return a > b


def _candidate_package_paths():
    here = Path(__file__).resolve().parent  # desktop_app/backend
    cands = [here.parent / "package.json"]
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        cands += [
            exe_dir / "package.json",
            exe_dir.parent / "package.json",
            exe_dir.parent / "resources" / "app.asar.unpacked" / "package.json",
        ]
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            cands.append(Path(meipass) / "package.json")
    for parent in list(here.parents)[:4]:
        cands.append(parent / "package.json")
    return cands


def detect_current_version():
    for key in ("WOSB_APP_VERSION", "WOSB_DESKTOP_VERSION", "WOSB_VERSION"):
        val = str(os.environ.get(key) or "").strip()
        if val and re.search(r"\d", val):
            return val
    for path in _candidate_package_paths():
        try:
            if path.is_file():
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("version"):
                    return str(data["version"]).strip()
        except Exception:
            continue
    return DEFAULT_VERSION


def read_config_file():
    try:
        if CONFIG_PATH.exists():
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def parse_magnet_webseeds(magnet):
    """Вернуть список WebSeed-URL (ws=) из magnet-ссылки."""
    if not magnet:
        return []
    try:
        query = urllib.parse.urlparse(str(magnet)).query
        params = urllib.parse.parse_qs(query)
        urls = []
        for url in params.get("ws") or []:
            url = str(url).strip()
            if url.startswith(("http://", "https://")) and url not in urls:
                urls.append(url)
        return urls
    except Exception:
        return []


def _env_float(name, default):
    try:
        raw = os.environ.get(name)
        if raw is not None and str(raw).strip() != "":
            return float(raw)
    except (TypeError, ValueError):
        pass
    return float(default)


def _norm_manifest(data):
    if not isinstance(data, dict):
        raise ValueError("Некорректный формат манифеста")
    version = str(data.get("version") or "").strip()
    if not version:
        raise ValueError("В манифесте не указана версия")
    sha = str(data.get("sha256") or "").strip().lower()
    direct = str(data.get("direct_url") or "").strip()
    magnet = str(data.get("magnet") or "").strip()
    notes = str(data.get("notes") or "")
    try:
        size = int(data.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    filename = str(data.get("filename") or "").strip()
    if not filename:
        filename = f"WOSB-Code-{version}-Setup.exe"
    filename = Path(filename).name
    direct_urls_in = data.get("direct_urls")
    direct_urls = []
    if isinstance(direct_urls_in, (list, tuple)):
        direct_urls = [str(u).strip() for u in direct_urls_in if str(u).strip()]
    if direct and direct not in direct_urls:
        direct_urls.insert(0, direct)
    site_mirror = f"{SITE_DOWNLOADS}/{filename}"
    if site_mirror not in direct_urls:
        direct_urls.append(site_mirror)
    return {
        "version": version,
        "sha256": sha,
        "size": size,
        "magnet": magnet,
        "direct_url": direct,
        "direct_urls": direct_urls,
        "notes": notes,
        "filename": filename,
    }


def _is_retryable_network_error(exc):
    """Сбой DNS (NameResolutionError), таймаут, сброс соединения, 5xx — пробуем следующее зеркало."""
    try:
        import requests.exceptions as rqexc
        import urllib3.exceptions as u3exc
    except Exception:
        rqexc = None
        u3exc = None
    name = type(exc).__name__
    if name in ("NameResolutionError", "ConnectTimeout", "ReadTimeout", "ConnectionError", "Timeout", "SSLError"):
        return True
    if rqexc and isinstance(exc, (rqexc.ConnectionError, rqexc.Timeout, rqexc.ConnectTimeout, rqexc.ReadTimeout)):
        return True
    if u3exc and isinstance(exc, getattr(u3exc, "NameResolutionError", None)):
        return True
    return False


def _is_server_error_status(status_code):
    try:
        return 500 <= int(status_code) < 600
    except Exception:
        return False


def fetch_text_with_fallback(urls, timeout=20, user_agent="WOSB-Code-Updater", version="0.1.0"):
    """Последовательно пробует URL из списка (основной + резервные зеркала).

    Возвращает (text, used_url, error). Если ВСЕ зеркала вернули 404 —
    text=None, error="" (это «манифеста ещё нет», не сетевой сбой).
    При сетевых ошибках/5xx молча переходим к следующему зеркалу.
    """
    last_err = ""
    all_404 = True
    for url in urls:
        if not url:
            continue
        try:
            resp = requests.get(
                url,
                timeout=timeout,
                headers={
                    "Cache-Control": "no-cache",
                    "User-Agent": f"{user_agent}/{version}",
                },
            )
            if resp.status_code == 404:
                last_err = f"HTTP 404: {url}"
                continue
            if _is_server_error_status(resp.status_code):
                last_err = f"HTTP {resp.status_code}: {url}"
                continue
            if resp.status_code != 200:
                last_err = f"HTTP {resp.status_code}: {url}"
                continue
            all_404 = False
            return resp.text, url, ""
        except Exception as exc:
            name = type(exc).__name__
            hint = ""
            if _is_retryable_network_error(exc):
                hint = " (сеть/DNS/таймаут — пробуем зеркало)"
            last_err = f"{name}: {url}{hint}"
            continue
    if all_404 and last_err == "":
        return None, "", ""
    return None, "", last_err


def _torrent_name_for(version, primary_url=""):
    primary = str(primary_url or "").strip()
    if primary.lower().endswith(".torrent"):
        return Path(primary).name
    return f"wosb-code-{version}.torrent"


def _safe_replace(src, dst, version=None, retries=15, delay=0.4):
    """Атомарная замена dst <- src с пережиданием сканирования Windows Defender (WinError 32).

    До `retries` попыток (до ~6 секунд): удалить устаревший dst, os.replace(src→dst).
    При PermissionError/OSError (winerror==32/EBUSY/EACCES) ждёт `delay` и повторяет.
    Если dst всё равно занят (например, его держит прошлый запущенный установщик),
    сохраняет файл под уникальным именем WOSB-Code-<version>-Setup-<timestamp>.exe.
    Возвращает (финальный_путь, примечание_или_None).
    """
    src_p = Path(src)
    dst_p = Path(dst)
    if not src_p.exists():
        return str(dst_p), f"исходный файл не существует: {src_p}"
    last_err = None
    for _ in range(max(1, int(retries))):
        try:
            if dst_p.exists():
                try:
                    dst_p.unlink()
                except PermissionError as exc:
                    last_err = exc
                    time.sleep(delay)
                    continue
                except OSError as exc:
                    if getattr(exc, "winerror", None) == 32 or exc.errno in (errno.EACCES, errno.EBUSY):
                        last_err = exc
                        time.sleep(delay)
                        continue
                    raise
            os.replace(str(src_p), str(dst_p))
            return str(dst_p), None
        except PermissionError as exc:
            last_err = exc
            time.sleep(delay)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 32 or exc.errno in (errno.EACCES, errno.EBUSY):
                last_err = exc
                time.sleep(delay)
            else:
                raise
    ts = int(time.time() * 1000)
    unique = dst_p.with_name(f"{dst_p.stem}-{ts}{dst_p.suffix}")
    try:
        if unique.exists():
            unique.unlink()
        os.replace(str(src_p), str(unique))
        return str(unique), f"целевой файл занят другим процессом, сохранено под уникальным именем: {unique.name}"
    except Exception as exc:
        return str(src_p), f"не удалось ни заменить, ни переименовать (WinError 32): {exc} | последний: {last_err}"


class UpdateManager:
    def __init__(self, config_getter=None, version=None):
        self._config_getter = config_getter or read_config_file
        self.lock = threading.RLock()
        self._download_lock = threading.Lock()
        self.current_version = str(version or detect_current_version())
        self.status = STATUS_IDLE
        self.available_version = None
        self.notes = ""
        self.manifest = None
        self.progress = 0.0
        self.downloaded = 0
        self.total = 0
        self.peers = 0
        self.engine = ""
        self.error = ""
        self.last_error = ""
        self.message = ""
        self.last_check = 0
        self.installer_path = ""
        self.sha256_verified = False
        self.seeding = False
        self.seed_engine = ""
        self.seed_peers = 0

        self.p2p_timeout = _env_float("WOSB_UPDATER_P2P_TIMEOUT", DEFAULT_P2P_TIMEOUT)
        self.p2p_min_speed = _env_float("WOSB_UPDATER_P2P_MIN_SPEED", DEFAULT_P2P_MIN_SPEED)
        self.p2p_min_bytes = _env_float("WOSB_UPDATER_P2P_MIN_BYTES", DEFAULT_P2P_MIN_BYTES)
        self.initial_delay = _env_float("WOSB_UPDATER_INITIAL_DELAY", DEFAULT_INITIAL_DELAY)
        self.interval = _env_float("WOSB_UPDATER_INTERVAL", DEFAULT_INTERVAL)

        self._check_thread = None
        self._download_thread = None
        self._scheduler_thread = None
        self._stop = threading.Event()
        self._p2p_cancel = threading.Event()
        self._p2p_proc = None
        self._seeding_proc = None
        self._seeding_session = None
        self._libtorrent_checked = None
        self._aria2c_checked = None
        self._aria2c_path = ""

    # ------------------------------------------------------------------
    # Конфигурация
    # ------------------------------------------------------------------
    def _cfg(self):
        try:
            cfg = self._config_getter()
            if isinstance(cfg, dict):
                return cfg
        except Exception:
            pass
        return {}

    def manifest_url(self):
        cfg = self._cfg()
        url = str(cfg.get("update_manifest_url") or "").strip()
        if not url:
            url = str(os.environ.get("WOSB_UPDATER_MANIFEST_URL") or "").strip()
        return url or DEFAULT_MANIFEST_URL

    def manifest_urls(self):
        """Цепочка проверки: основной URL из конфига/окружения + зеркало GitHub Raw."""
        urls = []
        primary = self.manifest_url()
        if primary:
            urls.append(primary)
        for fallback in FALLBACK_MANIFEST_URLS:
            if fallback and fallback not in urls:
                urls.append(fallback)
        return urls

    def torrent_urls(self, manifest=None):
        """Основной .torrent с сайта + резервные зеркала GitHub Raw (latest и версионированный)."""
        m = manifest if isinstance(manifest, dict) else (self.manifest or {})
        urls = []
        primary = str(m.get("torrent_url") or "").strip()
        if primary:
            urls.append(primary)
        version = str(m.get("version") or self.available_version or "latest")
        names = [f"wosb-code-{version}.torrent", "wosb-code-latest.torrent"]
        for name in names:
            u = f"{GITHUB_RAW_BASE}/releases/{name}"
            if u not in urls:
                urls.append(u)
        return urls

    def fetch_torrent_bytes(self, manifest=None, timeout=30):
        """Скачать .torrent: основной сайт, затем GitHub Raw (latest, потом версионированный)."""
        used = ""
        last_err = ""
        for url in self.torrent_urls(manifest):
            if not url:
                continue
            try:
                resp = requests.get(
                    url,
                    timeout=timeout,
                    headers={"User-Agent": f"WOSB-Code-Updater/{self.current_version}"},
                )
                if resp.status_code == 200:
                    return resp.content, url, ""
                if resp.status_code != 404:
                    last_err = f"HTTP {resp.status_code}: {url}"
                    continue
                last_err = f"HTTP 404: {url}"
            except Exception as exc:
                last_err = f"{type(exc).__name__}: {url}"
                continue
        return None, "", last_err or "Нет доступных зеркал .torrent"

    def _updates_dir(self):
        override = str(os.environ.get("WOSB_UPDATER_DIR") or "").strip()
        if override:
            return Path(override)
        return Path(tempfile.gettempdir()) / "wosb_updates"

    # ------------------------------------------------------------------
    # Доступность P2P-движков
    # ------------------------------------------------------------------
    def _has_libtorrent(self):
        if self._libtorrent_checked is None:
            try:
                import libtorrent  # noqa: F401
                self._libtorrent_checked = True
            except Exception:
                self._libtorrent_checked = False
        return bool(self._libtorrent_checked)

    def _find_aria2c(self):
        if self._aria2c_checked is None:
            path = shutil.which("aria2c") or shutil.which("aria2c.exe") or ""
            if not path:
                for cand in (
                    r"C:\Program Files\aria2\aria2c.exe",
                    r"C:\Program Files (x86)\aria2\aria2c.exe",
                    r"C:\aria2\aria2c.exe",
                ):
                    if os.path.isfile(cand):
                        path = cand
                        break
            self._aria2c_path = path or ""
            self._aria2c_checked = True
        return self._aria2c_path or ""

    def _p2p_engine_available(self, magnet=""):
        if self._has_libtorrent():
            return True
        if self._find_aria2c():
            return True
        return bool(parse_magnet_webseeds(magnet))

    # ------------------------------------------------------------------
    # Публичное состояние
    # ------------------------------------------------------------------
    def snapshot(self):
        with self.lock:
            self._refresh_seed_state()
            cfg = self._cfg()
            ready = (
                self.status == STATUS_READY
                and bool(self.installer_path)
                and Path(self.installer_path).is_file()
            )
            available = self.available_version
            return {
                "ok": True,
                "current_version": self.current_version,
                "version": self.current_version,
                "status": self.status,
                "stage": self.engine,
                "progress": int(max(0, min(100, round(self.progress)))),
                "available_version": available,
                "new_version": available,
                "update_available": bool(available and is_newer_version(available, self.current_version)),
                "notes": self.notes or "",
                "sha256": (self.manifest or {}).get("sha256", "") if self.manifest else "",
                "size": (self.manifest or {}).get("size", 0) if self.manifest else 0,
                "peers": int(self.peers),
                "p2p_peers": int(self.peers),
                "engine": self.engine or "",
                "downloaded": int(self.downloaded),
                "total": int(self.total),
                "error": self.error or "",
                "last_error": self.last_error or "",
                "message": self.message or "",
                "ready": bool(ready),
                "installer_path": self.installer_path if ready else "",
                "sha256_verified": bool(ready and self.sha256_verified),
                "seeding": bool(self.seeding),
                "seed_engine": self.seed_engine or "",
                "seed_peers": int(self.seed_peers),
                "auto_install_on_exit": bool(cfg.get("auto_install_on_exit", False)),
                "manifest_url": self.manifest_url(),
                "manifest_urls": self.manifest_urls(),
                "torrent_urls": self.torrent_urls(),
                "direct_urls": self._direct_url_candidates(self.manifest),
                "last_check": int(self.last_check or 0),
                "p2p_available": bool(self._p2p_engine_available((self.manifest or {}).get("magnet", ""))),
            }

    # ------------------------------------------------------------------
    # Планировщик: +10 сек после старта, затем каждые 2 часа
    # ------------------------------------------------------------------
    def start(self):
        with self.lock:
            if self._scheduler_thread and self._scheduler_thread.is_alive():
                return
            self._stop.clear()
            self._scheduler_thread = threading.Thread(
                target=self._scheduler_loop, name="wosb-updater-scheduler", daemon=True
            )
            self._scheduler_thread.start()

    def _scheduler_loop(self):
        if self._stop.wait(max(0.0, self.initial_delay)):
            return
        while not self._stop.is_set():
            try:
                self.request_check()
            except Exception:
                traceback.print_exc()
            if self._stop.wait(max(1.0, self.interval)):
                break

    def stop(self):
        self._stop.set()
        self._p2p_cancel.set()
        self._kill_p2p_proc()
        self._stop_seeding()

    # ------------------------------------------------------------------
    # Проверка обновлений
    # ------------------------------------------------------------------
    def request_check(self, force=False):
        with self.lock:
            if self._check_thread and self._check_thread.is_alive():
                return self.snapshot()
            if self._download_thread and self._download_thread.is_alive() and not force:
                return self.snapshot()
            if self.status == STATUS_READY and not force:
                return self.snapshot()
            self.status = STATUS_CHECKING
            self.error = ""
            self.message = ""
            self._check_thread = threading.Thread(
                target=self._check_worker, name="wosb-updater-check", daemon=True
            )
            self._check_thread.start()
        return self.snapshot()

    def _check_worker(self):
        urls = self.manifest_urls()
        manifest = None
        err = ""
        not_found = False
        text, used_url, fetch_err = fetch_text_with_fallback(
            urls, timeout=20, user_agent="WOSB-Code-Updater", version=self.current_version
        )
        if text is None and fetch_err == "":
            # Все зеркала вернули 404: манифеста релиза пока нет — это не ошибка сети.
            not_found = True
        elif text is None:
            err = f"Не удалось проверить обновления: {fetch_err}" if fetch_err else "Не удалось проверить обновления"
        else:
            try:
                manifest = _norm_manifest(json.loads(text))
            except Exception as exc:
                err = f"Некорректный манифест: {exc}"
        if used_url and urls and used_url != urls[0]:
            # Манифест получен с резервного зеркала (DNS/таймаут/5xx на основном сайте).
            try:
                with self.lock:
                    self.message = "Манифест получен с резервного зеркала GitHub"
                    self.last_error = ""
            except Exception:
                pass

        with self.lock:
            self.last_check = int(time.time())

        if not_found:
            with self.lock:
                self.manifest = None
                self.available_version = None
                self.notes = ""
                self.progress = 0.0
                self.downloaded = 0
                self.total = 0
                self.peers = 0
                self.engine = ""
                self.error = ""
                self.last_error = ""
                if self.status != STATUS_READY:
                    self.status = STATUS_IDLE
                self.message = MSG_NO_UPDATES
            return

        if err:
            self._fail(err)
            return

        with self.lock:
            if not is_newer_version(manifest.get("version"), self.current_version):
                # Уже на последней версии: пробуем сидировать локальный установщик.
                self.manifest = manifest
                self.notes = ""
                self.available_version = None
                self.status = STATUS_IDLE
                self.error = ""
                self.last_error = ""
                self.message = MSG_UP_TO_DATE
                self.progress = 0.0
                self.downloaded = 0
                self.total = 0
                self.peers = 0
                self.engine = ""
                self._maybe_seed_local_installer(manifest)
                return

            self.manifest = manifest
            self.notes = str(manifest.get("notes") or "")
            self.available_version = manifest.get("version")
            self.total = int(manifest.get("size") or 0)
            self.progress = 0.0
            self.downloaded = 0
            self.peers = 0
            self.error = ""
            self.message = ""
            self.sha256_verified = False
            self.installer_path = ""
            self._download_thread = threading.Thread(
                target=self._download_worker,
                args=(dict(manifest),),
                name="wosb-updater-download",
                daemon=True,
            )
            self._download_thread.start()

    # ------------------------------------------------------------------
    # Загрузка: P2P -> HTTPS -> SHA-256
    # ------------------------------------------------------------------
    def _download_worker(self, manifest):
        version = manifest["version"]
        if not self._download_lock.acquire(blocking=False):
            with self.lock:
                self.last_error = "Скачивание уже выполняется (второй запуск пропущен: автопроверка + ручная проверка)."
            return
        try:
            updates_dir = self._updates_dir()
            try:
                updates_dir.mkdir(parents=True, exist_ok=True)
            except Exception:
                pass
            target = updates_dir / manifest["filename"]
            expected_sha = str(manifest.get("sha256") or "").strip().lower()
            expected_size = int(manifest.get("size") or 0)

            try:
                if target.exists():
                    if len(expected_sha) == 64 and sha256_file(target).lower() == expected_sha:
                        self._mark_ready(target, manifest, engine="cached")
                        return
                    try:
                        target.unlink()
                    except Exception:
                        pass

                if len(expected_sha) != 64 or not re.fullmatch(r"[0-9a-f]{64}", expected_sha):
                    self._fail("В манифесте отсутствует корректный sha256 — обновление отклонено.")
                    return

                magnet = str(manifest.get("magnet") or "").strip()
                if magnet and self._p2p_engine_available(magnet):
                    with self.lock:
                        self.status = STATUS_P2P
                        self.engine = ""
                        self.progress = 0.0
                        self.downloaded = 0
                        self.total = expected_size
                        self.peers = 0
                        self.error = ""
                    try:
                        ok = self._download_p2p(manifest, target)
                    except Exception as exc:
                        traceback.print_exc()
                        ok = False
                        self.last_error = f"P2P: {exc}"
                    if ok:
                        if sha256_file(target).lower() != expected_sha:
                            self._safe_unlink(target)
                            self._fail("SHA-256 не совпадает после P2P-загрузки — файл удалён, обновление прервано.")
                            return
                        self._mark_ready(target, manifest, engine=self.engine or "p2p")
                        return
                    if self._stop.is_set():
                        return
                    self.last_error = self.last_error or "P2P не стартовал — переключаемся на HTTPS."
                    self._cleanup_p2p_partials(target)
                    self._safe_unlink(self._http_part_path(target))

                with self.lock:
                    self.status = STATUS_HTTP
                    self.engine = "http"
                    self.peers = 0
                    self.error = ""
                final = self._download_http(manifest, target)
                if isinstance(final, str):
                    actual = Path(final)
                else:
                    actual = target
                if not final:
                    return
                if sha256_file(actual).lower() != expected_sha:
                    self._safe_unlink(actual)
                    self._safe_unlink(self._http_part_path(target))
                    self._fail("SHA-256 не совпадает — файл удалён, обновление прервано.")
                    return
                self._mark_ready(actual, manifest, engine="http")
            except Exception as exc:
                traceback.print_exc()
                self._fail(f"Ошибка загрузки обновления: {exc}")
        finally:
            try:
                self._download_lock.release()
            except Exception:
                pass

    def _fail(self, message):
        with self.lock:
            # Обновление уже скачано и проверено (status == ready): неудачная
            # фоновая перепроверка сети не должна затирать готовый установщик
            # состоянием error.
            if self.status == STATUS_READY and self.installer_path:
                self.last_error = message
                self.message = "Обновление уже готово; сетевая перепроверка не удалась, установщик сохранён."
                return
            self.status = STATUS_ERROR
            self.error = message
            self.last_error = message
            self.message = ""
            self.peers = 0

    def _mark_ready(self, target, manifest, engine):
        with self.lock:
            self.status = STATUS_READY
            self.installer_path = str(target)
            self.progress = 100.0
            try:
                self.total = int(manifest.get("size") or target.stat().st_size)
                self.downloaded = int(target.stat().st_size)
            except Exception:
                pass
            self.peers = 0
            self.sha256_verified = True
            self.error = ""
            self.message = ""
            self.engine = engine
        try:
            self._start_seeding(manifest, target)
        except Exception:
            traceback.print_exc()

    def _http_part_path(self, target):
        return Path(str(target) + ".http.part")

    def _p2p_part_path(self, target):
        return Path(str(target) + ".p2p.part")

    def _safe_unlink(self, path):
        try:
            Path(path).unlink()
        except Exception:
            pass

    def _cleanup_p2p_partials(self, target):
        for p in (Path(target), Path(str(target) + ".aria2"), Path(str(target) + ".torrent"),
                  self._p2p_part_path(target), self._http_part_path(target)):
            self._safe_unlink(p)

    # ------------------------------------------------------------------
    # P2P-этап
    # ------------------------------------------------------------------
    def _download_p2p(self, manifest, target):
        magnet = str(manifest.get("magnet") or "").strip()
        engines = []
        if self._has_libtorrent():
            engines.append("libtorrent")
        if self._find_aria2c():
            engines.append("aria2c")
        if parse_magnet_webseeds(magnet):
            engines.append("webseed")
        for name in engines:
            if self._stop.is_set():
                return False
            with self.lock:
                self.engine = name
                self.progress = 0.0
                self.downloaded = 0
                self.peers = 0
            if name == "libtorrent":
                ok = self._p2p_with_watchdog(name, manifest, target, self._run_libtorrent)
            elif name == "aria2c":
                ok = self._p2p_with_watchdog(name, manifest, target, self._run_aria2c)
            else:
                ok = self._p2p_with_watchdog(name, manifest, target, self._run_webseed)
            if ok:
                return True
            self._kill_p2p_proc()
            self._cleanup_p2p_partials(target)
        return False

    def _p2p_stalled(self, shared, started, now):
        downloaded = int(shared.get("downloaded") or 0)
        if downloaded > int(shared.get("last_bytes") or 0):
            shared["last_bytes"] = downloaded
            shared["last_change"] = now
        elapsed = now - started
        if elapsed >= self.p2p_timeout:
            speed = downloaded / max(elapsed, 0.001)
            if downloaded < self.p2p_min_bytes or speed < self.p2p_min_speed:
                return True
        if downloaded > 0:
            idle_for = now - float(shared.get("last_change") or now)
            if idle_for > max(self.p2p_timeout, 10.0):
                return True
        return False

    def _p2p_with_watchdog(self, name, manifest, target, runner):
        cancel = threading.Event()
        self._p2p_cancel = cancel
        total = int(manifest.get("size") or 0)
        shared = {
            "downloaded": 0,
            "peers": 0,
            "progress": 0.0,
            "last_bytes": 0,
            "last_change": time.time(),
        }
        state = {"ok": False, "error": "", "handle": None}

        def worker():
            try:
                ok, handle, err = runner(manifest, target, shared, cancel)
                state["ok"] = bool(ok)
                state["handle"] = handle
                state["error"] = err or ""
            except Exception as exc:
                traceback.print_exc()
                state["error"] = f"{name}: {exc}"

        th = threading.Thread(target=worker, name=f"wosb-p2p-{name}", daemon=True)
        th.start()
        started = time.time()
        reason = ""
        while th.is_alive():
            with self.lock:
                self.downloaded = int(shared.get("downloaded") or 0)
                self.peers = int(shared.get("peers") or 0)
                if total > 0:
                    self.progress = max(self.progress, min(99.0, self.downloaded / total * 100.0))
                elif shared.get("progress"):
                    self.progress = max(self.progress, min(99.0, float(shared["progress"]) * 100.0))
            if self._stop.is_set():
                reason = "Остановка приложения"
                cancel.set()
                self._kill_p2p_proc()
                break
            now = time.time()
            if self._p2p_stalled(shared, started, now):
                reason = "P2P не стартовал или не набрал скорость за отведённое время"
                cancel.set()
                self._kill_p2p_proc()
                break
            th.join(0.25)
        if th.is_alive():
            th.join(3.0)

        if state["ok"] and not cancel.is_set():
            handle = state.get("handle")
            if name == "libtorrent" and handle is not None:
                self._seeding_session = handle
            elif name == "aria2c" and handle is not None:
                self._seeding_proc = handle
            return True
        if reason:
            self.last_error = reason
        elif state.get("error"):
            self.last_error = state["error"]
        return False

    def _run_webseed(self, manifest, target, shared, cancel):
        urls = parse_magnet_webseeds(manifest.get("magnet") or "")
        if not urls:
            return False, None, "В magnet нет WebSeed-ссылки"
        part = self._p2p_part_path(target)
        expected = int(manifest.get("size") or 0)
        last_err = ""
        for url in urls:
            if cancel.is_set():
                break
            ok, err = self._http_stream(url, part, expected, shared, cancel)
            if ok:
                try:
                    final, note = _safe_replace(str(part), str(target), version=str(manifest.get("version") or ""))
                    if note:
                        target = Path(final)
                    return True, None, note or ""
                except Exception as exc:
                    last_err = f"Не удалось переместить файл: {exc}"
            else:
                last_err = err or last_err
        return False, None, last_err or "WebSeed-загрузка не удалась"

    def _run_libtorrent(self, manifest, target, shared, cancel):
        import libtorrent as lt
        magnet = str(manifest.get("magnet") or "")
        if not magnet:
            return False, None, "Нет magnet-ссылки"
        ses = lt.session()
        try:
            ses.listen_on(6881, 6891)
        except Exception:
            pass
        atp = lt.parse_magnet_uri(magnet)
        atp.save_path = str(target.parent)
        handle = ses.add_torrent(atp)
        try:
            handle.set_sequential_download(True)
        except Exception:
            pass
        total = int(manifest.get("size") or 0)
        while not cancel.is_set():
            st = handle.status()
            shared["peers"] = int(st.num_peers)
            shared["downloaded"] = int(st.total_done)
            try:
                shared["progress"] = float(st.progress)
            except Exception:
                pass
            if st.is_seeding or (total > 0 and int(st.total_done) >= total) or (
                getattr(st, "progress", 0) >= 0.9999 and getattr(st, "total_done", 0) >= getattr(st, "total_wanted", 0) > 0
            ):
                if not target.exists():
                    try:
                        for f in target.parent.iterdir():
                            if f.is_file() and f != target and f.stat().st_size >= max(total, 1):
                                try:
                                    final, note = _safe_replace(str(f), str(target), version=str(manifest.get("version") or ""))
                                except Exception:
                                    pass
                                else:
                                    if note:
                                        try:
                                            os.replace(str(f), str(final))
                                        except Exception:
                                            pass
                                    break
                    except Exception:
                        pass
                if target.exists():
                    return True, (ses, handle), ""
                return False, None, "libtorrent: файл не найден после загрузки"
            try:
                if st.errc and st.errc.value() != 0:
                    return False, None, f"libtorrent: {st.errc.message()}"
            except Exception:
                pass
            time.sleep(0.25)
        try:
            ses.remove_torrent(handle, lt.session.delete_files)
        except Exception:
            try:
                ses.abort()
            except Exception:
                pass
        return False, None, "P2P-загрузка отменена"

    def _run_aria2c(self, manifest, target, shared, cancel):
        aria = self._find_aria2c()
        magnet = str(manifest.get("magnet") or "")
        if not aria:
            return False, None, "aria2c не найден"
        total = int(manifest.get("size") or 0)
        cmd = [
            aria,
            f"--dir={target.parent}",
            "--seed-time=1440",
            "--summary-interval=1",
            "--console-log-level=notice",
            "--allow-overwrite=true",
            "--auto-file-renaming=false",
            "--bt-stop-timeout=20",
            "--bt-enable-lpd=false",
            "--enable-dht=true",
            "--follow-torrent=mem",
            "--check-integrity=true",
            magnet,
        ]
        flags = 0x08000000 if os.name == "nt" else 0
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=flags,
            bufsize=1,
        )
        self._p2p_proc = proc

        def reader():
            try:
                for line in proc.stdout:
                    m = re.search(r"(\d+)%", line)
                    if m:
                        pct = min(100, int(m.group(1)))
                        shared["progress"] = max(float(shared.get("progress") or 0), pct / 100.0)
                        if total > 0:
                            shared["downloaded"] = max(int(shared.get("downloaded") or 0), int(total * pct / 100.0))
                    m = re.search(r"CN:(\d+)", line)
                    if m:
                        shared["peers"] = int(m.group(1))
            except Exception:
                pass

        threading.Thread(target=reader, name="wosb-aria2c-reader", daemon=True).start()
        while not cancel.is_set():
            try:
                if target.exists():
                    size = target.stat().st_size
                    if size > int(shared.get("downloaded") or 0):
                        shared["downloaded"] = size
                    if total > 0:
                        shared["progress"] = min(1.0, size / total)
                    if total > 0 and size >= total and float(shared.get("progress") or 0) >= 0.999:
                        self._p2p_proc = None
                        return True, proc, ""
            except Exception:
                pass
            rc = proc.poll()
            if rc is not None:
                self._p2p_proc = None
                if rc == 0 and target.exists() and (total <= 0 or target.stat().st_size >= total):
                    return True, proc, ""
                return False, None, f"aria2c завершился с кодом {rc}"
            time.sleep(0.25)
        self._kill_p2p_proc()
        return False, None, "P2P-загрузка отменена"

    def _kill_p2p_proc(self):
        proc = self._p2p_proc
        self._p2p_proc = None
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.kill()
            except Exception:
                pass

    def _direct_url_candidates(self, manifest):
        m = manifest if isinstance(manifest, dict) else (self.manifest or {})
        cands = []
        primary = str(m.get("direct_url") or "").strip()
        if primary:
            cands.append(primary)
        extra = m.get("direct_urls")
        if isinstance(extra, (list, tuple)):
            for u in extra:
                u = str(u).strip()
                if u and u not in cands:
                    cands.append(u)
        filename = str(m.get("filename") or "").strip()
        if filename:
            site = f"{SITE_DOWNLOADS}/{urllib.parse.quote(filename)}"
            if site not in cands:
                cands.append(site)
        return cands

    # ------------------------------------------------------------------
    # HTTPS-фолбэк с докачкой
    # ------------------------------------------------------------------
    def _download_http(self, manifest, target):
        candidates = self._direct_url_candidates(manifest)
        if not candidates:
            self._fail("В манифесте нет direct_url для HTTPS-загрузки.")
            return False
        expected = int(manifest.get("size") or 0)
        part = self._http_part_path(target)
        shared = {"downloaded": 0, "progress": 0.0}
        tried_errors = []
        for url in candidates:
            url = str(url).strip()
            if not url:
                continue
            with self.lock:
                self.engine = "http"
                self.message = f"Пробую загрузку: {url}"
            last_err = ""
            for attempt in range(4):
                if self._stop.is_set():
                    return False
                try:
                    existing = part.stat().st_size if part.exists() else 0
                except Exception:
                    existing = 0
                shared["downloaded"] = existing
                shared["progress"] = min(1.0, existing / expected) if expected > 0 else 0.0
                with self.lock:
                    self.downloaded = existing
                    if expected > 0:
                        self.progress = max(self.progress, min(99.0, existing / expected * 100.0))
                ok, err = self._http_stream(url, part, expected, shared, threading.Event())
                with self.lock:
                    self.downloaded = int(shared.get("downloaded") or 0)
                    if expected > 0:
                        self.progress = max(self.progress, min(99.0, self.downloaded / expected * 100.0))
                if ok:
                    try:
                        part_size = part.stat().st_size if part.exists() else 0
                    except Exception:
                        part_size = 0
                    if expected > 0 and part_size < expected:
                        last_err = "Файл загружен не полностью"
                    elif part_size <= 0:
                        last_err = "Сервер вернул пустой файл"
                    else:
                        try:
                            final, note = _safe_replace(str(part), str(target), version=str(manifest.get("version") or ""))
                            with self.lock:
                                self.message = f"Установщик скачан: {url}" + (f" ({note})" if note else "")
                            return final
                        except Exception as exc:
                            last_err = f"Не удалось сохранить файл: {exc}"
                else:
                    last_err = err or "ошибка загрузки"
                    if any(code in last_err for code in ("HTTP 403", "HTTP 404", "HTTP 410")):
                        tried_errors.append(f"{url}: {last_err}")
                        break
                if self._stop.is_set():
                    return False
                time.sleep(min(2 * (attempt + 1), 5))
            tried_errors.append(f"{url}: {last_err or 'неизвестная ошибка'}")
        self._fail("Не удалось скачать обновление по HTTPS: " + "; ".join(tried_errors[:5]) or "неизвестная ошибка")
        return False

    def _http_stream(self, url, part, expected_total, shared, cancel):
        part = Path(part)
        try:
            part.parent.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        existing = part.stat().st_size if part.exists() else 0
        if expected_total > 0 and existing >= expected_total:
            shared["downloaded"] = existing
            return True, ""
        headers = {"User-Agent": f"WOSB-Code-Updater/{self.current_version}"}
        if existing > 0:
            headers["Range"] = f"bytes={existing}-"
        try:
            resp = requests.get(url, headers=headers, stream=True, timeout=(15, 60), allow_redirects=True)
        except Exception as exc:
            return False, f"Нет соединения: {exc}"
        try:
            if resp.status_code == 416 and existing > 0:
                try:
                    resp.close()
                except Exception:
                    pass
                if expected_total > 0 and existing == expected_total:
                    shared["downloaded"] = existing
                    return True, ""
                self._safe_unlink(part)
                existing = 0
                return self._http_stream(url, part, expected_total, shared, cancel)
            if resp.status_code not in (200, 206):
                return False, f"HTTP {resp.status_code}"
            if existing > 0 and resp.status_code == 200:
                existing = 0  # сервер не поддерживает Range — качаем заново
            mode = "ab" if existing > 0 else "wb"
            downloaded = existing
            shared["downloaded"] = downloaded
            with open(part, mode) as fh:
                for chunk in resp.iter_content(chunk_size=256 * 1024):
                    if cancel.is_set() or self._stop.is_set():
                        return False, "Загрузка отменена"
                    if not chunk:
                        continue
                    fh.write(chunk)
                    downloaded += len(chunk)
                    shared["downloaded"] = downloaded
                    if expected_total > 0:
                        shared["progress"] = min(1.0, downloaded / expected_total)
            return True, ""
        except Exception as exc:
            return False, f"Ошибка загрузки: {exc}"
        finally:
            try:
                resp.close()
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Фоновое сидирование
    # ------------------------------------------------------------------
    def _refresh_seed_state(self):
        if self._seeding_proc is not None:
            try:
                if self._seeding_proc.poll() is not None:
                    self._seeding_proc = None
                    if self.seed_engine == "aria2c":
                        self.seeding = False
            except Exception:
                pass
        if self._seeding_session is not None:
            try:
                _ses, handle = self._seeding_session
                st = handle.status()
                self.seed_peers = int(st.num_peers)
                self.seeding = True
            except Exception:
                pass
        elif self._seeding_proc is None and self.seed_engine == "aria2c":
            self.seeding = False

    def _maybe_seed_local_installer(self, manifest):
        magnet = str(manifest.get("magnet") or "").strip()
        if not magnet:
            return
        target = self._updates_dir() / manifest["filename"]
        if not target.is_file():
            return
        expected = str(manifest.get("sha256") or "").strip().lower()
        if len(expected) == 64:
            try:
                if sha256_file(target).lower() != expected:
                    return
            except Exception:
                return
        self._start_seeding(manifest, target)

    def _start_seeding(self, manifest, target):
        magnet = str(manifest.get("magnet") or "").strip()
        if not magnet:
            return
        target = Path(target)
        if not target.is_file():
            return
        with self.lock:
            if self._seeding_session is not None:
                return
            if self._seeding_proc is not None and self._seeding_proc.poll() is None:
                return
        if self._has_libtorrent():
            try:
                import libtorrent as lt
                ses = lt.session()
                try:
                    ses.listen_on(6881, 6891)
                except Exception:
                    pass
                atp = lt.parse_magnet_uri(magnet)
                atp.save_path = str(target.parent)
                handle = ses.add_torrent(atp)
                try:
                    handle.force_recheck()
                except Exception:
                    pass
                with self.lock:
                    self._seeding_session = (ses, handle)
                    self.seeding = True
                    self.seed_engine = "libtorrent"
                    self.seed_peers = 0
                return
            except Exception:
                traceback.print_exc()
        aria = self._find_aria2c()
        if aria:
            try:
                cmd = [
                    aria,
                    f"--dir={target.parent}",
                    "--seed-time=1440",
                    "--summary-interval=0",
                    "--console-log-level=error",
                    "--allow-overwrite=true",
                    "--auto-file-renaming=false",
                    "--bt-enable-lpd=false",
                    "--enable-dht=true",
                    "--follow-torrent=mem",
                    "--check-integrity=true",
                    magnet,
                ]
                flags = 0x08000000 if os.name == "nt" else 0
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=flags,
                    close_fds=True,
                )
                with self.lock:
                    self._seeding_proc = proc
                    self.seeding = True
                    self.seed_engine = "aria2c"
                    self.seed_peers = 0
                return
            except Exception:
                traceback.print_exc()
        # Встроенный WebSeed не умеет сидировать пирам — только сообщаем движок.
        with self.lock:
            if self.seed_engine != "libtorrent" and self.seed_engine != "aria2c":
                self.seed_engine = "webseed"
                self.seeding = False

    def _stop_seeding(self):
        proc = self._seeding_proc
        self._seeding_proc = None
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.kill()
            except Exception:
                pass
        session = self._seeding_session
        self._seeding_session = None
        if session is not None:
            try:
                ses, _handle = session
                ses.abort()
            except Exception:
                pass
        with self.lock:
            self.seeding = False
            self.seed_peers = 0

    # ------------------------------------------------------------------
    # Установка: запуск автономного wosb_updater.exe (никаких .cmd-батников)
    # ------------------------------------------------------------------
    def _updates_dir(self) -> Path:
        d = Path(os.environ.get("TEMP", os.path.expanduser("~\\AppData\\Local\\Temp"))) / "wosb_updates"
        try:
            d.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        return d

    def _install_error_log(self, exc):
        try:
            log_dir = self._updates_dir()
            log_dir.mkdir(parents=True, exist_ok=True)
            with open(log_dir / "install_error.log", "a", encoding="utf-8") as fh:
                fh.write("[%s] install() exception: %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), exc))
                fh.write(traceback.format_exc() + "\n")
        except Exception:
            pass

    def _direct_setup_launch(self, path, install_dir):
        """Запасной путь установки: прямой запуск NSIS-установщика /S /D=<dir> без wosb_updater.exe."""
        exe = str(path)
        cmd = ["cmd.exe", "/c", "start", "", "/wait", exe, "/S", "/D=%s" % install_dir]
        flags = 0
        if os.name == "nt":
            flags = (
                getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
                | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            )
        subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
            close_fds=True,
        )
        return {
            "ok": True,
            "installing": True,
            "via": "direct",
            "installer": exe,
            "install_dir": install_dir,
            "cmd": '"%s" /S /D=%s' % (exe, install_dir),
            "restart": True,
        }

    def _resolve_install_dir(self) -> str:
        env = os.environ.get("WOSB_INSTALL_DIR", "").strip()
        if env:
            return env
        local = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~\\AppData\\Local")), "Programs\\WOSB Code")
        if os.path.isfile(os.path.join(local, "WOSB Code.exe")):
            return local
        pf = os.path.join(os.environ.get("ProgramFiles", "C:\\Program Files"), "WOSB Code")
        if os.path.isfile(os.path.join(pf, "WOSB Code.exe")):
            return pf
        return local

    def _find_updater_exe(self) -> str:
        exe = Path(sys.executable).resolve() if hasattr(sys, "executable") and sys.executable else Path.cwd()
        candidates = []
        try:
            here = exe.parent  # .../resources/backend или .../backend-bin
            candidates.append(here.parent / "updater" / "wosb_updater.exe")  # resources/updater/wosb_updater.exe
            candidates.append(here / "wosb_updater.exe")
            candidates.append(here.parent / "updater-bin" / "wosb_updater.exe")  # dev: ../updater-bin
            candidates.append(Path("updater-bin") / "wosb_updater.exe")
            candidates.append(Path("wosb_updater.exe"))
        except Exception:
            candidates.append(Path("wosb_updater.exe"))
        for c in candidates:
            try:
                if c.is_file():
                    return str(c)
            except Exception:
                pass
        return ""

    def install(self, dry_run=False):
        try:
            with self.lock:
                if self.status != STATUS_READY or not self.installer_path:
                    return {"ok": False, "error": "Обновление ещё не скачано и не проверено."}
                path = Path(self.installer_path)
                manifest = dict(self.manifest or {})
            if not path.is_file():
                return {"ok": False, "error": "Файл установщика не найден."}
            expected = str(manifest.get("sha256") or "").strip().lower()
            if len(expected) != 64 or sha256_file(path).lower() != expected:
                return {"ok": False, "error": "SHA-256 установщика не совпадает — установка отменена."}
            self._stop_seeding()
            updater_src = self._find_updater_exe()
            if not updater_src:
                return self._direct_setup_launch(path, self._resolve_install_dir())
            updates_dir = self._updates_dir()
            run_exe = updates_dir / "wosb_updater_run.exe"
            try:
                shutil.copy2(updater_src, run_exe)
            except Exception as exc:
                self._install_error_log(exc)
                try:
                    return self._direct_setup_launch(path, self._resolve_install_dir())
                except Exception as exc2:
                    self._install_error_log(exc2)
                    return {"ok": False, "error": "Не удалось подготовить установку: %s | %s" % (exc, exc2)}
            install_dir = self._resolve_install_dir()
            cmd_preview = '"%s" /S /D=%s' % (path, install_dir)
            if dry_run:
                return {
                    "ok": True,
                    "installing": True,
                    "dry_run": True,
                    "installer": str(path),
                    "updater": str(updater_src),
                    "run": str(run_exe),
                    "install_dir": install_dir,
                    "cmd": cmd_preview,
                }
            args = [str(run_exe), "--setup", str(path), "--install-dir", install_dir, "--sha256", expected]
            flags = 0
            if os.name == "nt":
                flags = (
                    getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
                    | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
                    | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                )
            try:
                subprocess.Popen(
                    args,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=flags,
                    close_fds=True,
                )
            except Exception as exc:
                self._install_error_log(exc)
                try:
                    return self._direct_setup_launch(path, install_dir)
                except Exception as exc2:
                    self._install_error_log(exc2)
                    return {"ok": False, "error": "Не удалось запустить установку: %s | %s" % (exc, exc2)}
            return {
                "ok": True,
                "installing": True,
                "installer": str(path),
                "updater": str(updater_src),
                "run": str(run_exe),
                "cmd": cmd_preview,
                "restart": True,
            }
        except Exception as exc:
            self._install_error_log(exc)
            return {"ok": False, "error": "Внутренняя ошибка установки: %s" % exc}
