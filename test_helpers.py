from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import config
import cyan
import helpers
import main as cli_main
from sources import amazon_music, spotify, youtube_music
from typer.testing import CliRunner


def _wrap_next_data(entity: dict) -> str:
    payload = {"props": {"pageProps": {"state": {"data": {"entity": entity}}}}}
    return f'<html><head><script id="__NEXT_DATA__" type="application/json">{json.dumps(payload)}</script></head></html>'


def _make_async_session(page: object | None = None) -> MagicMock:
    session = MagicMock()
    session.page = page or MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=None)
    session.new_page = AsyncMock(side_effect=lambda: MagicMock(close=AsyncMock()))
    return session


class ConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.settings_path = Path(self._tmp.name) / "settings.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_defaults_leave_cyan_settings_empty(self) -> None:
        with patch.object(config, "SETTINGS_FILE", self.settings_path):
            cfg = config.load_settings()
            self.assertEqual(cfg["amazon_domain"], "music.amazon.co.uk")
            self.assertEqual(cfg["match_concurrency"], 3)
            self.assertEqual(cfg["download_concurrency"], 2)
            self.assertEqual(cfg["download_settle_ms"], 3000)
            self.assertEqual(cfg["cyan_settings"], {})
            self.assertEqual(config.get_cyan_settings(), {})

    def test_overrides_clamp_numbers_and_force_save_to_disk_false(self) -> None:
        raw = {
            "amazon_domain": "https://music.amazon.de/",
            "headless": False,
            "match_concurrency": 0,
            "download_concurrency": -2,
            "download_settle_ms": -50,
            "cyan_settings": {
                "codec": "opus",
                "saveToDisk": True,
                "embeddedLyrics": "off",
            },
        }
        self.settings_path.write_text(json.dumps(raw), encoding="utf-8")

        with patch.object(config, "SETTINGS_FILE", self.settings_path):
            loaded = config.load_settings()
            self.assertEqual(loaded["amazon_domain"], "music.amazon.de")
            self.assertFalse(loaded["headless"])
            self.assertEqual(loaded["match_concurrency"], 1)
            self.assertEqual(loaded["download_concurrency"], 1)
            self.assertEqual(loaded["download_settle_ms"], 0)
            self.assertEqual(config.get("amazon_domain"), "music.amazon.de")

            cyan_cfg = config.get_cyan_settings()
            self.assertFalse(cyan_cfg["saveToDisk"])
            self.assertEqual(cyan_cfg["codec"], "opus")
            self.assertEqual(cyan_cfg["lyricsMode"], "sidecar")

    def test_override_settings_does_not_persist(self) -> None:
        with patch.object(config, "SETTINGS_FILE", self.settings_path):
            with config.override_settings({"match_concurrency": 5, "interactive_retry": False, "cyan_settings": {"codec": "opus"}}):
                self.assertEqual(config.get("match_concurrency"), 5)
                self.assertFalse(config.get("interactive_retry"))
                self.assertEqual(config.get_cyan_settings()["codec"], "opus")
            self.assertEqual(config.get("match_concurrency"), 3)
            self.assertTrue(config.get("interactive_retry"))
            self.assertEqual(config.get_cyan_settings(), {})
            self.assertFalse(self.settings_path.exists())


class TextAndScoringTests(unittest.TestCase):
    def test_normalize_and_noise_stripping(self) -> None:
        self.assertEqual(helpers.normalize_text("Café & Crème!"), "cafe and creme")
        self.assertEqual(helpers.strip_track_noise("Song Name (Official Music Video) [Lyrics]"), "Song Name")
        self.assertEqual(helpers.strip_track_noise("Blinding Lights (feat. Someone) - 2020 Remaster"), "Blinding Lights")
        self.assertEqual(helpers.strip_track_noise("Blinding Lights (Major Lazer Remix)"), "Blinding Lights (Major Lazer Remix)")
        self.assertEqual(helpers.strip_ytm_artist_noise("The Weeknd - Topic"), "The Weeknd")
        self.assertEqual(helpers.sanitize_filename("My: Cool / Playlist?"), "My Cool Playlist")

    def test_dedupe_tracks(self) -> None:
        tracks = [
            helpers.Track("Song A", ["Artist 1"], source_url="https://example.com/1"),
            helpers.Track("Song A", ["Artist 1"], source_url="https://example.com/1"),
            helpers.Track("Song B (Official Audio)", ["Artist 2"]),
            helpers.Track("Song B", ["Artist 2 - Topic"]),
            helpers.Track("Collab Track", ["Artist X"]),
            helpers.Track("Collab Track", ["Artist X", "Artist Y", "Artist Z"]),
            helpers.Track("Song C", ["Artist 3"], source_url="https://example.com/2"),
        ]
        deduped = helpers.dedupe_tracks(tracks)
        self.assertEqual(
            [(t.title, t.artists) for t in deduped],
            [
                ("Song A", ["Artist 1"]),
                ("Song B (Official Audio)", ["Artist 2"]),
                ("Collab Track", ["Artist X"]),
                ("Collab Track", ["Artist X", "Artist Y", "Artist Z"]),
                ("Song C", ["Artist 3"]),
            ],
        )

    def test_unicode_normalization_and_scoring(self) -> None:
        self.assertEqual(helpers.normalize_text("Тестовая песня"), "тестовая песня")
        self.assertEqual(helpers.normalize_text("テスト曲A - Test Song A"), "テスト曲a test song a")
        self.assertGreater(helpers.score_match("Тестовая песня", ["Артист"], "Тестовая песня", "Артист"), 0.99)
        self.assertGreater(helpers.score_match("テスト曲A", ["歌手"], "テスト曲A", "歌手"), 0.99)

    def test_score_match_versions_and_artist_ties(self) -> None:
        exact = helpers.score_match("Blinding Lights", ["The Weeknd"], "Blinding Lights", "The Weeknd")
        remix = helpers.score_match("Blinding Lights", ["The Weeknd"], "Blinding Lights (Remix)", "The Weeknd & ROSALÍA")
        karaoke = helpers.score_match("Blinding Lights", ["The Weeknd"], "Blinding Lights (Karaoke Version)", "Karaoke Pros")
        alive = helpers.score_match("Alive", ["Daft Punk"], "Alive", "Daft Punk")
        req_remix = helpers.score_match("Blinding Lights (Remix)", ["The Weeknd"], "Blinding Lights (Remix)", "The Weeknd & ROSALÍA")

        self.assertGreater(exact, 0.95)
        self.assertLess(remix, exact)
        self.assertLess(karaoke, remix)
        self.assertGreater(alive, 0.95)
        self.assertGreater(req_remix, 0.95)

        orig = helpers.score_match("Sample Track (feat. Guest)", ["Artist One"], "Sample Track [feat. Guest]", "Artist One feat. Guest")
        remake = helpers.score_match("Sample Track (feat. Guest)", ["Artist One"], "Sample Track [feat. Guest]", "Other Duo & Artist One feat. Guest")
        self.assertGreater(orig, remake)

        collab = helpers.score_match("Collab Track", ["Alpha", "Bravo", "Charlie"], "Collab Track", "Alpha, Bravo & Charlie")
        solo = helpers.score_match("Collab Track", ["Alpha", "Bravo", "Charlie"], "Collab Track", "Alpha")
        self.assertGreater(collab, solo)


class AmazonHelperTests(unittest.TestCase):
    def test_domain_and_asin_parsing(self) -> None:
        with patch.object(config, "get", return_value="music.amazon.co.uk"):
            self.assertEqual(helpers.extract_amazon_domain("https://music.amazon.com/playlists/B012345678"), "music.amazon.com")
            self.assertEqual(helpers.extract_amazon_domain("https://open.spotify.com/track/abc"), "music.amazon.co.uk")
            self.assertEqual(helpers.extract_asins_from_href("https://music.amazon.co.uk/albums/B086QVNPX7?trackAsin=B086QTLJTJ"), ("B086QTLJTJ", "B086QVNPX7"))
            self.assertEqual(helpers.extract_asins_from_href("https://music.amazon.co.uk/tracks/B000000010"), ("B000000010", None))
            self.assertEqual(helpers.extract_asins_from_href("https://music.amazon.co.uk/albums/B08HWJJQKN"), (None, "B08HWJJQKN"))

    def test_cards_to_candidates_and_pick_best(self) -> None:
        cards = [
            {
                "tag": "music-horizontal-item",
                "anchors": [
                    ["https://music.amazon.co.uk/albums/B08PDSMYVV?trackAsin=B08PDT65NT", "Blinding Lights (Remix)"],
                    ["https://music.amazon.co.uk/artists/B00GAN5R4K/the-weeknd", "The Weeknd & ROSALÍA"],
                ],
            },
            {
                "tag": "music-horizontal-item",
                "anchors": [
                    ["https://music.amazon.co.uk/albums/B086QVNPX7?trackAsin=B086QTLJTJ", "Blinding Lights"],
                    ["https://music.amazon.co.uk/artists/B00GAN5R4K/the-weeknd", "The Weeknd"],
                ],
            },
            {
                "tag": "music-vertical-item",
                "anchors": [
                    ["https://music.amazon.co.uk/albums/B086QVNPX7", "After Hours (Deluxe)"],
                    ["https://music.amazon.co.uk/artists/B00GAN5R4K/the-weeknd", "The Weeknd"],
                ],
            },
        ]
        tracks = helpers._cards_to_candidates(cards, "music.amazon.co.uk", "track")
        albums = helpers._cards_to_candidates(cards, "music.amazon.co.uk", "album")

        self.assertEqual(len(tracks), 2)
        self.assertEqual(len(albums), 1)
        self.assertEqual(albums[0]["url"], "https://music.amazon.co.uk/albums/B086QVNPX7")

        best = helpers.pick_best_candidate(tracks, "Blinding Lights", ["The Weeknd"])
        self.assertIsNotNone(best)
        self.assertEqual(best["url"], "https://music.amazon.co.uk/tracks/B086QTLJTJ")


class SpotifyHelperTests(unittest.TestCase):
    def test_parse_spotify_url_variants(self) -> None:
        self.assertEqual(helpers.parse_spotify_url("https://open.spotify.com/track/0VjIjW4GlUZAMYd2vXMi3b?si=123"), ("track", "0VjIjW4GlUZAMYd2vXMi3b"))
        self.assertEqual(helpers.parse_spotify_url("https://open.spotify.com/intl-en/album/4yP0hdKOZPNshxUOjY0cZj"), ("album", "4yP0hdKOZPNshxUOjY0cZj"))
        self.assertEqual(helpers.parse_spotify_url("spotify:playlist:37i9dQZF1DXcBWIGoYBM5M"), ("playlist", "37i9dQZF1DXcBWIGoYBM5M"))

        mock_resp = MagicMock(url="https://open.spotify.com/track/0VjIjW4GlUZAMYd2vXMi3b")
        with patch.object(helpers.requests, "get", return_value=mock_resp):
            self.assertEqual(helpers.parse_spotify_url("https://spotify.link/abc123"), ("track", "0VjIjW4GlUZAMYd2vXMi3b"))

        with self.assertRaises(ValueError):
            helpers.parse_spotify_url("https://example.com/not-spotify")

    def test_embed_track_and_album_parsing(self) -> None:
        track_html = _wrap_next_data({"name": "Blinding Lights", "artists": [{"name": "The Weeknd"}]})
        with patch.object(helpers.requests, "get", return_value=MagicMock(text=track_html)):
            track = helpers.get_spotify_single("https://open.spotify.com/track/0VjIjW4GlUZAMYd2vXMi3b")
        self.assertIsInstance(track, helpers.Track)
        self.assertEqual((track.title, track.artists), ("Blinding Lights", ["The Weeknd"]))

        album_html = _wrap_next_data({
            "name": "After Hours",
            "artists": [{"name": "The Weeknd"}],
            "trackList": [{"title": "Alone Again", "subtitle": "The Weeknd", "uri": "spotify:track:123"}],
        })
        with patch.object(helpers.requests, "get", return_value=MagicMock(text=album_html)):
            album = helpers.get_spotify_single("https://open.spotify.com/album/4yP0hdKOZPNshxUOjY0cZj")
        self.assertIsInstance(album, helpers.Album)
        self.assertEqual(len(album.tracks), 1)
        self.assertEqual(album.tracks[0].title, "Alone Again")

    def test_playlist_triggers_playwright_fallback_at_100_tracks(self) -> None:
        entity = {
            "name": "Big Playlist",
            "trackList": [{"title": f"Song {i}", "subtitle": "Artist", "uri": f"spotify:track:id{i}"} for i in range(100)],
        }
        pw_result = helpers.Playlist(name="Big Playlist", tracks=[helpers.Track(f"Song {i}", ["Artist"]) for i in range(125)])
        with patch.object(helpers.requests, "get", return_value=MagicMock(text=_wrap_next_data(entity))), patch.object(
            helpers, "_extract_spotify_playlist_playwright", return_value=pw_result
        ) as mock_pw:
            playlist = helpers.get_spotify_playlist("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M")
        mock_pw.assert_called_once()
        self.assertEqual(len(playlist.tracks), 125)


class YtmHelperTests(unittest.TestCase):
    def test_parse_ytm_url_variants(self) -> None:
        self.assertEqual(helpers.parse_ytm_url("https://music.youtube.com/watch?v=abc123&list=PL999", prefer="single"), ("track", "abc123"))
        self.assertEqual(helpers.parse_ytm_url("https://music.youtube.com/watch?v=abc123&list=PL999", prefer="playlist"), ("playlist", "PL999"))
        self.assertEqual(helpers.parse_ytm_url("https://youtu.be/abc123"), ("track", "abc123"))
        self.assertEqual(helpers.parse_ytm_url("https://music.youtube.com/browse/MPREb_12345"), ("album_browse", "MPREb_12345"))
        self.assertEqual(helpers.parse_ytm_url("https://music.youtube.com/playlist?list=OLAK5uy_abc", prefer="single"), ("album_playlist", "OLAK5uy_abc"))
        with self.assertRaises(ValueError):
            helpers.parse_ytm_url("https://example.com/foo")

    def test_get_ytm_single_fallback_and_playlist(self) -> None:
        yt = MagicMock()
        yt.get_watch_playlist.return_value = {
            "tracks": [{"title": "Blinding Lights", "artists": [{"name": "The Weeknd"}], "album": {"name": "After Hours"}}]
        }
        track = helpers.get_ytm_single("https://music.youtube.com/watch?v=fHI8X4OXluQ", yt=yt)
        self.assertIsInstance(track, helpers.Track)
        self.assertEqual((track.title, track.album), ("Blinding Lights", "After Hours"))

        yt.get_watch_playlist.side_effect = RuntimeError("boom")
        yt.get_song.return_value = {"videoDetails": {"title": "Starboy", "author": "The Weeknd - Topic"}}
        track2 = helpers.get_ytm_single("https://music.youtube.com/watch?v=34Na4j8AVgA", yt=yt)
        self.assertEqual((track2.title, track2.artists), ("Starboy", ["The Weeknd"]))

        yt.get_album_browse_id.return_value = "MPREb_xyz"
        yt.get_album.return_value = {
            "title": "After Hours",
            "artists": [{"name": "The Weeknd"}],
            "tracks": [{"title": "Alone Again", "videoId": "v1", "artists": []}],
        }
        album = helpers.get_ytm_single("https://music.youtube.com/playlist?list=OLAK5uy_abc", yt=yt)
        self.assertIsInstance(album, helpers.Album)
        self.assertEqual(album.tracks[0].artists, ["The Weeknd"])

        yt.get_playlist.return_value = {
            "title": "My Mix",
            "tracks": [
                {"title": "Good Track", "videoId": "v1", "artists": [{"name": "A - Topic"}]},
                {"title": "Deleted", "videoId": None, "artists": []},
                {"title": "", "videoId": "v2", "artists": []},
            ],
        }
        pl = helpers.get_ytm_playlist("https://music.youtube.com/playlist?list=PL123", yt=yt)
        self.assertEqual((pl.name, len(pl.tracks), pl.tracks[0].artists), ("My Mix", 1, ["A"]))


class CyanAndSourcesTests(unittest.TestCase):
    def test_init_script_and_expected_count(self) -> None:
        script = cyan.build_local_storage_init_script("cyanSettings", {"codec": "opus", "saveToDisk": False})
        self.assertEqual(
            script,
            'window.localStorage.setItem("cyanSettings", "{\\"codec\\": \\"opus\\", \\"saveToDisk\\": false}");',
        )
        self.assertEqual(cyan.expected_download_count({"sidecarLyrics": "off"}, multi_file=False), 1)
        self.assertEqual(cyan.expected_download_count({"sidecarLyrics": "synced"}, multi_file=False), 2)
        self.assertIsNone(cyan.expected_download_count({"sidecarLyrics": "off"}, multi_file=True))

    def test_download_batch_continues_past_failures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "My Playlist"
            tracks = [
                helpers.Track("Good", ["A"], amazon_url="https://music.amazon.co.uk/tracks/B000000001"),
                helpers.Track("Bad", ["B"], amazon_url="https://music.amazon.co.uk/tracks/B000000002"),
            ]
            fake_cyan = _make_async_session()

            async def fake_dl(url, output_dir=None, *, multi_file=False, page=None, quiet=False):
                await asyncio.sleep(0)
                if url.endswith("002"):
                    raise RuntimeError("timeout")
                return [out_dir / "Good.flac"]

            fake_cyan.download = AsyncMock(side_effect=fake_dl)
            with patch.object(cyan, "Cyan", return_value=fake_cyan), patch.object(config, "get", return_value=2):
                summary = cyan.download_batch(tracks, output_dir=out_dir, unmatched=[helpers.Track("Missing", ["C"])], interactive_retry=False)

            self.assertTrue(out_dir.is_dir())
            self.assertEqual((len(summary["succeeded"]), len(summary["failed"]), len(summary["unmatched"])), (1, 1, 1))

    def test_resolve_and_download_pipelined_and_dedupes_urls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "Pipelined"
            tracks = [
                helpers.Track("Hit", ["A"]),
                helpers.Track("Hit", ["A"]),
                helpers.Track("Miss", ["B"]),
                helpers.Track("Boom", ["C"]),
            ]
            fake_amazon = _make_async_session()
            fake_cyan = _make_async_session()

            async def fake_search(track, page=None):
                await asyncio.sleep(0)
                return {
                    "Hit": "https://music.amazon.co.uk/tracks/B000000001",
                    "Boom": "https://music.amazon.co.uk/tracks/B000000003",
                }.get(track.title)

            async def fake_dl(url, output_dir=None, *, multi_file=False, page=None, quiet=False):
                await asyncio.sleep(0)
                if url.endswith("003"):
                    raise RuntimeError("dl failed")
                return [out_dir / "Hit.flac"]

            fake_amazon.search_track = AsyncMock(side_effect=fake_search)
            fake_cyan.download = AsyncMock(side_effect=fake_dl)
            fake_cfg = {"match_concurrency": 2, "download_concurrency": 2, "amazon_domain": "music.amazon.co.uk", "headless": True, "download_settle_ms": 0}

            with patch.object(cyan, "AmazonSession", return_value=fake_amazon), patch.object(
                cyan, "Cyan", return_value=fake_cyan
            ), patch.object(config, "load_settings", return_value=fake_cfg):
                summary = cyan.resolve_and_download_playlist(tracks, output_dir=out_dir, interactive_retry=False)

            self.assertEqual(fake_amazon.search_track.call_count, 3)
            self.assertEqual((len(summary["succeeded"]), len(summary["unmatched"]), len(summary["failed"])), (1, 1, 1))

            dup_tracks = [
                helpers.Track("Collab Track", ["Artist X"], source_url="https://ytm/1"),
                helpers.Track("Collab Track", ["Artist X", "Artist Y"], source_url="https://ytm/2"),
            ]
            fake_amazon.search_track = AsyncMock(return_value="https://music.amazon.co.uk/tracks/B000000099")
            fake_cyan.download = AsyncMock(return_value=[out_dir / "Artist X - Collab Track.flac"])
            with patch.object(cyan, "AmazonSession", return_value=fake_amazon), patch.object(
                cyan, "Cyan", return_value=fake_cyan
            ), patch.object(config, "load_settings", return_value=fake_cfg):
                dup_summary = cyan.resolve_and_download_playlist(dup_tracks, output_dir=out_dir, interactive_retry=False)

            self.assertEqual(fake_cyan.download.call_count, 1)
            self.assertEqual(len(dup_summary["succeeded"]), 1)

    def test_prompt_manual_retries_skip_retry_fail_and_quit(self) -> None:
        t_miss1 = helpers.Track("Miss 1", ["A"])
        t_miss2 = helpers.Track("Miss 2", ["B"])
        t_fail = helpers.Track("Fail 1", ["C"])
        summary = {"succeeded": [], "unmatched": [t_miss1, t_miss2], "failed": [(t_fail, "timeout")]}

        answers = [
            "https://music.amazon.co.uk/tracks/B000000001",
            "https://music.amazon.co.uk/tracks/B000000002",
            "q",
        ]

        def make_text(*args, **kwargs):
            return MagicMock(ask=MagicMock(return_value=answers.pop(0)))

        async def fake_dl_tracks(tracks, target_dir, concurrency):
            return [(tracks[0], [target_dir / "Miss 1.flac"])], [(tracks[1], "bad url")], []

        with tempfile.TemporaryDirectory() as tmp, patch.object(
            cyan, "_is_interactive", return_value=True
        ), patch.object(cyan.questionary, "confirm", return_value=MagicMock(ask=MagicMock(return_value=True))), patch.object(
            cyan.questionary, "text", side_effect=make_text
        ), patch.object(cyan, "_download_tracks_async", side_effect=fake_dl_tracks), patch.object(
            config, "get", return_value=2
        ):
            updated = cyan.prompt_manual_retries(summary, Path(tmp))

        self.assertEqual([t.title for t, _ in updated["succeeded"]], ["Miss 1"])
        self.assertEqual(updated["unmatched"], [])
        self.assertEqual([t.title for t, _ in updated["failed"]], ["Fail 1", "Miss 2"])

    def test_sources_wiring(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dl_dir = Path(tmp)

            pl_amz = helpers.Playlist("Road Trip: 2026", [helpers.Track("T1", ["A"], amazon_url="https://music.amazon.co.uk/tracks/B000000001")])
            fake_session = _make_async_session()
            fake_session.get_amazon_playlist = AsyncMock(return_value=pl_amz)
            with patch.object(amazon_music, "AmazonSession", return_value=fake_session), patch.object(
                amazon_music, "download_batch"
            ) as mock_batch, patch.object(config, "get", return_value=dl_dir):
                amazon_music.download_playlist("https://music.amazon.co.uk/playlists/B012345678")
            self.assertEqual(mock_batch.call_args.kwargs["output_dir"], dl_dir / "Road Trip 2026")

            fake_session.search_track = AsyncMock(return_value=None)
            with patch.object(spotify, "get_spotify_single", return_value=helpers.Track("Rare", ["Artist"])), patch.object(
                cyan, "AmazonSession", return_value=fake_session
            ), patch.object(cyan, "prompt_manual_single_url", return_value="https://music.amazon.co.uk/tracks/B000000099"), patch.object(
                cyan, "download_song"
            ) as mock_dl:
                spotify.download_single("https://open.spotify.com/track/xyz")
            mock_dl.assert_called_once_with("https://music.amazon.co.uk/tracks/B000000099", multi_file=False)

            album = helpers.Album("Test Album", ["Artist"], tracks=[helpers.Track("T1", ["Artist"])])
            fake_session.search_album = AsyncMock(return_value=None)
            with patch.object(cyan, "AmazonSession", return_value=fake_session), patch.object(
                cyan, "resolve_and_download_playlist"
            ) as mock_pipe, patch.object(config, "get", return_value=dl_dir):
                cyan.download_resolved_single(album)
            self.assertEqual(mock_pipe.call_args.kwargs["output_dir"], dl_dir / "Test Album")

            pl_ytm = helpers.Playlist("YTM Mix", [helpers.Track("Track 1", ["Artist 1"])])
            with patch.object(youtube_music, "get_ytm_playlist", return_value=pl_ytm), patch.object(
                youtube_music, "resolve_and_download_playlist"
            ) as mock_pipe, patch.object(config, "get", return_value=dl_dir):
                youtube_music.download_playlist("https://music.youtube.com/playlist?list=PL123")
            self.assertEqual(mock_pipe.call_args.kwargs["output_dir"], dl_dir / "YTM Mix")


class CliAndDetectTests(unittest.TestCase):
    def test_detect_source(self) -> None:
        self.assertEqual(helpers.detect_source("https://music.amazon.co.uk/tracks/B000000010"), ("amazon", "single"))
        self.assertEqual(helpers.detect_source("https://music.amazon.com/playlists/B012345678"), ("amazon", "playlist"))
        self.assertEqual(helpers.detect_source("https://open.spotify.com/track/abc123"), ("spotify", "single"))
        self.assertEqual(helpers.detect_source("spotify:playlist:abc123"), ("spotify", "playlist"))
        self.assertEqual(helpers.detect_source("https://music.youtube.com/watch?v=abc&list=PL1"), ("ytm", "single"))
        self.assertEqual(helpers.detect_source("https://music.youtube.com/watch?v=abc&list=PL1", force="playlist"), ("ytm", "playlist"))
        self.assertEqual(helpers.detect_source("https://music.youtube.com/playlist?list=OLAK5uy_abc"), ("ytm", "single"))
        with self.assertRaises(ValueError):
            helpers.detect_source("https://example.com/nope")

    def test_is_ambiguous_ytm_url(self) -> None:
        self.assertTrue(helpers.is_ambiguous_ytm_url("https://music.youtube.com/watch?v=abc&list=PL1"))
        self.assertFalse(helpers.is_ambiguous_ytm_url("https://music.youtube.com/watch?v=abc"))
        self.assertFalse(helpers.is_ambiguous_ytm_url("https://music.youtube.com/playlist?list=PL1"))
        self.assertFalse(helpers.is_ambiguous_ytm_url("https://open.spotify.com/track/abc123"))

    def test_interactive_menu_autodetect_and_ambiguous_prompt(self) -> None:
        with patch.object(
            cli_main.questionary, "select", return_value=MagicMock(ask=MagicMock(return_value="download"))
        ) as mock_select, patch.object(
            cli_main.questionary,
            "text",
            return_value=MagicMock(ask=MagicMock(return_value="https://open.spotify.com/track/abc123")),
        ), patch.object(spotify, "download_single") as mock_single:
            cli_main._interactive_menu()
        self.assertEqual(mock_select.call_count, 1)
        mock_single.assert_called_once_with("https://open.spotify.com/track/abc123")

        select_answers = ["download", "playlist"]
        with patch.object(
            cli_main.questionary,
            "select",
            side_effect=lambda *a, **kw: MagicMock(ask=MagicMock(return_value=select_answers.pop(0))),
        ) as mock_select2, patch.object(
            cli_main.questionary,
            "text",
            return_value=MagicMock(ask=MagicMock(return_value="https://music.youtube.com/watch?v=abc&list=PL1")),
        ), patch.object(youtube_music, "download_playlist") as mock_pl:
            cli_main._interactive_menu()
        self.assertEqual(mock_select2.call_count, 2)
        mock_pl.assert_called_once_with("https://music.youtube.com/watch?v=abc&list=PL1")

    def test_typer_cli_flags_and_errors(self) -> None:
        runner = CliRunner()
        help_res = runner.invoke(cli_main.app, ["--help"])
        self.assertEqual(help_res.exit_code, 0)
        self.assertIn("--codec", help_res.output)
        self.assertIn("--no-retry", help_res.output)

        bad_combo = runner.invoke(cli_main.app, ["https://open.spotify.com/track/123", "--playlist", "--single"])
        self.assertEqual(bad_combo.exit_code, 1)

        bad_url = runner.invoke(cli_main.app, ["https://example.com/nope"])
        self.assertEqual(bad_url.exit_code, 1)

        seen: dict = {}

        def fake_dl_playlist(url: str) -> None:
            seen["url"] = url
            seen["codec"] = config.get_cyan_settings()["codec"]
            seen["retry"] = config.get("interactive_retry")
            seen["out"] = config.get("downloads_dir")

        with tempfile.TemporaryDirectory() as tmp, patch.object(
            youtube_music, "download_playlist", side_effect=fake_dl_playlist
        ):
            res = runner.invoke(
                cli_main.app,
                ["https://music.youtube.com/playlist?list=PL123", "--codec", "opus", "-o", tmp, "--no-retry"],
            )
        self.assertEqual(res.exit_code, 0)
        self.assertEqual(seen["url"], "https://music.youtube.com/playlist?list=PL123")
        self.assertEqual(seen["codec"], "opus")
        self.assertFalse(seen["retry"])
        self.assertEqual(seen["out"], Path(tmp).resolve())


if __name__ == "__main__":
    unittest.main()
