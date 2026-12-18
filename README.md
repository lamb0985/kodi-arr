<p align="center"><a href="https://github.com/lamb0985/kodi-arr"><img src="static/banner.svg" alt="kodi-arr — Centralized Kodi library maintenance" width="1100"></a></p>

# Kodi-arr

Centralized Kodi scanning and cleanup manager for Radarr, Sonarr and Lidarr.

**Contents:** [Deployment](#deployment) · [Webhook provisioning](#automatic-webhook-provisioning) · [Arr setup](#arr-setup) · [Queue and history](#queue-and-operation-behavior) · [Chorus2 shortcut](#optional-chorus2-shortcut) · [API](#api) · [Limits](#limits) · [Changelog](#changelog)

**Live validation:** a Radarr movie replacement and manual video cleaning completed successfully on Kodi Headless Omega, including user-confirmed playback-state preservation for that test. Sonarr, Lidarr, rename, deletion and other upgrade cases still require independent live validation. Test automated cleaning against a backup. This service never writes media files or directly modifies MariaDB.

## Reconciliation release

The `latest` and `candidate` tags are published from main, with an immutable
`reconcile-<commit-sha>` tag for rollback. Back up the persistent /config volume
and Kodi database before testing. Use a separate test Kodi database or a copied
/config directory when possible; do not run two workers against the same Kodi.
For in-place testing, stop the previous container before changing its image.

Reconciliation runs automatically with no additional environment variables.
For upgrades, Kodi-arr verifies the replacement and preserves playback state
before removing an obsolete record. Sonarr episode cleanup uses exact record
removal rather than native Kodi cleaning. Ambiguous or unsafe operations go to
Needs Attention. Explicit manual global maintenance remains a confirmed operation.
Startup logs and the authenticated status endpoint report the image build commit.
No direct database writes or physical file deletion are performed.

## Deployment

Use compose.yaml. Default WebUI port: 18790. Default authentication: admin/admin; change before any external exposure. REQUIRE_AUTH accepts True/False case-insensitively. Unraid persistent configuration: /mnt/cache/appdata/kodi-arr. Media mount is read-only.

Open http://YOUR-SERVER:18790. The first-run setup opens automatically if Kodi or Arr sources are not configured.

1. Kodi connection: enter HTTP and WebSocket URLs, or use the host/port builder. Kodi's usual ports are 8080 and 9090; use published host ports for Docker. Enter Kodi's own credentials. Enable HTTP remote control and remote control from other systems in Kodi.
2. Click Test connection to check the entered values without saving or starting maintenance.
3. Arr instances: add one entry per Radarr, Sonarr or Lidarr instance. Choose the type and give it a unique name. Add path mappings from the paths reported by Arr to the exact paths stored by Kodi (including NFS/SMB paths even if Kodi substitutes them internally).
4. Review timeout, debounce and global-clean options. Global cleaning is enabled for new installations; existing explicit settings are preserved. Before native cleaning, Kodi lists all relevant library sources and mapped roots. Individual episode reconciliation instead validates only its actual mapped source. Save settings.
5. Use Test API beside each API key, Detect Root Folders if needed, then save and select Auto-Configure Webhook or Auto-Configure All Webhooks. Manual Arr Connect configuration is also supported. Use the kodi-arr Docker AUTH_USER/AUTH_PSWD values, not the Kodi credentials.
6. For a new installation, uncheck the full-trigger option for import-only testing if necessary. Verify completion in History and the Kodi record, then enable the recommended triggers after validating cleanup and playback state.

Existing JSON settings load into the form automatically. Advanced JSON import/export remains available. The example configuration is optional, not required. The [Unraid template](unraid/kodi-arr.xml) is available for native Docker installation.

### Docker logs

Startup, worker status, one-minute idle heartbeats, settings saves, webhook requests, connection tests and job transitions are written to Docker stdout and the rotating file under /config/logs/kodi-arr.log. In Unraid open the container's Logs window; the WebUI Logs tab shows the persistent application log. Credentials and request bodies are not included in request diagnostics.

## Automatic webhook provisioning

In Settings, enter each Arr URL and API key (Arr Settings → General → Security), and a kodi-arr base URL reachable from Arr. Save settings. Test API verifies unsaved connection details; Detect Root Folders discovers media paths; complete their Kodi mappings and save again. Detect Existing Webhook checks for an exact URL or managed name match. Auto-Configure Webhook fetches the live schema, tests delivery and creates or updates the matching connection. Auto-Configure All Webhooks repeats this for each instance. Test Webhook uses the existing notification ID and saved fields, or tests the proposed configuration without saving if no matching webhook exists. Updating an existing webhook includes its ID before testing to avoid duplicate-name validation. Remove Webhook is available separately. Upstream HTTP errors include recognized, sanitized validation details; raw upstream responses and attempted credential values are not logged. Only matching Webhook implementations are changed; unrelated notification connections are untouched. Multiple matches block changes. Credentials are taken from Docker environment variables. API keys are stored in the protected config file. The default provisioning mode selects all supported recommended triggers; uncheck the full trigger option for import-only testing. The saved webhook is read back to verify the URL and trigger values, and any explicit disabled state is reported as a failure. Existing manual configuration remains supported.

Upgrade deletion events register persistent pending notices without cleaning; upgrade and rename payloads preserve explicit previous/deleted paths, and playback state is captured before the scan. Manual interaction events register attention notices without maintenance. Matching imports link notices to the persistent queue; only successful completion of all linked jobs clears them. Failed, cancelled, or unrelated jobs do not clear notices. Manual interaction notices require matching download evidence, and retag notices remain manual. Older directory-only upgrade notices are cleared only when a unique verified refresh at that exact source and directory follows the notice and no competing unresolved operation exists. Uncorrelated notices remain until dismissed. Pending notices do not expire automatically.

## Arr setup

Repeat these steps in **each** Radarr, Sonarr and Lidarr instance. No custom scripts, Docker socket access or additional Arr volume mounts are needed.

1. In kodi-arr Settings, add the instance, select its application type and map its Arr media paths to the paths stored in Kodi. Save the configuration.
2. In the Arr application, open **Settings → Connect → + → Webhook**.
3. Enter the following connection details.

| Field | Value |
| --- | --- |
| Name | kodi-arr |
| URL | Copy the instance's generated URL from kodi-arr Settings |
| Method (if displayed) | POST |
| Username | Your kodi-arr Docker `AUTH_USER` |
| Password | Your kodi-arr Docker `AUTH_PSWD` |

If `REQUIRE_AUTH=False`, leave the webhook credentials empty. Do not use Kodi's own credentials here. Use an address reachable from the Arr container; if the copied browser URL is not reachable, substitute the kodi-arr server's LAN address or reachable Docker hostname.

### Example instance URLs

These are examples, not mandatory container names. The endpoint suffix must exactly match the configured instance identifier (case-sensitive). Each instance needs its own Connect entry.

| Instance | URL |
| --- | --- |
| Radarr | `http://YOUR-SERVER:18790/webhook/radarr` |
| Radarr 4K | `http://YOUR-SERVER:18790/webhook/radarr4k` |
| Radarr 3D | `http://YOUR-SERVER:18790/webhook/radarr3d` |
| Sonarr | `http://YOUR-SERVER:18790/webhook/sonarr` |
| Sonarr Anime | `http://YOUR-SERVER:18790/webhook/sonarranime` |
| Lidarr | `http://YOUR-SERVER:18790/webhook/lidarr` |

### Notification triggers

**Initial testing:** enable only the import trigger. **Normal operation:** after testing cleanup and watch-state preservation against a backup, enable the additional triggers marked Yes below. Leave other triggers disabled. Labels and available options vary by Arr version; enable only the corresponding options actually offered by your Webhook integration.

#### Radarr (including 4K and 3D instances)

| Notification trigger | Enable initially | After validation | Kodi-arr operation |
| --- | --- | --- | --- |
| On Import (or On File Import) | Yes | Yes | Scan movie directory |
| On Upgrade (or On File Upgrade) | No | Yes | Scan, then clean |
| On Rename | No | Yes | Scan, then clean |
| On Movie Delete | No | Yes | Clean if media deleted |
| On Movie File Delete | No | Yes | Clean |
| On Movie File Delete For Upgrade | No | Yes | Register pending upgrade; no cleaning |
| On Manual Interaction Required | No | Yes | Persistent attention notice; no maintenance |
| On Grab | No | No | No media imported yet |
| On Movie Added | No | No | Not a media import |
| On Health Issue / Restored | No | No | Not library maintenance |
| On Application Update | No | No | Not library maintenance |

[Radarr Connect documentation](https://wiki.servarr.com/radarr/settings#connect)

#### Sonarr (including Anime instances)

| Notification trigger | Enable initially | After validation | Kodi-arr operation |
| --- | --- | --- | --- |
| On Import (or On File Import) | Yes | Yes | Scan series directory |
| On Upgrade (or On File Upgrade) | No | Yes | Scan, then clean |
| On Rename | No | Yes | Scan, then clean |
| On Series Delete | No | Yes | Clean if media deleted |
| On Episode File Delete | No | Yes | Clean |
| On Episode File Delete For Upgrade | No | Yes | Register pending upgrade; no cleaning |
| On Import Complete (if offered) | No | No | Avoid redundant import notifications |
| On Manual Interaction Required | No | Yes | Persistent attention notice; no maintenance |
| On Grab | No | No | No media imported yet |
| On Series Added | No | No | Not a media import |
| On Health Issue / Restored | No | No | Not library maintenance |
| On Application Update | No | No | Not library maintenance |

[Sonarr Connect documentation](https://wiki.servarr.com/sonarr/settings#connect)

#### Lidarr

| Notification trigger (where available) | Enable initially | After validation | Kodi-arr operation |
| --- | --- | --- | --- |
| On Import / Album Import | Yes | Yes | Scan imported album directory |
| On Upgrade | No | Yes | Scan, then global audio clean |
| On Rename | No | Yes | Scan, then global audio clean |
| On Artist Delete | No | Yes | Global audio clean if media deleted |
| On Album Delete | No | Yes | Global audio clean if media deleted |
| On Track File Delete | No | Yes | Global audio clean |
| On Track File Delete For Upgrade | No | Yes | Register pending upgrade; no cleaning |
| On Track Retag | No | No | Not a forced metadata refresh |
| On Manual Interaction Required (if available) | No | Yes | Persistent attention notice; no maintenance |
| On Grab / Release Grab | No | No | No media imported yet |
| On Artist Added | No | No | Not a media import |
| On Health Issue / Restored | No | No | Not library maintenance |
| On Application Update | No | No | Not library maintenance |

[**Lidarr Connect documentation**](https://wiki.servarr.com/lidarr/settings#connect). Some Lidarr versions do not expose all listed events; these are conditional recommendations, not a claim that every option exists. Audio clean is global, and listening history restoration is not implemented.

### Test and activate

1. Click **Test** in the Arr Webhook dialog, then **Save**. A successful test returns HTTP 200 with no queued job. The kodi-arr Logs tab and Docker logs should show the source and Test event.
2. Before the first real import test, disable native Kodi Connect Update Library and Clean Library for that instance to avoid overlapping operations. Other notification-only connections can remain enabled.
3. Import one new media item. Confirm the job appears in Queue, transitions to running and completes only after Kodi completion notifications. Verify the item in Kodi and confirm its stored path matches the intended mapping.
4. Test an upgrade, rename and deletion separately against a backed-up library before enabling the corresponding triggers on production instances. Check for stale entries and verify watched/resume state.
5. Repeat for every instance. A successful webhook Test proves HTTP delivery and authentication, not real event compatibility or scan completion.

### Manual maintenance

Each Dashboard action has a **?** help button. Scan discovers new items; Clean removes obsolete library records; Refresh scans, waits for completion, then cleans and attempts video watch-state restoration. Manual actions target the entire corresponding library and require confirmation. Refresh is not forced metadata or artwork scraping. Global cleaning is enabled by default for new installations, and existing saved settings are preserved. Source preflight checks run before cleaning.

## Queue and operation behavior

Queue displays pending, running, awaiting retry and unresolved failed jobs only. Completed, cancelled and failed jobs appear in paginated History, with creation/finish timestamps and last-attempt duration when recorded. Dismiss or Dismiss All Failed removes failures from the active queue without deleting history. Cancel removes queued/retrying jobs into History. Stop Retry requests a running job stop at a safe boundary, without interrupting Kodi or scheduling more retries. Clear Queue cancels all waiting jobs, dismisses unresolved failures and requests running work stop at a safe boundary. It preserves History and media; a running operation remains visible until it finishes or times out. Clear History permanently removes completed, cancelled and dismissed records only. History retention defaults to 30 days; select minutes, hours or days in Settings, or set 0 for indefinite retention. The existing JSON key history_retention_days accepts fractional days for compatibility. Retry All Failed requeues unresolved failures only, leaving dismissed records and active operations unchanged. Unresolved failures and active jobs are never pruned. Legacy completion timestamps and durations are unknown and are not fabricated; legacy completed jobs without timestamps are preserved until explicitly cleared. Existing SQLite records are migrated in place.

The worker persists jobs in SQLite with additive migrations, per-job phases,
snapshots, last errors, scan checkpoints, source-scoped event evidence and
cancellation flags. Duplicate active webhook payloads are deduplicated. Distinct webhook payloads,
event types and attempted jobs remain separate, so deletion evidence is never
lost through merging. Compatible untouched manual scans may merge. HTTP RPC timeout is configurable
(default 60 seconds); the operation timeout remains separate. Running-job
heartbeats continue while waiting for Kodi.

New imports scan only the mapped target, verify file visibility and indexing,
and skip scanning only if the expected files are both visible and indexed.
Upgrade/rename work snapshots old records, scans replacement files, verifies
actual obsolete paths against their configured root and parent listings, and
reconciles only explicit old paths or uniquely matched legacy replacements.
An unavailable or empty listing, a changed identity, missing replacement or
ambiguous evidence never authorizes removal. Video episode removals use
individual Kodi library IDs and verify the result. Movie removal via
RemoveMovie is deliberately avoided on Omega because it can cascade to other
video assets which its JSON-RPC schema cannot reliably enumerate. When enabled,
Radarr uses a targeted native movie clean with full video source preflight
instead; cross-folder movie moves require manual review. Whole series
deletions reconcile known episodes and require review of the series container
because it may have multiple linked paths.

Music cleanup is global in Kodi. Stale tracks are deferred for 60 seconds,
pending music scans take precedence, and subsequent jobs verify whether a
previous cleanup already removed their obsolete records. Global cleanup is
only performed when enabled and all relevant roots pass preflight. Album
deletion is matched by MusicBrainz album ID, not artist name alone. Missing
identity or path evidence requires review. Legacy music deletion jobs without saved album evidence can recover exactly one wholly missing MusicBrainz album in the original directory. Before native global audio cleaning, all unrelated indexed tracks must be positively visible; ambiguous or partial deletions require review. Other legacy deletions without explicit evidence require review. Legacy playback snapshots are augmented only from matching surviving Kodi records; original captured playback values are never overwritten.

Playback restoration uses matching movie identifiers, Kodi show ID plus
season/episode, or MusicBrainz track and album IDs. Populated replacement
playback state is not overwritten, and writes are read back. Kodi has no
atomic compare-and-set for cross-client state, so concurrent playback remains
a limitation. Metadata and artwork are not guaranteed to be preserved.
When native cleaning is submitted but completion is uncertain, queue
processing pauses until the operator confirms Kodi has actually finished.
Clear Queue and Clear History do not implicitly acknowledge this uncertainty.

## Limits

Live validation in the former preview release confirmed the replacement and obsolete
record identification. Actual removal, playback preservation, and the remaining
Arr integration cases still require live validation. Kodi JSON-RPC does not provide operation
correlation IDs or a reliable clean-idle boolean. Native cleanup may touch
database paths beyond its initial target. Kodi source preflight cannot
guarantee all nested paths remain available during a native clean. Kodi's
record APIs are paginated and restricted to the applicable media family
where possible, but still enumerate that family when exact-path filters are
not available. Multi-version movies, whole-series containers, missing
MusicBrainz IDs, unsupported paths, and ambiguous moves may require human
review. Kodi-arr does not silently fall back to a broader operation.

## API

All endpoints require configured Basic Auth unless disabled. Webhooks accept JSON. Administrative POST/PUT requests require X-Kodi-Arr: 1. GET /api/status, /api/queue, /api/history?page=1, /api/logs, /api/settings; PUT /api/settings; POST /api/test, /api/retry/ID, /api/jobs/dismiss/ID, /api/jobs/dismiss-all, /api/jobs/cancel/ID, /api/jobs/clear, /api/jobs/acknowledge-clean/ID (requires confirmed=true), /api/history/clear, /api/video/scan, /api/video/clean, /api/video/refresh (also audio). Maintenance requests accept optional directory. Omitting it queues full-library maintenance.

## Publishing

GitHub Actions tests normalization, queue merging and authentication before building AMD64 and ARM64 images. Configure the repository Actions secret DOCKERHUB_TOKEN (the Docker Hub username is fixed to lamb0985) for publishing to lamb0985/kodi-arr. A passing workflow and a registry manifest are required before claiming a published image.

## Optional Chorus2 shortcut

Add the updated Kodi-arr composite icon as an external link in Kodi's existing Chorus2 web interface. This does not replace Chorus2, modify its compiled JavaScript, or redirect Kodi maintenance actions.

**Install or repair directly from the host terminal:** Paste the following block on the Linux or Docker host. It retrieves and executes the current [host-side installer](integrations/chorus2/setup.sh), with no manual download or container shell required. It automatically repairs the legacy literal newline in saved URLs. Add options to the `bash "$tmp"` invocation to select a container, mode or URL. Bash and Python 3 are required for native mode; Docker mode uses Python 3 inside Kodi.

```bash
bash <<'BASH'
log=$(mktemp /tmp/kodi-arr-setup.XXXXXX) || exit 1
(
    set -euo pipefail
    tmp=$(mktemp)
    trap 'rm -f "$tmp"' EXIT
    curl -fsSL --max-time 60 https://raw.githubusercontent.com/lamb0985/kodi-arr/main/integrations/chorus2/setup.sh -o "$tmp"
    bash -n "$tmp"
    bash "$tmp" </dev/tty
) 2>&1 | tee "$log"
status=${PIPESTATUS[0]}
echo "Exit status: $status" | tee -a "$log"
if [ -n "${WAYLAND_DISPLAY:-}" ] && command -v wl-copy >/dev/null && wl-copy < "$log"; then
    echo "PASS: Wayland clipboard copied."
elif [ -n "${DISPLAY:-}" ] && command -v xclip >/dev/null && xclip -selection clipboard < "$log"; then
    echo "PASS: X11 clipboard copied."
elif [ -n "${DISPLAY:-}" ] && command -v xsel >/dev/null && xsel --clipboard --input < "$log"; then
    echo "PASS: X11 clipboard copied."
elif command -v pbcopy >/dev/null && pbcopy < "$log"; then
    echo "PASS: macOS clipboard copied."
elif command -v clip.exe >/dev/null && clip.exe < "$log"; then
    echo "PASS: Windows clipboard copied."
elif command -v powershell.exe >/dev/null && powershell.exe -NoProfile -Command 'Set-Clipboard -Value ([Console]::In.ReadToEnd())' < "$log"; then
    echo "PASS: PowerShell clipboard copied."
elif command -v base64 >/dev/null && [ -w /dev/tty ]; then
    if printf '\033]52;c;%s\007' "$(base64 < "$log" | tr -d '\r\n')" > /dev/tty; then
        echo "OSC52 sent; clipboard acceptance unverified."
    else
        echo "ERROR: OSC52 transfer failed."
    fi
else
    echo "ERROR: All clipboard methods failed."
fi
echo "Complete stdout/stderr: $log"
exit "$status"
BASH
```

| Installation | Setup options |
| --- | --- |
| Native Linux Kodi / Kodi Headless | `--native` |
| Docker / Unraid Kodi Headless | `--docker` |
| Specific Docker container | `--container NAME` |
| Custom Chorus2 path | `--root PATH` |
| Custom Kodi profile (host or container) | `--profile PATH` |
| Explicit browser-reachable kodi-arr URL | `--url URL` |
| Temporary Docker install | `--no-persist` |
| Remove shortcut | `--remove` |

### Native Linux

Run the host setup command above with the native option, optionally specifying the Chorus2 directory and Kodi profile. Run with appropriate filesystem permissions. The installer discovers common system installation directories and candidate Kodi profiles, including the invoking user's home, and prompts if multiple are found. Nonstandard paths can be supplied interactively or with explicit options. A native Kodi package update may replace the customized HTML, so rerun setup after such an update. No automatic system service is installed.

### Docker / Unraid

Run the host setup command above on the Docker host with the Docker option. It detects compatible running containers using silent Python filesystem probes, including renamed containers. It discovers Chorus2 and Kodi profile directories from common install locations, runtime home directories and inspected container mount destinations, then prompts for selection when ambiguous. Nonstandard paths can be supplied interactively or with `--root` and `--profile`. It runs the patch internally using Docker exec. No manual container shell is required.

For persistence, the container must have a writable host bind mount at /custom-cont-init.d and support LinuxServer-style startup scripts. The setup installs the managed startup script there automatically. For other Docker images without this hook, use the temporary installation option or configure a suitable startup hook yourself. The underlying [startup patcher](integrations/chorus2/99-kodi-arr-shortcut.sh) remains available for advanced use inside the container; it is not the recommended host entry point.

### URL and removal

Specify the actual URL accessible from the browser, especially when using reverse proxies. On first interactive setup the installer prompts for the browser-reachable destination URL if none is saved or supplied. Leave it blank to use the current browser hostname and protocol with port 18790. The explicit URL is saved in the Kodi profile. Hard-refresh Chorus2 after installation.

Run setup again in the same mode with the remove option to remove only the managed shortcut assets and HTML reference. Docker mode also removes the managed startup installer. Original HTML backups are retained; the original compiled JavaScript is never changed.

The original Docker-host installation procedure was verified on Kodi Headless Omega. The unified host installer and native Linux mode require additional live validation. Other web skins are not supported.

## Application icon

For Unraid Docker templates, Organizr and other dashboards, use the [PNG icon](https://raw.githubusercontent.com/lamb0985/kodi-arr/main/static/icon.png).

## Branding and artwork

The banner and application icon incorporate original upstream Kodi, Radarr, Sonarr and Lidarr PNG artwork rather than approximated marks. The project wordmark is white and capitalized as Kodi-arr. Docker image and repository identifiers remain lowercase. The Chorus2 installer embeds the updated composite SVG and requires no network access at startup.

- [Kodi artwork](https://github.com/xbmc/xbmc/blob/master/media/icon80x80.png)
- [Radarr artwork](https://github.com/Radarr/Radarr/blob/develop/Logo/256.png)
- [Sonarr artwork](https://github.com/Sonarr/Sonarr/blob/develop/Logo/256.png)
- [Lidarr artwork](https://github.com/Lidarr/Lidarr/blob/develop/Logo/256.png)

## File permissions

The container defaults to `UMASK=002`, applied before creating configuration and log directories and inherited by the Kodi-arr process. New directories created with ordinary permissions are `775`; regular files created with ordinary permissions are `664`. Explicit security permissions (such as `600` for saved settings) remain unchanged. Override the mask through the `UMASK` environment variable (quote the octal value in Compose). Existing permissions, Docker-created mount roots and permissions imposed by the host filesystem are not changed by the umask.

## Changelog

- Resolve associated attention/upgrade notices only after verified job completion, including multi-folder imports, late notifications and unambiguous legacy rows; keep unrelated notices.

- Migrate old queue playback snapshots from matching Kodi records and recover unambiguous legacy Lidarr album deletions with a global music-scope safety check.

- Enable automatic reconciliation without a preview setting; retain playback and path verification and add the image build commit to startup logs and the status API.

- Reconciliation release: preserve explicit old-file evidence; source-isolated jobs, phase checkpoints, positive path verification, individual episode removal, conservative native movie/music fallback, playback readback, independent heartbeat, native-clean uncertainty barrier, automatic reconciliation and latest/candidate image publishing.

- Add Clear Queue, individual cancellation and stop-retry controls with persisted cancellation history; checkpoint verified upgrade scans, skip provably unnecessary cleaning, verify targeted video refresh results after missing clean notifications, and log specific missing notification phases.

- Fix false webhook-test failures across Radarr, Sonarr and Lidarr: test the saved notification with its ID, assign existing IDs before provisioning tests, and report sanitized upstream validation errors.

- Reorganize Arr integration cards with official icons, grouped controls and contextual help; add selectable history retention units, bounded scrollable logs and Retry All Failed. Compose and Unraid retain their existing unless-stopped restart policy.

- Portable Chorus2 setup: discover Kodi roots and profiles from common paths and Docker mount metadata, silence unrelated container probes, prompt for ambiguous or custom paths and initial URL, and offer temporary installation when the supported persistent startup hook is unavailable.

- Default to `UMASK=002` with a validated environment override in the entrypoint, Compose and Unraid template.

- Correct the Chorus2 HTML bundle-reference regular expression and HTML insertion newline; retain the installation, repair, repeat and removal regression tests.

- Fix Chorus2 Docker filesystem checks, repair malformed persisted URLs automatically, verify destination readback, and provide a paste-ready host CLI installation command.

- Redesign the dashboard with responsive navigation, grouped status cards, configuration and attention panels, and maintenance tiles. Use white Kodi-arr lettering and original upstream artwork in the banner, app icon and Chorus2 shortcut.

- Unified host-side Chorus2 installer with native Linux and Docker modes, container selection, persistent Docker setup, configurable locations and removal.

- Shared Dracula-themed WebUI and README banner using the original application icon; optional persistent icon-only Chorus2 shortcut with configurable URL and uninstall support.

- Separate active Queue and paginated History; add failure dismissal, safe history clearing, retention, timestamps and attempt duration.

- Deduplicate equivalent NFS, SMB and local media roots with or without trailing slashes before cleaning preflight, retaining the original Kodi directory path and all availability safeguards.

- Exclude Kodi-discovered virtual add-on and database sources from filesystem preflight checks; retain checks for every mapped media root and block cleaning when no physical roots remain.

- Correct webhook trigger capability mapping, enable recommended triggers by default, verify saved webhooks, and separate draft API testing from root discovery.

- Automatic Arr webhook provisioning, root discovery, pending upgrade and manual interaction notices.

- Added contextual maintenance help and detailed per-application webhook setup and notification trigger tables.

- Enable global cleaning by default for new installations; preserve existing opt-outs, check Kodi source availability before cleaning, and specify video content type for targeted cleans.

- Graphical first-run setup, connection URL builder, draft connection tests, multiple instance/path editors, webhook URL copying, optional JSON editor, and startup/queue Docker diagnostics.

- Added consistent application branding, WebUI icon, browser favicon and container icon metadata.

- 0.1.0 preview: webhook normalization, path mappings, persistent queue, Kodi completion notifications, Dracula dashboard, authenticated API, Docker build.
