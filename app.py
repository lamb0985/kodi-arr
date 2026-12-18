import os, json, time, sqlite3, threading, logging, hmac, posixpath, fcntl, sys, re, hashlib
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
def build_revision():
    try:
        return Path(__file__).with_name("build-revision").read_text().strip() or "unknown"
    except OSError:
        return "unknown"

BUILD_REVISION = build_revision()
DEFAULT = {"kodi_url": "", "kodi_user": "", "kodi_password": "", "notification_url": "",
           "timeout": 600, "rpc_timeout": 60, "debounce": 10, "allow_global_clean": True, "history_retention_days": 30, "sources": {}}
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
        for name, definition in (("started","REAL"),("finished","REAL"),("duration","REAL"),("dismissed","REAL"),("stop_requested","INTEGER NOT NULL DEFAULT 0"),("scan_done","INTEGER NOT NULL DEFAULT 0"),("phase","TEXT NOT NULL DEFAULT 'pending'"),("intent","TEXT NOT NULL DEFAULT '{}'"),("snapshot_saved","INTEGER NOT NULL DEFAULT 0"),("last_error","TEXT NOT NULL DEFAULT ''"),("event_key","TEXT NOT NULL DEFAULT ''")):
            if name not in columns:
                c.execute("ALTER TABLE jobs ADD COLUMN "+name+" "+definition)
        c.execute("UPDATE jobs SET snapshot_saved=1 WHERE snapshot!='[]' AND snapshot_saved=0")
        c.execute("CREATE INDEX IF NOT EXISTS jobs_state_id ON jobs(state,id)")
        c.execute("""CREATE TABLE IF NOT EXISTS notices (source TEXT NOT NULL, media TEXT NOT NULL, kind TEXT NOT NULL, detail TEXT NOT NULL, created REAL NOT NULL, PRIMARY KEY(source,media,kind))""")
        notice_columns={r["name"] for r in c.execute("PRAGMA table_info(notices)")}
        for name in ("scope","pending_jobs"):
            if name not in notice_columns:
                default="{}" if name=="scope" else "[]"
                c.execute("ALTER TABLE notices ADD COLUMN "+name+" TEXT NOT NULL DEFAULT '"+default+"'")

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

def notice_scope(payload,source):
    """Use Arr identities rather than an entire series/artist as a key."""
    family=source["type"]
    base=media_key(payload,source)
    def ids(key,plural):
        objects=[payload.get(key),*(payload.get(plural) or [])] if isinstance(payload.get(plural),list) else [payload.get(key)]
        values={str(x["id"]) for x in objects if isinstance(x,dict) and x.get("id")}
        for field in (key+"File",key+"Files"):
            obj=payload.get(field)
            for entry in (obj if isinstance(obj,list) else [obj]):
                if isinstance(entry,dict) and isinstance(entry.get(key+"Ids"),list):
                    values.update(str(v) for v in entry[key+"Ids"] if isinstance(v,(int,str)) and v)
        return sorted(values)
    album=payload.get("album") or {}
    album_ids=set(ids("album","albums"))
    if isinstance(album,dict) and album.get("mbId"):
        album_ids.add("mb:"+str(album["mbId"]).lower())
    for item in (payload["albums"] if isinstance(payload.get("albums"),list) else []):
        if isinstance(item,dict) and item.get("mbId"):
            album_ids.add("mb:"+str(item["mbId"]).lower())
    try:
        old=event_intent(payload,source,"","")["old"]
    except (ValueError,KeyError,TypeError,AttributeError):
        old=[]
    return {"family":family,"base":base,"download":str(payload.get("downloadId") or "").lower(),
            "episodes":ids("episode","episodes"),"albums":sorted(album_ids),"tracks":ids("track","tracks"),
            "old":sorted(path_key(x) for x in old)}

def scope_matches(kind,notice_scope_value,import_scope):
    a,b=notice_scope_value,import_scope
    if not a or not b or a.get("family")!=b.get("family"):
        return False
    if a.get("base") and b.get("base") and a["base"]!=b["base"]:
        return False
    if kind=="attention":
        return bool(a.get("download") and a["download"]==b.get("download"))
    if kind!="upgrade":
        return False
    if a.get("old") and b.get("old"):
        return set(a["old"]).issubset(b["old"])
    family=a["family"]
    if family=="radarr":
        return bool(a.get("base") and a["base"]==b.get("base"))
    if family=="sonarr":
        return bool(a.get("episodes") and set(a["episodes"]).issubset(b.get("episodes",[])))
    if family=="lidarr":
        # Prefer exact track IDs when present; an album ID alone cannot
        # establish that an individual pending track has been replaced.
        if a.get("tracks"):
            return set(a["tracks"]).issubset(b.get("tracks",[]))
        for prefix in ("mb:",""):
            left={x for x in a.get("albums",[]) if x.startswith("mb:")==bool(prefix)}
            right={x for x in b.get("albums",[]) if x.startswith("mb:")==bool(prefix)}
            if left and right:
                return left.issubset(right)
        return False
    return False

def notice(source,key,kind,detail,scope=None):
    scope=scope or {}
    if scope:
        # A single series or artist can have multiple independent issues.
        # Keep the base readable but distinguish actual event identities.
        identity={k:v for k,v in scope.items() if v}
        key=(key or "unknown")+" #"+hashlib.sha256(json.dumps(identity,sort_keys=True).encode()).hexdigest()[:16]
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        c.execute("""INSERT INTO notices(source,media,kind,detail,created,scope,pending_jobs)
                     VALUES(?,?,?,?,?,?, '[]') ON CONFLICT(source,media,kind)
                     DO UPDATE SET detail=excluded.detail,created=excluded.created,scope=excluded.scope,pending_jobs='[]'""",
                  (source,key,kind,detail,time.time(),json.dumps(scope,sort_keys=True)))
        # Upgrade deletion notifications can arrive after the import webhook.
        # Bind to already queued/running jobs only on matching event evidence.
        if scope and kind in ("upgrade","attention"):
            groups={}
            for row in c.execute("SELECT id,event_key,intent,state,kind,created FROM jobs WHERE source=? AND event_key!='' AND state IN ('queued','running','failed')",(source,)):
                intent=json.loads(row["intent"])
                if (kind!="upgrade" or row["kind"]=="refresh") and scope_matches(kind,scope,intent.get("notice_scope",{})):
                    groups.setdefault(row["event_key"],[]).append([row["id"],row["created"]])
            if len(groups)==1:
                c.execute("UPDATE notices SET pending_jobs=? WHERE source=? AND media=? AND kind=?",
                          (json.dumps(next(iter(groups.values()))),source,key,kind))

def link_import_notices(c,source,scope,ids):
    if not ids:
        return
    jobs=[c.execute("SELECT id,created,kind FROM jobs WHERE id=?",(i,)).fetchone() for i in sorted(set(ids))]
    if any(j is None for j in jobs):
        raise RuntimeError("Cannot link notice to missing job")
    for row in c.execute("SELECT * FROM notices WHERE source=? AND kind IN ('upgrade','attention')",(source,)).fetchall():
        if row["kind"]=="upgrade" and any(j["kind"]!="refresh" for j in jobs):
            continue
        prior=json.loads(row["scope"])
        if scope_matches(row["kind"],prior,scope) or (
            not prior and row["kind"]=="attention" and scope.get("download") and row["media"].lower()==scope["download"]):
            c.execute("UPDATE notices SET pending_jobs=? WHERE source=? AND media=? AND kind=? AND created=?",
                      (json.dumps([[j["id"],j["created"]] for j in jobs]),source,row["media"],row["kind"],row["created"]))

def resolve_linked_notices(c,job):
    removed=0
    token=[job["id"],job["created"]]
    for row in c.execute("SELECT * FROM notices WHERE source=? AND pending_jobs!='[]'",(job["source"],)).fetchall():
        ids=json.loads(row["pending_jobs"])
        if token not in ids:
            continue
        remaining=[x for x in ids if x!=token]
        key=(row["source"],row["media"],row["kind"],row["created"])
        if remaining:
            c.execute("UPDATE notices SET pending_jobs=? WHERE source=? AND media=? AND kind=? AND created=?",
                      (json.dumps(remaining),*key))
        else:
            removed+=c.execute("DELETE FROM notices WHERE source=? AND media=? AND kind=? AND created=?",key).rowcount
    return removed

def resolve_legacy_notices(c,cfg,source=None):
    """Older notices have only a source and directory, not an episode/album ID.
    Only clear a directory-level upgrade after one matching verified refresh
    and no other unresolved jobs in that exact directory.
    """
    query="SELECT * FROM notices WHERE scope='{}' AND pending_jobs='[]' AND kind='upgrade'"
    rows=c.execute(query+(" AND source=?" if source else ""), (source,) if source else ()).fetchall()
    removed=0
    for n in rows:
        s=cfg["sources"].get(n["source"])
        if not s:
            continue
        try:
            target=path_key(translate(n["media"],s))
        except (ValueError,TypeError,KeyError):
            continue
        matches=[j for j in c.execute("SELECT * FROM jobs WHERE source=? AND kind IN ('scan','refresh','clean')",(n["source"],)) if path_key(j["directory"])==target]
        if any(j["state"] in ("queued","running","failed") and j["dismissed"] is None for j in matches):
            continue
        done=[j for j in matches if j["state"]=="completed" and j["kind"]=="refresh" and j["scan_done"] and j["phase"]=="done" and j["finished"] is not None and j["created"]>=n["created"] and json.loads(j["expected"])]
        if len(done)==1:
            removed+=c.execute("DELETE FROM notices WHERE source=? AND media=? AND kind=? AND created=?",
                               (n["source"],n["media"],n["kind"],n["created"])).rowcount
    return removed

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
    if event in ("grab", "health", "healthrestored", "applicationupdate", "movieadded", "movieadd", "seriesadded", "seriesadd", "artistadded", "artistadd", "downloadfailure", "importfailure"):
        return []
    if event not in ("download", "importcomplete", "albumdownload", "releaseimport", "rename", "moviedelete", "seriesdelete",
                     "artistdelete", "albumdelete", "moviefiledelete", "episodefiledelete", "trackfiledelete", "trackretag", "retag"):
        raise ValueError("Unsupported event: " + event)
    deleting = event.endswith("delete")
    reason = str(payload.get("deleteReason", payload.get("reason", ""))).lower()
    if deleting and (reason == "upgrade" or payload.get("isUpgrade") is True):
        return []
    if deleting and payload.get("deletedFiles") is False:
        return []
    if event in ("moviedelete","seriesdelete","artistdelete","albumdelete") and payload.get("deletedFiles") is not True:
        raise ValueError("Whole-item deletion missing affirmative deletedFiles flag")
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

def path_key(value):
    # Decode once for Kodi URI comparison, but reject traversal, query/fragment
    # syntax and encoded separators before treating a path as a removal target.
    return unquote(value).rstrip("/")

def within(path, root):
    return path_key(path).startswith(path_key(root)+"/")

def safe_media_path(path):
    if not isinstance(path,str) or not path or any(c in path for c in ("\x00","\r","\n")):
        return False
    try:
        u=urlsplit(path)
        if u.scheme not in ("nfs","smb","file","") or u.username or u.password:
            return False
        if u.scheme in ("nfs","smb") and not u.hostname:
            return False
        if not u.scheme and not path.startswith("/"):
            return False
        decoded=unquote(path)
        return not any(p in (".","..") for p in decoded.split("/")) and not re.search(r"%2f|%5c",path,re.I)
    except ValueError:
        return False

def event_intent(payload, source, directory, kind):
    """Retain upstream evidence; never infer a file deletion from a title alone."""
    event=str(payload.get("eventType","")).lower()
    family=source["type"]
    entity=payload.get({"radarr":"movie","sonarr":"series","lidarr":"artist"}[family]) or {}
    base=entity.get("folderPath") or entity.get("path")
    old=[]
    def add(obj, previous=False):
        if not isinstance(obj,dict):
            raise ValueError("Invalid old file object")
        p=obj.get("previousPath" if previous else "path")
        relative=obj.get("previousRelativePath" if previous else "relativePath")
        if not p and base and relative:
            p=posixpath.join(base,relative)
        if p:
            translated=translate(p,source)
            if not safe_media_path(translated):
                raise ValueError("Unsafe obsolete path")
            old.append(translated)
    deleted=payload.get("deletedFiles")
    if isinstance(deleted,list):
        for obj in deleted:
            add(obj)
    for key in ("renamedMovieFiles","renamedEpisodeFiles","renamedTrackFiles"):
        for obj in payload.get(key) or []:
            add(obj,True)
    if event.endswith("filedelete"):
        for key in ("movieFile","episodeFile","trackFile"):
            if payload.get(key):
                add(payload[key])
    # AlbumDelete has artist but no album path in upstream Lidarr. Use MBID
    # to distinguish albums, never treat the entire artist as deleted.
    album=payload.get("album") or {}
    identity={k:entity[k] for k in ("id","tmdbId","tvdbId","imdbId","mbId") if k in entity}
    return {"event":event,"entity":identity,"album_mbid":album.get("mbId",""),
            "old":sorted(set(old)),"whole":event in ("moviedelete","seriesdelete","artistdelete") and deleted is True,
            "album_delete":event=="albumdelete" and deleted is True}

def enqueue(source,library,kind,directory,expected,delay,intent=None,event_key=""):
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        return enqueue_in(c,source,library,kind,directory,expected,delay,intent,event_key)

def enqueue_in(c,source,library,kind,directory,expected,delay,intent=None,event_key=""):
    now=time.time()
    intent=intent or {}
    if event_key:
        duplicate=c.execute("SELECT id FROM jobs WHERE source=? AND event_key=? AND directory=? AND state IN ('queued','running')",(source,event_key,directory)).fetchone()
        if duplicate:
            return duplicate["id"]
    # Merge only compatible untouched imports from the same instance and
    # entity. Never union a delete with an import or overwrite old evidence.
    existing=None
    if kind=="scan" and not event_key:
        existing=c.execute("SELECT * FROM jobs WHERE state='queued' AND attempts=0 AND source=? AND library=? AND directory=? AND kind='scan' AND intent=?",
                         (source,library,directory,json.dumps(intent,sort_keys=True))).fetchone()
    if existing:
        files=sorted(set(json.loads(existing["expected"])+expected))
        c.execute("UPDATE jobs SET expected=?,due=? WHERE id=?",(json.dumps(files),now+delay,existing["id"]))
        return existing["id"]
    return c.execute("INSERT INTO jobs(source,library,kind,directory,expected,due,created,intent,event_key) VALUES(?,?,?,?,?,?,?,?,?)",
                     (source,library,kind,directory,json.dumps(expected),now+delay,now,json.dumps(intent,sort_keys=True),event_key)).lastrowid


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
    scope=notice_scope(data,s)
    if event in ("retag","trackretag"):
        notice(source,key or "unknown","retag","Track retag received; Kodi path scan does not guarantee metadata refresh",scope)
        return jsonify(accepted=True,jobs=[]),200
    if event in ("manualinteractionrequired","manualinteraction"):
        detail = str(data.get("message") or data.get("reason") or "Arr requires manual intervention")[:1000]
        notice(source,key or str(data.get("downloadId") or "unknown"),"attention",detail,scope)
        log.warning("Manual interaction required: source=%s",source)
        return jsonify(accepted=True,jobs=[]),200
    if event.endswith("delete") and (reason == "upgrade" or data.get("isUpgrade") is True):
        notice(source,key or "unknown","upgrade","Awaiting replacement import; no cleaning queued",scope)
        log.info("Upgrade deletion deferred: source=%s",source)
        return jsonify(accepted=True,jobs=[]),200
    try:
        jobs = normalize(data, s)
        # Validate all groups before enqueueing; a malformed group must not
        # partially submit a multi-album/import event.
        plans=[]
        for job in jobs:
            intent=event_intent(data,s,job[2],job[1])
            if any(not safe_media_path(p) for p in [job[2]]+job[3]):
                raise ValueError("Unsafe media path")
            plans.append((job,intent))
        key_hash=hashlib.sha256(json.dumps(data,sort_keys=True,separators=(",",":")).encode()).hexdigest()
        importing=event in ("download","importcomplete","albumdownload","releaseimport")
        with db() as c:
            c.execute("BEGIN IMMEDIATE")
            ids=[enqueue_in(c,source,*job,cfg["debounce"],{**intent,**({"notice_scope":scope} if importing else {})},key_hash) for job,intent in plans]
            if importing:
                link_import_notices(c,source,scope,ids)
    except (ValueError, KeyError, TypeError) as e:
        return jsonify(error=str(e)), 422
    log.info("Webhook %s %s queued=%s", source, data.get("eventType"), ids)
    return jsonify(accepted=True, jobs=ids), 202 if ids else 200

class MissingCompletion(TimeoutError):
    pass

class NeedsAttention(RuntimeError):
    pass

class DeferredAudio(RuntimeError):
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
        r = self.session.post(self.cfg["kodi_url"], json={"jsonrpc":"2.0","id":1,"method":method,"params":params or {}}, timeout=self.cfg.get("rpc_timeout",60))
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

    def operate(self, library, action, directory, content=None, on_submit=None):
        self.wait_idle()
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
        # Drain earlier notifications before submitting this operation.
        self.ws.settimeout(0.1)
        try:
            while True:
                self.ws.recv()
        except websocket.WebSocketTimeoutException:
            pass
        self.ws.settimeout(2)
        log.info("Kodi %s.%s %s", library, action, directory)
        if on_submit:
            on_submit()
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
        family=getattr(self,"family",None)
        if family=="radarr":
            methods=[m for m in methods if m[2]=="movieid"]
        elif family=="sonarr":
            methods=[m for m in methods if m[2]=="episodeid"]
        records = []
        for method, key, id_key in methods:
            props = ["file", "playcount", "lastplayed", "userrating"]
            if library == "VideoLibrary":
                props += ["resume"] + (["season","episode","tvshowid","uniqueid"] if key == "episodes" else ["uniqueid"])
            else:
                props += ["musicbrainztrackid","musicbrainzalbumid","disc","track"]
            # Kodi's filter schema varies, so page the authoritative result
            # rather than silently accepting truncated or unsupported filters.
            start=0
            while True:
                result=self.rpc(library+"."+method,{"properties":props,"limits":{"start":start,"end":start+500}})
                items=result.get(key,[])
                limits=result.get("limits")
                if not isinstance(items,list) or not isinstance(limits,dict) or not isinstance(limits.get("total"),int):
                    raise RuntimeError("Incomplete Kodi record enumeration: "+method)
                for item in items:
                    if not directory or within(item.get("file",""),directory):
                        records.append({**item,"id_key":id_key})
                end=limits.get("end")
                if not isinstance(end,int) or end<start or end-start!=len(items):
                    raise RuntimeError("Invalid Kodi pagination: "+method)
                if end>=limits["total"]:
                    break
                if end==start:
                    raise RuntimeError("Kodi pagination made no progress: "+method)
                start=end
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
        k.wait_idle()
        refresh_scan_directory(k, directory, expected)
        if kind == "scan" and expected and not missing_paths(k, library, directory, expected):
            log.info("Import already indexed and visible: %s", directory)
            return
    try:
        k.operate(library, "Scan", directory)
    except MissingCompletion:
        # A missing event is not proof of failed indexing. Do not issue a
        # second scan until the expected result and Kodi idle are checked.
        if not targeted or not expected:
            raise
        k.wait_idle()
        if missing_paths(k,library,directory,expected):
            raise
        log.info("Scan result verified despite missing notifications")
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

def phase(job_id, name, detail, **values):
    allowed={"snapshot","snapshot_saved","scan_done","due","intent"}
    if set(values)-allowed:
        raise ValueError("Unknown checkpoint")
    fields={"phase":name,"detail":detail,**values}
    with db() as c:
        c.execute("UPDATE jobs SET "+",".join(k+"=?" for k in fields)+" WHERE id=?",(*fields.values(),job_id))
    log.info("Job %s phase=%s: %s",job_id,name,detail)

def native_submit(job_id,detail):
    check_stop(job_id)
    phase(job_id,"native_clean",detail)

def single_musicbrainz_id(value):
    # Some Kodi versions expose singleton IDs as arrays. Never guess among
    # several IDs or turn a missing ID into a deletion authorization.
    if isinstance(value,list) and len(value)==1:
        value=value[0]
    return value.strip().lower() if isinstance(value,str) and value.strip() else ""

def media_identity(row):
    kind=row.get("id_key")
    ids=row.get("uniqueid") or {}
    if kind=="movieid":
        return ("movie",ids.get("tmdb") or ids.get("imdb")) if ids.get("tmdb") or ids.get("imdb") else None
    if kind=="episodeid" and row.get("tvshowid") is not None and row.get("season") is not None and row.get("episode") is not None:
        return ("episode",row["tvshowid"],row["season"],row["episode"])
    if kind=="songid" and single_musicbrainz_id(row.get("musicbrainztrackid")) and single_musicbrainz_id(row.get("musicbrainzalbumid")):
        return ("song",single_musicbrainz_id(row["musicbrainztrackid"]),single_musicbrainz_id(row["musicbrainzalbumid"]),row.get("disc"),row.get("track"))
    return None

def file_presence(k,path,roots,cache=None):
    """Return present/absent using positive parent listings, never network errors.
    Require a readable, nonempty configured root; descend only the target path.
    """
    if not safe_media_path(path):
        raise NeedsAttention("Unsupported or ambiguous media path")
    candidates=[r for r in roots if safe_media_path(r) and within(path,r)]
    if not candidates:
        raise NeedsAttention("Path outside configured source")
    root=max(candidates,key=len).rstrip("/")+"/"
    parts=path_key(path)[len(path_key(root))+1:].split("/")
    current=root
    for i,part in enumerate(parts):
        if cache is not None and current in cache:
            result=cache[current]
        else:
            result=k.rpc("Files.GetDirectory",{"directory":current,"media":"files"})
            if cache is not None:
                cache[current]=result
        entries=result.get("files")
        if not isinstance(entries,list) or not entries:
            raise RuntimeError("Cannot prove path absence: directory unavailable or empty: "+current)
        target=path_key(current)+"/"+part
        matches=[x for x in entries if isinstance(x,dict) and path_key(x.get("file",""))==target]
        if not matches:
            return False
        if len(matches)!=1:
            raise NeedsAttention("Ambiguous Kodi directory listing")
        if i==len(parts)-1:
            if matches[0].get("filetype")!="file":
                raise NeedsAttention("Expected media path is not a regular file")
            return True
        if matches[0].get("filetype")!="directory":
            raise NeedsAttention("Unexpected Kodi path type")
        current=matches[0]["file"].rstrip("/")+"/"
    raise NeedsAttention("Invalid file path")

def records_for(k,library,directory,old_paths):
    # Query once per required directory, deduplicate records by type and ID.
    scopes={directory}
    for p in old_paths:
        if not within(p,directory):
            scopes.add(p.rsplit("/",1)[0]+"/")
    rows=k.records(library,directory if len(scopes)==1 else "")
    return list({(r["id_key"],r[r["id_key"]]):r for r in rows if any(within(r["file"],scope) for scope in scopes)}.values())

def get_current(k,library,row):
    kind=row["id_key"]
    methods={"movieid":("GetMovieDetails","moviedetails"),"episodeid":("GetEpisodeDetails","episodedetails"),"songid":("GetSongDetails","songdetails")}
    method,key=methods[kind]
    props=["file","playcount","lastplayed","userrating"]
    props+=({"movieid":["uniqueid","resume"],"episodeid":["tvshowid","season","episode","uniqueid","resume"],"songid":["musicbrainztrackid","musicbrainzalbumid","disc","track"]}[kind])
    value=k.rpc(library+"."+method,{kind:row[kind],"properties":props}).get(key)
    if not isinstance(value,dict) or value.get(kind)!=row[kind] or path_key(value.get("file",""))!=path_key(row["file"]):
        raise NeedsAttention("Kodi record changed before reconciliation")
    return {**value,"id_key":kind}

def migrate_snapshot(k,library,old,candidates):
    """Hydrate old-schema snapshots from the exact surviving Kodi record.
    Never replace a previously captured value, including playback state.
    """
    migrated=[dict(r) for r in old]
    changed=False
    fields_by_kind={
        "episodeid":("tvshowid","uniqueid","userrating"),
        "movieid":("userrating",),
        "songid":("musicbrainztrackid","musicbrainzalbumid","disc","track","userrating")}
    for row in candidates:
        kind=row["id_key"]
        prior=next((r for r in migrated if r.get("id_key")==kind and r.get(kind)==row[kind]),None)
        if prior is None or path_key(prior.get("file",""))!=path_key(row["file"]):
            continue
        missing=[f for f in fields_by_kind[kind] if f not in prior]
        if not missing:
            continue
        current=get_current(k,library,row)
        if media_identity(current)!=media_identity(row):
            raise NeedsAttention("Legacy snapshot identity changed")
        identity_fields={"episodeid":("season","episode","tvshowid","uniqueid"),"movieid":("uniqueid",),"songid":("musicbrainztrackid","musicbrainzalbumid","disc","track")}[kind]
        for field in identity_fields+("playcount","lastplayed","resume","userrating"):
            if field in prior and prior[field]!=current.get(field):
                raise NeedsAttention("Legacy snapshot differs from current Kodi record: "+field)
        for field in missing:
            if field in current:
                prior[field]=current[field]
                changed=True
    return migrated,changed

def recover_legacy_album(k,job,rows,roots):
    """Old queues retained only a deletion directory, never the album ID.
    Recover only one wholly missing, identifiable album inside that directory.
    """
    absent=[]
    for row in rows:
        if row.get("id_key")!="songid" or not within(row["file"],job["directory"]):
            raise NeedsAttention("Legacy music deletion has ambiguous scope")
        if not file_presence(k,row["file"],roots):
            absent.append(row)
    if not absent:
        return {"event":"legacy_album_delete","old":[],"legacy_recovered":True}
    albums={single_musicbrainz_id(r.get("musicbrainzalbumid")) for r in absent}
    if len(albums)!=1 or not next(iter(albums),""):
        raise NeedsAttention("Legacy music deletion cannot identify exactly one missing album")
    album=next(iter(albums))
    absent_ids={r["songid"] for r in absent}
    if any(single_musicbrainz_id(r.get("musicbrainzalbumid"))==album and r["songid"] not in absent_ids for r in rows):
        raise NeedsAttention("Legacy music deletion is incomplete; other tracks from the album remain")
    if any(file_presence(k,r["file"],roots) for r in absent):
        raise NeedsAttention("Legacy music deletion paths reappeared")
    return {"event":"legacy_album_delete","old":sorted({r["file"] for r in absent}),"album_mbid":album,"legacy_recovered":True}

def verify_legacy_audio_clean_scope(k,cfg,candidates):
    """Native music Clean is global. Block legacy recovery if it would also
    encounter a different missing indexed music file or unavailable path.
    """
    roots={p for s in cfg["sources"].values() if s["type"]=="lidarr" for p in s["mappings"].values()}
    sources=k.rpc("Files.GetSources",{"media":"music"}).get("sources")
    if not isinstance(sources,list) or not sources:
        raise NeedsAttention("Cannot enumerate Kodi music sources for legacy deletion")
    for source in sources:
        p=source.get("file","")
        if urlsplit(p).scheme not in ("addons","plugin","musicdb","videodb"):
            roots.add(p)
    allowed={(r["songid"],path_key(r["file"])) for r in candidates}
    rows=k.records("AudioLibrary","")
    cache={}
    for row in rows:
        key=(row["songid"],path_key(row["file"]))
        if key in allowed:
            if file_presence(k,row["file"],roots):
                raise NeedsAttention("Legacy album file reappeared before cleaning")
        elif not file_presence(k,row["file"],roots,cache):
            raise NeedsAttention("Legacy music clean would affect an unrelated missing track: "+row["file"])
    if not allowed.issubset({(r["songid"],path_key(r["file"])) for r in rows}):
        raise NeedsAttention("Legacy album records changed before cleaning")
    log.info("Legacy music clean verified %s unrelated indexed tracks",len(rows)-len(allowed))

def restore_verified(k,library,old,new,expected):
    """Transfer only one-to-one identities, never overwrite populated state."""
    targets=[n for n in new if path_key(n["file"]) in {path_key(p) for p in expected}]
    for n in targets:
        ident=media_identity(n)
        matches=[o for o in old if ident is not None and media_identity(o)==ident and ((o["id_key"],o[o["id_key"]])!=(n["id_key"],n[n["id_key"]]) or path_key(o["file"])!=path_key(n["file"]))]
        if len(matches)!=1 or sum(media_identity(x)==ident for x in targets)!=1:
            continue
        o=matches[0]
        current=get_current(k,library,n)
        if media_identity(current)!=ident:
            raise NeedsAttention("Replacement identity changed")
        if current.get("playcount") or current.get("lastplayed") or (current.get("resume") or {}).get("position"):
            continue
        props={}
        for key in ("playcount","lastplayed","userrating","resume"):
            if key=="resume" and library=="AudioLibrary":
                continue
            if o.get(key) and not current.get(key):
                props[key]=o[key]
            elif key=="resume" and (o.get(key) or {}).get("position") and not (current.get(key) or {}).get("position"):
                props[key]=o[key]
        if props:
            kind=n["id_key"]
            method={"movieid":"SetMovieDetails","episodeid":"SetEpisodeDetails","songid":"SetSongDetails"}[kind]
            if k.rpc(library+"."+method,{kind:n[kind],**props})!="OK":
                raise RuntimeError("Playback state update not acknowledged")
            readback=get_current(k,library,n)
            for key,value in props.items():
                actual=readback.get(key)
                if key=="resume":
                    if abs((actual or {}).get("position",0)-value["position"])>1:
                        raise NeedsAttention("Resume verification failed")
                elif actual!=value:
                    raise NeedsAttention("Playback state verification failed: "+key)

def verify_preservation_before_removal(k,library,candidates,snapshot,new,expected):
    """Fail closed when playback evidence cannot be transferred safely."""
    fields=("playcount","lastplayed","resume","userrating")
    for row in candidates:
        current=get_current(k,library,row)
        prior=next((r for r in snapshot if r["id_key"]==row["id_key"] and r[r["id_key"]]==row[row["id_key"]]),None)
        if not prior or media_identity(current)!=media_identity(row) or any(current.get(f)!=prior.get(f) for f in fields):
            raise NeedsAttention("Original record or playback state changed after snapshot")
        has_state=bool(current.get("playcount") or current.get("lastplayed") or current.get("userrating") or (current.get("resume") or {}).get("position"))
        if not has_state:
            continue
        ident=media_identity(current)
        targets=[r for r in new if path_key(r["file"]) in {path_key(p) for p in expected} and ident is not None and media_identity(r)==ident]
        if len(targets)!=1:
            raise NeedsAttention("Cannot prove playback preservation for obsolete record")
        replacement=get_current(k,library,targets[0])
        if current.get("userrating") and not replacement.get("userrating"):
            raise NeedsAttention("Replacement user rating has not been preserved")
        # Respect new playback activity; without a demonstrably newer timestamp
        # require old playback state to be present before deleting the record.
        if (replacement.get("lastplayed") or "")>(current.get("lastplayed") or ""):
            continue
        if (replacement.get("playcount") or 0)<(current.get("playcount") or 0) or (current.get("lastplayed") and replacement.get("lastplayed")!=current.get("lastplayed")):
            raise NeedsAttention("Replacement play history has not been preserved")
        if abs((replacement.get("resume") or {}).get("position",0)-(current.get("resume") or {}).get("position",0))>1:
            raise NeedsAttention("Replacement resume position has not been preserved")

def planned_removals(k,library,job,intent,old,new,expected,roots):
    expected_keys={path_key(p) for p in expected}
    old_keys={path_key(p) for p in intent.get("old",[])}
    expected_records=[r for r in new if path_key(r["file"]) in expected_keys]
    candidates=[]
    for row in new:
        path=path_key(row["file"])
        if path in expected_keys:
            continue
        exact=path in old_keys
        whole=intent.get("whole") and within(row["file"],job["directory"])
        album=intent.get("album_delete") and intent.get("album_mbid") and single_musicbrainz_id(row.get("musicbrainzalbumid"))==single_musicbrainz_id(intent["album_mbid"]) and bool(single_musicbrainz_id(intent["album_mbid"])) and within(row["file"],job["directory"])
        # Legacy upgrades have no old paths. Only consider an indexed record
        # matching an unambiguous replacement identity in the same folder.
        inferred=job["kind"]=="refresh" and not old_keys and within(row["file"],job["directory"]) and media_identity(row) is not None and sum(media_identity(x)==media_identity(row) for x in expected_records)==1
        if not (exact or whole or album or inferred):
            continue
        if file_presence(k,row["file"],roots):
            if job["kind"]=="clean":
                raise NeedsAttention("Deletion reported but media file still exists")
            continue
        if job["kind"]=="refresh" and (media_identity(row) is None or sum(media_identity(r)==media_identity(row) for r in expected_records)!=1):
            raise NeedsAttention("Cannot match obsolete item to exactly one verified replacement")
        if file_presence(k,row["file"],roots):
            raise RuntimeError("Media visibility changed during verification")
        candidates.append(row)
    if job["kind"]=="clean" and not (old_keys or intent.get("whole") or (intent.get("album_delete") and single_musicbrainz_id(intent.get("album_mbid"))) or intent.get("legacy_recovered")):
        raise NeedsAttention("Deletion event lacks exact file or verified entity scope")
    if job["kind"]=="refresh" and not expected:
        raise NeedsAttention("Refresh lacks replacement evidence")
    # Any explicit old path not returned is already absent from the queried
    # library; do not use its Arr ID as a Kodi database ID.
    return candidates

def process(job,cfg):
    job=dict(job)
    k=Kodi(cfg)
    try:
        check_stop(job["id"])
        k.connect()
        directory,library,kind=job["directory"],job["library"],job["kind"]
        expected=json.loads(job["expected"])
        source=cfg["sources"].get(job["source"],{})
        family=source.get("type")
        k.family=family
        if job["source"]=="manual":
            if directory and kind in ("clean","refresh"):
                raise NeedsAttention("Targeted manual clean is not safe on this Kodi version; use explicit global maintenance")
            if kind in ("scan","refresh"):
                phase(job["id"],"scan","Manual library scan")
                k.operate(library,"Scan",directory)
            if kind in ("clean","refresh"):
                check_stop(job["id"])
                phase(job["id"],"clean_preflight","Manual global clean safety checks")
                k.operate(library,"Clean","",on_submit=lambda:native_submit(job["id"],"Manual global clean issued"))
            return "Manual operation completion notifications received"
        if family not in ("sonarr","radarr","lidarr"):
            raise NeedsAttention("Source no longer exists")
        roots=list(source.get("mappings",{}).values())
        intent=json.loads(job.get("intent") or "{}")
        old_paths=intent.get("old",[])
        if not safe_media_path(directory) or not any(within(directory,r) for r in roots):
            raise NeedsAttention("Refusing non-targeted Arr operation")
        if library!=("AudioLibrary" if family=="lidarr" else "VideoLibrary"):
            raise NeedsAttention("Source library type changed")
        if any(not safe_media_path(p) or not any(within(p,r) for r in roots) for p in expected+old_paths):
            raise NeedsAttention("Media path outside source mapping")
        if any(not within(p,directory) for p in expected):
            raise NeedsAttention("Expected file outside target folder")
        if kind in ("scan","refresh") and not expected:
            raise NeedsAttention("Import lacks exact expected media files")
        old=json.loads(job["snapshot"])
        if kind!="scan" and not job.get("snapshot_saved"):
            phase(job["id"],"snapshot","Capturing existing media records")
            old=records_for(k,library,directory,old_paths)
            phase(job["id"],"snapshot","Snapshot saved",snapshot=json.dumps(old),snapshot_saved=1)
        if kind in ("scan","refresh"):
            phase(job["id"],"scan","Verifying imported files")
            if job.get("scan_done") and not missing_paths(k,library,directory,expected):
                refresh_scan_directory(k,directory,expected)
            else:
                scan_and_verify(k,cfg,job,expected)
            phase(job["id"],"scan_verified","Replacement indexed",scan_done=1)
        if kind=="scan":
            return "Expected media indexed"
        check_stop(job["id"])
        k.wait_idle()
        phase(job["id"],"reconcile","Checking exact obsolete paths")
        new=records_for(k,library,directory,old_paths)
        if any(path_key(p) not in {path_key(r["file"]) for r in new} for p in expected):
            raise RuntimeError("Expected files missing from Kodi library")
        if kind=="clean" and family=="lidarr" and not intent and not job.get("event_key"):
            intent=recover_legacy_album(k,job,new,roots)
            phase(job["id"],"reconcile","Recovered legacy music deletion scope",intent=json.dumps(intent,sort_keys=True))
            old_paths=intent["old"]
        candidates=planned_removals(k,library,job,intent,old,new,expected,roots)
        if kind=="refresh":
            old,changed=migrate_snapshot(k,library,old,candidates)
            if changed:
                phase(job["id"],"reconcile","Migrated legacy playback snapshot",snapshot=json.dumps(old),snapshot_saved=1)
        if kind=="refresh":
            phase(job["id"],"restore","Verifying playback preservation")
            restore_verified(k,library,old,new,expected)
            verify_preservation_before_removal(k,library,candidates,old,new,expected)
        if candidates and library=="AudioLibrary":
            if not cfg["allow_global_clean"]:
                raise NeedsAttention("Music cleanup requires explicitly enabled global cleaning")
            if job.get("phase")!="audio_pending":
                phase(job["id"],"audio_pending","Waiting to consolidate music cleaning",due=time.time()+60)
                raise DeferredAudio()
            # Delay until queued music scans have been checkpointed. Each
            # subsequent cleanup checks actual results and skips if already done.
            with db() as c:
                pending=c.execute("SELECT 1 FROM jobs WHERE id!=? AND library='AudioLibrary' AND state IN ('queued','failed') AND dismissed IS NULL AND ((kind='scan' AND scan_done=0) OR (kind='refresh' AND phase!='audio_pending')) LIMIT 1",(job["id"],)).fetchone()
            if pending:
                phase(job["id"],"audio_pending","Waiting for pending music imports",due=time.time()+60)
                raise DeferredAudio()
            phase(job["id"],"clean_preflight","Consolidated global music cleanup safety checks")
            check_stop(job["id"])
            if intent.get("legacy_recovered"):
                verify_legacy_audio_clean_scope(k,cfg,candidates)
            k.operate("AudioLibrary","Clean","",on_submit=lambda:native_submit(job["id"],"Global music cleanup issued"))
        elif candidates:
            # Omega's RemoveMovie cascades to alternate video assets, but its
            # JSON-RPC movie fields cannot enumerate all those assets. Do not
            # delete a movie ID on that version without an explicit manual clean.
            if any(r["id_key"]=="movieid" for r in candidates):
                if family!="radarr":
                    raise NeedsAttention("Native movie cleanup is restricted to Radarr sources")
                if not cfg["allow_global_clean"]:
                    raise NeedsAttention("Movie cleanup requires native clean with broad safety checks because alternate movie assets cannot be enumerated")
                # Keep Kodi's version-aware native cleanup with full preflight
                # for Radarr only. Never substitute a global clean on failure.
                if any(not within(r["file"],directory) for r in candidates):
                    raise NeedsAttention("Cross-folder movie move requires manual cleanup")
                phase(job["id"],"clean_preflight","Movie native clean safety checks")
                check_stop(job["id"])
                k.operate("VideoLibrary","Clean",directory,"movies",on_submit=lambda:native_submit(job["id"],"Targeted native movie clean issued"))
            else:
                phase(job["id"],"remove","Removing confirmed obsolete episode records")
            for row in (r for r in candidates if r["id_key"]!="movieid"):
                check_stop(job["id"])
                current=get_current(k,library,row)
                saved=next((r for r in old if r["id_key"]==current["id_key"] and r[r["id_key"]]==current[current["id_key"]]),None)
                if media_identity(current)!=media_identity(row):
                    raise NeedsAttention("Obsolete media identity changed")
                if kind=="refresh" and (not saved or any(current.get(x)!=saved.get(x) for x in ("playcount","resume","lastplayed","userrating"))):
                    raise NeedsAttention("Playback state changed after snapshot; removal deferred")
                if file_presence(k,current["file"],roots) or file_presence(k,current["file"],roots):
                    raise NeedsAttention("Obsolete path reappeared; removal stopped")
                if current["id_key"]!="episodeid":
                    raise NeedsAttention("Unsupported individual removal type")
                for replacement in (r for r in new if path_key(r["file"]) in {path_key(p) for p in expected}):
                    get_current(k,library,replacement)
                if any(not file_presence(k,p,roots) for p in expected):
                    raise NeedsAttention("Replacement file no longer visible")
                log.info("Job %s removing obsolete episodeid=%s path=%s",job["id"],current["episodeid"],current["file"])
                if k.rpc("VideoLibrary.RemoveEpisode",{"episodeid":current["episodeid"]})!="OK":
                    raise RuntimeError("Kodi did not acknowledge record removal")
        phase(job["id"],"verify","Verifying library result")
        final=records_for(k,library,directory,old_paths)
        final_ids={(r["id_key"],r[r["id_key"]]) for r in final}
        if any((r["id_key"],r[r["id_key"]]) in final_ids for r in candidates):
            raise NeedsAttention("Obsolete records remain after maintenance")
        if any(path_key(p) not in {path_key(r["file"]) for r in final} for p in expected):
            raise NeedsAttention("Replacement missing after maintenance")
        if intent.get("whole") and family=="sonarr":
            # Removing episode records is not equivalent to removing a series
            # possibly linked to other Kodi locations.
            raise NeedsAttention("Series deletion: episode records reconciled; confirm series container manually")
        return "Targeted library result verified; "+str(len(candidates))+" obsolete record(s) removed"
    finally:
        k.close()

def prune_history(c, days):
    if days == 0:
        return 0
    # Legacy jobs have no completion timestamp; keep them for a full retention
    # period after the first migration rather than guessing when they finished.
    cutoff=time.time()-days*86400
    return c.execute("DELETE FROM jobs WHERE phase!='native_clean' AND ((state IN ('completed','cancelled') AND finished IS NOT NULL AND finished<?) OR (state='failed' AND dismissed IS NOT NULL AND dismissed<?))",(cutoff,cutoff)).rowcount

def record_failure(job, detail, duration, terminal=False):
    now=time.time()
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        c.execute("""UPDATE jobs SET state=CASE WHEN stop_requested=1 THEN 'cancelled' ELSE ? END,
                  due=?,last_error=?,detail=?,finished=?,duration=? WHERE id=?""",
                  ("failed" if terminal or job["attempts"]>=4 else "queued",now+min(300,15*2**min(job["attempts"],8)),detail,detail,now,duration,job["id"]))
        return c.execute("SELECT state FROM jobs WHERE id=?",(job["id"],)).fetchone()["state"]

def running_heartbeat():
    while True:
        time.sleep(30)
        try:
            with db() as c:
                row=c.execute("SELECT id,phase,started FROM jobs WHERE state='running' ORDER BY id LIMIT 1").fetchone()
            if row:
                log.info("Active job heartbeat: id=%s phase=%s elapsed=%.0fs",row["id"],row["phase"],max(0,time.time()-(row["started"] or time.time())))
        except Exception:
            log.exception("Heartbeat error")

def complete_job(job,detail,duration,cfg):
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        count=c.execute("UPDATE jobs SET state='completed',phase='done',detail=?,finished=?,duration=?,last_error='' WHERE id=? AND state='running'",
                        (detail,time.time(),duration,job["id"])).rowcount
        if not count:
            return
        # Successful Kodi maintenance must remain completed even if a notice
        # database record is malformed. Keep the notice for investigation.
        c.execute("SAVEPOINT notice_completion")
        try:
            removed=resolve_linked_notices(c,job)
            removed+=resolve_legacy_notices(c,cfg,job["source"])
        except Exception:
            c.execute("ROLLBACK TO notice_completion")
            removed=0
            log.exception("Job %s completed; notice resolution failed",job["id"])
        finally:
            c.execute("RELEASE notice_completion")
    if removed:
        log.info("Job %s resolved %s attention notice(s)",job["id"],removed)

def worker():
    # A process-level lock protects against multiple server processes sharing /config.
    lockfile = open(ROOT / "worker.lock","a")
    try:
        fcntl.flock(lockfile, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log.warning("Queue worker lock already held; this process will not process jobs")
        return
    log.info("Queue worker started; exclusive lock acquired")
    threading.Thread(target=running_heartbeat,daemon=True).start()
    last_status = None
    heartbeat = 0
    with db() as c:
        c.execute("UPDATE jobs SET state='cancelled',finished=?,detail='Stopped before restart; Kodi operation state unknown' WHERE state='running' AND stop_requested=1",(time.time(),))
        c.execute("UPDATE jobs SET state='failed',detail='Interrupted native clean; confirm Kodi state before manual retry',last_error='Interrupted native clean' WHERE state='running' AND phase='native_clean'")
        c.execute("UPDATE jobs SET state='queued',due=? WHERE state='running'", (time.time(),))
        try:
            removed=resolve_legacy_notices(c,config())
            if removed:
                log.info("Resolved %s legacy attention notice(s) from completed jobs",removed)
        except Exception:
            log.exception("Legacy notice resolution deferred")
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
                barrier=c.execute("SELECT id FROM jobs WHERE phase='native_clean' AND state IN ('failed','cancelled','queued') LIMIT 1").fetchone()
                row=None if barrier else c.execute("SELECT * FROM jobs WHERE state='queued' AND due<=? ORDER BY CASE WHEN phase='audio_pending' THEN 1 ELSE 0 END,id LIMIT 1",(time.time(),)).fetchone()
                if row:
                    c.execute("UPDATE jobs SET state='running',attempts=attempts+1,started=?,finished=NULL,duration=NULL,detail='Starting attempt' WHERE id=?",(time.time(),row["id"]))
            if not row:
                time.sleep(1)
                continue
            try:
                log.info("Job %s started: source=%s action=%s library=%s attempt=%s",row["id"],row["source"],row["kind"],row["library"],row["attempts"]+1)
                attempt_started=time.monotonic()
                detail = process(row,cfg)
                complete_job(row,detail,time.monotonic()-attempt_started,cfg)
                log.info("Job %s completed",row["id"])
            except DeferredAudio:
                with db() as c:
                    c.execute("UPDATE jobs SET state=CASE WHEN stop_requested=1 THEN 'cancelled' ELSE 'queued' END,attempts=MAX(0,attempts-1) WHERE id=?",(row["id"],))
                log.info("Job %s waiting for consolidated audio cleanup",row["id"])
            except Exception as e:
                detail = str(e)
                with db() as c:
                    native=c.execute("SELECT phase FROM jobs WHERE id=?",(row["id"],)).fetchone()["phase"]=="native_clean"
                state=record_failure(row,detail,time.monotonic()-attempt_started,native or isinstance(e,(NeedsAttention,MissingCompletion)))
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

JOB_COLUMNS="id,source,library,kind,directory,state,attempts,detail,created,started,finished,duration,dismissed,due,stop_requested,phase,last_error"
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
        notices=[{**dict(r),"display_media":json.loads(r["scope"]).get("base") or r["media"].rsplit(" #",1)[0]} for r in c.execute("SELECT source,media,kind,detail,created,scope FROM notices ORDER BY created DESC LIMIT 200")]
        barrier=[dict(r) for r in c.execute("SELECT id,detail FROM jobs WHERE phase='native_clean' AND state IN ('failed','cancelled','queued')")]
    cfg=config()
    return jsonify(jobs=rows,counts=counts,notices=notices,barrier=barrier,build_revision=BUILD_REVISION,configured=bool(cfg["kodi_url"] and cfg["notification_url"]),sources=list(cfg["sources"]))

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

@app.post("/api/jobs/acknowledge-clean/<int:job_id>")
def acknowledge_clean(job_id):
    if (request.get_json(silent=True) or {}).get("confirmed") is not True:
        return jsonify(error="Confirm Kodi has finished cleaning before resuming"),400
    with db() as c:
        n=c.execute("UPDATE jobs SET phase='pending',state=CASE WHEN state='queued' THEN 'failed' ELSE state END WHERE id=? AND phase='native_clean' AND state IN ('failed','cancelled','queued')",(job_id,)).rowcount
    log.warning("Operator acknowledged Kodi clean state for job %s: %s",job_id,bool(n))
    return jsonify(acknowledged=bool(n))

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
        n=c.execute("UPDATE jobs SET state='queued',attempts=0,due=?,dismissed=NULL,finished=NULL,duration=NULL,started=NULL,stop_requested=0 WHERE state='failed' AND dismissed IS NULL AND phase!='native_clean'",(time.time(),)).rowcount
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
        n=c.execute("DELETE FROM jobs WHERE phase!='native_clean' AND (state IN ('completed','cancelled') OR (state='failed' AND dismissed IS NOT NULL))").rowcount
    log.info("Cleared %s history records",n)
    return jsonify(removed=n)

@app.get("/api/settings")
def get_settings():
    return jsonify(config())

@app.put("/api/settings")
def put_settings():
    cfg = request.get_json(silent=True)
    try:
        if isinstance(cfg,dict):
            for key in ("history_retention_days","rpc_timeout"):
                if key not in cfg:
                    cfg[key]=config()[key]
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
        if type(cfg["rpc_timeout"]) is not int or not 5 <= cfg["rpc_timeout"] <= 300:
            raise ValueError("RPC timeout must be 5–300 seconds")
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
        count=c.execute("UPDATE jobs SET state='queued',attempts=0,due=?,dismissed=NULL,finished=NULL,duration=NULL,started=NULL,stop_requested=0,scan_done=0 WHERE id=? AND state='failed' AND phase!='native_clean'",(time.time(),job_id)).rowcount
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
    log.info("kodi-arr starting | build=%s | config=%s | authentication=%s", BUILD_REVISION, ROOT, "enabled" if AUTH else "disabled")
    log.info("Persistent queue: %s | log file: %s", DB, ROOT / "logs" / "kodi-arr.log")
    log.info("WebUI and webhook API listening on port 18790")
    threading.Thread(target=worker,daemon=True).start()
    from waitress import serve
    serve(app,host="0.0.0.0",port=18790,threads=8)
