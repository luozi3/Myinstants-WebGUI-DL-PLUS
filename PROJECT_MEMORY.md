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

- Backend build marker: `APP_BUILD = "2026-06-28-webengine-backgrounding-flags"`
- Frontend build marker: `UI_BUILD = "2026-06-28-browser-demo-mode"`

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
- `2026-06-28`: changed `QWebEngineView`/page background from transparent to opaque `#0a0a18` to avoid Windows WebEngine transparent-composition flicker during foreground/background transitions.
- `2026-06-28`: isolated remaining GUI flicker to dynamic background/filter composition; liquid canvas now renders a static frame so SVG liquid glass samples a stable background.
- `2026-06-28`: rebuilt sound cards around the `archisvaze/liquid-glass` SVG component structure: card container keeps only size/radius/isolation/outer shadow, `::before` owns tint + inner shadow, and `::after` owns `backdrop-filter: url(#liquid-glass-filter)`.
- `2026-06-28`: moved settings persistence to a user config directory with legacy migration, split frosted-glass and liquid-glass tuning, added floating tuning panels, and hide the generated default blob background whenever a custom background is active.
- `2026-06-28`: fixed frontend startup ordering so `backend-ready` is listened for before bridge initialization and kept `getSettings()` application independent from optional debug background lookup. The hover-transform flicker hypothesis was rejected by Windows testing and the hover card effects were restored.
- `2026-06-28`: added browser-only `?demo=1` fallback data so `frontend/index.html` can be opened directly in Chrome with cards for flicker comparison against Qt WebEngine.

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
