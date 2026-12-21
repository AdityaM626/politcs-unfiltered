"""Durable review and delivery state for existing newsroom drafts."""

import datetime as dt
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import time
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

from PIL import Image

CHANNELS = ("facebook", "instagram")
MAX_ATTEMPTS = 5
LEASE_SECONDS = 600
PNG_LIMIT = 10 * 1024 * 1024
MP4_LIMIT = 100 * 1024 * 1024
IST = dt.timezone(dt.timedelta(hours=5,minutes=30))
DAILY_LIMIT = 3


class StopWork(Exception):
    """An input or provider configuration needs attention."""

    def __init__(self, code):
        self.code = code


class RetryWork(StopWork):
    """A known safe, transient failure."""


class Uncertain(StopWork):
    """A request may have been accepted by its provider."""


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def digest(path):
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


class Pipeline:
    def __init__(self, conn, root, now, provider, prepare_story, clock=time.time, automatic=False):
        self.conn, self.root, self.now = conn, root, now
        self.provider, self.prepare_story, self.clock = provider, prepare_story, clock
        self.directory = root / "review-snapshots"
        self.automatic=automatic
        with self.transaction() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS pipeline_reviews (
                    ref TEXT NOT NULL, version INTEGER NOT NULL, kind TEXT NOT NULL,
                    source_id TEXT NOT NULL, clip_number INTEGER NOT NULL,
                    snapshot TEXT NOT NULL, fingerprint TEXT NOT NULL, state TEXT NOT NULL,
                    created TEXT NOT NULL, PRIMARY KEY(ref,version)
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS pipeline_jobs (
                    ref TEXT NOT NULL, version INTEGER NOT NULL, stage TEXT NOT NULL,
                    channel TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'ready',
                    attempts INTEGER NOT NULL DEFAULT 0, due REAL NOT NULL DEFAULT 0,
                    lease REAL NOT NULL DEFAULT 0, owner TEXT, phase TEXT, code TEXT,
                    data TEXT NOT NULL DEFAULT '{}', PRIMARY KEY(ref,version,stage,channel)
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS pipeline_alerts (
                    code TEXT PRIMARY KEY, ref TEXT NOT NULL, opened TEXT NOT NULL
                )
            """)
            if automatic:
                db.execute("""
                    CREATE TABLE IF NOT EXISTS auto_items (
                        ref TEXT PRIMARY KEY, kind TEXT NOT NULL, source_id TEXT NOT NULL,
                        release_id TEXT, evidence TEXT, clearance TEXT, reason TEXT, admitted REAL NOT NULL
                    )
                """)
                db.execute("CREATE UNIQUE INDEX IF NOT EXISTS auto_release_idx ON auto_items(release_id) WHERE kind='image'")
                db.execute("""
                    CREATE TABLE IF NOT EXISTS auto_budget (
                        day TEXT NOT NULL, ref TEXT NOT NULL, version INTEGER NOT NULL, channel TEXT NOT NULL,
                        PRIMARY KEY(day,ref,version,channel)
                    )
                """)
                db.execute("""
                    CREATE TABLE IF NOT EXISTS auto_control (
                        id INTEGER PRIMARY KEY CHECK(id=1), launched REAL NOT NULL, enabled INTEGER NOT NULL,
                        next_scan REAL NOT NULL
                    )
                """)
                db.execute("INSERT OR IGNORE INTO auto_control VALUES (1,?,0,0)",(self.clock(),))
                db.execute("""
                    CREATE TABLE IF NOT EXISTS auto_reel_control (
                        id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL
                    )
                """)
                db.execute("INSERT OR IGNORE INTO auto_reel_control VALUES (1,0)")


    @contextmanager
    def transaction(self):
        with closing(self.conn()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    @staticmethod
    def key(job):
        return tuple(job[name] for name in ("ref", "version", "stage", "channel"))

    @staticmethod
    def add_job(db, ref, version, stage, channel="", data=None):
        return db.execute("""
            INSERT OR IGNORE INTO pipeline_jobs(ref,version,stage,channel,data)
            VALUES (?,?,?,?,?)
        """, (ref, version, stage, channel, encode(data or {}))).rowcount

    def discover(self, url, title):
        source_id = hashlib.sha256(url.encode()).hexdigest()[:32]
        with self.transaction() as db:
            if db.execute("SELECT 1 FROM posts WHERE url=?", (url,)).fetchone():
                return None
            return source_id if self.add_job(db,source_id,0,"render",data={"url":url,"title":title}) else None

    def quarantine(self,ref,code):
        with self.transaction() as db:
            db.execute("UPDATE auto_items SET reason=? WHERE ref=?",(code,ref))

    def admit_source(self,url,title):
        from .autopilot import release_id
        rid=release_id(url)
        if not rid:
            return None
        ref=f"pib-{rid}"
        with self.transaction() as db:
            if db.execute("SELECT 1 FROM auto_items WHERE ref=?",(ref,)).fetchone():
                return None
            if any(release_id(row[0])==rid for row in db.execute(
                "SELECT url FROM posts WHERE url LIKE ?",(f"%{rid}%",)
            )):
                return None
            db.execute("INSERT INTO auto_items (ref,kind,source_id,release_id,admitted) VALUES (?,'image',?,?,?)",
                       (ref,ref,rid,self.clock()))
            self.add_job(db,ref,0,"render",data={"url":url,"title":title})
            return ref

    def admit_reel(self,task_id,clip_number,source):
        from .autopilot import release_id
        ref=self.ref_for("reel",task_id,clip_number)
        with self.transaction() as db:
            reel=self.draft(db,"reel",task_id,clip_number)
            if not reel:
                return None
            try:
                created=dt.datetime.fromisoformat(reel["created"]).timestamp()
            except (TypeError,ValueError):
                return None
            if created<db.execute("SELECT launched FROM auto_control WHERE id=1").fetchone()[0]:
                return None
            if db.execute("SELECT 1 FROM pipeline_reviews WHERE ref=?",(ref,)).fetchone() and not db.execute(
               "SELECT 1 FROM auto_items WHERE ref=?",(ref,)
            ).fetchone():
                return None
            # Instagram/Facebook use the finished MP4. Clearance is bound to that exact hash.
            clearance=self.footage_clearance(reel["clip_sha256"])
            reporting=(clearance.get("reporting_url") or source) if clearance else source
            rid=release_id(reporting)
            reason=None if rid and clearance else ("footage_rights_unverified" if not clearance else "pib_source_unverified")
            if clearance and not self.allowed_reel_creator(reel["source_url"]):
                reason="youtube_channel_unverified"
            db.execute("""
                INSERT INTO auto_items(ref,kind,source_id,release_id,clearance,reason,admitted)
                VALUES (?,'reel',?,?,?,?,?)
                ON CONFLICT(ref) DO UPDATE SET clearance=excluded.clearance,reason=excluded.reason
            """,(ref,task_id,rid,encode(clearance),reason,self.clock()))
            if reason:
                db.execute("UPDATE reel_drafts SET status='held' WHERE task_id=? AND clip_number=?", (task_id,clip_number))
                return None
            self.add_job(db,ref,0,"source",data={"url":reporting,"clip_number":clip_number})
            return ref

    def set_evidence(self,ref,evidence):
        with self.transaction() as db:
            db.execute("UPDATE auto_items SET evidence=?,reason=NULL WHERE ref=?",(encode(evidence),ref))

    def auto_enabled(self):
        with closing(self.conn()) as db:
            return bool(db.execute("SELECT enabled FROM auto_control WHERE id=1").fetchone()[0])

    def set_auto_enabled(self,enabled):
        if enabled and not self.provider.buffer_enabled():
            raise StopWork("buffer_delivery_switch_off")
        with self.transaction() as db:
            db.execute("UPDATE auto_control SET enabled=? WHERE id=1",(int(enabled),))

    def claim_scan(self):
        now=self.clock()
        with self.transaction() as db:
            return bool(db.execute(
                "UPDATE auto_control SET next_scan=? WHERE id=1 AND next_scan<=?",(now+900,now)
            ).rowcount)

    def reserve(self,db,job,*,reserve_slot=True,only_ref=None):
        if only_ref!=job["ref"] and not db.execute("SELECT enabled FROM auto_control WHERE id=1").fetchone()[0]:
            raise RetryWork("automatic_publishing_paused")
        local=dt.datetime.fromtimestamp(self.clock(),IST)
        day=local.date().isoformat()
        begin=local.replace(hour=9,minute=0,second=0,microsecond=0)
        end=local.replace(hour=21,minute=0,second=0,microsecond=0)
        if not begin<=local<end:
            return (begin if local<begin else begin+dt.timedelta(days=1)).timestamp()
        key=(day,job["ref"],job["version"],job["channel"])
        already_counted=db.execute(
            "SELECT 1 FROM auto_budget WHERE day=? AND ref=? LIMIT 1",(day,job["ref"])
        ).fetchone()
        if not already_counted:
            occupied=db.execute("SELECT count(DISTINCT ref) FROM auto_budget WHERE day=?",(day,)).fetchone()[0]
            if occupied>=DAILY_LIMIT:
                return (begin+dt.timedelta(days=1)).timestamp()
        if reserve_slot:
            db.execute("INSERT OR IGNORE INTO auto_budget VALUES (?,?,?,?)",key)
        return None

    def footage_clearance(self,sha):
        if not re.fullmatch(r"[a-f0-9]{64}",sha or ""):
            return None
        base=self.root/"footage-rights"
        path=base/f"{sha}.json"
        try:
            if not path.is_file() or path.is_symlink() or path.stat().st_size>65536:
                return None
            record=json.loads(path.read_text())
            name=record["documentation"]
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}\.(?:txt|pdf)",name):
                return None
            proof=base/name
            if (not proof.is_file() or proof.is_symlink() or not 0<proof.stat().st_size<=5*1024*1024
                    or digest(proof)!=record.get("documentation_sha256")):
                return None
            if record.get("expires_on") and dt.date.fromisoformat(record["expires_on"])<dt.datetime.fromtimestamp(self.clock(),IST).date():
                return None
            return record
        except (OSError,ValueError,KeyError,TypeError):
            return None

    def allowed_reel_creator(self,url):
        from .youtube_discovery import SOURCES, VIDEO_ID
        from urllib.parse import parse_qs, urlsplit

        parts=urlsplit(url or "")
        if (parts.scheme!="https" or parts.netloc not in ("www.youtube.com","youtube.com")
                or parts.path!="/watch"):
            return None
        ids=parse_qs(parts.query).get("v",[])
        if len(ids)!=1 or not VIDEO_ID.fullmatch(ids[0]):
            return None
        path=self.root/"youtube-discovery.db"
        try:
            with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True)) as db:
                entry=db.execute("SELECT channel_id FROM youtube_discoveries WHERE video_id=?",(ids[0],)).fetchone()
        except sqlite3.Error:
            return None
        return next((handle for handle,channel in SOURCES.items() if entry and entry[0]==channel),None)

    def auto_gate(self,db,review):
        from .autopilot import validate_copy
        row=db.execute("SELECT evidence,clearance FROM auto_items WHERE ref=?",(review["ref"],)).fetchone()
        if not row or not row["evidence"]:
            raise StopWork("pib_source_unverified")
        clearance=json.loads(row["clearance"]) if row["clearance"] else None
        if review["kind"]=="reel" and (not clearance or clearance!=self.footage_clearance(clearance.get("sha256"))):
            raise StopWork("footage_rights_unverified")
        if review["kind"]=="reel":
            handle=self.allowed_reel_creator(json.loads(review["snapshot"])["url"])
            if not handle:
                raise StopWork("youtube_channel_unverified")
            credit=clearance.get("credit")
            if not isinstance(credit,str) or handle.lower() not in credit.lower().split():
                raise StopWork("youtube_creator_credit_missing")
        evidence=json.loads(row["evidence"])
        today=dt.datetime.fromtimestamp(self.clock(),IST).date()
        if not today-dt.timedelta(days=1)<=dt.date.fromisoformat(evidence["release_date"])<=today:
            raise StopWork("pib_release_outside_freshness_window")
        validate_copy(review,evidence,clearance)

    def draft(self, db, kind, source_id, clip_number):
        if kind == "image":
            return db.execute("SELECT * FROM posts WHERE id=?", (source_id,)).fetchone()
        return db.execute("SELECT * FROM reel_drafts WHERE task_id=? AND clip_number=?",
                          (source_id, clip_number)).fetchone()

    def enable_after_preflight(self):
        from .autopilot import candidates
        if not self.automatic or not self.provider.buffer_enabled():
            raise StopWork("buffer_delivery_switch_off")
        if self.auto_enabled():
            return
        candidates(self.clock())
        preflight=[]
        for kind in ("image","reel"):
            with closing(self.conn()) as db:
                review=db.execute("""
                    SELECT r.* FROM pipeline_reviews r JOIN auto_items a ON a.ref=r.ref
                    JOIN pipeline_jobs j ON j.ref=r.ref AND j.version=r.version AND j.stage='validate'
                    WHERE r.kind=? AND r.state='eligible' AND j.state='done' AND NOT EXISTS(
                        SELECT 1 FROM pipeline_jobs s WHERE s.ref=r.ref AND s.version=r.version
                          AND s.stage='submit' AND s.state<>'ready'
                    ) ORDER BY r.rowid DESC LIMIT 1
                """,(kind,)).fetchone()
                if not review:
                    raise StopWork(f"no_validated_new_{kind}_for_preflight")
                self.current(db,review)
                self.auto_gate(db,review)
            self.validate(review)
            preflight.append(review)
        uploaded=[
            (review,{channel:self.provider.upload(review,channel,self.snapshot_paths(review)) for channel in CHANNELS})
            for review in preflight
        ]
        with self.transaction() as db:
            for review,assets in uploaded:
                newest=self.latest(db,review["ref"])
                if not newest or newest["version"]!=review["version"] or newest["state"]!="eligible":
                    raise StopWork("stale_review")
                self.current(db,newest)
                self.auto_gate(db,newest)
                for channel,data in assets.items():
                    updated=db.execute("""
                        UPDATE pipeline_jobs SET data=?,phase='uploaded'
                        WHERE ref=? AND version=? AND stage='submit' AND channel=? AND state='ready'
                    """,(encode(data),review["ref"],review["version"],channel)).rowcount
                    if updated!=1:
                        raise StopWork("submission_preflight_changed")
            db.execute("UPDATE auto_control SET enabled=1 WHERE id=1")

    def describe(self, db, kind, source_id, clip_number):
        draft = self.draft(db, kind, source_id, clip_number)
        if not draft:
            raise StopWork("draft_missing")
        if kind == "image":
            names = json.loads(draft["images"])
            if names != [f"{source_id}-{index}.png" for index in range(1, len(names)+1)] or not 1 <= len(names) <= 4:
                raise StopWork("image_manifest_invalid")
            paths = [self.root / name for name in names]
            data = {name: draft[name] for name in ("headline","caption","hashtags","url","format","summary","points")}
        else:
            sha = draft["clip_sha256"] or ""
            if not re.fullmatch(r"[a-f0-9]{64}", sha):
                raise StopWork("reel_snapshot_missing")
            paths = [self.root / "reel-review" / f"{sha}.mp4"]
            data = {"headline":draft["title"], "caption":draft["caption"], "url":draft["source_url"],
                    "start":draft["start_seconds"], "end":draft["end_seconds"]}
        files = []
        for path in paths:
            try:
                size = path.stat().st_size
                if not path.is_file() or not 0 < size <= (PNG_LIMIT if kind=="image" else MP4_LIMIT):
                    raise StopWork("media_size_invalid")
                sha = digest(path)
            except OSError as exc:
                raise StopWork("media_missing") from exc
            if kind == "reel" and sha != draft["clip_sha256"]:
                raise StopWork("reel_snapshot_changed")
            files.append({"name":path.name, "sha256":sha, "size":size})
        data["files"] = files
        return draft, data, paths

    def copy_snapshot(self, files, paths):
        self.directory.mkdir(exist_ok=True)
        for meta, source in zip(files,paths):
            target = self.directory / (meta["sha256"] + source.suffix)
            if target.is_file() and digest(target) == meta["sha256"]:
                continue
            with NamedTemporaryFile(dir=self.directory,delete=False) as temp:
                try:
                    with source.open("rb") as reader:
                        shutil.copyfileobj(reader,temp)
                    temp.close()
                    if digest(Path(temp.name)) != meta["sha256"]:
                        raise RetryWork("media_changed_during_snapshot")
                    os.replace(temp.name,target)
                finally:
                    Path(temp.name).unlink(missing_ok=True)

    @staticmethod
    def ref_for(kind, source_id, clip_number):
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,96}",source_id):
            raise StopWork("draft_id_invalid")
        return source_id if kind == "image" else f"reel-{source_id}-{clip_number}"

    def enroll(self, kind, source_id, clip_number=1, *, revoke=False):
        ref = self.ref_for(kind,source_id,clip_number)
        with self.transaction() as db:
            if self.automatic and not db.execute("SELECT 1 FROM auto_items WHERE ref=?",(ref,)).fetchone():
                raise StopWork("legacy_draft_untouched")
            draft,data,paths = self.describe(db,kind,source_id,clip_number)
            previous = self.latest(db,ref)
            fingerprint = hashlib.sha256(encode(data).encode()).hexdigest()
            if previous and previous["fingerprint"]==fingerprint and not revoke:
                return previous["version"]
            if (kind=="image" and (draft["fb_id"] or draft["ig_id"] or draft["status"]=="publishing")
                  or draft["status"] in ("submitted_to_buffer","published","publishing")):
                raise StopWork("existing_delivery_needs_review")
            if previous:
                # Never overwrite the identity of a submission that may already exist remotely.
                busy=db.execute("""
                    SELECT 1 FROM pipeline_jobs WHERE ref=? AND version=? AND
                    ((stage='submit' AND (phase='mutating' OR state='running')) OR stage IN ('verify','reconcile'))
                """,(ref,previous["version"])).fetchone()
                if busy:
                    raise StopWork("existing_delivery_needs_review")
                db.execute("UPDATE pipeline_reviews SET state='superseded' WHERE ref=? AND version=?",
                           (ref,previous["version"]))
                db.execute("""UPDATE pipeline_jobs SET state='canceled',owner=NULL
                    WHERE ref=? AND version=? AND state NOT IN ('done','blocked','canceled')""",
                           (ref,previous["version"]))
            self.copy_snapshot(data["files"],paths)
            version = previous["version"]+1 if previous else 1
            db.execute("INSERT INTO pipeline_reviews VALUES (?,?,?,?,?,?,?,?,?)",
                       (ref,version,kind,source_id,clip_number,encode(data),fingerprint,"validating",self.now()))
            self.set_source_status(db,kind,source_id,clip_number,
                                   "validating" if self.automatic else "pending_review",None)
            if kind=="reel":
                db.execute("DELETE FROM reel_outbox WHERE task_id=? AND clip_number=?",(source_id,clip_number))
            self.add_job(db,ref,version,"validate")
            return version

    @staticmethod
    def latest(db, ref):
        return db.execute("SELECT * FROM pipeline_reviews WHERE ref=? ORDER BY version DESC LIMIT 1",(ref,)).fetchone()

    def review(self, ref, version=None):
        with closing(self.conn()) as db:
            row=self.latest(db,ref)
            if not row or (version is not None and row["version"]!=version):
                raise StopWork("stale_review")
            return dict(row)

    def managed(self, kind, source_id, clip_number=1):
        with closing(self.conn()) as db:
            return self.latest(db,self.ref_for(kind,source_id,clip_number)) is not None

    def current(self, db, review):
        _, data, _ = self.describe(db,review["kind"],review["source_id"],review["clip_number"])
        if hashlib.sha256(encode(data).encode()).hexdigest() != review["fingerprint"]:
            raise StopWork("stale_review")
        return data

    def snapshot_paths(self, review):
        paths=[]
        for meta in json.loads(review["snapshot"])["files"]:
            file=self.directory/(meta["sha256"]+Path(meta["name"]).suffix)
            try:
                if digest(file)!=meta["sha256"]:
                    raise StopWork("snapshot_changed")
            except OSError as exc:
                raise StopWork("snapshot_missing") from exc
            paths.append(file)
        return paths

    def validate(self, review):
        for path in self.snapshot_paths(review):
            if review["kind"]=="image":
                try:
                    with Image.open(path) as image:
                        if image.format!="PNG" or image.size!=(1080,1350):
                            raise StopWork("invalid_png")
                        image.verify()
                    with Image.open(path) as image:
                        image.load()
                except (OSError,ValueError,SyntaxError,Image.DecompressionBombError) as exc:
                    raise StopWork("invalid_png") from exc
            else:
                try:
                    probe=subprocess.run(["ffprobe","-v","error","-select_streams","v:0",
                        "-show_entries","stream=codec_name,width,height:format=duration,format_name",
                        "-of","json",str(path)],check=True,capture_output=True,timeout=30)
                    info=json.loads(probe.stdout)
                    video=info["streams"][0]
                    if ("mp4" not in info["format"]["format_name"].split(",")
                        or video["codec_name"]!="h264" or (video["width"],video["height"])!=(1080,1920)
                        or not 15<=float(info["format"]["duration"])<=60.10):
                        raise StopWork("invalid_mp4")
                    subprocess.run(["ffmpeg","-nostdin","-v","error","-xerror","-i",str(path),
                        "-f","null","-"],check=True,capture_output=True,timeout=75)
                except FileNotFoundError as exc:
                    raise StopWork("ffmpeg_missing") from exc
                except (ValueError,KeyError,IndexError,subprocess.SubprocessError) as exc:
                    raise StopWork("invalid_mp4") from exc

    def set_source_status(self,db,kind,source_id,clip_number,state,approved):
        if kind=="image":
            db.execute("UPDATE posts SET status=?,approved=? WHERE id=?",(state,approved,source_id))
        else:
            db.execute("UPDATE reel_drafts SET status=? WHERE task_id=? AND clip_number=?",(state,source_id,clip_number))

    def decide(self, ref, version, action):
        if action not in ("approve","reject"):
            raise StopWork("invalid_review_action")
        with self.transaction() as db:
            review=self.latest(db,ref)
            if not review or review["version"]!=version:
                raise StopWork("stale_review")
            self.current(db,review)
            if review["state"] in ("approved","rejected"):
                return "already_processed"
            if review["state"]!="awaiting_review":
                raise StopWork("review_not_ready")
            if action=="approve":
                self.snapshot_paths(review)
            state="approved" if action=="approve" else "rejected"
            db.execute("UPDATE pipeline_reviews SET state=? WHERE ref=? AND version=?",(state,ref,version))
            self.set_source_status(db,review["kind"],review["source_id"],review["clip_number"],
                                   state,self.now() if action=="approve" else None)
            if action=="approve":
                for channel in CHANNELS:
                    self.add_job(db,ref,version,"submit",channel)
            return state

    def claim(self,*,only_ref=None):
        now=self.clock()
        stages=["render","validate"]
        if self.automatic:
            stages.append("source")
        if not self.automatic and self.provider.review_enabled():
            stages.append("email")
        if self.provider.buffer_enabled():
            stages.extend(("reconcile","verify"))
            if not self.automatic or self.auto_enabled() or only_ref is not None:
                stages.append("submit")
        params=",".join("?" for _ in stages)
        with self.transaction() as db:
            lane="AND EXISTS(SELECT 1 FROM auto_items a WHERE a.ref=pipeline_jobs.ref)" if self.automatic else ""
            reel_gate="""
                AND (stage<>'submit' OR ? IS NOT NULL OR
                    (SELECT enabled FROM auto_reel_control WHERE id=1)=1 OR
                    EXISTS(SELECT 1 FROM auto_items a WHERE a.ref=pipeline_jobs.ref AND a.kind='image'))
            """ if self.automatic else ""
            row=db.execute(f"""
                SELECT * FROM pipeline_jobs WHERE stage IN ({params}) AND
                ((state='ready' AND due<=?) OR (state='running' AND lease<=?))
                {lane} AND (? IS NULL OR ref=?) {reel_gate} ORDER BY due,rowid LIMIT 1
            """,(*stages,now,now,only_ref,only_ref,*((only_ref,) if self.automatic else ()))).fetchone()
            if not row:
                return None
            job=dict(row)
            job["owner"]=uuid4().hex
            job["attempts"]+=1
            db.execute("""UPDATE pipeline_jobs SET state='running',attempts=?,lease=?,owner=?
                           WHERE ref=? AND version=? AND stage=? AND channel=?""",
                       (job["attempts"],now+LEASE_SECONDS,job["owner"],*self.key(job)))
            return job

    def assert_owner(self, db, job):
        row=db.execute("""SELECT state,owner FROM pipeline_jobs
            WHERE ref=? AND version=? AND stage=? AND channel=?""",self.key(job)).fetchone()
        if not row or row["owner"]!=job["owner"] or row["state"]!="running":
            raise StopWork("job_superseded")

    def checkpoint(self, job, *, phase, data, only_ref=None):
        with self.transaction() as db:
            self.assert_owner(db,job)
            review=self.latest(db,job["ref"])
            if not review or review["version"]!=job["version"]:
                raise StopWork("stale_review")
            self.current(db,review)
            if self.automatic and job["stage"]=="submit" and phase=="mutating":
                self.auto_gate(db,review)
                defer_until=self.reserve(db,job,only_ref=only_ref)
                if defer_until:
                    db.execute("""
                        UPDATE pipeline_jobs SET state='ready',due=?,owner=NULL,lease=0,attempts=attempts-1
                        WHERE ref=? AND version=? AND stage=? AND channel=?""",
                        (defer_until,*self.key(job)))
                    return False
            db.execute("""UPDATE pipeline_jobs SET phase=?,data=? WHERE ref=? AND version=? AND stage=? AND channel=?""",
                       (phase,encode(data),*self.key(job)))
        job["phase"],job["data"]=phase,encode(data)
        return True

    def finish(self, job, state, code=None, *, phase=None, follow=None, review_state=None):
        with self.transaction() as db:
            self.assert_owner(db,job)
            due=self.clock()+min(600,15*2**(job["attempts"]-1)) if state=="ready" else 0
            db.execute("""UPDATE pipeline_jobs SET state=?,due=?,owner=NULL,lease=0,code=?,phase=?
                          WHERE ref=? AND version=? AND stage=? AND channel=?""",
                       (state,due,code,phase,*self.key(job)))
            if follow:
                self.add_job(db,job["ref"],job["version"],*follow)
                if follow[0]=="verify":
                    review=self.latest(db,job["ref"])
                    if review and review["kind"]=="image":
                        column={"facebook":"fb_id","instagram":"ig_id"}[job["channel"]]
                        db.execute(f"UPDATE posts SET {column}=? WHERE id=?",
                                   (follow[2]["post_id"],review["source_id"]))
            if job["stage"]=="verify" and state=="done":
                verified=db.execute("""
                    SELECT count(*) FROM pipeline_jobs
                    WHERE ref=? AND version=? AND stage='verify' AND state='done'
                """,(job["ref"],job["version"])).fetchone()[0]
                if verified==len(CHANNELS):
                    review=self.latest(db,job["ref"])
                    self.set_source_status(db,review["kind"],review["source_id"],review["clip_number"],
                                           "published",None if review["kind"]=="reel" else
                                           self.draft(db,"image",review["source_id"],1)["approved"])
                    db.execute("UPDATE pipeline_reviews SET state='published' WHERE ref=? AND version=?",
                               (job["ref"],job["version"]))

            if review_state:
                db.execute("UPDATE pipeline_reviews SET state=? WHERE ref=? AND version=?",
                           (review_state,job["ref"],job["version"]))
                if review_state=="awaiting_review":
                    review=self.latest(db,job["ref"])
                    if review["kind"]=="image":
                        db.execute("UPDATE posts SET error=NULL WHERE id=?",(review["source_id"],))
            if code and state=="blocked":
                if self.automatic:
                    db.execute("UPDATE auto_items SET reason=? WHERE ref=?",(code,job["ref"]))
                    if job["stage"] in ("validate","source","render"):
                        review=self.latest(db,job["ref"])
                        if review:
                            db.execute("UPDATE pipeline_reviews SET state='held' WHERE ref=? AND version=?",
                                       (job["ref"],job["version"]))
                            self.set_source_status(db,review["kind"],review["source_id"],review["clip_number"],"held",None)
                    elif code in ("buffer_authorization_required","buffer_asset_permission_required",
                                  "buffer_destination_unverified","buffer_destination_missing","buffer_credentials_missing",
                                  "buffer_post_rejected","buffer_delivery_failed","buffer_outcome_unconfirmed",
                                  "buffer_lookup_unavailable","buffer_readiness_tls_failed"):
                        db.execute("UPDATE auto_control SET enabled=0 WHERE id=1")
                        db.execute("INSERT OR IGNORE INTO pipeline_alerts VALUES (?,?,?)",(code,job["ref"],self.now()))
                else:
                    db.execute("INSERT OR IGNORE INTO pipeline_alerts VALUES (?,?,?)",
                               (code,job["ref"],self.now()))

    def step(self,job,*,only_ref=None):
        stage,channel=job["stage"],job["channel"]
        data=json.loads(job["data"])
        if stage=="source":
            from .autopilot import release_metadata
            evidence=release_metadata(data["url"],self.clock())
            self.set_evidence(job["ref"],evidence)
            with closing(self.conn()) as db:
                source=db.execute("SELECT source_id FROM auto_items WHERE ref=?",(job["ref"],)).fetchone()[0]
            self.enroll("reel",source,data["clip_number"])
            self.finish(job,"done")
            return
        if stage=="render":
            if self.prepare_story(job["ref"],data):
                self.enroll("image",job["ref"])
            self.finish(job,"done")
            return
        # A crash after the durable mutation checkpoint is always ambiguous.
        if job["phase"]=="acknowledged" and stage=="email":
            self.finish(job,"done")
            return
        if job["phase"]=="mutating":
            if stage=="submit":
                self.finish(job,"uncertain",follow=("reconcile",channel,data))
            else:
                self.finish(job,"blocked","gmail_delivery_unconfirmed")
            return
        review=self.review(job["ref"],job["version"])
        if stage in ("validate","email","submit"):
            with closing(self.conn()) as db:
                self.current(db,review)
        if stage=="validate":
            self.validate(review)
            if self.automatic:
                with self.transaction() as db:
                    self.assert_owner(db,job)
                    self.current(db,review)
                    self.auto_gate(db,review)
                    db.execute("UPDATE pipeline_reviews SET state='eligible' WHERE ref=? AND version=?",
                               (job["ref"],job["version"]))
                    self.set_source_status(db,review["kind"],review["source_id"],review["clip_number"],"eligible",None)
                    for destination in CHANNELS:
                        self.add_job(db,job["ref"],job["version"],"submit",destination)
                self.finish(job,"done")
            else:
                self.finish(job,"done",review_state="awaiting_review",follow=("email","",{}))
        elif stage=="email":
            if review["state"]!="awaiting_review":
                self.finish(job,"done")
                return
            self.snapshot_paths(review)
            self.checkpoint(job,phase="mutating",data={})
            receipt=self.provider.send_review(review)
            self.checkpoint(job,phase="acknowledged",data={"message_id":receipt})
            self.finish(job,"done")
        elif stage=="submit":
            if review["state"]!=("eligible" if self.automatic else "approved"):
                raise StopWork("automatic_eligibility_missing" if self.automatic else "approval_missing")
            paths=self.snapshot_paths(review)
            if self.automatic:
                with self.transaction() as db:
                    self.assert_owner(db,job)
                    self.current(db,review)
                    self.auto_gate(db,review)
                    defer_until=self.reserve(db,job,reserve_slot=False,only_ref=only_ref)
                    if defer_until:
                        db.execute("""
                            UPDATE pipeline_jobs SET state='ready',due=?,owner=NULL,lease=0,attempts=attempts-1
                            WHERE ref=? AND version=? AND stage=? AND channel=?""",
                            (defer_until,*self.key(job)))
                        return
            if not data.get("asset_ids"):
                data=self.provider.upload(review,channel,paths)
                self.checkpoint(job,phase="uploaded",data=data)
            if not self.checkpoint(job,phase="mutating",data=data,only_ref=only_ref):
                return
            post_id=self.provider.submit(review,channel,data)
            self.finish(job,"done",follow=("verify",channel,data|{"post_id":post_id}))
        elif stage=="reconcile":
            post_id=self.provider.reconcile(review,channel,data)
            if not post_id:
                raise RetryWork("buffer_outcome_unconfirmed")
            self.finish(job,"done",follow=("verify",channel,data|{"post_id":post_id}))
        else:
            status=self.provider.delivery(data["post_id"])
            if status in ("sent","published"):
                self.finish(job,"done",status)
            elif status in ("draft","scheduled","buffer","pending","sending"):
                raise RetryWork("buffer_delivery_pending")
            else:
                raise StopWork("buffer_delivery_failed")

    def tick(self,*,only_ref=None):
        job=self.claim(only_ref=only_ref)
        if not job:
            return False
        try:
            self.step(job,only_ref=only_ref)
        except Uncertain as exc:
            if job["stage"]=="submit" and job["phase"]=="mutating":
                self.finish(job,"uncertain",follow=("reconcile",job["channel"],json.loads(job["data"])))
            else:
                self.finish(job,"blocked",exc.code)
        except RetryWork as exc:
            self.finish(job,"ready" if job["attempts"]<MAX_ATTEMPTS else "blocked",
                        exc.code,phase="uploaded" if job["stage"]=="submit" and json.loads(job["data"]).get("asset_ids") else None)
        except StopWork as exc:
            if exc.code!="job_superseded":
                self.finish(job,"blocked",exc.code)
        except Exception:
            if job["phase"]=="mutating":
                if job["stage"]=="submit":
                    self.finish(job,"uncertain",follow=("reconcile",job["channel"],json.loads(job["data"])))
                else:
                    self.finish(job,"blocked","gmail_delivery_unconfirmed")
            else:
                self.finish(job,"ready" if job["attempts"]<MAX_ATTEMPTS else "blocked",
                            "unexpected_worker_failure")
        return True

    def resume(self,code):
        with self.transaction() as db:
            updated=db.execute("""
                UPDATE pipeline_jobs SET state='ready',attempts=0,due=0,lease=0,owner=NULL,code=NULL
                WHERE state='blocked' AND code=? AND
                (stage IN ('render','validate','verify','reconcile')
                    OR (stage='email' AND code IN ('gmail_authorization_required','gmail_sender_unconfigured','gmail_webhook_unreachable','gmail_webhook_unavailable','review_signing_missing'))
                    OR (stage='submit' AND code IN ('buffer_credentials_missing','buffer_destination_missing','buffer_destination_unverified',
                          'buffer_authorization_required','buffer_asset_permission_required','buffer_rate_limited','buffer_connect_timeout','buffer_asset_upload_unavailable')))
                AND (version=0 OR EXISTS(SELECT 1 FROM pipeline_reviews r WHERE r.ref=pipeline_jobs.ref
                    AND r.version=pipeline_jobs.version AND r.state NOT IN ('superseded','rejected')))
            """,(code,)).rowcount
            if updated:
                db.execute("DELETE FROM pipeline_alerts WHERE code=?",(code,))
            return updated

    def summary(self,limit=12):
        with closing(self.conn()) as db:
            reviews=[dict(row) for row in db.execute("""
                SELECT r.ref,r.version,r.kind,r.state FROM pipeline_reviews r
                WHERE r.version=(SELECT max(s.version) FROM pipeline_reviews s WHERE s.ref=r.ref)
                ORDER BY r.rowid DESC LIMIT ?""",(limit,))]
            for review in reviews:
                review["steps"]=[dict(row) for row in db.execute("""
                    SELECT stage,channel,state,attempts,code,
                           CASE WHEN stage='verify' THEN json_extract(data,'$.post_id')
                                WHEN stage='email' THEN json_extract(data,'$.message_id') END AS provider_id
                    FROM pipeline_jobs
                    WHERE ref=? AND version=? ORDER BY rowid""",(review["ref"],review["version"]))]
            alert=db.execute("""SELECT code,ref,opened FROM pipeline_alerts
                              ORDER BY (code='gmail_authorization_required') DESC,rowid LIMIT 1""").fetchone()
            attention=dict(alert) if alert else None
            if attention:
                actions={
                    "gmail_authorization_required":"Reconnect the configured Gmail review credential, then resume this failure code.",
                    "gmail_delivery_unconfirmed":"Check the reviewer inbox and n8n execution before authorizing any new review send.",
                    "buffer_outcome_unconfirmed":"Check the matching channel in Buffer. Resume reconciliation only; do not resubmit.",
                    "buffer_delivery_pending":"Check recent delivery in Buffer, then resume read-only tracking if needed.",
                }
                attention["action"]=actions.get(attention["code"],"Resolve this stage’s reported error before resuming.")
            result={"email_enabled":not self.automatic and self.provider.review_enabled(),
                    "buffer_enabled":self.provider.buffer_enabled(),
                    "reviews":reviews,"attention":attention}
            if self.automatic:
                day=dt.datetime.fromtimestamp(self.clock(),IST).date().isoformat()
                result.update(
                    automatic_enabled=self.auto_enabled() and self.provider.buffer_enabled(),
                    content_items_used=db.execute("SELECT count(DISTINCT ref) FROM auto_budget WHERE day=?",(day,)).fetchone()[0],
                    daily_limit=DAILY_LIMIT,
                    automatic_holds=[dict(row) for row in db.execute(
                        "SELECT ref,reason FROM auto_items WHERE reason IS NOT NULL ORDER BY rowid DESC LIMIT 10"
                    )],
                )
            return result
