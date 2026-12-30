from __future__ import annotations

import questionary
from rich.console import Console

import config
from sources import amazon_music, spotify, youtube_music

console = Console()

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


def main() -> None:
    try:
        while True:
            source = questionary.select(
                "Choose your platform:",
                choices=[
                    questionary.Choice("Amazon Music", value=amazon_music),
                    questionary.Choice("Spotify", value=spotify),
                    questionary.Choice("YouTube Music", value=youtube_music),
                    questionary.Choice("Settings", value="settings"),
                    questionary.Choice("Exit", value="exit"),
                ],
            ).ask()
            if not source or source == "exit":
                return
            if source == "settings":
                configure_settings()
                continue

            action = questionary.select(
                "What are you downloading?",
                choices=[
                    questionary.Choice("Single / Album", value=source.download_single),
                    questionary.Choice("Playlist", value=source.download_playlist),
                ],
            ).ask()
            if not action:
                continue

            url = (questionary.text("Enter URL:").ask() or "").strip()
            if url:
                action(url)
                return
    except KeyboardInterrupt:
        console.print("\n[yellow]Cancelled.[/yellow]")
    except (ValueError, RuntimeError) as exc:
        console.print(f"[red]Error:[/red] {exc}")


if __name__ == "__main__":
    main()
