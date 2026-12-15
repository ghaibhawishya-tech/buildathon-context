"""Resumable YouTube transfer for the personal automation worker."""

import re
import time
from urllib.parse import urlsplit

import requests

UPLOAD = "https://www.googleapis.com/upload/youtube/v3/videos"
CHUNK_BYTES = 8 * 1024**2
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
TRANSIENT = {408, 429, 500, 502, 503, 504}


def completed_id(response):
    try:
        video = response.json()["id"]
    except (ValueError, KeyError, TypeError):
        raise ValueError(
            "YouTube did not confirm a video ID. Retry the saved upload session."
        ) from None
    if not isinstance(video, str) or not VIDEO_ID.fullmatch(video):
        raise ValueError("YouTube returned an invalid video ID. Check YouTube Studio.")
    return video


def upload_url(value):
    parsed = urlsplit(value or "")
    if (
        parsed.scheme != "https"
        or parsed.netloc not in {"www.googleapis.com", "upload.youtube.com"}
        or not parsed.path.startswith("/upload/youtube/")
    ):
        raise ValueError("YouTube did not return a valid upload session.")
    return value


def request_error(response, resumed=False):
    if resumed and response.status_code in (404, 410):
        raise ValueError(
            "The YouTube session expired. Check YouTube Studio for this clip before starting another job."
        )
    if response.status_code in (401, 403):
        raise ValueError(
            "YouTube declined the upload. Check the channel, API access, and quota."
        )
    raise ValueError("YouTube could not complete the request. Retry the saved job.")


def upload(path, metadata, token, session_url, save_session, *, http=requests):
    size = path.stat().st_size
    headers = {"Authorization": f"Bearer {token}"}
    if session_url:
        location = upload_url(session_url)
        inspect = True
    else:
        response = http.post(
            UPLOAD,
            params={
                "uploadType": "resumable",
                "part": "snippet,status",
                "notifySubscribers": "false",
            },
            headers={
                **headers,
                "X-Upload-Content-Type": "video/mp4",
                "X-Upload-Content-Length": str(size),
            },
            json=metadata,
            allow_redirects=False,
            timeout=(10, 30),
        )
        if response.status_code not in (200, 201):
            request_error(response)
        location = upload_url(response.headers.get("Location"))
        save_session(location)
        inspect = False

    offset = failures = 0
    with path.open("rb") as media:
        while True:
            data = b""
            content_range = f"bytes */{size}"
            if not inspect:
                media.seek(offset)
                data = media.read(CHUNK_BYTES)
                content_range = f"bytes {offset}-{offset + len(data) - 1}/{size}"
            try:
                response = http.put(
                    location,
                    data=data,
                    headers={
                        **headers,
                        "Content-Range": content_range,
                        "Content-Length": str(len(data)),
                        "Content-Type": "video/mp4",
                    },
                    timeout=(10, 120),
                    allow_redirects=False,
                )
            except (requests.ConnectionError, requests.Timeout):
                response = None
            if response is None or response.status_code in TRANSIENT:
                failures += 1
                if failures >= 4:
                    raise ValueError(
                        "YouTube is temporarily unavailable. Retry the saved job."
                    )
                time.sleep(2 ** (failures - 1))
                inspect = True
                continue
            if response.status_code in (200, 201):
                return completed_id(response)
            if response.status_code != 308:
                request_error(response, resumed=True)
            acknowledged = response.headers.get("Range")
            match = re.fullmatch(r"bytes=0-(\d+)", acknowledged or "")
            next_offset = int(match[1]) + 1 if match else 0
            if (
                (acknowledged and not match)
                or next_offset >= size
                or (not inspect and next_offset <= offset)
            ):
                raise ValueError(
                    "YouTube returned an unexpected transfer position. Retry the saved job."
                )
            if next_offset > offset:
                failures = 0
            offset = next_offset
            inspect = False
