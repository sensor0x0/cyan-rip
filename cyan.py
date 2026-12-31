from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import questionary
from playwright.async_api import Download, Page, async_playwright
from rich.console import Console
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeElapsedColumn,
)
from rich.table import Table

import config
from helpers import (
    Album,
    AmazonSession,
    Track,
    dedupe_tracks,
    normalize_text,
    sanitize_filename,
    strip_track_noise,
    strip_ytm_artist_noise,
)

# Top-level so selectors are easy to fix if cyan-dl changes its markup.
BASE_URL = config.CYAN_BASE_URL
URL_INPUT_SELECTOR = "#urlInput"
ARCHIVE_BUTTON_SELECTOR = "#archiveButton"
DOWNLOAD_BUTTON_SELECTOR = "button.album-download"

console = Console()


def build_local_storage_init_script(storage_key: str, settings: dict[str, Any]) -> str:
    return f"window.localStorage.setItem({json.dumps(storage_key)}, {json.dumps(json.dumps(settings))});"


def expected_download_count(cyan_settings: dict[str, Any], *, multi_file: bool) -> int | None:
    if multi_file:
        return None
    return 1 if cyan_settings.get("sidecarLyrics") == "off" else 2


async def _abort_cyan_fonts(route) -> None:
    # Only block fonts; blocking images or fetch can break cover art embedding.
    if route.request.resource_type == "font":
        await route.abort()
    else:
        await route.continue_()


def _make_progress() -> Progress:
    return Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        MofNCompleteColumn(),
        TimeElapsedColumn(),
        console=console,
    )


class Cyan:
    def __init__(
        self,
        *,
        base_url: str | None = None,
        headless: bool | None = None,
        storage_key: str | None = None,
        cyan_settings: dict[str, Any] | None = None,
    ) -> None:
        cfg = config.load_settings()
        self.base_url = base_url or BASE_URL
        self.headless = bool(cfg["headless"]) if headless is None else headless
        self.storage_key = storage_key or config.CYAN_STORAGE_KEY
        self.settle_ms = int(cfg["download_settle_ms"])
        self.cyan_settings = dict(cyan_settings) if cyan_settings is not None else config.get_cyan_settings()
        self._pw = self._browser = self._context = None
        self._page: Page | None = None

    async def __aenter__(self) -> "Cyan":
        self._pw = await async_playwright().start()
        self._browser = await self._pw.firefox.launch(headless=self.headless)
        self._context = await self._browser.new_context(accept_downloads=True)
        if self.cyan_settings:
            await self._context.add_init_script(build_local_storage_init_script(self.storage_key, self.cyan_settings))
        await self._context.route("**/*", _abort_cyan_fonts)
        self._page = await self.new_page()
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._browser:
            await self._browser.close()
        if self._pw:
            await self._pw.stop()
        self._pw = self._browser = self._context = self._page = None

    async def new_page(self) -> Page:
        if not self._context:
            raise RuntimeError("Cyan must be used as an async context manager.")
        page = await self._context.new_page()
        page.set_default_timeout(config.PAGE_TIMEOUT_MS)
        return page

    @property
    def page(self) -> Page:
        if not self._page:
            raise RuntimeError("Cyan must be used as an async context manager.")
        return self._page

    async def download(
        self,
        url: str,
        output_dir: Path | None = None,
        *,
        multi_file: bool = False,
        page: Page | None = None,
        quiet: bool = False,
    ) -> list[Path]:
        active = page or self.page
        target_dir = (output_dir or config.get("downloads_dir")).resolve()
        target_dir.mkdir(parents=True, exist_ok=True)

        await active.goto(self.base_url, wait_until="domcontentloaded", timeout=config.PAGE_TIMEOUT_MS)
        await active.locator(URL_INPUT_SELECTOR).fill(url)
        await active.locator(ARCHIVE_BUTTON_SELECTOR).click()
        await active.locator(DOWNLOAD_BUTTON_SELECTOR).wait_for(state="visible", timeout=config.PAGE_TIMEOUT_MS)

        downloads: list[Download] = []
        on_download = downloads.append
        active.on("download", on_download)
        try:
            await active.locator(DOWNLOAD_BUTTON_SELECTOR).click()

            waited = 0
            while not downloads and waited < config.PAGE_TIMEOUT_MS:
                await active.wait_for_timeout(250)
                waited += 250
            if not downloads:
                raise RuntimeError(f"No download started from cyan-dl for: {url}")

            expected = expected_download_count(self.cyan_settings, multi_file=multi_file)
            if expected == 2 and self.settle_ms > 0:
                elapsed = 0
                while len(downloads) < 2 and elapsed < self.settle_ms:
                    step = min(150, self.settle_ms - elapsed)
                    await active.wait_for_timeout(step)
                    elapsed += step
            elif expected is None and self.settle_ms > 0:
                # For albums, keep waiting while new files are still coming in.
                idle, last_count = 0, len(downloads)
                while idle < self.settle_ms:
                    step = min(200, self.settle_ms - idle)
                    await active.wait_for_timeout(step)
                    if len(downloads) > last_count:
                        last_count, idle = len(downloads), 0
                    else:
                        idle += step
        finally:
            active.remove_listener("download", on_download)

        saved: list[Path] = []
        for dl in downloads:
            filepath = target_dir / dl.suggested_filename
            await dl.save_as(str(filepath))
            saved.append(filepath)
            if not quiet:
                console.print(f"[green]Downloaded:[/green] {filepath}")
        return saved


async def _download_single_async(url: str, output_dir: Path | None, multi_file: bool) -> list[Path]:
    async with Cyan() as session:
        return await session.download(url, output_dir=output_dir, multi_file=multi_file)


def download_song(url: str, output_dir: Path | None = None, *, multi_file: bool = False) -> list[Path]:
    return asyncio.run(_download_single_async(url, output_dir, multi_file))


def _is_interactive() -> bool:
    return bool(config.get("interactive_retry") and sys.stdin and sys.stdin.isatty())


def prompt_manual_single_url(label: str) -> str | None:
    if not _is_interactive():
        return None
    entered = questionary.text(
        f"No match for {label}. Amazon Music URL (Enter to skip):"
    ).ask()
    return (entered or "").strip() or None


def print_batch_summary(summary: dict[str, Any], output_dir: Path) -> None:
    succeeded = summary.get("succeeded") or []
    unmatched = summary.get("unmatched") or []
    failed = summary.get("failed") or []

    table = Table(title="Download Summary", show_header=True)
    table.add_column("Status", style="bold")
    table.add_column("Count", justify="right")
    table.add_row("[green]Succeeded[/green]", str(len(succeeded)))
    table.add_row("[yellow]Unmatched[/yellow]", str(len(unmatched)))
    table.add_row("[red]Failed[/red]", str(len(failed)))
    console.print(table)
    console.print(f"Output folder: {output_dir}")

    if unmatched:
        console.print("\n[yellow]Unmatched:[/yellow]")
        for track in unmatched:
            extra = f" ({track.source_url})" if track.source_url else ""
            console.print(f"  - {track.label}{extra}")
    if failed:
        console.print("\n[red]Failed:[/red]")
        for track, error in failed:
            extra = f" ({track.source_url})" if track.source_url else ""
            console.print(f"  - {track.label}: {error}{extra}")


async def _run_dl_workers(
    cyan_session: Cyan,
    dl_queue: asyncio.Queue[Track | None],
    target_dir: Path,
    progress: Progress,
    dl_task: Any,
    worker_count: int,
    succeeded: list[tuple[Track, list[Path]]],
    failed: list[tuple[Track, str]],
) -> None:
    async def worker(worker_id: int) -> None:
        tab = cyan_session.page if worker_id == 0 else await cyan_session.new_page()
        try:
            while True:
                track = await dl_queue.get()
                if track is None:
                    break
                try:
                    files = await cyan_session.download(
                        track.amazon_url or "",
                        output_dir=target_dir,
                        multi_file=False,
                        page=tab,
                        quiet=True,
                    )
                    succeeded.append((track, files))
                    progress.console.print(f"[green]✓[/green] {', '.join(p.name for p in files)}")
                except Exception as exc:
                    failed.append((track, str(exc)))
                    progress.console.print(f"[red]✗ Failed:[/red] {track.label}: {exc}")
                finally:
                    progress.advance(dl_task)
        finally:
            if worker_id != 0:
                try:
                    await tab.close()
                except Exception:
                    pass

    await asyncio.gather(*(worker(i) for i in range(worker_count)))


async def _download_tracks_async(
    tracks: list[Track],
    target_dir: Path,
    concurrency: int,
) -> tuple[list[tuple[Track, list[Path]]], list[tuple[Track, str]], list[Track]]:
    succeeded: list[tuple[Track, list[Path]]] = []
    failed: list[tuple[Track, str]] = []
    unmatched: list[Track] = []
    seen_urls: set[str] = set()
    queue: asyncio.Queue[Track | None] = asyncio.Queue()

    for track in tracks:
        if not track.amazon_url:
            unmatched.append(track)
        elif track.amazon_url in seen_urls:
            console.print(f"[dim]↷ Skipped duplicate: {track.label}[/dim]")
        else:
            seen_urls.add(track.amazon_url)
            queue.put_nowait(track)

    total = queue.qsize()
    if total == 0:
        return succeeded, failed, unmatched

    workers = max(1, min(concurrency, total))
    for _ in range(workers):
        queue.put_nowait(None)

    with _make_progress() as progress:
        dl_task = progress.add_task("[cyan]Downloading", total=total)
        async with Cyan() as cyan_session:
            await _run_dl_workers(cyan_session, queue, target_dir, progress, dl_task, workers, succeeded, failed)

    return succeeded, failed, unmatched


async def _resolve_and_download_async(
    tracks: list[Track],
    target_dir: Path,
    *,
    domain: str | None = None,
) -> tuple[list[tuple[Track, list[Path]]], list[tuple[Track, str]], list[Track]]:
    unique_tracks = dedupe_tracks(tracks)
    total = len(unique_tracks)
    if total == 0:
        return [], [], []

    cfg = config.load_settings()
    match_workers = max(1, min(int(cfg["match_concurrency"]), total))
    dl_workers = max(1, min(int(cfg["download_concurrency"]), total))

    match_queue: asyncio.Queue[Track | None] = asyncio.Queue()
    dl_queue: asyncio.Queue[Track | None] = asyncio.Queue()
    for track in unique_tracks:
        match_queue.put_nowait(track)
    for _ in range(match_workers):
        match_queue.put_nowait(None)

    match_cache: dict[tuple[str, tuple[str, ...]], str | None] = {}
    queued_urls: set[str] = set()
    dl_total = 0
    succeeded: list[tuple[Track, list[Path]]] = []
    failed: list[tuple[Track, str]] = []
    unmatched: list[Track] = []

    with _make_progress() as progress:
        match_task = progress.add_task("[magenta]Matching   ", total=total)
        dl_task = progress.add_task("[cyan]Downloading", total=0)

        async with AmazonSession(domain=domain) as amazon_session, Cyan() as cyan_session:
            async def match_worker(worker_id: int) -> None:
                nonlocal dl_total
                tab = amazon_session.page if worker_id == 0 else await amazon_session.new_page()
                try:
                    while True:
                        track = await match_queue.get()
                        if track is None:
                            break
                        key = (
                            normalize_text(strip_track_noise(track.title)),
                            tuple(normalize_text(strip_ytm_artist_noise(a)) for a in track.artists),
                        )
                        try:
                            if key in match_cache:
                                amazon_url = match_cache[key]
                            else:
                                try:
                                    amazon_url = await amazon_session.search_track(track, page=tab)
                                except Exception as exc:
                                    failed.append((track, f"Search error: {exc}"))
                                    progress.console.print(f"[red]✗ Search error:[/red] {track.label}: {exc}")
                                    continue
                                match_cache[key] = amazon_url

                            if not amazon_url:
                                unmatched.append(track)
                                progress.console.print(f"[yellow]✗ Unmatched:[/yellow] {track.label}")
                            elif amazon_url in queued_urls:
                                progress.console.print(f"[dim]↷ Skipped duplicate: {track.label}[/dim]")
                            else:
                                queued_urls.add(amazon_url)
                                track.amazon_url = amazon_url
                                dl_total += 1
                                progress.update(dl_task, total=dl_total)
                                await dl_queue.put(track)
                        finally:
                            progress.advance(match_task)
                finally:
                    if worker_id != 0:
                        try:
                            await tab.close()
                        except Exception:
                            pass

            dl_group = _run_dl_workers(cyan_session, dl_queue, target_dir, progress, dl_task, dl_workers, succeeded, failed)
            dl_future = asyncio.ensure_future(dl_group)
            try:
                await asyncio.gather(*(match_worker(i) for i in range(match_workers)))
            finally:
                for _ in range(dl_workers):
                    await dl_queue.put(None)
            await dl_future

    return succeeded, failed, unmatched


def prompt_manual_retries(summary: dict[str, Any], output_dir: Path) -> dict[str, Any]:
    if not _is_interactive():
        return summary

    unmatched: list[Track] = list(summary.get("unmatched") or [])
    failed: list[tuple[Track, str]] = list(summary.get("failed") or [])
    missed = unmatched + [t for t, _ in failed]
    if not missed:
        return summary

    if not questionary.confirm("Enter Amazon Music URLs manually?", default=True).ask():
        return summary

    retry_tracks: list[Track] = []
    for idx, track in enumerate(missed, start=1):
        entered = questionary.text(
            f"[{idx}/{len(missed)}] {track.label} (Enter to skip, 'q' to finish):"
        ).ask()
        if entered is None:
            break
        cleaned = entered.strip()
        if cleaned.lower() in {"q", "quit"}:
            break
        if cleaned:
            track.amazon_url = cleaned
            retry_tracks.append(track)

    if not retry_tracks:
        return summary

    new_ok, new_failed, _ = asyncio.run(
        _download_tracks_async(retry_tracks, output_dir, int(config.get("download_concurrency")))
    )
    ok_tracks = {id(t) for t, _ in new_ok}
    failed_map = {id(t): err for t, err in new_failed}

    failed_ids = {id(ft) for ft, _ in failed}
    updated = {
        "succeeded": list(summary.get("succeeded") or []) + new_ok,
        "unmatched": [t for t in unmatched if id(t) not in ok_tracks and id(t) not in failed_map],
        "failed": [(t, failed_map.get(id(t), err)) for t, err in failed if id(t) not in ok_tracks]
        + [(t, err) for t, err in new_failed if id(t) not in failed_ids],
    }
    print_batch_summary(updated, output_dir)
    return updated


def _finish_batch(summary: dict[str, Any], target_dir: Path, interactive_retry: bool) -> dict[str, Any]:
    print_batch_summary(summary, target_dir)
    if interactive_retry and (summary["unmatched"] or summary["failed"]):
        return prompt_manual_retries(summary, target_dir)
    return summary


def download_batch(
    tracks: list[Track],
    output_dir: Path,
    unmatched: list[Track] | None = None,
    *,
    interactive_retry: bool = True,
) -> dict[str, Any]:
    target_dir = output_dir.resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    succeeded: list[tuple[Track, list[Path]]] = []
    failed: list[tuple[Track, str]] = []
    unmatched_list = list(unmatched or [])

    if tracks:
        ok, err, extra = asyncio.run(
            _download_tracks_async(tracks, target_dir, int(config.get("download_concurrency")))
        )
        succeeded.extend(ok)
        failed.extend(err)
        unmatched_list.extend(extra)

    return _finish_batch({"succeeded": succeeded, "failed": failed, "unmatched": unmatched_list}, target_dir, interactive_retry)


def resolve_and_download_playlist(
    tracks: list[Track],
    output_dir: Path,
    *,
    domain: str | None = None,
    interactive_retry: bool = True,
) -> dict[str, Any]:
    target_dir = output_dir.resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    succeeded, failed, unmatched = asyncio.run(_resolve_and_download_async(tracks, target_dir, domain=domain))
    return _finish_batch({"succeeded": succeeded, "failed": failed, "unmatched": unmatched}, target_dir, interactive_retry)


async def _search_single_async(item: Track | Album) -> str | None:
    async with AmazonSession() as session:
        if isinstance(item, Track):
            return await session.search_track(item)
        return await session.search_album(item)


def download_resolved_single(item: Track | Album) -> None:
    amazon_url = asyncio.run(_search_single_async(item))

    if isinstance(item, Track):
        if not amazon_url:
            amazon_url = prompt_manual_single_url(item.label)
        if not amazon_url:
            raise RuntimeError(f"No Amazon Music match found for: {item.label}")
        console.print(f"[green]Matched:[/green] {item.label} -> {amazon_url}")
        download_song(amazon_url, multi_file=False)
        return

    output_dir = config.get("downloads_dir") / sanitize_filename(item.title, fallback="album")
    if amazon_url:
        console.print(f"[green]Matched album:[/green] {item.label} -> {amazon_url}")
        download_song(amazon_url, output_dir=output_dir, multi_file=True)
        return

    if not item.tracks:
        raise RuntimeError(f"No Amazon Music match found for album: {item.label}")
    console.print(f"[yellow]Album not found directly; resolving {len(item.tracks)} tracks...[/yellow]")
    resolve_and_download_playlist(item.tracks, output_dir=output_dir)
