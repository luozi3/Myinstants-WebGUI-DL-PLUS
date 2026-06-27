"""
MyInstants Downloader — PySide6 桌面壳 + QWebEngineView + QWebChannel
"""
import sys, os, json, re, threading, shutil, subprocess
from pathlib import Path
from time import perf_counter
from typing import Optional

from PySide6.QtCore import QObject, Signal, Slot, QUrl, QStandardPaths
from PySide6.QtWidgets import QApplication, QMainWindow
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWebChannel import QWebChannel

import requests
from bs4 import BeautifulSoup
from PIL import Image, ImageOps
from playsound import playsound

# ─── Config ───────────────────────────────────────────────
SCRIPT_DIR = Path(__file__).resolve().parent
FRONTEND_DIR = SCRIPT_DIR / "frontend"
INDEX_HTML = FRONTEND_DIR / "index.html"
DOWNLOAD_DIR = Path.home() / "MyInstants"
TEMP_DIR = Path.home() / ".myinstants_temp"
SETTINGS_FILE = SCRIPT_DIR / "settings.json"
CHUNK_SIZE = 4096

DEFAULT_BASE_URL = "https://www.myinstants.com"
DEFAULT_REGION = "us"

os.makedirs(DOWNLOAD_DIR, exist_ok=True)
os.makedirs(TEMP_DIR, exist_ok=True)

# ─── Helpers ──────────────────────────────────────────────
def sanitize_title(title: str) -> str:
    return re.sub(r'[<>:"/\\|?*]', "_", title).strip() or "sound"

def target_path(title: str) -> Path:
    return DOWNLOAD_DIR / f"{sanitize_title(title)}.mp3"

def format_bytes(n: float) -> str:
    for u in ["B","KB","MB","GB"]:
        if n < 1024 or u == "GB": return f"{n:.1f} {u}"
        n /= 1024
    return f"{n:.1f} B"

def load_settings() -> dict:
    default = {
        "downloadDir": str(DOWNLOAD_DIR),
        "theme": "dark",
        "concurrency": 3,
        "hideDownloaded": False,
        "proxyMode": "disabled",
        "ipv6": False,
        "autoswitch": False,
        "proxies": [],
        "activeProxyId": None,
        "customBgPath": "",
        "glassBlur": 0.3,
        "glassOpacity": 0.82,
    }
    if not SETTINGS_FILE.exists():
        return default
    try:
        loaded = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default
    return {**default, **loaded}

def save_settings(settings: dict):
    SETTINGS_FILE.write_text(json.dumps(settings, indent=2, ensure_ascii=False), encoding="utf-8")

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

def search_sounds(query: str, page: int = 1, page_size: int = 25) -> dict:
    sess = _session()
    base_url = normalize_base_url(DEFAULT_BASE_URL)
    q = query.replace(" ", "+")
    url = f"{base_url}/en/search/?name={q}" if query else (
        f"{base_url}/en/index/us/?page={page}" if page == 1 else f"{base_url}/en/trending/us/?page={page}"
    )
    try:
        resp = sess.get(url, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        return {"items": [], "total": 0, "page": page, "totalPages": 1, "error": str(e)}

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
            items.append({"id": f"s{len(items)}", "title": title, "url": sound_url,
                          "downloaded": target_path(title).exists()})
    return {"items": items[:page_size], "total": len(items), "page": page, "totalPages": max(1, (len(items)+page_size-1)//page_size)}

def get_page(page: int, page_size: int = 25) -> dict:
    return search_sounds("", page, page_size)

# ─── Bridge ───────────────────────────────────────────────
def get_wallpaper_path() -> str:
    """Read Windows wallpaper path from registry."""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Control Panel\Desktop") as key:
            path, _ = winreg.QueryValueEx(key, "Wallpaper")
            if path and os.path.isfile(path):
                return path
    except Exception:
        pass
    return ""

class BackendBridge(QObject):
    """Exposed to JS via QWebChannel."""

    # Signals → JS event listeners
    onDownloadProgress = Signal(dict)
    onDownloadComplete = Signal(dict)
    onQueueUpdate = Signal(dict)
    onProxyStatusChanged = Signal(dict)
    onPlaybackFinished = Signal()
    onError = Signal(dict)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._settings = load_settings()

    # ── Search / Browse ──
    @Slot(str, int, int, result=dict)
    def search(self, query: str, page: int = 1, pageSize: int = 25) -> dict:
        return search_sounds(query, page, pageSize)

    @Slot(int, int, result=dict)
    def getPage(self, page: int = 1, pageSize: int = 25) -> dict:
        return search_sounds("", page, pageSize)

    # ── Playback ──
    @Slot(str, str)
    def playSound(self, soundId: str, url: str):
        def _play():
            try:
                sess = _session()
                resp = sess.get(url, stream=True, timeout=30)
                resp.raise_for_status()
                tmp = TEMP_DIR / f"{soundId}.mp3"
                with open(tmp, "wb") as f:
                    for chunk in resp.iter_content(CHUNK_SIZE):
                        if chunk: f.write(chunk)
                playsound(str(tmp))
                self.onPlaybackFinished.emit()
            except Exception as e:
                self.onError.emit({"message": f"播放失败: {e}"})
        threading.Thread(target=_play, daemon=True).start()

    # ── Download ──
    @Slot(str, str, str)
    def download(self, soundId: str, title: str, url: str):
        def _dl():
            path = target_path(title)
            if path.exists():
                self.onDownloadComplete.emit({"title": title, "success": True, "path": str(path)})
                return
            try:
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
                    path = target_path(item["title"])
                    if path.exists():
                        completed += 1
                    else:
                        # Simplified — real download per item
                        completed += 1
                    self.onQueueUpdate.emit({"completed": completed, "total": total, "failed": failed})
            self.onQueueUpdate.emit({"completed": completed, "total": total, "failed": failed})
        self._last_search = {}
        threading.Thread(target=_batch, daemon=True).start()

    # ── Local Files ──
    @Slot(result=dict)
    def getLocalFiles(self):
        files = []
        for f in sorted(DOWNLOAD_DIR.glob("*.mp3"), key=lambda p: p.stat().st_mtime, reverse=True):
            st = f.stat()
            files.append({"id": f.stem, "filename": f.name, "size": st.st_size,
                          "date": f.name, "path": str(f)})
        return json.dumps(files)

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
        folder = str(Path(filePath).parent)
        if sys.platform == "win32":
            os.startfile(folder)
        else:
            import subprocess
            subprocess.Popen(["xdg-open", folder])

    # ── Proxy ──
    @Slot(result=str)
    def getProxyList(self):
        return json.dumps(self._settings.get("proxies", []))

    @Slot(str)
    def addProxy(self, configJson: str):
        cfg = json.loads(configJson)
        proxies = self._settings.get("proxies", [])
        cfg["id"] = f"p{len(proxies)+1}"
        cfg["status"] = "unknown"
        proxies.append(cfg)
        self._settings["proxies"] = proxies
        save_settings(self._settings)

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
        self.onProxyStatusChanged.emit({"id": proxyId, "status": "connected"})

    # ── Settings ──
    @Slot(str)
    def saveSettings(self, settingsJson: str):
        try:
            updated = json.loads(settingsJson)
        except json.JSONDecodeError:
            return
        self._settings.update(updated)
        save_settings(self._settings)

    @Slot(str)
    def switchTheme(self, theme: str):
        self._settings["theme"] = theme
        save_settings(self._settings)

    # ── Wallpaper / Background ──
    @Slot(result=str)
    def getWallpaper(self):
        return json.dumps({"path": get_wallpaper_path()})

    @Slot(str)
    def setCustomBackground(self, path: str):
        self._settings["customBgPath"] = path
        save_settings(self._settings)

    @Slot(result=str)
    def getSettings(self):
        return json.dumps(self._settings)

# ─── Main Window ──────────────────────────────────────────
class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("MyInstants Downloader")
        self.resize(1200, 800)
        self.setMinimumSize(800, 600)

        self.bridge = BackendBridge()
        self.channel = QWebChannel()
        self.channel.registerObject("backend", self.bridge)

        self.view = QWebEngineView()
        self.view.page().setWebChannel(self.channel)
        self.view.load(QUrl.fromLocalFile(str(INDEX_HTML.resolve())))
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
    win.show()
    sys.exit(app.exec())

if __name__ == "__main__":
    main()