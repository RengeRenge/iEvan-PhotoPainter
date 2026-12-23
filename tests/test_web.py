import io
import json
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from PIL import Image
from werkzeug.security import check_password_hash, generate_password_hash

from photoframe.config import Paths
from photoframe.log import close_logging, setup_logging
from photoframe.storage import Database
from photoframe.web import OAuthHttpError, OAuthNetworkError, create_app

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
    src_root = Path(src_dir)
    image_suffixes = {".jpg", ".jpeg", ".png", ".heic", ".heif"}

    def runner(cmd, **kwargs):
        if len(cmd) > 1 and cmd[1] == "copyto":
            src, dst = str(cmd[2]), str(cmd[3])
            if src.startswith("onedrive:"):
                remote_file = src_root / src.rsplit("/", 1)[-1]
                if returncode != 0 or not remote_file.is_file():
                    return SimpleNamespace(
                        returncode=returncode if returncode else 1,
                        stdout="",
                        stderr=stderr or "object not found",
                    )
                Path(dst).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(remote_file, dst)
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            remote_file = src_root / dst.rsplit("/", 1)[-1]
            if returncode != 0:
                return SimpleNamespace(returncode=returncode, stdout="", stderr=stderr)
            remote_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, remote_file)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        dest = Path(cmd[3])
        dest.mkdir(parents=True, exist_ok=True)
        if returncode == 0:
            for existing in dest.iterdir():
                if existing.is_file():
                    existing.unlink()
            for item in src_root.iterdir():
                if item.is_file() and item.suffix.lower() in image_suffixes:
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

    def write_config(
        self,
        rclone_source: str | None = "onedrive:album",
        oauth: bool = False,
        oauth_with_secret: bool = True,
    ):
        lines = [
            "rclone_bin: rclone",
            "sync_timeout: 30",
            "display_mode: sim",
            f"rclone_config: {self.rclone_conf.as_posix()}",
        ]
        if rclone_source is not None:
            lines.append(f"rclone_source: {rclone_source}")
        if oauth:
            lines.append("oauth_client_id: test-client-id")
            if oauth_with_secret:
                lines.append("oauth_client_secret: test-client-secret")
            lines.append("oauth_tenant: common")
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

    def test_login_when_password_not_configured_uses_default(self):
        other_root = self.tmp / "other"
        paths = Paths.from_root(other_root)
        paths.ensure_dirs()
        app = create_app(paths)
        app.config.update(TESTING=True)
        client = app.test_client()
        token = extract_csrf(client.get("/login"))
        # 首次启动自动初始化默认管理员：admin / 20260913
        wrong = client.post(
            "/login", data={"username": "admin", "password": "secret123", "csrf_token": token}
        )
        self.assertEqual(wrong.status_code, 401)
        resp = client.post(
            "/login", data={"username": "admin", "password": "20260913", "csrf_token": token}
        )
        self.assertEqual(resp.status_code, 302)
        with Database(paths.db_path) as db:
            self.assertEqual(db.get_setting("admin_username"), "admin")
            self.assertTrue(check_password_hash(db.get_setting("admin_password_hash"), "20260913"))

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
        self.assertIn("方式一：设备码一键授权（推荐）", text)
        self.assertIn("方式二：粘贴 token JSON", text)
        self.assertIn("方式三：上传完整 rclone.conf", text)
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

    # ---- 设备码一键授权（Device Code Flow） ----

    DEVICE_CODE_PAYLOAD = {
        "device_code": "device-code-123",
        "user_code": "ABCD-1234",
        "verification_uri": "https://microsoft.com/devicelogin",
        "expires_in": 900,
        "interval": 5,
        "message": "To sign in, use a web browser to open the page...",
    }
    DEVICE_TOKEN_PAYLOAD = {
        "access_token": "device-access-secret",
        "token_type": "Bearer",
        "refresh_token": "device-refresh-secret",
        "expires_in": 3600,
    }
    JSON_HEADERS = {"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"}

    def start_device_flow(self, client):
        page = client.get("/auth")
        token = extract_csrf(page)
        with mock.patch(
            "photoframe.web._oauth_post_form",
            return_value=dict(self.DEVICE_CODE_PAYLOAD),
        ):
            resp = client.post(
                "/auth/device/start",
                data={"csrf_token": token},
                follow_redirects=True,
            )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("ABCD-1234", resp.get_data(as_text=True))
        return extract_csrf(resp)

    def test_device_auth_setup_guide_when_not_configured(self):
        client = self.logged_in_client()
        text = client.get("/auth").get_data(as_text=True)
        self.assertIn("尚未配置自建 Azure 应用", text)
        self.assertIn("oauth_client_id", text)
        token = extract_csrf(client.get("/auth"))
        resp = client.post(
            "/auth/device/start", data={"csrf_token": token}, follow_redirects=True
        )
        self.assertIn("尚未配置 oauth_client_id", resp.get_data(as_text=True))

    def test_device_auth_start_shows_code_and_link(self):
        self.write_config(oauth=True)
        client = self.logged_in_client()
        page = client.get("/auth")
        self.assertIn("生成授权验证码", page.get_data(as_text=True))
        token = extract_csrf(page)
        with mock.patch(
            "photoframe.web._oauth_post_form",
            return_value=dict(self.DEVICE_CODE_PAYLOAD),
        ) as mocked:
            resp = client.post(
                "/auth/device/start",
                data={"csrf_token": token},
                follow_redirects=True,
            )
        body = resp.get_data(as_text=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("设备码授权进行中", body)
        self.assertIn("ABCD-1234", body)
        self.assertIn("https://microsoft.com/devicelogin", body)
        self.assertIn("data-poll-url", body)
        args, kwargs = mocked.call_args
        url, form = args[0], args[1]
        self.assertTrue(url.endswith("/common/oauth2/v2.0/devicecode"))
        self.assertEqual(form["client_id"], "test-client-id")
        self.assertIn("Files.ReadWrite.All", form["scope"])
        self.assertNotIn("client_secret", form)
        with Database(self.paths.db_path) as db:
            actions = [a["action"] for a in db.list_audit()]
            self.assertIn("device_auth_start", actions)

    def test_device_auth_poll_pending_then_success(self):
        self.write_config(oauth=True)
        with Database(self.paths.db_path) as db:
            db.set_state("sync_auth_failed", 1)
            db.set_state("last_sync_result", "failed")
            db.set_state("last_sync_error_type", "auth")
        client = self.logged_in_client(runner=mirror_runner(self.remote, returncode=0))
        csrf = self.start_device_flow(client)

        side_effects = [
            OAuthHttpError(400, {"error": "authorization_pending"}),
            dict(self.DEVICE_TOKEN_PAYLOAD),
        ]
        with mock.patch("photoframe.web._oauth_post_form", side_effect=side_effects), mock.patch(
            "photoframe.web._oauth_get_json",
            return_value={"id": "drive-abc", "driveType": "personal"},
        ):
            pending = client.post(
                "/auth/device/poll",
                data={"csrf_token": csrf},
                headers=self.JSON_HEADERS,
            )
            self.assertEqual(pending.status_code, 200)
            pending_data = pending.get_json()
            self.assertEqual(pending_data["status"], "pending")

            success = client.post(
                "/auth/device/poll",
                data={"csrf_token": csrf},
                headers=self.JSON_HEADERS,
            )
            self.assertEqual(success.status_code, 200)
            success_data = success.get_json()
            self.assertEqual(success_data["status"], "success")
            self.assertIn("设备码授权成功", success_data["message"])
            self.assertIn("同步验证通过", success_data["message"])
            self.assertNotIn("device-refresh-secret", success.get_data(as_text=True))
            self.assertNotIn("device-access-secret", success.get_data(as_text=True))

        updated = self.rclone_conf.read_text(encoding="utf-8")
        self.assertIn("device-refresh-secret", updated)
        self.assertIn("client_id = test-client-id", updated)
        self.assertIn("client_secret = test-client-secret", updated)
        self.assertIn("drive_id = drive-abc", updated)
        self.assertIn("drive_type = personal", updated)
        self.assertIn("type = onedrive", updated)
        self.assertIn("[other]", updated)
        backup = self.tmp / "rclone.conf.bak"
        self.assertTrue(backup.is_file())
        self.assertIn("old-ref", backup.read_text(encoding="utf-8"))

        with Database(self.paths.db_path) as db:
            self.assertEqual(db.get_state("sync_auth_failed"), 0)
            self.assertEqual(db.get_state("last_sync_result"), "ok")
            self.assertEqual(len(db.all_photos()), 1)
            self.assertIn("auth_updated", [a["action"] for a in db.list_audit()])
            self.assertEqual(len(db.list_history()), 0)  # 授权只同步，不刷屏

        log_text = self.paths.log_file.read_text(encoding="utf-8")
        self.assertNotIn("device-refresh-secret", log_text)
        self.assertNotIn("device-access-secret", log_text)

        # 成功页面不再显示进行中面板
        after = client.get("/auth").get_data(as_text=True)
        self.assertNotIn("设备码授权进行中", after)
        self.assertIn("正常", after)

    def test_device_auth_poll_when_pending_cleared_and_declined(self):
        self.write_config(oauth=True)
        client = self.logged_in_client()
        token = extract_csrf(client.get("/auth"))
        no_pending = client.post(
            "/auth/device/poll", data={"csrf_token": token}, headers=self.JSON_HEADERS
        )
        self.assertEqual(no_pending.get_json()["status"], "error")

        csrf = self.start_device_flow(client)
        with mock.patch(
            "photoframe.web._oauth_post_form",
            side_effect=OAuthHttpError(
                400, {"error": "authorization_declined", "error_description": "user declined"}
            ),
        ):
            declined = client.post(
                "/auth/device/poll", data={"csrf_token": csrf}, headers=self.JSON_HEADERS
            )
        data = declined.get_json()
        self.assertEqual(data["status"], "error")
        self.assertIn("拒绝", data["message"])
        # 被拒绝后 pending 已清除
        again = client.post(
            "/auth/device/poll", data={"csrf_token": csrf}, headers=self.JSON_HEADERS
        )
        self.assertIn("没有进行中的设备码授权", again.get_json()["message"])

    def test_device_auth_start_network_error_shows_friendly_message(self):
        self.write_config(oauth=True)
        client = self.logged_in_client()
        token = extract_csrf(client.get("/auth"))
        with mock.patch(
            "photoframe.web._oauth_post_form", side_effect=OAuthNetworkError("timed out")
        ):
            resp = client.post(
                "/auth/device/start", data={"csrf_token": token}, follow_redirects=True
            )
        self.assertIn("无法连接微软登录服务", resp.get_data(as_text=True))

    def test_device_auth_public_client_without_secret(self):
        self.rclone_conf.write_text(
            OLD_CONFIG.replace("client_id = cid-1", "client_id = old-id\nclient_secret = old-secret"),
            encoding="utf-8",
        )
        self.write_config(oauth=True, oauth_with_secret=False)
        client = self.logged_in_client(runner=mirror_runner(self.remote, returncode=0))
        page = client.get("/auth")
        self.assertIn("当前模式：公共客户端", page.get_data(as_text=True))
        csrf = self.start_device_flow(client)
        with mock.patch(
            "photoframe.web._oauth_post_form",
            return_value=dict(self.DEVICE_TOKEN_PAYLOAD),
        ) as mocked_post, mock.patch(
            "photoframe.web._oauth_get_json",
            return_value={"id": "drive-pub", "driveType": "personal"},
        ):
            resp = client.post(
                "/auth/device/poll", data={"csrf_token": csrf}, headers=self.JSON_HEADERS
            )
        self.assertEqual(resp.get_json()["status"], "success")
        # 换 token 请求不带 client_secret（公共客户端）
        self.assertNotIn("client_secret", mocked_post.call_args.args[1])
        updated = self.rclone_conf.read_text(encoding="utf-8")
        self.assertIn("client_id = test-client-id", updated)
        self.assertNotIn("client_secret", updated)
        self.assertNotIn("old-secret", updated)
        self.assertIn("drive_id = drive-pub", updated)

    def test_device_auth_creates_missing_rclone_config(self):
        self.rclone_conf.unlink()
        self.write_config(oauth=True)
        client = self.logged_in_client(runner=mirror_runner(self.remote, returncode=0))
        csrf = self.start_device_flow(client)
        with mock.patch(
            "photoframe.web._oauth_post_form", return_value=dict(self.DEVICE_TOKEN_PAYLOAD)
        ), mock.patch(
            "photoframe.web._oauth_get_json",
            return_value={"id": "drive-new", "driveType": "personal"},
        ):
            resp = client.post(
                "/auth/device/poll", data={"csrf_token": csrf}, headers=self.JSON_HEADERS
            )
        self.assertEqual(resp.get_json()["status"], "success")
        created = self.rclone_conf.read_text(encoding="utf-8")
        self.assertIn("[onedrive]", created)
        self.assertIn("type = onedrive", created)
        self.assertIn("device-refresh-secret", created)
        self.assertIn("drive_id = drive-new", created)
        self.assertFalse((self.tmp / "rclone.conf.bak").exists())


if __name__ == "__main__":
    unittest.main()
