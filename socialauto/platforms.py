"""Publishing to YouTube, Facebook Pages and Instagram.

Each publisher has:
  when(post, now) -> "send" | "wait" | "defer"   whether to act on a queued post now
  send(post)      -> {"status", "remote_id", "remote_url"}
  cancel_remote(post) -> str                     undo a post already handed to the platform
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta
from pathlib import Path

import requests

from . import db, media, meta

MIN_NATIVE = timedelta(minutes=11)   # Facebook needs at least 10 minutes ahead to schedule
MAX_NATIVE = timedelta(days=29)      # Facebook posts 30 days, Reels 29 days


def _account(post: dict) -> dict:
    """The connected account a post goes to, with the sign-in (login_id) whose token it uses."""
    acc = db.get_account(post.get("user_id", db.ADMIN_ID), post["platform"], post["account_id"])
    if not acc:
        raise RuntimeError(f"The {post['platform']} account {post['account_id']} was disconnected. "
                           "Add it again in the dashboard, then retry the post.")
    return acc


def _page_token(post: dict, page_id: str) -> str:
    return meta.page_token(_account(post)["login_id"], page_id)


def _due(post: dict, now: datetime) -> bool:
    return db.parse_iso(post["publish_at"]) <= now


# ============================== YouTube ==============================

class YouTube:
    name = "youtube"

    @staticmethod
    def when(post: dict, now: datetime) -> str:
        return "send"  # upload right away; YouTube itself publishes at status.publishAt

    @staticmethod
    def send(post: dict) -> dict:
        from googleapiclient.http import MediaFileUpload
        from . import google_auth

        opts = post["options"]
        path = media.fetch(post["media"][0])
        publish_at = db.parse_iso(post["publish_at"])
        schedule = publish_at > db.now_utc() + timedelta(minutes=2)
        status = {"selfDeclaredMadeForKids": bool(opts.get("made_for_kids", False))}
        if opts.get("contains_synthetic_media") is not None:
            status["containsSyntheticMedia"] = bool(opts["contains_synthetic_media"])
        if schedule:
            status["privacyStatus"] = "private"
            status["publishAt"] = publish_at.strftime("%Y-%m-%dT%H:%M:%SZ")
        else:
            status["privacyStatus"] = opts.get("privacy", "public")
        body = {
            "snippet": {
                "title": (post["title"] or path.stem)[:100],
                "description": post["caption"][:5000],
                "tags": opts.get("tags", [])[:30],
                "categoryId": str(opts.get("category_id", "22")),
            },
            "status": status,
        }
        yt = google_auth.youtube(_account(post)["login_id"])
        upload = MediaFileUpload(str(path), chunksize=8 * 1024 * 1024, resumable=True)
        req = yt.videos().insert(part="snippet,status", body=body, media_body=upload,
                                 notifySubscribers=bool(opts.get("notify_subscribers", True)))
        resp = None
        while resp is None:
            _, resp = req.next_chunk()
        vid = resp["id"]
        warning = None
        if opts.get("thumbnail"):
            try:  # never fail (and re-upload) the video because of the thumbnail
                thumb = media.fetch(media.normalize_source(opts["thumbnail"]))
                yt.thumbnails().set(videoId=vid, media_body=MediaFileUpload(str(thumb))).execute()
            except Exception as exc:  # noqa: BLE001
                warning = f"Video uploaded, but the thumbnail failed: {exc}"
        return {"status": "scheduled" if schedule else "published", "warning": warning,
                "remote_id": vid, "remote_url": f"https://youtu.be/{vid}"}

    @staticmethod
    def cancel_remote(post: dict) -> str:
        return (f"The video is already on YouTube as a private scheduled video ({post['remote_url']}). "
                "Delete it in YouTube Studio; this app has upload-only access.")


# ============================== Facebook ==============================

class Facebook:
    name = "facebook"

    @staticmethod
    def when(post: dict, now: datetime) -> str:
        delta = db.parse_iso(post["publish_at"]) - now
        if delta <= timedelta(0):
            return "send"            # due: publish now
        if MIN_NATIVE <= delta <= MAX_NATIVE:
            return "send"            # hand it to Facebook's own scheduler
        if delta > MAX_NATIVE:
            return "defer"           # too far ahead; wait until inside the window
        return "wait"                # less than 11 min ahead: publish ourselves when due

    @staticmethod
    def send(post: dict) -> dict:
        page = post["account_id"]
        token = _page_token(post, page)
        publish_at = db.parse_iso(post["publish_at"])
        schedule = publish_at - db.now_utc() >= timedelta(minutes=10)
        ts = int(publish_at.timestamp())
        sched = {"published": "false", "scheduled_publish_time": ts} if schedule else {"published": "true"}
        kind, caption, opts = post["kind"], post["caption"], post["options"]

        if kind == "text":
            data = {"message": caption, **sched}
            if opts.get("link"):
                data["link"] = opts["link"]
            res = meta.post(f"{page}/feed", token, **data)
            pid = res["id"]

        elif kind == "image":
            path = media.fetch(post["media"][0])
            with open(path, "rb") as fh:
                res = meta.post(f"{page}/photos", token, files={"source": (path.name, fh)},
                                caption=caption, **sched)
            pid = res.get("post_id") or res["id"]

        elif kind == "reel":
            path = media.fetch(post["media"][0])
            start = meta.post(f"{page}/video_reels", token, upload_phase="start")
            video_id, upload_url = start["video_id"], start["upload_url"]
            with open(path, "rb") as fh:
                meta.check(requests.post(upload_url, data=fh, timeout=3600, headers={
                    "Authorization": f"OAuth {token}", "offset": "0",
                    "file_size": str(path.stat().st_size)}))
            finish = {"video_id": video_id, "upload_phase": "finish", "description": caption}
            if schedule:
                finish.update(video_state="SCHEDULED", scheduled_publish_time=ts)
            else:
                finish["video_state"] = "PUBLISHED"
            meta.post(f"{page}/video_reels", token, **finish)
            pid = video_id

        elif kind == "video":
            path = media.fetch(post["media"][0])
            with open(path, "rb") as fh:
                res = meta.post(f"{page}/videos", token, video=True, files={"source": (path.name, fh)},
                                title=post["title"], description=caption, **sched)
            pid = res["id"]
        else:
            raise ValueError(f"Facebook does not support kind '{kind}'")

        return {"status": "scheduled" if schedule else "published",
                "remote_id": pid, "remote_url": f"https://www.facebook.com/{pid}"}

    @staticmethod
    def cancel_remote(post: dict) -> str:
        meta.delete(post["remote_id"], _page_token(post, post["account_id"]))
        return "Deleted the scheduled post from Facebook."


# ============================== Instagram ==============================

class Instagram:
    name = "instagram"

    @staticmethod
    def when(post: dict, now: datetime) -> str:
        return "send" if _due(post, now) else "wait"   # no native scheduling: publish when due

    @staticmethod
    def _wait_ready(container: str, token: str, timeout: int = 900) -> None:
        deadline = time.time() + timeout
        while True:
            st = meta.get(container, token, fields="status_code,status").get("status_code")
            if st in ("FINISHED", "PUBLISHED"):
                return
            if st in ("ERROR", "EXPIRED"):
                detail = meta.get(container, token, fields="status").get("status", "")
                raise RuntimeError(f"Instagram could not process the media ({st}): {detail}")
            if time.time() > deadline:
                raise RuntimeError("Instagram took too long to process the media.")
            time.sleep(15)

    @staticmethod
    def _video_container(ig: str, token: str, path: Path, media_type: str, **params) -> str:
        res = meta.post(f"{ig}/media", token, upload_type="resumable", media_type=media_type, **params)
        with open(path, "rb") as fh:
            meta.check(requests.post(res["uri"], data=fh, timeout=3600, headers={
                "Authorization": f"OAuth {token}", "offset": "0", "file_size": str(path.stat().st_size)}))
        return res["id"]

    @staticmethod
    def _image_container(ig: str, token: str, source: str, **params) -> str:
        jpg = media.to_jpeg(media.fetch(source))
        url = media.public_link(jpg)
        return meta.post(f"{ig}/media", token, image_url=url, **params)["id"]

    @classmethod
    def send(cls, post: dict) -> dict:
        ig = post["account_id"]
        acc = _account(post)
        token = meta.page_token(acc["login_id"], acc["meta"]["page_id"])
        kind, caption, opts, srcs = post["kind"], post["caption"], post["options"], post["media"]
        try:
            if kind == "image":
                cid = cls._image_container(ig, token, srcs[0], caption=caption)
            elif kind == "reel":
                cid = cls._video_container(ig, token, media.fetch(srcs[0]), "REELS", caption=caption,
                                           share_to_feed=str(opts.get("share_to_feed", True)).lower())
            elif kind == "story":
                if media.kind_of(srcs[0]) == "video":
                    cid = cls._video_container(ig, token, media.fetch(srcs[0]), "STORIES")
                else:
                    cid = cls._image_container(ig, token, srcs[0], media_type="STORIES")
            elif kind == "carousel":
                children = []
                for s in srcs:
                    if media.kind_of(s) == "video":
                        c = cls._video_container(ig, token, media.fetch(s), "VIDEO", is_carousel_item="true")
                    else:
                        c = cls._image_container(ig, token, s, is_carousel_item="true")
                    cls._wait_ready(c, token)
                    children.append(c)
                cid = meta.post(f"{ig}/media", token, media_type="CAROUSEL",
                                children=",".join(children), caption=caption)["id"]
            else:
                raise ValueError(f"Instagram does not support kind '{kind}'")
            cls._wait_ready(cid, token)
            mid = meta.post(f"{ig}/media_publish", token, creation_id=cid)["id"]
        finally:
            media.revoke_links()
            media.stop_tunnel()
        try:  # published already; a failed lookup must not trigger a retry (double post)
            link = meta.get(mid, token, fields="permalink").get("permalink", "")
        except Exception:  # noqa: BLE001
            link = ""
        return {"status": "published", "remote_id": mid, "remote_url": link}

    @staticmethod
    def cancel_remote(post: dict) -> str:
        return "Already published on Instagram. Delete it in the Instagram app if needed."


PUBLISHERS = {"youtube": YouTube, "facebook": Facebook, "instagram": Instagram}
