---
name: chrome-extension-download-hub
description: Serve a local download hub for multiple Chrome extension projects, with per-project ZIP downloads and individual file links. Use when adding a Chrome extension project, running or testing the download server, or understanding this repo's folder structure.
---

# Chrome Extension Download Hub

This repo hosts download pages for personal Chrome extensions from one local server. The server discovers local extension projects under `projects/` and GitHub repositories listed in `sources.json`, then serves a landing page with a ZIP download and individual file links for each project.

## Folder structure

```
.
├── serve.py                  # Generic download server; local projects + GitHub sources
├── sources.json              # GitHub repository URLs to expose
├── Dockerfile                # Container image (copies serve.py and projects/)
├── docker-compose.yml        # Runs the server on host port 8081 -> container 8000
├── .dockerignore             # Excludes cache from the build context
├── README.md                 # Human-readable overview
├── SKILL.md                  # This agent-readable guide
├── .agents/skills/chrome-extension-download-hub/SKILL.md  # Symlink to this file
├── .cache/github/            # Generated cache of fetched GitHub repositories
└── projects/
    └── <slug>/               # Local Chrome extension folder with manifest.json
```

Place local extensions directly under `projects/<slug>/`. The hub does not reference extension folders outside this directory.

`sources.json` currently lists `https://github.com/clayshieh/favicon-customizer` under `"github"`.

## Project rules

- Each local project is a folder `projects/<slug>/` containing the extension files.
- `<slug>` is the entry name. Use a URL-safe slug (lowercase letters, digits, hyphens). It becomes the URL slug, ZIP folder name, and download filename (`<slug>.zip`).
- An entry is discovered only if it resolves to a folder containing `manifest.json`.
- GitHub projects are configured in `sources.json` as `{"github": ["https://github.com/<owner>/<repo>", ...]}` (top-level list of URL strings is also accepted). The repository must contain `manifest.json` at its root.
- A GitHub project's slug is the slugified repo name (e.g. `favicon-customizer`). If it collides with another slug, the server picks `owner-repo` or a numeric suffix.
- Extension files (manifest, scripts, popup, icons, project README) live inside the project folder or GitHub repo, not in the hub.
- Server files (`serve.py`, `Dockerfile`, `docker-compose.yml`, `SKILL.md`) live at the hub root, not inside project folders.
- The server reads `name`, `version`, `description`, `icons`, and `action.default_icon` from `manifest.json` for the landing page.
- Do not put `.zip`, `.pyc`, `.pyo`, dotfiles, or `__pycache__` in project folders; the ZIP builder excludes them anyway.
- `docker-compose.yml` bind-mounts the whole `./projects` directory read-only to `/app/projects`, so local project folders added there appear live in the container without rebuilding. The container has no mounts outside this hub directory.
- GitHub repositories are fetched as ZIP archives from `https://codeload.github.com/<owner>/<repo>/zip/HEAD` (default branch), extracted safely under `.cache/github/<owner>__<repo>/`, and cached for `HUB_REMOTE_TTL` seconds (default 300). `GITHUB_TOKEN` is sent as a Bearer token if set. Stale cache is used if a refresh fails.

## Server behavior

- `serve.py` scans `projects/*` directories/symlinks that contain `manifest.json` and GitHub URLs in `sources.json`.
- It builds a ZIP per project in memory with all project files under `<slug>/`.
- It serves individual project files through `/projects/<slug>/<file>` with path traversal checks.
- Routes:
  - `GET /` (or `/index.html`) — landing page listing all local and GitHub projects.
  - `GET /downloads/<slug>.zip` — ZIP download with `Content-Disposition: attachment; filename="<slug>.zip"`.
  - `GET /projects/<slug>/download.zip` — alias for the same ZIP.
  - `GET /projects/<slug>/<file>` — individual file, e.g. `manifest.json`, `icons/icon128.png`.
- `HEAD` is supported for the landing page, ZIPs, and files.
- Responses use `Cache-Control: no-store` and `X-Content-Type-Options: nosniff`.
- The landing page shows a GitHub link for remote projects; local projects show `projects/<slug>`.

## Commands

Run locally:

```bash
python3 serve.py
python3 serve.py --port 8080
python3 serve.py --host 0.0.0.0 --port 8000
python3 serve.py --open
```

Run in Docker:

```bash
docker compose up --build
docker compose ps
docker compose down
```

The compose service is `extension-downloads`. Host port 8081 maps to container port 8000 because host port 8000 may already be occupied on this machine. The container command binds `serve.py` to `0.0.0.0` so the mapped port is reachable. Compose uses only live host bind mounts (no Docker named volumes): `./projects` at `/app/projects` (read-only), `sources.json` at `/app/sources.json` (read-only), and `./.cache` at `/app/.cache` for fetched GitHub repos. Edit host files directly; the container sees changes live. The container runs as `${HOST_UID:-1000}:${HOST_GID:-1000}` so host bind-mount files stay owned by the host user; set `HOST_UID`/`HOST_GID` if needed.

## Adding a GitHub project

1. Edit `sources.json` and add the repository URL under `"github"`.
2. Ensure the repository root has a Chrome extension `manifest.json` and its files on the default branch.
3. Request the landing page or run `python3 serve.py`; the repo is fetched into `.cache/github/<owner>__<repo>/`.
4. Verify with:

```bash
curl -sS http://127.0.0.1:8000/ | grep 'favicon-customizer'
curl -sS -o /tmp/favicon-customizer.zip http://127.0.0.1:8000/downloads/favicon-customizer.zip
unzip -l /tmp/favicon-customizer.zip
```

Set `HUB_REMOTE_TTL=0` to force a refetch on each project scan, or `HUB_REMOTE_TTL=60` for a shorter cache. Set `GITHUB_TOKEN` for private repositories.

## Adding a new local extension project

1. Create `projects/<slug>/`, or symlink it to an external extension folder (`ln -s ../../<repo> projects/<slug>`).
2. Add a valid Chrome extension `manifest.json` (Manifest V3) inside that target folder.
3. Add the extension's scripts, popup, icons, and optional README inside the same folder.
4. If the project is a symlink outside this repo, exclude `projects/<slug>` in `.dockerignore` and add a read-only volume mount in `docker-compose.yml` for the container path `/app/projects/<slug>`.
5. Run `python3 serve.py` or rebuild Docker; the landing page should list the new project automatically.
6. Verify with:

```bash
curl -sS http://127.0.0.1:8000/ | grep '<slug>'
curl -sS -o /tmp/<slug>.zip http://127.0.0.1:8000/downloads/<slug>.zip
unzip -l /tmp/<slug>.zip
```

## Testing checklist

- Landing page returns 200 and lists all discovered local and GitHub projects.
- ZIP route returns 200, `application/zip`, and attachment filename `<slug>.zip`.
- ZIP contents are under `<slug>/` and include `manifest.json` plus icons/files.
- Individual file route returns the expected content type and bytes.
- Unknown slug or missing file returns 404.
- Path traversal attempts (e.g. `../`) are rejected.
- Invalid GitHub URLs are skipped with a stderr warning; failed fetches use stale cache if present.
- Docker build copies `serve.py` and `projects/`; `./projects`, `sources.json`, and `./.cache` are live host bind mounts (no named volumes); landing page works from the mapped host port and includes the GitHub project.
