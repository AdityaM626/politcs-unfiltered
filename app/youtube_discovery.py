"""Discover YouTube upload links without requesting video media."""

import argparse
import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree

SOURCES = {
    "@Babakikharikhoti": "UCxPLPjgt-RHxUliIrGrSesQ",
    "@ganeshtorsekar2131": "UCYJKG1bQuJx6MPaaXCfEFdg",
}
YOUTUBE = "https://www.youtube.com"
XML = {"atom": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015"}
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")


def read_metadata(path, content_types):
    request = Request(YOUTUBE + path, headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "en"})
    with urlopen(request, timeout=20) as response:
        if urlsplit(response.geturl()).hostname != "www.youtube.com":
            raise ValueError("Unexpected YouTube response host")
        if response.headers.get_content_type() not in content_types:
            raise ValueError("Unexpected YouTube metadata type")
        data = response.read(8_000_001)
        if len(data) > 8_000_000:
            raise ValueError("YouTube metadata exceeds the configured limit")
        return data


def atom_uploads(channel_id):
    data = read_metadata(
        f"/feeds/videos.xml?channel_id={channel_id}", {"application/atom+xml", "application/xml", "text/xml"}
    )
    feed = ElementTree.fromstring(data)
    if feed.tag != f"{{{XML['atom']}}}feed" or feed.findtext("yt:channelId", namespaces=XML) not in (channel_id, channel_id[2:]):
        raise ValueError("Unexpected YouTube feed or channel ID")
    return [
        (entry.findtext("yt:videoId", namespaces=XML), entry.findtext("atom:title", namespaces=XML),
         entry.findtext("atom:published", namespaces=XML))
        for entry in feed.findall("atom:entry", XML)
        if entry.findtext("yt:channelId", namespaces=XML) == channel_id
    ]


def objects(node):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from objects(value)
    elif isinstance(node, list):
        for value in node:
            yield from objects(value)


def page_uploads(handle, channel_id):
    page = read_metadata(f"/{handle}/videos", {"text/html"}).decode("utf-8")
    start = re.search(r"var ytInitialData\s*=\s*", page)
    if not start:
        raise ValueError("YouTube video listing was unavailable")
    data = json.JSONDecoder().raw_decode(page[start.end():])[0]
    metadata = data.get("metadata", {}).get("channelMetadataRenderer", {})
    if metadata.get("externalId") != channel_id:
        raise ValueError("YouTube handle no longer matches the registered channel ID")
    tabs = data["contents"]["twoColumnBrowseResultsRenderer"]["tabs"]
    uploads = next(tab["tabRenderer"]["content"] for tab in tabs if tab.get("tabRenderer", {}).get("selected"))
    for node in objects(uploads):
        video = node.get("lockupViewModel", {})
        if video.get("contentType") == "LOCKUP_CONTENT_TYPE_VIDEO":
            title = video.get("metadata", {}).get("lockupMetadataViewModel", {}).get("title", {}).get("content")
            yield video.get("contentId"), title, None
        legacy = node.get("videoRenderer", {})
        if legacy.get("videoId"):
            title = "".join(run["text"] for run in legacy.get("title", {}).get("runs", []))
            yield legacy["videoId"], title, None


def scan(db_path):
    db_path.parent.mkdir(parents=True, exist_ok=True)
    new, sources, errors = [], [], []
    with closing(sqlite3.connect(db_path)) as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS youtube_discoveries (
                video_id TEXT PRIMARY KEY, channel_id TEXT NOT NULL, title TEXT NOT NULL,
                published TEXT, first_seen TEXT NOT NULL
            )
        """)
        for handle, channel_id in SOURCES.items():
            try:
                try:
                    entries = atom_uploads(channel_id)
                    method = "atom"
                except (URLError, ValueError, ElementTree.ParseError):
                    entries = list(page_uploads(handle, channel_id))
                    method = "videos_tab"
            except (URLError, ValueError, KeyError, StopIteration) as exc:
                errors.append({"handle": handle, "error": type(exc).__name__})
                continue
            count = 0
            with db:
                first_seen = datetime.now(timezone.utc).isoformat()
                for video_id, title, published in entries:
                    if not VIDEO_ID.fullmatch(video_id or "") or not title:
                        continue
                    inserted = db.execute("""
                        INSERT INTO youtube_discoveries VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(video_id) DO NOTHING
                    """, (video_id, channel_id, title, published, first_seen))
                    if published and not inserted.rowcount:
                        db.execute("""
                            UPDATE youtube_discoveries SET published=?
                            WHERE video_id=? AND published IS NULL
                        """, (published, video_id))
                    if inserted.rowcount:
                        new.append({
                            "handle": handle, "channel_id": channel_id, "video_id": video_id,
                            "title": title, "url": f"{YOUTUBE}/watch?v={video_id}",
                            "published": published, "clearance": "unverified",
                        })
                        count += 1
            sources.append({"handle": handle, "channel_id": channel_id, "method": method, "new": count})
    return {"sources": sources, "new_videos": new, "errors": errors}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path("output/youtube-discovery.db"))
    args = parser.parse_args()
    result = scan(args.db)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    raise SystemExit(1 if result["errors"] else 0)
