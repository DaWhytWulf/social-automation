import time
from pathlib import Path
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from socialauto import config, db, media, scheduler, vault
from socialauto.platforms import PUBLISHERS, Facebook, Instagram


def _client(username="admin", password="admin", raise_errors=True):
    """A dashboard client that has signed in."""
    from socialauto import server
    c = TestClient(server.app, base_url="http://localhost:8765", raise_server_exceptions=raise_errors)
    h = {"x-token": server.SESSION_TOKEN}
    r = c.post("/api/login", json={"username": username, "password": password}, headers=h)
    assert r.status_code == 200, r.text
    return c, h


# ---------- time parsing ----------

def test_naive_time_uses_settings_timezone():
    dt = scheduler.parse_time("2027-01-05 19:00")
    assert dt.isoformat() == "2027-01-05T13:30:00+00:00"      # Asia/Kolkata is UTC+5:30


def test_offset_and_z_times():
    assert scheduler.parse_time("2027-01-05T13:30:00Z").hour == 13
    assert scheduler.parse_time("2027-01-05T19:00+05:30").hour == 13


# ---------- scheduling rules ----------

def test_schedule_all_three(files, accounts):
    r = scheduler.schedule(user_id=1, platforms=["youtube", "facebook", "instagram"], media_sources=[files["video"]],
                           publish_at="2099-01-01 10:00", caption="hi", title="T")
    kinds = {p["platform"]: p["kind"] for p in r["posts"]}
    assert kinds == {"youtube": "video", "facebook": "reel", "instagram": "reel"}
    assert len(db.list_posts(group_id=r["group_id"])) == 3


def test_youtube_needs_title_and_video(files, accounts):
    with pytest.raises(ValueError, match="title"):
        scheduler.schedule(user_id=1, platforms=["youtube"], media_sources=[files["video"]], publish_at="2099-01-01")
    with pytest.raises(ValueError, match="one video"):
        scheduler.schedule(user_id=1, platforms=["youtube"], media_sources=[files["image"]], title="x", publish_at="2099-01-01")


def test_instagram_carousel_and_facebook_text(files, accounts):
    r = scheduler.schedule(user_id=1, platforms=["instagram"], media_sources=[files["image"], files["video"]],
                           publish_at="2099-01-01")
    assert r["posts"][0]["kind"] == "carousel"
    r = scheduler.schedule(user_id=1, platforms=["facebook"], media_sources=[], caption="text only", publish_at="2099-01-01")
    assert r["posts"][0]["kind"] == "text"


def test_rejects_past_time_missing_file_and_unconnected(files, accounts):
    with pytest.raises(ValueError, match="past"):
        scheduler.schedule(user_id=1, platforms=["facebook"], media_sources=[], caption="x", publish_at="2020-01-01")
    with pytest.raises(ValueError, match="not found"):
        scheduler.schedule(user_id=1, platforms=["facebook"], media_sources=[str(Path(files["video"]).with_name("missing.mp4"))], publish_at="now")
    db.remove_account(1, "instagram", "IG1")
    with pytest.raises(ValueError, match="No instagram account"):
        scheduler.schedule(user_id=1, platforms=["instagram"], media_sources=[files["image"]], publish_at="now")


def test_per_platform_captions(files, accounts):
    r = scheduler.schedule(user_id=1, platforms=["facebook", "instagram"], media_sources=[files["image"]],
                           caption="base", captions={"instagram": "ig text"}, publish_at="2099-01-01")
    by = {p["platform"]: db.get_post(p["id"])["caption"] for p in r["posts"]}
    assert by == {"facebook": "base", "instagram": "ig text"}


# ---------- when each platform acts ----------

def _post(delta):
    return {"publish_at": db.iso(db.now_utc() + delta)}


def test_facebook_windows():
    now = db.now_utc()
    assert Facebook.when(_post(timedelta(minutes=-1)), now) == "send"
    assert Facebook.when(_post(timedelta(minutes=5)), now) == "wait"
    assert Facebook.when(_post(timedelta(days=3)), now) == "send"
    assert Facebook.when(_post(timedelta(days=40)), now) == "defer"


def test_instagram_waits_until_due():
    now = db.now_utc()
    assert Instagram.when(_post(timedelta(hours=2)), now) == "wait"
    assert Instagram.when(_post(timedelta(seconds=-1)), now) == "send"


# ---------- worker ----------

def _run_worker_once():
    import threading
    scheduler.tick()
    for t in threading.enumerate():
        if t.name.startswith("post-"):
            t.join(timeout=10)


def test_worker_sends_and_records(files, accounts, monkeypatch):
    sent = []

    class Fake:
        when = staticmethod(lambda p, now: "send")

        @staticmethod
        def send(p):
            sent.append(p["id"])
            return {"status": "published", "remote_id": "R1", "remote_url": "https://x/R1"}

    monkeypatch.setitem(PUBLISHERS, "facebook", Fake)
    r = scheduler.schedule(user_id=1, platforms=["facebook"], media_sources=[], caption="x", publish_at="now")
    _run_worker_once()
    p = db.get_post(r["posts"][0]["id"])
    assert p["status"] == "published" and p["remote_id"] == "R1" and sent == [p["id"]]
    _run_worker_once()
    assert len(sent) == 1           # never sent twice
    assert scheduler.worker_alive()


def test_worker_retries_then_fails(accounts, monkeypatch):
    class Boom:
        when = staticmethod(lambda p, now: "send")

        @staticmethod
        def send(p):
            raise RuntimeError("API down")

    monkeypatch.setitem(PUBLISHERS, "facebook", Boom)
    r = scheduler.schedule(user_id=1, platforms=["facebook"], media_sources=[], caption="x", publish_at="now")
    pid = r["posts"][0]["id"]
    for _ in range(config.load_settings().max_attempts):
        db.update_post(pid, next_try_at=None)   # skip the back-off wait
        _run_worker_once()
    p = db.get_post(pid)
    assert p["status"] == "failed" and "API down" in p["error"]
    assert scheduler.retry(1, pid) == "Queued again."


def test_cancel_queued(accounts):
    r = scheduler.schedule(user_id=1, platforms=["facebook"], media_sources=[], caption="x", publish_at="2099-01-01")
    pid = r["posts"][0]["id"]
    assert "Cancelled" in scheduler.cancel(1, pid)
    assert db.get_post(pid)["status"] == "cancelled"


def test_stuck_posts_requeued(accounts):
    r = scheduler.schedule(user_id=1, platforms=["facebook"], media_sources=[], caption="x", publish_at="2099-01-01")
    pid = r["posts"][0]["id"]
    assert db.claim_post(pid) and not db.claim_post(pid)
    assert db.reset_stuck() == 1 and db.get_post(pid)["status"] == "queued"


# ---------- secrets and media ----------

def test_vault_chunks_long_values():
    big = {"token": "x" * 5000}
    vault.set_secret("big", big)
    assert vault.get_secret("big") == big
    vault.delete_secret("big")
    assert vault.get_secret("big") is None


def test_links_are_refused(files):
    for link in ("https://drive.google.com/file/d/1AbCdEfGhIjKlMnOp/view", "drive:1AbCdEfGhIjKlMnOp",
                 "http://example.com/a.mp4", "www.example.com/a.mp4"):
        with pytest.raises(ValueError, match="Links are not supported"):
            media.normalize_source(link)
    assert media.normalize_source(files["video"]).endswith("clip.mp4")


def test_moved_file_fails_clearly(tmp_path):
    with pytest.raises(FileNotFoundError, match="moved or deleted"):
        media.fetch(str(tmp_path / "gone.mp4"))


def test_png_becomes_jpeg(files):
    out = media.to_jpeg(media.Path(files["image"]))
    assert out.suffix == ".jpg" and out.read_bytes()[:2] == b"\xff\xd8"


def test_public_link_serves_only_known_tokens(files, monkeypatch):
    import requests
    s = config.load_settings()
    s.public_base_url = "https://example.test"
    s.media_port = 18766
    config.save_settings(s)
    jpg = media.to_jpeg(media.Path(files["image"]))
    url = media.public_link(jpg)
    path = url.replace("https://example.test", "")
    ok = requests.get(f"http://127.0.0.1:18766{path}", timeout=5)
    assert ok.status_code == 200 and ok.content[:2] == b"\xff\xd8"
    bad = requests.get("http://127.0.0.1:18766/m/" + "a" * 40, timeout=5)
    assert bad.status_code == 404
    media.revoke_links()
    assert requests.get(f"http://127.0.0.1:18766{path}", timeout=5).status_code == 404


def test_public_link_requires_setup(files):
    with pytest.raises(RuntimeError, match="public link"):
        media.public_link(media.Path(files["image"]))


# ---------- dashboard guard ----------

def test_dashboard_blocks_foreign_hosts_and_missing_token():
    from socialauto import server
    c = TestClient(server.app, base_url="http://localhost:8765")
    h = {"x-token": server.SESSION_TOKEN}
    assert c.get("/api/state").status_code == 403                                   # no token
    assert c.get("/api/state", headers=h).status_code == 401                        # not signed in
    evil = TestClient(server.app, base_url="http://evil.example:8765")
    assert evil.get("/", ).status_code == 403                                       # DNS rebinding
    page = c.get("/").text
    assert server.SESSION_TOKEN in page and "__TOKEN__" not in page and 'id="login"' in page
    c, h = _client()
    assert c.get("/api/state", headers=h).status_code == 200
    assert 'id="login"' not in c.get("/").text


def test_settings_validation():
    from socialauto import server
    c, h = _client()
    assert c.post("/api/settings", json={"timezone": "Mars/Base"}, headers=h).status_code == 400
    assert c.post("/api/settings", json={"public_base_url": "http://x"}, headers=h).status_code == 400
    assert c.post("/api/settings", json={"timezone": "Europe/London"}, headers=h).status_code == 200
    assert config.load_settings().timezone == "Europe/London"


def test_mcp_tools_registered():
    import asyncio
    from socialauto.mcp_server import mcp
    tools = asyncio.run(mcp.list_tools())
    names = {t.name for t in tools}
    assert {"list_accounts", "schedule_post", "list_posts", "cancel_post", "reschedule_post",
            "retry_post", "check_media", "get_post"} <= names
    assert "find_drive_files" not in names


# ---------- security fixes ----------

def test_callback_error_text_is_escaped():
    from socialauto import server
    c, _ = _client()
    r = c.get("/auth/google/callback", params={"error": "<script>alert(1)</script>"})
    assert "<script>" not in r.text and "&lt;script&gt;" in r.text
    r = c.get("/auth/meta/callback", params={"error_description": "<img src=x onerror=alert(1)>"})
    assert "<img" not in r.text


def test_redact_hides_tokens():
    from socialauto.meta import redact
    s = redact("GET /v27.0/me?access_token=EAAB123secret&fields=id failed; Authorization: Bearer EAABxxxxxxxxxxxxxxxxxxxxxx")
    assert "EAAB123secret" not in s and "EAABxxxxxxxx" not in s


def test_cloudflared_path_must_be_cloudflared():
    from socialauto import server
    c, h = _client()
    r = c.post("/api/settings", json={"cloudflared_path": "C:/Windows/System32/cmd.exe"}, headers=h)
    assert r.status_code == 400


def test_cloudflared_must_be_in_tools_dir(monkeypatch):
    from socialauto import server
    tools = config.DATA_DIR / "tools"
    (tools / "cloudflared").mkdir(parents=True)
    exe = tools / "cloudflared" / "cloudflared.exe"
    exe.write_bytes(b"x")
    monkeypatch.setattr(config, "TOOLS_DIR", tools)
    c, h = _client()
    assert c.post("/api/settings", json={"cloudflared_path": str(exe)}, headers=h).status_code == 200
    outside = config.DATA_DIR / "cloudflared.exe"
    outside.write_bytes(b"x")
    assert c.post("/api/settings", json={"cloudflared_path": str(outside)}, headers=h).status_code == 400
    assert c.post("/api/settings", json={"cloudflared_path": str(tools / ".." / "cloudflared.exe")}, headers=h).status_code == 400


# ---------- file checks before scheduling ----------

def _video(**kw):
    f = {"kind": "video", "size": 20 * 1024 * 1024, "duration": 45.0, "width": 1080, "height": 1920,
         "fps": 30.0, "vcodec": "h264", "acodec": "aac", "container": "mov,mp4,m4a,3gp,3g2,mj2"}
    f.update(kw)
    return f


def _stub(monkeypatch, facts):
    monkeypatch.setattr(media, "read", lambda path: (facts(path) if callable(facts) else facts, None))


def test_good_vertical_short_passes_everywhere(files, accounts, monkeypatch):
    _stub(monkeypatch, _video())
    r = scheduler.check(platforms=["youtube", "facebook", "instagram"], media_sources=[files["video"]])
    assert r["ok"] and all(i["level"] == "warning" for i in r["issues"])
    assert any("Short" in i["problem"] for i in r["issues"])           # YouTube note only


def test_long_video_blocks_reels_but_not_youtube(files, accounts, monkeypatch):
    _stub(monkeypatch, _video(duration=20 * 60))
    r = scheduler.check(platforms=["youtube", "facebook", "instagram"], media_sources=[files["video"]])
    errs = {(i["platform"], i["level"]) for i in r["issues"]}
    assert ("instagram", "error") in errs and ("facebook", "error") in errs
    assert ("youtube", "warning") in errs and ("youtube", "error") not in errs
    with pytest.raises(ValueError, match="90 s"):
        scheduler.schedule(user_id=1, platforms=["facebook"], media_sources=[files["video"]], publish_at="2099-01-01")
    assert db.list_posts() == []


def test_story_limits_and_codec_fix(files, accounts, monkeypatch):
    _stub(monkeypatch, _video(duration=75, vcodec="prores", fps=120))
    r = scheduler.check(platforms=["instagram"], media_sources=[files["video"]], instagram_format="story")
    problems = " ".join(i["problem"] for i in r["issues"])
    assert "60 s" in problems and "prores" in problems and "120 fps" in problems
    assert any("ffmpeg -i" in i["fix"] for i in r["issues"])


def test_landscape_reel_warns_and_wide_video_errors(files, accounts, monkeypatch):
    _stub(monkeypatch, _video(width=3840, height=2160))
    r = scheduler.check(platforms=["instagram", "facebook"], media_sources=[files["video"]])
    ig = [i for i in r["issues"] if i["platform"] == "instagram"]
    assert any(i["level"] == "error" and "1920 px" in i["problem"] for i in ig)
    assert any(i["level"] == "warning" and "9:16" in i["problem"] for i in ig)
    assert not any(i["platform"] == "facebook" and i["level"] == "error" for i in r["issues"])


def test_instagram_image_ratio_and_caption_limits(files, accounts, monkeypatch):
    _stub(monkeypatch, {"kind": "image", "size": 1000, "width": 1080, "height": 1920})
    cap = " ".join(f"#t{i}" for i in range(31))
    r = scheduler.check(platforms=["instagram"], media_sources=[files["image"]], caption=cap)
    problems = " ".join(i["problem"] for i in r["issues"])
    assert not r["ok"] and "4:5" in problems and "31 hashtags" in problems
    with pytest.raises(ValueError, match="2200"):
        scheduler.schedule(user_id=1, platforms=["instagram"], media_sources=[files["image"]], publish_at="2099-01-01",
                           caption="x" * 2201, skip_media_checks=False)


def test_unreadable_file_and_skip_checks(files, accounts, monkeypatch):
    monkeypatch.setattr(media, "read", lambda path: (None, "clip.mp4 is not a readable video."))
    with pytest.raises(ValueError, match="not a readable video"):
        scheduler.schedule(user_id=1, platforms=["instagram"], media_sources=[files["video"]], publish_at="2099-01-01")
    r = scheduler.schedule(user_id=1, platforms=["instagram"], media_sources=[files["video"]], publish_at="2099-01-01",
                           skip_media_checks=True)
    assert len(r["posts"]) == 1 and any("skipped" in n for n in r["notes"])


def test_missing_ffprobe_is_a_warning_not_a_block(files, accounts):
    r = scheduler.check(platforms=["instagram"], media_sources=[files["video"]])
    assert r["ok"] and any("ffprobe" in i["problem"] for i in r["issues"])


def test_wide_image_is_scaled_for_instagram(tmp_path):
    from PIL import Image
    big = tmp_path / "wide.png"
    Image.new("RGB", (3000, 2000), (10, 10, 10)).save(big)
    out = media.to_jpeg(big)
    with Image.open(out) as im:
        assert im.size == (1440, 960)


def test_real_probe_with_ffmpeg(tmp_path, monkeypatch):
    import shutil
    import subprocess
    monkeypatch.delenv("SOCIALAUTO_FFPROBE", raising=False)
    exe = media.ffprobe_path()
    ffmpeg = exe and str(media.Path(exe).with_name(media.Path(exe).name.replace("ffprobe", "ffmpeg")))
    if not exe or not (shutil.which("ffmpeg") or media.Path(ffmpeg).is_file()):
        pytest.skip("FFmpeg not installed")
    ffmpeg = ffmpeg if media.Path(ffmpeg).is_file() else shutil.which("ffmpeg")
    clip = tmp_path / "v.mp4"
    subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i", "color=c=blue:s=540x960:r=30:d=4",
                    "-f", "lavfi", "-i", "sine=d=4", "-shortest", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", str(clip)], check=True, timeout=120)
    f = media.probe(str(clip))
    assert (f["width"], f["height"], f["vcodec"], f["acodec"]) == (540, 960, "h264", "aac")
    assert 3.5 < f["duration"] < 4.5 and f["fps"] == 30


# ---------- post editor endpoints ----------

def test_inspect_gives_facts_and_a_preview_only_for_picked_files(files, accounts):
    c, h = _client()
    r = c.post("/api/media/inspect", json={"paths": [files["image"], "https://example.com/a.mp4",
                                                     files["image"] + ".missing"]}, headers=h).json()["files"]
    assert r[0]["kind"] == "image" and r[0]["facts"]["width"] == 1080 and r[0]["preview"].startswith("/preview/")
    assert "Links are not supported" in r[1]["error"] and "not found" in r[2]["error"]
    assert c.get(r[0]["preview"]).status_code == 200
    assert c.get("/preview/" + "x" * 32).status_code == 404
    assert c.post("/api/media/inspect", json={"paths": [files["image"]]}).status_code == 403   # no token


def test_editor_check_and_schedule(files, accounts, monkeypatch):
    c, h = _client()
    body = {"platforms": ["instagram", "facebook"], "media": [files["image"]], "caption": "hi",
            "captions": {"instagram": "ig only #a"}}
    r = c.post("/api/check", json=body, headers=h).json()
    assert r["ok"] is True
    r = c.post("/api/schedule", json={**body, "publish_at": "2099-01-01 10:00"}, headers=h)
    assert r.status_code == 200
    caps = {p["platform"]: p["caption"] for p in db.list_posts()}
    assert caps == {"instagram": "ig only #a", "facebook": "hi"}
    bad = c.post("/api/schedule", json={**body, "publish_at": "2000-01-01 10:00"}, headers=h)
    assert bad.status_code == 400 and "past" in bad.json()["detail"]


# ---------- users, sign-in and several accounts (ADR-003) ----------

def test_passwords_are_hashed_and_checked():
    from socialauto import passwords
    h = passwords.hash_password("s3cret-pass")
    assert "s3cret-pass" not in h and h.startswith("scrypt$")
    assert passwords.verify_password("s3cret-pass", h) and not passwords.verify_password("wrong", h)
    assert not passwords.verify_password("x", "garbage")


def test_first_start_has_admin_with_starter_password():
    admin = db.check_password("admin", "admin")
    assert admin and admin["is_admin"] and db.is_default_password(admin["id"])
    assert db.check_password("admin", "nope") is None and db.check_password("ghost", "admin") is None


def test_login_cookie_logout_and_lockout():
    from socialauto import server
    server._fails.clear()
    c = TestClient(server.app, base_url="http://localhost:8765")
    h = {"x-token": server.SESSION_TOKEN}
    r = c.post("/api/login", json={"username": "admin", "password": "admin"}, headers=h)
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie
    assert c.get("/api/state", headers=h).json()["me"]["default_password"] is True
    c.post("/api/logout", headers=h)
    assert c.get("/api/state", headers=h).status_code == 401
    for _ in range(server.MAX_TRIES):
        assert c.post("/api/login", json={"username": "admin", "password": "bad"}, headers=h).status_code == 401
    r = c.post("/api/login", json={"username": "admin", "password": "admin"}, headers=h)
    assert r.status_code == 429                                            # locked even with the right password
    server._fails.clear()


def test_pages_that_start_sign_ins_need_a_session():
    from socialauto import server
    c = TestClient(server.app, base_url="http://localhost:8765", follow_redirects=False)
    for path in ("/connect/google", "/connect/meta", "/auth/google/callback", "/preview/abc"):
        r = c.get(path)
        assert r.status_code in (302, 307) and r.headers["location"] == "/", path


def test_change_password_ends_sessions():
    c, h = _client()
    assert c.post("/api/me/password", json={"current": "wrong", "new": "longenough1"}, headers=h).status_code == 400
    assert c.post("/api/me/password", json={"current": "admin", "new": "short"}, headers=h).status_code == 400
    assert c.post("/api/me/password", json={"current": "admin", "new": "longenough1"}, headers=h).status_code == 200
    assert c.get("/api/state", headers=h).status_code == 401
    c2, h2 = _client("admin", "longenough1")
    assert c2.get("/api/state", headers=h2).json()["me"]["default_password"] is False


def test_only_admins_manage_users_and_setup():
    c, h = _client()
    assert c.post("/api/users", json={"username": "x", "password": "longenough1"}, headers=h).status_code == 400
    bob = c.post("/api/users", json={"username": "bob", "password": "longenough1"}, headers=h).json()
    assert c.post("/api/users", json={"username": "BOB", "password": "longenough1"}, headers=h).status_code == 400
    b, bh = _client("bob", "longenough1")
    st = b.get("/api/state", headers=bh).json()
    assert st["me"]["is_admin"] is False and st["users"] == []
    for path, body in (("/api/users", {"username": "eve", "password": "longenough1"}),
                       ("/api/settings", {"timezone": "UTC"}), ("/api/google/client", {"json": "{}"}),
                       ("/api/meta/app", {"app_id": "1", "app_secret": "2"}),
                       (f"/api/users/{db.ADMIN_ID}/password", {"password": "hijacked123"})):
        assert b.post(path, json=body, headers=bh).status_code == 403, path
    assert c.post(f"/api/users/{db.ADMIN_ID}/delete", headers=h).status_code == 400   # not yourself
    assert c.post(f"/api/users/{bob['id']}/password", json={"password": "newpass123"}, headers=h).status_code == 200
    assert b.get("/api/state", headers=bh).status_code == 401                          # bob signed out


def test_users_only_see_their_own_accounts_and_posts(files, accounts):
    c, h = _client()
    bob = c.post("/api/users", json={"username": "bob", "password": "longenough1"}, headers=h).json()
    lb = db.add_login(bob["id"], "meta", "Bob")
    db.upsert_account(bob["id"], lb, "facebook", "PB", "Bob's Page")
    admin_post = scheduler.schedule(user_id=db.ADMIN_ID, platforms=["facebook"], media_sources=[], caption="a",
                                    publish_at="2099-01-01")["posts"][0]["id"]
    b, bh = _client("bob", "longenough1")
    st = b.get("/api/state", headers=bh).json()
    assert [a["name"] for a in st["accounts"]] == ["Bob's Page"] and st["posts"] == []
    # Bob cannot post to, cancel or remove the admin's things.
    r = b.post("/api/schedule", json={"platforms": ["facebook"], "media": [], "caption": "x",
                                      "publish_at": "2099-01-01", "accounts": {"facebook": "P1"}}, headers=bh)
    assert r.status_code == 400 and "Bob's Page" in r.json()["detail"]                # not silently redirected
    assert b.post(f"/api/posts/{admin_post}/cancel", headers=bh).status_code == 400
    assert db.get_post(admin_post)["status"] == "queued"
    assert b.post("/api/accounts/remove", json={"platform": "facebook", "account_id": "P1"}, headers=bh).status_code == 404
    assert b.post(f"/api/logins/{accounts['meta']}/remove", headers=bh).status_code == 404
    with pytest.raises(ValueError):
        scheduler.cancel(bob["id"], admin_post)


def test_several_google_sign_ins_are_kept(monkeypatch):
    from socialauto import google_auth

    class FakeFlow:
        def __init__(self, token): self.credentials = type("C", (), {"to_json": lambda s: token})()
        def fetch_token(self, **kw): pass

    channels = {"t1": [{"id": "UC1", "snippet": {"title": "First"}}],
                "t2": [{"id": "UC2", "snippet": {"title": "Second"}}, {"id": "UC3", "snippet": {"title": "Third"}}]}
    monkeypatch.setattr(google_auth.Credentials, "from_authorized_user_info",
                        staticmethod(lambda info, scopes=None: info["tok"]))
    monkeypatch.setattr(google_auth, "_channels", lambda tok: channels[tok])
    for state, tok in (("s1", "t1"), ("s2", "t2"), ("s3", "t1")):   # t1 twice: same channel again
        google_auth._pending[state] = (FakeFlow(f'{{"tok": "{tok}"}}'), db.ADMIN_ID, time.time())
        google_auth.finish(state, "http://localhost/cb", db.ADMIN_ID)
    logins = db.list_logins(db.ADMIN_ID, "google")
    assert len(logins) == 2
    assert sorted(a["name"] for a in db.list_accounts(db.ADMIN_ID, "youtube")) == ["First", "Second", "Third"]
    for l in logins:
        assert vault.get_secret(f"google_token:{l['id']}") is not None
    # A sign-in started by one user cannot be finished for another.
    google_auth._pending["s4"] = (FakeFlow('{"tok": "t1"}'), db.ADMIN_ID, time.time())
    with pytest.raises(RuntimeError):
        google_auth.finish("s4", "http://localhost/cb", 99)
    # Removing one sign-in keeps the other.
    google_auth.remove_login(logins[0]["id"])
    assert sorted(a["name"] for a in db.list_accounts(db.ADMIN_ID, "youtube")) == ["Second", "Third"]
    assert vault.get_secret(f"google_token:{logins[0]['id']}") is None


def test_several_meta_sign_ins_and_tokens_per_login(monkeypatch):
    from socialauto import meta
    vault.set_secret("meta_app", {"app_id": "1", "app_secret": "2", "config_id": ""})
    people = {"tokA": ({"id": "fbA", "name": "Ann"}, [{"id": "P1", "name": "Page One", "access_token": "ptA1",
                                                       "instagram_business_account": {"id": "IG1", "username": "one"}}]),
              "tokB": ({"id": "fbB", "name": "Ben"}, [{"id": "P2", "name": "Page Two", "access_token": "ptB2"}])}
    current = {}

    def fake_requests_get(url, params=None, timeout=0):
        tok = "tokA" if current["who"] == "A" else "tokB"
        return type("R", (), {"status_code": 200, "json": lambda s: {"access_token": tok}, "text": ""})()

    def fake_get(path, token, **params):
        me, pages = people[token]
        return me if path == "me" else {"data": pages}

    monkeypatch.setattr(meta.requests, "get", fake_requests_get)
    monkeypatch.setattr(meta, "get", fake_get)
    for who in ("A", "B", "A"):
        current["who"] = who
        meta._pending_states["st"] = (time.time(), db.ADMIN_ID)
        meta.finish("st", "code", "http://localhost/cb", db.ADMIN_ID)
    logins = {l["label"]: l["id"] for l in db.list_logins(db.ADMIN_ID, "meta")}
    assert set(logins) == {"Ann", "Ben"}
    assert meta.page_token(logins["Ann"], "P1") == "ptA1" and meta.page_token(logins["Ben"], "P2") == "ptB2"
    ig = db.get_account(db.ADMIN_ID, "instagram", "IG1")
    assert ig["login_id"] == logins["Ann"] and ig["meta"]["page_id"] == "P1"
    # The publisher finds the token through the post's account and its sign-in.
    from socialauto import platforms
    post = {"user_id": db.ADMIN_ID, "platform": "facebook", "account_id": "P2"}
    assert platforms._page_token(post, "P2") == "ptB2"
    meta.remove_login(logins["Ben"])
    with pytest.raises(RuntimeError, match="disconnected"):
        platforms._account(post)


def test_old_database_and_tokens_move_to_admin():
    import sqlite3
    config.ensure_dirs()
    con = sqlite3.connect(config.DB_PATH)
    con.executescript("""
        CREATE TABLE accounts (platform TEXT, account_id TEXT, name TEXT, meta TEXT DEFAULT '{}',
                               PRIMARY KEY (platform, account_id));
        CREATE TABLE posts (id TEXT PRIMARY KEY, group_id TEXT NOT NULL, platform TEXT NOT NULL,
            account_id TEXT NOT NULL, kind TEXT NOT NULL, media TEXT NOT NULL DEFAULT '[]',
            title TEXT NOT NULL DEFAULT '', caption TEXT NOT NULL DEFAULT '', options TEXT NOT NULL DEFAULT '{}',
            publish_at TEXT NOT NULL, status TEXT NOT NULL, remote_id TEXT, remote_url TEXT, error TEXT,
            attempts INTEGER NOT NULL DEFAULT 0, next_try_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        INSERT INTO accounts VALUES ('youtube', 'UC9', 'Old Channel', '{}');
        INSERT INTO accounts VALUES ('facebook', 'P9', 'Old Page', '{}');
        INSERT INTO accounts VALUES ('instagram', 'IG9', 'oldgram', '{"page_id": "P9"}');
        INSERT INTO posts (id, group_id, platform, account_id, kind, publish_at, status, created_at, updated_at)
            VALUES ('p1', 'g1', 'youtube', 'UC9', 'video', '2099-01-01T00:00:00+00:00', 'scheduled', 'x', 'x');
    """)
    con.commit(); con.close()
    vault.set_secret("google_token", {"token": "g"})
    vault.set_secret("meta_user_token", "mu")
    vault.set_secret("fb_page_token:P9", "pt9")
    scheduler.migrate_secrets()
    accs = {a["platform"]: a for a in db.list_accounts(db.ADMIN_ID)}
    assert accs["youtube"]["login_id"] == db.LEGACY_GOOGLE and accs["instagram"]["meta"]["page_id"] == "P9"
    assert db.list_posts(user_id=db.ADMIN_ID)[0]["id"] == "p1"
    assert vault.get_secret(f"google_token:{db.LEGACY_GOOGLE}") == {"token": "g"}
    from socialauto import meta
    assert meta.page_token(db.LEGACY_META, "P9") == "pt9"
    assert vault.get_secret("google_token") is None and vault.get_secret("fb_page_token:P9") is None
    scheduler.migrate_secrets()                                         # running again changes nothing
    assert meta.page_token(db.LEGACY_META, "P9") == "pt9"


def test_claude_acts_for_the_named_user(accounts, monkeypatch):
    from socialauto import mcp_server
    bob = db.create_user("bob", "longenough1")
    monkeypatch.setenv("SOCIALAUTO_USER", "bob")
    assert mcp_server.list_accounts()["accounts"] == [] and mcp_server.list_accounts()["user"] == "bob"
    monkeypatch.setenv("SOCIALAUTO_USER", "admin")
    assert len(mcp_server.list_accounts()["accounts"]) == 3
    monkeypatch.setenv("SOCIALAUTO_USER", "nobody")
    with pytest.raises(ValueError, match="no app user"):
        mcp_server.list_accounts()


def test_removing_a_user_cleans_up(accounts):
    c, h = _client()
    bob = c.post("/api/users", json={"username": "bob", "password": "longenough1"}, headers=h).json()
    lb = db.add_login(bob["id"], "google", "Bob")
    vault.set_secret(f"google_token:{lb}", {"t": 1})
    db.upsert_account(bob["id"], lb, "youtube", "UCB", "Bob TV")
    db.add_post(user_id=bob["id"], group_id="g", platform="youtube", account_id="UCB", kind="video",
                media=[], title="t", caption="", options={}, publish_at=db.now_utc())
    assert c.post(f"/api/users/{bob['id']}/delete", headers=h).status_code == 200
    assert db.find_user("bob") is None and db.list_accounts(bob["id"]) == []
    assert vault.get_secret(f"google_token:{lb}") is None
    assert db.list_posts(user_id=bob["id"])[0]["status"] == "cancelled"
    carol = db.create_user("carol", "longenough1")
    assert carol["id"] != bob["id"] and db.list_posts(user_id=carol["id"]) == []    # ids are never reused


def test_network_paths_are_refused_before_touching_them():
    for raw in (r"\\\\server\\share\\clip.mp4", "//server/share/clip.mp4", r"\\\\?\\UNC\\server\\s\\a.mp4"):
        path, problem = media.source_problem(raw)
        assert path is None and "Network paths" in problem


def test_unexpected_errors_do_not_reach_the_browser(accounts, monkeypatch):
    c, h = _client(raise_errors=False)
    def boom(**kw):
        raise RuntimeError("secret internals at C:\\hidden\\stack.py line 9")
    monkeypatch.setattr(scheduler, "check", boom)
    r = c.post("/api/check", json={"platforms": ["youtube"], "media": []}, headers=h)
    assert r.status_code == 500 and "secret internals" not in r.text
