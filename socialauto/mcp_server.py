"""MCP server (stdio) so Claude can schedule and manage posts.

It only reads and writes the local queue; the worker (start-socialauto.bat) does the uploading.
"""
from __future__ import annotations

import logging
import os

from mcp.server.mcpserver import MCPServer

from . import config, db, scheduler

logging.basicConfig(filename=config.LOG_PATH, level=logging.INFO,
                    format="%(asctime)s %(levelname)s mcp %(message)s")

mcp = MCPServer(
    "social-automation",
    instructions=(
        "Schedules posts to the user's YouTube channels, Facebook Pages and Instagram accounts from local "
        "files on this PC (links are not supported). Call list_accounts first to see what is connected. "
        "Times without a UTC offset are read in the user's configured time zone (see list_accounts). "
        "Run check_media on the files and captions first and fix or explain any problems. Before "
        "scheduling, show the user the platforms, files, captions and time, and schedule only after they agree."
    ),
)


def _me() -> int:
    """Claude acts for one app user, named by SOCIALAUTO_USER in .mcp.json (default admin)."""
    name = os.environ.get("SOCIALAUTO_USER", "admin").strip() or "admin"
    user = db.find_user(name)
    if not user:
        raise ValueError(f"There is no app user called {name}. Set SOCIALAUTO_USER in .mcp.json to a user "
                         "from the dashboard's Users panel.")
    return user["id"]


def _brief(p: dict) -> dict:
    return {k: p[k] for k in ("id", "group_id", "platform", "account_id", "kind", "title", "publish_at",
                              "status", "remote_url", "error", "media")} | {"caption": p["caption"][:120]}


@mcp.tool()
def list_accounts() -> dict:
    """List the connected accounts (YouTube channels, Facebook Pages, Instagram accounts) of the app
    user Claude acts for, the time zone used for times without an offset, and whether the background
    worker is running. A user can have several accounts per platform: then say which in 'accounts'."""
    uid = _me()
    return {
        "user": db.get_user(uid)["username"],
        "accounts": [{"platform": a["platform"], "id": a["account_id"], "name": a["name"]}
                     for a in db.list_accounts(uid)],
        "timezone": config.load_settings().timezone,
        "worker_running": scheduler.worker_alive(),
    }


@mcp.tool()
def schedule_post(
    platforms: list[str],
    media: list[str],
    publish_at: str = "now",
    caption: str = "",
    title: str = "",
    captions: dict[str, str] | None = None,
    tags: list[str] | None = None,
    accounts: dict[str, str] | None = None,
    facebook_format: str = "auto",
    instagram_format: str = "auto",
    youtube_privacy: str = "public",
    made_for_kids: bool = False,
    contains_synthetic_media: bool | None = None,
    thumbnail: str = "",
    link: str = "",
    share_to_feed: bool = True,
    skip_media_checks: bool = False,
) -> dict:
    """Queue one post for one or more platforms.

    platforms: any of "youtube", "facebook", "instagram".
    media: paths of files on this PC, e.g. "E:\\Videos\\clip.mp4". Links are not accepted.
      YouTube takes exactly one video. Facebook takes none (text post), one image or one video.
      Instagram takes one image or video, or 2-20 files for a carousel.
    publish_at: "now" or ISO 8601, e.g. "2027-01-05 19:00" (user's time zone) or "2027-01-05T13:30:00Z".
    caption: the text for every platform (YouTube description). captions: per-platform override,
      e.g. {"instagram": "...", "youtube": "..."}.
    title: YouTube title (required for YouTube, max 100 characters); also used as the Facebook video title.
    tags: YouTube tags.
    accounts: which account per platform when several are connected, e.g. {"facebook": "My Page"}.
    facebook_format: "auto" (video becomes a Reel) or "video" (regular Page video).
    instagram_format: "auto" (video = Reel, image = feed post, several files = carousel) or "story".
    youtube_privacy: privacy when publishing immediately: "public", "unlisted" or "private".
      Scheduled YouTube videos always go public at publish_at.
    contains_synthetic_media: set YouTube's altered/synthetic content flag (leave unset to skip).
    thumbnail: optional YouTube thumbnail image (path of a file on this PC).
    link: optional link for a Facebook text post.
    share_to_feed: Instagram Reels also appear in the main feed.
    skip_media_checks: skip the file checks (see check_media). Only when the user insists after being
      told why a check failed; the platform will probably reject the post.

    Returns the created post ids (one per platform/account) and notes to pass on to the user.
    """
    return scheduler.schedule(
        user_id=_me(),
        platforms=platforms, media_sources=media, publish_at=publish_at, caption=caption, title=title,
        captions=captions, tags=tags, accounts=accounts, facebook_format=facebook_format,
        instagram_format=instagram_format, youtube_privacy=youtube_privacy, made_for_kids=made_for_kids,
        contains_synthetic_media=contains_synthetic_media, thumbnail=thumbnail, link=link,
        share_to_feed=share_to_feed, skip_media_checks=skip_media_checks)


@mcp.tool()
def check_media(
    platforms: list[str],
    media: list[str],
    caption: str = "",
    captions: dict[str, str] | None = None,
    facebook_format: str = "auto",
    instagram_format: str = "auto",
) -> dict:
    """Check files and captions against each platform's rules before scheduling, without queuing
    anything. Same arguments as schedule_post. Returns ok (no errors), issues (each with level
    "error" or "warning", platform, file, problem and fix) and the facts read from each file
    (duration, size, resolution, frame rate, codecs). Errors would make the platform reject the post."""
    return scheduler.check(platforms=platforms, media_sources=media, caption=caption, captions=captions,
                           facebook_format=facebook_format, instagram_format=instagram_format)


@mcp.tool()
def list_posts(status: str = "", limit: int = 30) -> list[dict]:
    """List posts, newest publish time first. status filter: queued, processing, scheduled (handed to
    YouTube/Facebook, which will publish it), published, failed, cancelled. Empty = all."""
    return [_brief(p) for p in db.list_posts(status=status or None, limit=min(limit, 200), user_id=_me())]


@mcp.tool()
def get_post(post_id: str) -> dict:
    """Full details of one post, including its error message if it failed."""
    return scheduler.own_post(_me(), post_id)


@mcp.tool()
def cancel_post(post_id: str) -> str:
    """Cancel a post. Queued posts are simply dropped. A Facebook post already scheduled on Facebook is
    deleted there. A YouTube video already uploaded must be deleted in YouTube Studio."""
    return scheduler.cancel(_me(), post_id)


@mcp.tool()
def reschedule_post(post_id: str, publish_at: str) -> str:
    """Change the time of a post that has not been sent to the platform yet (status queued or failed)."""
    p = scheduler.own_post(_me(), post_id)
    if p["status"] not in ("queued", "failed"):
        return (f"It is already {p['status']} on {p['platform']}. Cancel it and schedule a new one, "
                "or change the time in the platform's own app.")
    db.update_post(post_id, publish_at=db.iso(scheduler.parse_time(publish_at)), status="queued",
                   attempts=0, next_try_at=None, error=None)
    return "Rescheduled."


@mcp.tool()
def retry_post(post_id: str) -> str:
    """Put a failed post back in the queue."""
    return scheduler.retry(_me(), post_id)


def main() -> None:
    scheduler.migrate_secrets()
    mcp.run("stdio")


if __name__ == "__main__":
    main()
