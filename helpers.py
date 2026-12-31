from __future__ import annotations

import difflib
import json
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

import requests
from playwright.async_api import Page as AsyncPage
from playwright.async_api import async_playwright
from playwright.sync_api import sync_playwright
from ytmusicapi import YTMusic

import config

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64; rv:132.0) Gecko/20100101 Firefox/132.0"

_VERSION_TAGS = ("karaoke", "tribute", "cover", "remix", "live", "instrumental", "8-bit")
_ASIN_RE = re.compile(r"^[A-Z0-9]{10}$", re.IGNORECASE)
_NEXT_DATA_RE = re.compile(r'<script[^>]*id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.DOTALL | re.IGNORECASE)
_SPOTIFY_URI_RE = re.compile(r"^spotify:(track|album|playlist):([A-Za-z0-9]+)$")
_SPOTIFY_PATH_RE = re.compile(r"^/(?:intl-[a-z-]+/)?(track|album|playlist)/([A-Za-z0-9]+)(?:/|$)")
_NOISE_PAREN_RE = re.compile(
    r"[\(\[]\s*(?:official\s+(?:music\s+|lyric\s+|audio\s+)?(?:video|audio|visualizer|mv)"
    r"|lyrics?(?:\s+video)?|hd|hq|4k|explicit|clean|(?:feat|ft)\.?\s+[^\)\]]+"
    r"|(?:\d{4}\s+)?remaster(?:ed)?(?:\s+\d{4})?)\s*[\)\]]",
    re.IGNORECASE,
)
_NOISE_SUFFIX_RE = re.compile(
    r"\s*[-–—]\s*(?:(?:\d{4}\s+)?remaster(?:ed)?(?:\s+\d{4})?|official\s+(?:audio|video)|single\s+version)\s*$",
    re.IGNORECASE,
)
_ILLEGAL_FS_RE = re.compile(r'[\\/:*?"<>|]+')

# Amazon Music keeps its result rows inside web component shadow roots.
_SHADOW_CARDS_JS = """() => {
    const SEL = 'music-horizontal-item, music-vertical-item, music-image-row, music-text-row';
    const seen = new Set();
    const cards = [];
    const grabLinks = (root, out) => {
        for (const el of root.querySelectorAll('*')) {
            if (el.tagName === 'A' && el.href) out.push([el.href, (el.textContent || '').trim()]);
            if (el.shadowRoot) grabLinks(el.shadowRoot, out);
        }
    };
    const walk = (root) => {
        for (const el of root.querySelectorAll('*')) {
            if (el.matches && el.matches(SEL) && !seen.has(el)) {
                seen.add(el);
                const anchors = [];
                grabLinks(el, anchors);
                if (el.shadowRoot) grabLinks(el.shadowRoot, anchors);
                if (anchors.length) cards.push({ tag: el.tagName.toLowerCase(), anchors });
            }
            if (el.shadowRoot) walk(el.shadowRoot);
        }
    };
    walk(document);
    if (!cards.length) {
        const all = [];
        grabLinks(document, all);
        for (const [href, text] of all) {
            if (href.includes('/tracks/') || href.includes('/albums/') || href.includes('trackAsin=')) {
                cards.push({ tag: 'a', anchors: [[href, text]] });
            }
        }
    }
    return cards;
}"""

_WAIT_LINK_JS = """(kind) => {
    const stack = [document];
    while (stack.length) {
        const root = stack.pop();
        for (const el of root.querySelectorAll('*')) {
            if (el.tagName === 'A' && el.href) {
                const hit = kind === 'track'
                    ? (el.href.includes('trackAsin=') || el.href.includes('/tracks/'))
                    : el.href.includes('/albums/');
                if (hit) return true;
            }
            if (el.shadowRoot) stack.push(el.shadowRoot);
        }
    }
    const text = (document.body && document.body.innerText ? document.body.innerText : '').toLowerCase();
    return text.includes('no results') || text.includes("couldn't find") || text.includes("didn't find");
}"""

_PLAYLIST_TITLE_JS = """() => {
    const find = (root) => {
        const h1 = root.querySelector('h1');
        if (h1 && (h1.textContent || '').trim()) return h1.textContent.trim();
        for (const el of root.querySelectorAll('music-detail-header')) {
            const attr = el.getAttribute && el.getAttribute('headline');
            if (attr && attr.trim()) return attr.trim();
            if (el.shadowRoot) { const t = find(el.shadowRoot); if (t) return t; }
        }
        for (const el of root.querySelectorAll('*')) {
            if (el.shadowRoot) { const t = find(el.shadowRoot); if (t) return t; }
        }
        return '';
    };
    return find(document) || document.title || '';
}"""

_SCROLL_AMAZON_JS = """() => {
    const step = Math.max(window.innerHeight * 0.85, 600);
    window.scrollBy(0, step);
    for (const el of document.querySelectorAll('*')) {
        if (el.scrollHeight > el.clientHeight + 100) {
            const y = getComputedStyle(el).overflowY;
            if (y === 'auto' || y === 'scroll') el.scrollTop = Math.min(el.scrollTop + step, el.scrollHeight);
        }
    }
}"""


@dataclass
class Track:
    title: str
    artists: list[str]
    album: str | None = None
    source_url: str | None = None
    amazon_url: str | None = None

    @property
    def primary_artist(self) -> str:
        return self.artists[0] if self.artists else ""

    @property
    def label(self) -> str:
        return f"{self.primary_artist} - {self.title}" if self.primary_artist else self.title


@dataclass
class Album:
    title: str
    artists: list[str]
    source_url: str | None = None
    tracks: list[Track] = field(default_factory=list)

    @property
    def primary_artist(self) -> str:
        return self.artists[0] if self.artists else ""

    @property
    def label(self) -> str:
        return f"{self.primary_artist} - {self.title}" if self.primary_artist else self.title


@dataclass
class Playlist:
    name: str
    tracks: list[Track]
    source_url: str | None = None


def normalize_text(text: str) -> str:
    folded = unicodedata.normalize("NFKD", text)
    no_marks = "".join(ch for ch in folded if not unicodedata.combining(ch))
    lowered = no_marks.lower().replace("&", " and ")
    # Keep non-Latin word characters (Cyrillic, CJK, etc.) while dropping punctuation.
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]|_", " ", lowered)).strip()


def strip_track_noise(title: str) -> str:
    cleaned = _NOISE_SUFFIX_RE.sub(" ", _NOISE_PAREN_RE.sub(" ", title))
    return re.sub(r"\s+", " ", cleaned).strip()


# YouTube auto-generated artist channels append " - Topic".
def strip_ytm_artist_noise(artist: str) -> str:
    return re.sub(r"\s*-\s*Topic\s*$", "", artist, flags=re.IGNORECASE).strip()


def sanitize_filename(name: str, fallback: str = "playlist") -> str:
    cleaned = re.sub(r"\s+", " ", _ILLEGAL_FS_RE.sub(" ", name)).strip(" .")
    return cleaned[:100].strip(" .") or fallback


def _has_tag(norm: str, tag: str) -> bool:
    if "-" in tag:
        return tag in norm or tag.replace("-", " ") in norm
    return bool(re.search(rf"\b{re.escape(tag)}\b", norm))


def _artist_similarity(query_artists: list[str], cand_artist: str) -> float:
    cand_norm = normalize_text(cand_artist)
    if not query_artists:
        return 0.5
    if not cand_norm:
        return 0.0

    scores: list[float] = []
    for artist in query_artists:
        q_norm = normalize_text(strip_ytm_artist_noise(artist))
        if not q_norm:
            continue
        if q_norm == cand_norm:
            scores.append(1.0)
        elif q_norm in cand_norm or cand_norm in q_norm:
            # Break substring ties so originals beat remakes with extra artists.
            scores.append(0.75 + 0.25 * difflib.SequenceMatcher(None, q_norm, cand_norm).ratio())
        else:
            scores.append(difflib.SequenceMatcher(None, q_norm, cand_norm).ratio())
    return sum(scores) / len(scores) if scores else 0.0


def score_match(query_title: str, query_artists: list[str], cand_title: str, cand_artist: str) -> float:
    q_title = normalize_text(strip_track_noise(query_title))
    c_title = normalize_text(strip_track_noise(cand_title))
    title_score = difflib.SequenceMatcher(None, q_title, c_title).ratio() if q_title and c_title else 0.0
    score = 0.60 * title_score + 0.40 * _artist_similarity(query_artists, cand_artist)

    q_raw = normalize_text(query_title)
    c_raw = f"{normalize_text(cand_title)} {normalize_text(cand_artist)}"
    for tag in _VERSION_TAGS:
        if _has_tag(c_raw, tag) and not _has_tag(q_raw, tag):
            score -= 0.25
            break
    return max(0.0, min(1.0, score))


def dedupe_tracks(tracks: list[Track]) -> list[Track]:
    seen: set[str | tuple[str, tuple[str, ...]]] = set()
    out: list[Track] = []
    for t in tracks:
        src = (t.source_url or "").strip()
        key: str | tuple[str, tuple[str, ...]] = src or (
            normalize_text(strip_track_noise(t.title)),
            tuple(normalize_text(strip_ytm_artist_noise(a)) for a in t.artists),
        )
        if key not in seen:
            seen.add(key)
            out.append(t)
    return out


def extract_amazon_domain(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    return host if host.startswith("music.amazon.") else config.get("amazon_domain")


def extract_asins_from_href(href: str) -> tuple[str | None, str | None]:
    parsed = urlparse(href)
    parts = [p for p in parsed.path.split("/") if p]
    ta = parse_qs(parsed.query).get("trackAsin")

    track_asin = ta[0].upper() if ta and _ASIN_RE.match(ta[0]) else None
    album_asin = None
    for idx, part in enumerate(parts[:-1]):
        cand = parts[idx + 1]
        if part == "tracks" and _ASIN_RE.match(cand):
            track_asin = cand.upper()
        elif part == "albums" and _ASIN_RE.match(cand):
            album_asin = cand.upper()
    return track_asin, album_asin


def canonical_url(asin: str, kind: str, domain: str | None = None) -> str:
    host = config.normalize_domain(domain) if domain else config.get("amazon_domain")
    return f"https://{host}/{kind}s/{asin.upper()}"


def _cards_to_candidates(cards: list[dict[str, Any]], domain: str, kind: str) -> list[dict[str, str]]:
    seen: set[str] = set()
    out: list[dict[str, str]] = []
    for card in cards:
        asin = None
        title = ""
        artists: list[str] = []
        for href, text in card.get("anchors") or []:
            if not isinstance(href, str):
                continue
            label = (text or "").strip()
            t_asin, a_asin = extract_asins_from_href(href)
            picked = t_asin if kind == "track" else (a_asin if not t_asin else None)
            if picked and not asin:
                asin, title = picked, label
            elif picked == asin and not title and label:
                title = label
            elif "/artists/" in href and label and label not in artists:
                artists.append(label)
        if asin and asin not in seen:
            seen.add(asin)
            out.append({"asin": asin, "title": title, "artist": ", ".join(artists), "url": canonical_url(asin, kind, domain)})
    return out


def pick_best_candidate(
    candidates: list[dict[str, Any]],
    query_title: str,
    query_artists: list[str],
    *,
    min_score: float = config.MIN_MATCH_SCORE,
) -> dict[str, Any] | None:
    best, best_score = None, -1.0
    for cand in candidates:
        s = score_match(query_title, query_artists, str(cand.get("title") or ""), str(cand.get("artist") or ""))
        if s > best_score:
            best, best_score = cand, s
    return best if best is not None and best_score >= min_score else None


async def _abort_heavy_assets(route) -> None:
    if route.request.resource_type in {"image", "font", "media"}:
        await route.abort()
    else:
        await route.continue_()


class AmazonSession:
    def __init__(self, domain: str | None = None, headless: bool | None = None) -> None:
        cfg = config.load_settings()
        self.domain = config.normalize_domain(domain) if domain else cfg["amazon_domain"]
        self.headless = bool(cfg["headless"]) if headless is None else headless
        self._pw = self._browser = self._context = None
        self._page: AsyncPage | None = None

    async def __aenter__(self) -> "AmazonSession":
        self._pw = await async_playwright().start()
        self._browser = await self._pw.firefox.launch(headless=self.headless)
        self._context = await self._browser.new_context(user_agent=USER_AGENT)
        await self._context.route("**/*", _abort_heavy_assets)
        self._page = await self.new_page()
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._browser:
            await self._browser.close()
        if self._pw:
            await self._pw.stop()
        self._pw = self._browser = self._context = self._page = None

    async def new_page(self) -> AsyncPage:
        if not self._context:
            raise RuntimeError("AmazonSession must be used as an async context manager.")
        page = await self._context.new_page()
        page.set_default_timeout(config.PAGE_TIMEOUT_MS)
        return page

    @property
    def page(self) -> AsyncPage:
        if not self._page:
            raise RuntimeError("AmazonSession must be used as an async context manager.")
        return self._page

    async def _check_captcha(self, page: AsyncPage) -> None:
        title = (await page.title() or "").lower()
        msg = "Amazon Music returned a CAPTCHA."
        if "validatecaptcha" in page.url.lower() or "robot check" in title:
            raise RuntimeError(msg)
        try:
            body = (await page.locator("body").inner_text(timeout=2000) or "").lower()
        except Exception:
            body = ""
        if "enter the characters you see below" in body:
            raise RuntimeError(msg)

    async def _run_search(self, query: str, kind: str, page: AsyncPage | None) -> list[dict[str, Any]]:
        active = page or self.page
        url = f"https://{self.domain}/search/{quote(query, safe='')}"
        await active.goto(url, wait_until="domcontentloaded", timeout=config.PAGE_TIMEOUT_MS)
        await self._check_captcha(active)
        try:
            await active.wait_for_function(_WAIT_LINK_JS, arg=kind, timeout=min(12000, config.PAGE_TIMEOUT_MS))
        except Exception:
            await self._check_captcha(active)
        await active.wait_for_timeout(200)
        return await active.evaluate(_SHADOW_CARDS_JS)

    async def search_track(self, track: Track, page: AsyncPage | None = None) -> str | None:
        full_q = f"{track.title} {' '.join(track.artists[:3])}".strip()
        simple_q = f"{strip_track_noise(track.title)} {strip_ytm_artist_noise(track.primary_artist)}".strip()
        queries = [q for q in (full_q, simple_q) if q]
        if len(queries) == 2 and queries[0].lower() == queries[1].lower():
            queries.pop()

        for query in queries:
            cards = await self._run_search(query, "track", page)
            best = pick_best_candidate(_cards_to_candidates(cards, self.domain, "track"), track.title, track.artists)
            if best:
                return best["url"]
        return None

    async def search_album(self, album: Album, page: AsyncPage | None = None) -> str | None:
        query = f"{album.title} {album.primary_artist}".strip()
        if not query:
            return None
        cards = await self._run_search(query, "album", page)
        best = pick_best_candidate(_cards_to_candidates(cards, self.domain, "album"), album.title, album.artists)
        return best["url"] if best else None

    async def get_amazon_playlist(self, url: str) -> Playlist:
        domain = extract_amazon_domain(url)
        await self.page.goto(url, wait_until="domcontentloaded", timeout=config.PAGE_TIMEOUT_MS)
        await self._check_captcha(self.page)
        try:
            await self.page.wait_for_function(_WAIT_LINK_JS, arg="track", timeout=min(15000, config.PAGE_TIMEOUT_MS))
        except Exception:
            await self._check_captcha(self.page)

        raw_name = str(await self.page.evaluate(_PLAYLIST_TITLE_JS) or "").strip()
        name = re.sub(r"\s+on\s+Amazon\s+Music.*$", "", raw_name, flags=re.IGNORECASE).strip() or "Amazon Playlist"

        tracks_by_asin: dict[str, Track] = {}
        stale = 0
        for _ in range(60):
            cards = await self.page.evaluate(_SHADOW_CARDS_JS)
            added = 0
            for cand in _cards_to_candidates(cards, domain, "track"):
                if cand["asin"] not in tracks_by_asin:
                    artists = [a.strip() for a in cand["artist"].split(",") if a.strip()]
                    tracks_by_asin[cand["asin"]] = Track(cand["title"] or cand["asin"], artists, source_url=url, amazon_url=cand["url"])
                    added += 1
            stale = stale + 1 if added == 0 else 0
            if stale >= 3:
                break
            await self.page.evaluate(_SCROLL_AMAZON_JS)
            await self.page.wait_for_timeout(700)

        return Playlist(name=name, tracks=list(tracks_by_asin.values()), source_url=url)


def parse_spotify_url(url: str) -> tuple[str, str]:
    raw = url.strip()
    if not raw:
        raise ValueError("Spotify URL is empty.")
    m = _SPOTIFY_URI_RE.match(raw)
    if m:
        return m.group(1), m.group(2)

    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower()
    if host in {"spotify.link", "spoti.fi"}:
        resp = requests.get(raw, allow_redirects=True, timeout=15, headers={"User-Agent": USER_AGENT})
        return parse_spotify_url(resp.url)
    if host == "open.spotify.com":
        pm = _SPOTIFY_PATH_RE.match(parsed.path)
        if pm:
            return pm.group(1), pm.group(2)
    raise ValueError(f"Unsupported Spotify URL: {url}")


def _fetch_spotify_embed(kind: str, item_id: str) -> dict[str, Any]:
    resp = requests.get(f"https://open.spotify.com/embed/{kind}/{item_id}", headers={"User-Agent": USER_AGENT}, timeout=15)
    resp.raise_for_status()
    m = _NEXT_DATA_RE.search(resp.text)
    if not m:
        raise RuntimeError("No __NEXT_DATA__ found in Spotify embed page.")
    entity = json.loads(m.group(1))["props"]["pageProps"]["state"]["data"]["entity"]
    if not isinstance(entity, dict):
        raise RuntimeError("Unexpected Spotify embed format.")
    return entity


def _split_artists(subtitle: str) -> list[str]:
    return [p.strip() for p in subtitle.replace("\xa0", " ").split(",") if p.strip()]


def _entity_artists(entity: dict[str, Any]) -> list[str]:
    artists = [str(a["name"]).strip() for a in (entity.get("artists") or []) if isinstance(a, dict) and a.get("name")]
    return artists or (_split_artists(str(entity["subtitle"])) if entity.get("subtitle") else [])


def _parse_embed_tracks(items: Any, fallback_artists: list[str], album: str | None = None) -> list[Track]:
    tracks: list[Track] = []
    for item in items or []:
        if not isinstance(item, dict) or not item.get("title"):
            continue
        uri = str(item.get("uri") or "")
        t_url = f"https://open.spotify.com/track/{uri.rsplit(':', 1)[-1]}" if uri.startswith("spotify:track:") else None
        tracks.append(
            Track(
                title=str(item["title"]).strip(),
                artists=_split_artists(str(item.get("subtitle") or "")) or list(fallback_artists),
                album=album,
                source_url=t_url,
            )
        )
    return tracks


def _collect_pathfinder_tracks(obj: Any, out: dict[str, Track]) -> None:
    if isinstance(obj, list):
        for item in obj:
            _collect_pathfinder_tracks(item, out)
        return
    if not isinstance(obj, dict):
        return

    uri, name, artists_block = obj.get("uri"), obj.get("name"), obj.get("artists")
    if (
        isinstance(uri, str)
        and uri.startswith("spotify:track:")
        and isinstance(name, str)
        and name.strip()
        and isinstance(artists_block, dict)
        and isinstance(artists_block.get("items"), list)
        and uri not in out
    ):
        artists = [
            str(a["profile"]["name"]).strip()
            for a in artists_block["items"]
            if isinstance(a, dict) and isinstance(a.get("profile"), dict) and a["profile"].get("name")
        ]
        album_obj = obj.get("albumOfTrack")
        album_name = str(album_obj["name"]).strip() if isinstance(album_obj, dict) and album_obj.get("name") else None
        out[uri] = Track(name.strip(), artists, album=album_name, source_url=f"https://open.spotify.com/track/{uri.rsplit(':', 1)[-1]}")

    for val in obj.values():
        if isinstance(val, (dict, list)):
            _collect_pathfinder_tracks(val, out)


def _extract_spotify_playlist_playwright(url: str) -> Playlist:
    tracks_by_uri: dict[str, Track] = {}
    name = "Spotify Playlist"

    with sync_playwright() as p:
        browser = p.firefox.launch(headless=config.get("headless"))
        context = browser.new_context(user_agent=USER_AGENT)
        context.route(
            "**/*",
            lambda r: r.abort() if r.request.resource_type in {"image", "font", "media"} else r.continue_(),
        )
        page = context.new_page()
        page.set_default_timeout(config.PAGE_TIMEOUT_MS)

        def on_response(resp) -> None:
            if "api-partner.spotify.com/pathfinder/" not in resp.url:
                return
            try:
                _collect_pathfinder_tracks(resp.json(), tracks_by_uri)
            except Exception:
                pass

        page.on("response", on_response)
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=config.PAGE_TIMEOUT_MS)
            try:
                page.locator('[data-testid="playlist-tracklist"]').wait_for(state="visible", timeout=15000)
            except Exception:
                pass

            title_el = page.locator('[data-testid="entityTitle"] h1')
            if title_el.count():
                name = (title_el.first.inner_text() or "").strip() or name
            elif page.title():
                name = re.sub(r"\s*[-|]\s*playlist.*$", "", page.title(), flags=re.IGNORECASE).strip() or name

            stale = 0
            for _ in range(80):
                before = len(tracks_by_uri)
                page.evaluate(
                    "() => { const rows = document.querySelectorAll('[data-testid=\"tracklist-row\"]'); "
                    "if (rows.length) rows[rows.length - 1].scrollIntoView(); window.scrollBy(0, 1200); }"
                )
                page.wait_for_timeout(1200)
                stale = stale + 1 if len(tracks_by_uri) == before else 0
                if stale >= 4:
                    break
        finally:
            page.remove_listener("response", on_response)
            browser.close()

    return Playlist(name=name, tracks=list(tracks_by_uri.values()), source_url=url)


def get_spotify_single(url: str) -> Track | Album:
    kind, item_id = parse_spotify_url(url)
    if kind == "playlist":
        raise ValueError("Got a Spotify playlist URL; pick 'Playlist' instead.")
    entity = _fetch_spotify_embed(kind, item_id)
    title = str(entity.get("name") or entity.get("title") or "").strip()
    if not title:
        raise RuntimeError(f"Spotify {kind} metadata is missing a title.")
    artists = _entity_artists(entity)
    if kind == "track":
        return Track(title=title, artists=artists, source_url=url)
    return Album(title=title, artists=artists, source_url=url, tracks=_parse_embed_tracks(entity.get("trackList"), artists, album=title))


def get_spotify_playlist(url: str) -> Playlist:
    kind, item_id = parse_spotify_url(url)
    if kind != "playlist":
        raise ValueError(f"Expected a Spotify playlist URL, got '{kind}'.")

    embed_pl = None
    embed_err = None
    try:
        entity = _fetch_spotify_embed("playlist", item_id)
        name = str(entity.get("name") or entity.get("title") or "Spotify Playlist").strip()
        embed_pl = Playlist(name=name, tracks=_parse_embed_tracks(entity.get("trackList"), []), source_url=url)
    except Exception as exc:
        embed_err = exc

    # Spotify's embed endpoint stops at 100 tracks, so fall back to scrolling the full page.
    if embed_pl is not None and len(embed_pl.tracks) < 100:
        return embed_pl

    try:
        pw_pl = _extract_spotify_playlist_playwright(f"https://open.spotify.com/playlist/{item_id}")
    except Exception:
        if embed_pl is not None:
            return embed_pl
        raise embed_err or RuntimeError(f"Failed to fetch Spotify playlist: {url}")

    return embed_pl if embed_pl is not None and len(embed_pl.tracks) > len(pw_pl.tracks) else pw_pl


def parse_ytm_url(url: str, prefer: str = "single") -> tuple[str, str]:
    raw = url.strip()
    if not raw:
        raise ValueError("YouTube Music URL is empty.")
    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower()
    path = parsed.path.rstrip("/")
    query = parse_qs(parsed.query)

    if host == "youtu.be":
        vid = path.lstrip("/").split("/", 1)[0]
        if vid:
            return "track", vid
        raise ValueError(f"Invalid youtu.be URL: {url}")
    if host not in {"music.youtube.com", "youtube.com", "www.youtube.com", "m.youtube.com"}:
        raise ValueError(f"Unsupported YouTube Music URL: {url}")

    if path.startswith("/browse/"):
        browse_id = path.split("/browse/", 1)[1].split("/", 1)[0]
        if browse_id:
            return "album_browse", browse_id

    vid = query.get("v", [None])[0]
    list_id = query.get("list", [None])[0]
    if vid and list_id:
        return ("playlist", list_id) if prefer == "playlist" else ("track", vid)
    if vid:
        return "track", vid
    if list_id:
        if list_id.startswith("OLAK5uy_") and prefer == "single":
            return "album_playlist", list_id
        return "playlist", list_id
    raise ValueError(f"Could not extract an ID from URL: {url}")


def _ytm_artists(items: Any) -> list[str]:
    if not isinstance(items, list):
        return []
    return [c for a in items if isinstance(a, dict) and a.get("name") and (c := strip_ytm_artist_noise(str(a["name"])))]


def get_ytm_single(url: str, yt: YTMusic | None = None) -> Track | Album:
    kind, item_id = parse_ytm_url(url, prefer="single")
    if kind == "playlist":
        raise ValueError("Got a YouTube Music playlist URL; pick 'Playlist' instead.")
    client = yt or YTMusic()

    if kind == "track":
        try:
            tracks = (client.get_watch_playlist(videoId=item_id, limit=1) or {}).get("tracks") or []
            if tracks and str(tracks[0].get("title") or "").strip():
                t = tracks[0]
                alb = t.get("album")
                return Track(
                    title=str(t["title"]).strip(),
                    artists=_ytm_artists(t.get("artists")),
                    album=str(alb["name"]).strip() if isinstance(alb, dict) and alb.get("name") else None,
                    source_url=url,
                )
        except Exception:
            pass

        details = (client.get_song(item_id) or {}).get("videoDetails") or {}
        title = str(details.get("title") or "").strip()
        if not title:
            raise RuntimeError(f"Could not fetch metadata for: {url}")
        author = strip_ytm_artist_noise(str(details.get("author") or ""))
        return Track(title=title, artists=[author] if author else [], source_url=url)

    browse_id = client.get_album_browse_id(item_id) if kind == "album_playlist" else item_id
    if not browse_id:
        raise RuntimeError(f"Could not resolve album browse ID for: {url}")
    data = client.get_album(browse_id)
    alb_title = str(data.get("title") or "").strip()
    if not alb_title:
        raise RuntimeError(f"Could not fetch album metadata for: {url}")
    alb_artists = _ytm_artists(data.get("artists"))
    tracks = [
        Track(
            title=str(t["title"]).strip(),
            artists=_ytm_artists(t.get("artists")) or list(alb_artists),
            album=alb_title,
            source_url=f"https://music.youtube.com/watch?v={t['videoId']}" if t.get("videoId") else None,
        )
        for t in (data.get("tracks") or [])
        if isinstance(t, dict) and t.get("title")
    ]
    return Album(title=alb_title, artists=alb_artists, source_url=url, tracks=tracks)


def get_ytm_playlist(url: str, yt: YTMusic | None = None) -> Playlist:
    kind, item_id = parse_ytm_url(url, prefer="playlist")
    if kind not in {"playlist", "album_playlist"}:
        raise ValueError(f"Expected a YouTube Music playlist URL, got '{kind}'.")
    data = (yt or YTMusic()).get_playlist(item_id, limit=None)
    name = str(data.get("title") or "YouTube Music Playlist").strip()
    tracks: list[Track] = []
    for t in data.get("tracks") or []:
        if not isinstance(t, dict):
            continue
        title, vid = str(t.get("title") or "").strip(), t.get("videoId")
        if not title or not vid:
            continue
        alb = t.get("album")
        tracks.append(
            Track(
                title=title,
                artists=_ytm_artists(t.get("artists")),
                album=str(alb["name"]).strip() if isinstance(alb, dict) and alb.get("name") else None,
                source_url=f"https://music.youtube.com/watch?v={vid}",
            )
        )
    return Playlist(name=name, tracks=tracks, source_url=url)


def is_ambiguous_ytm_url(url: str) -> bool:
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower()
    if host not in {"music.youtube.com", "youtube.com", "www.youtube.com", "m.youtube.com"}:
        return False
    query = parse_qs(parsed.query)
    return bool(query.get("v") and query.get("list"))


def detect_source(url: str, *, force: str | None = None) -> tuple[str, str]:
    raw = url.strip()
    if not raw:
        raise ValueError("URL is empty.")
    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower()

    if raw.startswith("spotify:") or host in {"open.spotify.com", "spotify.link", "spoti.fi"}:
        parsed_kind, _ = parse_spotify_url(raw)
        kind = "playlist" if parsed_kind == "playlist" else "single"
        return "spotify", force or kind

    if host.startswith("music.amazon."):
        kind = "playlist" if ("/playlists/" in parsed.path or "/user-playlists/" in parsed.path) else "single"
        return "amazon", force or kind

    if host in {"music.youtube.com", "youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"}:
        parsed_kind, _ = parse_ytm_url(raw, prefer=force or "single")
        kind = "playlist" if parsed_kind == "playlist" else "single"
        return "ytm", force or kind

    raise ValueError(f"Unsupported URL: {url}")
