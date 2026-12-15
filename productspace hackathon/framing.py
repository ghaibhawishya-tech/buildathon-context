"""Choose a portrait crop using sparse CPU face detection."""

import io
import itertools
import math
import subprocess
from statistics import median
from typing import NamedTuple

MODES = ("fit", "speaker", "gameplay")
FIT = "[0:v]scale=540:960:force_original_aspect_ratio=decrease,pad=540:960:(ow-iw)/2:(oh-ih)/2:color=0x181920,setsar=1"
FILL = "[0:v]scale=540:960:force_original_aspect_ratio=increase:force_divisible_by=2"


class Face(NamedTuple):
    x: float
    y: float
    width: float
    height: float


def face_samples(ffmpeg, input_flags, source, start, duration, step):
    try:
        import cv2
        import numpy as np
    except (ImportError, OSError):
        return []

    try:
        detector = cv2.CascadeClassifier(
            cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
        )
        if detector.empty():
            return []
        frames = subprocess.run(
            [
                ffmpeg,
                "-nostdin",
                "-loglevel",
                "error",
                "-ss",
                str(start),
                *input_flags,
                "-i",
                str(source),
                "-t",
                str(duration),
                "-an",
                "-vf",
                f"fps=1/{step}:start_time=0,scale=512:512:force_original_aspect_ratio=decrease,format=gray",
                "-frames:v",
                "48",
                "-f",
                "image2pipe",
                "-c:v",
                "pgm",
                "-",
            ],
            check=True,
            capture_output=True,
            timeout=90,
        )
        stream = io.BytesIO(frames.stdout)
        samples = []
        while stream.readline() == b"P5\n":
            width, height = map(int, stream.readline().split())
            if stream.readline() != b"255\n":
                return []
            image = np.frombuffer(stream.read(width * height), dtype=np.uint8)
            image = cv2.equalizeHist(image.reshape(height, width))
            boxes = detector.detectMultiScale(
                image, scaleFactor=1.12, minNeighbors=5, minSize=(20, 20)
            )
            samples.append(
                [
                    Face(
                        (x + w / 2) / width, (y + h / 2) / height, w / width, h / height
                    )
                    for x, y, w, h in boxes
                ]
            )
        return samples
    except (cv2.error, OSError, ValueError, subprocess.SubprocessError):
        return []


def speaker_path(samples):
    dominant = [
        max(faces, key=lambda face: face.width * face.height, default=None)
        for faces in samples
    ]
    detected = [face for face in dominant if face]
    if len(detected) < max(2, math.ceil(len(samples) / 5)):
        return [(0.5, 0.45)]

    x, y = detected[0][:2]
    points = []
    for i, face in enumerate(dominant):
        if face:
            # Median filtering ignores one-frame false positives before easing the crop.
            nearby = [f for f in dominant[max(0, i - 1) : i + 2] if f]
            aim_x, aim_y = median(f.x for f in nearby), median(f.y for f in nearby)
            x += (aim_x - x) * 0.6
            y += (aim_y - y) * 0.6
        points.append((x, y))
    return points


def crop_curve(points, step):
    weights = [f"{points[0]:.4f}"]
    for i, (a, b) in enumerate(itertools.pairwise(points)):
        if abs(b - a) >= 0.002:
            weights.append(f"{b - a:+.4f}*clip((t-{i * step})/{step},0,1)")
    return "".join(weights)


def webcam_face(samples):
    candidates = [
        [
            face
            for face in faces
            if face.width < 0.24
            and face.height < 0.4
            and (abs(face.x - 0.5) > 0.23 or abs(face.y - 0.5) > 0.27)
        ]
        for faces in samples
    ]

    def distance(a, b):
        return math.hypot(a.x - b.x, a.y - b.y)

    best = []
    for anchor in (face for faces in candidates for face in faces):
        group = []
        for faces in candidates:
            match = min(faces, key=lambda face: distance(face, anchor), default=None)
            if match and distance(match, anchor) < 0.075:
                group.append(match)
        if len(group) > len(best):
            best = group
    if len(best) < max(3, math.ceil(len(samples) / 3)):
        return None
    return Face(*(median(axis) for axis in zip(*best)))


def portrait_filter(ffmpeg, input_flags, source, clip, mode):
    duration = clip["end"] - clip["start"]
    step = max(1, math.ceil(duration / 44))
    samples = face_samples(ffmpeg, input_flags, source, clip["start"], duration, step)
    if mode == "speaker":
        points = speaker_path(samples)
        x = crop_curve([x for x, _ in points], step)
        y = crop_curve([y for _, y in points], step)
        return (
            FILL
            + f",crop=540:960:x='clip(iw*({x})-ow/2,0,iw-ow)':y='clip(ih*({y})-oh*0.42,0,ih-oh)',setsar=1"
        )

    face = webcam_face(samples)
    if face is None:
        # Preserve the game HUD when there is no reliable webcam position.
        return FIT
    # Keep a fixed webcam crop to avoid jerky framing within a small overlay.
    # Compute dimensions in source pixels so the face panel stays undistorted.
    ratio = 540 / 384
    return (
        "[0:v]split=2[webcam][game];"
        "[webcam]crop="
        f"w='trunc(min(min(iw,ih*{ratio}),max(iw*{face.width * 2.2:.4f},ih*{face.height * 1.6 * ratio:.4f}))/2)*2':"
        f"h='trunc(ow/{ratio}/2)*2':"
        f"x='clip(iw*{face.x:.4f}-ow/2,0,iw-ow)':"
        f"y='clip(ih*{face.y:.4f}-oh*0.42,0,ih-oh)',scale=540:384,setsar=1[top];"
        "[game]scale=540:576:force_original_aspect_ratio=increase:force_divisible_by=2,"
        "crop=540:576,setsar=1[bottom];[top][bottom]vstack"
    )
