# Contributing

`cyan-rip` automates live frontends (`cyan-dl.pages.dev`, Amazon Music, and Spotify), so site updates will break things from time to time. If something stops working, please open an issue or send a PR.

## Where to look when something breaks

- `cyan.py`: `URL_INPUT_SELECTOR`, `ARCHIVE_BUTTON_SELECTOR`, `DOWNLOAD_BUTTON_SELECTOR`, and the settle wait in `Cyan.download`.
- `config.py` and `main.py`: `CYAN_STORAGE_KEY` and `CYAN_CHOICES` if `cyan-dl` changes its `localStorage` settings.
- `helpers.py`:
  - Amazon Music: `_SHADOW_CARDS_JS`, `_WAIT_LINK_JS`, and `_SCROLL_AMAZON_JS`.
  - Spotify: `_fetch_spotify_embed` and `_collect_pathfinder_tracks`.
  - YouTube Music: `get_ytm_single` and `get_ytm_playlist` (or updating `ytmusicapi`).

## Issues

Include the platform, whether you ran `Single / Album` or `Playlist`, and the error output. Turning off `Headless` in `Settings` is usually the fastest way to see what changed in Firefox.

## Pull requests

Keep changes small and easy to read.

Run the offline tests before opening a PR:

```bash
python -m unittest test_helpers.py -v
```
