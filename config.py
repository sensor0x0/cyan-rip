from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

SETTINGS_FILE = Path(__file__).resolve().parent / "settings.json"
CYAN_BASE_URL = "https://cyan-dl.pages.dev/"
CYAN_STORAGE_KEY = "cyanSettings"
PAGE_TIMEOUT_MS = 30000
MIN_MATCH_SCORE = 0.55

DEFAULTS: dict[str, Any] = {
    "amazon_domain": "music.amazon.co.uk",
    "downloads_dir": str(Path("downloads").resolve()),
    "headless": True,
    "match_concurrency": 3,
    "download_concurrency": 2,
    "download_settle_ms": 3000,
    "interactive_retry": True,
    # Empty by default so cyan-dl loads its own defaults until overridden.
    "cyan_settings": {},
}

_overrides: dict[str, Any] = {}


@contextmanager
def override_settings(overrides: dict[str, Any]) -> Iterator[None]:
    global _overrides
    prev = _overrides
    merged = dict(prev)
    merged_cyan = dict(prev.get("cyan_settings") or {})
    for k, v in overrides.items():
        if k == "cyan_settings" and isinstance(v, dict):
            merged_cyan.update(v)
        else:
            merged[k] = v
    if merged_cyan:
        merged["cyan_settings"] = merged_cyan
    _overrides = merged
    try:
        yield
    finally:
        _overrides = prev

_INT_MINS = {
    "match_concurrency": 1,
    "download_concurrency": 1,
    "download_settle_ms": 0,
}


def normalize_domain(domain: str) -> str:
    cleaned = domain.strip()
    if "://" in cleaned:
        cleaned = cleaned.split("://", 1)[1]
    return cleaned.split("/", 1)[0].strip().lower() or DEFAULTS["amazon_domain"]


def _clamp_int(value: Any, default: int, minimum: int) -> int:
    try:
        return max(minimum, int(value))
    except (TypeError, ValueError):
        return default


def _lyrics_mode(embedded: str, sidecar: str) -> str:
    emb, side = embedded != "off", sidecar != "off"
    if emb and side:
        return "both"
    if emb:
        return "embedded"
    if side:
        return "sidecar"
    return "off"


def load_settings() -> dict[str, Any]:
    data = dict(DEFAULTS)
    data["cyan_settings"] = {}

    if SETTINGS_FILE.is_file():
        try:
            raw = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"Failed to read {SETTINGS_FILE}: {exc}") from exc

        if isinstance(raw, dict):
            raw_cyan = raw.get("cyan_settings")
            for k, v in raw.items():
                if k != "cyan_settings" and k in DEFAULTS:
                    data[k] = v
            if isinstance(raw_cyan, dict):
                data["cyan_settings"] = dict(raw_cyan)

    if _overrides:
        for k, v in _overrides.items():
            if k == "cyan_settings" and isinstance(v, dict):
                data["cyan_settings"] = {**data["cyan_settings"], **v}
            elif k in DEFAULTS:
                data[k] = v

    data["amazon_domain"] = normalize_domain(str(data.get("amazon_domain") or ""))
    for key, minimum in _INT_MINS.items():
        data[key] = _clamp_int(data.get(key), DEFAULTS[key], minimum)
    return data


def save_settings(data: dict[str, Any]) -> None:
    payload = dict(data)
    if "amazon_domain" in payload:
        payload["amazon_domain"] = normalize_domain(str(payload["amazon_domain"]))
    for key, minimum in _INT_MINS.items():
        if key in payload:
            payload[key] = _clamp_int(payload[key], DEFAULTS[key], minimum)
    SETTINGS_FILE.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def get(key: str) -> Any:
    value = load_settings()[key]
    return Path(value).expanduser().resolve() if key == "downloads_dir" else value


def get_cyan_settings() -> dict[str, Any]:
    settings = dict(load_settings()["cyan_settings"])
    if not settings:
        return {}
    if ("embeddedLyrics" in settings or "sidecarLyrics" in settings) and "lyricsMode" not in settings:
        emb = str(settings.get("embeddedLyrics", "unsynced"))
        side = str(settings.get("sidecarLyrics", "synced"))
        settings["lyricsMode"] = _lyrics_mode(emb, side)
    # saveToDisk uses the File System Access API, which breaks Playwright download events.
    settings["saveToDisk"] = False
    return settings
