import hashlib
import json
import os
import sqlite3
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi.testclient import TestClient
from PIL import Image

from app import main
from app.pipeline import LEASE_SECONDS, Pipeline, RetryWork, StopWork


class Stub:
    def __init__(self):
        self.gmail_ok = False
        self.mail = []
        self.calls = []
        self.remote = {}
        self.fail_instagram = True

    def review_enabled(self):
        return True

    def buffer_enabled(self):
        return True

    def send_review(self, review):
        if not self.gmail_ok:
            raise StopWork("gmail_authorization_required")
        self.mail.append(main.review_message(review))
        return "deadbeef012345678"

    def upload(self, review, channel, paths):
        self.assert_media(paths)
        return {"asset_ids":[hashlib.sha256(p.read_bytes()).hexdigest() for p in paths],
                "target":channel,"ref":review["ref"]}

    @staticmethod
    def assert_media(paths):
        assert all(p.stat().st_size > 0 for p in paths)

    def submit(self, review, channel, data):
        if channel=="instagram" and self.fail_instagram:
            self.fail_instagram=False
            raise RetryWork("buffer_rate_limited")
        key=(review["ref"],channel)
        assert key not in self.remote, "Duplicate remote submission"
        self.calls.append(key)
        self.remote[key]=f"post-{review['ref']}-{channel}"
        return self.remote[key]

    def reconcile(self, review, channel, data):
        return self.remote.get((review["ref"],channel))

    def delivery(self, post_id):
        return "sent"


class PipelineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.clip_dir=TemporaryDirectory()
        cls.clip=Path(cls.clip_dir.name)/"fixture.mp4"
        subprocess.run(["ffmpeg","-nostdin","-v","error","-f","lavfi","-i",
                        "color=c=green:s=1080x1920:r=4:d=16","-c:v","libx264",
                        "-threads","1","-pix_fmt","yuv420p",str(cls.clip)],check=True)

    @classmethod
    def tearDownClass(cls):
        cls.clip_dir.cleanup()

    def setUp(self):
        self.temp=TemporaryDirectory()
        self.root=Path(self.temp.name)
        self.db=self.root/"newsroom.db"
        self.clock=1000
        self.provider=Stub()
        self.restore=(main.DB,main.ROOT,main.SECRET,main.pipeline)
        main.DB,main.ROOT,main.SECRET=self.db,self.root,"isolated-signing-fixture"
        main.setup()
        from app.reels import ReelReviews
        ReelReviews(main.conn,self.root,main.now,main.signature,main.public_url)
        self.client=TestClient(main.app)
        self.restart()

    def tearDown(self):
        self.client.close()
        main.DB,main.ROOT,main.SECRET,main.pipeline=self.restore
        self.temp.cleanup()

    def restart(self):
        self.pipeline=Pipeline(main.conn,self.root,main.now,self.provider,self.prepare,clock=lambda:self.clock)
        main.pipeline=self.pipeline

    def prepare(self,ref,data):
        self.image(ref,data["url"])
        return True

    def image(self,ref,url=None,valid=True):
        file=self.root/f"{ref}-1.png"
        if valid:
            Image.new("RGB",(1080,1350),"white").save(file)
        else:
            file.write_bytes(b"\x89PNG\r\n\x1a\nnot a PNG")
        with main.conn() as db:
            db.execute("""INSERT INTO posts (id,url,headline,summary,points,caption,hashtags,format,images,status,created)
                VALUES (?,?,?,?,?,?,?,?,?,'pending_review',?)""",
                (ref,url or f"https://www.pib.gov.in/{ref}","Fixture","Summary","[]","Caption","#PoliticsUnfiltered",
                 "single",json.dumps([file.name]),main.now()))

    def reel(self):
        directory=self.root/"reel-review"
        directory.mkdir()
        contents=self.clip.read_bytes()
        sha=hashlib.sha256(contents).hexdigest()
        (directory/f"{sha}.mp4").write_bytes(contents)
        with main.conn() as db:
            db.execute("""INSERT INTO reel_drafts(task_id,clip_number,source_url,video_id,filename,title,caption,
                        start_seconds,end_seconds,status,created,clip_sha256)
                        VALUES ('editorial',1,'https://www.pib.gov.in/story','editorial','clip_1.mp4','Original reel',
                        'Caption',0,16,'pending_review',?,?)""",(main.now(),sha))
        self.pipeline.enroll("reel","editorial")

    def drain(self):
        for _ in range(60):
            if not self.pipeline.tick():
                return
        self.fail("Queue did not settle")

    def decision(self,product,revision,action,method):
        key=f"revision.{product}.{revision}"
        sig=main.signature(key,action)
        return self.client.request(method,f"/review/{key}/{action}",params={"sig":sig})

    def test_restart_partial_buffer_and_duplicate_approval(self):
        ref=self.pipeline.discover("https://www.pib.gov.in/new","Fixture")
        self.assertIsNone(self.pipeline.discover("https://www.pib.gov.in/new","Fixture"))
        self.restart()
        self.drain()
        self.assertEqual(self.pipeline.review(ref)["state"],"awaiting_review")
        self.assertEqual(self.pipeline.summary()["attention"]["code"],"gmail_authorization_required")
        self.assertFalse(self.provider.calls)
        self.assertFalse(self.provider.mail)
        self.provider.gmail_ok=True
        self.assertEqual(self.pipeline.resume("gmail_authorization_required"),1)
        self.reel()
        self.drain()
        self.assertEqual(len(self.provider.mail),2)
        self.assertEqual(self.decision(ref,1,"approve","GET").status_code,200)
        self.assertFalse(self.provider.calls)
        self.assertEqual(self.pipeline.review(ref)["state"],"awaiting_review")
        self.assertEqual(self.decision(ref,1,"approve","POST").status_code,200)
        self.assertIn("Already processed",self.decision(ref,1,"approve","POST").text)
        remote_receipt=self.root/"remote-stub-receipt.json"
        child=os.fork()
        if child==0:
            try:
                job=self.pipeline.claim()
                assert (job["stage"],job["channel"])==("submit","facebook")
                review=self.pipeline.review(ref)
                uploaded=self.provider.upload(review,"facebook",self.pipeline.snapshot_paths(review))
                self.pipeline.checkpoint(job,phase="mutating",data=uploaded)
                receipt=self.provider.submit(review,"facebook",uploaded)
                remote_receipt.write_text(json.dumps({"id":receipt}))
            except Exception:
                os._exit(1)
            # Die after the provider committed, before the app recorded the response.
            os._exit(75)
        _, status=os.waitpid(child,0)
        self.assertEqual(os.waitstatus_to_exitcode(status),75)
        self.provider.calls.append((ref,"facebook"))
        self.provider.remote[(ref,"facebook")]=json.loads(remote_receipt.read_text())["id"]
        self.restart()
        self.clock+=LEASE_SECONDS+1
        self.drain()
        self.assertEqual(self.provider.calls,[(ref,"facebook")])
        self.clock+=121
        self.drain()
        self.assertEqual(self.provider.calls,[(ref,"facebook"),(ref,"instagram")])
        self.assertEqual(self.pipeline.review(ref)["state"],"published")
        self.decision("reel-editorial-1",1,"approve","POST").raise_for_status()
        self.drain()
        self.assertEqual(self.pipeline.review("reel-editorial-1")["state"],"published")
        self.assertEqual(len(self.provider.calls),4)
        with main.conn() as db:
            row=db.execute("SELECT fb_id,ig_id FROM posts WHERE id=?",(ref,)).fetchone()
            self.assertTrue(row["fb_id"] and row["ig_id"])

    def test_rejected_media_rejection_and_changed_revision(self):
        self.provider.gmail_ok=True
        self.image("bad",valid=False)
        self.pipeline.enroll("image","bad")
        self.image("reject")
        self.pipeline.enroll("image","reject")
        self.image("edit")
        self.pipeline.enroll("image","edit")
        self.drain()
        self.assertEqual(len(self.provider.mail),2)
        self.assertEqual(self.decision("bad",1,"approve","POST").status_code,409)
        self.assertEqual(self.decision("reject",1,"reject","POST").status_code,200)
        self.assertIn("Already processed",self.decision("reject",1,"approve","POST").text)
        self.assertEqual(self.decision("edit",1,"approve","POST").status_code,200)
        with main.conn() as db:
            db.execute("UPDATE posts SET caption='Updated caption' WHERE id='edit'")
        old=main.signature("edit","approve")
        self.assertEqual(self.client.get("/review/edit/approve",params={"sig":old}).status_code,410)
        self.assertEqual(self.decision("edit",1,"approve","POST").status_code,409)
        self.assertEqual(self.pipeline.enroll("image","edit"),2)
        self.drain()
        self.assertEqual(self.decision("edit",1,"approve","POST").status_code,409)
        self.assertEqual(len(self.provider.mail),3)
        self.assertFalse(self.provider.calls)

    def test_automatic_lane_restart_duplicate_cap_and_partial_delivery(self):
        from datetime import datetime, timezone
        from unittest.mock import patch
        from app.autopilot import caption_for, original_url

        self.clock=datetime(2026,12,16,5,tzinfo=timezone.utc).timestamp()
        self.image("old")
        self.pipeline.enroll("image","old")
        self.drain()
        with main.conn() as db:
            legacy=db.execute("SELECT * FROM pipeline_jobs WHERE ref='old' ORDER BY rowid").fetchall()
            before=[tuple(row) for row in legacy]
            old_status=db.execute("SELECT status FROM posts WHERE id='old'").fetchone()[0]

        def prepare(ref,data):
            release=ref.removeprefix("pib-")
            source=original_url(release)
            proof={"release_id":release,"title":"A verified release headline","source":source,"release_date":"2026-12-16"}
            self.pipeline.set_evidence(ref,proof)
            self.image(ref,source)
            with main.conn() as db:
                db.execute("UPDATE posts SET headline=?,caption=?,hashtags=? WHERE id=?",
                           (proof["title"],caption_for(proof),"#PoliticsUnfiltered #PIB",ref))
            return True

        def reload_auto():
            self.pipeline=Pipeline(main.conn,self.root,main.now,self.provider,prepare,
                                   clock=lambda:self.clock,automatic=True)
            main.pipeline=self.pipeline

        reload_auto()
        first=self.pipeline.admit_source(original_url("123450"),"source")
        self.assertIsNone(self.pipeline.admit_source("https://pib.gov.in/PressReleasePage.aspx?PRID=123450","same"))
        self.assertIsNone(self.pipeline.admit_source("https://www.youtube.com/watch?v=123450","discovery only"))
        second=self.pipeline.admit_source(original_url("123451"),"second")
        third=self.pipeline.admit_source(original_url("123452"),"third")
        fourth=self.pipeline.admit_source(original_url("123453"),"fourth")
        self.drain()
        self.assertEqual(self.pipeline.review(first)["state"],"eligible")
        self.assertFalse(self.provider.calls)
        self.assertFalse(self.provider.mail)
        self.assertEqual(self.decision("old",1,"approve","GET").status_code,410)

        self.pipeline.set_auto_enabled(True)
        job=self.pipeline.claim()
        self.assertEqual((job["ref"],job["channel"]),(first,"facebook"))
        review=self.pipeline.review(first)
        data=self.provider.upload(review,"facebook",self.pipeline.snapshot_paths(review))
        self.pipeline.checkpoint(job,phase="uploaded",data=data)
        self.pipeline.checkpoint(job,phase="mutating",data=data)
        self.provider.submit(review,"facebook",data)
        reload_auto()
        self.clock+=LEASE_SECONDS+1
        self.drain()
        self.assertEqual(self.provider.calls.count((first,"facebook")),1)
        # The first Instagram request was refused safely, while Facebook was already accepted.
        self.assertNotIn((first,"instagram"),self.provider.calls)
        self.clock+=120
        self.drain()
        self.assertCountEqual(self.provider.calls,[
            (ref,channel) for ref in (first,second,third) for channel in ("facebook","instagram")
        ])
        self.assertEqual(self.pipeline.summary()["content_items_used"],3)
        self.clock+=24*3600
        self.drain()
        self.assertEqual(self.provider.calls.count((fourth,"facebook")),1)
        self.assertEqual(self.provider.calls.count((fourth,"instagram")),1)
        self.assertEqual(self.pipeline.summary()["content_items_used"],1)
        self.assertEqual(self.pipeline.review(fourth)["state"],"published")
        with main.conn() as db:
            self.assertEqual(before,[tuple(row) for row in db.execute("SELECT * FROM pipeline_jobs WHERE ref='old' ORDER BY rowid")])
            self.assertEqual(old_status,db.execute("SELECT status FROM posts WHERE id='old'").fetchone()[0])

    def test_automatic_reel_requires_bound_rights_and_exact_caption(self):
        from datetime import datetime, timezone
        from unittest.mock import patch
        from app.autopilot import caption_for, original_url

        now=datetime.now(timezone.utc).replace(hour=5,minute=0,second=0,microsecond=0)
        self.clock=now.timestamp()
        self.pipeline=Pipeline(main.conn,self.root,main.now,self.provider,self.prepare,
                               clock=lambda:self.clock,automatic=True)
        main.pipeline=self.pipeline
        import sqlite3
        from app.youtube_discovery import SOURCES

        reporting=original_url("123452")
        src="https://www.youtube.com/watch?v=abcdefghijk"
        with sqlite3.connect(self.root/"youtube-discovery.db") as db:
            db.execute("CREATE TABLE youtube_discoveries (video_id TEXT, channel_id TEXT)")
            db.execute("INSERT INTO youtube_discoveries VALUES (?,?)",("abcdefghijk","UCUnapproved"))
        metadata={"release_id":"123452","source":reporting,"title":"A verified release headline",
                  "release_date":now.date().isoformat()}
        media=self.root/"reel-review"
        media.mkdir()
        sha=hashlib.sha256(self.clip.read_bytes()).hexdigest()
        (media/f"{sha}.mp4").write_bytes(self.clip.read_bytes())
        with main.conn() as db:
            db.execute("""INSERT INTO reel_drafts(task_id,clip_number,source_url,video_id,filename,title,caption,
                start_seconds,end_seconds,status,created,clip_sha256) VALUES
                ('new-clip',1,?,'new-clip','clip_1.mp4','Fixture','unverified claim',0,16,'pending_review',?,?)""",
                (src,datetime.fromtimestamp(self.clock+1,timezone.utc).isoformat(),sha))
        self.assertIsNone(self.pipeline.admit_reel("new-clip",1,src))
        self.assertEqual(self.pipeline.summary()["automatic_holds"][0]["reason"],"footage_rights_unverified")
        rights=self.root/"footage-rights"
        rights.mkdir()
        document=rights/"permission.txt"
        document.write_text("Fixture owner grants this test edit/repost rights.")
        clearance={"basis":"original","sha256":sha,"holder":"Fixture","documentation":document.name,
                   "documentation_sha256":hashlib.sha256(document.read_bytes()).hexdigest(),
                   "platforms":["instagram","facebook"],"original_url":src,"reporting_url":reporting,"credit":"Fixture @Babakikharikhoti"}
        (rights/f"{sha}.json").write_text(json.dumps(clearance))
        self.assertIsNone(self.pipeline.admit_reel("new-clip",1,src))
        self.assertEqual(self.pipeline.summary()["automatic_holds"][0]["reason"],"youtube_channel_unverified")
        with sqlite3.connect(self.root/"youtube-discovery.db") as db:
            db.execute("UPDATE youtube_discoveries SET channel_id=?",(SOURCES["@Babakikharikhoti"],))
        ref=self.pipeline.admit_reel("new-clip",1,src)
        with patch("app.autopilot.release_metadata",return_value=metadata):
            self.drain()
        self.assertEqual(self.pipeline.review(ref)["state"],"held")
        self.assertEqual(self.pipeline.summary()["automatic_holds"][0]["reason"],"caption_or_license_credit_unverified")
        with main.conn() as db:
            db.execute("UPDATE reel_drafts SET caption=? WHERE task_id='new-clip'",
                       (caption_for(metadata,clearance),))
        self.pipeline.admit_reel("new-clip",1,src)
        self.pipeline.enroll("reel","new-clip")
        self.drain()
        self.assertEqual(self.pipeline.review(ref)["state"],"eligible")
        self.pipeline.set_auto_enabled(True)
        self.drain()
        self.assertFalse(self.provider.calls)
        self.assertFalse(self.provider.mail)
