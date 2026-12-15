"""Capture a bounded, operator-authorized HTTPS HLS stream to a local worker file."""

import http.client
import ipaddress
import json
import math
import re
import socket
import ssl
import struct
import subprocess
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit

import requests

from chat import chat_peaks
from media import run

MAX_PLAYLIST = 512 * 1024
MAX_INIT = 4 * 1024**2
MAX_SEGMENT = 32 * 1024**2
MAX_CAPTURE = 512 * 1024**2
REDIRECTS = {301, 302, 303, 307, 308}
YOUTUBE_API = "https://youtube.googleapis.com/youtube/v3/"


def checked_live_url(url, hosts):
    if (
        len(url) > 8192
        or not url.isascii()
        or any(ord(char) <= 32 or ord(char) == 127 for char in url)
        or "\\" in url
    ):
        raise ValueError("Use a valid HTTPS live media URL.")
    parsed = urlsplit(url)
    host = parsed.hostname
    if (
        parsed.scheme != "https"
        or host is None
        or host not in hosts
        or not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", host)
        or parsed.netloc.lower() not in (host, f"{host}:443")
        or parsed.fragment
    ):
        raise ValueError(
            "Live media and all redirects must use an approved HTTPS host."
        )
    return parsed


def public_ip(host):
    addresses = {
        ipaddress.IPv4Address(row[4][0])
        for row in socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM)
    }
    if not addresses or any(not ip.is_global or ip.is_multicast for ip in addresses):
        raise ValueError("The live media host must resolve to public IPv4 addresses.")
    return str(min(addresses))


class PinnedHTTPS(http.client.HTTPSConnection):
    """Connect to the validated address while verifying TLS for the original host."""

    def __init__(self, host, address, timeout, context):
        super().__init__(host, timeout=timeout, context=context)
        self.address = address

    def connect(self):
        tcp = socket.create_connection((self.address, 443), timeout=self.timeout)
        try:
            self.sock = self._context.wrap_socket(tcp, server_hostname=self.host)
        except BaseException:
            tcp.close()
            raise


def get_live(url, hosts, limit, deadline, context):
    for _ in range(5):
        parsed = checked_live_url(url, hosts)
        host = parsed.hostname
        timeout = min(10, deadline - time.monotonic())
        if timeout <= 0:
            raise ValueError("The live capture window timed out.")
        try:
            address = public_ip(host)
            connection = PinnedHTTPS(host, address, timeout, context)
            try:
                target = urlunsplit(("", "", parsed.path or "/", parsed.query, ""))
                # Keep an absolute path even if a provider emits a double leading slash.
                if target.startswith("//"):
                    raise ValueError("Use a valid HTTPS live media path.")
                connection.request(
                    "GET", target, headers={"Accept-Encoding": "identity"}
                )
                with connection.getresponse() as response:
                    if response.status in REDIRECTS and response.getheader("Location"):
                        url = urljoin(url, response.getheader("Location"))
                        continue
                    if response.status != 200:
                        raise ValueError(
                            "The live media link is unavailable or requires access."
                        )
                    body = bytearray()
                    while True:
                        if time.monotonic() >= deadline:
                            raise ValueError("The live capture window timed out.")
                        chunk = response.read1(min(65536, limit + 1 - len(body)))
                        if not chunk:
                            return url, bytes(body)
                        body.extend(chunk)
                        if len(body) > limit:
                            raise ValueError(
                                "The live capture exceeded its media size limit."
                            )
            finally:
                connection.close()
        except (OSError, http.client.HTTPException):
            raise ValueError("Could not reach the approved live media host.") from None
    raise ValueError("The live media link redirected too many times.")


@dataclass(frozen=True)
class Segment:
    uri: str
    seconds: float
    wall_time: float | None
    initialization: str | None


@dataclass(frozen=True)
class Playlist:
    sequence: int
    segments: list[Segment]
    target: int
    finished: bool
    variant: str | None


def wall_timestamp(value):
    timestamp = datetime.fromisoformat(value)
    if timestamp.tzinfo is None:
        raise ValueError("Live chat timestamps require an explicit timezone.")
    return timestamp.timestamp()


def parse_playlist(body):
    try:
        lines = [
            line.strip() for line in body.decode("utf-8").splitlines() if line.strip()
        ]
    except UnicodeError:
        raise ValueError("The link must serve a UTF-8 HLS playlist.") from None
    if not lines or lines[0] != "#EXTM3U":
        raise ValueError("Paste a direct live HLS playlist URL (.m3u8).")
    sequence, target = 0, 6
    duration = bandwidth = wall_time = initialization = None
    separate_audio = finished = False
    variants, segments = [], []
    for line in lines[1:]:
        tag, _, value = line.partition(":")
        if tag == "#EXT-X-STREAM-INF":
            match = re.search(r"(?:^|,)BANDWIDTH=(\d+)(?:,|$)", value)
            bandwidth = int(match[1]) if match else None
            separate_audio = bool(re.search(r"(?:^|,)AUDIO=", value))
        elif tag in ("#EXT-X-MEDIA-SEQUENCE", "#EXT-X-TARGETDURATION"):
            if not re.fullmatch(r"[0-9]{1,15}", value):
                raise ValueError(
                    "The live playlist has invalid sequence or duration values."
                )
            if tag == "#EXT-X-MEDIA-SEQUENCE":
                sequence = int(value)
            else:
                target = int(value)
        elif tag == "#EXTINF":
            try:
                duration = float(value.split(",", 1)[0])
            except ValueError:
                duration = 0
            if not 0.5 <= duration <= 60:
                raise ValueError("Live media segments must be 0.5–60 seconds each.")
        elif tag == "#EXT-X-PROGRAM-DATE-TIME":
            try:
                wall_time = wall_timestamp(value)
            except ValueError:
                wall_time = None
        elif tag == "#EXT-X-ENDLIST":
            finished = True
        elif tag == "#EXT-X-MAP":
            init = re.fullmatch(r'URI="([^"]+)"', value)
            if init is None:
                raise ValueError(
                    "Use a complete fMP4 initialization file without a byte range."
                )
            initialization = init[1]
        elif tag in (
            "#EXT-X-BYTERANGE",
            "#EXT-X-DISCONTINUITY",
            "#EXT-X-GAP",
            "#EXT-X-SKIP",
        ):
            raise ValueError("Use a continuous HLS feed with full segments.")
        elif tag == "#EXT-X-KEY" and value != "METHOD=NONE":
            raise ValueError("Use an unencrypted, authorized HLS feed.")
        elif not line.startswith("#"):
            if duration is not None:
                segments.append(Segment(line, duration, wall_time, initialization))
                if wall_time is not None:
                    wall_time += duration
                duration = None
            elif bandwidth is not None and not separate_audio:
                variants.append((bandwidth, line))
            bandwidth = None
    if not 1 <= target <= 60 or (segments and variants):
        raise ValueError(
            "The HLS playlist is invalid or uses unsupported segment durations."
        )
    if not segments and not variants and not finished:
        raise ValueError("The live playlist has no complete segments to capture.")
    return Playlist(
        sequence, segments, target, finished, min(variants)[1] if variants else None
    )


def mp4_boxes(payload):
    """Read top-level ISO media boxes without opening embedded references."""
    offset = 0
    types = set()
    while offset < len(payload):
        remaining = len(payload) - offset
        if remaining < 8:
            raise ValueError("The fMP4 feed contains an incomplete media box.")
        length, kind = struct.unpack_from(">I4s", payload, offset)
        header = 8
        if length == 1 and remaining >= 16:
            length = struct.unpack_from(">Q", payload, offset + 8)[0]
            header = 16
        elif length == 0:
            length = remaining
        if not header <= length <= remaining:
            raise ValueError("The fMP4 feed contains an invalid media box.")
        types.add(kind)
        offset += length
    return types


def check_segment(payload, fragmented):
    if fragmented:
        boxes = mp4_boxes(payload)
        if not {b"moof", b"mdat"} <= boxes or b"moov" in boxes:
            raise ValueError("The HLS link must serve complete fMP4 media fragments.")
    elif (
        len(payload) < 376
        or len(payload) % 188
        or payload[0] != 0x47
        or payload[188] != 0x47
    ):
        raise ValueError(
            "Use clear MPEG-TS segments or fMP4 segments with an initialization map."
        )


class PublicLiveChat:
    """Poll the optional official API at its supplied cadence; persist only peaks."""

    def __init__(self, key, video_id, delay):
        self.key = key
        self.video_id = video_id
        self.delay = delay
        self.next_at = 0
        self.chat_id = None
        self.token = None
        self.messages = {}

    def get(self, resource, **params):
        response = requests.get(
            YOUTUBE_API + resource,
            headers={"X-Goog-Api-Key": self.key},
            params=params,
            timeout=(2, 3),
            allow_redirects=False,
        )
        response.raise_for_status()
        return response.json()

    def poll(self):
        if time.monotonic() < self.next_at:
            return
        try:
            if not self.chat_id:
                items = self.get(
                    "videos", part="liveStreamingDetails", id=self.video_id
                )["items"]
                self.chat_id = items[0]["liveStreamingDetails"]["activeLiveChatId"]
            params = {
                "part": "id,snippet",
                "liveChatId": self.chat_id,
                "maxResults": 200,
                "fields": "nextPageToken,pollingIntervalMillis,items(id,snippet(type,authorChannelId,publishedAt,displayMessage))",
            }
            if self.token:
                params["pageToken"] = self.token
            page = self.get("liveChat/messages", **params)
            self.token = page.get("nextPageToken")
            self.next_at = time.monotonic() + max(
                8, page["pollingIntervalMillis"] / 1000
            )
            for item in page["items"]:
                snippet = item["snippet"]
                if snippet["type"] == "textMessageEvent" and len(self.messages) < 8000:
                    self.messages[item["id"]] = snippet
        except (requests.RequestException, IndexError, KeyError, TypeError, ValueError):
            # Quota, disabled chat, or an ended event must never interrupt capture.
            self.next_at = math.inf

    def peaks(self, origin, duration):
        if origin is None:
            return []
        lines = []
        for message_id, snippet in self.messages.items():
            try:
                offset = wall_timestamp(snippet["publishedAt"]) - origin - self.delay
                if 0 <= offset < duration:
                    lines.append(
                        json.dumps(
                            {
                                "seconds": offset,
                                "text": snippet["displayMessage"][:240],
                                "id": message_id,
                                "author": snippet.get("authorChannelId"),
                            },
                            ensure_ascii=False,
                        )
                    )
            except (KeyError, TypeError, ValueError):
                continue
        if not lines:
            return []
        return chat_peaks("\n".join(lines).encode(), "live.jsonl", end=duration)


def capture_live(
    url,
    path,
    *,
    minutes=10,
    hosts,
    progress=lambda status: None,
    chat_video_id=None,
    chat_api_key=None,
    chat_delay=0,
):
    """Record up to the requested minutes starting at the live edge and return chat peaks."""
    if type(minutes) is not int or not 3 <= minutes <= 15:
        raise ValueError("Capture from 3 to 15 minutes of live media.")
    if chat_video_id and not re.fullmatch(r"[a-zA-Z0-9_-]{11}", chat_video_id):
        raise ValueError("Choose a valid YouTube video ID for live chat.")
    if not math.isfinite(chat_delay) or not 0 <= chat_delay <= 90:
        raise ValueError("Set live chat delay from 0 to 90 seconds.")
    chat = (
        PublicLiveChat(chat_api_key, chat_video_id, chat_delay)
        if chat_video_id and chat_api_key
        else None
    )
    checked_live_url(url, hosts)
    context = ssl.create_default_context()
    wanted = minutes * 60
    deadline = time.monotonic() + wanted + 75
    elapsed = size = 0
    next_sequence = origin = initialization = None
    path = Path(path)
    with tempfile.TemporaryDirectory(dir=path.parent, prefix="capture-") as directory:
        raw = Path(directory) / "live.media"
        with raw.open("wb") as stream:
            while elapsed < wanted:
                url, body = get_live(url, hosts, MAX_PLAYLIST, deadline, context)
                playlist = parse_playlist(body)
                if playlist.variant:
                    url, body = get_live(
                        urljoin(url, playlist.variant),
                        hosts,
                        MAX_PLAYLIST,
                        deadline,
                        context,
                    )
                    playlist = parse_playlist(body)
                    if playlist.variant:
                        raise ValueError("Use a direct HLS live media playlist.")
                if next_sequence is None:
                    if playlist.finished:
                        raise ValueError(
                            "This stream has ended. Use a finished recording instead."
                        )
                    next_sequence = playlist.sequence + len(playlist.segments) - 1
                if playlist.sequence > next_sequence:
                    raise ValueError(
                        "The live feed skipped media during capture. Try a lower bitrate."
                    )
                if chat:
                    chat.poll()
                for index, segment in enumerate(playlist.segments, playlist.sequence):
                    if index < next_sequence:
                        continue
                    segment_init = (
                        urljoin(url, segment.initialization)
                        if segment.initialization
                        else None
                    )
                    if size == 0 and segment_init:
                        initialization = segment_init
                        _, header = get_live(
                            initialization, hosts, MAX_INIT, deadline, context
                        )
                        boxes = mp4_boxes(header)
                        if (
                            not {b"ftyp", b"moov"} <= boxes
                            or {b"moof", b"mdat"} & boxes
                        ):
                            raise ValueError(
                                "The HLS link returned an invalid fMP4 initialization file."
                            )
                        stream.write(header)
                        size += len(header)
                    elif segment_init != initialization:
                        raise ValueError(
                            "The live feed changed media format or initialization."
                        )
                    _, payload = get_live(
                        urljoin(url, segment.uri),
                        hosts,
                        min(MAX_SEGMENT, MAX_CAPTURE - size),
                        deadline,
                        context,
                    )
                    check_segment(payload, fragmented=initialization is not None)
                    if segment.wall_time is not None and origin is None:
                        origin = segment.wall_time - elapsed
                    stream.write(payload)
                    elapsed += segment.seconds
                    size += len(payload)
                    next_sequence += 1
                    if elapsed >= wanted:
                        break
                progress(f"Capturing live feed · {min(wanted, int(elapsed))}/{wanted}s")
                if playlist.finished or elapsed >= wanted:
                    break
                sleep = min(max(1, playlist.target / 2), deadline - time.monotonic())
                if sleep <= 0:
                    raise ValueError("The live capture window timed out.")
                time.sleep(sleep)
        if elapsed < 150:
            raise ValueError(
                "The stream ended before Aftertone could capture 2½ minutes."
            )
        progress("Preparing captured media")
        prepared = Path(directory) / "live.mkv"
        try:
            run(
                [
                    "-protocol_whitelist",
                    "file",
                    *(
                        ["-f", "mov", "-enable_drefs", "0"]
                        if initialization
                        else ["-f", "mpegts"]
                    ),
                    "-i",
                    raw,
                    "-map",
                    "0:v:0",
                    "-map",
                    "0:a:0?",
                    "-t",
                    min(wanted, elapsed),
                    "-c",
                    "copy",
                    prepared,
                ],
                timeout=60,
            )
        except subprocess.TimeoutExpired:
            raise ValueError("Preparing the captured media timed out.") from None
        if not prepared.is_file():
            raise ValueError("The live feed did not produce playable media.")
        prepared.replace(path)
    return chat.peaks(origin, min(elapsed, wanted)) if chat else []
