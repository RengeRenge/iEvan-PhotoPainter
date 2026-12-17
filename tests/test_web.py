import io
import json
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from PIL import Image
from werkzeug.security import generate_password_hash

from photoframe.config import Paths
from photoframe.log import close_logging, setup_logging
from photoframe.storage import Database
from photoframe.web import create_app

OLD_CONFIG = """[onedrive]
type = onedrive
client_id = cid-1
token = {"access_token":"old-acc","refresh_token":"old-ref","expiry":"2020-01-01T00:00:00Z"}
drive_id = d1

[other]
type = local
"""

NEW_TOKEN = {
    "access_token": "new-access-secret",
    "token_type": "Bearer",
    "refresh_token": "new-refresh-secret",
    "expiry": "2026-12-17T12:00:00Z",
}


def extract_csrf(response) -> str:
    text = response.get_data(as_text=True)
    match = re.search(r'name="csrf_token" value="([^"]+)"', text)
    if not match:
        raise AssertionError("页面中未找到 csrf_token")
    return match.group(1)


def mirror_runner(src_dir: Path, returncode: int = 0, stderr: str = ""):
    def runner(cmd, **kwargs):
        dest = Path(cmd[3])
        dest.mkdir(parents=True, exist_ok=True)
        if returncode == 0:
            for existing in dest.iterdir():
                if existing.is_file():
                    existing.unlink()
            for item in Path(src_dir).iterdir():
                if item.is_file():
                    shutil.copy2(item, dest / item.name)
        return SimpleNamespace(returncode=returncode, stdout="", stderr=stderr)

    return runner


class WebAuthTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.paths = Paths.from_root(self.tmp)
        self.paths.ensure_dirs()
        self.rclone_conf = self.tmp / "rclone.conf"
        self.rclone_conf.write_text(OLD_CONFIG, encoding="utf-8")
        self.remote = self.tmp / "remote"
        self.remote.mkdir()
        Image.new("RGB", (200, 120), (30, 120, 200)).save(self.remote / "p.png", format="PNG")

        with Database(self.paths.db_path) as db:
            db.set_setting("admin_username", "admin")
            db.set_setting("admin_password_hash", generate_password_hash("secret123"))
        self.write_config(rclone_source="onedrive:album")
        setup_logging(self.paths.log_file)
        self.app = None
        self.runner = None

    def tearDown(self):
        close_logging()
        self._tmp.cleanup()

    def write_config(self, rclone_source: str | None = "onedrive:album"):
        lines = [
            "rclone_bin: rclone",
            "sync_timeout: 30",
            "display_mode: sim",
            f"rclone_config: {self.rclone_conf.as_posix()}",
        ]
        if rclone_source is not None:
            lines.append(f"rclone_source: {rclone_source}")
        self.paths.app_config_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def make_client(self, runner=None):
        self.runner = runner
        self.app = create_app(self.paths, sync_runner=runner)
        self.app.config.update(TESTING=True)
        return self.app.test_client()

    def login(self, client, username="admin", password="secret123"):
        page = client.get("/login")
        token = extract_csrf(page)
        return client.post(
            "/login",
            data={"username": username, "password": password, "csrf_token": token},
        )

    def logged_in_client(self, runner=None):
        client = self.make_client(runner)
        resp = self.login(client)
        self.assertEqual(resp.status_code, 302, resp.get_data(as_text=True))
        return client

    # ---- 登录与访问控制 ----

    def test_pages_require_login(self):
        client = self.make_client()
        for path in ("/", "/auth"):
            resp = client.get(path)
            self.assertEqual(resp.status_code, 302)
            self.assertIn("/login", resp.headers["Location"])

    def test_login_success_overview_and_logout(self):
        client = self.logged_in_client()
        resp = client.get("/")
        text = resp.get_data(as_text=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("概览", text)
        self.assertIn("OneDrive 授权", text)
        self.assertIn("尚未同步", text)

        token = extract_csrf(resp)
        logout = client.post("/logout", data={"csrf_token": token})
        self.assertEqual(logout.status_code, 302)
        self.assertIn("/login", logout.headers["Location"])
        self.assertEqual(client.get("/auth").status_code, 302)

    def test_wrong_password_and_lockout(self):
        client = self.make_client()
        page = client.get("/login")
        token = extract_csrf(page)
        for i in range(4):
            resp = client.post(
                "/login",
                data={"username": "admin", "password": "wrong", "csrf_token": token},
            )
            self.assertEqual(resp.status_code, 401, f"第 {i+1} 次应返回 401")
            self.assertIn("用户名或密码错误", resp.get_data(as_text=True))
        # 第 5 次失败触发锁定 60 秒
        locked = client.post(
            "/login",
            data={"username": "admin", "password": "wrong", "csrf_token": token},
        )
        self.assertEqual(locked.status_code, 429)
        self.assertIn("锁定", locked.get_data(as_text=True))
        # 锁定期间即使密码正确也被拒绝
        still_locked = client.post(
            "/login",
            data={"username": "admin", "password": "secret123", "csrf_token": token},
        )
        self.assertEqual(still_locked.status_code, 429)
        with Database(self.paths.db_path) as db:
            actions = [a["action"] for a in db.list_audit()]
            self.assertGreaterEqual(actions.count("login_failed"), 5)

    def test_login_when_password_not_configured(self):
        other_root = self.tmp / "other"
        paths = Paths.from_root(other_root)
        paths.ensure_dirs()
        app = create_app(paths)
        app.config.update(TESTING=True)
        client = app.test_client()
        token = extract_csrf(client.get("/login"))
        resp = client.post(
            "/login", data={"username": "admin", "password": "secret123", "csrf_token": token}
        )
        self.assertEqual(resp.status_code, 503)
        self.assertIn("photoframe passwd", resp.get_data(as_text=True))

    def test_csrf_required_for_posts(self):
        client = self.logged_in_client()
        resp = client.post("/auth/token", data={"token_json": json.dumps(NEW_TOKEN)})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("CSRF", resp.get_data(as_text=True))
        self.assertIn("old-ref", self.rclone_conf.read_text(encoding="utf-8"))

    # ---- 授权页面展示 ----

    def test_auth_page_shows_failed_status_and_escapes_error(self):
        with Database(self.paths.db_path) as db:
            db.set_state("sync_auth_failed", 1)
            db.set_state("last_sync_result", "failed")
            db.set_state("last_sync_at", "2026-12-17T08:00:00")
            db.set_state("last_sync_error_type", "auth")
            db.set_state(
                "last_sync_error",
                'token expired: invalid_grant <script>alert(1)</script> token="***"',
            )
        client = self.logged_in_client()
        resp = client.get("/auth")
        text = resp.get_data(as_text=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("授权已失效，需要重新授权", text)
        self.assertIn("invalid_grant", text)
        self.assertNotIn("<script>alert(1)</script>", text)
        self.assertIn("&lt;script&gt;", text)
        self.assertIn("方式一：粘贴 token JSON", text)
        self.assertIn("方式二：上传完整 rclone.conf", text)
        self.assertIn(str(self.rclone_conf), text)

    # ---- 粘贴 token JSON 重新授权 ----

    def test_reauthorize_token_json_success_and_verify_sync(self):
        with Database(self.paths.db_path) as db:
            db.set_state("sync_auth_failed", 1)
            db.set_state("last_sync_result", "failed")
            db.set_state("last_sync_error_type", "auth")
            db.set_state("last_sync_error", "invalid_grant")
            db.set_state("last_sync_at", "2026-12-17T04:00:00")

        client = self.logged_in_client(runner=mirror_runner(self.remote, returncode=0))
        token = extract_csrf(client.get("/auth"))
        resp = client.post(
            "/auth/token",
            data={"token_json": json.dumps(NEW_TOKEN), "csrf_token": token},
            follow_redirects=True,
        )
        body = resp.get_data(as_text=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("重新授权成功，OneDrive 同步验证通过", body)
        self.assertNotIn("new-refresh-secret", body)
        self.assertNotIn("new-access-secret", body)
        self.assertIn("正常", body)

        updated = self.rclone_conf.read_text(encoding="utf-8")
        self.assertIn("new-refresh-secret", updated)
        self.assertIn("client_id = cid-1", updated)
        self.assertIn("drive_id = d1", updated)
        self.assertIn("[other]", updated)
        backup = self.tmp / "rclone.conf.bak"
        self.assertTrue(backup.is_file())
        self.assertIn("old-ref", backup.read_text(encoding="utf-8"))

        with Database(self.paths.db_path) as db:
            self.assertEqual(db.get_state("sync_auth_failed"), 0)
            self.assertEqual(db.get_state("last_sync_result"), "ok")
            self.assertEqual(db.get_state("last_sync_error"), "")
            self.assertEqual(len(db.all_photos()), 1)
            self.assertEqual(db.get_photo(db.all_photos()[0]["id"])["rel_path"], "p.png")
            actions = [a["action"] for a in db.list_audit()]
            self.assertIn("auth_updated", actions)

        log_text = self.paths.log_file.read_text(encoding="utf-8")
        self.assertNotIn("new-refresh-secret", log_text)
        self.assertNotIn("new-access-secret", log_text)

    def test_reauthorize_invalid_token_shows_error_and_keeps_config(self):
        client = self.logged_in_client()
        token = extract_csrf(client.get("/auth"))
        resp = client.post(
            "/auth/token",
            data={"token_json": "{not valid json", "csrf_token": token},
            follow_redirects=True,
        )
        body = resp.get_data(as_text=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("保存失败", body)
        self.assertEqual(self.rclone_conf.read_text(encoding="utf-8"), OLD_CONFIG)
        self.assertFalse((self.tmp / "rclone.conf.bak").exists())

    def test_reauthorize_token_sync_failure_still_saved_and_reported(self):
        client = self.logged_in_client(
            runner=mirror_runner(self.remote, returncode=1, stderr='ERROR : token expired: "invalid_grant"')
        )
        token = extract_csrf(client.get("/auth"))
        resp = client.post(
            "/auth/token",
            data={"token_json": json.dumps(NEW_TOKEN), "csrf_token": token},
            follow_redirects=True,
        )
        body = resp.get_data(as_text=True)
        self.assertIn("同步验证失败", body)
        self.assertIn("auth", body)
        self.assertIn("new-refresh-secret", self.rclone_conf.read_text(encoding="utf-8"))
        with Database(self.paths.db_path) as db:
            self.assertEqual(db.get_state("sync_auth_failed"), 1)

    def test_reauthorize_without_sync_source_warns_but_saves(self):
        self.write_config(rclone_source=None)
        client = self.logged_in_client()
        token = extract_csrf(client.get("/auth"))
        resp = client.post(
            "/auth/token",
            data={"token_json": json.dumps(NEW_TOKEN), "csrf_token": token},
            follow_redirects=True,
        )
        body = resp.get_data(as_text=True)
        self.assertIn("授权已保存", body)
        self.assertIn("未配置 rclone_source", body)
        self.assertIn("new-refresh-secret", self.rclone_conf.read_text(encoding="utf-8"))

    # ---- 上传完整 rclone.conf ----

    def test_upload_full_rclone_config(self):
        new_config = OLD_CONFIG.replace("old-ref", "uploaded-ref-secret")
        client = self.logged_in_client(runner=mirror_runner(self.remote, returncode=0))
        token = extract_csrf(client.get("/auth"))
        resp = client.post(
            "/auth/config",
            data={
                "csrf_token": token,
                "config_file": (io.BytesIO(new_config.encode("utf-8")), "rclone.conf"),
            },
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        body = resp.get_data(as_text=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("重新授权成功", body)
        self.assertNotIn("uploaded-ref-secret", body)
        self.assertIn("uploaded-ref-secret", self.rclone_conf.read_text(encoding="utf-8"))
        self.assertIn("old-ref", (self.tmp / "rclone.conf.bak").read_text(encoding="utf-8"))

    def test_upload_invalid_config_rejected(self):
        client = self.logged_in_client()
        token = extract_csrf(client.get("/auth"))
        resp = client.post(
            "/auth/config",
            data={
                "csrf_token": token,
                "config_file": (io.BytesIO(b"[onedrive]\ntype = local\ntoken = {}\n"), "bad.conf"),
            },
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        body = resp.get_data(as_text=True)
        self.assertIn("保存失败", body)
        self.assertEqual(self.rclone_conf.read_text(encoding="utf-8"), OLD_CONFIG)


if __name__ == "__main__":
    unittest.main()
