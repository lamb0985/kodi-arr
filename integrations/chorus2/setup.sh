#!/bin/bash
# Run on the Linux HOST, not inside the Kodi container.
# Self-contained: embeds the existing Chorus2 patcher and original PNG.
set -euo pipefail
mode=auto
container=""
root=""
profile=""
url=""
remove=0
persist=1
usage() {
    cat <<'HELP'
kodi-arr Chorus2 shortcut — host-side setup
  --native                 Native Linux Kodi / Kodi Headless
  --docker                 Kodi running in Docker (run on Docker host)
  --container NAME         Explicit Docker container (implies --docker)
  --root PATH              Chorus2 directory (inside container for Docker)
  --profile PATH           Kodi profile directory containing userdata (native)
  --url URL                Browser-reachable kodi-arr URL
  --remove                 Remove shortcut and managed startup installer
  --no-persist             Docker: patch running container only, no startup hook
  --help                   Show this help
Without options, detect the installation or prompt when ambiguous.
Native installs require write access to the selected Chorus2 directory.
Docker installs require permission to use Docker; persistent installs require
a writable host bind mount at /custom-cont-init.d in the Kodi container.
HELP
}
while (($#)); do
    case "$1" in
        --native) mode=native; shift;;
        --docker) mode=docker; shift;;
        --container|--root|--profile|--url)
            if (($# < 2)); then echo "ERROR: missing value for $1" >&2; exit 2; fi
            case "$1" in
                --container) container="$2"; mode=docker;;
                --root) root="$2";;
                --profile) profile="$2";;
                --url) url="$2";;
            esac
            shift 2;;
        --remove) remove=1; shift;;
        --no-persist) persist=0; shift;;
        --help|-h) usage; exit 0;;
        *) echo "ERROR: unknown option $1" >&2; usage; exit 2;;
    esac
done
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
cat > "$tmp/99-kodi-arr-shortcut.sh" <<'PATCHER'
#!/bin/bash
# Optional Chorus2 browser shortcut for Kodi Headless (LinuxServer-based image).
# Install in the persistent custom-cont-init.d directory; run as root inside Kodi.
# Usage: 99-kodi-arr-shortcut.sh [http(s)://HOST:18790/] | --remove
set -euo pipefail
export KODI_ARR_SHORTCUT_URL="${1:-${KODI_ARR_SHORTCUT_URL:-}}"
python3 <<'PYTHON_EOF'
from pathlib import Path
from urllib.parse import urlsplit
import base64
import json
import os
import re
import shutil
import tempfile

root = Path(os.environ.get("KODI_ARR_CHORUS_ROOT", "/usr/share/kodi/addons/webinterface.default"))
index = root / "index.html"
script = root / "js/kodi-arr-shortcut.js"
icon = root / "kodi-arr-shortcut.png"
backup = root / "index.html.kodiarr-original"
tag = '<script src="js/kodi-arr-shortcut.js"></script>'
url_file = Path(os.environ.get("KODI_ARR_URL_FILE", "/config/.kodi/userdata/kodi-arr-shortcut-url.txt"))
arg = os.environ.get("KODI_ARR_SHORTCUT_URL", "")
if not index.is_file():
    raise SystemExit("ERROR: Chorus2 index.html missing; no changes made")

def atomic(path, data, mode=0o644):
    fd, temp = tempfile.mkstemp(prefix=path.name+".", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.chmod(temp, mode)
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)

html = index.read_text(encoding="utf-8")
if arg == "--remove":
    # Remove only our tag, never restore an outdated full upstream index.
    updated = re.sub(r'(?m)^[ \\t]*'+re.escape(tag)+r'[ \\t]*\\r?\\n?', '', html)
    updated = updated.replace(tag, "")
    if updated != html:
        atomic(index, updated.encode(), index.stat().st_mode & 0o777)
    for p in (script, icon, url_file):
        p.unlink(missing_ok=True)
    print("Removed shortcut assets and HTML reference. Remove the persistent startup script to prevent reinstallation.")
    raise SystemExit(0)

url = arg or (url_file.read_text().strip() if url_file.is_file() else "")
if url:
    u = urlsplit(url)
    if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password or any(c.isspace() or ord(c)<32 for c in url):
        raise SystemExit("ERROR: Supply a valid HTTP(S) kodi-arr URL without embedded credentials")
    _ = u.port
pattern = re.compile(r'<script\\s+src=["\']js/kodi-webinterface\\.js["\']\\s*>\\s*</script>', re.I)
if html.count(tag) > 1:
    raise SystemExit("ERROR: Multiple shortcut references; inspect before updating")
if tag not in html:
    updated, count = pattern.subn(lambda m: m.group(0)+"\\n        "+tag, html, count=1)
    if count != 1:
        raise SystemExit("ERROR: Chorus2 bundle reference missing; no changes made")
else:
    updated = html
if not backup.exists():
    shutil.copy2(index, backup)
javascript = r"""
(function () {
    "use strict";
    const ID = "kodi-arr-navigation-shortcut";
    const configured = __URL__;
    const URL = configured || (location.protocol + "//" + location.hostname + ":18790/");
    function install() {
        let link = document.getElementById(ID);
        let target = null;
        for (const selector of ["#main-nav","#main-menu",".main-nav",".main-menu","nav","#header","header"]) {
            const candidate = document.querySelector(selector);
            if (candidate && candidate.getBoundingClientRect().width > 0 && candidate.getBoundingClientRect().height > 0) {
                target = candidate;
                break;
            }
        }
        if (!link) {
            link = document.createElement("a");
            link.id = ID;
            link.href = URL;
            link.target = "_blank";
            link.rel = "noopener noreferrer";
            link.title = "Open kodi-arr";
            link.setAttribute("aria-label","Open kodi-arr");
            const image = document.createElement("img");
            image.src = new globalThis.URL("kodi-arr-shortcut.png",document.baseURI).href;
            image.alt = "";
            Object.assign(image.style,{width:"24px",height:"24px",objectFit:"contain",display:"block"});
            link.appendChild(image);
            link.addEventListener("click",e=>e.stopPropagation());
        }
        const parent = target || document.body;
        Object.assign(link.style,{
            display:"inline-flex",alignItems:"center",justifyContent:"center",
            width:"36px",height:"36px",padding:"6px",boxSizing:"border-box",
            background:target?"transparent":"#26343d",border:target?"none":"1px solid #17b2e7",
            borderRadius:"4px",textDecoration:"none",cursor:"pointer",
            position:target?"":"fixed",top:target?"":"8px",right:target?"":"70px",
            zIndex:target?"":"2147483646"
        });
        link.dataset.location = target?"navigation":"floating";
        if (link.parentNode !== parent) parent.appendChild(link);
    }
    function start(){
        install();
        new MutationObserver(install).observe(document.body,{childList:true,subtree:true});
    }
    if(document.readyState==="loading") document.addEventListener("DOMContentLoaded",start);
    else start();
})();
""".replace("__URL__", json.dumps(url))
# Exact original repository PNG, embedded to avoid network access during startup.
png = base64.b64decode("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")
atomic(icon, png)
atomic(script, javascript.encode())
if url and arg:
    url_file.parent.mkdir(parents=True, exist_ok=True)
    atomic(url_file, (url+"\\n").encode(), 0o644)
if updated != html:
    atomic(index, updated.encode(), index.stat().st_mode & 0o777)
assert index.read_text().count(tag) == 1
print("PASS: Icon-only kodi-arr shortcut installed with original repository icon")
print("PASS: Destination "+(url or "current browser host, port 18790"))
print("PASS: Original Chorus2 JavaScript unchanged")
PYTHON_EOF

PATCHER
chmod 755 "$tmp/99-kodi-arr-shortcut.sh"
native=()
if [[ -n "$root" && "$mode" != docker ]]; then
    [[ -f "$root/index.html" && -f "$root/js/kodi-webinterface.js" ]] && native+=("$root")
else
    for d in /usr/share/kodi/addons/webinterface.default /usr/local/share/kodi/addons/webinterface.default /opt/kodi/share/kodi/addons/webinterface.default; do
        [[ -f "$d/index.html" && -f "$d/js/kodi-webinterface.js" ]] && native+=("$d")
    done
fi
docker_candidates=()
if [[ "$mode" != native && -z "$container" ]] && command -v docker >/dev/null && docker info >/dev/null 2>&1; then
    while IFS= read -r name; do
        [[ -n "$name" ]] || continue
        if docker exec "$name" test -f "${root:-/usr/share/kodi/addons/webinterface.default}/js/kodi-webinterface.js" 2>/dev/null; then
            docker_candidates+=("$name")
        fi
    done < <(docker ps --format '{{.Names}}')
fi
if [[ "$mode" == auto ]]; then
    if ((${#native[@]} && ${#docker_candidates[@]})); then
        if [[ ! -t 0 ]]; then echo "ERROR: both installation types found; specify --native or --docker"; exit 1; fi
        read -r -p "Install on native Linux or Docker? [native/docker] " mode
        [[ "$mode" == native || "$mode" == docker ]] || { echo "ERROR: invalid mode"; exit 2; }
    elif ((${#native[@]})); then mode=native
    elif ((${#docker_candidates[@]})); then mode=docker
    else echo "ERROR: no compatible Kodi installation found; specify --native --root PATH or --container NAME"; exit 1
    fi
fi
if ((remove)); then action=--remove; else action="$url"; fi
if [[ "$mode" == native ]]; then
    if [[ -z "$root" ]]; then
        if ((${#native[@]} != 1)); then echo "ERROR: specify --root for your Chorus2 installation"; exit 1; fi
        root="${native[0]}"
    fi
    [[ -f "$root/index.html" && -f "$root/js/kodi-webinterface.js" ]] || { echo "ERROR: invalid Chorus2 root"; exit 1; }
    # Under sudo use the invoking user's home rather than root's profile.
    if [[ -z "$profile" ]]; then
        home="$HOME"
        if [[ -n "${SUDO_USER:-}" ]] && command -v getent >/dev/null; then
            home=$(getent passwd "$SUDO_USER" | cut -d: -f6)
        fi
        profile="$home/.kodi"
    fi
    [[ -d "$profile/userdata" ]] || { echo "ERROR: Kodi profile not found; specify --profile PATH"; exit 1; }
    echo "Native Chorus2: $root"
    KODI_ARR_CHORUS_ROOT="$root" KODI_ARR_URL_FILE="$profile/userdata/kodi-arr-shortcut-url.txt" bash "$tmp/99-kodi-arr-shortcut.sh" "$action"
    echo "Native Kodi package updates may overwrite the shortcut; rerun this installer after an update."
else
    command -v docker >/dev/null || { echo "ERROR: Docker unavailable"; exit 1; }
    if [[ -z "$container" ]]; then
        if ((${#docker_candidates[@]} == 1)); then container="${docker_candidates[0]}"
        elif ((${#docker_candidates[@]} > 1)) && [[ -t 0 ]]; then
            PS3="Select Kodi container: "
            select container in "${docker_candidates[@]}"; do [[ -n "$container" ]] && break; done
        else echo "ERROR: specify --container NAME (multiple or no compatible containers)"; exit 1
        fi
    fi
    root="${root:-/usr/share/kodi/addons/webinterface.default}"
    docker exec "$container" test -f "$root/index.html"
    docker exec "$container" test -f "$root/js/kodi-webinterface.js"
    docker exec "$container" python3 --version
    echo "Docker container: $container"
    mount=$(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/custom-cont-init.d"}}{{if and (eq .Type "bind") .RW}}{{.Source}}{{end}}{{end}}{{end}}' "$container")
    if ((persist || remove)); then
        if [[ -z "$mount" || ! -d "$mount" || ! -w "$mount" ]]; then
            echo "ERROR: writable host bind mount /custom-cont-init.d required; use --no-persist for a temporary installation" >&2
            exit 1
        fi
        managed="$mount/99-kodi-arr-shortcut.sh"
    fi
    # Run the actual patcher via docker exec, not on the host filesystem.
    if ((persist && !remove)); then
        # Persist the selected root as a shell-escaped environment value.
        { head -n 1 "$tmp/99-kodi-arr-shortcut.sh"; printf 'export KODI_ARR_CHORUS_ROOT=%q\n' "$root"; tail -n +2 "$tmp/99-kodi-arr-shortcut.sh"; } > "$tmp/startup.sh"
        if [[ -f "$managed" ]]; then
            # Keep backups outside the init directory so they are never executed.
            backup_dir="$mount/../kodi-arr-shortcut-backups"
            mkdir -p "$backup_dir"
            cp -p "$managed" "$backup_dir/99-kodi-arr-shortcut.$(date +%Y%m%d-%H%M%S).bak"
        fi
        docker exec -i -u 0 -e KODI_ARR_CHORUS_ROOT="$root" "$container" bash -s -- "$action" < "$tmp/99-kodi-arr-shortcut.sh"
        install -m 755 "$tmp/startup.sh" "$managed"
        echo "Persistent startup installer: $managed"
    else
        docker exec -i -u 0 -e KODI_ARR_CHORUS_ROOT="$root" "$container" bash -s -- "$action" < "$tmp/99-kodi-arr-shortcut.sh"
        if ((remove)); then
            rm -f "$managed"
            echo "Removed managed startup installer."
        else
            echo "WARNING: temporary install; container recreation removes changes."
        fi
    fi
fi
echo "PASS: operation completed; hard-refresh the Kodi WebUI."
