"""Creating posts, and the worker that sends them."""
from __future__ import annotations

import logging
import threading
import time
import traceback
import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from . import config, db, media, preflight
from .errors import UserError
from .meta import redact
from .platforms import PUBLISHERS

log = logging.getLogger("socialauto")

PLATFORMS = ("youtube", "facebook", "instagram")
FINAL = {"scheduled", "published", "failed", "cancelled"}


def parse_time(value: str) -> datetime:
    """'now', or ISO 8601 ('2027-01-05 19:00', '2027-01-05T19:00+05:30'). No offset = settings.timezone."""
    v = (value or "now").strip()
    if v.lower() == "now":
        return db.now_utc()
    try:
        dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        raise UserError(f"{v[:40]} is not a time the app can read. Use 'now' or a time like "
                        "2027-01-05 19:00.") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo(config.load_settings().timezone))
    return dt.astimezone(ZoneInfo("UTC"))


def _pick_accounts(user_id: int, platform: str, wanted: list[str] | None) -> list[dict]:
    accs = db.list_accounts(user_id, platform)
    if not accs:
        raise UserError(f"No {platform} account is connected. Connect it in the dashboard first.")
    if wanted:
        w = {x.lower().lstrip("@") for x in wanted}
        chosen = [a for a in accs if a["account_id"].lower() in w or a["name"].lower() in w]
        if len(chosen) < len(w):
            names = ", ".join(f"{a['name']} ({a['account_id']})" for a in accs)
            raise UserError(f"Not every {platform} account asked for is connected. Connected: {names}.")
        return chosen
    if len(accs) == 1:
        return accs
    names = ", ".join(f"{a['name']} ({a['account_id']})" for a in accs)
    raise UserError(f"Several {platform} accounts are connected: {names}. Say which one in 'accounts'.")


def _kind_for(platform: str, kinds: list[str], fmt: str) -> str:
    n = len(kinds)
    if platform == "youtube":
        if n != 1 or kinds[0] != "video":
            raise UserError("YouTube needs exactly one video file.")
        return "video"
    if platform == "facebook":
        if n == 0:
            return "text"
        if n > 1:
            raise UserError("Facebook posts here take one image or one video. Schedule extra files separately.")
        if kinds[0] == "image":
            return "image"
        return "video" if fmt == "video" else "reel"
    if platform == "instagram":
        if n == 0:
            raise UserError("Instagram needs at least one image or video.")
        if fmt == "story":
            if n != 1:
                raise UserError("An Instagram story takes one file.")
            return "story"
        if n > 1:
            if n > 20:
                raise UserError("An Instagram carousel takes at most 20 files.")
            return "carousel"
        return "image" if kinds[0] == "image" else "reel"
    raise UserError(f"Unknown platform '{platform}'. Use youtube, facebook or instagram.")


def _kinds_for(platforms: list[str], kinds: list[str], facebook_format: str,
               instagram_format: str) -> list[tuple[str, str]]:
    out = []
    for platform in [p.lower().strip() for p in platforms]:
        fmt = {"facebook": facebook_format, "instagram": instagram_format}.get(platform, "auto")
        out.append((platform, _kind_for(platform, kinds, fmt)))
    return out


def check(*, platforms: list[str], media_sources: list[str], caption: str = "",
          captions: dict | None = None, facebook_format: str = "auto",
          instagram_format: str = "auto") -> dict:
    """Runs the file and caption checks without queuing anything."""
    sources = [media.normalize_source(s) for s in media_sources]
    kinds = [media.kind_of(s) for s in sources]
    captions = {k.lower(): v for k, v in (captions or {}).items()}
    items = [(pl, kind, captions.get(pl, caption))
             for pl, kind in _kinds_for(platforms, kinds, facebook_format, instagram_format)]
    issues, facts = preflight.check(items, sources)
    return {"ok": not any(i["level"] == "error" for i in issues), "issues": issues, "files": facts}


def schedule(*, user_id: int, platforms: list[str], media_sources: list[str], publish_at: str = "now",
             caption: str = "", title: str = "", captions: dict | None = None,
             tags: list[str] | None = None, accounts: dict | None = None,
             facebook_format: str = "auto", instagram_format: str = "auto",
             youtube_privacy: str = "public", made_for_kids: bool = False,
             contains_synthetic_media: bool | None = None, thumbnail: str = "",
             link: str = "", share_to_feed: bool = True, skip_media_checks: bool = False) -> dict:
    when = parse_time(publish_at)
    if when < db.now_utc() - timedelta(minutes=5):
        raise UserError(f"The publish time {when.isoformat()} is in the past.")
    sources = [media.normalize_source(s) for s in media_sources]
    kinds = [media.kind_of(s) for s in sources]
    if thumbnail:
        media.normalize_source(thumbnail)
    captions = {k.lower(): v for k, v in (captions or {}).items()}
    accounts = {k.lower(): v for k, v in (accounts or {}).items()}

    plan = []
    for platform, kind in _kinds_for(platforms, kinds, facebook_format, instagram_format):
        wanted = accounts.get(platform)
        if isinstance(wanted, str):
            wanted = [wanted]
        for acc in _pick_accounts(user_id, platform, wanted):
            text = captions.get(platform, caption)
            if platform == "youtube" and not (title or "").strip():
                raise UserError("YouTube needs a title.")
            opts = {"tags": tags or []}
            if platform == "youtube":
                opts.update(privacy=youtube_privacy, made_for_kids=made_for_kids,
                            category_id=config.load_settings().youtube_category_id)
                if contains_synthetic_media is not None:
                    opts["contains_synthetic_media"] = contains_synthetic_media
                if thumbnail:
                    opts["thumbnail"] = thumbnail
            if platform == "facebook" and link:
                opts["link"] = link
            if platform == "instagram":
                opts["share_to_feed"] = share_to_feed
            plan.append(dict(platform=platform, account_id=acc["account_id"], account=acc["name"],
                             kind=kind, text=text, opts=opts))

    warnings: list[dict] = []
    if not skip_media_checks:
        issues, _ = preflight.check([(p["platform"], p["kind"], p["text"]) for p in plan], sources)
        if any(i["level"] == "error" for i in issues):
            raise UserError(preflight.summary(issues))
        warnings = [i for i in issues if i["level"] == "warning"]

    group = uuid.uuid4().hex[:10]
    created = []
    for p in plan:
        row = db.add_post(user_id=user_id, group_id=group, platform=p["platform"], account_id=p["account_id"], kind=p["kind"],
                          media=sources, title=title, caption=p["text"], options=p["opts"], publish_at=when)
        created.append({"id": row["id"], "platform": p["platform"], "account": p["account"], "kind": p["kind"]})

    notes = [f"{w['platform'].capitalize()}{' (' + w['file'] + ')' if w['file'] else ''}: "
             f"{w['problem']} {w['fix']}" for w in warnings]
    if skip_media_checks:
        notes.append("File checks were skipped; the platform may reject this post.")
    if any(p["platform"] == "instagram" for p in plan):
        notes.append("Instagram posts go out from this PC at the set time, so the PC and the worker must be on then.")
    if any(p["platform"] == "instagram" and p["kind"] in ("image", "carousel", "story") and "image" in kinds
           for p in plan):
        s = config.load_settings()
        if not (s.public_base_url or s.cloudflared_path):
            notes.append("Instagram images need a public link setup (SETUP.md step 5); this post will fail without it.")
    if not worker_alive():
        notes.append("The worker is not running. Start it with start-socialauto.bat or nothing will be sent.")
    return {"group_id": group, "publish_at_utc": db.iso(when), "posts": created, "notes": notes}


def own_post(user_id: int, post_id: str) -> dict:
    """The post if it belongs to this user; other users' posts look the same as missing ones."""
    p = db.get_post(post_id)
    if not p or p.get("user_id", db.ADMIN_ID) != user_id:
        raise UserError(f"No post {post_id}")
    return p


def cancel(user_id: int, post_id: str) -> str:
    p = own_post(user_id, post_id)
    if p["status"] in ("queued", "failed"):
        db.update_post(post_id, status="cancelled")
        return "Cancelled. Nothing had been sent."
    if p["status"] == "scheduled":
        msg = PUBLISHERS[p["platform"]].cancel_remote(p)
        if p["platform"] == "facebook":
            db.update_post(post_id, status="cancelled")
        return msg
    if p["status"] == "processing":
        return "It is uploading right now and cannot be stopped. Check again in a minute."
    return f"Nothing to cancel: the post is {p['status']}."


def retry(user_id: int, post_id: str) -> str:
    p = own_post(user_id, post_id)
    if p["status"] != "failed":
        return "Only failed posts can be retried."
    db.update_post(post_id, status="queued", attempts=0, next_try_at=None, error=None)
    return "Queued again."


def migrate_secrets() -> None:
    """Older versions kept one Google and one Meta token; move them to admin's sign-ins."""
    from . import google_auth, meta
    db.list_users()               # makes sure the database is migrated first
    for mod in (google_auth, meta):
        try:
            mod.migrate_secrets()
        except Exception:  # noqa: BLE001
            log.exception("moving saved sign-ins failed")


# ---------------- worker ----------------

_sem = threading.Semaphore(3)


def worker_alive() -> bool:
    hb = db.kv_get("worker_heartbeat")
    return bool(hb) and db.now_utc() - db.parse_iso(hb) < timedelta(minutes=2)


def _process(post: dict) -> None:
    with _sem:
        try:
            res = PUBLISHERS[post["platform"]].send(post)
            db.update_post(post["id"], status=res["status"], remote_id=res["remote_id"],
                           remote_url=res.get("remote_url"), error=res.get("warning"), next_try_at=None)
            log.info("post %s %s on %s: %s", post["id"], res["status"], post["platform"], res.get("remote_url"))
        except Exception as exc:  # noqa: BLE001
            attempts = post["attempts"] + 1
            max_attempts = config.load_settings().max_attempts
            err = redact(f"{type(exc).__name__}: {exc}")
            log.error("post %s failed (attempt %s): %s\n%s", post["id"], attempts, err, redact(traceback.format_exc()))
            if attempts >= max_attempts:
                db.update_post(post["id"], status="failed", attempts=attempts, error=err)
            else:
                nxt = db.now_utc() + timedelta(minutes=5 * attempts)
                db.update_post(post["id"], status="queued", attempts=attempts, error=err, next_try_at=db.iso(nxt))
        finally:
            group = db.list_posts(group_id=post["group_id"])
            if all(g["status"] in FINAL for g in group):
                media.cleanup_cache(post["media"])


def tick() -> int:
    now = db.now_utc()
    db.kv_set("worker_heartbeat", db.iso(now))
    started = 0
    for p in db.queued_posts():
        if p["next_try_at"] and db.parse_iso(p["next_try_at"]) > now:
            continue
        if PUBLISHERS[p["platform"]].when(p, now) != "send":
            continue
        if not db.claim_post(p["id"]):
            continue
        threading.Thread(target=_process, args=(db.get_post(p["id"]),), daemon=True,
                         name=f"post-{p['id']}").start()
        started += 1
    return started


def run_worker(stop: threading.Event) -> None:
    migrate_secrets()
    n = db.reset_stuck()
    if n:
        log.warning("%s interrupted post(s) put back in the queue", n)
    interval = config.load_settings().worker_interval_sec
    while not stop.is_set():
        try:
            tick()
        except Exception:  # noqa: BLE001
            log.exception("worker tick failed")
        stop.wait(interval)
