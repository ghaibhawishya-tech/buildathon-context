import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import urlsplit

import live_capture
from media import probe, run

HOSTS = {"media.example"}
URL = "https://media.example/live.m3u8"


class LiveCaptureTests(unittest.TestCase):
    def test_pinned_transport_denies_unapproved_redirect(self):
        response = MagicMock(status=302)
        response.__enter__.return_value = response
        response.getheader.return_value = "https://other.example/segment.ts"
        with (
            patch.object(live_capture, "public_ip", return_value="8.8.8.8"),
            patch.object(live_capture, "PinnedHTTPS") as connection,
        ):
            connection.return_value.getresponse.return_value = response
            with self.assertRaisesRegex(ValueError, "approved HTTPS host"):
                live_capture.get_live(URL, HOSTS, 1024, float("inf"), None)
            connection.assert_called_once_with("media.example", "8.8.8.8", 10, None)
            connection.return_value.close.assert_called_once()

    def test_mixed_public_and_private_dns_is_rejected(self):
        with (
            patch.object(
                live_capture.socket,
                "getaddrinfo",
                return_value=[
                    (0, 0, 0, "", (ip, 443)) for ip in ("8.8.8.8", "10.0.0.1")
                ],
            ),
            self.assertRaisesRegex(ValueError, "public IPv4"),
        ):
            live_capture.public_ip("media.example")

    def test_transport_enforces_size_even_when_no_content_length(self):
        response = MagicMock(status=200)
        response.__enter__.return_value = response
        response.read1.return_value = b"too much"
        with (
            patch.object(live_capture, "public_ip", return_value="8.8.8.8"),
            patch.object(live_capture, "PinnedHTTPS") as connection,
        ):
            connection.return_value.getresponse.return_value = response
            with self.assertRaisesRegex(ValueError, "size limit"):
                live_capture.get_live(URL, HOSTS, 4, float("inf"), None)
            response.read1.assert_called_once_with(5)
            connection.return_value.close.assert_called_once()

    def test_protocol_and_playlist_features_are_checked(self):
        for url in (
            "http://media.example/live.m3u8",
            "https://user@media.example/live.m3u8",
            "https://media.example:444/live.m3u8",
            "https://media.example.evil/live.m3u8",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                live_capture.checked_live_url(url, HOSTS)
        for tag in (
            "#EXT-X-BYTERANGE:200@0",
            '#EXT-X-MAP:URI="init.mp4"',
            '#EXT-X-KEY:METHOD=AES-128,URI="https://media.example/key"',
        ):
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                live_capture.parse_playlist(
                    f"#EXTM3U\n{tag}\n#EXTINF:10,\nsegment.ts\n".encode()
                )

    def test_chat_uses_playlist_wall_time_and_drops_raw_messages(self):
        chat = live_capture.PublicLiveChat("key", "video", 5)
        lookup = {"items": [{"liveStreamingDetails": {"activeLiveChatId": "stream"}}]}
        messages = {
            "pollingIntervalMillis": 5000,
            "nextPageToken": "next",
            "items": [
                {
                    "id": str(i),
                    "snippet": {
                        "type": "textMessageEvent",
                        "authorChannelId": str(i),
                        "publishedAt": "2026-12-15T12:00:17+00:00",
                        "displayMessage": "pog",
                    },
                }
                for i in range(3)
            ],
        }
        with patch.object(chat, "get", side_effect=[lookup, messages]) as request:
            chat.poll()
            chat.poll()
        self.assertEqual(request.call_count, 2)
        self.assertEqual(chat.token, "next")
        origin = live_capture.wall_timestamp("2026-12-15T12:00:00+00:00")
        peaks = chat.peaks(origin, 180)
        self.assertEqual(len(peaks), 1)
        self.assertEqual(peaks[0]["at"], 12.5)
        self.assertEqual(peaks[0]["terms"], ["pog"])
        self.assertEqual(set(peaks[0]), {"at", "count", "terms", "strength"})
        self.assertEqual(chat.peaks(None, 180), [])

    def test_capture_uses_live_edge_and_creates_playable_bounded_video(self):
        with tempfile.TemporaryDirectory() as work:
            directory = Path(work)
            run(
                [
                    "-f",
                    "lavfi",
                    "-i",
                    "color=red:s=96x54:r=2",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=200:sample_rate=16000",
                    "-t",
                    180,
                    "-c:v",
                    "libx264",
                    "-g",
                    20,
                    "-c:a",
                    "aac",
                    "-hls_time",
                    10,
                    "-hls_list_size",
                    0,
                    directory / "complete.m3u8",
                ],
                timeout=30,
            )
            complete = (directory / "complete.m3u8").read_bytes()
            initial = (
                b"#EXTM3U\n#EXT-X-TARGETDURATION:10\n#EXT-X-MEDIA-SEQUENCE:0\n"
                b"#EXTINF:10,\nnever-fetch.ts\n#EXTINF:10,\ncomplete0.ts\n"
            )
            final = complete.replace(
                b"#EXT-X-MEDIA-SEQUENCE:0", b"#EXT-X-MEDIA-SEQUENCE:1"
            )
            playlist = iter((initial, final))
            seen = []

            def get(url, hosts, limit, deadline, context):
                name = Path(urlsplit(url).path).name
                seen.append(name)
                if url == URL:
                    return url, next(playlist)
                return url, (directory / name).read_bytes()

            fake_time = SimpleNamespace(monotonic=lambda: 0, sleep=lambda _: None)
            output = directory / "source"
            ffmpeg_run = subprocess.run

            def run_with_diagnostics(*args, **kwargs):
                result = ffmpeg_run(*args, **kwargs)
                if result.returncode:
                    print(
                        f"FFmpeg exited with {result.returncode}: {result.stderr.decode(errors='replace')}"
                    )
                return result

            with (
                patch.object(live_capture, "time", fake_time),
                patch.object(live_capture, "get_live", side_effect=get),
                patch.object(subprocess, "run", side_effect=run_with_diagnostics),
            ):
                peaks = live_capture.capture_live(URL, output, minutes=3, hosts=HOSTS)
            duration, video = probe(output)
            self.assertTrue(video)
            self.assertLessEqual(abs(duration - 180), 1)
            self.assertEqual(peaks, [])
            self.assertNotIn("never-fetch.ts", seen)
            self.assertEqual(seen.count("complete0.ts"), 1)


if __name__ == "__main__":
    unittest.main()
