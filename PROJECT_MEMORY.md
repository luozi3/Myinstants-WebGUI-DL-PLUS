# MyInstants-App Project Memory

## Basic Info

- Project path on Windows: `C:\Users\luozi_sama\Desktop\MyInstants-App`
- Project path from WSL: `/mnt/c/Users/luozi_sama/Desktop/MyInstants-App`
- User tests on Windows; development commands often run from WSL.
- Windows launcher: `C:\Users\luozi_sama\Desktop\run_myinstants.bat`
- Main entrypoint: `main.py`
- Frontend entrypoint: `frontend/index.html`
- Settings file: `settings.json`

## Architecture

- Desktop app built with PySide6.
- UI is a local HTML/CSS/JS single-page frontend loaded by `QWebEngineView`.
- Python and JS communicate through `QWebChannel` exposed as `window.backend`.
- Python handles scraping, downloads, playback, filesystem operations, settings, and proxy tests.
- Frontend handles UI state, cards, pagination, settings controls, liquid-glass visuals, and event wiring.

## Current Build Marker

- Backend build marker: `APP_BUILD = "2026-06-28-wallpaper-removed"`
- Frontend build marker: `UI_BUILD = "2026-06-28-video-sink-overlay"`

## Current Decisions

- Wallpaper/background video module has been removed.
- Do not reintroduce Wallpaper Engine, system wallpaper sync, custom background image, or native video background without a new design review.
- Liquid glass controls remain, but they now affect only the app's visual styling, not any wallpaper/video layer.
- Right content cards use dynamic liquid glass.
- Left sidebar should remain regular frosted glass, not the heavier liquid-card treatment.

## Known User Requirements

- Implement generally usable behavior, not machine-specific demos.
- User develops in WSL but validates the app on Windows.
- Keep audio playback on `QMediaPlayer`.
- Proxy test UI should show success/failure and one-time latency from test, not "unknown".
- Pagination should support later pages with streaming/unknown total pages.

## Playback Notes

- Audio playback uses `QMediaPlayer`.
- MP3s with ID3 cover art can break playback; `prepare_mp3_for_playback()` strips ID3v2/ID3v1 metadata into temp `*.audio.mp3`.
- Old MCI/playsound style playback should not be restored.

## Recent Fixes

- `2026-06-28`: removed wallpaper/background video module after repeated layering, black-screen, and performance issues on Windows.
- `2026-06-28`: restored app to a plain `QWebEngineView` shell without native video/background stacking.

## Verification Commands

```bash
python3 -m py_compile main.py
python3 - <<'PY'
from pathlib import Path
s = Path('frontend/index.html').read_text(encoding='utf-8')
start = s.find('<script>') + len('<script>')
end = s.rfind('</script>')
Path('/tmp/myinstants-inline.js').write_text(s[start:end], encoding='utf-8')
PY
node --check /tmp/myinstants-inline.js
```
