<p align="center"><a href="https://github.com/lamb0985/kodi-arr"><img src="static/icon.png" alt="kodi-arr icon" width="128" height="128"></a></p>

# kodi-arr

Centralized Kodi scanning and cleanup manager for Radarr, Sonarr and Lidarr.

**Initial preview — live integration validation required.** Do not enable automated cleaning on a production library until tested against a backup. This service never writes media files or directly modifies MariaDB.

## Deployment

Use compose.yaml. Default WebUI port: 18790. Default authentication: admin/admin; change before any external exposure. REQUIRE_AUTH accepts True/False case-insensitively. Unraid persistent configuration: /mnt/cache/appdata/kodi-arr. Media mount is read-only.

Open http://YOUR-SERVER:18790 and select Settings. Configure Kodi HTTP JSON-RPC and notification WebSocket addresses (normally ws://HOST:9090/jsonrpc), Kodi username/password and source mappings. Enable Kodi remote control and expose its notification port on the LAN if necessary. Example settings are in config.example.json. Test Kodi before enabling webhooks. The test checks HTTP and WebSocket connectivity and scanning status, not actual completion events.

## Arr setup

In Settings > Connect > Webhook set URL to http://YOUR-SERVER:18790/webhook/radarr (or a configured source name such as radarr4k, radarr3d, sonarr, lidarr). Supply the WebUI Basic Auth credentials. Enable import, upgrade, rename and applicable deletion events. Disable file-deletion-for-upgrade events, grabs and health events. Disable native Kodi update/clean once the replacement is validated. Multiple source names of each application type are supported. Map Arr container paths to exact Kodi source paths. No custom scripts or new Arr volume mounts required.

The worker persists jobs in SQLite, merges pending jobs by directory, retries failures up to five attempts and serializes operations with an exclusive worker lock. It subscribes to Kodi notifications before issuing maintenance, requires start and finish events, and checks expected imported paths when supplied. Acknowledgment alone is not completion. Upgrades scan before cleaning to avoid removing an old record before the replacement is found. If scan cannot index a replacement, the job retries and eventually fails rather than cleaning first. Video clean is scoped to the supplied directory; audio clean is global and explicitly disabled by default, as are manual full-library cleans. Enable allow_global_clean only after checking all Kodi sources are accessible. Audio watched/listening state is not preserved; video playcount/resume restoration is best-effort for unambiguous IDs and needs live regression tests. No guarantee of full metadata preservation.

## Limits

Webhook payloads vary by version. Unsupported events or unmapped paths return explicit errors. A source without an expected file path can only be checked for operation completion. The lock coordinates this container only; disable independent Arr maintenance and route scheduled maintenance through the API after validation. External clean activity is not fully observable from Kodi scanning booleans, and notifications do not carry request correlation IDs. Do not run concurrent external maintenance. Missing notifications cause retries/failure, not a success claim. Kodi-specific path encoding and disc images require live tests. This preview has no automatic media availability validation for cleaning; verify Kodi sources manually first.

## API

All endpoints require configured Basic Auth unless disabled. Webhooks accept JSON. Administrative POST/PUT requests require X-Kodi-Arr: 1. GET /api/status, /api/queue, /api/logs, /api/settings; PUT /api/settings; POST /api/test, /api/retry/ID, /api/video/scan, /api/video/clean, /api/video/refresh (also audio). Maintenance requests accept optional directory. Omitting it queues full-library maintenance.

## Publishing

GitHub Actions tests normalization, queue merging and authentication before building AMD64 and ARM64 images. Configure the repository Actions secret DOCKERHUB_TOKEN (the Docker Hub username is fixed to lamb0985) for publishing to lamb0985/kodi-arr. A passing workflow and a registry manifest are required before claiming a published image.

## Application icon

For Unraid Docker templates, Organizr and other dashboards, use the [PNG icon](https://raw.githubusercontent.com/lamb0985/kodi-arr/main/static/icon.png).

## Changelog

- Added consistent application branding, WebUI icon, browser favicon and container icon metadata.

- 0.1.0 preview: webhook normalization, path mappings, persistent queue, Kodi completion notifications, Dracula dashboard, authenticated API, Docker build.
