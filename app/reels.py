"""Import worker clips and review immutable reel revisions."""

import hashlib
import html
import json
import os
import re
from contextlib import closing
from email.message import EmailMessage
from tempfile import NamedTemporaryFile
from typing import Literal
from urllib.parse import urlsplit

import requests
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, Response
from pydantic import BaseModel, Field

YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"}
TASK_ID = r"[a-zA-Z0-9-]{1,64}"
REVIEW_ID = re.compile(rf"reel\.({TASK_ID})\.([1-3])\.([1-9][0-9]{{0,17}})")
CLIP_FIELDS = ("video_id", "filename", "title", "caption", "start_seconds", "end_seconds", "clip_sha256")


class WorkerClip(BaseModel):
    task_id: str = Field(pattern=f"^{TASK_ID}$")
    clip_number: int = Field(default=1, ge=1, le=3)


class ReelImport(WorkerClip):
    source_url: str = Field(max_length=2048)
    source_kind: Literal["youtube", "original"] = "youtube"


class ReelEdit(BaseModel):
    caption: str | None = Field(default=None, max_length=2200)
    clip: WorkerClip | None = None


def worker_request(path, *, stream=False):
    base_url = os.getenv("REELS_API_URL", "").rstrip("/")
    api_key = os.getenv("REELS_API_KEY", "")
    if not base_url or not api_key:
        raise HTTPException(503, "Configure REELS_API_URL and REELS_API_KEY")
    try:
        response = requests.get(
            base_url + path,
            headers={"X-API-Key": api_key},
            timeout=(5, 30),
            stream=stream,
            allow_redirects=False,
        )
    except requests.RequestException as exc:
        raise HTTPException(502, "Reels API unavailable") from exc
    if response.status_code != 200:
        response.close()
        raise HTTPException(502, "Reels API returned an unexpected response")
    return response


def validate_source(url, kind="youtube"):
    try:
        source = urlsplit(url)
    except ValueError as exc:
        raise HTTPException(422, "Enter a valid HTTPS source URL") from exc
    if (
        source.scheme != "https" or not source.hostname or source.username is not None
        or source.path in ("", "/")
        or any(ord(char) <= 32 or ord(char) == 127 for char in url)
    ):
        raise HTTPException(422, "Enter a valid HTTPS source URL")
    if kind == "youtube" and source.netloc.lower() not in YOUTUBE_HOSTS:
        raise HTTPException(422, "Enter a YouTube source URL")


def source_label(url):
    return "YouTube source" if urlsplit(url).netloc.lower() in YOUTUBE_HOSTS else "Reporting source"


class ReelReviews:
    def __init__(self, conn, root, now, signature, public_url):
        self.conn = conn
        self.media = root / "reel-review"
        self.now = now
        self.signature = signature
        self.public_url = public_url
        with closing(conn()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""
                CREATE TABLE IF NOT EXISTS reel_drafts (
                    task_id TEXT NOT NULL,
                    clip_number INTEGER NOT NULL,
                    source_url TEXT NOT NULL,
                    video_id TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    title TEXT NOT NULL,
                    caption TEXT NOT NULL,
                    start_seconds REAL NOT NULL,
                    end_seconds REAL NOT NULL,
                    status TEXT NOT NULL,
                    created TEXT NOT NULL,
                    revision INTEGER NOT NULL DEFAULT 1,
                    clip_sha256 TEXT,
                    PRIMARY KEY (task_id, clip_number)
                )
            """)
            columns = {row["name"] for row in db.execute("PRAGMA table_info(reel_drafts)")}
            if "revision" not in columns:
                db.execute("ALTER TABLE reel_drafts ADD COLUMN revision INTEGER NOT NULL DEFAULT 1")
            if "clip_sha256" not in columns:
                db.execute("ALTER TABLE reel_drafts ADD COLUMN clip_sha256 TEXT")
            db.execute("""
                CREATE TABLE IF NOT EXISTS reel_outbox (
                    task_id TEXT NOT NULL,
                    clip_number INTEGER NOT NULL,
                    revision INTEGER NOT NULL,
                    payload TEXT NOT NULL,
                    queued_at TEXT NOT NULL,
                    PRIMARY KEY (task_id, clip_number, revision)
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS reel_buffer_submissions (
                    task_id TEXT NOT NULL,
                    clip_number INTEGER NOT NULL,
                    revision INTEGER NOT NULL,
                    state TEXT NOT NULL,
                    organization_id TEXT NOT NULL,
                    channel_id TEXT NOT NULL,
                    asset_id TEXT,
                    draft_id TEXT,
                    PRIMARY KEY (task_id, clip_number, revision)
                )
            """)

    @staticmethod
    def draft(db, task_id, clip_number):
        row = db.execute(
            "SELECT * FROM reel_drafts WHERE task_id=? AND clip_number=?",
            (task_id, clip_number),
        ).fetchone()
        if row is None:
            raise HTTPException(404, "Reel draft not found")
        return dict(row)

    def get(self, task_id: str, clip_number: int):
        with closing(self.conn()) as db:
            return self.draft(db, task_id, clip_number)

    def snapshot(self, video_id, filename):
        self.media.mkdir(exist_ok=True)
        digest = hashlib.sha256()
        with NamedTemporaryFile(dir=self.media, suffix=".tmp", delete=False) as temp:
            try:
                with worker_request(f"/reels/{video_id}/{filename}", stream=True) as response:
                    if response.headers.get("Content-Type", "").split(";")[0] != "video/mp4":
                        raise HTTPException(502, "Worker preview is not an MP4")
                    for chunk in response.iter_content(chunk_size=256 * 1024):
                        digest.update(chunk)
                        temp.write(chunk)
                if temp.tell() == 0:
                    raise HTTPException(502, "Worker returned an empty preview")
                temp.close()
                path = self.media / f"{digest.hexdigest()}.mp4"
                os.replace(temp.name, path)
            except requests.RequestException as exc:
                raise HTTPException(502, "Could not read the worker preview") from exc
            finally:
                if os.path.exists(temp.name):
                    os.unlink(temp.name)
        return digest.hexdigest()

    def worker_clip(self, payload):
        with worker_request(f"/jobs/{payload.task_id}") as response:
            try:
                job = response.json()
            except ValueError as exc:
                raise HTTPException(502, "Invalid worker job response") from exc
        if job.get("status") != "SUCCESS":
            raise HTTPException(409, f"Worker job status is {job.get('status', 'unknown')}")
        manifest = job.get("result") or {}
        clips = manifest.get("clips") or []
        if payload.clip_number > len(clips):
            raise HTTPException(422, "The worker did not render that clip")
        clip = clips[payload.clip_number - 1]
        video_id = manifest.get("video_id", "")
        filename = clip.get("file", "")
        if not re.fullmatch(r"[a-zA-Z0-9]{1,64}", video_id) or not re.fullmatch(
            r"clip_[1-3]\.mp4", filename
        ):
            raise HTTPException(502, "Invalid worker clip path")
        return dict(zip(CLIP_FIELDS, (
            video_id, filename, clip["title"], clip["caption"], clip["start"], clip["end"],
            self.snapshot(video_id, filename),
        )))

    def import_clip(self, payload: ReelImport):
        validate_source(payload.source_url, payload.source_kind)
        clip = self.worker_clip(payload)
        with closing(self.conn()) as db, db:
            db.execute("""
                INSERT INTO reel_drafts (
                    task_id, clip_number, source_url, video_id, filename, title, caption,
                    start_seconds, end_seconds, clip_sha256, status, created
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending_review', ?)
                ON CONFLICT(task_id, clip_number) DO NOTHING
            """, (payload.task_id, payload.clip_number, payload.source_url,
                  *[clip[key] for key in CLIP_FIELDS], self.now()))
            saved = self.draft(db, payload.task_id, payload.clip_number)
            if saved["source_url"] != payload.source_url:
                raise HTTPException(409, "This clip already has a different attribution URL")
            return saved

    def edit(self, task_id: str, clip_number: int, payload: ReelEdit):
        changes = self.worker_clip(payload.clip) if payload.clip else {}
        if payload.caption is None:
            changes.pop("caption", None)
        else:
            changes["caption"] = payload.caption
        with closing(self.conn()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            draft = self.draft(db, task_id, clip_number)
            updated = draft | changes
            if any(updated[key] != draft[key] for key in CLIP_FIELDS):
                managed = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pipeline_jobs'"
                ).fetchone()
                if managed and db.execute("""
                    SELECT 1 FROM pipeline_jobs j JOIN pipeline_reviews r
                      ON r.ref=j.ref AND r.version=j.version
                    WHERE r.kind='reel' AND r.source_id=? AND r.clip_number=? AND
                       ((j.stage='submit' AND (j.phase='mutating' OR j.state='running'))
                        OR j.stage IN ('verify','reconcile'))
                """,(task_id,clip_number)).fetchone():
                    raise HTTPException(409,"Current reel delivery must be resolved before editing")
                sending = db.execute("""
                    SELECT 1 FROM reel_buffer_submissions
                    WHERE task_id=? AND clip_number=? AND revision=? AND state='sending'
                """, (task_id, clip_number, draft["revision"])).fetchone()
                if sending:
                    raise HTTPException(409, "Reel Buffer submission is in progress")
                db.execute("""
                    UPDATE reel_drafts SET video_id=?, filename=?, title=?, caption=?,
                    start_seconds=?, end_seconds=?, clip_sha256=?, status='pending_review',
                    revision=revision+1 WHERE task_id=? AND clip_number=?
                """, (*[updated[key] for key in CLIP_FIELDS], task_id, clip_number))
                db.execute("DELETE FROM reel_outbox WHERE task_id=? AND clip_number=?",
                           (task_id, clip_number))
            return self.draft(db, task_id, clip_number)

    @staticmethod
    def current(db, review_id):
        match = REVIEW_ID.fullmatch(review_id)
        if not match:
            raise HTTPException(404, "Reel review not found")
        task, number, revision = match.groups()
        draft = ReelReviews.draft(db, task, int(number))
        if draft["revision"] != int(revision):
            raise HTTPException(409, "This reel changed. Open the new review link.")
        return draft

    def clip_response(self, draft):
        digest = draft["clip_sha256"]
        path = self.media / f"{digest}.mp4"
        if not digest or not path.is_file():
            raise HTTPException(404, "Reel preview missing")
        return FileResponse(path, media_type="video/mp4", headers={"Cache-Control": "no-store"})

    def link(self, review_id, action):
        path = f"/reel-preview/{review_id}" if action == "preview" else f"/review/{review_id}/{action}"
        return f"{path}?sig={self.signature(review_id, action)}"

    def email(self, task_id, clip_number):
        draft = self.get(task_id, clip_number)
        if draft["status"] != "pending_review":
            raise HTTPException(409, "Only pending reels can be reviewed")
        if not draft["clip_sha256"]:
            # Populate a snapshot for drafts imported before review support.
            digest = self.snapshot(draft["video_id"], draft["filename"])
            with closing(self.conn()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                fresh = self.draft(db, task_id, clip_number)
                if fresh["revision"] != draft["revision"] or fresh["status"] != "pending_review":
                    raise HTTPException(409, "This reel changed. Request a new review email.")
                if not fresh["clip_sha256"]:
                    db.execute("""
                        UPDATE reel_drafts SET clip_sha256=? WHERE task_id=? AND clip_number=?
                    """, (digest, task_id, clip_number))
                draft = self.draft(db, task_id, clip_number)
        self.clip_response(draft)
        review_id = f"reel.{task_id}.{clip_number}.{draft['revision']}"
        base = self.public_url()
        message = EmailMessage()
        message["Subject"] = "[REVIEW] PoliticsUnfiltered reel"
        message.set_content(
            f"{draft['title']}\n\nCaption\n{draft['caption']}\n\n"
            f"MP4 preview\n{base}{self.link(review_id, 'preview')}\n\n"
            f"{source_label(draft['source_url'])}\n{draft['source_url']}\n\n"
            f"Approve\n{base}{self.link(review_id, 'approve')}\n\n"
            f"Reject\n{base}{self.link(review_id, 'reject')}\n"
        )
        return Response(
            message.as_bytes(), media_type="message/rfc822",
            headers={"Content-Disposition": f'attachment; filename="{review_id}.eml"',
                     "Cache-Control": "no-store"},
        )

    def preview(self, review_id):
        with closing(self.conn()) as db:
            return self.clip_response(self.current(db, review_id))

    def confirm(self, review_id, action):
        with closing(self.conn()) as db:
            draft = self.current(db, review_id)
        if draft["status"] != "pending_review":
            return "<h2>Already processed</h2>"
        preview = html.escape(self.link(review_id, "preview"))
        source = html.escape(draft["source_url"])
        submit = html.escape(self.link(review_id, action))
        return HTMLResponse(
            f'<h2>{html.escape(draft["title"])}</h2>'
            f'<p style="white-space:pre-wrap">{html.escape(draft["caption"])}</p>'
            f'<video controls preload="metadata" width="320" src="{preview}"></video>'
            f'<p><a href="{preview}">Open MP4 preview</a></p>'
            f'<p><a href="{source}" rel="noreferrer">{source}</a></p>'
            f'<form method="POST" action="{submit}">'
            f'<button>Confirm {action}</button></form>',
            headers={"Referrer-Policy": "no-referrer", "Cache-Control": "no-store"},
        )

    def commit(self, review_id, action):
        with closing(self.conn()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            draft = self.current(db, review_id)
            if draft["status"] != "pending_review":
                return "<h2>Already processed</h2>"
            key = (draft["task_id"], draft["clip_number"])
            if action == "reject":
                db.execute("UPDATE reel_drafts SET status='rejected' WHERE task_id=? AND clip_number=?", key)
                return "<h2>Reel rejected</h2>"
            self.clip_response(draft)
            db.execute("""
                INSERT INTO reel_outbox (task_id, clip_number, revision, payload, queued_at)
                VALUES (?, ?, ?, ?, ?)
            """, (*key, draft["revision"], json.dumps({
                "clip_sha256": draft["clip_sha256"], "caption": draft["caption"],
                "source_url": draft["source_url"],
            }), self.now()))
            db.execute("UPDATE reel_drafts SET status='approved' WHERE task_id=? AND clip_number=?", key)
        return "<h2>Reel approved and queued for publishing</h2>"

    def admin_router(self, authorize, require_signing, enroll_reel=None, managed_email=None):
        router = APIRouter(prefix="/admin/reels", dependencies=[Depends(authorize)])
        @router.post("")
        def import_reel(payload: ReelImport):
            saved=self.import_clip(payload)
            if enroll_reel:
                enroll_reel(payload.task_id,payload.clip_number)
                return self.get(payload.task_id,payload.clip_number)
            return saved

        router.get("/{task_id}/{clip_number}")(self.get)

        @router.patch("/{task_id}/{clip_number}")
        def edit_reel(task_id: str,clip_number: int,payload: ReelEdit):
            saved=self.edit(task_id,clip_number,payload)
            if enroll_reel:
                enroll_reel(task_id,clip_number)
            return saved

        @router.get("/{task_id}/{clip_number}/preview")
        def preview(task_id: str, clip_number: int):
            return self.clip_response(self.get(task_id, clip_number))

        @router.post("/{task_id}/{clip_number}/review-email", dependencies=[Depends(require_signing)])
        def email(task_id: str, clip_number: int):
            if managed_email:
                return managed_email(task_id,clip_number)
            return self.email(task_id, clip_number)

        return router
