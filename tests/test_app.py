import os, tempfile, unittest
os.environ["CONFIG_DIR"] = tempfile.mkdtemp()
from app import app, normalize, translate, enqueue, db

class Tests(unittest.TestCase):
    def setUp(self):
        self.source={"type":"radarr","mappings":{"/data/media/4k":"nfs://host/media/4k"}}
    def test_upgrade(self):
        p={"eventType":"Download","isUpgrade":True,"movie":{"folderPath":"/data/media/4k/Movie"},"movieFile":{"relativePath":"new.mkv"}}
        self.assertEqual(normalize(p,self.source),[("VideoLibrary","refresh","nfs://host/media/4k/Movie/",["nfs://host/media/4k/Movie/new.mkv"])])
    def test_boundary(self):
        with self.assertRaises(ValueError): translate("/data/media/4k-other/a",self.source)
    def test_sonarr(self):
        s={**self.source,"type":"sonarr"}
        p={"eventType":"Download","series":{"path":"/data/media/4k/Show"},"episodeFile":{"path":"/data/media/4k/Show/S01/a.mkv"}}
        self.assertEqual(normalize(p,s)[0][2],"nfs://host/media/4k/Show/")
    def test_lidarr(self):
        s={**self.source,"type":"lidarr"}
        p={"eventType":"Download","artist":{"path":"/data/media/4k/Artist"},"trackFiles":[{"path":"/data/media/4k/Artist/Album/a.flac"}]}
        self.assertEqual(normalize(p,s)[0][:3],("AudioLibrary","scan","nfs://host/media/4k/Artist/Album/"))
    def test_defer(self):
        self.assertEqual(normalize({"eventType":"MovieFileDelete","deleteReason":"Upgrade"},self.source),[])
    def test_queue(self):
        a=enqueue("a","VideoLibrary","scan","nfs://host/a/",["a"],10)
        b=enqueue("b","VideoLibrary","clean","nfs://host/a/",[],10)
        self.assertEqual(a,b)
        with db() as c:
            self.assertEqual(c.execute("SELECT kind FROM jobs WHERE id=?",(a,)).fetchone()[0],"refresh")
    def test_auth(self):
        self.assertEqual(app.test_client().get("/").status_code,401)
        self.assertEqual(app.test_client().get("/",auth=("admin","admin")).status_code,200)

    def test_branding(self):
        client=app.test_client()
        response=client.get("/",auth=("admin","admin"))
        self.assertIn(b'/static/icon.png',response.data)
        icon=client.get("/static/icon.png",auth=("admin","admin"))
        self.assertEqual(icon.status_code,200)
        self.assertEqual(icon.mimetype,"image/png")
        self.assertTrue(icon.data.startswith(b"\x89PNG\r\n\x1a\n"))

    def test_settings_roundtrip(self):
        from app import DEFAULT
        client=app.test_client()
        cfg={**DEFAULT,"kodi_url":"http://host:18080/jsonrpc","notification_url":"ws://host:19090/jsonrpc","sources":{"radarr4k":self.source}}
        r=client.put("/api/settings",json=cfg,auth=("admin","admin"),headers={"X-Kodi-Arr":"1"})
        self.assertEqual(r.status_code,200)
        self.assertEqual(client.get("/api/settings",auth=("admin","admin")).json,cfg)
        cfg["sources"]={"bad/name":self.source}
        self.assertEqual(client.put("/api/settings",json=cfg,auth=("admin","admin"),headers={"X-Kodi-Arr":"1"}).status_code,400)
    def test_setup_markup(self):
        r=app.test_client().get("/",auth=("admin","admin"))
        for field in (b'id="settings-form"',b'id="add-source"',b'id="test-draft"',b'id="advanced"',b'id="build-urls"'):
            self.assertIn(field,r.data)
    def test_draft_rejects_bad_url(self):
        r=app.test_client().post("/api/test",json={"kodi_url":"http://user:password@host"},auth=("admin","admin"),headers={"X-Kodi-Arr":"1"})
        self.assertEqual(r.status_code,400)
    def test_console_handler(self):
        import sys, logging
        from app import log
        self.assertTrue(any(isinstance(h,logging.StreamHandler) and h.stream is sys.stdout for h in log.handlers))

    def test_clean_default(self):
        from app import DEFAULT
        self.assertIs(DEFAULT["allow_global_clean"], True)

    def test_clean_preflight(self):
        from app import Kodi, DEFAULT
        from unittest.mock import Mock
        k=Kodi({**DEFAULT,"sources":{"radarr4k":self.source}})
        k.rpc=Mock(side_effect=[{"sources":[{"file":"nfs://host/media/other"}]},{"files":[{"file":"a"}]},{"files":[{"file":"b"}]}])
        try:
            k.verify_clean_sources("VideoLibrary")
            self.assertEqual(k.rpc.call_count,3)
        finally:
            k.close()

    def test_clean_blocked_on_empty_source(self):
        from app import Kodi, DEFAULT
        from unittest.mock import Mock
        k=Kodi({**DEFAULT,"sources":{"radarr4k":self.source}})
        k.rpc=Mock(side_effect=[{"sources":[{"file":"nfs://host/media/4k"}]},{"files":[]}])
        k.wait_idle=Mock()
        k.ws=Mock()
        import websocket
        k.ws.recv.side_effect=websocket.WebSocketTimeoutException()
        try:
            with self.assertRaisesRegex(RuntimeError,"Clean blocked"):
                k.operate("VideoLibrary","Clean","")
            self.assertEqual(k.rpc.call_count,2)
        finally:
            k.close()

    def test_clean_blocked_on_missing_sources(self):
        from app import Kodi, DEFAULT
        from unittest.mock import Mock
        k=Kodi(DEFAULT)
        k.rpc=Mock(return_value={"sources":[]})
        try:
            with self.assertRaisesRegex(RuntimeError,"cannot enumerate"):
                k.verify_clean_sources("AudioLibrary")
        finally:
            k.close()

    def test_webhook_schema(self):
        from app import webhook_payload
        schema={"implementation":"Webhook","onDownload":False,"onUpgrade":False,"onManualInteractionRequired":False,"onGrab":True,"fields":[{"name":"url"},{"name":"username"},{"name":"password"},{"name":"method","selectOptions":[{"name":"POST","value":1}]}]}
        p=webhook_payload(schema,"radarr","http://host/webhook/radarr",True)
        self.assertTrue(p["onDownload"])
        self.assertTrue(p["onManualInteractionRequired"])
        self.assertFalse(p["onGrab"])
        self.assertEqual(p["fields"][3]["value"],1)
    def test_duplicate_webhook(self):
        from app import webhook_matches
        item={"implementation":"Webhook","name":"kodi-arr: radarr"}
        with self.assertRaises(ValueError):
            webhook_matches([item,item],"radarr","http://host")
    def test_notice(self):
        from app import notice
        notice("radarr","/movie","upgrade","waiting")
        with db() as c:
            self.assertEqual(c.execute("SELECT kind FROM notices WHERE source='radarr'").fetchone()[0],"upgrade")

    def test_support_only_schema(self):
        from app import webhook_payload
        schema={"implementation":"Webhook","supportsOnReleaseImport":True,"supportsOnUpgrade":True,"supportsOnRename":False,"supportsOnManualInteractionRequired":True,"supportsOnGrab":True,"fields":[{"name":"url"},{"name":"username"},{"name":"password"}]}
        p=webhook_payload(schema,"lidarr","http://host/webhook/lidarr")
        self.assertTrue(p["enable"])
        self.assertTrue(p["onReleaseImport"])
        self.assertTrue(p["onUpgrade"])
        self.assertTrue(p["onManualInteractionRequired"])
        self.assertFalse(p["onRename"])
        self.assertFalse(p["onGrab"])
        q=webhook_payload(schema,"lidarr","http://host/webhook/lidarr",False)
        self.assertFalse(q["onUpgrade"])

    def test_clean_skips_virtual_sources(self):
        from app import Kodi, DEFAULT
        from unittest.mock import Mock
        k=Kodi({**DEFAULT,"sources":{"radarr4k":self.source}})
        virtual=["addons://sources/video/","plugin://example/","videodb://movies/","musicdb://artists/"]
        k.rpc=Mock(side_effect=[{"sources":[{"file":p} for p in virtual]+[{"file":"nfs://host/media/other"}]},{"files":[{"file":"a"}]},{"files":[{"file":"b"}]}])
        try:
            k.verify_clean_sources("VideoLibrary")
            self.assertEqual(k.rpc.call_count,3)
            self.assertEqual({c.args[1]["directory"] for c in k.rpc.call_args_list[1:]},{"nfs://host/media/4k","nfs://host/media/other"})
        finally:
            k.close()

    def test_clean_virtual_only_without_mappings_blocked(self):
        from app import Kodi, DEFAULT
        from unittest.mock import Mock
        k=Kodi(DEFAULT)
        k.rpc=Mock(return_value={"sources":[{"file":"addons://sources/video/"}]})
        try:
            with self.assertRaisesRegex(RuntimeError,"no physical media roots"):
                k.verify_clean_sources("VideoLibrary")
        finally:
            k.close()

    def test_clean_virtual_does_not_bypass_missing_mapping(self):
        from app import Kodi, DEFAULT
        from unittest.mock import Mock
        k=Kodi({**DEFAULT,"sources":{"radarr4k":self.source}})
        k.rpc=Mock(side_effect=[{"sources":[{"file":"addons://sources/video/"}]},{"files":[]}])
        try:
            with self.assertRaisesRegex(RuntimeError,"source unavailable or empty"):
                k.verify_clean_sources("VideoLibrary")
        finally:
            k.close()

    def test_clean_deduplicates_trailing_slashes(self):
        from app import Kodi, DEFAULT
        from unittest.mock import Mock
        k=Kodi({**DEFAULT,"sources":{"radarr4k":self.source}})
        k.rpc=Mock(side_effect=[{"sources":[{"file":"nfs://host/media/4k/"},{"file":"nfs://host/media/4k-other/"}]},{"files":[{"file":"a"}]},{"files":[{"file":"b"}]}])
        try:
            k.verify_clean_sources("VideoLibrary")
            self.assertEqual(k.rpc.call_count,3)
            self.assertEqual({c.args[1]["directory"] for c in k.rpc.call_args_list[1:]},{"nfs://host/media/4k/","nfs://host/media/4k-other/"})
        finally:
            k.close()

    def test_history_lifecycle(self):
        import time
        from app import prune_history
        client=app.test_client()
        headers={"X-Kodi-Arr":"1"}
        auth=("admin","admin")
        old=time.time()-40*86400
        with db() as c:
            ids={}
            for state in ("queued","running","failed","completed"):
                ids[state]=c.execute("INSERT INTO jobs(source,library,kind,directory,expected,state,due,created,finished) VALUES(?,?,?,?,?,?,?,?,?)",("history-test","VideoLibrary","scan","/test","[]",state,old,old,old)).lastrowid
        try:
            d=client.get("/api/queue",auth=auth).json
            active={j["id"] for j in d["jobs"]}
            self.assertTrue({ids["queued"],ids["running"],ids["failed"]}<=active)
            self.assertNotIn(ids["completed"],active)
            self.assertTrue(client.post("/api/jobs/dismiss/"+str(ids["failed"]),json={},headers=headers,auth=auth).json["dismissed"])
            self.assertNotIn(ids["failed"],{j["id"] for j in client.get("/api/queue",auth=auth).json["jobs"]})
            hist={j["id"] for j in client.get("/api/history",auth=auth).json["jobs"]}
            self.assertTrue({ids["failed"],ids["completed"]}<=hist)
            with db() as c:
                prune_history(c,30)
                self.assertIsNone(c.execute("SELECT id FROM jobs WHERE id=?",(ids["completed"],)).fetchone())
                self.assertIsNotNone(c.execute("SELECT id FROM jobs WHERE id=?",(ids["failed"],)).fetchone())
            client.post("/api/history/clear",json={},headers=headers,auth=auth)
            with db() as c:
                self.assertIsNone(c.execute("SELECT id FROM jobs WHERE id=?",(ids["failed"],)).fetchone())
                self.assertEqual(c.execute("SELECT COUNT(*) FROM jobs WHERE id IN (?,?)",(ids["queued"],ids["running"])).fetchone()[0],2)
        finally:
            with db() as c:
                c.execute("DELETE FROM jobs WHERE source='history-test'")


    def test_new_movie_and_deletion_routing(self):
        p={"eventType":"Download","isUpgrade":False,"movie":{"folderPath":"/data/media/4k/Movie"},"movieFile":{"relativePath":"new.mkv"}}
        self.assertEqual(normalize(p,self.source),[("VideoLibrary","scan","nfs://host/media/4k/Movie/",["nfs://host/media/4k/Movie/new.mkv"])])
        self.assertEqual(normalize({**p,"eventType":"ReleaseImport"},self.source),normalize(p,self.source))
        self.assertEqual(normalize({**p,"eventType":"MovieDelete","deletedFiles":True},self.source),[("VideoLibrary","clean","nfs://host/media/4k/Movie/",[])])
        self.assertEqual(normalize({**p,"eventType":"MovieDelete","deletedFiles":False},self.source),[])
        self.assertEqual(normalize({**p,"eventType":"Rename"},self.source)[0][1],"refresh")

    def test_movie_import_falls_back_to_mapped_source(self):
        from app import scan_and_verify
        from unittest.mock import Mock, call
        directory="nfs://host/media/4k/Movie/"
        file=directory+"new.mkv"
        k=Mock()
        k.records.side_effect=[[], [], [{"file":file}]]
        k.rpc.return_value={"files":[{"file":file}]}
        job={"source":"radarr4k","library":"VideoLibrary","kind":"scan","directory":directory}
        scan_and_verify(k,{"sources":{"radarr4k":self.source}},job,[file])
        self.assertEqual(k.operate.call_args_list,[call("VideoLibrary","Scan",directory),call("VideoLibrary","Scan","nfs://host/media/4k/")])

    def test_movie_import_already_indexed_skips_scan(self):
        from app import scan_and_verify
        from unittest.mock import Mock
        directory="nfs://host/media/4k/Movie/"
        file=directory+"new.mkv"
        k=Mock()
        k.records.return_value=[{"file":file}]
        scan_and_verify(k,{"sources":{"radarr4k":self.source}},{"source":"radarr4k","library":"VideoLibrary","kind":"scan","directory":directory},[file])
        k.operate.assert_not_called()

    def test_movie_import_missing_vfs_file_fails_without_root_scan(self):
        from app import scan_and_verify
        from unittest.mock import Mock
        directory="nfs://host/media/4k/Movie/"
        k=Mock()
        k.records.return_value=[]
        k.rpc.return_value={"files":[]}
        with self.assertRaisesRegex(RuntimeError,"not visible through Kodi VFS"):
            scan_and_verify(k,{"sources":{"radarr4k":self.source}},{"source":"radarr4k","library":"VideoLibrary","kind":"scan","directory":directory},[directory+"new.mkv"])
        k.operate.assert_called_once_with("VideoLibrary","Scan",directory)

    def test_upgrade_failure_never_cleans(self):
        from app import process, DEFAULT
        from unittest.mock import Mock, patch, call
        import json
        directory="nfs://host/media/4k/Movie/"
        file=directory+"new.mkv"
        k=Mock()
        k.records.return_value=[]
        k.rpc.return_value={"files":[{"file":file}]}
        job={"id":-1,"source":"radarr4k","library":"VideoLibrary","kind":"refresh","directory":directory,"expected":json.dumps([file]),"snapshot":"[]"}
        with patch("app.Kodi",return_value=k):
            with self.assertRaisesRegex(RuntimeError,"Replacement not indexed"):
                process(job,{**DEFAULT,"sources":{"radarr4k":self.source}})
        self.assertEqual(k.operate.call_args_list,[call("VideoLibrary","Scan",directory),call("VideoLibrary","Scan","nfs://host/media/4k/")])

    def test_movie_delete_only_cleans(self):
        from app import process, DEFAULT
        from unittest.mock import Mock, patch
        directory="nfs://host/media/4k/Movie/"
        k=Mock()
        job={"id":-1,"source":"radarr4k","library":"VideoLibrary","kind":"clean","directory":directory,"expected":"[]","snapshot":"[]"}
        with patch("app.Kodi",return_value=k):
            process(job,{**DEFAULT,"sources":{"radarr4k":self.source}})
        k.operate.assert_called_once_with("VideoLibrary","Clean",directory,"movies")

if __name__=="__main__": unittest.main()
