import json
import unittest
from unittest.mock import patch
from app import app, db, DEFAULT, complete_job, enqueue, notice, resolve_legacy_notices

class NoticeLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.client=app.test_client()
        self.auth=("admin","admin")
        self.cfg={**DEFAULT,"debounce":0,"sources":{
            "notice-sonarr":{"type":"sonarr","mappings":{"/data":"nfs://host/tv/"}},
            "notice-anime":{"type":"sonarr","mappings":{"/data":"nfs://host/anime/"}},
            "notice-radarr":{"type":"radarr","mappings":{"/data":"nfs://host/movies/"}},
            "notice-lidarr":{"type":"lidarr","mappings":{"/data":"nfs://host/music/"}},
        }}
    def tearDown(self):
        with db() as c:
            c.execute("DELETE FROM notices WHERE source LIKE 'notice-%'")
            c.execute("DELETE FROM jobs WHERE source LIKE 'notice-%'")
    def hook(self,source,payload):
        with patch("app.config",return_value=self.cfg):
            r=self.client.post("/webhook/"+source,json=payload,auth=self.auth)
        self.assertIn(r.status_code,(200,202),r.json)
        return r.json.get("jobs",[])
    def notices(self,source):
        with db() as c:
            return [dict(r) for r in c.execute("SELECT * FROM notices WHERE source=?",(source,))]
    def finish(self,jobid):
        with db() as c:
            c.execute("UPDATE jobs SET state='running',scan_done=1 WHERE id=?",(jobid,))
            row=c.execute("SELECT * FROM jobs WHERE id=?",(jobid,)).fetchone()
        complete_job(row,"Verified result",1,self.cfg)
    def episode(self,event,number,**kwargs):
        return {"eventType":event,"series":{"path":"/data/Show"},"episodes":[{"id":number}],
                "episodeFile":{"path":"/data/Show/"+str(number)+(".old.mkv" if event.endswith("Delete") else ".new.mkv")},**kwargs}
    def test_upgrade_kept_until_success_and_other_episode_retained(self):
        for source in ("notice-sonarr","notice-anime"):
            self.hook(source,self.episode("EpisodeFileDelete",1,deleteReason="Upgrade"))
            self.hook(source,self.episode("EpisodeFileDelete",2,deleteReason="Upgrade"))
        job=self.hook("notice-sonarr",self.episode("Download",1,isUpgrade=True))[0]
        self.assertEqual(len(self.notices("notice-sonarr")),2)
        with db() as c:
            c.execute("UPDATE jobs SET state='failed' WHERE id=?",(job,))
        self.assertEqual(len(self.notices("notice-sonarr")),2)
        self.finish(job)
        self.assertEqual([json.loads(n["scope"])["episodes"] for n in self.notices("notice-sonarr")],[["2"]])
        self.assertEqual(len(self.notices("notice-anime")),2)
    def test_upgrade_notice_survives_ordinary_scan_and_unrelated_manual_attention(self):
        self.hook("notice-sonarr",self.episode("EpisodeFileDelete",1,deleteReason="Upgrade"))
        self.hook("notice-sonarr",self.episode("ManualInteractionRequired",1,downloadId="OTHER"))
        self.finish(self.hook("notice-sonarr",self.episode("Download",1,downloadId="NEW"))[0])
        self.assertEqual({n["kind"] for n in self.notices("notice-sonarr")},{"upgrade","attention"})
        self.finish(self.hook("notice-sonarr",self.episode("Download",1,isUpgrade=True,downloadId="OTHER"))[0])
        self.assertEqual(self.notices("notice-sonarr"),[])
    def test_late_notice_attaches_to_pending_import(self):
        job=self.hook("notice-sonarr",self.episode("Download",7,isUpgrade=True))[0]
        self.hook("notice-sonarr",self.episode("EpisodeFileDelete",7,deleteReason="Upgrade"))
        self.assertEqual(len(self.notices("notice-sonarr")),1)
        self.finish(job)
        self.assertEqual(self.notices("notice-sonarr"),[])
    def test_multi_folder_import_waits_for_all_jobs_and_retains_other_album(self):
        base={"artist":{"path":"/data/Artist"}}
        for album in (1,2):
            self.hook("notice-lidarr",{"eventType":"TrackFileDelete",**base,"album":{"id":album},"deleteReason":"Upgrade"})
        self.hook("notice-lidarr",{"eventType":"TrackRetag",**base,"album":{"id":1}})
        jobs=self.hook("notice-lidarr",{"eventType":"Download",**base,"album":{"id":1},"isUpgrade":True,
            "trackFiles":[{"path":"/data/Artist/Album/CD1/a.flac"},{"path":"/data/Artist/Album/CD2/b.flac"}]})
        self.assertEqual(len(jobs),2)
        self.finish(jobs[0])
        self.assertEqual(len(self.notices("notice-lidarr")),3)
        self.finish(jobs[1])
        rows=self.notices("notice-lidarr")
        self.assertEqual({n["kind"] for n in rows},{"upgrade","retag"})
        self.assertEqual(json.loads(next(n for n in rows if n["kind"]=="upgrade")["scope"])["albums"],["2"])
    def test_legacy_notice_backfill_only_unique_exact_completed_refresh(self):
        notice("notice-radarr","/data/Movie","upgrade","waiting")
        notice("notice-radarr","/data/Other","upgrade","waiting")
        notice("notice-radarr","/data/Movie","retag","manual")
        job=enqueue("notice-radarr","VideoLibrary","refresh","nfs://host/movies/Movie/",["nfs://host/movies/Movie/new.mkv"],0)
        # Existing completed rows from before this release are resolved on startup.
        with db() as c:
            c.execute("UPDATE jobs SET state='completed',phase='done',scan_done=1,finished=created+1 WHERE id=?",(job,))
            self.assertEqual(resolve_legacy_notices(c,self.cfg),1)
        self.assertEqual({(n["media"],n["kind"]) for n in self.notices("notice-radarr")},{("/data/Other","upgrade"),("/data/Movie","retag")})
    def test_link_does_not_clear_after_job_id_reuse(self):
        self.hook("notice-sonarr",self.episode("EpisodeFileDelete",1,deleteReason="Upgrade"))
        job=self.hook("notice-sonarr",self.episode("Download",1,isUpgrade=True))[0]
        with db() as c:
            c.execute("UPDATE jobs SET created=created+10 WHERE id=?",(job,))
        self.finish(job)
        self.assertEqual(len(self.notices("notice-sonarr")),1)


    def test_radarr_upgrade_resolves_only_after_completion(self):
        source="notice-radarr"
        movie={"movie":{"folderPath":"/data/Movie"}}
        self.hook(source,{"eventType":"MovieFileDelete",**movie,"deleteReason":"Upgrade","movieFile":{"path":"/data/Movie/old.mkv"}})
        self.hook(source,{"eventType":"MovieFileDelete","movie":{"folderPath":"/data/Other"},"deleteReason":"Upgrade","movieFile":{"path":"/data/Other/old.mkv"}})
        job=self.hook(source,{"eventType":"Download",**movie,"isUpgrade":True,
            "movieFile":{"path":"/data/Movie/new.mkv"},"deletedFiles":[{"path":"/data/Movie/old.mkv"}]})[0]
        self.assertEqual(len(self.notices(source)),2)
        self.finish(job)
        self.assertEqual([json.loads(n["scope"])["base"] for n in self.notices(source)],["/data/Other"])

    def test_actual_old_notice_schema_migrates_without_losing_row(self):
        import tempfile, sqlite3
        from pathlib import Path
        from app import init
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/"queue.db"
            with sqlite3.connect(path) as c:
                c.execute("CREATE TABLE notices(source TEXT,media TEXT,kind TEXT,detail TEXT,created REAL,PRIMARY KEY(source,media,kind))")
                c.execute("INSERT INTO notices VALUES('notice-radarr','/data/Movie','upgrade','waiting',1)")
            with patch("app.DB",path):
                init()
                with db() as c:
                    row=dict(c.execute("SELECT * FROM notices").fetchone())
                    self.assertEqual(row["detail"],"waiting")
                    self.assertEqual(row["scope"],"{}")
                    self.assertEqual(row["pending_jobs"],"[]")
                init()
                with db() as c:
                    self.assertEqual(c.execute("SELECT COUNT(*) FROM notices").fetchone()[0],1)
