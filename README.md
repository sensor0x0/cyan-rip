# cyan-rip

CLI wrapper for [cyan-dl.pages.dev](https://cyan-dl.pages.dev). Downloads singles, albums, and playlists from Amazon Music, Spotify, and YouTube Music.

Spotify and YouTube Music links are resolved to Amazon Music URLs before hitting cyan-dl.

## Setup

Python 3.10+ and Playwright Firefox:

```bash
git clone https://github.com/sensor0x0/cyan-rip.git
cd cyan-rip
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
playwright install firefox
```

## Usage

```bash
python main.py
```

Or pass a URL and flags directly for headless runs (does not overwrite `settings.json`):

```bash
python main.py <url> --codec opus -o ./music --no-retry
python main.py --help
```

- Amazon Music: track, album, or playlist URLs
- Spotify: track, album, or playlist URLs (`spotify.link` and `spotify:` URIs too)
- YouTube Music: track, album (`browse/MPREb_...` or `playlist?list=OLAK5uy_...`), or playlist URLs

Platform and single/playlist are auto-detected from the URL. Mixed YouTube `watch?v=...&list=...` links prompt once.

Tracks go to `downloads/`. Albums and playlists go to `downloads/<name>/`. Unmatched or failed tracks can be entered manually at the end of a playlist run.

## Settings

Pick `Settings` in the main menu to change the Amazon domain, headless mode, concurrency, settle wait, or cyan-dl options (region, codec, FLAC/360 quality, format fallback, lyrics). Changes write to `settings.json` (gitignored).

Until you override a cyan-dl option, `localStorage` is left untouched so cyan-dl uses its own defaults. Constants like `CYAN_STORAGE_KEY` live in `config.py`, and DOM selectors live at the top of `cyan.py`.

## Files

- `main.py`: CLI menu and settings loop
- `cyan.py`: Playwright runner for cyan-dl, batch queue, manual retries
- `helpers.py`: matching, Amazon scraping, Spotify/YTM lookups
- `config.py`: defaults and `settings.json` I/O
- `sources/`: platform entrypoints

## Notes

- Public playlists only. Spotify's embed endpoint caps at 100 tracks, so longer playlists scroll the full page in Firefox.
- Turn off `Lyrics file (.lrc)` in Settings to skip `.lrc` downloads and the extra per-track wait.
- `saveToDisk` is forced `false` inside Playwright because Firefox headless downloads do not use the File System Access API.
- If Amazon Music throws a CAPTCHA, lower `match_concurrency` or turn off `Headless` in Settings.

## Contributing

Site updates can break selectors or metadata lookups. If something breaks, open an issue or a PR; see [CONTRIBUTING.md](CONTRIBUTING.md) for where things live.
