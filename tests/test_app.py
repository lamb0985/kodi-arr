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

if __name__=="__main__": unittest.main()
