"""Native Qt Quick front end for the NTS Pi Player.

A drop-in replacement for the Chromium kiosk: it talks to the same
FastAPI backend over the same WebSocket protocol, so the backend, the
encoder handling and the browser UI (still useful from a laptop on the
LAN) are all unchanged.

Run on the Pi via qtui/run.sh (sets up eglfs, rotation and scaling).
Run on a desktop for development with:

    python3 -m qtui.main            # windowed, 853x480 logical

Environment:
    NTS_BACKEND_WS      WebSocket URL of the backend (default ws://127.0.0.1:8000/ws)
    NTS_UI_ROTATION     0 / 90 / 180 / 270 — rotate the whole UI clockwise
    NTS_UI_FULLSCREEN   1 to open fullscreen (run.sh sets this)
"""

import os
import sys
from pathlib import Path

from PySide6.QtCore import QStandardPaths, QUrl
from PySide6.QtGui import QFontDatabase, QGuiApplication
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkDiskCache
from PySide6.QtQml import QQmlApplicationEngine, QQmlNetworkAccessManagerFactory

HERE = Path(__file__).resolve().parent
QML_DIR = HERE / "qml"
FONTS_DIR = HERE / "fonts"

DEFAULT_BACKEND_WS = "ws://127.0.0.1:8000/ws"
ARTWORK_CACHE_BYTES = 200 * 1024 * 1024


class CachingNamFactory(QQmlNetworkAccessManagerFactory):
    """Gives QML's image loader an on-disk HTTP cache, so NTS artwork that
    has been seen once loads from the SD card instead of the network —
    including across restarts."""

    def __init__(self, cache_dir: Path) -> None:
        super().__init__()
        self._cache_dir = str(cache_dir)

    def create(self, parent):
        nam = QNetworkAccessManager(parent)
        cache = QNetworkDiskCache(nam)
        cache.setCacheDirectory(self._cache_dir)
        cache.setMaximumCacheSize(ARTWORK_CACHE_BYTES)
        nam.setCache(cache)
        return nam


def _load_bundled_fonts() -> None:
    # Optional: drop Inter .ttf/.otf files into qtui/fonts/ if the system
    # doesn't have it (on the Pi, `apt install fonts-inter` covers it).
    if not FONTS_DIR.is_dir():
        return
    for f in sorted(FONTS_DIR.iterdir()):
        if f.suffix.lower() in (".ttf", ".otf"):
            QFontDatabase.addApplicationFont(str(f))


def _rotation_from_env() -> int:
    try:
        r = int(os.getenv("NTS_UI_ROTATION", "0")) % 360
    except ValueError:
        return 0
    return r if r in (0, 90, 180, 270) else 0


def create_engine(app: QGuiApplication) -> QQmlApplicationEngine:
    _load_bundled_fonts()

    cache_root = Path(
        QStandardPaths.writableLocation(QStandardPaths.StandardLocation.CacheLocation)
        or (Path.home() / ".cache")
    )
    cache_dir = cache_root / "nts-pi-player" / "artwork"
    cache_dir.mkdir(parents=True, exist_ok=True)

    engine = QQmlApplicationEngine()
    engine._nam_factory = CachingNamFactory(cache_dir)  # keep a Python ref alive
    engine.setNetworkAccessManagerFactory(engine._nam_factory)

    engine.setInitialProperties({
        "backendUrl": os.getenv("NTS_BACKEND_WS", DEFAULT_BACKEND_WS),
        "uiRotation": _rotation_from_env(),
        "startFullscreen": os.getenv("NTS_UI_FULLSCREEN", "0") == "1",
    })
    engine.load(QUrl.fromLocalFile(str(QML_DIR / "Main.qml")))
    return engine


def main() -> int:
    app = QGuiApplication(sys.argv)
    app.setApplicationName("nts-pi-player")
    app.setOrganizationName("nts-pi-player")
    engine = create_engine(app)
    if not engine.rootObjects():
        return 1
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
