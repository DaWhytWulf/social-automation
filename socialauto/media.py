"""Media files on this PC: type detection, video/image inspection, and one-time public links.

Only local files are accepted. Links (Google Drive or any URL) are refused on purpose: users point Claude
Code at a file on their PC and the app sends it straight to the network.
"""
from __future__ import annotations

import json
import mimetypes
import os
import re
import secrets as pysecrets
import shutil
import string
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import config
from .errors import UserError

VIDEO_EXT = {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".webm"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"}
IMAGE_FORMATS = ["JPEG", "PNG", "WEBP", "BMP", "GIF"]   # never TIFF and other rarely used decoders

_LINK = re.compile(r"^(?:[a-z][a-z0-9+.-]*://|drive:|www\.)", re.IGNORECASE)
_NETWORK = re.compile(r"^(?:\\\\|//)")      # \\server\share, //server, \\?\ and \\.\ device paths


def _local_roots() -> list[str]:
    return [f"{d}:\\" for d in string.ascii_uppercase if os.path.exists(f"{d}:\\")]


def source_problem(source: str) -> tuple[str | None, str | None]:
    """(absolute path, None) for a video or image on a drive of this PC, else (None, reason).

    Network paths are refused before anything touches them: opening one would make Windows send the
    user's sign-in to that computer.
    """
    raw = str(source).strip().strip('"')
    if _LINK.match(raw):
        return None, (f"Links are not supported ({raw[:60]}). Use the path of a file on this PC, "
                      "for example E:\\Videos\\clip.mp4.")
    if _NETWORK.match(raw):
        return None, "Network paths are not supported. Copy the file to a drive of this PC first."
    full = os.path.realpath(os.path.abspath(os.path.expanduser(raw)))
    for root in _local_roots():
        if full.startswith(root):
            if not os.path.isfile(full):
                return None, f"File not found: {full}"
            if Path(full).suffix.lower() not in VIDEO_EXT | IMAGE_EXT:
                return None, (f"Unsupported file type: {Path(full).name}. Use a video "
                              f"({', '.join(sorted(VIDEO_EXT))}) or an image ({', '.join(sorted(IMAGE_EXT))}).")
            return full, None
    return None, "Use a file on a drive of this PC (for example E:\\Videos\\clip.mp4)."


def normalize_source(source: str) -> str:
    """Absolute path of a local video or image. Raises UserError for links, network paths or missing files."""
    path, problem = source_problem(source)
    if problem:
        raise UserError(problem)
    return path


def kind_of(source: str) -> str:
    """'video' or 'image' from the file extension."""
    ext = Path(source).suffix.lower()
    if ext in VIDEO_EXT:
        return "video"
    if ext in IMAGE_EXT:
        return "image"
    raise UserError(f"Unsupported file type: {Path(source).name}")


def fetch(source: str) -> Path:
    """The local file to send. Fails clearly if it was moved or deleted after scheduling."""
    p = Path(source)
    if not p.is_file():
        raise FileNotFoundError(f"The file was moved or deleted after it was scheduled: {p}")
    return p


def cleanup_cache(sources: list[str]) -> None:
    """Remove converted Instagram JPEGs older than an hour. The user's own files are never touched."""
    config.ensure_dirs()
    for f in config.CACHE_DIR.glob("ig_*.jpg"):
        if time.time() - f.stat().st_mtime > 3600:
            f.unlink(missing_ok=True)


# ---------- inspecting files (for the checks before scheduling) ----------

def ffprobe_path() -> str | None:
    """ffprobe from SOCIALAUTO_FFPROBE ('off' disables), PATH, or the FFmpeg folder under the tools dir."""
    env = os.environ.get("SOCIALAUTO_FFPROBE", "").strip()
    if env.lower() == "off":
        return None
    candidates = [env] if env else []
    found = shutil.which("ffprobe")
    if found:
        candidates.append(found)
    candidates += [str(p) for p in sorted((config.TOOLS_DIR / "FFmpeg").glob("*/bin/ffprobe.exe"))]
    for c in candidates:
        if c and Path(c).name.lower() in ("ffprobe", "ffprobe.exe") and Path(c).is_file():
            return c
    return None


def _ratio(value: str) -> float:
    try:
        num, den = value.split("/")
        return float(num) / float(den) if float(den) else 0.0
    except (ValueError, AttributeError):
        return 0.0


def probe(path: str) -> dict | None:
    """Facts about one file, or None if it cannot be inspected (no ffprobe). Raises UserError if unreadable."""
    facts, problem = read(path)
    if problem:
        raise UserError(problem)
    return facts


def read(path: str) -> tuple[dict | None, str | None]:
    """(facts, None), (None, None) when there is no ffprobe, or (None, reason) if the file is unreadable.

    Video: {"kind", "size", "duration", "width", "height", "fps", "vcodec", "acodec", "container"}.
    Width and height are as displayed (phone rotation applied). Image: {"kind", "size", "width", "height"}.
    """
    p = Path(path)
    size = p.stat().st_size
    if kind_of(path) == "image":
        from PIL import Image, UnidentifiedImageError
        try:
            with Image.open(p, formats=IMAGE_FORMATS) as im:
                w, h = im.size
        except (UnidentifiedImageError, OSError):
            return None, f"{p.name} is not a readable image."
        return {"kind": "image", "size": size, "width": w, "height": h}, None

    exe = ffprobe_path()
    if not exe:
        return None, None
    try:
        out = subprocess.run(
            [exe, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(p)],
            capture_output=True, text=True, timeout=120,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        return None, f"{p.name} could not be read in time."
    try:
        info = json.loads(out.stdout or "{}")
    except json.JSONDecodeError:
        info = {}
    streams = info.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if out.returncode != 0 or not video:
        return None, f"{p.name} is not a readable video."
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    w, h = int(video.get("width") or 0), int(video.get("height") or 0)
    rotation = 0
    for sd in video.get("side_data_list") or []:
        if "rotation" in sd:
            rotation = int(float(sd["rotation"]))
    if not rotation and (video.get("tags") or {}).get("rotate"):
        rotation = int(float(video["tags"]["rotate"]))
    if abs(rotation) % 180 == 90:
        w, h = h, w
    fmt = info.get("format") or {}
    duration = float(fmt.get("duration") or video.get("duration") or 0)
    return {
        "kind": "video", "size": size, "duration": round(duration, 2), "width": w, "height": h,
        "fps": round(_ratio(video.get("avg_frame_rate") or video.get("r_frame_rate") or ""), 2),
        "vcodec": video.get("codec_name", ""), "acodec": (audio or {}).get("codec_name", ""),
        "container": fmt.get("format_name", ""),
    }, None


def to_jpeg(path: Path) -> Path:
    """Instagram accepts only JPEG images, max 8 MB and at most 1440 px wide."""
    from PIL import Image
    with Image.open(path, formats=IMAGE_FORMATS) as im:
        width = im.size[0]
    if (path.suffix.lower() in {".jpg", ".jpeg"} and path.stat().st_size <= 8 * 1024 * 1024
            and width <= 1440):
        return path
    config.ensure_dirs()
    out = config.CACHE_DIR / f"ig_{pysecrets.token_hex(6)}.jpg"
    with Image.open(path, formats=IMAGE_FORMATS) as im:
        im = im.convert("RGB")
        if im.size[0] > 1440:
            im = im.resize((1440, round(im.size[1] * 1440 / im.size[0])), Image.LANCZOS)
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
