"""Checks a post against each network's published limits before it is queued.

Errors are limits the network enforces (the upload would be rejected). Warnings are recommendations or
things the user should know. Sources, checked 2027-01-02:
  Instagram: developers.facebook.com/documentation/instagram-platform/instagram-graph-api/reference/ig-user/media
  Facebook Reels: developers.facebook.com/documentation/video-api/guides/reels-publishing
  YouTube: support.google.com/youtube/answer/71673 (15 min unverified) and /answer/15424877 (Shorts)
"""
from __future__ import annotations

import re
from pathlib import Path

from . import media

MB = 1024 * 1024
IG_VIDEO_CODECS = {"h264", "hevc"}
FB_REEL_CODECS = {"h264", "hevc", "vp9", "av1"}
IG_CONTAINERS = ("mov", "mp4")          # ffprobe reports "mov,mp4,m4a,3gp,3g2,mj2" for both

REENCODE = ('re-encode it, for example: ffmpeg -i "{name}" -c:v libx264 -pix_fmt yuv420p -r 30 '
            '-c:a aac -ar 48000 -movflags +faststart "{stem}_fixed.mp4"')


def _issue(level: str, platform: str, file: str, problem: str, fix: str) -> dict:
    return {"level": level, "platform": platform, "file": file, "problem": problem, "fix": fix}


def _secs(s: float) -> str:
    return f"{s:.0f} s" if s < 120 else f"{s / 60:.1f} min"


def _fix_encode(path: str) -> str:
    p = Path(path)
    return REENCODE.format(name=p.name, stem=p.stem)


def _video_rules(platform: str, kind: str, path: str, f: dict) -> list[dict]:
    name = Path(path).name
    out: list[dict] = []
    dur, w, h, fps = f["duration"], f["width"], f["height"], f["fps"]
    vertical = h > w

    def err(problem, fix):
        out.append(_issue("error", platform, name, problem, fix))

    def warn(problem, fix):
        out.append(_issue("warning", platform, name, problem, fix))

    if platform == "instagram":
        limits = {"reel": (3, 15 * 60, 300), "story": (3, 60, 100)}.get(kind)
        if limits:
            lo, hi, max_mb = limits
            label = "Reels" if kind == "reel" else "Stories"
            if dur < lo:
                err(f"Video is {_secs(dur)}; Instagram {label} need at least {lo} s.", "Use a longer clip.")
            if dur > hi:
                err(f"Video is {_secs(dur)}; Instagram {label} allow at most {_secs(hi)}.",
                    "Trim it, or split it into parts.")
            if f["size"] > max_mb * MB:
                err(f"File is {f['size'] / MB:.0f} MB; Instagram {label} allow at most {max_mb} MB.",
                    "Export at a lower bitrate (Instagram's maximum is 25 Mbps).")
        if f["vcodec"] and f["vcodec"] not in IG_VIDEO_CODECS:
            err(f"Video codec is {f['vcodec']}; Instagram accepts H.264 or HEVC.", _fix_encode(path))
        if f["container"] and not any(c in f["container"].split(",") for c in IG_CONTAINERS):
            err("Instagram accepts only MP4 or MOV files.", _fix_encode(path))
        if fps and not 23 <= fps <= 60:
            err(f"Frame rate is {fps:g} fps; Instagram accepts 23 to 60 fps.", _fix_encode(path))
        if w > 1920:
            err(f"Video is {w} px wide; Instagram allows at most 1920 px.",
                "Export at 1080 x 1920 (vertical) or 1920 x 1080.")
        if f["acodec"] and f["acodec"] != "aac":
            warn(f"Audio codec is {f['acodec']}; Instagram expects AAC.", _fix_encode(path))
        if kind in ("reel", "story") and not vertical:
            warn("Video is not vertical; Instagram recommends 9:16 to avoid cropping or blank bars.",
                 "Export a 9:16 version (1080 x 1920).")

    elif platform == "facebook" and kind == "reel":
        if dur < 3 or dur > 90:
            err(f"Video is {_secs(dur)}; Facebook Reels must be 3 to 90 s.",
                "Trim it to 90 s or less, or post it as a regular Page video (facebook_format \"video\").")
        if w and h and not 9 / 16 - 0.01 <= w / h <= 16 / 9 + 0.01:
            err(f"Video is {w} x {h}; Facebook Reels must be between 9:16 and 16:9.",
                "Export at 1080 x 1920.")
        if w and h and min(w, h) < 540:
            err(f"Video is {w} x {h}; Facebook Reels need at least 540 x 960.", "Export at 1080 x 1920.")
        if fps and not 24 <= fps <= 60:
            err(f"Frame rate is {fps:g} fps; Facebook Reels accept 24 to 60 fps.", _fix_encode(path))
        if f["vcodec"] and f["vcodec"] not in FB_REEL_CODECS:
            err(f"Video codec is {f['vcodec']}; Facebook Reels accept H.264, H.265, VP9 or AV1.",
                _fix_encode(path))
        if f["acodec"] and f["acodec"] != "aac":
            warn(f"Audio codec is {f['acodec']}; Facebook recommends AAC.", _fix_encode(path))
        if w and h and abs(w / h - 9 / 16) > 0.02:
            warn(f"Video is {w} x {h}; Facebook recommends 9:16 (1080 x 1920) for Reels.",
                 "Export at 1080 x 1920, or post it as a regular Page video (facebook_format \"video\").")

    elif platform == "youtube":
        if dur > 15 * 60:
            warn(f"Video is {_secs(dur)}; YouTube channels that are not phone-verified can upload only "
                 "15 minutes.", "Verify the channel at youtube.com/verify, or the upload will fail.")
        if w and h and w <= h and dur <= 180:
            warn("This is vertical or square and 3 minutes or less, so YouTube will list it as a Short.",
                 "Nothing to do if that is what you want.")
    return out


def _image_rules(platform: str, kind: str, path: str, f: dict) -> list[dict]:
    name = Path(path).name
    out: list[dict] = []
    if platform == "instagram" and kind in ("image", "carousel"):
        w, h = f["width"], f["height"]
        ratio = w / h if h else 0
        if not 0.8 - 0.005 <= ratio <= 1.91 + 0.005:
            out.append(_issue("error", platform, name,
                              f"Image is {w} x {h}; Instagram feed images must be between 4:5 (tall) "
                              "and 1.91:1 (wide).", "Crop it to 4:5 (1080 x 1350) or 1:1 (1080 x 1080)."))
        if w < 320:
            out.append(_issue("error", platform, name, f"Image is {w} px wide; Instagram needs at least 320 px.",
                              "Use a larger image."))
    return out


def caption_rules(platform: str, text: str) -> list[dict]:
    out: list[dict] = []
    if platform == "instagram":
        if len(text) > 2200:
            out.append(_issue("error", platform, "", f"Caption is {len(text)} characters; Instagram captions "
                              "are limited to 2200 characters.", "Shorten the caption."))
        tags = len(re.findall(r"(?<![\w&])#\w", text))
        if tags > 30:
            out.append(_issue("error", platform, "", f"Caption has {tags} hashtags; Instagram allows 30.",
                              "Remove some hashtags."))
        mentions = len(re.findall(r"(?<![\w@])@[\w.]", text))
        if mentions > 20:
            out.append(_issue("error", platform, "", f"Caption has {mentions} @ mentions; Instagram allows 20.",
                              "Remove some mentions."))
    if platform == "youtube" and len(text) > 5000:
        out.append(_issue("warning", platform, "", f"Description is {len(text)} characters; YouTube keeps "
                          "the first 5000.", "Shorten the description."))
    return out


def check(items: list[tuple[str, str, str]], sources: list[str]) -> tuple[list[dict], dict]:
    """items: (platform, kind, caption) per planned post. Returns (issues, facts per file name)."""
    facts: dict[str, dict | None] = {}
    issues: list[dict] = []
    for src in sources:
        try:
            facts[src] = media.probe(src)
        except ValueError as exc:
            facts[src] = None
            issues.append(_issue("error", "all", Path(src).name, str(exc), "Check the file opens in a player, "
                                 "or export it again."))
    if any(v is None and media.kind_of(s) == "video" for s, v in facts.items()) and not media.ffprobe_path():
        issues.append(_issue("warning", "all", "", "Videos were not checked because ffprobe (FFmpeg) was not "
                             "found.", "Install FFmpeg under the tools folder, or set SOCIALAUTO_FFPROBE."))
    seen = set()
    for platform, kind, caption in items:
        if (platform, kind, caption) in seen:
            continue
        seen.add((platform, kind, caption))
        issues += caption_rules(platform, caption)
        for src, f in facts.items():
            if not f:
                continue
            rules = _video_rules if f["kind"] == "video" else _image_rules
            issues += rules(platform, kind, src, f)
    unique, keys = [], set()
    for i in issues:
        k = (i["level"], i["platform"], i["file"], i["problem"])
        if k not in keys:
            keys.add(k)
            unique.append(i)
    return unique, {Path(s).name: f for s, f in facts.items()}


def summary(issues: list[dict]) -> str:
    """One readable block of the errors, for raising to Claude or the dashboard."""
    lines = [f"- {i['platform'] if i['platform'] != 'all' else 'All'}"
             f"{' (' + i['file'] + ')' if i['file'] else ''}: {i['problem']} Fix: {i['fix']}"
             for i in issues if i["level"] == "error"]
    return "The post was not queued because of these problems:\n" + "\n".join(lines)
