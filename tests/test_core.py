from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from socialauto import config, db, media, scheduler, vault
from socialauto.platforms import PUBLISHERS, Facebook, Instagram


# ---------- time parsing ----------

def test_naive_time_uses_settings_timezone():
    dt = scheduler.parse_time("2027-01-05 19:00")
    assert dt.isoformat() == "2027-01-05T13:30:00+00:00"      # Asia/Kolkata is UTC+5:30


def test_offset_and_z_times():
    assert scheduler.parse_time("2027-01-05T13:30:00Z").hour == 13
    assert scheduler.parse_time("2027-01-05T19:00+05:30").hour == 13


# ---------- scheduling rules ----------

def test_schedule_all_three(files, accounts):
    r = scheduler.schedule(platforms=["youtube", "facebook", "instagram"], media_sources=[files["video"]],
                           publish_at="2099-01-01 10:00", caption="hi", title="T")
    kinds = {p["platform"]: p["kind"] for p in r["posts"]}
    assert kinds == {"youtube": "video", "facebook": "reel", "instagram": "reel"}
    assert len(db.list_posts(group_id=r["group_id"])) == 3


def test_youtube_needs_title_and_video(files, accounts):
    with pytest.raises(ValueError, match="title"):
        scheduler.schedule(platforms=["youtube"], media_sources=[files["video"]], publish_at="2099-01-01")
    with pytest.raises(ValueError, match="one video"):
        scheduler.schedule(platforms=["youtube"], media_sources=[files["image"]], title="x", publish_at="2099-01-01")


def test_instagram_carousel_and_facebook_text(files, accounts):
    r = scheduler.schedule(platforms=["instagram"], media_sources=[files["image"], files["video"]],
                           publish_at="2099-01-01")
    assert r["posts"][0]["kind"] == "carousel"
    r = scheduler.schedule(platforms=["facebook"], media_sources=[], caption="text only", publish_at="2099-01-01")
    assert r["posts"][0]["kind"] == "text"


def test_rejects_past_time_missing_file_and_unconnected(files, accounts):
    with pytest.raises(ValueError, match="past"):
        scheduler.schedule(platforms=["facebook"], media_sources=[], caption="x", publish_at="2020-01-01")
    with pytest.raises(FileNotFoundError):
        scheduler.schedule(platforms=["facebook"], media_sources=["E:/nope/missing.mp4"], publish_at="now")
    db.remove_accounts("instagram")
    with pytest.raises(ValueError, match="No instagram account"):
        scheduler.schedule(platforms=["instagram"], media_sources=[files["image"]], publish_at="now")


def test_per_platform_captions(files, accounts):
    r = scheduler.schedule(platforms=["facebook", "instagram"], media_sources=[files["image"]],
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
    r = scheduler.schedule(platforms=["facebook"], media_sources=[], caption="x", publish_at="now")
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
    r = scheduler.schedule(platforms=["facebook"], media_sources=[], caption="x", publish_at="now")
    pid = r["posts"][0]["id"]
    for _ in range(config.load_settings().max_attempts):
        db.update_post(pid, next_try_at=None)   # skip the back-off wait
        _run_worker_once()
    p = db.get_post(pid)
    assert p["status"] == "failed" and "API down" in p["error"]
    assert scheduler.retry(pid) == "Queued again."


def test_cancel_queued(accounts):
    r = scheduler.schedule(platforms=["facebook"], media_sources=[], caption="x", publish_at="2099-01-01")
    pid = r["posts"][0]["id"]
    assert "Cancelled" in scheduler.cancel(pid)
    assert db.get_post(pid)["status"] == "cancelled"


def test_stuck_posts_requeued(accounts):
    r = scheduler.schedule(platforms=["facebook"], media_sources=[], caption="x", publish_at="2099-01-01")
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
    assert c.get("/api/state").status_code == 403                                   # no token
    assert c.get("/api/state", headers={"x-token": server.SESSION_TOKEN}).status_code == 200
    evil = TestClient(server.app, base_url="http://evil.example:8765")
    assert evil.get("/", ).status_code == 403                                       # DNS rebinding
    page = c.get("/").text
    assert server.SESSION_TOKEN in page and "__TOKEN__" not in page


def test_settings_validation():
    from socialauto import server
    c = TestClient(server.app, base_url="http://localhost:8765")
    h = {"x-token": server.SESSION_TOKEN}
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
    c = TestClient(server.app, base_url="http://localhost:8765")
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
    c = TestClient(server.app, base_url="http://localhost:8765")
    r = c.post("/api/settings", json={"cloudflared_path": "C:/Windows/System32/cmd.exe"},
               headers={"x-token": server.SESSION_TOKEN})
    assert r.status_code == 400


def test_cloudflared_must_be_in_tools_dir(monkeypatch):
    from socialauto import server
    tools = config.DATA_DIR / "tools"
    (tools / "cloudflared").mkdir(parents=True)
    exe = tools / "cloudflared" / "cloudflared.exe"
    exe.write_bytes(b"x")
    monkeypatch.setattr(config, "TOOLS_DIR", tools)
    c = TestClient(server.app, base_url="http://localhost:8765")
    h = {"x-token": server.SESSION_TOKEN}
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
    monkeypatch.setattr(media, "probe", lambda path: facts(path) if callable(facts) else facts)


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
        scheduler.schedule(platforms=["facebook"], media_sources=[files["video"]], publish_at="2099-01-01")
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
        scheduler.schedule(platforms=["instagram"], media_sources=[files["image"]], publish_at="2099-01-01",
                           caption="x" * 2201, skip_media_checks=False)


def test_unreadable_file_and_skip_checks(files, accounts, monkeypatch):
    def bad(path):
        raise ValueError("clip.mp4 is not a readable video.")
    monkeypatch.setattr(media, "probe", bad)
    with pytest.raises(ValueError, match="not a readable video"):
        scheduler.schedule(platforms=["instagram"], media_sources=[files["video"]], publish_at="2099-01-01")
    r = scheduler.schedule(platforms=["instagram"], media_sources=[files["video"]], publish_at="2099-01-01",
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
