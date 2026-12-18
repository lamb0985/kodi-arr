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

    def fake(self, family="sonarr"):
        k=Mock()
        kind={"radarr":"movieid","sonarr":"episodeid","lidarr":"songid"}[family]
        k.records.return_value=[{"file":self.file,"id_key":kind,kind:2,"tvshowid":7,"season":1,"episode":1,"uniqueid":{"tmdb":"42"},"musicbrainztrackid":"t","musicbrainzalbumid":"a"}]
        k.rpc.return_value={"files":[{"file":self.file,"filetype":"file"}]}
        return k

    def test_noop_refresh_skips_clean_for_all_families(self):
        for family,library in (("radarr","VideoLibrary"),("sonarr","VideoLibrary"),("lidarr","AudioLibrary")):
            with self.subTest(family=family):
                k=self.fake(family)
                job=self.row(self.create("running"))
                job["library"]=library
                with patch("app.Kodi",return_value=k),patch("app.scan_and_verify") as scan:
                    detail=process(job,self.cfg(family))
                scan.assert_called_once()
                self.assertIn("0 obsolete",detail)
                k.operate.assert_not_called()
                self.assertEqual(self.row(job["id"])["scan_done"],1)

    def test_retry_reuses_verified_scan_without_native_clean(self):
        k=self.fake()
        job=self.row(self.create("running",2))
        job["scan_done"]=1
        with patch("app.Kodi",return_value=k),patch("app.refresh_scan_directory") as refresh,patch("app.scan_and_verify") as scan:
            detail=process(job,self.cfg("sonarr"))
        scan.assert_not_called()
        refresh.assert_called_once()
        k.operate.assert_not_called()
        self.assertIn("0 obsolete",detail)

    def test_new_event_does_not_replace_checkpointed_job(self):
        id=self.create("queued",2)
        with db() as c:
            c.execute("UPDATE jobs SET scan_done=1 WHERE id=?",(id,))
        other=enqueue("queue-recovery-test","VideoLibrary","refresh",self.directory,[self.file],10)
        self.assertNotEqual(other,id)
        self.assertEqual(self.row(id)["scan_done"],1)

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

    def test_automatic_reconciliation_refuses_unpreserved_playback(self):
        from app import NeedsAttention
        k=self.fake()
        new=k.records.return_value[0]
        old={**new,"episodeid":1,"file":self.directory+"old.mkv","playcount":2}
        job=self.row(self.create("running"))
        job["intent"]=json.dumps({"old":[old["file"]]})
        k.records.side_effect=[[old],[old,new]]
        with patch("app.Kodi",return_value=k),patch("app.scan_and_verify"),patch("app.file_presence",return_value=False),patch("app.restore_verified"),patch("app.get_current",side_effect=lambda k,l,r:r):
            with self.assertRaisesRegex(NeedsAttention,"play history"):
                process(job,self.cfg("sonarr"))
        k.operate.assert_not_called()
        k.rpc.assert_not_called()

    def test_status_reports_image_build_without_preview(self):
        with patch("app.BUILD_REVISION","abc123"):
            status=self.client.get("/api/status",auth=self.auth).json
        self.assertEqual(status["build_revision"],"abc123")
        self.assertNotIn("preview",status)

    def test_apply_removes_only_exact_episode_and_verifies(self):
        k=self.fake()
        new=k.records.return_value[0]
        old={**new,"episodeid":1,"file":self.directory+"old.mkv"}
        other={**new,"episodeid":3,"episode":2,"file":self.directory+"other.mkv"}
        job=self.row(self.create("running"))
        job["intent"]=json.dumps({"old":[old["file"]]})
        k.records.side_effect=[[old,other],[old,new,other],[new,other]]
        k.rpc.return_value="OK"
        with patch("app.Kodi",return_value=k),patch("app.scan_and_verify"),patch("app.file_presence",side_effect=lambda k,p,r:p==self.file),patch("app.restore_verified") as restore,patch("app.get_current",side_effect=lambda k,l,r:r):
            result=process(job,self.cfg("sonarr"))
        self.assertIn("1 obsolete",result)
        k.rpc.assert_called_once_with("VideoLibrary.RemoveEpisode",{"episodeid":1})
        restore.assert_called_once()
        k.operate.assert_not_called()

    def test_legacy_sonarr_retry_migrates_snapshot_and_removes_exact_episode(self):
        k=self.fake()
        new={**k.records.return_value[0],"playcount":0,"lastplayed":"","resume":{"position":0,"total":0},"userrating":0}
        old={**new,"episodeid":1,"file":self.directory+"old.mkv","playcount":2,"resume":{"position":30,"total":100}}
        legacy={key:value for key,value in old.items() if key not in ("tvshowid","uniqueid","userrating")}
        saved_new={**new,"playcount":2,"resume":old["resume"]}
        job=self.row(self.create("running",2))
        job.update(snapshot=json.dumps([legacy]),snapshot_saved=1,scan_done=1,phase="restore")
        k.records.side_effect=[[old,new],[saved_new]]
        k.rpc.return_value="OK"
        def get(k,library,row):
            if row["episodeid"]==1:
                return old
            return saved_new if any(call.args[0]=="VideoLibrary.SetEpisodeDetails" for call in k.rpc.call_args_list) else new
        with patch("app.Kodi",return_value=k),patch("app.missing_paths",return_value=[]),patch("app.refresh_scan_directory"),patch("app.file_presence",side_effect=lambda k,p,r:p==self.file),patch("app.get_current",side_effect=get):
            result=process(job,self.cfg("sonarr"))
        self.assertIn("1 obsolete",result)
        self.assertEqual(json.loads(self.row(job["id"])["snapshot"])[0],old)
        self.assertEqual([c.args[0] for c in k.rpc.call_args_list],["VideoLibrary.SetEpisodeDetails","VideoLibrary.RemoveEpisode"])
        k.operate.assert_not_called()

    def test_legacy_snapshot_does_not_overwrite_historical_playback(self):
        from app import migrate_snapshot, NeedsAttention
        k=self.fake()
        row={**k.records.return_value[0],"playcount":2,"userrating":0}
        original={key:value for key,value in row.items() if key not in ("tvshowid","userrating")}
        original["playcount"]=1
        with patch("app.get_current",return_value=row):
            with self.assertRaisesRegex(NeedsAttention,"playcount"):
                migrate_snapshot(k,"VideoLibrary",[original],[row])
        self.assertEqual(original["playcount"],1)
        self.assertNotIn("tvshowid",original)

    def test_legacy_lidarr_delete_recovers_only_absent_album_and_persists_scope(self):
        from app import DeferredAudio
        k=self.fake("lidarr")
        old={**k.records.return_value[0],"file":self.directory+"Deleted/track.flac"}
        other={**old,"songid":3,"musicbrainzalbumid":"other","file":self.directory+"Keep/track.flac"}
        job=self.row(self.create("running"))
        job.update(kind="clean",library="AudioLibrary",expected="[]",intent="{}",event_key="")
        k.records.return_value=[old,other]
        with patch("app.Kodi",return_value=k),patch("app.file_presence",side_effect=lambda k,p,r:p==other["file"]):
            with self.assertRaises(DeferredAudio):
                process(job,self.cfg("lidarr"))
        intent=json.loads(self.row(job["id"])["intent"])
        self.assertEqual(intent["old"],[old["file"]])
        self.assertEqual(intent["album_mbid"],"a")
        self.assertTrue(intent["legacy_recovered"])
        k.operate.assert_not_called()

    def test_legacy_lidarr_deferred_cleanup_completes_and_verifies(self):
        k=self.fake("lidarr")
        old={**k.records.return_value[0],"file":self.directory+"Deleted/track.flac"}
        keep={**old,"songid":3,"musicbrainzalbumid":"other","file":self.directory+"Keep/track.flac"}
        job=self.row(self.create("running"))
        job.update(kind="clean",library="AudioLibrary",expected="[]",phase="audio_pending",
                   snapshot_saved=1,snapshot=json.dumps([old,keep]),
                   intent=json.dumps({"event":"legacy_album_delete","old":[old["file"]],"album_mbid":"a","legacy_recovered":True}))
        k.records.side_effect=[[old,keep],[old,keep],[keep]]
        k.rpc.return_value={"sources":[{"file":"nfs://host/media/"}]}
        with patch("app.Kodi",return_value=k),patch("app.file_presence",side_effect=lambda k,p,r,cache=None:p==keep["file"]):
            self.assertIn("1 obsolete",process(job,self.cfg("lidarr")))
        self.assertEqual(k.operate.call_args.args,("AudioLibrary","Clean",""))

    def test_legacy_lidarr_blocks_multiple_or_partial_missing_albums(self):
        from app import recover_legacy_album, NeedsAttention
        k=self.fake("lidarr")
        old=k.records.return_value[0]
        other={**old,"songid":3,"musicbrainzalbumid":"other","file":self.directory+"second.flac"}
        job={"directory":self.directory}
        with patch("app.file_presence",return_value=False):
            with self.assertRaisesRegex(NeedsAttention,"exactly one"):
                recover_legacy_album(k,job,[old,other],["nfs://host/media/"])
        other["musicbrainzalbumid"]="a"
        with patch("app.file_presence",side_effect=lambda k,p,r:p==other["file"]):
            with self.assertRaisesRegex(NeedsAttention,"incomplete"):
                recover_legacy_album(k,job,[old,other],["nfs://host/media/"])

    def test_legacy_global_music_clean_checks_unrelated_tracks(self):
        from app import verify_legacy_audio_clean_scope, NeedsAttention
        k=self.fake("lidarr")
        old=k.records.return_value[0]
        other={**old,"songid":3,"file":"nfs://host/media/Another/track.flac"}
        k.records.return_value=[old,other]
        k.rpc.return_value={"sources":[{"file":"nfs://host/media/"}]}
        with patch("app.file_presence",return_value=False):
            with self.assertRaisesRegex(NeedsAttention,"unrelated missing track"):
                verify_legacy_audio_clean_scope(k,self.cfg("lidarr"),[old])
        with patch("app.file_presence",side_effect=lambda k,p,r,cache=None:p==other["file"]):
            verify_legacy_audio_clean_scope(k,self.cfg("lidarr"),[old])
        k.operate.assert_not_called()

    def test_stale_episode_without_matching_replacement_is_not_removed(self):
        from app import NeedsAttention
        k=self.fake()
        new=k.records.return_value[0]
        old={**new,"episodeid":1,"episode":3,"file":self.directory+"old.mkv"}
        job=self.row(self.create("running"))
        job["intent"]=json.dumps({"old":[old["file"]]})
        k.records.return_value=[new,old]
        with patch("app.Kodi",return_value=k),patch("app.scan_and_verify"),patch("app.file_presence",return_value=False):
            with self.assertRaisesRegex(NeedsAttention,"match obsolete"):
                process(job,self.cfg("sonarr"))
        k.rpc.assert_not_called()

    def test_unavailable_storage_never_proves_absence(self):
        from app import file_presence
        k=Mock()
        k.rpc.return_value={"files":[]}
        with self.assertRaisesRegex(RuntimeError,"Cannot prove"):
            file_presence(k,self.file,["nfs://host/media/"])
        k.rpc.return_value={"files":[{"file":"nfs://host/media/Other/","filetype":"directory"}]}
        self.assertFalse(file_presence(k,self.file,["nfs://host/media/"]))

    def test_native_clean_barrier_survives_clear_history_and_queue(self):
        id=self.create("failed")
        with db() as c:
            c.execute("UPDATE jobs SET phase='native_clean' WHERE id=?",(id,))
        self.post("/api/jobs/dismiss/"+str(id))
        self.post("/api/history/clear")
        self.assertEqual(self.row(id)["phase"],"native_clean")
        self.assertIn(id,[r["id"] for r in self.client.get("/api/status",auth=self.auth).json["barrier"]])
        self.assertEqual(self.post(f"/api/jobs/acknowledge-clean/{id}").status_code,400)
        r=self.client.post(f"/api/jobs/acknowledge-clean/{id}",auth=self.auth,headers=self.headers,json={"confirmed":True})
        self.assertTrue(r.json["acknowledged"])

    def test_actual_arr_payloads_preserve_old_paths(self):
        from app import normalize,event_intent
        for family,entity,key in (("radarr","movie","movieFile"),("sonarr","series","episodeFile"),("lidarr","artist","trackFile")):
            source={"type":family,"mappings":{"/data":"nfs://host/media/"}}
            payload={"eventType":"Download",entity:{"path":"/data/Title"},key:{"path":"/data/Title/new.mkv"},"isUpgrade":True,"deletedFiles":[{"path":"/data/Title/old.mkv"}]}
            job=normalize(payload,source)[0]
            intent=event_intent(payload,source,job[2],job[1])
            self.assertEqual(intent["old"],["nfs://host/media/Title/old.mkv"])

    def test_audio_cleanup_is_deferred_until_consolidation(self):
        from app import DeferredAudio
        k=self.fake("lidarr")
        new=k.records.return_value[0]
        old={**new,"songid":1,"file":self.directory+"old.flac"}
        job=self.row(self.create("running"))
        job["library"]="AudioLibrary"
        job["intent"]=json.dumps({"old":[old["file"]]})
        k.records.return_value=[old,new]
        with patch("app.Kodi",return_value=k),patch("app.scan_and_verify"),patch("app.file_presence",return_value=False),patch("app.restore_verified"),patch("app.get_current",side_effect=lambda k,l,r:r):
            with self.assertRaises(DeferredAudio):
                process(job,self.cfg("lidarr"))
        self.assertEqual(self.row(job["id"])["phase"],"audio_pending")
        k.operate.assert_not_called()

    def test_encoded_and_literal_media_filenames(self):
        from app import safe_media_path
        self.assertTrue(safe_media_path("nfs://host/media/EP #2/song.flac"))
        self.assertFalse(safe_media_path("nfs://host/media/%2e%2e/song.flac"))
        self.assertFalse(safe_media_path("nfs://host/media/old%2fnew/song.flac"))

    def test_movie_fallback_is_scoped_and_explicit(self):
        k=self.fake("radarr")
        new=k.records.return_value[0]
        old={**new,"movieid":1,"file":self.directory+"old.mkv"}
        job=self.row(self.create("running"))
        job["intent"]=json.dumps({"old":[old["file"]]})
        k.records.side_effect=[[old],[old,new],[new]]
        with patch("app.Kodi",return_value=k),patch("app.scan_and_verify"),patch("app.file_presence",return_value=False),patch("app.restore_verified"),patch("app.get_current",side_effect=lambda k,l,r:r):
            self.assertIn("1 obsolete",process(job,self.cfg("radarr")))
        self.assertEqual(k.operate.call_args.args,("VideoLibrary","Clean",self.directory,"movies"))
        self.assertIn("on_submit",k.operate.call_args.kwargs)
        k.rpc.assert_not_called()

    def test_playback_readback_and_newer_state_protection(self):
        from app import restore_verified
        k=self.fake()
        new=k.records.return_value[0]
        old={**new,"episodeid":1,"file":self.directory+"old.mkv","playcount":2,"lastplayed":"2026-12-01 10:00:00","resume":{"position":30,"total":100}}
        written={**new,"playcount":2,"lastplayed":old["lastplayed"],"resume":old["resume"]}
        k.rpc.return_value="OK"
        with patch("app.get_current",side_effect=[new,written]):
            restore_verified(k,"VideoLibrary",[old],[new],[self.file])
        k.rpc.assert_called_once()
        self.assertEqual(k.rpc.call_args.args[0],"VideoLibrary.SetEpisodeDetails")
        k.rpc.reset_mock()
        with patch("app.get_current",return_value={**new,"lastplayed":"2026-12-17 18:00:00"}):
            restore_verified(k,"VideoLibrary",[old],[new],[self.file])
        k.rpc.assert_not_called()

    def test_pagination_incomplete_cannot_authorize_removal(self):
        from app import Kodi
        k=Kodi(DEFAULT)
        k.family="sonarr"
        k.rpc=Mock(return_value={"episodes":[],"limits":{"total":5,"start":0,"end":0}})
        try:
            with self.assertRaisesRegex(RuntimeError,"no progress"):
                k.records("VideoLibrary",self.directory)
        finally:
            k.close()

    def test_unrestored_playback_blocks_removal(self):
        from app import verify_preservation_before_removal, NeedsAttention
        k=self.fake()
        replacement=k.records.return_value[0]
        old={**replacement,"episodeid":1,"file":self.directory+"old.mkv","playcount":2}
        with patch("app.get_current",side_effect=[old,replacement]):
            with self.assertRaisesRegex(NeedsAttention,"play history"):
                verify_preservation_before_removal(k,"VideoLibrary",[old],[old],[replacement],[self.file])
