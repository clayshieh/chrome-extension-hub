# Chrome Extension Download Hub

A small local server that hosts download pages for multiple personal Chrome extensions. Extensions can come from local folders under `projects/` or from GitHub repository URLs listed in `sources.json`. One server discovers them all and serves a landing page with per-project ZIP downloads and individual file links.

Local projects are served from disk; GitHub projects are downloaded from GitHub and cached locally. The server uses only the Python standard library.

## Folder structure

```
.
├── serve.py                  # Generic download server (local + GitHub projects)
├── sources.json              # GitHub repository URLs to expose
├── Dockerfile                # Container image for the server
├── docker-compose.yml        # Runs the server on host port 8081
├── .dockerignore             # Keeps cache out of the image context
├── SKILL.md                  # Agent-readable guide to this structure
├── .cache/github/            # Generated cache of fetched GitHub repositories
└── projects/                 # Local extension folders (bind-mounted live in Docker)
    └── <slug>/               # One Chrome extension folder with manifest.json
```

Place local Chrome extension folders under `projects/<slug>/`. Each folder must contain `manifest.json` at its root.

## GitHub sources

Add repository URLs to `sources.json`:

```json
{
  "github": [
    "https://github.com/clayshieh/favicon-customizer"
  ]
}
```

Acceptable forms include `https://github.com/<owner>/<repo>`, the same with `.git`, or with a trailing slash. Each repository's default branch is downloaded as a ZIP from GitHub's codeload endpoint, extracted under `.cache/github/<owner>__<repo>/`, and discovered if `manifest.json` is at the repository root. The repo name becomes the slug and ZIP filename (e.g. `favicon-customizer.zip`).

- Remote archives are cached for 300 seconds by default; set `HUB_REMOTE_TTL` (seconds) to change that.
- Set `GITHUB_TOKEN` if you need an authenticated GitHub request for private repositories.
- Failed fetches fall back to stale cache if available and are logged to stderr.
- Editing `sources.json` while running with Docker Compose is picked up from the bind-mounted file; otherwise restart/rebuild the server.

## Add a local project

Add a folder under `projects/` whose name is a URL-safe slug (lowercase letters, digits, hyphens), and put a Chrome extension inside it:

```
projects/my-extension/
├── manifest.json
├── ...extension files...
└── icons/...
```

The server only discovers folders that contain `manifest.json`. It reads `name`, `version`, `description`, and icon paths from the manifest to build the landing page. The folder name becomes the project slug, the ZIP folder name, and the download filename (`my-extension.zip`).

For Docker, `docker-compose.yml` bind-mounts the whole `./projects` directory read-only to `/app/projects`, so folders added there appear in the container immediately without rebuilding. The container has no host mounts outside this hub directory.

## Run locally

```bash
python3 serve.py
```

Open <http://127.0.0.1:8000/>. Options:

```bash
python3 serve.py --port 8080     # use a different port
python3 serve.py --host 0.0.0.0  # allow other devices on your network to reach it
python3 serve.py --open          # open the download page in your browser
python3 serve.py --port 0        # pick any free port and print it
```

## Run with Docker

```bash
docker compose up --build
```

Open <http://localhost:8081/> (the compose file maps host port 8081 to the container's port 8000). Everything is live from host bind mounts, with no Docker volumes: `./projects` is mounted at `/app/projects` (read-only), `sources.json` is mounted read-only, and `./.cache` is mounted at `/app/.cache`. Editing those host files is reflected in the container immediately. The container runs as `${HOST_UID:-1000}:${HOST_GID:-1000}` so files written to `./.cache` stay owned by your host user; override `HOST_UID`/`HOST_GID` if your user ID differs. Stop with `docker compose down`.

## Routes

| Route | What it serves |
| --- | --- |
| `GET /` | Landing page listing every discovered project |
| `GET /downloads/<slug>.zip` | ZIP archive for that project, with files inside `<slug>/` |
| `GET /projects/<slug>/download.zip` | Same ZIP archive (alias) |
| `GET /projects/<slug>/<file>` | An individual file from that project, e.g. `manifest.json` or `icons/icon128.png` |

GitHub projects use the same routes with their repo-name slug, e.g. `/downloads/favicon-customizer.zip`.

The ZIP excludes dotfiles, `__pycache__`, `.zip`, `.pyc`, and `.pyo` files. Individual file routes resolve paths safely inside the project folder and reject traversal outside it.

## Install an extension

Download `<slug>.zip`, unzip it, open `chrome://extensions` in Chrome, turn on **Developer mode**, click **Load unpacked**, and select the unzipped `<slug>/` folder.

## Skills file

`SKILL.md` documents the folder structure, project rules, routes, and commands so other agents can understand and extend this repo without guessing. OpenCode can also discover it via the symlinked skill at `.agents/skills/chrome-extension-download-hub/SKILL.md`.
