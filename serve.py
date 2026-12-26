#!/usr/bin/env python3
"""Serve a local download hub for multiple Chrome extension projects.

Usage:
    python3 serve.py
    python3 serve.py --port 8080
    python3 serve.py --host 0.0.0.0 --port 8000

Chrome extension projects live in ./projects/<slug>/ and must contain a
manifest.json. GitHub repository URLs listed in ./sources.json are fetched and
cached under ./.cache/github/. The server offers a ZIP download plus individual
file downloads for each project.

Uses only the Python standard library.
"""

import argparse
import html
import io
import json
import mimetypes
import os
import re
import shutil
import socket
import sys
import tempfile
import threading
import time
import urllib.request
import webbrowser
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

ROOT = Path(__file__).resolve().parent
PROJECTS_DIR = ROOT / "projects"
SOURCES_FILE = ROOT / "sources.json"
CACHE_DIR = ROOT / ".cache" / "github"
EXCLUDED_DIRS = {"__pycache__"}
EXCLUDED_SUFFIXES = {".zip", ".pyc", ".pyo"}
EXCLUDED_NAMES = {"serve.py", "Dockerfile", "docker-compose.yml", "SKILL.md"}
MAX_REMOTE_BYTES = 100 * 1024 * 1024
MAX_REMOTE_UNCOMPRESSED = 250 * 1024 * 1024

try:
    REMOTE_TTL = max(0, int(os.environ.get("HUB_REMOTE_TTL", "300")))
except ValueError:
    REMOTE_TTL = 300

_REMOTE_LOCK = threading.Lock()


def collect_files(project_dir):
    """Return extension files in a project folder, relative to that folder."""
    files = []
    for path in project_dir.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(project_dir)
        if any(part.startswith(".") or part in EXCLUDED_DIRS for part in rel.parts):
            continue
        if rel.name in EXCLUDED_NAMES or path.suffix.lower() in EXCLUDED_SUFFIXES:
            continue
        files.append(rel)
    return sorted(
        files,
        key=lambda p: (p.as_posix() != "manifest.json", len(p.parts), p.as_posix().lower()),
    )


def pick_icon(manifest, project_dir):
    """Pick the best available icon path from the manifest, or return None."""
    candidates = []
    icons = manifest.get("icons")
    if isinstance(icons, dict):
        for key in ("128", "48", "32", "16"):
            value = icons.get(key)
            if isinstance(value, str):
                candidates.append(value)
    action = manifest.get("action")
    if isinstance(action, dict):
        default_icon = action.get("default_icon")
        if isinstance(default_icon, dict):
            for key in ("128", "48", "32", "16"):
                value = default_icon.get(key)
                if isinstance(value, str):
                    candidates.append(value)

    for candidate in candidates:
        rel = Path(candidate)
        if rel.is_absolute() or any(part in ("..", "") for part in rel.parts):
            continue
        if (project_dir / rel).is_file():
            return rel.as_posix()
    return None


def build_project(slug, project_dir, source, source_url=None):
    """Build a project record from a folder containing manifest.json."""
    manifest_path = project_dir / "manifest.json"
    if not manifest_path.is_file():
        return None
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(manifest, dict):
        return None

    return {
        "slug": slug,
        "dir": project_dir,
        "name": str(manifest.get("name") or slug),
        "version": str(manifest.get("version") or ""),
        "description": str(manifest.get("description") or ""),
        "icon": pick_icon(manifest, project_dir),
        "files": collect_files(project_dir),
        "source": source,
        "source_url": source_url,
    }


def slugify(value):
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug or "project"


def load_github_sources():
    """Return GitHub URLs from sources.json (github list or top-level list)."""
    if not SOURCES_FILE.is_file():
        return []
    try:
        raw = json.loads(SOURCES_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"[hub] Could not read {SOURCES_FILE.name}: {exc}", file=sys.stderr)
        return []

    if isinstance(raw, dict):
        entries = raw.get("github", [])
    elif isinstance(raw, list):
        entries = raw
    else:
        return []
    if isinstance(entries, str):
        entries = [entries]
    if not isinstance(entries, list):
        print("[hub] sources.json: 'github' must be a list of URLs", file=sys.stderr)
        return []

    urls = []
    seen = set()
    for entry in entries:
        value = entry.get("url") if isinstance(entry, dict) else entry
        if not isinstance(value, str):
            continue
        value = value.strip()
        if value and value not in seen:
            seen.add(value)
            urls.append(value)
    return urls


def parse_github_url(raw_url):
    """Parse https://github.com/<owner>/<repo>[.git] into (owner, repo)."""
    text = raw_url.strip()
    if not text:
        return None
    if "://" not in text:
        text = "https://" + text
    try:
        parsed = urlsplit(text)
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https"):
        return None
    if parsed.netloc.lower() not in ("github.com", "www.github.com"):
        return None
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) < 2:
        return None
    owner, repo = parts[0], parts[1]
    if repo.endswith(".git"):
        repo = repo[:-4]
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", owner) or not re.fullmatch(r"[A-Za-z0-9_.-]+", repo):
        return None
    if owner in (".", "..") or repo in (".", ".."):
        return None
    return owner, repo


def _download_github_zip(owner, repo):
    url = f"https://codeload.github.com/{quote(owner, safe='')}/{quote(repo, safe='')}/zip/HEAD"
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "ExtensionDownloadHub/1.0"},
    )
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(request, timeout=30) as response:
        data = response.read(MAX_REMOTE_BYTES + 1)
    if len(data) > MAX_REMOTE_BYTES:
        raise ValueError("archive exceeds size limit")
    return data


def _extract_github_zip(data, dest):
    """Extract a GitHub ZIP into dest, stripping its top-level folder safely."""
    dest_root = dest.resolve()
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        infos = archive.infolist()
        total_size = sum(info.file_size for info in infos)
        if total_size > MAX_REMOTE_UNCOMPRESSED:
            raise ValueError("uncompressed archive exceeds size limit")

        top_levels = set()
        for info in infos:
            name = info.filename
            if name.startswith("/") or "\\" in name:
                raise ValueError("unsafe archive path")
            parts = [part for part in name.split("/") if part]
            if any(part == ".." for part in parts):
                raise ValueError("unsafe archive path")
            if parts:
                top_levels.add(parts[0])

        strip_top = len(top_levels) == 1
        top = next(iter(top_levels)) if strip_top else None

        for info in infos:
            parts = [part for part in info.filename.split("/") if part]
            if strip_top:
                if not parts or parts[0] != top:
                    continue
                parts = parts[1:]
            if not parts:
                continue
            if any(part in ("..", "") for part in parts):
                raise ValueError("unsafe archive path")

            target = (dest / Path(*parts)).resolve()
            try:
                target.relative_to(dest_root)
            except ValueError:
                raise ValueError("unsafe archive path")

            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue

            # Skip symlink entries from the archive.
            mode = (info.external_attr >> 16) & 0o170000
            if mode == 0o120000:
                continue

            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as source, open(target, "wb") as output:
                shutil.copyfileobj(source, output)


def _cache_is_fresh(cache_dir):
    if not (cache_dir / "manifest.json").is_file():
        return False
    try:
        fetched_at = float((cache_dir / ".fetched-at").read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return False
    return (time.time() - fetched_at) < REMOTE_TTL


def ensure_github_cache(owner, repo):
    """Fetch and extract a GitHub repo into .cache/github, reusing fresh cache."""
    cache_dir = CACHE_DIR / f"{slugify(owner)}__{slugify(repo)}"
    with _REMOTE_LOCK:
        if _cache_is_fresh(cache_dir):
            return cache_dir

        try:
            data = _download_github_zip(owner, repo)
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            tmp_dir = Path(tempfile.mkdtemp(prefix=".github-", dir=CACHE_DIR))
            try:
                _extract_github_zip(data, tmp_dir)
                if not (tmp_dir / "manifest.json").is_file():
                    raise ValueError("repository has no manifest.json at its root")
                (tmp_dir / ".fetched-at").write_text(str(time.time()), encoding="utf-8")

                previous = None
                if cache_dir.exists():
                    previous = cache_dir.with_name(f"{cache_dir.name}.old")
                    if previous.exists():
                        shutil.rmtree(previous, ignore_errors=True)
                    cache_dir.rename(previous)
                try:
                    tmp_dir.rename(cache_dir)
                except Exception:
                    if previous and previous.exists() and not cache_dir.exists():
                        previous.rename(cache_dir)
                    raise
                if previous:
                    shutil.rmtree(previous, ignore_errors=True)
                return cache_dir
            except Exception:
                shutil.rmtree(tmp_dir, ignore_errors=True)
                raise
        except Exception as exc:
            print(f"[hub] Failed to fetch https://github.com/{owner}/{repo}: {exc}", file=sys.stderr)
            if (cache_dir / "manifest.json").is_file():
                print(f"[hub] Using stale cache for {owner}/{repo}", file=sys.stderr)
                return cache_dir
            return None


def load_projects():
    """Discover local projects and GitHub repos listed in sources.json."""
    projects = []
    used_slugs = set()

    if PROJECTS_DIR.is_dir():
        for path in sorted(PROJECTS_DIR.iterdir(), key=lambda p: p.name.lower()):
            if not path.is_dir() or path.name.startswith("."):
                continue
            project = build_project(path.name, path, source="local")
            if project is None:
                continue
            projects.append(project)
            used_slugs.add(project["slug"])

    seen_repos = set()
    for raw_url in load_github_sources():
        parsed = parse_github_url(raw_url)
        if parsed is None:
            print(f"[hub] Skipping invalid GitHub URL: {raw_url}", file=sys.stderr)
            continue
        owner, repo = parsed
        repo_key = (owner.lower(), repo.lower())
        if repo_key in seen_repos:
            continue
        seen_repos.add(repo_key)

        cache_dir = ensure_github_cache(owner, repo)
        if cache_dir is None:
            continue

        base_slug = slugify(repo)
        slug = base_slug
        if slug in used_slugs:
            candidate = slugify(f"{owner}-{repo}")
            slug = candidate if candidate not in used_slugs else base_slug
            counter = 2
            while slug in used_slugs:
                slug = f"{base_slug}-{counter}"
                counter += 1

        source_url = f"https://github.com/{owner}/{repo}"
        project = build_project(slug, cache_dir, source="github", source_url=source_url)
        if project is None:
            continue
        projects.append(project)
        used_slugs.add(slug)

    return projects


def find_project(slug, projects=None):
    for project in projects if projects is not None else load_projects():
        if project["slug"] == slug:
            return project
    return None


def build_zip(project_dir, slug, files):
    """Build a ZIP archive with everything inside one <slug>/ folder."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for rel in files:
            archive.write(project_dir / rel, f"{slug}/{rel.as_posix()}")
    return buffer.getvalue()


def resolve_project_file(project_dir, rel_path):
    """Resolve a relative file path safely inside a project directory."""
    rel = Path(rel_path)
    if rel.is_absolute() or any(part in ("..", "") for part in rel.parts):
        return None
    target = (project_dir / rel).resolve()
    try:
        target.relative_to(project_dir.resolve())
    except ValueError:
        return None
    if not target.is_file():
        return None
    return target


def format_size(num_bytes):
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        value = num_bytes / 1024
        return f"{value:.1f} KB" if value < 100 else f"{value:.0f} KB"
    return f"{num_bytes / (1024 * 1024):.1f} MB"


STYLE = """
:root {
  color-scheme: light dark;
  --bg: #f5f5fb;
  --card: #ffffff;
  --text: #18182b;
  --muted: #63637c;
  --line: #e6e6ef;
  --accent: #564ee6;
  --soft: #f1f0ff;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #111117;
    --card: #1c1c24;
    --text: #f2f2f8;
    --muted: #b0b0c4;
    --line: #2e2e3b;
    --accent: #a6a2ff;
    --soft: #26263a;
  }
}
* { box-sizing: border-box; }
body {
  margin: 0;
  min-height: 100vh;
  display: grid;
  place-items: center;
  padding: 32px 18px;
  background: radial-gradient(120% 60% at 50% 0%, rgba(92, 92, 246, 0.16), transparent 60%), var(--bg);
  color: var(--text);
  font: 15px/1.55 Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Arial, sans-serif;
}
.card {
  width: min(760px, 100%);
  padding: 32px;
  border: 1px solid var(--line);
  border-radius: 24px;
  background: var(--card);
  box-shadow: 0 24px 60px rgba(30, 30, 80, 0.12);
}
.hero { display: flex; align-items: flex-start; gap: 18px; margin-bottom: 18px; }
.eyebrow { margin: 2px 0 4px; color: var(--muted); font-size: 12px; font-weight: 600; letter-spacing: 0.08em; text-transform: uppercase; }
h1 { margin: 0 0 8px; font-size: 28px; line-height: 1.15; letter-spacing: -0.02em; }
.lede { margin: 0; color: var(--muted); font-size: 14.5px; }
.summary { margin: 0 0 22px; color: var(--muted); font-size: 13px; }
.project-list { display: grid; gap: 18px; }
.project-card {
  padding: 18px;
  border: 1px solid var(--line);
  border-radius: 18px;
  background: var(--card);
}
.project-head { display: flex; align-items: flex-start; gap: 14px; margin-bottom: 14px; }
.project-icon { flex: none; width: 56px; height: 56px; border-radius: 14px; display: grid; place-items: center; background: var(--soft); overflow: hidden; }
.project-icon img { width: 100%; height: 100%; object-fit: contain; }
.project-icon-fallback { font-size: 22px; font-weight: 700; color: var(--accent); }
.project-meta { min-width: 0; flex: 1; }
.project-title-row { display: flex; align-items: baseline; gap: 10px; flex-wrap: wrap; }
.project-title-row h2 { margin: 0; font-size: 18px; line-height: 1.2; }
.version-chip { padding: 2px 8px; border-radius: 999px; background: var(--soft); color: var(--accent); font-size: 11.5px; font-weight: 700; }
.project-desc { margin: 4px 0 6px; color: var(--muted); font-size: 13.5px; }
.project-slug { margin: 0; color: var(--muted); font: 12px ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
.project-slug a { color: var(--accent); text-decoration: none; }
.project-slug a:hover { text-decoration: underline; }
.cta {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  padding: 14px 18px;
  border-radius: 14px;
  background: linear-gradient(135deg, #564ee6, #8b5cf6);
  color: #ffffff;
  text-decoration: none;
  box-shadow: 0 8px 20px rgba(86, 78, 230, 0.24);
  transition: transform 150ms ease, box-shadow 150ms ease;
}
.cta:hover { transform: translateY(-1px); box-shadow: 0 12px 24px rgba(86, 78, 230, 0.3); }
.cta:focus-visible, .file-link:focus-visible, summary:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
.cta-main { font-size: 15px; font-weight: 700; }
.cta-meta { font-size: 12px; font-weight: 600; white-space: nowrap; opacity: 0.88; }
.files { margin-top: 14px; }
.files summary { cursor: pointer; color: var(--muted); font-size: 12.5px; font-weight: 700; letter-spacing: 0.04em; }
.file-list { margin: 10px 0 0; padding: 0; overflow: hidden; list-style: none; border: 1px solid var(--line); border-radius: 12px; }
.file-list li + li { border-top: 1px solid var(--line); }
.file-link { display: flex; align-items: center; gap: 12px; padding: 8px 12px; color: inherit; text-decoration: none; }
.file-link:hover { background: var(--soft); }
.file-name { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font: 12px ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
.file-size { color: var(--muted); font-size: 11.5px; white-space: nowrap; }
.file-download { color: var(--accent); font-size: 12px; font-weight: 700; white-space: nowrap; }
.empty { padding: 18px; border: 1px dashed var(--line); border-radius: 14px; color: var(--muted); font-size: 13.5px; }
.hint { margin: 22px 0 0; color: var(--muted); font-size: 12.5px; line-height: 1.6; }
code { padding: 2px 6px; border-radius: 6px; background: var(--soft); color: var(--text); font: 0.9em ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; white-space: nowrap; }
@media (max-width: 520px) {
  .card { padding: 22px; }
  .cta { flex-direction: column; align-items: flex-start; gap: 4px; }
  .file-size { display: none; }
}
"""


def build_page(projects):
    cards = []
    for project in projects:
        slug = project["slug"]
        files = project["files"]
        archive = build_zip(project["dir"], slug, files)
        zip_size = format_size(len(archive))
        file_count = len(files)
        noun = "file" if file_count == 1 else "files"

        if project["icon"]:
            icon_html = (
                f'<img src="/projects/{quote(slug)}/{quote(project["icon"])}" '
                f'width="56" height="56" alt="">'
            )
        else:
            letter = (project["name"] or slug).strip()[:1].upper() or "?"
            icon_html = f'<span>{html.escape(letter)}</span>'

        rows = []
        for rel in files:
            name = rel.as_posix()
            size = (project["dir"] / rel).stat().st_size
            href = f"/projects/{quote(slug)}/{quote(name)}"
            rows.append(
                f'<li><a class="file-link" href="{href}" '
                f'download="{html.escape(rel.name, quote=True)}">'
                f'<span class="file-name">{html.escape(name)}</span>'
                f'<span class="file-size">{format_size(size)}</span>'
                f'<span class="file-download">Download</span>'
                "</a></li>"
            )

        if project.get("source_url"):
            label = project["source_url"].replace("https://", "", 1)
            source_html = (
                '<p class="project-slug">GitHub: '
                f'<a href="{html.escape(project["source_url"], quote=True)}" '
                f'target="_blank" rel="noopener noreferrer">{html.escape(label)}</a></p>'
            )
        else:
            source_html = f'<p class="project-slug">projects/{html.escape(slug)}</p>'

        cards.append(
            f"""<article class="project-card">
  <div class="project-head">
    <div class="project-icon">{icon_html}</div>
    <div class="project-meta">
      <div class="project-title-row">
        <h2>{html.escape(project["name"])}</h2>
        <span class="version-chip">v{html.escape(project["version"])}</span>
      </div>
      <p class="project-desc">{html.escape(project["description"])}</p>
      {source_html}
    </div>
  </div>
  <a class="cta" href="/downloads/{quote(slug)}.zip" download="{html.escape(slug, quote=True)}.zip">
    <span class="cta-main">Download {html.escape(slug)}.zip</span>
    <span class="cta-meta">{file_count} {noun} &middot; {zip_size}</span>
  </a>
  <details class="files">
    <summary>Individual files ({file_count})</summary>
    <ul class="file-list">
      {chr(10).join(rows)}
    </ul>
  </details>
</article>"""
        )

    if projects:
        body = "\n".join(cards)
        summary = f"{len(projects)} extension project{'s' if len(projects) != 1 else ''} available."
    else:
        body = (
            '<div class="empty">No extension projects found yet. Add a folder under '
            '<code>projects/&lt;slug&gt;/</code> containing a <code>manifest.json</code>, '
            'or add a GitHub repository URL to <code>sources.json</code>.</div>'
        )
        summary = "No extension projects found."

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Extension Download Hub</title>
<style>{STYLE}</style>
</head>
<body>
<main class="card">
  <header class="hero">
    <div>
      <p class="eyebrow">Chrome extension download hub</p>
      <h1>Extension Downloads</h1>
      <p class="lede">Download each extension as a ZIP or grab individual files. Unzip the archive, then open <code>chrome://extensions</code> in Chrome, turn on Developer mode, and load the folder unpacked.</p>
    </div>
  </header>
  <p class="summary">{summary}</p>
  <section class="project-list">
    {body}
  </section>
  <p class="hint">Projects are discovered from <code>projects/&lt;slug&gt;/manifest.json</code> and GitHub URLs in <code>sources.json</code>. The ZIP contains one <code>&lt;slug&gt;/</code> folder.</p>
</main>
</body>
</html>
"""


class DownloadHandler(BaseHTTPRequestHandler):
    server_version = "ExtensionDownloadHub/1.0"

    def do_GET(self):
        self._handle(send_body=True)

    def do_HEAD(self):
        self._handle(send_body=False)

    def _handle(self, send_body=True):
        path = urlsplit(self.path).path
        decoded = unquote(path)
        projects = load_projects()

        if decoded in ("/", "/index.html"):
            body = build_page(projects).encode("utf-8")
            self._send(body, "text/html; charset=utf-8", send_body=send_body)
            return

        if decoded.startswith("/downloads/") and decoded.endswith(".zip"):
            slug = decoded[len("/downloads/"):-len(".zip")]
            project = find_project(slug, projects)
            if project:
                archive = build_zip(project["dir"], project["slug"], project["files"])
                self._send(
                    archive,
                    "application/zip",
                    extra_headers=[
                        (
                            "Content-Disposition",
                            f'attachment; filename="{project["slug"]}.zip"',
                        )
                    ],
                    send_body=send_body,
                )
                return

        if decoded.startswith("/projects/"):
            remainder = decoded[len("/projects/"):]
            slug, sep, rel = remainder.partition("/")
            project = find_project(slug, projects)
            if project and sep:
                if rel == "download.zip":
                    archive = build_zip(project["dir"], project["slug"], project["files"])
                    self._send(
                        archive,
                        "application/zip",
                        extra_headers=[
                            (
                                "Content-Disposition",
                                f'attachment; filename="{project["slug"]}.zip"',
                            )
                        ],
                        send_body=send_body,
                    )
                    return

                target = resolve_project_file(project["dir"], rel)
                if target:
                    content_type = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
                    if content_type.startswith("text/") or content_type in (
                        "application/json",
                        "application/javascript",
                    ):
                        content_type += "; charset=utf-8"
                    body = target.read_bytes()
                    self._send(body, content_type, send_body=send_body)
                    return

        self._send(
            b"<!doctype html><html><body><h1>Not found</h1></body></html>",
            "text/html; charset=utf-8",
            status=404,
            send_body=send_body,
        )

    def _send(self, body, content_type, status=200, extra_headers=None, send_body=True):
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            for name, value in extra_headers or []:
                self.send_header(name, value)
            self.end_headers()
            if send_body:
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass


def get_lan_ip():
    """Best-effort local network IP (no packets are actually sent)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("10.255.255.255", 1))
        ip = sock.getsockname()[0]
        return None if ip.startswith("127.") else ip
    except OSError:
        return None
    finally:
        sock.close()


def print_startup(host, port, projects):
    wildcard = host in ("0.0.0.0", "")
    local_host = "127.0.0.1" if wildcard else ("localhost" if host == "localhost" else host)
    local_url = f"http://{local_host}:{port}/"

    print()
    print("Extension download hub")
    print("----------------------")
    print(f"Open in browser:  {local_url}")
    if wildcard:
        lan_ip = get_lan_ip()
        if lan_ip:
            print(f"On your network:  http://{lan_ip}:{port}/")
        print("Listening on all network interfaces; others on your network can reach it while it runs.")
    print(f"Projects found:   {len(projects)}")
    for project in projects:
        print(f"  - {project['slug']}: {project['name']} ({len(project['files'])} files)")
    print("Press Ctrl+C to stop.")
    print()


def main():
    parser = argparse.ArgumentParser(description="Serve a local download hub for Chrome extension projects.")
    parser.add_argument("-p", "--port", type=int, default=8000, help="Port to listen on (default: 8000)")
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Interface to bind to (default: 127.0.0.1; use 0.0.0.0 to allow other devices)",
    )
    parser.add_argument("--open", action="store_true", help="Open the download page in your browser")
    args = parser.parse_args()

    if not 0 <= args.port <= 65535:
        parser.error("port must be between 0 and 65535")

    projects = load_projects()
    try:
        server = ThreadingHTTPServer((args.host, args.port), DownloadHandler)
    except OSError as exc:
        print(f"Could not start the server on {args.host}:{args.port}: {exc}", file=sys.stderr)
        print("Try another port, for example: python3 serve.py --port 8080", file=sys.stderr)
        return 1

    host, port = server.server_address[0], server.server_address[1]
    print_startup(host, port, projects)
    sys.stdout.flush()

    if args.open:
        browser_host = "127.0.0.1" if host in ("0.0.0.0", "") else host
        webbrowser.open(f"http://{browser_host}:{port}/")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
