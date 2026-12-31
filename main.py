from __future__ import annotations

from pathlib import Path
from typing import Any

import questionary
import typer
from rich.console import Console

import config
from helpers import detect_source, is_ambiguous_ytm_url
from sources import amazon_music, spotify, youtube_music

console = Console()
app = typer.Typer(add_completion=False)

SOURCES = {
    "amazon": amazon_music,
    "spotify": spotify,
    "ytm": youtube_music,
}

CYAN_CHOICES = {
    "region": ("Region", ["AUTO", "GB", "AU", "IN", "JP"]),
    "codec": (
        "Audio format",
        [
            questionary.Choice("FLAC (flac)", value="flac"),
            questionary.Choice("Opus (opus)", value="opus"),
            questionary.Choice("Dolby Atmos (ec-3)", value="ec-3"),
            questionary.Choice("360 Reality Audio (mha1)", value="mha1"),
            questionary.Choice("360 Reality Audio (mhm1)", value="mhm1"),
        ],
    ),
    "flacQuality": (
        "FLAC quality",
        [
            questionary.Choice("Highest available", value="best"),
            questionary.Choice("CD", value="cd"),
        ],
    ),
    "spatialQuality": (
        "360 quality",
        [
            questionary.Choice("Highest (~1.6 Mbps)", value="best"),
            questionary.Choice("High (~1.1 Mbps)", value="level:3"),
            questionary.Choice("Medium (~675 kbps)", value="level:2"),
            questionary.Choice("Lowest (~340 kbps)", value="level:1"),
        ],
    ),
    "embeddedLyrics": ("Embed lyrics", ["synced", "unsynced", "off"]),
    "sidecarLyrics": ("Lyrics file (.lrc)", ["synced", "unsynced", "off"]),
}

INT_FIELDS = {
    "match_concurrency": ("Match concurrency", 1),
    "download_concurrency": ("Download concurrency", 1),
    "download_settle_ms": ("Settle wait (ms)", 0),
}


def configure_settings() -> None:
    while True:
        settings = config.load_settings()
        cyan_cfg = dict(settings["cyan_settings"])

        menu = [
            questionary.Choice(f"Amazon domain ({settings['amazon_domain']})", value="amazon_domain"),
            questionary.Choice(f"Headless ({settings['headless']})", value="headless"),
            *[
                questionary.Choice(f"{label} ({settings[key]})", value=key)
                for key, (label, _) in INT_FIELDS.items()
            ],
            *[
                questionary.Choice(f"{label} ({cyan_cfg.get(key, 'default')})", value=key)
                for key, (label, _) in CYAN_CHOICES.items()
            ],
            questionary.Choice(
                f"Format fallback ({cyan_cfg.get('formatFallback', 'default')})",
                value="formatFallback",
            ),
            questionary.Choice("Reset defaults", value="reset"),
            questionary.Choice("Back", value="back"),
        ]
        choice = questionary.select("Settings:", choices=menu).ask()
        if not choice or choice == "back":
            return

        if choice == "reset":
            if config.SETTINGS_FILE.exists():
                config.SETTINGS_FILE.unlink()
            continue

        if choice == "amazon_domain":
            domain = questionary.select(
                "Amazon domain:",
                choices=["music.amazon.co.uk", "music.amazon.com", "Custom..."],
            ).ask()
            if not domain:
                continue
            if domain == "Custom...":
                domain = questionary.text("Domain:", default=settings["amazon_domain"]).ask()
                if not domain:
                    continue
            settings["amazon_domain"] = config.normalize_domain(domain)
        elif choice == "headless":
            val = questionary.confirm("Run browser headless?", default=bool(settings["headless"])).ask()
            if val is None:
                continue
            settings["headless"] = val
        elif choice in INT_FIELDS:
            label, minimum = INT_FIELDS[choice]
            current = settings[choice]
            raw = questionary.text(f"{label} (min {minimum}):", default=str(current)).ask()
            if raw is None:
                continue
            try:
                parsed = int(raw.strip())
            except ValueError:
                console.print(f"[red]Not a number:[/red] {raw}")
                continue
            if parsed < minimum:
                console.print(f"[red]Must be at least {minimum}.[/red]")
                continue
            settings[choice] = parsed
        elif choice == "formatFallback":
            val = questionary.confirm(
                "Format fallback?",
                default=bool(cyan_cfg.get("formatFallback", False)),
            ).ask()
            if val is None:
                continue
            cyan_cfg["formatFallback"] = val
        elif choice in CYAN_CHOICES:
            label, options = CYAN_CHOICES[choice]
            val = questionary.select(f"{label}:", choices=options).ask()
            if val is None:
                continue
            cyan_cfg[choice] = val

        settings["cyan_settings"] = cyan_cfg
        config.save_settings(settings)


def _run_url(url: str, *, force: str | None = None) -> None:
    platform, kind = detect_source(url, force=force)
    source = SOURCES[platform]
    if kind == "playlist":
        source.download_playlist(url)
    else:
        source.download_single(url)


def _interactive_menu() -> None:
    while True:
        choice = questionary.select(
            "cyan-rip:",
            choices=[
                questionary.Choice("Download", value="download"),
                questionary.Choice("Settings", value="settings"),
                questionary.Choice("Exit", value="exit"),
            ],
        ).ask()
        if not choice or choice == "exit":
            return
        if choice == "settings":
            configure_settings()
            continue

        url = (questionary.text("Enter URL:").ask() or "").strip()
        if not url:
            continue

        force = None
        if is_ambiguous_ytm_url(url):
            force = questionary.select(
                "Download track or playlist?",
                choices=[
                    questionary.Choice("Track", value="single"),
                    questionary.Choice("Playlist", value="playlist"),
                ],
            ).ask()
            if not force:
                continue

        _run_url(url, force=force)
        return


@app.command()
def cli(
    url: str | None = typer.Argument(None, help="Track, album, or playlist URL. Omit for menu."),
    playlist: bool = typer.Option(False, "--playlist", help="Treat URL as a playlist."),
    single: bool = typer.Option(False, "--single", help="Treat URL as a single or album."),
    out: Path | None = typer.Option(None, "-o", "--out", help="Output directory."),
    domain: str | None = typer.Option(None, "--domain", help="Amazon Music domain."),
    codec: str | None = typer.Option(None, "--codec", help="flac, opus, ec-3, mha1, mhm1."),
    quality: str | None = typer.Option(None, "--quality", help="FLAC quality: best, cd."),
    region: str | None = typer.Option(None, "--region", help="AUTO, GB, AU, IN, JP."),
    lyrics: str | None = typer.Option(None, "--lyrics", help=".lrc file: synced, unsynced, off."),
    embed_lyrics: str | None = typer.Option(None, "--embed-lyrics", help="synced, unsynced, off."),
    fallback: bool | None = typer.Option(None, "--fallback/--no-fallback", help="Format fallback."),
    match_concurrency: int | None = typer.Option(None, "--match-concurrency", min=1, help="Search tabs."),
    download_concurrency: int | None = typer.Option(None, "--download-concurrency", min=1, help="Download tabs."),
    settle_ms: int | None = typer.Option(None, "--settle-ms", min=0, help="Settle wait in ms."),
    headless: bool | None = typer.Option(None, "--headless/--no-headless", help="Run browser headless."),
    no_retry: bool = typer.Option(False, "--no-retry", help="Skip manual URL retry prompts."),
) -> None:
    if playlist and single:
        console.print("[red]Error:[/red] Cannot use --playlist and --single together.")
        raise typer.Exit(code=1)

    overrides: dict[str, Any] = {}
    if out is not None:
        overrides["downloads_dir"] = str(out.expanduser().resolve())
    if domain is not None:
        overrides["amazon_domain"] = domain
    if match_concurrency is not None:
        overrides["match_concurrency"] = match_concurrency
    if download_concurrency is not None:
        overrides["download_concurrency"] = download_concurrency
    if settle_ms is not None:
        overrides["download_settle_ms"] = settle_ms
    if headless is not None:
        overrides["headless"] = headless
    if no_retry:
        overrides["interactive_retry"] = False

    cyan_overrides = {
        k: v
        for k, v in {
            "codec": codec,
            "flacQuality": quality,
            "region": region,
            "sidecarLyrics": lyrics,
            "embeddedLyrics": embed_lyrics,
            "formatFallback": fallback,
        }.items()
        if v is not None
    }
    if cyan_overrides:
        overrides["cyan_settings"] = cyan_overrides

    try:
        with config.override_settings(overrides):
            if url is None:
                _interactive_menu()
                return
            force = "playlist" if playlist else ("single" if single else None)
            _run_url(url.strip(), force=force)
    except KeyboardInterrupt:
        console.print("\n[yellow]Cancelled.[/yellow]")
        raise typer.Exit(code=130)
    except (ValueError, RuntimeError) as exc:
        console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=1)


def main() -> None:
    app()


if __name__ == "__main__":
    main()
