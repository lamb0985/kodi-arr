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
           "timeout": 600, "debounce": 10, "allow_global_clean": True, "history_retention_days": 30, "sources": {}}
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
        columns={r["name"] for r in c.execute("PRAGMA table_info(jobs)")}
        for name, definition in (("started","REAL"),("finished","REAL"),("duration","REAL"),("dismissed","REAL"),("stop_requested","INTEGER NOT NULL DEFAULT 0"),("scan_done","INTEGER NOT NULL DEFAULT 0")):
            if name not in columns:
                c.execute("ALTER TABLE jobs ADD COLUMN "+name+" "+definition)
        c.execute("CREATE INDEX IF NOT EXISTS jobs_state_id ON jobs(state,id)")
        c.execute("""CREATE TABLE IF NOT EXISTS notices (source TEXT NOT NULL, media TEXT NOT NULL, kind TEXT NOT NULL, detail TEXT NOT NULL, created REAL NOT NULL, PRIMARY KEY(source,media,kind))""")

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

def media_key(payload, source):
    entity = payload.get({"radarr":"movie","sonarr":"series","lidarr":"artist"}[source["type"]]) or {}
    if not isinstance(entity,dict):
        return ""
    path = entity.get("folderPath") or entity.get("path")
    return path.rstrip("/") if isinstance(path,str) and path else ""

def notice(source, key, kind, detail):
    with db() as c:
        c.execute("INSERT INTO notices(source,media,kind,detail,created) VALUES(?,?,?,?,?) ON CONFLICT(source,media,kind) DO UPDATE SET detail=excluded.detail,created=excluded.created",
                  (source,key,kind,detail,time.time()))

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
    if event not in ("download", "importcomplete", "albumdownload", "releaseimport", "rename", "moviedelete", "seriesdelete",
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
            c.execute("UPDATE jobs SET kind=?,expected=?,due=?,scan_done=0 WHERE id=?",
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
    event = str(data.get("eventType","")).lower()
    reason = str(data.get("deleteReason",data.get("reason",""))).lower()
    key = media_key(data,s)
    if event in ("manualinteractionrequired","manualinteraction"):
        detail = str(data.get("message") or data.get("reason") or "Arr requires manual intervention")[:1000]
        notice(source,key or str(data.get("downloadId") or "unknown"),"attention",detail)
        log.warning("Manual interaction required: source=%s",source)
        return jsonify(accepted=True,jobs=[]),200
    if event.endswith("delete") and (reason == "upgrade" or data.get("isUpgrade") is True):
        notice(source,key or "unknown","upgrade","Awaiting replacement import; no cleaning queued")
        log.info("Upgrade deletion deferred: source=%s",source)
        return jsonify(accepted=True,jobs=[]),200
    try:
        jobs = normalize(data, s)
        ids = [enqueue(source, *job, cfg["debounce"]) for job in jobs]
    except (ValueError, KeyError, TypeError) as e:
        return jsonify(error=str(e)), 422
    if ids and key and event in ("download","importcomplete","albumdownload","releaseimport"):
        with db() as c:
            c.execute("DELETE FROM notices WHERE source=? AND media=?",(source,key))
    log.info("Webhook %s %s queued=%s", source, data.get("eventType"), ids)
    return jsonify(accepted=True, jobs=ids), 202 if ids else 200

class MissingCompletion(TimeoutError):
    pass

class JobCancelled(RuntimeError):
    pass

def check_stop(job_id):
    with db() as c:
        row=c.execute("SELECT stop_requested FROM jobs WHERE id=?",(job_id,)).fetchone()
    if row and row["stop_requested"]:
        raise JobCancelled("Stopped at a safe operation boundary")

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
                scheme = urlsplit(path).scheme.lower()
                if scheme in {"addons","plugin","videodb","musicdb"}:
                    log.info("Clean preflight skipping Kodi virtual source (%s)",scheme)
                    continue
                roots.add(path)
        except Exception as e:
            log.warning("Clean blocked: cannot enumerate Kodi %s sources (%s)",media,type(e).__name__)
            raise RuntimeError("Clean blocked: cannot enumerate Kodi "+media+" sources") from e
        if not roots:
            raise RuntimeError("Clean blocked: no physical media roots to verify")
        # Keep one original path per equivalent root, preferring Kodi's
        # directory-style trailing slash when both representations exist.
        # Do not rewrite actual RPC paths or stored mappings.
        unique = {}
        for root in sorted(roots):
            scheme = urlsplit(root).scheme.lower()
            key = root.rstrip("/") or "/" if scheme in ("","nfs","smb","file") else root
            unique[key] = root
        if len(unique) != len(roots):
            log.info("Clean preflight deduplicated %s roots to %s",len(roots),len(unique))
        roots = set(unique.values())
        for root in sorted(roots):
            scheme = urlsplit(root).scheme.lower()
            if scheme and scheme not in {"nfs","smb","file","special","multipath","ftp","ftps","sftp","dav","davs","http","https","upnp"}:
                log.warning("Clean blocked: unsupported media source protocol: %s",scheme)
                raise RuntimeError("Clean blocked: unsupported media source protocol: "+scheme)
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
        started, finished, deadline = False, False, time.monotonic() + self.cfg["timeout"]
        while time.monotonic() < deadline:
            try:
                message = json.loads(self.ws.recv())
            except websocket.WebSocketTimeoutException:
                continue
            method = message.get("method")
            if method == library + ".On" + action + "Started":
                started = True
            if method == library + ".On" + action + "Finished":
                finished = True
                if started:
                    log.info("Kodi %s completed", method)
                    return
        raise MissingCompletion(f"Missing Kodi {library}.{action} notifications (start={started}, finish={finished}); completion not assumed")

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

def missing_paths(k, library, directory, expected):
    found = {unquote(x.get("file", "")) for x in k.records(library, directory)}
    return [p for p in expected if unquote(p) not in found]

def refresh_scan_directory(k, directory, expected):
    # Kodi Exists() can trust a stale cached parent listing. GetDirectory
    # with media=files refreshes ordinary VFS directory cache entries.
    # List only the direct parent and the directories containing expected
    # files; never issue a scan against the parent or walk sibling folders.
    target = directory.rstrip("/")
    parent = target.rsplit("/", 1)[0] + "/" if "/" in target else "/"
    def listing(path):
        result = k.rpc("Files.GetDirectory", {"directory":path,"media":"files"})
        entries = result.get("files")
        if not isinstance(entries, list):
            raise RuntimeError("Invalid Kodi VFS directory listing: " + path)
        return entries
    log.info("Refreshing Kodi parent directory listing: %s", parent)
    entries = listing(parent)
    if not any(unquote(x.get("file","")).rstrip("/") == unquote(target)
               and x.get("filetype") == "directory" for x in entries):
        raise RuntimeError("Target directory not visible through Kodi VFS: " + directory)
    groups = {directory: []}
    for file in expected:
        folder = file.rsplit("/", 1)[0] + "/"
        if not unquote(file).startswith(unquote(directory)):
            raise RuntimeError("Expected file outside targeted directory")
        groups.setdefault(folder, []).append(file)
    for folder, files in groups.items():
        entries = listing(folder)
        visible = {unquote(x.get("file","")) for x in entries}
        missing = [file for file in files if unquote(file) not in visible]
        if missing:
            raise RuntimeError("Media files not visible through Kodi VFS: " + str(missing))
    log.info("Kodi target and expected files visible: %s (%s files)", directory, len(expected))

def scan_and_verify(k, cfg, job, expected):
    directory, library, kind = job["directory"], job["library"], job["kind"]
    source = cfg["sources"].get(job["source"], {})
    family = source.get("type")
    targeted = family in ("radarr","sonarr","lidarr")
    if targeted:
        # Fail closed for malformed webhook jobs; never broaden an Arr scan.
        target = unquote(directory).rstrip("/")
        roots = [unquote(root).rstrip("/") for root in source.get("mappings", {}).values()]
        if not target or not any(target.startswith(root + "/") for root in roots) or target in roots:
            raise RuntimeError("Refusing non-targeted Arr scan: " + directory)
        if kind == "scan" and expected and not missing_paths(k, library, directory, expected):
            log.info("Import already indexed: %s", directory)
            return
        k.wait_idle()
        refresh_scan_directory(k, directory, expected)
    k.operate(library, "Scan", directory)
    if not expected:
        return
    missing = missing_paths(k, library, directory, expected)
    if missing and targeted:
        log.warning("Targeted scan incomplete; refreshing cache and retrying same directory: %s", directory)
        if "id" in dict(job):
            check_stop(job["id"])
        k.wait_idle()
        refresh_scan_directory(k, directory, expected)
        k.operate(library, "Scan", directory)
        missing = missing_paths(k, library, directory, expected)
    if missing:
        label = "New import" if kind == "scan" else "Replacement"
        raise RuntimeError(label + " not indexed: " + str(missing))
    log.info("Expected media paths indexed: %s", directory)

def indexed_paths_verified(k, library, directory, expected):
    """Positive proof only: all expected and indexed files are visible in Kodi VFS.
    Never treat an unavailable directory, unsupported path or incomplete listing as success.
    """
    if not directory or not expected:
        return False
    try:
        records = k.records(library, directory)
        files = {unquote(r["file"]) for r in records}
        if not set(map(unquote,expected)).issubset(files):
            return False
        groups = {}
        for path in [r["file"] for r in records] + list(expected):
            if not unquote(path).startswith(unquote(directory)) or urlsplit(path).scheme not in {"","nfs","smb","file"}:
                return False
            groups.setdefault(path.rsplit("/",1)[0]+"/",set()).add(unquote(path))
        for folder, paths in groups.items():
            listing = k.rpc("Files.GetDirectory",{"directory":folder,"media":"files"})
            entries = listing.get("files")
            if not isinstance(entries,list):
                return False
            visible = {unquote(x["file"]) for x in entries if x.get("filetype")=="file"}
            if not paths.issubset(visible):
                return False
        return True
    except Exception:
        log.info("Could not positively verify indexed media paths for %s",directory)
        return False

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
        check_stop(job["id"])
        family = cfg["sources"].get(job["source"],{}).get("type")
        targeted_refresh = kind == "refresh" and family in ("radarr","sonarr","lidarr") and bool(directory and expected)
        if targeted_refresh:
            target = unquote(directory).rstrip("/")
            roots = [unquote(root).rstrip("/") for root in cfg["sources"][job["source"]].get("mappings",{}).values()]
            if not any(target.startswith(root+"/") for root in roots):
                raise RuntimeError("Refusing non-targeted Arr refresh: "+directory)
        detail = "Kodi completion notifications received; expected paths checked where supplied"
        if kind in ("scan","refresh"):
            # Reuse only a persisted, successful scan of this same unchanged payload.
            if targeted_refresh and dict(job).get("scan_done") and not missing_paths(k,library,directory,expected):
                k.wait_idle()
                refresh_scan_directory(k,directory,expected)
                log.info("Resuming job %s after verified scan",job["id"])
            else:
                scan_and_verify(k, cfg, job, expected)
                with db() as c:
                    c.execute("UPDATE jobs SET scan_done=1 WHERE id=?",(job["id"],))
        if kind in ("clean","refresh"):
            check_stop(job["id"])
            content = {"radarr":"movies","sonarr":"tvshows"}.get(family)
            if library == "VideoLibrary" and directory and not content:
                families = {s["type"] for s in cfg["sources"].values() if s["type"] != "lidarr"
                            for root in s["mappings"].values()
                            if directory.rstrip("/") == root.rstrip("/") or directory.startswith(root.rstrip("/")+"/")}
                if len(families) != 1:
                    raise RuntimeError("Cannot determine video content type for targeted clean")
                content = {"radarr":"movies","sonarr":"tvshows"}[families.pop()]
            # A targeted refresh needs no cleanup when every indexed file is
            # still present and all replacements are confirmed. Never skip an
            # explicit clean or an unverified/manual refresh.
            if targeted_refresh and indexed_paths_verified(k,library,directory,expected):
                log.info("Job %s clean unnecessary: all indexed and replacement paths verified",job["id"])
                detail = "Scan confirmed; clean unnecessary: indexed paths verified"
            else:
                check_stop(job["id"])
                try:
                    k.operate(library,"Clean",directory,content)
                except MissingCompletion:
                    # A targeted video refresh can verify the desired result
                    # even if Kodi does not send both events. Global audio or
                    # manual clean completion cannot be inferred from a folder.
                    if not targeted_refresh or library != "VideoLibrary":
                        raise
                    k.wait_idle()
                    k.verify_clean_sources(library)
                    if not indexed_paths_verified(k,library,directory,expected):
                        raise
                    log.warning("Job %s clean notifications incomplete; targeted library result verified",job["id"])
                    detail = "Targeted library result verified; clean notifications incomplete"
        if kind == "refresh":
            new = k.records(library,directory)
            k.restore(library,old,new)
            found = {unquote(x.get("file","")) for x in new}
            if any(unquote(p) not in found for p in expected):
                raise RuntimeError("Replacement missing after clean")
        return detail
    finally:
        k.close()

def prune_history(c, days):
    if days == 0:
        return 0
    # Legacy jobs have no completion timestamp; keep them for a full retention
    # period after the first migration rather than guessing when they finished.
    cutoff=time.time()-days*86400
    return c.execute("DELETE FROM jobs WHERE (state IN ('completed','cancelled') AND finished IS NOT NULL AND finished<?) OR (state='failed' AND dismissed IS NOT NULL AND dismissed<?)",(cutoff,cutoff)).rowcount

def record_failure(job, detail, duration):
    now=time.time()
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        c.execute("""UPDATE jobs SET state=CASE WHEN stop_requested=1 THEN 'cancelled' ELSE ? END,
                  due=?,detail=?,finished=?,duration=? WHERE id=?""",
                  ("failed" if job["attempts"]>=4 else "queued",now+min(300,15*2**min(job["attempts"],8)),detail,now,duration,job["id"]))
        return c.execute("SELECT state FROM jobs WHERE id=?",(job["id"],)).fetchone()["state"]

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
        c.execute("UPDATE jobs SET state='cancelled',finished=?,detail='Stopped before restart; Kodi operation state unknown' WHERE state='running' AND stop_requested=1",(time.time(),))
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
                    removed=prune_history(c,cfg["history_retention_days"])
                    if removed:
                        log.info("History retention removed %s terminal jobs",removed)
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
                    c.execute("UPDATE jobs SET state='running',attempts=attempts+1,started=?,finished=NULL,duration=NULL WHERE id=?",(time.time(),row["id"]))
            if not row:
                time.sleep(1)
                continue
            try:
                log.info("Job %s started: source=%s action=%s library=%s attempt=%s",row["id"],row["source"],row["kind"],row["library"],row["attempts"]+1)
                attempt_started=time.monotonic()
                detail = process(row,cfg)
                with db() as c:
                    c.execute("UPDATE jobs SET state='completed',detail=?,finished=?,duration=? WHERE id=?",(detail,time.time(),time.monotonic()-attempt_started,row["id"]))
                log.info("Job %s completed",row["id"])
            except Exception as e:
                detail = str(e)
                state=record_failure(row,detail,time.monotonic()-attempt_started)
                if state=="cancelled":
                    log.info("Job %s cancelled: %s",row["id"],detail)
                else:
                    log.error("Job %s %s: %s",row["id"],"failed" if state=="failed" else "awaiting retry",detail)
        except Exception:
            log.exception("Worker error")
            time.sleep(5)

@app.get("/")
def home():
    return render_template("index.html")

JOB_COLUMNS="id,source,library,kind,directory,state,attempts,detail,created,started,finished,duration,dismissed,due,stop_requested"
ACTIVE="state IN ('queued','running') OR (state='failed' AND dismissed IS NULL)"
HISTORY="state IN ('completed','failed','cancelled')"

@app.get("/api/status")
@app.get("/api/queue")
def status():
    with db() as c:
        rows=[dict(r) for r in c.execute("SELECT "+JOB_COLUMNS+" FROM jobs WHERE "+ACTIVE+" ORDER BY CASE state WHEN 'running' THEN 0 WHEN 'queued' THEN 1 ELSE 2 END,id")]
        counts={k:0 for k in ("queued","running","retrying","failed","completed","dismissed","history_failed","cancelled")}
        for r in c.execute("SELECT state,attempts,dismissed,COUNT(*) AS n FROM jobs GROUP BY state,attempts,dismissed IS NULL"):
            state=r["state"]
            if state=="queued" and r["attempts"]:
                state="retrying"
            if state=="failed":
                counts["history_failed"]+=r["n"]
                if r["dismissed"] is not None:
                    state="dismissed"
            counts[state]=counts.get(state,0)+r["n"]
        notices=[dict(r) for r in c.execute("SELECT * FROM notices ORDER BY created DESC LIMIT 200")]
    cfg=config()
    return jsonify(jobs=rows,counts=counts,notices=notices,configured=bool(cfg["kodi_url"] and cfg["notification_url"]),sources=list(cfg["sources"]))

@app.get("/api/history")
def history():
    try:
        page=max(1,int(request.args.get("page","1")))
    except ValueError:
        return jsonify(error="Invalid page"),400
    with db() as c:
        total=c.execute("SELECT COUNT(*) FROM jobs WHERE "+HISTORY).fetchone()[0]
        rows=[dict(r) for r in c.execute("SELECT "+JOB_COLUMNS+" FROM jobs WHERE "+HISTORY+" ORDER BY COALESCE(finished,created) DESC,id DESC LIMIT 100 OFFSET ?",((page-1)*100,))]
    return jsonify(jobs=rows,total=total,page=page,page_size=100)

@app.post("/api/jobs/cancel/<int:job_id>")
def cancel_job(job_id):
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        cancelled=c.execute("UPDATE jobs SET state='cancelled',finished=?,detail='Cancelled before execution or retry' WHERE id=? AND state='queued'",(time.time(),job_id)).rowcount
        stopping=c.execute("UPDATE jobs SET stop_requested=1 WHERE id=? AND state='running' AND stop_requested=0",(job_id,)).rowcount
    log.info("Cancel job %s: cancelled=%s stopping=%s",job_id,cancelled,stopping)
    return jsonify(cancelled=cancelled,stopping=stopping)

@app.post("/api/jobs/clear")
def clear_queue():
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        now=time.time()
        cancelled=c.execute("UPDATE jobs SET state='cancelled',finished=?,detail='Cancelled by Clear Queue' WHERE state='queued'",(now,)).rowcount
        dismissed=c.execute("UPDATE jobs SET dismissed=? WHERE state='failed' AND dismissed IS NULL",(now,)).rowcount
        stopping=c.execute("UPDATE jobs SET stop_requested=1 WHERE state='running' AND stop_requested=0").rowcount
    log.info("Clear Queue: cancelled=%s dismissed=%s stopping=%s",cancelled,dismissed,stopping)
    return jsonify(cancelled=cancelled,dismissed=dismissed,stopping=stopping)

@app.post("/api/jobs/dismiss/<int:job_id>")
def dismiss_job(job_id):
    with db() as c:
        n=c.execute("UPDATE jobs SET dismissed=? WHERE id=? AND state='failed' AND dismissed IS NULL",(time.time(),job_id)).rowcount
    log.info("Dismissed failed job %s: %s",job_id,bool(n))
    return jsonify(dismissed=bool(n))

@app.post("/api/jobs/retry-all")
def retry_all():
    with db() as c:
        n=c.execute("UPDATE jobs SET state='queued',attempts=0,due=?,dismissed=NULL,finished=NULL,duration=NULL,started=NULL,stop_requested=0,scan_done=0 WHERE state='failed' AND dismissed IS NULL",(time.time(),)).rowcount
    log.info("Requeued %s unresolved failed jobs",n)
    return jsonify(requeued=n)

@app.post("/api/jobs/dismiss-all")
def dismiss_all():
    with db() as c:
        n=c.execute("UPDATE jobs SET dismissed=? WHERE state='failed' AND dismissed IS NULL",(time.time(),)).rowcount
    log.info("Dismissed %s failed jobs",n)
    return jsonify(dismissed=n)

@app.post("/api/history/clear")
def clear_history():
    with db() as c:
        n=c.execute("DELETE FROM jobs WHERE state IN ('completed','cancelled') OR (state='failed' AND dismissed IS NOT NULL)").rowcount
    log.info("Cleared %s history records",n)
    return jsonify(removed=n)

@app.get("/api/settings")
def get_settings():
    return jsonify(config())

@app.put("/api/settings")
def put_settings():
    cfg = request.get_json(silent=True)
    try:
        if isinstance(cfg,dict) and "history_retention_days" not in cfg:
            cfg["history_retention_days"]=config()["history_retention_days"]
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
        if type(cfg["history_retention_days"]) not in (int,float) or not 0 <= cfg["history_retention_days"] <= 3650:
            raise ValueError("History retention must be 0–3650 days, including fractional days (0 keeps history indefinitely)")
        for name,s in cfg["sources"].items():
            if not re.fullmatch(r"[A-Za-z0-9_-]+",name) or not isinstance(s,dict) or s["type"] not in ("radarr","sonarr","lidarr") or not isinstance(s["mappings"],dict) or not s["mappings"]:
                raise ValueError("Invalid source")
            if not isinstance(s.get("arr_url",""),str) or not isinstance(s.get("arr_api_key",""),str) or not isinstance(s.get("webhook_base",""),str):
                raise ValueError("Invalid Arr connection fields")
            for url in (s.get("arr_url",""),s.get("webhook_base","")):
                if url:
                    checked_url(url)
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


# Arr provisioning is explicit and operates only on a saved source.
def checked_url(value):
    u=urlsplit(value)
    if u.scheme not in ("http","https") or not u.hostname or u.username or u.password or u.query or u.fragment:
        raise ValueError("Enter an HTTP(S) URL without embedded credentials, query or fragment")
    _=u.port
    return value.rstrip("/")

def arr_validation_details(response):
    # Never echo arbitrary upstream strings, attempted values, URLs, headers
    # or credentials. Recognize known validation messages and field names.
    try:
        body=response.json()
    except (ValueError, TypeError):
        return ""
    if not isinstance(body,list):
        return ""
    known={"should be unique":"Should be unique",
           "must not be empty":"Must not be empty",
           "must not be null":"Must not be null",
           "unable to send test message":"Unable to send test message",
           "invalid url":"Invalid URL"}
    result=[]
    for item in body[:10]:
        if not isinstance(item,dict):
            continue
        field=item.get("propertyName")
        if not isinstance(field,str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.\[\]]{0,79}",field):
            field="Notification"
        # Do not echo arbitrary field names supplied by the upstream server.
        if field.lower() not in ("name","url","username","password","method","fields","implementation","configcontract","enable"):
            field="Notification"
        msg=item.get("errorMessage")
        msg=known.get(msg.lower().strip().rstrip(".") if isinstance(msg,str) else "", "Validation failed")
        result.append(field+": "+msg)
    return "; ".join(dict.fromkeys(result))

def arr_request(source, method, path, payload=None):
    base=checked_url(source.get("arr_url",""))
    key=source.get("arr_api_key","")
    if not key:
        raise ValueError("Arr API key required")
    version="v1" if source["type"]=="lidarr" else "v3"
    response=requests.request(method,base+"/api/"+version+path,headers={"X-Api-Key":key},json=payload,timeout=20,allow_redirects=False)
    if not 200 <= response.status_code < 300:
        detail=arr_validation_details(response)
        raise RuntimeError("Arr API "+method+" "+path+" returned HTTP "+str(response.status_code)+(": "+detail if detail else ""))
    return response.json() if response.content else None

TRIGGERS={"onDownload","onReleaseImport","onUpgrade","onRename","onMovieDelete","onMovieFileDelete","onMovieFileDeleteForUpgrade",
          "onSeriesDelete","onEpisodeFileDelete","onEpisodeFileDeleteForUpgrade","onArtistDelete","onAlbumDelete",
          "onTrackFileDelete","onTrackFileDeleteForUpgrade","onManualInteractionRequired"}

def webhook_payload(schema,name,url,full=True):
    import copy
    p=copy.deepcopy(schema)
    p.pop("id",None)
    p["name"]="kodi-arr: "+name
    fields={str(x.get("name","")).lower():x for x in p.get("fields",[])}
    if "url" not in fields:
        raise ValueError("Arr webhook schema has no URL field")
    fields["url"]["value"]=url
    if "method" in fields:
        options=fields["method"].get("selectOptions") or []
        post=next((x for x in options if str(x.get("name","")).lower()=="post"),None)
        if post is not None:
            fields["method"]["value"]=post["value"]
        elif str(fields["method"].get("value","")).lower()!="post":
            raise ValueError("Cannot verify POST method from Arr schema")
    if AUTH and not {"username","password"} <= fields.keys():
        raise ValueError("Arr webhook schema does not support Basic Auth")
    for field,value in (("username",USER if AUTH else ""),("password",PASSWORD if AUTH else "")):
        if field in fields:
            fields[field]["value"]=value
    desired=TRIGGERS if full else {"onDownload","onReleaseImport"}
    keys={k for k in p if k.startswith("on") and len(k)>2 and k[2].isupper()}
    keys.update("on"+k[len("supportsOn"):] for k in p if k.startswith("supportsOn"))
    for k in keys:
        p[k]=k in desired and p.get("supportsOn"+k[2:],True) is not False
    if not any(p.get(k) is True for k in ("onDownload","onReleaseImport")):
        raise ValueError("Arr schema does not advertise a supported import trigger")
    p["enable"]=True
    return p

def webhook_matches(items,name,url):
    matches=[]
    for item in items:
        if str(item.get("implementation","")).lower()!="webhook":
            continue
        old=next((x.get("value") for x in item.get("fields",[]) if str(x.get("name","")).lower()=="url"),None)
        if old==url or item.get("name")=="kodi-arr: "+name:
            matches.append(item)
    if len(matches)>1:
        raise ValueError("Multiple matching webhook connections; resolve duplicates in Arr first")
    return matches[0] if matches else None

@app.post("/api/arr/test-draft")
def arr_test_draft():
    data=request.get_json(silent=True) or {}
    try:
        if not isinstance(data,dict) or data.get("type") not in ("radarr","sonarr","lidarr"):
            raise ValueError("Invalid Arr application type")
        if not all(isinstance(data.get(k),str) for k in ("arr_url","arr_api_key")):
            raise ValueError("Enter Arr URL and API key")
        status=arr_request(data,"GET","/system/status")
        if str(status.get("appName","")).lower()!=data["type"]:
            raise ValueError("Arr application type does not match")
        return jsonify(connected=True,application=status.get("appName"),version=status.get("version"))
    except (ValueError,RuntimeError,KeyError,TypeError,requests.RequestException):
        return jsonify(error="API test failed: check URL, application type, API key and connectivity"),400

@app.post("/api/arr/<source>/<action>")
def arr_manage(source,action):
    s=config()["sources"].get(source)
    if not s:
        return jsonify(error="Save the Arr instance first"),404
    try:
        status=arr_request(s,"GET","/system/status")
        if str(status.get("appName","")).lower()!=s["type"]:
            raise ValueError("Arr application type could not be verified")
        if action in ("test","roots"):
            roots=arr_request(s,"GET","/rootfolder")
            return jsonify(connected=True,roots=[x.get("path") for x in roots if x.get("path")])
        url=checked_url(s.get("webhook_base",""))+"/webhook/"+source
        items=arr_request(s,"GET","/notification")
        existing=webhook_matches(items,source,url)
        if action=="status":
            return jsonify(configured=bool(existing),id=existing.get("id") if existing else None)
        if action=="remove":
            if not existing:
                return jsonify(removed=False)
            arr_request(s,"DELETE","/notification/"+str(int(existing["id"])))
            return jsonify(removed=True)
        if action not in ("configure","webhook-test"):
            return jsonify(error="Unknown action"),404
        if action=="webhook-test" and existing:
            saved_id=int(existing["id"])
            saved=arr_request(s,"GET","/notification/"+str(saved_id))
            if not isinstance(saved,dict) or saved.get("id")!=saved_id:
                raise RuntimeError("Existing webhook ID could not be verified")
            arr_request(s,"POST","/notification/test",saved)
            log.info("Arr saved webhook test passed: source=%s id=%s",source,saved_id)
            return jsonify(tested=True,existing=True,id=saved_id)
        schemas=arr_request(s,"GET","/notification/schema")
        schema=next((x for x in schemas if str(x.get("implementation","")).lower()=="webhook"),None)
        if not schema:
            raise ValueError("No Webhook implementation returned by Arr")
        full=(request.get_json(silent=True) or {}).get("full",True) is True
        payload=webhook_payload(schema,source,url,full)
        if existing:
            payload["id"]=int(existing["id"])
        arr_request(s,"POST","/notification/test",payload)
        if action=="webhook-test":
            log.info("Arr unsaved webhook test passed: source=%s",source)
            return jsonify(tested=True,existing=False)
        if existing:
            arr_request(s,"PUT","/notification/"+str(int(existing["id"])),payload)
            saved_id=existing["id"]
        else:
            created=arr_request(s,"POST","/notification",payload)
            saved_id=created.get("id") if isinstance(created,dict) else None
        if saved_id is None:
            match=webhook_matches(arr_request(s,"GET","/notification"),source,url)
            if not match:
                raise RuntimeError("Webhook submitted but not found on readback")
            saved_id=match["id"]
        saved=arr_request(s,"GET","/notification/"+str(int(saved_id)))
        expected={k:v for k,v in payload.items() if k.startswith("on") and isinstance(v,bool)}
        mismatch=[k for k,v in expected.items() if saved.get(k,False) is not v]
        if saved.get("enable") is False:
            mismatch.append("enable")
        if mismatch:
            raise RuntimeError("Webhook saved but verification failed: "+", ".join(sorted(mismatch)))
        actual_url=next((x.get("value") for x in saved.get("fields",[]) if str(x.get("name","")).lower()=="url"),None)
        if actual_url!=url:
            raise RuntimeError("Webhook saved but URL verification failed")
        log.info("Arr webhook configured: source=%s full=%s",source,full)
        return jsonify(configured=True,verified=True,updated=bool(existing),triggers=[k for k,v in expected.items() if v])
    except (ValueError,RuntimeError,KeyError,TypeError,requests.RequestException) as e:
        detail=str(e) if isinstance(e,(ValueError,RuntimeError)) else "Arr request failed; check URL, key and connectivity"
        log.warning("Arr management failed: source=%s action=%s type=%s detail=%s",source,action,type(e).__name__,detail)
        return jsonify(error=detail),400

@app.post("/api/notices/dismiss")
def dismiss_notice():
    data=request.get_json(silent=True) or {}
    with db() as c:
        c.execute("DELETE FROM notices WHERE source=? AND media=? AND kind=?",(data.get("source"),data.get("media"),data.get("kind")))
    return jsonify(dismissed=True)

@app.get("/api/logs")
def logs():
    return Response("\n".join((ROOT/"logs"/"kodi-arr.log").read_text().splitlines()[-500:]),mimetype="text/plain")

@app.post("/api/retry/<int:job_id>")
def retry(job_id):
    with db() as c:
        count=c.execute("UPDATE jobs SET state='queued',attempts=0,due=?,dismissed=NULL,finished=NULL,duration=NULL,started=NULL,stop_requested=0,scan_done=0 WHERE id=? AND state='failed'",(time.time(),job_id)).rowcount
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
