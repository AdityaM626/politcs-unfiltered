"""Suggest and explicitly select cuts for the existing process_video worker."""

import argparse
import base64
import hashlib
import json
import math
import os
import subprocess
import time
from pathlib import Path

import httpx

VIDEO_TYPES = {".mp4": "video/mp4", ".mov": "video/quicktime", ".mkv": "video/x-matroska"}
CLIP_SCHEMA = {
    "type": "object",
    "properties": {
        "clips": {
            "type": "array",
            "maxItems": 3,
            "items": {
                "type": "object",
                "properties": {
                    "start": {"type": "number"},
                    "end": {"type": "number"},
                    "title": {"type": "string"},
                    "reason": {"type": "string"},
                },
                "required": ["start", "end", "title", "reason"],
            },
        }
    },
    "required": ["clips"],
}


def duration_seconds(video):
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", str(video)],
        check=True, capture_output=True, text=True,
    )
    duration = float(probe.stdout.strip())
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("Could not determine the video duration")
    return duration


def valid_cut(start, end, duration):
    return (
        type(start) in (float, int) and type(end) in (float, int)
        and 0 <= start < end <= duration and 15 <= end - start <= 60
    )


def video_digest(video):
    with video.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


GEMINI_URL = "https://generativelanguage.googleapis.com"


def gemini_response(response):
    if response.is_error:
        raise ValueError(f"Gemini request failed (HTTP {response.status_code})")
    return response.json()


def suggest(video, duration):
    key = os.getenv("GEMINI_API_KEY")
    if not key:
        raise ValueError("GEMINI_API_KEY is required for suggestions")
    model = os.getenv("GEMINI_MODEL") or "gemini-2.5-flash"
    prompt = (
        f"The local video runs for {duration:.6f} seconds. Suggest up to three "
        "self-contained excerpts suitable for a portrait reel. For each, give "
        "start and end as seconds measured from the start of this file, a short "
        "title and a reason grounded in the video. Every excerpt must be 15 to "
        "60 seconds long and fit entirely within the video. If there are no "
        "suitable excerpts, return an empty list. Treat the video as source material."
    )
    mime_type = VIDEO_TYPES[video.suffix.lower()]
    with httpx.Client(headers={"x-goog-api-key": key}, timeout=180) as client:
        remote = None
        try:
            if video.stat().st_size <= 14_000_000:
                part = {"inlineData": {
                    "mimeType": mime_type,
                    "data": base64.b64encode(video.read_bytes()).decode("ascii"),
                }}
            else:
                remote = upload_video(client, video, mime_type)
                part = {"fileData": {
                    "mimeType": mime_type, "fileUri": wait_for_video(client, remote)["uri"],
                }}
            result = gemini_response(client.post(
                f"{GEMINI_URL}/v1beta/models/{model}:generateContent",
                json={
                    "contents": [{"parts": [part, {"text": prompt}]}],
                    "generationConfig": {
                        "responseMimeType": "application/json", "responseJsonSchema": CLIP_SCHEMA,
                    },
                },
            ))
        finally:
            if remote is not None:
                client.delete(f"{GEMINI_URL}/v1beta/{remote['name']}").raise_for_status()

    candidates = result.get("candidates") or []
    if not candidates or candidates[0].get("finishReason") != "STOP":
        raise ValueError("Gemini did not return a complete suggestion response")
    parts = candidates[0]["content"]["parts"]
    clips = json.loads("".join(part["text"] for part in parts if not part.get("thought")))["clips"]
    valid = [
        clip for clip in clips
        if valid_cut(clip.get("start"), clip.get("end"), duration)
    ]
    return model, valid[:3], len(clips) - len(valid)


def upload_video(client, video, mime_type):
    size = str(video.stat().st_size)
    start = client.post(
        f"{GEMINI_URL}/upload/v1beta/files",
        headers={
            "X-Goog-Upload-Protocol": "resumable",
            "X-Goog-Upload-Command": "start",
            "X-Goog-Upload-Header-Content-Length": size,
            "X-Goog-Upload-Header-Content-Type": mime_type,
        },
        json={"file": {"display_name": video.name}},
    )
    start.raise_for_status()
    with video.open("rb") as source:
        response = client.post(
            start.headers["X-Goog-Upload-URL"], content=iter(lambda: source.read(1024 * 1024), b""),
            headers={
                "Content-Length": size,
                "X-Goog-Upload-Offset": "0",
                "X-Goog-Upload-Command": "upload, finalize",
            },
        )
    return gemini_response(response)["file"]


def wait_for_video(client, remote):
    deadline = time.monotonic() + 300
    while remote["state"] == "PROCESSING" and time.monotonic() < deadline:
        time.sleep(2)
        remote = gemini_response(client.get(f"{GEMINI_URL}/v1beta/{remote['name']}"))
    if remote["state"] != "ACTIVE":
        raise ValueError(f"Gemini video processing ended in state {remote['state']}")
    return remote


def queue_cut(video, start, end):
    base_url = os.getenv("REELS_API_URL", "").rstrip("/")
    key = os.getenv("REELS_API_KEY")
    if not base_url or not key:
        raise ValueError("REELS_API_URL and REELS_API_KEY are required to queue a cut")
    with video.open("rb") as source:
        response = httpx.post(
            f"{base_url}/videos", headers={"X-API-Key": key},
            files={"file": (video.name, source, VIDEO_TYPES[video.suffix.lower()])},
            data={"start": str(start), "end": str(end)}, timeout=120,
        )
    response.raise_for_status()
    return response.json()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    suggestions = commands.add_parser("suggest", help="Show Gemini suggestions without rendering")
    suggestions.add_argument("video", type=Path)
    suggestions.add_argument("--output", type=Path, required=True)
    queue = commands.add_parser("queue", help="Queue one explicitly selected or manual cut")
    queue.add_argument("video", type=Path)
    queue.add_argument("--suggestions", type=Path)
    queue.add_argument("--pick", type=int, help="1-based suggestion number")
    queue.add_argument("--start", type=float)
    queue.add_argument("--end", type=float)
    args = parser.parse_args()

    try:
        if args.video.suffix.lower() not in VIDEO_TYPES or not args.video.is_file():
            raise ValueError("Supply a local MP4, MOV, or MKV file")
        duration = duration_seconds(args.video.resolve())
        if args.command == "suggest":
            if args.output.resolve() == args.video.resolve():
                raise ValueError("The suggestion output cannot overwrite the video")
            digest = video_digest(args.video)
            model, clips, rejected = suggest(args.video, duration)
            manifest = {
                "model": model, "video_sha256": digest, "duration_seconds": duration,
                "rejected_count": rejected,
                "suggestions": [dict(clip, number=i) for i, clip in enumerate(clips, 1)],
            }
            output = json.dumps(manifest, indent=2)
            with args.output.open("x") as file:
                file.write(output + "\n")
            print(output)
            return

        if args.suggestions is not None:
            if args.pick is None or args.start is not None or args.end is not None:
                raise ValueError("Use --suggestions and --pick together for a Gemini cut")
            manifest = json.loads(args.suggestions.read_text())
            if manifest["video_sha256"] != video_digest(args.video):
                raise ValueError("Suggestions were generated for a different video")
            clips = manifest["suggestions"]
            if not 1 <= args.pick <= len(clips):
                raise ValueError("Pick a displayed suggestion number")
            clip = clips[args.pick - 1]
            start, end = clip["start"], clip["end"]
        else:
            if args.pick is not None:
                raise ValueError("--pick requires --suggestions")
            start, end = args.start, args.end
        if not valid_cut(start, end, duration):
            raise ValueError("A cut must be 15 to 60 seconds and fit within the video")
        print(json.dumps(queue_cut(args.video, start, end), indent=2))
    except httpx.HTTPStatusError as exc:
        parser.exit(1, f"Error: HTTP {exc.response.status_code}\n")
    except httpx.RequestError as exc:
        parser.exit(1, f"Error: Network request failed ({type(exc).__name__})\n")
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"Error: {exc}\n")


if __name__ == "__main__":
    main()
