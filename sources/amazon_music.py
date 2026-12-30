from __future__ import annotations

import asyncio

import config
from cyan import console, download_batch, download_song
from helpers import AmazonSession, Playlist, extract_amazon_domain, sanitize_filename


async def _fetch_playlist(url: str) -> Playlist:
    async with AmazonSession(domain=extract_amazon_domain(url)) as session:
        return await session.get_amazon_playlist(url)


def download_single(url: str) -> None:
    console.print(f"[cyan]Downloading from Amazon Music:[/cyan] {url}")
    download_song(url, multi_file="/albums/" in url and "trackAsin=" not in url)


def download_playlist(url: str) -> None:
    console.print(f"[cyan]Extracting Amazon Music playlist:[/cyan] {url}")
    playlist = asyncio.run(_fetch_playlist(url))
    if not playlist.tracks:
        console.print("[yellow]No tracks found in playlist.[/yellow]")
        return
    console.print(f"[green]Found {len(playlist.tracks)} tracks in[/green] {playlist.name}")
    download_batch(playlist.tracks, output_dir=config.get("downloads_dir") / sanitize_filename(playlist.name))
