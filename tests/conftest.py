import os
import shutil
import sys
from pathlib import Path

import keyring
import pytest
from keyring.backend import KeyringBackend

ROOT = Path(__file__).resolve().parent.parent
TEST_DATA = ROOT / ".pytest_data"
os.environ["SOCIALAUTO_DATA"] = str(TEST_DATA)
# The sample files are fake; tests that need real file facts stub media.probe or enable ffprobe.
os.environ["SOCIALAUTO_FFPROBE"] = "off"
sys.path.insert(0, str(ROOT))


class MemKeyring(KeyringBackend):
    priority = 1

    def __init__(self):
        super().__init__()
        self.store = {}

    def set_password(self, service, username, password):
        self.store[(service, username)] = password

    def get_password(self, service, username):
        return self.store.get((service, username))

    def delete_password(self, service, username):
        if (service, username) not in self.store:
            raise keyring.errors.PasswordDeleteError(username)
        del self.store[(service, username)]


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    shutil.rmtree(TEST_DATA, ignore_errors=True)
    TEST_DATA.mkdir(parents=True)
    keyring.set_keyring(MemKeyring())
    yield
    shutil.rmtree(TEST_DATA, ignore_errors=True)


@pytest.fixture
def files():
    d = TEST_DATA / "src"
    d.mkdir(parents=True, exist_ok=True)
    video = d / "clip.mp4"
    video.write_bytes(b"\x00" * 1000)
    image = d / "pic.png"
    from PIL import Image
    Image.new("RGB", (1080, 1080), (200, 10, 10)).save(image)
    return {"video": str(video), "image": str(image)}


@pytest.fixture
def accounts():
    from socialauto import db
    g = db.add_login(db.ADMIN_ID, "google", "My Channel")
    m = db.add_login(db.ADMIN_ID, "meta", "Me", ext_id="fb1")
    db.upsert_account(db.ADMIN_ID, g, "youtube", "UC1", "My Channel")
    db.upsert_account(db.ADMIN_ID, m, "facebook", "P1", "My Page")
    db.upsert_account(db.ADMIN_ID, m, "instagram", "IG1", "myhandle", {"page_id": "P1"})
    return {"google": g, "meta": m}
