"""
MyInstants Downloader — PySide6 桌面壳 + QWebEngineView + QWebChannel
"""
import sys, os, json, re, threading, shutil, subprocess, time
from pathlib import Path
from time import perf_counter
from typing import Optional

WEBENGINE_CHROMIUM_FLAGS = " ".join([
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
    "--disable-features=CalculateNativeWinOcclusion",
])
existing_webengine_flags = os.environ.get("QTWEBENGINE_CHROMIUM_FLAGS", "").strip()
os.environ["QTWEBENGINE_CHROMIUM_FLAGS"] = (
    f"{existing_webengine_flags} {WEBENGINE_CHROMIUM_FLAGS}".strip()
    if existing_webengine_flags else WEBENGINE_CHROMIUM_FLAGS
)

from PySide6.QtCore import QObject, Signal, Slot, QUrl, Qt, QTimer
from PySide6.QtGui import QColor
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer

# 防闪烁关键：WebEngine 共享 GL 上下文，必须在 QApplication 实例化之前设置
from PySide6.QtWidgets import QApplication, QFileDialog, QMainWindow
QApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts, True)

from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWebChannel import QWebChannel

import requests
from bs4 import BeautifulSoup
from PIL import Image, ImageOps

# ─── Config ───────────────────────────────────────────────
SCRIPT_DIR = Path(__file__).resolve().parent
FRONTEND_DIR = SCRIPT_DIR / "frontend"
INDEX_HTML = FRONTEND_DIR / "index.html"
DOWNLOAD_DIR = Path.home() / "MyInstants"
TEMP_DIR = Path.home() / ".myinstants_temp"
SETTINGS_FILE = SCRIPT_DIR / "settings.json"
LEGACY_SETTINGS_FILE = SETTINGS_FILE
if os.name == "nt":
    SETTINGS_DIR = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming") / "MyInstants-App"
else:
    SETTINGS_DIR = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "MyInstants-App"
SETTINGS_FILE = SETTINGS_DIR / "settings.json"
CHUNK_SIZE = 4096
APP_BUILD = "2026-12-06-search-cache-lazy-v2"

DEFAULT_BASE_URL = "https://www.myinstants.com"
DEFAULT_REGION = "us"
INDEX_FILE = SETTINGS_DIR / "index.json"
INDEX_VERSION = 2
INDEX_TTL = 24 * 3600  # 页面缓存 24 小时过期
REMOTE_RETRIES = 2
REMOTE_TIMEOUT = 15
RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504}

os.makedirs(TEMP_DIR, exist_ok=True)
os.makedirs(SETTINGS_DIR, exist_ok=True)

# ─── Page cache ───────────────────────────────────────────
# 浏览页按页懒加载缓存；只缓存“页面 -> 条目”，不做启动预抓。
_index_lock = threading.Lock()
_index_data = {"version": INDEX_VERSION, "pages": {}}


def _normalize_cached_page(value):
    """把旧版列表格式 / 新版对象格式统一成 v2 结构，坏数据返回 None。"""
    if isinstance(value, list):
        items = [
            {"title": str(x.get("title", "")).strip(), "url": str(x.get("url", "")).strip()}
            for x in value
            if isinstance(x, dict) and x.get("title") and x.get("url")
        ]
        return {"items": items, "fetchedAt": 0.0, "hasMore": len(items) >= 25}
    if not isinstance(value, dict):
        return None
    raw_items = value.get("items")
    if not isinstance(raw_items, list):
        return None
    items = []
    for x in raw_items:
        if not isinstance(x, dict):
            continue
        title = str(x.get("title", "")).strip()
        url = str(x.get("url", "")).strip()
        if title and url:
            items.append({"title": title, "url": url})
    try:
        fetched_at = float(value.get("fetchedAt") or 0.0)
    except (TypeError, ValueError):
        fetched_at = 0.0
    has_more = value.get("hasMore")
    has_more = bool(has_more) if has_more is not None else len(items) >= 25
    return {"items": items, "fetchedAt": fetched_at, "hasMore": has_more}


def load_index():
    """读取缓存；兼容旧格式，校验失败则丢掉坏数据，绝不阻塞启动。"""
    global _index_data
    try:
        raw = json.loads(INDEX_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        _index_data = {"version": INDEX_VERSION, "pages": {}}
        return
    if not isinstance(raw, dict):
        _index_data = {"version": INDEX_VERSION, "pages": {}}
        return
    raw_pages = raw.get("pages")
    if not isinstance(raw_pages, dict):
        _index_data = {"version": INDEX_VERSION, "pages": {}}
        return
    pages = {}
    for key, value in raw_pages.items():
        try:
            page_no = int(key)
        except (TypeError, ValueError):
            continue
        if page_no < 1:
            continue
        normalized = _normalize_cached_page(value)
        if normalized is not None:
            pages[str(page_no)] = normalized
    _index_data = {"version": INDEX_VERSION, "pages": pages}
    print(f"[Cache] loaded {len(pages)} cached pages", flush=True)


def save_index():
    """快照 + 临时文件 + os.replace，避免写一半留下坏 JSON。"""
    with _index_lock:
        payload = json.dumps(_index_data, ensure_ascii=False, separators=(",", ":"))
    tmp = INDEX_FILE.with_name(
        f"{INDEX_FILE.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    )
    try:
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, INDEX_FILE)
    except OSError as exc:
        print(f"[Cache] save failed: {exc}", flush=True)
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def store_cached_page(page: int, items: list, has_more: bool):
    page = max(1, int(page))
    with _index_lock:
        _index_data["pages"][str(page)] = {
            "items": [
                {"title": str(x.get("title", "")), "url": str(x.get("url", ""))}
                for x in items
                if isinstance(x, dict) and x.get("title") and x.get("url")
            ],
            "fetchedAt": time.time(),
            "hasMore": bool(has_more),
        }
    save_index()


def get_cached_page(page: int, fresh_only: bool = True):
    page = max(1, int(page))
    with _index_lock:
        entry = _index_data["pages"].get(str(page))
        if not isinstance(entry, dict):
            return None
        if fresh_only and time.time() - float(entry.get("fetchedAt") or 0) > INDEX_TTL:
            return None
        return {
            "items": [dict(x) for x in entry.get("items", [])],
            "fetchedAt": float(entry.get("fetchedAt") or 0),
            "hasMore": entry.get("hasMore"),
        }


def clear_index_cache():
    global _index_data
    with _index_lock:
        _index_data = {"version": INDEX_VERSION, "pages": {}}
    try:
        INDEX_FILE.unlink(missing_ok=True)
    except OSError as exc:
        print(f"[Cache] clear failed: {exc}", flush=True)


def get_index_status() -> dict:
    with _index_lock:
        pages = len(_index_data["pages"])
        items = sum(len(entry.get("items", [])) for entry in _index_data["pages"].values())
        updated_at = max(
            (float(entry.get("fetchedAt") or 0) for entry in _index_data["pages"].values()),
            default=0.0,
        )
    return {"pages": pages, "items": items, "updatedAt": updated_at, "ttl": INDEX_TTL}


def _cached_page_count() -> int:
    with _index_lock:
        return len(_index_data["pages"])


load_index()

# ─── Helpers ──────────────────────────────────────────────
def sanitize_title(title: str) -> str:
    return re.sub(r'[<>:"/\\|?*]', "_", title).strip() or "sound"

def get_download_dir(settings: Optional[dict] = None, create: bool = True) -> Path:
    settings = settings or load_settings()
    raw = settings.get("downloadDir") or str(DOWNLOAD_DIR)
    path = Path(windows_path_to_local(raw)).expanduser()
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path

def target_path(title: str, settings: Optional[dict] = None, create_dir: bool = True) -> Path:
    return get_download_dir(settings, create=create_dir) / f"{sanitize_title(title)}.mp3"

def format_bytes(n: float) -> str:
    for u in ["B","KB","MB","GB"]:
        if n < 1024 or u == "GB": return f"{n:.1f} {u}"
        n /= 1024
    return f"{n:.1f} B"

def _id3v2_size(header: bytes) -> int:
    if len(header) < 10 or header[:3] != b"ID3":
        return 0
    size_bytes = header[6:10]
    if any(b & 0x80 for b in size_bytes):
        return 0
    size = 0
    for b in size_bytes:
        size = (size << 7) | b
    footer = 10 if header[5] & 0x10 else 0
    return 10 + size + footer

def prepare_mp3_for_playback(path: str) -> str:
    """Strip ID3 metadata/cover art for Qt playback, preserving raw MP3 frames."""
    src = Path(windows_path_to_local(path))
    if not src.is_file() or src.suffix.lower() != ".mp3":
        return str(src)
    data = src.read_bytes()
    start = _id3v2_size(data[:10])
    end = len(data) - 128 if len(data) > 128 and data[-128:-125] == b"TAG" else len(data)
    if start <= 0 and end == len(data):
        return str(src)
    audio = data[start:end]
    if not audio:
        return str(src)
    out = TEMP_DIR / f"{src.stem}.audio.mp3"
    out.write_bytes(audio)
    print(f"[Playback] stripped mp3 metadata: {src} -> {out}", flush=True)
    return str(out)

def load_settings() -> dict:
    default = {
        "downloadDir": str(DOWNLOAD_DIR),
        "downloadDirConfirmed": False,
        "theme": "dark",
        "concurrency": 3,
        "hideDownloaded": False,
        "playbackVolume": 0.5,
        "proxyMode": "disabled",
        "ipv6": False,
        "autoswitch": False,
        "proxies": [],
        "activeProxyId": None,
        "customBgPath": "",
        "glassBlur": 24,
        "glassOpacity": 0.72,
        "glassSaturation": 1.45,
        "vignetteStrength": 0.28,
        "liquidGlassThickness": 50,
        "liquidGlassBezel": 60,
        "liquidGlassIor": 3.0,
        "liquidGlassBlur": 1.5,
        "liquidGlassSpecOpacity": 0.42,
        "liquidGlassTintOpacity": 0.045,
        "liquidGlassShadow": 0.5,
        "floatingPanelPositions": {},
    }
    if not SETTINGS_FILE.exists() and LEGACY_SETTINGS_FILE.exists():
        try:
            shutil.copy2(LEGACY_SETTINGS_FILE, SETTINGS_FILE)
            print(f"[Settings] migrated legacy file {LEGACY_SETTINGS_FILE} -> {SETTINGS_FILE}", flush=True)
        except OSError:
            pass
    if not SETTINGS_FILE.exists():
        return default
    try:
        loaded = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default
    for stale_key in (
        "backgroundMode",
        "wallpaperEngineExe",
        "wallpaperEnginePath",
        "wallpaperEngineType",
        "wallpaperEngineTitle",
        "wallpaperEngineStatus",
        "useSystemWallpaper",
        "wallpaperPath",
        "liquidGlassScale",
        "liquidGlassSpecSaturation",
        "liquidGlassShadowBlur",
        "liquidGlassShadowSpread",
        "liquidGlassOuterShadowBlur",
    ):
        loaded.pop(stale_key, None)
    settings = {**default, **loaded}
    try:
        blur = float(settings.get("glassBlur", default["glassBlur"]))
        settings["glassBlur"] = default["glassBlur"] if blur < 2 else max(8, min(48, int(blur)))
    except (TypeError, ValueError):
        settings["glassBlur"] = default["glassBlur"]
    try:
        opacity = float(settings.get("glassOpacity", default["glassOpacity"]))
        settings["glassOpacity"] = max(0.35, min(0.92, opacity))
    except (TypeError, ValueError):
        settings["glassOpacity"] = default["glassOpacity"]
    try:
        playback_volume = float(settings.get("playbackVolume", default["playbackVolume"]))
        settings["playbackVolume"] = max(0.0, min(1.0, playback_volume))
    except (TypeError, ValueError):
        settings["playbackVolume"] = default["playbackVolume"]
    try:
        saturation = float(settings.get("glassSaturation", default["glassSaturation"]))
        settings["glassSaturation"] = max(1.0, min(2.2, saturation))
    except (TypeError, ValueError):
        settings["glassSaturation"] = default["glassSaturation"]
    try:
        vignette = float(settings.get("vignetteStrength", default["vignetteStrength"]))
        settings["vignetteStrength"] = max(0.0, min(0.85, vignette))
    except (TypeError, ValueError):
        settings["vignetteStrength"] = default["vignetteStrength"]
    numeric_ranges = {
        "liquidGlassThickness": (10, 200, int),
        "liquidGlassBezel": (2, 60, int),
        "liquidGlassIor": (1.0, 3.0, float),
        "liquidGlassBlur": (0.0, 12.0, float),
        "liquidGlassSpecOpacity": (0.0, 1.0, float),
        "liquidGlassTintOpacity": (0.0, 0.4, float),
        "liquidGlassShadow": (0.0, 1.0, float),
    }
    for key, (lo, hi, caster) in numeric_ranges.items():
        try:
            value = caster(settings.get(key, default[key]))
            settings[key] = max(lo, min(hi, value))
        except (TypeError, ValueError):
            settings[key] = default[key]
    if not isinstance(settings.get("floatingPanelPositions"), dict):
        settings["floatingPanelPositions"] = {}
    print(
        f"[Settings] loaded from {SETTINGS_FILE} customBgPath={settings.get('customBgPath')!r}",
        flush=True,
    )
    return settings

def save_settings(settings: dict):
    cleaned = dict(settings)
    for stale_key in (
        "backgroundMode",
        "wallpaperEngineExe",
        "wallpaperEnginePath",
        "wallpaperEngineType",
        "wallpaperEngineTitle",
        "wallpaperEngineStatus",
        "useSystemWallpaper",
        "wallpaperPath",
        "liquidGlassScale",
        "liquidGlassSpecSaturation",
        "liquidGlassShadowBlur",
        "liquidGlassShadowSpread",
        "liquidGlassOuterShadowBlur",
    ):
        cleaned.pop(stale_key, None)
    SETTINGS_DIR.mkdir(parents=True, exist_ok=True)
    SETTINGS_FILE.write_text(json.dumps(cleaned, indent=2, ensure_ascii=False), encoding="utf-8")
    print(
        f"[Settings] saved to {SETTINGS_FILE} customBgPath={cleaned.get('customBgPath')!r} "
        f"floatingPanels={cleaned.get('floatingPanelPositions', {})!r}",
        flush=True,
    )

# ─── Scraper ──────────────────────────────────────────────
def _session():
    sess = requests.Session()
    sess.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Accept": "text/html,application/xhtml+xml",
    })
    settings = load_settings()
    proxy_mode = settings.get("proxyMode", "disabled")
    if proxy_mode == "custom":
        active_id = settings.get("activeProxyId")
        for p in settings.get("proxies", []):
            if p.get("id") == active_id:
                proto = p.get("type", "socks5").lower()
                host = p.get("host", "127.0.0.1")
                port = p.get("port", 10808)
                sess.proxies = {"http": f"{proto}://{host}:{port}", "https": f"{proto}://{host}:{port}"}
                break
    return sess

def normalize_base_url(url: str) -> str:
    cleaned = (url or DEFAULT_BASE_URL).strip().rstrip("/")
    if not cleaned: cleaned = DEFAULT_BASE_URL
    if not re.match(r"^https?://", cleaned, re.IGNORECASE):
        cleaned = f"https://{cleaned}"
    return cleaned

def normalize_region(region: str) -> str:
    cleaned = (region or DEFAULT_REGION).strip().strip("/")
    return cleaned or DEFAULT_REGION

class RemoteFetchError(Exception):
    def __init__(self, message: str, status: Optional[int] = None, retryable: bool = True):
        super().__init__(message)
        self.status = status
        self.retryable = retryable


def _fetch_remote_items(query: str, page: int = 1, page_size: int = 25) -> dict:
    """抓取一页远程结果。404/410 视为到底；429/5xx 重试后仍失败才抛错。"""
    base_url = normalize_base_url(DEFAULT_BASE_URL)
    q = requests.utils.quote(query)
    url = f"{base_url}/en/search/?name={q}&page={page}" if query else (
        f"{base_url}/en/index/us/?page={page}" if page == 1 else f"{base_url}/en/trending/us/?page={page}"
    )
    sess = _session()
    last_error = None
    for attempt in range(REMOTE_RETRIES + 1):
        try:
            resp = sess.get(url, timeout=REMOTE_TIMEOUT)
            status = resp.status_code
            if status in (404, 410):
                return {"items": [], "hasMore": False, "end": True}
            if status >= 400:
                err = RemoteFetchError(
                    f"HTTP {status}",
                    status=status,
                    retryable=status in RETRYABLE_STATUS,
                )
                if err.retryable and attempt < REMOTE_RETRIES:
                    last_error = err
                    time.sleep(1.0 if attempt == 0 else 3.0)
                    continue
                raise err

            soup = BeautifulSoup(resp.content, "html.parser")
            items = []
            for btn in soup.find_all(class_="small-button"):
                onclick = btn.get("onclick", "")
                title_raw = btn.get("title", "")
                m = re.search(r"Play(.*)sound", title_raw)
                title = m.group(1).strip() if m else title_raw.strip()
                parts = onclick.split("'")
                url_path = parts[1] if len(parts) > 1 else ""
                sound_url = f"{base_url}{url_path}" if url_path else ""
                if sound_url:
                    items.append({
                        "id": f"s{len(items)}",
                        "title": title,
                        "url": sound_url,
                        "downloaded": target_path(title, create_dir=False).exists(),
                    })
            return {"items": items, "hasMore": len(items) >= page_size, "end": False}
        except RemoteFetchError:
            raise
        except requests.RequestException as exc:
            last_error = exc
            if attempt < REMOTE_RETRIES:
                time.sleep(1.0 if attempt == 0 else 3.0)
                continue
            raise RemoteFetchError(str(exc), retryable=True) from exc
        except Exception as exc:
            raise RemoteFetchError(f"解析页面失败: {exc}", retryable=False) from exc
    raise RemoteFetchError(str(last_error or "未知错误"), retryable=True)


def search_sounds(query: str, page: int = 1, page_size: int = 25) -> dict:
    page = max(1, int(page or 1))
    page_size = max(1, int(page_size or 25))
    try:
        raw = _fetch_remote_items(query, page, page_size)
    except RemoteFetchError as exc:
        return {
            "items": [],
            "total": 0,
            "page": page,
            "totalPages": 1,
            "hasMore": False,
            "isTotalKnown": False,
            "source": "remote",
            "error": str(exc),
            "status": exc.status,
            "retryable": exc.retryable,
        }
    items = raw["items"]
    sliced = items[:page_size]
    has_more = bool(raw.get("hasMore"))
    return {
        "items": sliced,
        "total": len(sliced),
        "page": page,
        "totalPages": page + (1 if has_more else 0),
        "hasMore": has_more,
        "isTotalKnown": False,
        "source": "remote",
        "end": bool(raw.get("end")),
    }

def get_page(page: int, page_size: int = 25) -> dict:
    return search_sounds("", page, page_size)

# ─── Bridge ───────────────────────────────────────────────
def windows_path_to_local(path: str) -> str:
    cleaned = (path or "").strip().strip('"')
    if not cleaned:
        return ""
    if os.path.isfile(cleaned):
        return cleaned
    mnt = re.match(r"^/mnt/([A-Za-z])/(.*)$", cleaned)
    if mnt and os.name == "nt":
        return f"{mnt.group(1).upper()}:/{mnt.group(2)}"
    m = re.match(r"^([A-Za-z]):[\\/](.*)$", cleaned)
    if m and os.name != "nt":
        drive = m.group(1).lower()
        rest = m.group(2).replace("\\", "/")
        wsl_path = f"/mnt/{drive}/{rest}"
        if os.path.isfile(wsl_path):
            return wsl_path
        return wsl_path
    return cleaned

class BackendBridge(QObject):
    """Exposed to JS via QWebChannel."""

    # Signals → JS event listeners
    onDownloadProgress = Signal(dict)
    onDownloadComplete = Signal(dict)
    onQueueUpdate = Signal(dict)
    onProxyStatusChanged = Signal(dict)
    onPlaybackFinished = Signal()
    onError = Signal(dict)
    onSearchResult = Signal(dict)
    _searchResultReady = Signal(dict)
    _playbackRequested = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._settings = load_settings()
        self._last_search = {}
        self._last_browse_page = None
        self._searchResultReady.connect(self._on_search_result_ready)
        self._audio_output = QAudioOutput(self)
        self._player = QMediaPlayer(self)
        self._player.setAudioOutput(self._audio_output)
        self._audio_output.setVolume(float(self._settings.get("playbackVolume", 0.5)))
        self._playbackRequested.connect(self._play_local_file)
        self._player.mediaStatusChanged.connect(self._on_media_status)
        self._player.errorOccurred.connect(self._on_player_error)

    @Slot(str)
    def _play_local_file(self, path: str):
        local = str(Path(windows_path_to_local(path)))
        if not Path(local).is_file():
            self.onError.emit({"message": f"播放失败: 文件不存在 {local}"})
            return
        self._audio_output.setVolume(float(self._settings.get("playbackVolume", 0.5)))
        self._player.stop()
        self._player.setSource(QUrl())
        self._player.setSource(QUrl.fromLocalFile(local))
        print(f"[Playback] play {local}", flush=True)
        self._player.play()

    def _on_media_status(self, status):
        if status == QMediaPlayer.MediaStatus.EndOfMedia:
            self.onPlaybackFinished.emit()

    def _on_player_error(self, error, error_string: str = ""):
        if error != QMediaPlayer.Error.NoError:
            self.onError.emit({"message": f"播放失败: {error_string or error}"})

    # ── Search / Browse ──
    def _remember_search(self, result: dict):
        self._last_search = {
            item["id"]: item
            for item in result.get("items", [])
            if isinstance(item, dict) and item.get("id")
        }

    def _local_search(self, query: str, page: int, page_size: int) -> Optional[dict]:
        with _index_lock:
            pages = sorted(
                ((int(k), v) for k, v in _index_data["pages"].items()),
                key=lambda pair: pair[0],
            )
            matches = []
            for _, entry in pages:
                for item in entry.get("items", []):
                    title = str(item.get("title", ""))
                    if query.lower() in title.lower():
                        matches.append({"title": title, "url": str(item.get("url", ""))})
        if not matches:
            return None
        total = len(matches)
        start = (page - 1) * page_size
        selected = matches[start:start + page_size]
        download_dir = get_download_dir(self._settings, create=False)
        items = [
            {
                "id": f"q{start + i}",
                "title": item["title"],
                "url": item["url"],
                "downloaded": (download_dir / f"{sanitize_title(item['title'])}.mp3").exists(),
            }
            for i, item in enumerate(selected)
        ]
        total_pages = max(1, (total + page_size - 1) // page_size)
        return {
            "items": items,
            "total": total,
            "page": page,
            "totalPages": total_pages,
            "hasMore": start + len(items) < total,
            "isTotalKnown": True,
            "source": "cache",
            "incomplete": True,
            "cachedPages": len(pages),
        }

    @Slot(str, int, int, result=dict)
    def search(self, query: str, page: int = 1, pageSize: int = 25) -> dict:
        """只查本地页面缓存，不发网络；无命中时让前端显式请求远程。"""
        page = max(1, int(page or 1))
        pageSize = max(1, int(pageSize or 25))
        query = (query or "").strip()
        if query:
            local = self._local_search(query, page, pageSize)
            if local is not None:
                if local.get("items") or page > local.get("totalPages", 1):
                    self._remember_search(local)
                    return local
            return {
                "items": [],
                "total": 0,
                "page": page,
                "totalPages": 1,
                "hasMore": False,
                "isTotalKnown": False,
                "source": "cache",
                "incomplete": True,
                "needsRemote": True,
                "cachedPages": _cached_page_count(),
            }
        result = self._browse_page(page, pageSize)
        self._remember_search(result)
        return result

    @Slot(int, int, result=dict)
    def getPage(self, page: int = 1, pageSize: int = 25) -> dict:
        return self.search("", page, pageSize)

    def _wrap_index_page(self, items: list, page: int, page_size: int,
                         has_more: Optional[bool] = None, source: str = "cache") -> dict:
        if has_more is None:
            has_more = self._last_browse_page is None or page < self._last_browse_page
        download_dir = get_download_dir(self._settings, create=False)
        wrapped = [
            {
                "id": f"i{page}_{i}",
                "title": item["title"],
                "url": item["url"],
                "downloaded": (download_dir / f"{sanitize_title(item['title'])}.mp3").exists(),
            }
            for i, item in enumerate(items)
        ]
        return {
            "items": wrapped,
            "total": len(wrapped),
            "page": page,
            "totalPages": page + (1 if has_more else 0),
            "hasMore": bool(has_more),
            "isTotalKnown": False,
            "source": source,
        }

    def _browse_page(self, page: int, page_size: int) -> dict:
        cached = get_cached_page(page, fresh_only=True)
        if cached is not None:
            return self._wrap_index_page(cached["items"], page, page_size, cached["hasMore"])
        if self._last_browse_page is not None and page > self._last_browse_page:
            return {
                "items": [],
                "total": 0,
                "page": page,
                "totalPages": page,
                "hasMore": False,
                "isTotalKnown": True,
                "source": "cache",
                "end": True,
                "needsRemote": False,
            }
        stale = get_cached_page(page, fresh_only=False)
        if stale is not None:
            result = self._wrap_index_page(stale["items"], page, page_size, stale["hasMore"])
            result["stale"] = True
            result["needsRemote"] = True
            return result
        return {
            "items": [],
            "total": 0,
            "page": page,
            "totalPages": page,
            "hasMore": True,
            "isTotalKnown": False,
            "source": "cache",
            "needsRemote": True,
        }

    def _start_remote(self, kind: str, query: str, page: int, page_size: int, request_id: str):
        def _run():
            try:
                result = search_sounds(query, page, page_size)
            except Exception as exc:
                result = {
                    "items": [],
                    "total": 0,
                    "page": page,
                    "totalPages": 1,
                    "hasMore": False,
                    "source": "remote",
                    "error": str(exc),
                    "status": None,
                    "retryable": True,
                }
            self._searchResultReady.emit({
                "requestId": request_id,
                "kind": kind,
                "query": query,
                "page": page,
                "result": result,
            })
        threading.Thread(target=_run, daemon=True).start()

    def _on_search_result_ready(self, payload: dict):
        """在主线程更新 last_search / 页面缓存，再转发给前端。"""
        result = payload.get("result") or {}
        kind = payload.get("kind")
        page = max(1, int(payload.get("page") or 1))
        if kind == "browse" and not result.get("error"):
            items = result.get("items") or []
            if result.get("end"):
                self._last_browse_page = max(0, page - 1)
            elif not items:
                # 第 1 页空结果可能是站点挑战页/临时异常，不要判定为“到底”；
                # 第 2 页以后空结果按上一页为最后一页处理。
                if page > 1:
                    self._last_browse_page = page - 1
            elif result.get("hasMore") is False:
                self._last_browse_page = page
            elif self._last_browse_page is not None and page >= self._last_browse_page:
                self._last_browse_page = None
            if items:
                store_cached_page(page, items, result.get("hasMore", bool(items)))
        if not result.get("error"):
            self._remember_search(result)
        self.onSearchResult.emit({
            "requestId": payload.get("requestId", ""),
            "kind": kind,
            "query": payload.get("query", ""),
            "page": page,
            "result": result,
        })

    @Slot(str, int, int, str, result=dict)
    def searchRemote(self, query: str, page: int = 1, pageSize: int = 25,
                     requestId: str = "") -> dict:
        query = (query or "").strip()
        page = max(1, int(page or 1))
        pageSize = max(1, int(pageSize or 25))
        self._start_remote("search" if query else "browse", query, page, pageSize, requestId)
        return {"requestId": requestId, "accepted": True}

    @Slot(int, int, str, result=dict)
    def getPageRemote(self, page: int = 1, pageSize: int = 25, requestId: str = "") -> dict:
        page = max(1, int(page or 1))
        pageSize = max(1, int(pageSize or 25))
        self._start_remote("browse", "", page, pageSize, requestId)
        return {"requestId": requestId, "accepted": True}

    @Slot(result=dict)
    def getIndexStatus(self) -> dict:
        return get_index_status()

    @Slot(result=bool)
    def clearIndexCache(self) -> bool:
        clear_index_cache()
        self._last_browse_page = None
        self._last_search = {}
        return True

    # ── Playback ──
    @Slot(str, str)
    def playSound(self, soundId: str, url: str = ""):
        def _play():
            try:
                src = url if url else soundId  # if no url, treat soundId as file path
                if not src:
                    self.onError.emit({"message": "没有可播放的源"})
                    return
                if url:
                    sess = _session()
                    resp = sess.get(url, stream=True, timeout=30)
                    resp.raise_for_status()
                    tmp = TEMP_DIR / f"{soundId}.mp3"
                    with open(tmp, "wb") as f:
                        for chunk in resp.iter_content(CHUNK_SIZE):
                            if chunk: f.write(chunk)
                    self._playbackRequested.emit(prepare_mp3_for_playback(str(tmp)))
                else:
                    self._playbackRequested.emit(prepare_mp3_for_playback(soundId))
            except Exception as e:
                self.onError.emit({"message": f"播放失败: {e}"})
        threading.Thread(target=_play, daemon=True).start()

    # ── Download ──
    @Slot(str, str, str)
    def download(self, soundId: str, title: str, url: str):
        def _dl():
            try:
                path = target_path(title, self._settings)
                if path.exists():
                    self.onDownloadComplete.emit({"title": title, "success": True, "path": str(path)})
                    return
                sess = _session()
                with sess.get(url, stream=True, timeout=30) as resp:
                    resp.raise_for_status()
                    total = int(resp.headers.get("content-length", "0") or 0)
                    downloaded = 0
                    started = perf_counter()
                    with open(path, "wb") as f:
                        for chunk in resp.iter_content(CHUNK_SIZE):
                            if not chunk: continue
                            f.write(chunk)
                            downloaded += len(chunk)
                            elapsed = max(perf_counter() - started, 0.001)
                            speed = downloaded / elapsed
                            self.onDownloadProgress.emit({"title": title, "percent": min(downloaded/total*100, 100) if total else 0, "speed": format_bytes(speed)})
                self.onDownloadComplete.emit({"title": title, "success": True, "path": str(path)})
            except Exception as e:
                self.onError.emit({"message": f"下载失败 {title}: {e}"})
        threading.Thread(target=_dl, daemon=True).start()

    @Slot(str)
    def batchDownload(self, idsJson: str):
        ids = json.loads(idsJson)
        def _batch():
            total = len(ids)
            completed = 0
            failed = 0
            for sid in ids:
                item = self._last_search.get(sid)
                if item:
                    path = target_path(item["title"], self._settings)
                    if path.exists():
                        completed += 1
                    else:
                        try:
                            sess = _session()
                            with sess.get(item["url"], stream=True, timeout=30) as resp:
                                resp.raise_for_status()
                                with open(path, "wb") as f:
                                    for chunk in resp.iter_content(CHUNK_SIZE):
                                        if chunk:
                                            f.write(chunk)
                            completed += 1
                            self.onDownloadComplete.emit({"title": item["title"], "success": True, "path": str(path)})
                        except Exception as e:
                            failed += 1
                            self.onError.emit({"message": f"下载失败 {item['title']}: {e}"})
                    self.onQueueUpdate.emit({"completed": completed, "total": total, "failed": failed})
            self.onQueueUpdate.emit({"completed": completed, "total": total, "failed": failed})
        threading.Thread(target=_batch, daemon=True).start()

    # ── Local Files ──
    @Slot(result=list)
    def getLocalFiles(self):
        files = []
        download_dir = get_download_dir(self._settings)
        for f in sorted(download_dir.glob("*.mp3"), key=lambda p: p.stat().st_mtime, reverse=True):
            st = f.stat()
            files.append({"id": f.stem, "filename": f.name, "size": st.st_size,
                          "date": f.name, "path": str(f)})
        return files

    @Slot(str, str)
    def deleteFile(self, fileId: str, filePath: str):
        try:
            Path(filePath).unlink(missing_ok=True)
        except Exception:
            pass

    @Slot(str, str, str)
    def renameFile(self, fileId: str, filePath: str, newName: str):
        try:
            p = Path(filePath)
            p.rename(p.parent / newName)
        except Exception:
            pass

    @Slot(str)
    def openFolder(self, filePath: str):
        folder = str(Path(windows_path_to_local(filePath)).parent if filePath else get_download_dir(self._settings))
        if sys.platform == "win32":
            os.startfile(folder)
        else:
            subprocess.Popen(["xdg-open", folder])

    # ── Proxy ──
    @Slot(result=list)
    def getProxyList(self):
        return self._settings.get("proxies", [])

    def _test_proxy_config(self, cfg: dict) -> dict:
        proto = (cfg.get("type") or "socks5").lower()
        host = cfg.get("host") or "127.0.0.1"
        port = int(cfg.get("port") or 10808)
        proxy_url = f"{proto}://{host}:{port}"
        started = perf_counter()
        try:
            resp = requests.get(
                DEFAULT_BASE_URL,
                proxies={"http": proxy_url, "https": proxy_url},
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
                timeout=10,
            )
            resp.raise_for_status()
            return {"status": "connected", "latencyMs": int((perf_counter() - started) * 1000), "error": ""}
        except Exception as e:
            return {"status": "error", "latencyMs": None, "error": str(e)}

    @Slot(str, result=dict)
    def addProxy(self, configJson: str):
        cfg = json.loads(configJson)
        proxies = self._settings.get("proxies", [])
        cfg["id"] = f"p{len(proxies)+1}"
        result = self._test_proxy_config(cfg)
        cfg.update(result)
        cfg["lastTestedAt"] = int(perf_counter())
        proxies.append(cfg)
        self._settings["proxies"] = proxies
        save_settings(self._settings)
        self.onProxyStatusChanged.emit({"id": cfg["id"], **result})
        return cfg

    @Slot(str)
    def removeProxy(self, proxyId: str):
        self._settings["proxies"] = [p for p in self._settings.get("proxies", []) if p.get("id") != proxyId]
        if self._settings.get("activeProxyId") == proxyId:
            self._settings["activeProxyId"] = None
        save_settings(self._settings)

    @Slot(str)
    def setActiveProxy(self, proxyId: str):
        self._settings["activeProxyId"] = proxyId
        save_settings(self._settings)
        selected = next((p for p in self._settings.get("proxies", []) if p.get("id") == proxyId), {})
        self.onProxyStatusChanged.emit({"id": proxyId, "status": selected.get("status", "unknown"), "latencyMs": selected.get("latencyMs")})

    @Slot(str, result=dict)
    def testProxy(self, proxyId: str):
        proxies = self._settings.get("proxies", [])
        for p in proxies:
            if p.get("id") == proxyId:
                result = self._test_proxy_config(p)
                p.update(result)
                p["lastTestedAt"] = int(perf_counter())
                save_settings(self._settings)
                self.onProxyStatusChanged.emit({"id": proxyId, **result})
                return {"id": proxyId, **result}
        return {"id": proxyId, "status": "error", "latencyMs": None, "error": "代理不存在"}

    # ── Settings ──
    @Slot(str)
    @Slot(dict)
    def saveSettings(self, settingsJson: str):
        try:
            updated = json.loads(settingsJson) if isinstance(settingsJson, str) else settingsJson
        except (json.JSONDecodeError, TypeError):
            return
        self._settings.update(updated)
        try:
            self._audio_output.setVolume(float(self._settings.get("playbackVolume", 0.5)))
        except (TypeError, ValueError):
            self._audio_output.setVolume(0.5)
        save_settings(self._settings)

    @Slot(float)
    def setPlaybackVolume(self, volume: float):
        try:
            normalized = max(0.0, min(1.0, float(volume)))
        except (TypeError, ValueError):
            normalized = 0.5
        self._settings["playbackVolume"] = normalized
        self._audio_output.setVolume(normalized)
        save_settings(self._settings)

    @Slot(str)
    def switchTheme(self, theme: str):
        self._settings["theme"] = theme
        save_settings(self._settings)

    @Slot(result=dict)
    def chooseDownloadDir(self):
        path = QFileDialog.getExistingDirectory(None, "选择下载目录", self._settings.get("downloadDir") or str(Path.home()))
        if not path:
            return {"path": "", "confirmed": False}
        path = windows_path_to_local(path)
        self._settings["downloadDir"] = path
        self._settings["downloadDirConfirmed"] = True
        get_download_dir(self._settings)
        save_settings(self._settings)
        return {"path": path, "confirmed": True}

    @Slot(str)
    def setCustomBackground(self, path: str):
        self._settings["customBgPath"] = windows_path_to_local(path)
        save_settings(self._settings)

    @Slot(result=dict)
    def chooseCustomBackground(self):
        path, _ = QFileDialog.getOpenFileName(
            None,
            "选择背景图片",
            str(Path.home()),
            "Images (*.png *.jpg *.jpeg *.bmp *.webp);;All Files (*)",
        )
        if not path:
            return {"path": ""}
        path = windows_path_to_local(path)
        self._settings["customBgPath"] = path
        save_settings(self._settings)
        return {"path": path}

    @Slot(result=dict)
    def getSettings(self):
        settings = dict(self._settings)
        for key in ("downloadDir", "customBgPath"):
            if settings.get(key):
                settings[key] = windows_path_to_local(settings[key])
        return settings

    @Slot(result=str)
    def debugCustomBackgroundPath(self):
        path = self._settings.get("customBgPath") or ""
        print(f"[Settings] debugCustomBackgroundPath -> {path!r}", flush=True)
        return windows_path_to_local(path) if path else ""

# ─── Main Window ──────────────────────────────────────────
class AppWebPage(QWebEnginePage):
    def javaScriptConsoleMessage(self, level, message, lineNumber, sourceID):
        print(f"[JS:{lineNumber}] {message}", flush=True)

class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("MyInstants Downloader")
        self.resize(1200, 800)
        self.setMinimumSize(800, 600)

        self.bridge = BackendBridge()
        self.channel = QWebChannel()
        self.channel.registerObject("backend", self.bridge)

        profile = QWebEngineProfile.defaultProfile()
        profile.setHttpCacheType(QWebEngineProfile.HttpCacheType.NoCache)
        profile.clearHttpCache()

        self.view = QWebEngineView()
        self.view.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self.view.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, False)
        self.view.setStyleSheet("background: #0a0a18;")
        self.view.setPage(AppWebPage(profile, self.view))
        self.view.page().setBackgroundColor(QColor("#0a0a18"))
        self.view.page().setWebChannel(self.channel)
        self.view.load(QUrl.fromLocalFile(str(INDEX_HTML.resolve())))
        print(f"[MyInstants] build={APP_BUILD}", flush=True)
        print(f"[MyInstants] settings_file={SETTINGS_FILE}", flush=True)
        print(f"[MyInstants] chromium_flags={os.environ.get('QTWEBENGINE_CHROMIUM_FLAGS', '')}", flush=True)
        print(f"[MyInstants] frontend={INDEX_HTML.resolve()}", flush=True)
        self.setCentralWidget(self.view)

    def closeEvent(self, event):
        TEMP_DIR.mkdir(exist_ok=True)
        for f in TEMP_DIR.iterdir():
            try: f.unlink()
            except: pass
        super().closeEvent(event)

def main():
    app = QApplication(sys.argv)
    app.setApplicationName("MyInstants Downloader")
    win = MainWindow()
    # 防闪烁：等页面首帧渲染完成后再显示窗口，避免 WebEngine 初始化期间的黑屏/闪帧
    win.view.loadFinished.connect(lambda _ok: win.show() if not win.isVisible() else None)
    # 兜底：6 秒内若仍未显示（加载异常），强制显示窗口
    QTimer.singleShot(6000, lambda: win.show() if not win.isVisible() else None)
    sys.exit(app.exec())

if __name__ == "__main__":
    main()
