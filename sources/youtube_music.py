from __future__ import annotations

import config
from cyan import console, download_resolved_single, resolve_and_download_playlist
from helpers import get_ytm_playlist, get_ytm_single, sanitize_filename


def download_single(url: str) -> None:
    console.print(f"[cyan]Fetching YouTube Music metadata:[/cyan] {url}")
    download_resolved_single(get_ytm_single(url))


def download_playlist(url: str) -> None:
    console.print(f"[cyan]Fetching YouTube Music playlist:[/cyan] {url}")
    playlist = get_ytm_playlist(url)
    if not playlist.tracks:
        console.print("[yellow]No tracks found in YouTube Music playlist.[/yellow]")
        return
    console.print(f"[green]Found {len(playlist.tracks)} tracks in[/green] {playlist.name}")
    resolve_and_download_playlist(
        playlist.tracks,
        output_dir=config.get("downloads_dir") / sanitize_filename(playlist.name),
    )
