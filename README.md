<p align="center"><a href="https://github.com/lamb0985/kodi-arr"><img src="static/icon.png" alt="kodi-arr icon" width="128" height="128"></a></p>

# kodi-arr

Centralized Kodi scanning and cleanup manager for Radarr, Sonarr and Lidarr.

**Initial preview — live integration validation required.** Do not enable automated cleaning on a production library until tested against a backup. This service never writes media files or directly modifies MariaDB.

## Deployment

Use compose.yaml. Default WebUI port: 18790. Default authentication: admin/admin; change before any external exposure. REQUIRE_AUTH accepts True/False case-insensitively. Unraid persistent configuration: /mnt/cache/appdata/kodi-arr. Media mount is read-only.

Open http://YOUR-SERVER:18790. The first-run setup opens automatically if Kodi or Arr sources are not configured.

1. Kodi connection: enter HTTP and WebSocket URLs, or use the host/port builder. Kodi's usual ports are 8080 and 9090; use published host ports for Docker. Enter Kodi's own credentials. Enable HTTP remote control and remote control from other systems in Kodi.
2. Click Test connection to check the entered values without saving or starting maintenance.
3. Arr instances: add one entry per Radarr, Sonarr or Lidarr instance. Choose the type and give it a unique name. Add path mappings from the paths reported by Arr to the exact paths stored by Kodi (including NFS/SMB paths even if Kodi substitutes them internally).
4. Review timeout, debounce and global-clean options. Global cleaning is enabled for new installations; existing explicit settings are preserved. Before every clean, Kodi lists its relevant library sources and configured mapping roots. Save settings.
5. Copy each generated webhook URL into the corresponding Arr Connect Webhook. Use the kodi-arr Docker AUTH_USER/AUTH_PSWD values, not the Kodi credentials. Test the webhook.
6. Start with a new import; verify queue completion and the Kodi record. Do not enable upgrade/delete processing until live cleanup and watch-state behavior have been validated.

Existing JSON settings load into the form automatically. Advanced JSON import/export remains available. The example configuration is optional, not required. The [Unraid template](unraid/kodi-arr.xml) is available for native Docker installation.

### Docker logs

Startup, worker status, one-minute idle heartbeats, settings saves, webhook requests, connection tests and job transitions are written to Docker stdout and the rotating file under /config/logs/kodi-arr.log. In Unraid open the container's Logs window; the WebUI Logs tab shows the persistent application log. Credentials and request bodies are not included in request diagnostics.

## Arr setup

In Settings > Connect > Webhook set URL to http://YOUR-SERVER:18790/webhook/radarr (or a configured source name such as radarr4k, radarr3d, sonarr, lidarr). Supply the WebUI Basic Auth credentials. Enable import, upgrade, rename and applicable deletion events. Disable file-deletion-for-upgrade events, grabs and health events. Disable native Kodi update/clean once the replacement is validated. Multiple source names of each application type are supported. Map Arr container paths to exact Kodi source paths. No custom scripts or new Arr volume mounts required.

The worker persists jobs in SQLite, merges pending jobs by directory, retries failures up to five attempts and serializes operations with an exclusive worker lock. It subscribes to Kodi notifications before issuing maintenance, requires start and finish events, and checks expected imported paths when supplied. Acknowledgment alone is not completion. Upgrades scan before cleaning to avoid removing an old record before the replacement is found. If scan cannot index a replacement, the job retries and eventually fails rather than cleaning first. Video clean is scoped to the supplied directory with the corresponding movies/tvshows content type; audio clean is global. Global cleaning defaults to enabled for new installations, but existing explicit false settings remain unchanged. Before any clean, Kodi must enumerate its relevant sources and successfully list a nonempty directory at every source and configured mapping root. Failed or empty listings block cleaning and trigger normal queue retries. Manual Dashboard actions retain confirmation; webhooks are unattended. Audio watched/listening state is not preserved; video playcount/resume restoration is best-effort for unambiguous IDs and needs live regression tests. No guarantee of full metadata preservation.

## Limits

Webhook payloads vary by version. Unsupported events or unmapped paths return explicit errors. A source without an expected file path can only be checked for operation completion. The lock coordinates this container only; disable independent Arr maintenance and route scheduled maintenance through the API after validation. External clean activity is not fully observable from Kodi scanning booleans, and notifications do not carry request correlation IDs. Do not run concurrent external maintenance. Missing notifications cause retries/failure, not a success claim. Kodi-specific path encoding and disc images require live tests. Source preflight is conservative: intentionally empty roots also block cleaning. A successful root listing cannot prove that every nested mount or file is accessible, or prevent a source outage after the check. Keep backups and validate against your Kodi version before production use.

## API

All endpoints require configured Basic Auth unless disabled. Webhooks accept JSON. Administrative POST/PUT requests require X-Kodi-Arr: 1. GET /api/status, /api/queue, /api/logs, /api/settings; PUT /api/settings; POST /api/test, /api/retry/ID, /api/video/scan, /api/video/clean, /api/video/refresh (also audio). Maintenance requests accept optional directory. Omitting it queues full-library maintenance.

## Publishing

GitHub Actions tests normalization, queue merging and authentication before building AMD64 and ARM64 images. Configure the repository Actions secret DOCKERHUB_TOKEN (the Docker Hub username is fixed to lamb0985) for publishing to lamb0985/kodi-arr. A passing workflow and a registry manifest are required before claiming a published image.

## Application icon

For Unraid Docker templates, Organizr and other dashboards, use the [PNG icon](https://raw.githubusercontent.com/lamb0985/kodi-arr/main/static/icon.png).

## Changelog

- Enable global cleaning by default for new installations; preserve existing opt-outs, check Kodi source availability before cleaning, and specify video content type for targeted cleans.

- Graphical first-run setup, connection URL builder, draft connection tests, multiple instance/path editors, webhook URL copying, optional JSON editor, and startup/queue Docker diagnostics.

- Added consistent application branding, WebUI icon, browser favicon and container icon metadata.

- 0.1.0 preview: webhook normalization, path mappings, persistent queue, Kodi completion notifications, Dracula dashboard, authenticated API, Docker build.
