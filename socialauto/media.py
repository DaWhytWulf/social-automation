"""Media sources (local files, Google Drive), type detection, and one-time public links."""
from __future__ import annotations

import io
import mimetypes
import re
import secrets as pysecrets
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import config

VIDEO_EXT = {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".webm"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"}

_DRIVE_PATTERNS = [
    re.compile(r"drive\.google\.com/file/d/([A-Za-z0-9_-]{10,})"),
    re.compile(r"[?&]id=([A-Za-z0-9_-]{10,})"),
    re.compile(r"^drive:([A-Za-z0-9_-]{10,})$"),
]


def drive_id(source: str) -> str | None:
    for pat in _DRIVE_PATTERNS:
        m = pat.search(source.strip())
        if m:
            return m.group(1)
    return None


def normalize_source(source: str) -> str:
    """Returns 'drive:<id>' for Drive links, or an absolute local path. Raises if a local file is missing."""
    did = drive_id(source)
    if did:
        return f"drive:{did}"
    p = Path(source.strip().strip('"')).expanduser()
    if not p.is_file():
        raise FileNotFoundError(f"File not found: {p}")
    return str(p.resolve())


def drive_info(file_id: str) -> dict:
    from . import google_auth
    return google_auth.drive().files().get(
        fileId=file_id, fields="id,name,mimeType,size", supportsAllDrives=True).execute()


def kind_of(source: str) -> str:
    """'video' or 'image' from the file name (Drive: from its MIME type)."""
    if source.startswith("drive:"):
        mime = drive_info(source[6:]).get("mimeType", "")
        if mime.startswith("video/"):
            return "video"
        if mime.startswith("image/"):
            return "image"
        raise ValueError(f"Drive file {source[6:]} is {mime}, not a video or image.")
    ext = Path(source).suffix.lower()
    if ext in VIDEO_EXT:
        return "video"
    if ext in IMAGE_EXT:
        return "image"
    raise ValueError(f"Unsupported file type: {source}")


def fetch(source: str) -> Path:
    """Local path for a source. Drive files are downloaded once into the cache folder."""
    if not source.startswith("drive:"):
        return Path(source)
    from googleapiclient.http import MediaIoBaseDownload
    from . import google_auth
    fid = source[6:]
    info = drive_info(fid)
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", info["name"])
    config.ensure_dirs()
    dest = config.CACHE_DIR / f"{fid}_{safe}"
    if dest.exists() and info.get("size") and dest.stat().st_size == int(info["size"]):
        return dest
    tmp = dest.with_suffix(dest.suffix + ".part")
    req = google_auth.drive().files().get_media(fileId=fid, supportsAllDrives=True)
    with io.FileIO(tmp, "wb") as fh:
        dl = MediaIoBaseDownload(fh, req, chunksize=16 * 1024 * 1024)
        done = False
        while not done:
            _, done = dl.next_chunk()
    tmp.replace(dest)
    return dest


def cleanup_cache(sources: list[str]) -> None:
    for s in sources:
        if s.startswith("drive:"):
            for f in config.CACHE_DIR.glob(f"{s[6:]}_*"):
                f.unlink(missing_ok=True)
    for f in config.CACHE_DIR.glob("ig_*.jpg"):
        if time.time() - f.stat().st_mtime > 3600:
            f.unlink(missing_ok=True)


def to_jpeg(path: Path) -> Path:
    """Instagram accepts only JPEG images, max 8 MB."""
    from PIL import Image
    if path.suffix.lower() in {".jpg", ".jpeg"} and path.stat().st_size <= 8 * 1024 * 1024:
        return path
    config.ensure_dirs()
    out = config.CACHE_DIR / f"ig_{pysecrets.token_hex(6)}.jpg"
    # Only common photo formats: keeps rarely used decoders (TIFF etc.) out of reach.
    with Image.open(path, formats=["JPEG", "PNG", "WEBP", "BMP", "GIF"]) as im:
        im = im.convert("RGB")
        quality = 92
        while True:
            im.save(out, "JPEG", quality=quality)
            if out.stat().st_size <= 8 * 1024 * 1024 or quality <= 60:
                break
            quality -= 8
    return out


# ---------- one-time public links (Instagram needs a public image_url) ----------

_links: dict[str, tuple[Path, float]] = {}
_server: ThreadingHTTPServer | None = None
_tunnel: subprocess.Popen | None = None
_tunnel_url: str = ""
_state_lock = threading.Lock()


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        m = re.fullmatch(r"/m/([A-Za-z0-9_-]{32,})(?:/[^/]*)?", self.path.split("?")[0])
        entry = _links.get(m.group(1)) if m else None
        if not entry or entry[1] < time.time() or not entry[0].is_file():
            self.send_error(404)
            return
        path = entry[0]
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", mimetypes.guess_type(path.name)[0] or "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_HEAD = do_GET

    def log_message(self, *args):
        pass


def ensure_media_server() -> None:
    global _server
    with _state_lock:
        if _server:
            return
        port = config.load_settings().media_port
        _server = ThreadingHTTPServer(("127.0.0.1", port), _Handler)
        threading.Thread(target=_server.serve_forever, daemon=True, name="media-server").start()


def _start_tunnel(cloudflared: str, port: int) -> str:
    global _tunnel, _tunnel_url
    if _tunnel and _tunnel.poll() is None and _tunnel_url:
        return _tunnel_url
    _tunnel = subprocess.Popen(
        [cloudflared, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{port}"],
        stderr=subprocess.PIPE, stdout=subprocess.DEVNULL, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    deadline = time.time() + 45
    found: list[str] = []

    def reader():
        for line in _tunnel.stderr:
            m = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", line)
            if m and not found:
                found.append(m.group(0))

    threading.Thread(target=reader, daemon=True).start()
    while time.time() < deadline and not found:
        time.sleep(0.5)
    if not found:
        stop_tunnel()
        raise RuntimeError("cloudflared did not give a public URL within 45 s.")
    _tunnel_url = found[0]
    time.sleep(5)  # let the new hostname go live
    return _tunnel_url


def stop_tunnel() -> None:
    global _tunnel, _tunnel_url
    if _tunnel and _tunnel.poll() is None:
        _tunnel.terminate()
    _tunnel, _tunnel_url = None, ""


def public_link(path: Path, ttl_sec: int = 1800) -> str:
    """A random, expiring public URL for one file, served only from the media port."""
    s = config.load_settings()
    ensure_media_server()
    if s.public_base_url:
        base = s.public_base_url.rstrip("/")
    elif s.cloudflared_path:
        base = _start_tunnel(s.cloudflared_path, s.media_port)
    else:
        raise RuntimeError(
            "Instagram image posts need a public link. Set public_base_url or cloudflared_path in "
            "data/settings.json (see SETUP.md, step 5). Reels and videos do not need this.")
    token = pysecrets.token_urlsafe(32)
    _links[token] = (path, time.time() + ttl_sec)
    return f"{base}/m/{token}/{path.name}"


def revoke_links() -> None:
    _links.clear()
