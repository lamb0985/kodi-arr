import json
import time
import unittest
from unittest.mock import Mock, patch

# test_app supplies the same temporary CONFIG_DIR when discovered by CI.
from app import app, db, DEFAULT, process, record_failure, MissingCompletion, indexed_paths_verified, enqueue

class QueueRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.client=app.test_client()
        self.auth=("admin","admin")
        self.headers={"X-Kodi-Arr":"1"}
        self.directory="nfs://host/media/Title/"
        self.file=self.directory+"new.mkv"

    def tearDown(self):
        with db() as c:
            c.execute("DELETE FROM jobs WHERE source='queue-recovery-test'")

    def create(self,state,attempts=0):
        now=time.time()
        with db() as c:
            return c.execute("""INSERT INTO jobs(source,library,kind,directory,expected,state,attempts,due,created)
                VALUES(?,?,?,?,?,?,?,?,?)""",("queue-recovery-test","VideoLibrary","refresh",self.directory,
                json.dumps([self.file]),state,attempts,now,now)).lastrowid

    def post(self,path):
        return self.client.post(path,auth=self.auth,headers=self.headers,json={})

    def row(self,id):
        with db() as c:
            return dict(c.execute("SELECT * FROM jobs WHERE id=?",(id,)).fetchone())

    def test_clear_queue_preserves_history_and_running_job(self):
        # Isolate global clear from other tests that share the test database.
        with db() as c:
            previous=[dict(r) for r in c.execute("SELECT * FROM jobs")]
            c.execute("DELETE FROM jobs")
        try:
            ids={s:self.create(s,2 if s=="queued" else 0) for s in ("queued","running","failed","completed")}
            result=self.post("/api/jobs/clear")
            self.assertEqual(result.json,{"cancelled":1,"dismissed":1,"stopping":1})
            self.assertEqual(self.row(ids["queued"])["state"],"cancelled")
            self.assertEqual(self.row(ids["running"])["state"],"running")
            self.assertEqual(self.row(ids["running"])["stop_requested"],1)
            self.assertIsNotNone(self.row(ids["failed"])["dismissed"])
            self.assertEqual(self.row(ids["completed"])["state"],"completed")
            self.assertEqual(record_failure(self.row(ids["running"]),"missing notifications",600),"cancelled")
            active=self.client.get("/api/queue",auth=self.auth).json
            self.assertEqual(active["jobs"],[])
            hist=self.client.get("/api/history",auth=self.auth).json
            self.assertEqual(len(hist["jobs"]),4)
            self.assertEqual(self.post("/api/jobs/clear").json,{"cancelled":0,"dismissed":0,"stopping":0})
            self.assertEqual(self.post("/api/history/clear").json["removed"],4)
        finally:
            with db() as c:
                c.execute("DELETE FROM jobs")
                for row in previous:
                    keys=list(row)
                    c.execute("INSERT INTO jobs("+",".join(keys)+") VALUES("+",".join("?" for _ in keys)+")",tuple(row[k] for k in keys))

    def test_cancel_is_scoped_and_requires_auth_header(self):
        first=self.create("queued")
        second=self.create("queued")
        self.assertEqual(self.client.post(f"/api/jobs/cancel/{first}",auth=self.auth).status_code,403)
        self.assertEqual(self.post(f"/api/jobs/cancel/{first}").json["cancelled"],1)
        self.assertEqual(self.row(first)["state"],"cancelled")
        self.assertEqual(self.row(second)["state"],"queued")

    def cfg(self,family):
        return {**DEFAULT,"sources":{"queue-recovery-test":{"type":family,"mappings":{"/data":"nfs://host/media/"}}}}

    def fake(self):
        k=Mock()
        k.records.return_value=[{"file":self.file}]
        k.rpc.return_value={"files":[{"file":self.file,"filetype":"file"}]}
        return k

    def test_noop_refresh_skips_clean_for_all_families(self):
        for family,library in (("radarr","VideoLibrary"),("sonarr","VideoLibrary"),("lidarr","AudioLibrary")):
            with self.subTest(family=family):
                k=self.fake()
                job=self.row(self.create("running"))
                job["library"]=library
                with patch("app.Kodi",return_value=k),patch("app.scan_and_verify") as scan:
                    detail=process(job,self.cfg(family))
                scan.assert_called_once()
                self.assertIn("clean unnecessary",detail)
                k.operate.assert_not_called()
                self.assertEqual(self.row(job["id"])["scan_done"],1)

    def test_retry_resumes_and_verifies_clean_result(self):
        k=self.fake()
        job=self.row(self.create("running",2))
        job["scan_done"]=1
        k.operate.side_effect=MissingCompletion("missing clean notifications")
        with patch("app.Kodi",return_value=k),patch("app.refresh_scan_directory") as refresh,patch("app.scan_and_verify") as scan,patch("app.indexed_paths_verified",side_effect=[False,True]):
            detail=process(job,self.cfg("sonarr"))
        scan.assert_not_called()
        refresh.assert_called_once()
        k.operate.assert_called_once_with("VideoLibrary","Clean",self.directory,"tvshows")
        k.verify_clean_sources.assert_called_once_with("VideoLibrary")
        self.assertIn("notifications incomplete",detail)
        k.restore.assert_called_once()

    def test_missing_clean_notifications_unverified_still_fail(self):
        k=self.fake()
        job=self.row(self.create("running"))
        k.operate.side_effect=MissingCompletion("missing clean notifications")
        with patch("app.Kodi",return_value=k),patch("app.scan_and_verify"),patch("app.indexed_paths_verified",return_value=False):
            with self.assertRaises(MissingCompletion):
                process(job,self.cfg("sonarr"))
        k.restore.assert_not_called()

    def test_global_audio_clean_timeout_not_verified_by_single_folder(self):
        k=self.fake()
        job=self.row(self.create("running"))
        job["library"]="AudioLibrary"
        k.operate.side_effect=MissingCompletion("missing clean notifications")
        with patch("app.Kodi",return_value=k),patch("app.scan_and_verify"),patch("app.indexed_paths_verified",side_effect=[False,True]) as verified:
            with self.assertRaises(MissingCompletion):
                process(job,self.cfg("lidarr"))
        self.assertEqual(verified.call_count,1)

    def test_path_verification_rejects_stale_or_unavailable(self):
        k=self.fake()
        self.assertTrue(indexed_paths_verified(k,"VideoLibrary",self.directory,[self.file]))
        k.records.return_value=[{"file":self.file},{"file":self.directory+"obsolete.mkv"}]
        self.assertFalse(indexed_paths_verified(k,"VideoLibrary",self.directory,[self.file]))
        k.rpc.side_effect=RuntimeError("NFS unavailable")
        self.assertFalse(indexed_paths_verified(k,"VideoLibrary",self.directory,[self.file]))

    def test_new_event_invalidates_scan_checkpoint(self):
        id=self.create("queued",2)
        with db() as c:
            c.execute("UPDATE jobs SET scan_done=1 WHERE id=?",(id,))
        self.assertEqual(enqueue("queue-recovery-test","VideoLibrary","refresh",self.directory,[self.file],10),id)
        self.assertEqual(self.row(id)["scan_done"],0)

    def test_stop_before_clean(self):
        k=self.fake()
        job=self.row(self.create("running"))
        def stop(*args):
            self.post(f"/api/jobs/cancel/{job['id']}")
        with patch("app.Kodi",return_value=k),patch("app.scan_and_verify",side_effect=stop):
            from app import JobCancelled
            with self.assertRaises(JobCancelled):
                process(job,self.cfg("sonarr"))
        k.operate.assert_not_called()
