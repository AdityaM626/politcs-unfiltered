"""Send a specifically approved reel revision to Buffer as a draft."""

import base64
import hashlib
import json
import logging
import os
import re
from contextlib import closing

import requests
from fastapi import APIRouter, Depends, HTTPException

from .reels import ReelReviews

UPLOAD_URL = "https://uploads.buffer.com/uploads"
GRAPHQL_URL = "https://api.buffer.com"
MAX_UPLOAD_BYTES = 100 * 1024 * 1024
CREATE_DRAFT = """
mutation CreateReelDraft($input: CreatePostInput!) {
  createPost(input: $input) {
    __typename
    ... on PostActionSuccess { post { id } }
    ... on MutationError { message }
  }
}
"""
log = logging.getLogger("uvicorn.error")


class DraftRejected(Exception):
    """Buffer explicitly declined the mutation without creating a draft."""


def response_id(value, token):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", value) or token in value:
        raise ValueError("Invalid Buffer identifier")
    return value


def upload_video(video, size, org, headers, token):
    metadata = {
        "filename": "reel.mp4",
        "organizationId": org,
    }
    response = requests.post(
        UPLOAD_URL, data=video,
        headers={
            **headers, "Tus-Resumable": "1.0.0",
            "Content-Type": "application/offset+octet-stream",
            "Upload-Length": str(size),
            "Upload-Metadata": ",".join(
                f"{name} {base64.b64encode(value.encode()).decode()}"
                for name, value in metadata.items()
            ),
        },
        timeout=(5, 90), allow_redirects=False,
    )
    if response.status_code != 201:
        raise ValueError("Buffer upload failed")
    asset = response.json()
    if asset.get("type") != "video" or asset.get("status") != "ready":
        raise ValueError("Buffer video asset is not ready")
    return response_id(asset.get("id"), token)


def create_draft(asset_id, channel, payload, headers, token, service):
    post = {
        "channelId": channel,
        "text": f"{payload['caption']}\n\nSource: {payload['source_url']}".strip(),
        "schedulingType": "automatic",
        "mode": "addToQueue",
        "needsApproval": False,
        "saveToDraft": True,
        "assets": [{"video": {"id": asset_id}}],
    }
    if service == "facebook":
        post["metadata"] = {"facebook": {"type": "reel"}}
    if service == "instagram":
        post["metadata"] = {"instagram": {"type": "reel", "shouldShareToFeed": False}}
    response = requests.post(
        GRAPHQL_URL, headers=headers, timeout=(5, 30), allow_redirects=False,
        json={"query": CREATE_DRAFT, "variables": {"input": post}},
    )
    if response.status_code != 200:
        raise ValueError("Buffer returned an unexpected HTTP response")
    body = response.json()
    if body.get("errors"):
        raise ValueError("Buffer returned GraphQL errors")
    result = (body.get("data") or {}).get("createPost") or {}
    if result.get("__typename") == "PostActionSuccess":
        return response_id((result.get("post") or {}).get("id"), token)
    if "message" in result:
        raise DraftRejected()
    raise ValueError("Buffer did not confirm the draft")


class ReelBuffer:
    def __init__(self, conn, media):
        self.conn = conn
        self.media = media

    def claim(self, key, org, channel):
        with closing(self.conn()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            draft = ReelReviews.draft(db, *key[:2])
            row = db.execute("""
                SELECT payload FROM reel_outbox WHERE task_id=? AND clip_number=? AND revision=?
            """, key).fetchone()
            current = {field: draft[field] for field in ("clip_sha256", "caption", "source_url")}
            if draft["revision"] != key[2] or draft["status"] != "approved" or not row:
                raise HTTPException(409, "Reel revision is no longer approved")
            if json.loads(row["payload"]) != current:
                raise HTTPException(409, "Reel content changed after approval")
            previous = db.execute("""
                SELECT state, organization_id, channel_id, asset_id, draft_id
                FROM reel_buffer_submissions WHERE task_id=? AND clip_number=? AND revision=?
            """, key).fetchone()
            if previous:
                if previous["state"] == "saved":
                    return current, previous["asset_id"], previous["draft_id"]
                if previous["state"] != "retryable":
                    raise HTTPException(409, "Submission is in progress or needs reconciliation")
                if (previous["organization_id"], previous["channel_id"]) != (org, channel):
                    raise HTTPException(409, "Buffer destination changed since the last attempt")
            db.execute("""
                INSERT INTO reel_buffer_submissions
                    (task_id, clip_number, revision, state, organization_id, channel_id)
                VALUES (?, ?, ?, 'sending', ?, ?)
                ON CONFLICT(task_id, clip_number, revision) DO UPDATE SET state='sending'
            """, (*key, org, channel))
        return current, previous["asset_id"] if previous else None, None

    def save_result(self, key, state, asset_id, draft_id=None):
        with closing(self.conn()) as db, db:
            db.execute("""
                UPDATE reel_buffer_submissions SET state=?, asset_id=?, draft_id=?
                WHERE task_id=? AND clip_number=? AND revision=?
            """, (state, asset_id, draft_id, *key))

    def submit(self, task_id: str, clip_number: int, revision: int):
        if os.getenv("REEL_BUFFER_ENABLED") != "true":
            raise HTTPException(503, "Reel Buffer adapter is disabled")
        token = os.getenv("REEL_BUFFER_ACCESS_TOKEN", "")
        org = os.getenv("REEL_BUFFER_ORGANIZATION_ID", "")
        channel = os.getenv("REEL_BUFFER_CHANNEL_ID", "")
        if not all((token, org, channel)):
            raise HTTPException(503, "Configure reel Buffer credentials and destination")
        service = os.getenv("REEL_BUFFER_SERVICE", "")
        if service not in ("", "facebook", "instagram"):
            raise HTTPException(503, "Invalid reel Buffer service")
        key = (task_id, clip_number, revision)
        payload, asset_id, draft_id = self.claim(key, org, channel)
        if draft_id:
            return {"status": "saved", "draft_id": draft_id}

        headers = {"Authorization": f"Bearer {token}"}
        digest = payload["clip_sha256"] or ""
        try:
            if not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise ValueError("Invalid reel digest")
            with (self.media / f"{digest}.mp4").open("rb") as video:
                if hashlib.file_digest(video, "sha256").hexdigest() != digest:
                    raise ValueError("Approved reel bytes changed")
                size = os.fstat(video.fileno()).st_size
                if not asset_id:
                    if not 0 < size <= MAX_UPLOAD_BYTES:
                        raise ValueError("MP4 exceeds the adapter upload limit")
                    video.seek(0)
                    asset_id = upload_video(video, size, org, headers, token)
        except (OSError, ValueError, TypeError, AttributeError, requests.RequestException) as exc:
            self.save_result(key, "retryable", asset_id)
            raise HTTPException(502, "Approved MP4 could not be prepared for Buffer") from exc

        self.save_result(key, "sending", asset_id)
        try:
            draft_id = create_draft(asset_id, channel, payload, headers, token, service)
        except (DraftRejected, requests.ConnectTimeout) as exc:
            self.save_result(key, "retryable", asset_id)
            raise HTTPException(502, "Buffer did not create a draft. This revision can be retried.") from exc
        except (ValueError, TypeError, AttributeError, requests.RequestException) as exc:
            self.save_result(key, "uncertain", asset_id)
            raise HTTPException(502, "Buffer draft outcome is unknown. Reconcile before retrying.") from exc

        self.save_result(key, "saved", asset_id, draft_id)
        log.info("Reel %s/%s revision %s saved to Buffer draft %s", *key, draft_id)
        return {"status": "saved", "draft_id": draft_id}

    def router(self, authorize):
        router = APIRouter(prefix="/admin/reels", dependencies=[Depends(authorize)])
        router.post("/{task_id}/{clip_number}/revisions/{revision}/buffer-draft")(self.submit)
        return router
