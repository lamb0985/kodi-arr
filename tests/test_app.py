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
        self.assertNotEqual(a,b)
        with db() as c:
            self.assertEqual(c.execute("SELECT kind FROM jobs WHERE id=?",(a,)).fetchone()[0],"scan")
            self.assertEqual(c.execute("SELECT kind FROM jobs WHERE id=?",(b,)).fetchone()[0],"clean")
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

    def target_mock(self, directory, file):
        from unittest.mock import Mock
        k=Mock()
        parent=directory.rstrip("/").rsplit("/",1)[0]+"/"
        def listing(method, params):
            self.assertEqual(method,"Files.GetDirectory")
            self.assertEqual(params["media"],"files")
            if params["directory"] == parent:
                return {"files":[{"file":directory,"filetype":"directory"}]}
            if params["directory"] == file.rsplit("/",1)[0]+"/":
                return {"files":[{"file":file,"filetype":"file"}]}
            if params["directory"] == directory:
                return {"files":[]}
            raise AssertionError("Unexpected listing: "+params["directory"])
        k.rpc.side_effect=listing
        return k

    def test_targeted_import_refreshes_parent_before_scan(self):
        from app import scan_and_verify
        from unittest.mock import call
        for family, library, relative in (("radarr","VideoLibrary","new.mkv"),("sonarr","VideoLibrary","Season 01/new.mkv"),("lidarr","AudioLibrary","new.flac")):
            with self.subTest(family=family):
                directory="nfs://host/media/4k/Title/"
                file=directory+relative
                k=self.target_mock(directory,file)
                k.records.side_effect=[[], [{"file":file}]]
                source={**self.source,"type":family}
                scan_and_verify(k,{"sources":{"arr":source}},{"source":"arr","library":library,"kind":"scan","directory":directory},[file])
                k.operate.assert_called_once_with(library,"Scan",directory)
                self.assertLess(k.method_calls.index(call.rpc("Files.GetDirectory",{"directory":"nfs://host/media/4k/","media":"files"})),k.method_calls.index(call.operate(library,"Scan",directory)))

    def test_movie_import_retries_only_target(self):
        from app import scan_and_verify
        from unittest.mock import call
        directory="nfs://host/media/4k/Movie/"
        file=directory+"new.mkv"
        k=self.target_mock(directory,file)
        k.records.side_effect=[[], [], [{"file":file}]]
        job={"source":"radarr4k","library":"VideoLibrary","kind":"scan","directory":directory}
        scan_and_verify(k,{"sources":{"radarr4k":self.source}},job,[file])
        self.assertEqual(k.operate.call_args_list,[call("VideoLibrary","Scan",directory)]*2)
        self.assertEqual(k.rpc.call_count,4)

    def test_movie_import_already_indexed_skips_scan(self):
        from app import scan_and_verify
        from unittest.mock import Mock
        directory="nfs://host/media/4k/Movie/"
        file=directory+"new.mkv"
        k=self.target_mock(directory,file)
        k.records.return_value=[{"file":file}]
        scan_and_verify(k,{"sources":{"radarr4k":self.source}},{"source":"radarr4k","library":"VideoLibrary","kind":"scan","directory":directory},[file])
        k.operate.assert_not_called()
        self.assertGreater(k.rpc.call_count,0)

    def test_movie_import_missing_directory_fails_before_scan(self):
        from app import scan_and_verify
        from unittest.mock import Mock
        directory="nfs://host/media/4k/Movie/"
        k=Mock()
        k.records.return_value=[]
        k.rpc.return_value={"files":[]}
        with self.assertRaisesRegex(RuntimeError,"Target directory not visible"):
            scan_and_verify(k,{"sources":{"radarr4k":self.source}},{"source":"radarr4k","library":"VideoLibrary","kind":"scan","directory":directory},[directory+"new.mkv"])
        k.operate.assert_not_called()

    def test_movie_import_missing_file_fails_before_scan(self):
        from app import scan_and_verify
        from unittest.mock import Mock
        directory="nfs://host/media/4k/Movie/"
        k=Mock()
        k.records.return_value=[]
        k.rpc.side_effect=[{"files":[{"file":directory,"filetype":"directory"}]},{"files":[]}]
        with self.assertRaisesRegex(RuntimeError,"Media files not visible"):
            scan_and_verify(k,{"sources":{"radarr4k":self.source}},{"source":"radarr4k","library":"VideoLibrary","kind":"scan","directory":directory},[directory+"new.mkv"])
        k.operate.assert_not_called()

    def test_arr_source_root_scan_rejected(self):
        from app import scan_and_verify
        from unittest.mock import Mock
        k=Mock()
        with self.assertRaisesRegex(RuntimeError,"Refusing non-targeted"):
            scan_and_verify(k,{"sources":{"radarr4k":self.source}},{"source":"radarr4k","library":"VideoLibrary","kind":"scan","directory":"nfs://host/media/4k/"},[])
        k.operate.assert_not_called()

    def test_upgrade_failure_never_cleans(self):
        from app import process, DEFAULT
        from unittest.mock import patch, call
        import json
        directory="nfs://host/media/4k/Movie/"
        file=directory+"new.mkv"
        k=self.target_mock(directory,file)
        k.records.return_value=[]
        job={"id":-1,"source":"radarr4k","library":"VideoLibrary","kind":"refresh","directory":directory,"expected":json.dumps([file]),"snapshot":"[]"}
        with patch("app.Kodi",return_value=k):
            with self.assertRaisesRegex(RuntimeError,"Replacement not indexed"):
                process(job,{**DEFAULT,"sources":{"radarr4k":self.source}})
        self.assertEqual(k.operate.call_args_list,[call("VideoLibrary","Scan",directory)]*2)

    def test_manual_scan_unchanged(self):
        from app import scan_and_verify, DEFAULT
        from unittest.mock import Mock
        k=Mock()
        scan_and_verify(k,DEFAULT,{"source":"manual","library":"VideoLibrary","kind":"scan","directory":""},[])
        k.operate.assert_called_once_with("VideoLibrary","Scan","")
        k.rpc.assert_not_called()

    def test_legacy_movie_delete_without_evidence_requires_attention(self):
        from app import process, DEFAULT, NeedsAttention
        from unittest.mock import Mock, patch
        directory="nfs://host/media/4k/Movie/"
        k=Mock()
        k.records.return_value=[]
        job={"id":-1,"source":"radarr4k","library":"VideoLibrary","kind":"clean","directory":directory,"expected":"[]","snapshot":"[]"}
        with patch("app.Kodi",return_value=k):
            with self.assertRaises(NeedsAttention):
                process(job,{**DEFAULT,"sources":{"radarr4k":self.source}})
        k.operate.assert_not_called()

    def test_fractional_retention_and_retry_all(self):
        import time
        from app import DEFAULT, prune_history
        client=app.test_client()
        auth=("admin","admin")
        headers={"X-Kodi-Arr":"1"}
        cfg={**DEFAULT,"history_retention_days":5/1440}
        previous=client.get("/api/settings",auth=auth).json
        ids={}
        try:
            self.assertEqual(client.put("/api/settings",json=cfg,auth=auth,headers=headers).status_code,200)
            self.assertEqual(client.get("/api/settings",auth=auth).json["history_retention_days"],5/1440)
            now=time.time()
            with db() as c:
                for key,state,dismissed,age in (("old","completed",None,600),("new","completed",None,60),("failed","failed",None,600),("dismissed","failed",now-60,60),("running","running",None,600)):
                    ids[key]=c.execute("INSERT INTO jobs(source,library,kind,directory,expected,state,due,created,finished,dismissed,attempts) VALUES(?,?,?,?,?,?,?,?,?,?,?)",("retention-retry-test","VideoLibrary","scan","/test","[]",state,now,now-age,now-age,dismissed,5)).lastrowid
                prune_history(c,5/1440)
                self.assertIsNone(c.execute("SELECT id FROM jobs WHERE id=?",(ids["old"],)).fetchone())
                self.assertIsNotNone(c.execute("SELECT id FROM jobs WHERE id=?",(ids["new"],)).fetchone())
            self.assertEqual(client.post("/api/jobs/retry-all",json={},auth=auth,headers=headers).status_code,200)
            with db() as c:
                self.assertEqual(tuple(c.execute("SELECT state,attempts,finished FROM jobs WHERE id=?",(ids["failed"],)).fetchone()),("queued",0,None))
                self.assertEqual(c.execute("SELECT state FROM jobs WHERE id=?",(ids["dismissed"],)).fetchone()[0],"failed")
                self.assertEqual(c.execute("SELECT state FROM jobs WHERE id=?",(ids["running"],)).fetchone()[0],"running")
        finally:
            with db() as c:
                c.execute("DELETE FROM jobs WHERE source='retention-retry-test'")
            client.put("/api/settings",json=previous,auth=auth,headers=headers)

    def test_arr_webhook_management_identity(self):
        from app import DEFAULT, webhook_payload
        from unittest.mock import patch
        import copy
        for family in ("radarr","sonarr","lidarr"):
            for action, exists in (("webhook-test",True),("webhook-test",False),("configure",True),("configure",False)):
                with self.subTest(family=family,action=action,exists=exists):
                    source={**self.source,"type":family,"arr_url":"http://arr","arr_api_key":"secret","webhook_base":"http://kodi-arr:18790"}
                    url=source["webhook_base"]+"/webhook/"+family
                    trigger="onReleaseImport" if family=="lidarr" else "onDownload"
                    schema={"implementation":"Webhook",trigger:False,"fields":[{"name":"url"},{"name":"username"},{"name":"password"},{"name":"method","selectOptions":[{"name":"POST","value":1}]}]}
                    stored=webhook_payload(schema,family,url)
                    stored["id"]=17
                    stored["fields"][2]["value"]="stored-placeholder"
                    original=copy.deepcopy(stored)
                    calls=[]
                    def request(s,method,path,payload=None):
                        calls.append((method,path,copy.deepcopy(payload)))
                        if path=="/system/status": return {"appName":family}
                        if method=="GET" and path=="/notification": return [stored] if exists else []
                        if path=="/notification/schema": return [schema]
                        if path=="/notification/test":
                            if exists and payload.get("id")!=17:
                                raise RuntimeError("Name: Should be unique")
                            if not exists: self.assertNotIn("id",payload)
                            if action=="webhook-test" and exists: self.assertEqual(payload,original)
                            return None
                        if method=="PUT" and path=="/notification/17":
                            self.assertEqual(payload["id"],17)
                            stored.update(payload)
                            return None
                        if method=="POST" and path=="/notification":
                            self.assertNotIn("id",payload)
                            stored.update(payload)
                            return {"id":17}
                        if method=="GET" and path=="/notification/17": return copy.deepcopy(stored)
                        self.fail("Unexpected API call "+method+" "+path)
                    with patch("app.config",return_value={**DEFAULT,"sources":{family:source}}),patch("app.arr_request",side_effect=request):
                        response=app.test_client().post("/api/arr/"+family+"/"+action,json={},auth=("admin","admin"),headers={"X-Kodi-Arr":"1"})
                    self.assertEqual(response.status_code,200,response.json)
                    if action=="webhook-test":
                        self.assertTrue(response.json["tested"])
                        self.assertEqual(stored,original)
                        self.assertFalse(any(method=="PUT" or (method=="POST" and path!="/notification/test") for method,path,_ in calls))
                        if exists: self.assertNotIn("/notification/schema",[path for _,path,_ in calls])
                    else:
                        self.assertTrue(response.json["verified"])
                        self.assertEqual(response.json["updated"],exists)

    def test_arr_validation_error_and_success_codes(self):
        from app import arr_request
        from unittest.mock import Mock,patch
        source={"type":"radarr","arr_url":"http://arr","arr_api_key":"secret-api-key"}
        response=Mock(status_code=400)
        response.json.return_value=[{"propertyName":"Name","errorMessage":"Should be unique","attemptedValue":"secret-api-key"},{"propertyName":"Password","errorMessage":"secret-password","attemptedValue":"secret-password"}]
        with patch("app.requests.request",return_value=response):
            with self.assertRaises(RuntimeError) as ctx:
                arr_request(source,"POST","/notification/test",{})
            self.assertIn("HTTP 400: Name: Should be unique",str(ctx.exception))
            self.assertNotIn("secret-",str(ctx.exception))
        for status,content,expected in ((200,b"{}",{}),(204,b"",None)):
            response=Mock(status_code=status,content=content)
            response.json.return_value={}
            with patch("app.requests.request",return_value=response):
                self.assertEqual(arr_request(source,"POST","/notification/test",{}),expected)

if __name__=="__main__": unittest.main()
