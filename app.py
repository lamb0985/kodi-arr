import os, json, time, sqlite3, threading, logging, hmac, posixpath, fcntl, sys, re
from urllib.parse import urlsplit
from pathlib import Path
from urllib.parse import quote, unquote
from logging.handlers import RotatingFileHandler
import requests
import websocket
from flask import Flask, request, jsonify, render_template, Response

ROOT = Path(os.environ.get("CONFIG_DIR", "/config"))
ROOT.mkdir(parents=True, exist_ok=True)
(ROOT / "logs").mkdir(exist_ok=True)
DB = ROOT / "queue.db"
SETTINGS = ROOT / "config.json"
AUTH = os.getenv("REQUIRE_AUTH", "True").lower() == "true"
USER = os.getenv("AUTH_USER", "admin")
PASSWORD = os.getenv("AUTH_PSWD", "admin")
DEFAULT = {"kodi_url": "", "kodi_user": "", "kodi_password": "", "notification_url": "",
           "timeout": 600, "debounce": 10, "allow_global_clean": True, "sources": {}}
log = logging.getLogger("kodi-arr")
log.setLevel(logging.INFO)
handler = RotatingFileHandler(ROOT / "logs" / "kodi-arr.log", maxBytes=2000000, backupCount=3)
handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
log.addHandler(handler)
console = logging.StreamHandler(sys.stdout)
console.setFormatter(handler.formatter)
log.addHandler(console)
log.propagate = False
app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024

def config():
    return {**DEFAULT, **(json.loads(SETTINGS.read_text()) if SETTINGS.exists() else {})}

def db():
    c = sqlite3.connect(DB, timeout=30)
    c.row_factory = sqlite3.Row
    return c

def init():
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS jobs (
          id INTEGER PRIMARY KEY, source TEXT NOT NULL, library TEXT NOT NULL,
          kind TEXT NOT NULL, directory TEXT NOT NULL, expected TEXT NOT NULL,
          state TEXT NOT NULL DEFAULT 'queued', attempts INTEGER NOT NULL DEFAULT 0,
          due REAL NOT NULL, created REAL NOT NULL, detail TEXT NOT NULL DEFAULT '',
          snapshot TEXT NOT NULL DEFAULT '[]')""")

@app.before_request
def authenticate():
    if AUTH:
        a = request.authorization
        if not a or not hmac.compare_digest((a.username or "").encode(), USER.encode()) or not hmac.compare_digest((a.password or "").encode(), PASSWORD.encode()):
            return Response("Authentication required", 401, {"WWW-Authenticate": 'Basic realm="kodi-arr"'})
    if request.method in ("POST", "PUT", "DELETE") and not request.path.startswith("/webhook/"):
        if request.headers.get("X-Kodi-Arr") != "1":
            return jsonify(error="Missing application request header"), 403

@app.after_request
def request_log(response):
    # Do not log request bodies, authorization headers or query strings.
    if request.method != "GET" or response.status_code >= 400:
        log.info("HTTP %s %s -> %s", request.method, request.path, response.status_code)
    return response

def translate(path, source):
    if not isinstance(path, str) or not path.startswith("/") or ".." in path.split("/"):
        raise ValueError("Invalid absolute Arr path")
    path = posixpath.normpath(path)
    for old, new in sorted(source["mappings"].items(), key=lambda pair: -len(pair[0])):
        old = old.rstrip("/")
        if path == old or path.startswith(old + "/"):
            tail = path[len(old):].lstrip("/")
            return new.rstrip("/") + ("/" + tail if tail else "")
    raise ValueError("No matching path mapping")

def normalize(payload, source):
    event = str(payload.get("eventType", "")).lower()
    family = source["type"]
    library = "AudioLibrary" if family == "lidarr" else "VideoLibrary"
    if event == "test":
        return []
    if event in ("grab", "health", "healthrestored", "applicationupdate", "movieadded", "seriesadded", "artistadded"):
        return []
    if event not in ("download", "importcomplete", "albumdownload", "rename", "moviedelete", "seriesdelete",
                     "artistdelete", "albumdelete", "moviefiledelete", "episodefiledelete", "trackfiledelete", "trackretag"):
        raise ValueError("Unsupported event: " + event)
    deleting = event.endswith("delete")
    reason = str(payload.get("deleteReason", payload.get("reason", ""))).lower()
    if deleting and (reason == "upgrade" or payload.get("isUpgrade") is True):
        return []
    if deleting and payload.get("deletedFiles") is False:
        return []
    entity = payload.get({"radarr":"movie", "sonarr":"series", "lidarr":"artist"}[family]) or {}
    base = entity.get("folderPath") or entity.get("path")
    album = payload.get("album") or {}
    if family == "lidarr" and album.get("path"):
        base = album["path"]
    objects = []
    for key in ("movieFile", "episodeFile", "trackFile", "movieFiles", "episodeFiles", "trackFiles", "renamedMovieFiles", "renamedEpisodeFiles", "renamedTrackFiles"):
        value = payload.get(key)
        if isinstance(value, dict):
            objects.append(value)
        elif isinstance(value, list):
            objects.extend(x for x in value if isinstance(x, dict))
    paths = []
    for obj in objects:
        p = obj.get("path") or obj.get("newPath")
        if not p and base and obj.get("relativePath"):
            p = posixpath.join(base, obj["relativePath"])
        if p:
            paths.append(p)
    kind = "clean" if deleting else "refresh" if event == "rename" or payload.get("isUpgrade") is True else "scan"
    # Prefer series/movie folder; for music use the actual imported album folders.
    if family != "lidarr" and base:
        groups = {base: paths}
    elif paths:
        groups = {}
        for p in paths:
            groups.setdefault(posixpath.dirname(p), []).append(p)
    elif base:
        groups = {base: []}
    else:
        raise ValueError("Event does not contain a usable media path")
    return [(library, kind, translate(directory, source).rstrip("/") + "/", 
             [] if deleting else [translate(p, source) for p in expected]) for directory, expected in groups.items()]

def enqueue(source, library, kind, directory, expected, delay):
    now = time.time()
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        existing = c.execute("SELECT * FROM jobs WHERE state='queued' AND library=? AND directory=?",
                             (library, directory)).fetchone()
        if existing:
            kinds = {kind, existing["kind"]}
            merged = next(iter(kinds)) if len(kinds) == 1 else "refresh"
            files = sorted(set(json.loads(existing["expected"]) + expected))
            c.execute("UPDATE jobs SET kind=?,expected=?,due=? WHERE id=?",
                      (merged, json.dumps(files), now + delay, existing["id"]))
            return existing["id"]
        return c.execute("INSERT INTO jobs(source,library,kind,directory,expected,due,created) VALUES(?,?,?,?,?,?,?)",
                         (source, library, kind, directory, json.dumps(expected), now+delay, now)).lastrowid

@app.post("/webhook/<source>")
def webhook(source):
    cfg = config()
    s = cfg["sources"].get(source)
    if not s:
        return jsonify(error="Unknown source; configure it in Settings"), 404
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="Expected a JSON object"), 400
    try:
        jobs = normalize(data, s)
        ids = [enqueue(source, *job, cfg["debounce"]) for job in jobs]
    except (ValueError, KeyError, TypeError) as e:
        return jsonify(error=str(e)), 422
    log.info("Webhook %s %s queued=%s", source, data.get("eventType"), ids)
    return jsonify(accepted=True, jobs=ids), 202 if ids else 200

class Kodi:
    def __init__(self, cfg):
        self.cfg = cfg
        self.session = requests.Session()
        self.session.auth = (cfg["kodi_user"], cfg["kodi_password"])
        self.ws = None

    def rpc(self, method, params=None):
        r = self.session.post(self.cfg["kodi_url"], json={"jsonrpc":"2.0","id":1,"method":method,"params":params or {}}, timeout=20)
        r.raise_for_status()
        result = r.json()
        if "error" in result:
            raise RuntimeError(method + " rejected: " + str(result["error"]))
        return result["result"]

    def idle(self):
        keys = ["Library.IsScanning", "Library.IsScanningVideo", "Library.IsScanningMusic"]
        result = self.rpc("XBMC.GetInfoBooleans", {"booleans":keys})
        if not all(key in result for key in keys):
            raise RuntimeError("Kodi scanning status unavailable")
        return not any(result[key] is True or str(result[key]).lower() == "true" for key in keys)

    def connect(self):
        if not self.cfg["notification_url"]:
            raise RuntimeError("Configure Kodi WebSocket notification URL")
        self.ws = websocket.create_connection(self.cfg["notification_url"], timeout=2)
        self.rpc("JSONRPC.Ping")

    def wait_idle(self):
        deadline = time.monotonic() + self.cfg["timeout"]
        while time.monotonic() < deadline:
            if self.idle():
                return
            time.sleep(1)
        raise TimeoutError("Kodi did not become idle")

    def verify_clean_sources(self, library):
        # Check from Kodi itself, so path substitution and remote mounts are honored.
        media = "music" if library == "AudioLibrary" else "video"
        roots = {p for s in self.cfg["sources"].values()
                 if (s["type"] == "lidarr") == (media == "music")
                 for p in s["mappings"].values()}
        try:
            result = self.rpc("Files.GetSources", {"media":media})
            sources = result.get("sources")
            if not isinstance(sources,list) or not sources:
                raise RuntimeError("Kodi returned no configured sources")
            for source in sources:
                path = source.get("file")
                if not isinstance(path,str) or not path:
                    raise RuntimeError("Kodi returned an invalid source path")
                roots.add(path)
        except Exception as e:
            log.warning("Clean blocked: cannot enumerate Kodi %s sources (%s)",media,type(e).__name__)
            raise RuntimeError("Clean blocked: cannot enumerate Kodi "+media+" sources") from e
        for root in sorted(roots):
            # A successful but empty listing could be an unmounted filesystem.
            # Fail closed, even for an intentionally empty root.
            safe = re.sub(r"(://)[^/]*@",r"\1[redacted]@",root)
            try:
                listing = self.rpc("Files.GetDirectory", {"directory":root,"media":"files","limits":{"start":0,"end":1}})
                if not isinstance(listing.get("files"),list) or not listing["files"]:
                    raise RuntimeError("Empty or invalid directory listing")
            except Exception as e:
                log.warning("Clean blocked: source unavailable or empty: %s (%s)",safe,type(e).__name__)
                raise RuntimeError("Clean blocked: source unavailable or empty: "+safe) from e
            log.info("Clean preflight verified source listing: %s",safe)
        log.info("Clean preflight passed: %s %s roots",len(roots),media)

    def operate(self, library, action, directory, content=None):
        self.wait_idle()
        # Drain earlier notifications before submitting this operation.
        self.ws.settimeout(0.1)
        try:
            while True:
                self.ws.recv()
        except websocket.WebSocketTimeoutException:
            pass
        self.ws.settimeout(2)
        params = {"showdialogs":False}
        if directory and (action == "Scan" or library == "VideoLibrary"):
            params["directory"] = directory
        if action == "Clean" and (not directory or library == "AudioLibrary") and not self.cfg["allow_global_clean"]:
            raise RuntimeError("Global cleaning disabled in Settings")
        if action == "Clean":
            self.verify_clean_sources(library)
            self.wait_idle()
            if library == "VideoLibrary" and directory and content:
                params["content"] = content
        log.info("Kodi %s.%s %s", library, action, directory)
        if self.rpc(library + "." + action, params) != "OK":
            raise RuntimeError("Kodi did not acknowledge operation")
        started, deadline = False, time.monotonic() + self.cfg["timeout"]
        while time.monotonic() < deadline:
            try:
                message = json.loads(self.ws.recv())
            except websocket.WebSocketTimeoutException:
                continue
            method = message.get("method")
            if method == library + ".On" + action + "Started":
                started = True
            if started and method == library + ".On" + action + "Finished":
                log.info("Kodi %s completed", method)
                return
        raise TimeoutError("Missing Kodi start/finish notifications; completion not assumed")

    def records(self, library, directory):
        methods = [("GetMovies","movies","movieid"), ("GetEpisodes","episodes","episodeid")] if library == "VideoLibrary" else [("GetSongs","songs","songid")]
        records = []
        for method, key, id_key in methods:
            props = ["file", "playcount", "lastplayed"]
            if library == "VideoLibrary":
                props += ["resume"] + (["season","episode"] if key == "episodes" else ["uniqueid"])
            result = self.rpc(library + "." + method, {"properties":props})
            for item in result.get(key, []):
                if unquote(item.get("file","")).startswith(unquote(directory)):
                    records.append({**item,"id_key":id_key})
        return records

    def restore(self, library, old, new):
        # Only restore unambiguous video identities; never transfer by title alone.
        if library != "VideoLibrary":
            return
        def identity(x):
            if x["id_key"] == "episodeid":
                return ("episode", x.get("season"), x.get("episode"))
            ids = x.get("uniqueid") or {}
            return ("movie", ids.get("tmdb") or ids.get("imdb")) if ids.get("tmdb") or ids.get("imdb") else None
        for item in old:
            ident = identity(item)
            if ident is None:
                continue
            matches = [n for n in new if identity(n) == ident]
            if len(matches) != 1 or sum(identity(o) == ident for o in old) != 1:
                continue
            n = matches[0]
            if n.get("playcount",0) or (n.get("resume") or {}).get("position",0):
                continue
            params = {n["id_key"]:n[n["id_key"]]}
            for prop in ("playcount","resume","lastplayed"):
                if item.get(prop):
                    params[prop] = item[prop]
            if len(params)>1:
                self.rpc("VideoLibrary.SetMovieDetails" if n["id_key"]=="movieid" else "VideoLibrary.SetEpisodeDetails",params)

    def close(self):
        if self.ws:
            self.ws.close()
        self.session.close()

def process(job, cfg):
    k = Kodi(cfg)
    try:
        k.connect()
        directory, library, kind = job["directory"], job["library"], job["kind"]
        expected = json.loads(job["expected"])
        old = json.loads(job["snapshot"])
        if kind == "refresh" and not old:
            old = k.records(library, directory)
            with db() as c:
                c.execute("UPDATE jobs SET snapshot=? WHERE id=?", (json.dumps(old),job["id"]))
        # Scan first so valid replacement is discovered before removing obsolete records.
        if kind in ("scan","refresh"):
            k.operate(library,"Scan",directory)
            if expected:
                found = {unquote(x.get("file","")) for x in k.records(library,directory)}
                missing = [p for p in expected if unquote(p) not in found]
                if missing:
                    raise RuntimeError("Replacement not indexed: " + str(missing))
        if kind in ("clean","refresh"):
            family = cfg["sources"].get(job["source"],{}).get("type")
            content = {"radarr":"movies","sonarr":"tvshows"}.get(family)
            if library == "VideoLibrary" and directory and not content:
                families = {s["type"] for s in cfg["sources"].values() if s["type"] != "lidarr"
                            for root in s["mappings"].values()
                            if directory.rstrip("/") == root.rstrip("/") or directory.startswith(root.rstrip("/")+"/")}
                if len(families) != 1:
                    raise RuntimeError("Cannot determine video content type for targeted clean")
                content = {"radarr":"movies","sonarr":"tvshows"}[families.pop()]
            k.operate(library,"Clean",directory,content)
        if kind == "refresh":
            new = k.records(library,directory)
            k.restore(library,old,new)
            found = {unquote(x.get("file","")) for x in new}
            if any(unquote(p) not in found for p in expected):
                raise RuntimeError("Replacement missing after clean")
        return "Kodi completion notifications received; expected paths checked where supplied"
    finally:
        k.close()

def worker():
    # A process-level lock protects against multiple server processes sharing /config.
    lockfile = open(ROOT / "worker.lock","a")
    try:
        fcntl.flock(lockfile, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log.warning("Queue worker lock already held; this process will not process jobs")
        return
    log.info("Queue worker started; exclusive lock acquired")
    last_status = None
    heartbeat = 0
    with db() as c:
        c.execute("UPDATE jobs SET state='queued',due=? WHERE state='running'", (time.time(),))
    while True:
        try:
            cfg = config()
            configured = bool(cfg["kodi_url"] and cfg["notification_url"])
            if configured != last_status:
                log.info("Worker %s", "ready; waiting for jobs" if configured else "waiting for Kodi configuration in Settings")
                last_status = configured
            if time.monotonic() >= heartbeat:
                with db() as c:
                    counts = dict(c.execute("SELECT state,COUNT(*) FROM jobs GROUP BY state").fetchall())
                log.info("Queue heartbeat: configured=%s queued=%s running=%s completed=%s failed=%s", configured, counts.get("queued",0), counts.get("running",0), counts.get("completed",0), counts.get("failed",0))
                heartbeat = time.monotonic() + 60
            if not configured:
                time.sleep(2)
                continue
            with db() as c:
                c.execute("BEGIN IMMEDIATE")
                row = c.execute("SELECT * FROM jobs WHERE state='queued' AND due<=? ORDER BY id LIMIT 1",(time.time(),)).fetchone()
                if row:
                    c.execute("UPDATE jobs SET state='running',attempts=attempts+1 WHERE id=?",(row["id"],))
            if not row:
                time.sleep(1)
                continue
            try:
                log.info("Job %s started: source=%s action=%s library=%s attempt=%s",row["id"],row["source"],row["kind"],row["library"],row["attempts"]+1)
                detail = process(row,cfg)
                with db() as c:
                    c.execute("UPDATE jobs SET state='completed',detail=? WHERE id=?",(detail,row["id"]))
                log.info("Job %s completed",row["id"])
            except Exception as e:
                detail = str(e)
                log.error("Job %s failed: %s",row["id"],detail)
                with db() as c:
                    c.execute("UPDATE jobs SET state=?,due=?,detail=? WHERE id=?",
                              ("failed" if row["attempts"]>=4 else "queued",time.time()+min(300,15*2**row["attempts"]),detail,row["id"]))
        except Exception:
            log.exception("Worker error")
            time.sleep(5)

@app.get("/")
def home():
    return render_template("index.html")

@app.get("/api/status")
@app.get("/api/queue")
def status():
    with db() as c:
        rows = [dict(r) for r in c.execute("SELECT id,source,library,kind,directory,state,attempts,detail,created FROM jobs ORDER BY id DESC LIMIT 200")]
    cfg = config()
    return jsonify(jobs=rows, configured=bool(cfg["kodi_url"] and cfg["notification_url"]), sources=list(cfg["sources"]))

@app.get("/api/settings")
def get_settings():
    return jsonify(config())

@app.put("/api/settings")
def put_settings():
    cfg = request.get_json(silent=True)
    try:
        if not isinstance(cfg,dict) or set(cfg) != set(DEFAULT):
            raise ValueError("Settings keys must match the supplied template")
        for key, prefix in (("kodi_url",("http://","https://")),("notification_url",("ws://","wss://"))):
            if not isinstance(cfg[key],str):
                raise ValueError("Invalid " + key)
            if cfg[key]:
                u = urlsplit(cfg[key])
                if not cfg[key].startswith(prefix) or not u.hostname or u.username or u.password or u.fragment or u.query:
                    raise ValueError("Invalid " + key + ": use a host URL without embedded credentials")
                if u.port is not None and not 1 <= u.port <= 65535:
                    raise ValueError("Invalid port")
        if not all(isinstance(cfg[k],str) for k in ("kodi_user","kodi_password")):
            raise ValueError("Kodi credentials must be strings")
        if type(cfg["timeout"]) is not int or type(cfg["debounce"]) is not int or not isinstance(cfg["sources"],dict):
            raise ValueError("Invalid settings types")
        if not 10 <= cfg["timeout"] <= 3600 or not 0 <= cfg["debounce"] <= 300 or type(cfg["allow_global_clean"]) is not bool:
            raise ValueError("Invalid timeout, debounce or clean setting")
        for name,s in cfg["sources"].items():
            if not re.fullmatch(r"[A-Za-z0-9_-]+",name) or not isinstance(s,dict) or s["type"] not in ("radarr","sonarr","lidarr") or not isinstance(s["mappings"],dict) or not s["mappings"]:
                raise ValueError("Invalid source")
            for old,new in s["mappings"].items():
                if not isinstance(new,str) or not old.startswith("/") or ".." in old.split("/") or not new.startswith(("nfs://","smb://","/")) or ".." in unquote(new).split("/"):
                    raise ValueError("Invalid mapping")
        tmp = ROOT / ("config-" + str(threading.get_ident()) + ".tmp")
        tmp.write_text(json.dumps(cfg,indent=2))
        tmp.chmod(0o600)
        tmp.replace(SETTINGS)
        log.info("Settings saved: %s Arr sources, global clean=%s", len(cfg["sources"]), cfg["allow_global_clean"])
        return jsonify(saved=True)
    except (ValueError,TypeError,KeyError,AttributeError) as e:
        return jsonify(error=str(e)),400

@app.post("/api/test")
def test_kodi():
    cfg = config()
    draft = request.get_json(silent=True) or {}
    keys = ("kodi_url","notification_url","kodi_user","kodi_password")
    if not isinstance(draft,dict) or any(k not in keys or not isinstance(v,str) for k,v in draft.items()):
        return jsonify(error="Invalid connection settings"),400
    cfg.update(draft)
    try:
        for key,schemes in (("kodi_url",("http","https")),("notification_url",("ws","wss"))):
            u=urlsplit(cfg[key])
            if u.scheme not in schemes or not u.hostname or u.username or u.password or u.query or u.fragment:
                raise ValueError("Enter valid connection URLs without embedded credentials")
            _=u.port
    except ValueError:
        return jsonify(error="Invalid Kodi connection URL"),400
    k = Kodi(cfg)
    log.info("Kodi connection test started")
    try:
        k.connect()
        idle = k.idle()
        log.info("Kodi connection test passed; idle=%s",idle)
        return jsonify(connected=True,idle=idle)
    except Exception as e:
        # Avoid leaking URLs or credentials from connection exceptions.
        log.warning("Kodi connection test failed: %s",type(e).__name__)
        return jsonify(error="Kodi connection failed ("+type(e).__name__+"). Check HTTP/WebSocket URLs, published ports, credentials and remote control settings."),503
    finally:
        k.close()

@app.get("/api/logs")
def logs():
    return Response("\n".join((ROOT/"logs"/"kodi-arr.log").read_text().splitlines()[-500:]),mimetype="text/plain")

@app.post("/api/retry/<int:job_id>")
def retry(job_id):
    with db() as c:
        count=c.execute("UPDATE jobs SET state='queued',attempts=0,due=? WHERE id=? AND state='failed'",(time.time(),job_id)).rowcount
    return jsonify(requeued=bool(count))

@app.post("/api/<media>/<action>")
def manual(media,action):
    if media not in ("video","audio") or action not in ("scan","clean","refresh"):
        return jsonify(error="Unknown operation"),404
    data=request.get_json(silent=True) or {}
    directory=data.get("directory","")
    if not isinstance(directory,str):
        return jsonify(error="Invalid directory"),400
    if directory and not any(directory.rstrip("/").startswith(root.rstrip("/")+"/") or directory.rstrip("/")==root.rstrip("/") for s in config()["sources"].values() for root in s["mappings"].values()):
        return jsonify(error="Directory outside configured mappings"),400
    return jsonify(job=enqueue("manual","VideoLibrary" if media=="video" else "AudioLibrary",action,directory,[],0)),202

init()
if __name__ == "__main__":
    log.info("kodi-arr starting | config=%s | authentication=%s", ROOT, "enabled" if AUTH else "disabled")
    log.info("Persistent queue: %s | log file: %s", DB, ROOT / "logs" / "kodi-arr.log")
    log.info("WebUI and webhook API listening on port 18790")
    threading.Thread(target=worker,daemon=True).start()
    from waitress import serve
    serve(app,host="0.0.0.0",port=18790,threads=8)
