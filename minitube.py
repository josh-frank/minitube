#!/usr/bin/env python3
"""
minitube.py - drop this in a folder of videos and run:  python3 minitube.py [port]

Serves a tiny YouTube-style site for that folder (and its subfolders).
- Standard library only. Optional: ffmpeg on PATH for thumbnails.
- Supports HTTP Range requests, so seeking/scrubbing works.
- Remembers where you stopped watching (in the browser).
"""
import hashlib
import json
import mimetypes
import os
import shutil
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse

ROOT = os.path.realpath(os.path.dirname(os.path.abspath(__file__)))
PORT = 8000
for _arg in sys.argv[1:]:  # usage: minitube.py [directory] [port]  (either order)
    if _arg.isdigit():
        PORT = int(_arg)
    elif os.path.isdir(os.path.expanduser(_arg)):
        ROOT = os.path.realpath(os.path.expanduser(_arg))
    else:
        sys.exit(f"minitube: '{_arg}' is not a directory or a port number")
EXTS = {".mp4", ".m4v", ".webm", ".mkv", ".mov"}
THUMBS = os.path.join(ROOT, ".minitube_thumbs")
FFMPEG = shutil.which("ffmpeg")
THUMB_LOCK = threading.Lock()  # one ffmpeg at a time: gentle on a Pi
CHUNK = 256 * 1024

mimetypes.add_type("video/x-matroska", ".mkv")
mimetypes.add_type("video/mp4", ".m4v")


def scan():
    out = []
    for dirpath, dirnames, filenames in os.walk(ROOT, onerror=lambda e: print(f"minitube: can't read {e.filename}: {e.strerror}")):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        for name in sorted(filenames):
            stem, ext = os.path.splitext(name)
            if name.startswith(".") or ext.lower() not in EXTS:
                continue
            full = os.path.join(dirpath, name)
            st = os.stat(full)
            rel = os.path.relpath(full, ROOT).replace(os.sep, "/")
            out.append({
                "id": rel,
                "title": stem,
                "folder": os.path.dirname(rel),
                "size": st.st_size,
                "mtime": int(st.st_mtime),
            })
    return out


def safe_video_path(rel):
    full = os.path.realpath(os.path.join(ROOT, rel))
    if os.path.commonpath([full, ROOT]) != ROOT:
        return None
    if os.path.splitext(full)[1].lower() not in EXTS or not os.path.isfile(full):
        return None
    return full


def make_thumb(full):
    if not FFMPEG:
        return None
    key = hashlib.sha1(f"{full}{os.path.getmtime(full)}".encode()).hexdigest()
    path = os.path.join(THUMBS, key + ".jpg")
    ok = lambda: os.path.exists(path) and os.path.getsize(path) > 0
    if ok():
        return path
    os.makedirs(THUMBS, exist_ok=True)
    with THUMB_LOCK:
        if ok():
            return path
        for ss in ("10", "0"):  # try 10s in, fall back to first frame for short clips
            try:
                subprocess.run(
                    [FFMPEG, "-v", "error", "-y", "-ss", ss, "-i", full,
                     "-frames:v", "1", "-vf", "scale=480:-2", path],
                    stdin=subprocess.DEVNULL, timeout=60,
                )
            except (subprocess.TimeoutExpired, OSError):
                pass
            if ok():
                return path
    return None


class Handler(BaseHTTPRequestHandler):
    server_version = "minitube"

    def log_message(self, fmt, *args):
        pass  # keep the tmux pane quiet

    def do_GET(self):
        path = unquote(urlparse(self.path).path)
        if path == "/":
            body = PAGE.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        elif path == "/api/videos":
            body = json.dumps(scan()).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        elif path.startswith("/video/"):
            full = safe_video_path(path[len("/video/"):])
            if full:
                ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
                self.send_file(full, ctype)
            else:
                self.send_error(404)
        elif path.startswith("/thumb/"):
            full = safe_video_path(path[len("/thumb/"):])
            thumb = make_thumb(full) if full else None
            if thumb:
                self.send_file(thumb, "image/jpeg", cache=True)
            else:
                self.send_error(404)
        else:
            self.send_error(404)

    do_HEAD = do_GET

    def send_file(self, full, ctype, cache=False):
        size = os.path.getsize(full)
        start, end, status = 0, size - 1, 200
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes="):
            try:
                a, _, b = rng[6:].split(",")[0].strip().partition("-")
                if a == "":
                    start = max(0, size - int(b))
                else:
                    start = int(a)
                    end = int(b) if b else size - 1
                end = min(end, size - 1)
                if start > end or start >= size:
                    raise ValueError
                status = 206
            except ValueError:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        if cache:
            self.send_header("Cache-Control", "public, max-age=86400")
        self.end_headers()
        if self.command == "HEAD":
            return
        try:
            with open(full, "rb") as f:
                f.seek(start)
                left = length
                while left > 0:
                    data = f.read(min(CHUNK, left))
                    if not data:
                        break
                    self.wfile.write(data)
                    left -= len(data)
        except (BrokenPipeError, ConnectionResetError):
            pass  # browser closed/seeked away: totally normal


PAGE = r"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>minitube</title>
<style>
  :root { color-scheme: dark; --bg:#0f0f0f; --card:#1a1a1a; --fg:#f1f1f1; --dim:#aaa; --accent:#ff3d3d; }
  * { box-sizing: border-box; }
  body { margin:0; background:var(--bg); color:var(--fg); font:15px/1.4 system-ui,-apple-system,Segoe UI,Roboto,sans-serif; }
  header { position:sticky; top:0; z-index:5; display:flex; gap:16px; align-items:center; padding:10px 20px; background:var(--bg); border-bottom:1px solid #222; }
  .logo { font-weight:700; font-size:20px; color:var(--fg); text-decoration:none; }
  .logo span { color:var(--accent); }
  #q { flex:1; max-width:520px; margin:0 auto; padding:8px 14px; border-radius:20px; border:1px solid #333; background:#121212; color:var(--fg); font-size:15px; }
  main { padding:20px; }
  .grid { display:grid; grid-template-columns:repeat(auto-fill,minmax(260px,1fr)); gap:20px; }
  .card { color:inherit; text-decoration:none; display:block; }
  .thumb { aspect-ratio:16/9; border-radius:10px; background:linear-gradient(135deg,#2a2a2a,#161616); overflow:hidden; position:relative; }
  .thumb img { width:100%; height:100%; object-fit:cover; display:block; }
  .bar { position:absolute; left:0; bottom:0; height:3px; background:var(--accent); }
  .t { margin:8px 2px 0; font-weight:600; display:-webkit-box; -webkit-line-clamp:2; -webkit-box-orient:vertical; overflow:hidden; }
  .m { margin:2px 2px 0; color:var(--dim); font-size:13px; }
  .watch { display:grid; grid-template-columns:minmax(0,1fr) 340px; gap:24px; max-width:1500px; margin:0 auto; }
  video { width:100%; max-height:78vh; background:#000; border-radius:10px; }
  h1 { font-size:20px; margin:12px 0 4px; }
  .side .card { display:grid; grid-template-columns:150px 1fr; gap:10px; margin-bottom:12px; }
  .side .t { margin:0; font-size:14px; }
  .empty { color:var(--dim); text-align:center; margin-top:80px; }
  @media (max-width:900px) { .watch { grid-template-columns:1fr; } }
</style></head>
<body>
<header>
  <a class="logo" href="#">mini<span>tube</span></a>
  <input id="q" type="search" placeholder="Search" autocomplete="off">
</header>
<main id="main"></main>
<script>
let videos = [];
const $main = document.getElementById('main');
const $q = document.getElementById('q');
const enc = id => id.split('/').map(encodeURIComponent).join('/');
const esc = s => s.replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const fmtSize = b => b > 1e9 ? (b/1e9).toFixed(1)+' GB' : (b/1e6).toFixed(0)+' MB';
const fmtDate = t => new Date(t*1000).toLocaleDateString();
const getPos = id => { try { return JSON.parse(localStorage.getItem('pos:'+id)); } catch { return null; } };

function card(v) {
  const p = getPos(v.id);
  const pct = p && p.d ? Math.min(100, p.t / p.d * 100) : 0;
  return `<a class="card" href="#${encodeURIComponent(v.id)}">
    <div class="thumb"><img loading="lazy" src="/thumb/${enc(v.id)}" onerror="this.remove()">
    ${pct > 2 ? `<div class="bar" style="width:${pct}%"></div>` : ''}</div>
    <div class="t">${esc(v.title)}</div>
    <div class="m">${esc(v.folder || 'Home')} &middot; ${fmtSize(v.size)} &middot; ${fmtDate(v.mtime)}</div></a>`;
}

function home() {
  const term = $q.value.trim().toLowerCase();
  const list = videos.filter(v => !term || (v.title + ' ' + v.folder).toLowerCase().includes(term));
  document.title = 'minitube';
  $main.innerHTML = list.length
    ? `<div class="grid">${list.map(card).join('')}</div>`
    : `<div class="empty">${videos.length ? 'No matches.' : 'No videos found in this folder.'}</div>`;
}

function watch(id) {
  const v = videos.find(x => x.id === id);
  if (!v) { location.hash = ''; return; }
  document.title = v.title + ' - minitube';
  const others = videos.filter(x => x.id !== id);
  $main.innerHTML = `<div class="watch"><div>
      <video id="p" controls autoplay playsinline src="/video/${enc(id)}"></video>
      <h1>${esc(v.title)}</h1>
      <div class="m">${esc(v.folder || 'Home')} &middot; ${fmtSize(v.size)} &middot; ${fmtDate(v.mtime)}</div>
    </div><div class="side">${others.map(card).join('')}</div></div>`;
  const p = document.getElementById('p');
  const saved = getPos(id);
  p.addEventListener('loadedmetadata', () => {
    if (saved && saved.t > 5 && saved.t < p.duration - 10) p.currentTime = saved.t;
  });
  let last = 0;
  p.addEventListener('timeupdate', () => {
    if (Date.now() - last < 3000) return;
    last = Date.now();
    try { localStorage.setItem('pos:'+id, JSON.stringify({t: p.currentTime, d: p.duration})); } catch {}
  });
  window.scrollTo(0, 0);
}

function route() {
  const id = decodeURIComponent(location.hash.slice(1));
  id ? watch(id) : home();
}

$q.addEventListener('input', () => { if (location.hash) location.hash = ''; else home(); });
window.addEventListener('hashchange', route);
fetch('/api/videos').then(r => r.json()).then(d => { videos = d; route(); });
</script></body></html>
"""


def lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))  # no packet is actually sent
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "localhost"


if __name__ == "__main__":
    n = len(scan())
    print(f"minitube: serving {n} video(s) from {ROOT}")
    if n == 0:
        try:
            seen = {}
            for _dp, _dn, _fn in os.walk(ROOT):
                for _f in _fn:
                    _e = os.path.splitext(_f)[1].lower() or "(none)"
                    seen[_e] = seen.get(_e, 0) + 1
            if not seen:
                print("          Folder looks empty (or macOS is hiding it: check System Settings >")
                print("          Privacy & Security > Files and Folders / Full Disk Access for Terminal).")
            else:
                top = ", ".join(f"{e} x{c}" for e, c in sorted(seen.items(), key=lambda x: -x[1])[:8])
                print(f"          No supported videos. File types found: {top}")
                print(f"          Supported: {', '.join(sorted(EXTS))}")
        except OSError as e:
            print(f"          Can't read the folder: {e}")
    print(f"          http://{lan_ip()}:{PORT}")
    if not FFMPEG:
        print("          (ffmpeg not found: no thumbnails. `sudo apt install ffmpeg` to enable)")
    try:
        ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
    except KeyboardInterrupt:
        pass
