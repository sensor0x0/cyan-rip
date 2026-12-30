from __future__ import annotations

import config
from cyan import console, download_resolved_single, resolve_and_download_playlist
from helpers import get_spotify_playlist, get_spotify_single, sanitize_filename


def download_single(url: str) -> None:
    console.print(f"[cyan]Fetching Spotify metadata:[/cyan] {url}")
    download_resolved_single(get_spotify_single(url))


def download_playlist(url: str) -> None:
    console.print(f"[cyan]Fetching Spotify playlist:[/cyan] {url}")
    playlist = get_spotify_playlist(url)
    if not playlist.tracks:
        console.print("[yellow]No tracks found in Spotify playlist.[/yellow]")
        return
    console.print(f"[green]Found {len(playlist.tracks)} tracks in[/green] {playlist.name}")
    resolve_and_download_playlist(
        playlist.tracks,
        output_dir=config.get("downloads_dir") / sanitize_filename(playlist.name),
    )
