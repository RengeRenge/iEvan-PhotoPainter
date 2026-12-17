"""Web 后台完整功能测试：概览、照片库、单张调整、操作、日志、设置、目录选择。"""

import io
import json
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from PIL import Image
from werkzeug.security import check_password_hash, generate_password_hash

from photoframe.config import Paths, load_app_config, update_app_config
from photoframe.library import scan_library
from photoframe.log import close_logging, setup_logging
from photoframe.storage import Database
from photoframe.web import (
    create_app,
    list_remote_folders,
    parse_rclone_source,
    read_log_lines,
    sanitize_folder_path,
)


def extract_csrf(response) -> str:
    text = response.get_data(as_text=True)
    match = re.search(r'name="csrf_token" value="([^"]+)"', text)
    if not match:
        raise AssertionError("页面中未找到 csrf_token")
    return match.group(1)


def make_image(path: Path, color=(30, 120, 200), size=(400, 300)):
    Image.new("RGB", size, color).save(path, format="PNG")


class AdminBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.paths = Paths.from_root(self.tmp)
        self.paths.ensure_dirs()
        self.rclone_conf = self.tmp / "rclone.conf"
        self.rclone_conf.write_text("[onedrive]\ntype = onedrive\n", encoding="utf-8")
        self.paths.app_config_file.write_text(
            "rclone_bin: rclone\n"
            "sync_timeout: 30\n"
            "display_mode: sim\n"
            f"rclone_config: {self.rclone_conf.as_posix()}\n"
            'rclone_source: "onedrive:album"\n',
            encoding="utf-8",
        )
        with Database(self.paths.db_path) as db:
            db.set_setting("admin_username", "admin")
            db.set_setting("admin_password_hash", generate_password_hash("secret123"))
        setup_logging(self.paths.log_file)
        self.app = None

    def tearDown(self):
        close_logging()
        self._tmp.cleanup()

    def add_photos(self, count=2):
        for i in range(count):
            make_image(self.paths.photos_dir / f"p{i}.png", color=(30 * (i + 1), 120, 200))
        with Database(self.paths.db_path) as db:
            return scan_library(db, self.paths.photos_dir, self.paths.archive_dir, self.paths.cache_dir)

    def make_client(self, runner=None):
        self.app = create_app(
            self.paths,
            sync_runner=runner,
            task_executor=lambda fn: fn(),  # 测试中同步执行后台操作，便于断言
        )
        self.app.config.update(TESTING=True)
        client = self.app.test_client()
        page = client.get("/login")
        token = extract_csrf(page)
        resp = client.post(
            "/login",
            data={"username": "admin", "password": "secret123", "csrf_token": token},
        )
        self.assertEqual(resp.status_code, 302)
        return client


class OverviewTest(AdminBase):
    def test_overview_shows_device_status_and_actions(self):
        self.add_photos(1)
        with Database(self.paths.db_path) as db:
            db.set_state("current_photo_id", db.all_photos()[0]["id"])
        client = self.make_client()
        with mock.patch("photoframe.system_info.read_battery") as rb, mock.patch(
            "photoframe.system_info.uptime_seconds", return_value=90061
        ), mock.patch(
            "photoframe.system_info.disk_status",
            return_value={"total_gb": 59.0, "used_gb": 5.0, "free_gb": 54.0, "percent": 8.5},
        ):
            rb.return_value = SimpleNamespace(voltage=4.11, current_ma=120.0, charging=True, address=0x43)
            resp = client.get("/")
        text = resp.get_data(as_text=True)
        self.assertEqual(resp.status_code, 200)
        for expected in ("立即刷新", "换下一张", "立即同步 OneDrive", "重新转码", "4.11 V", "充电中", "1 天 1 小时 1 分", "54.0 GB"):
            self.assertIn(expected, text)

    def test_overview_handles_missing_battery(self):
        client = self.make_client()
        with mock.patch("photoframe.system_info.read_battery", return_value=None):
            resp = client.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("N/A", resp.get_data(as_text=True))

    def test_new_pages_require_login(self):
        client = create_app(self.paths).test_client()
        for path in ("/photos", "/logs", "/settings", "/settings/folders", "/photos/1", "/photos/1/preview"):
            resp = client.get(path)
            self.assertEqual(resp.status_code, 302, path)
            self.assertIn("/login", resp.headers["Location"])
        resp = client.post("/actions/refresh")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login", resp.headers["Location"])


class PhotosTest(AdminBase):
    def test_photos_page_filter_toggle_and_thumb(self):
        self.add_photos(2)
        client = self.make_client()
        resp = client.get("/photos")
        text = resp.get_data(as_text=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("p0.png", text)
        self.assertIn("p1.png", text)
        self.assertIn("全部（2）", text)

        # 缩略图
        with Database(self.paths.db_path) as db:
            photo_id = db.all_photos()[0]["id"]
        thumb = client.get(f"/photos/{photo_id}/thumb")
        self.assertEqual(thumb.status_code, 200)
        self.assertEqual(thumb.mimetype, "image/jpeg")
        self.assertGreater(len(thumb.get_data()), 100)

        # 停用
        csrf = extract_csrf(client.get("/photos"))
        resp = client.post(f"/photos/{photo_id}/toggle", data={"csrf_token": csrf})
        self.assertEqual(resp.status_code, 302)
        with Database(self.paths.db_path) as db:
            self.assertEqual(db.get_photo(photo_id)["enabled"], 0)
            audits = [a["action"] for a in db.list_audit(10)]
        self.assertIn("photo_toggle", audits)
        disabled_page = client.get("/photos?filter=disabled").get_data(as_text=True)
        self.assertIn("p0.png", disabled_page)
        self.assertNotIn("p1.png", disabled_page)

    def test_photo_detail_preview_update_reset(self):
        self.add_photos(1)
        with Database(self.paths.db_path) as db:
            photo = db.all_photos()[0]
            original_archive = (self.paths.archive_dir / photo["archive_path"]).read_bytes()
        client = self.make_client()
        detail = client.get(f"/photos/{photo['id']}")
        self.assertEqual(detail.status_code, 200)
        self.assertIn("六色模拟预览", detail.get_data(as_text=True))

        preview = client.get(f"/photos/{photo['id']}/preview?rotation=90&zoom=1.5&center_x=0.4&center_y=0.6")
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview.mimetype, "image/png")
        with Image.open(io.BytesIO(preview.get_data())) as img:
            self.assertEqual(img.size, (800, 480))

        csrf = extract_csrf(detail)
        resp = client.post(
            f"/photos/{photo['id']}/update",
            data={
                "csrf_token": csrf,
                "rotation": "90",
                "zoom": "1.5",
                "center_x": "0.4",
                "center_y": "0.6",
            },
        )
        self.assertEqual(resp.status_code, 302)
        with Database(self.paths.db_path) as db:
            updated = db.get_photo(photo["id"])
        self.assertEqual(updated["rotation"], 90.0)
        self.assertEqual(updated["zoom"], 1.5)
        self.assertEqual(updated["is_custom_crop"], 1)

        # 非法参数被拒绝且不修改
        resp = client.post(
            f"/photos/{photo['id']}/update",
            data={"csrf_token": csrf, "rotation": "400", "zoom": "1", "center_x": "0.5", "center_y": "0.5"},
        )
        self.assertEqual(resp.status_code, 302)
        with Database(self.paths.db_path) as db:
            self.assertEqual(db.get_photo(photo["id"])["rotation"], 90.0)

        # 恢复默认
        resp = client.post(f"/photos/{photo['id']}/reset", data={"csrf_token": csrf})
        self.assertEqual(resp.status_code, 302)
        with Database(self.paths.db_path) as db:
            reset = db.get_photo(photo["id"])
        self.assertEqual((reset["rotation"], reset["zoom"], reset["center_x"], reset["center_y"]), (0.0, 1.0, 0.5, 0.5))
        # 归档原图始终不变
        self.assertEqual((self.paths.archive_dir / photo["archive_path"]).read_bytes(), original_archive)


class ActionsTest(AdminBase):
    def test_actions_refresh_next_redisplay_and_reconvert(self):
        self.add_photos(2)
        # 模拟 rclone sync 成功（不改变本地照片）
        noop_runner = lambda cmd, **kwargs: SimpleNamespace(returncode=0, stdout="", stderr="")
        client = self.make_client(runner=noop_runner)
        csrf = extract_csrf(client.get("/"))

        resp = client.post("/actions/refresh", data={"csrf_token": csrf})
        self.assertEqual(resp.status_code, 302)
        with Database(self.paths.db_path) as db:
            self.assertEqual(db.get_state("last_sync_result"), "ok")
            self.assertEqual(len(db.all_photos()), 2)
            history = db.list_history(5)
        self.assertTrue(any(h["trigger"] == "manual_refresh" and h["result"] == "ok" for h in history))

        resp = client.post("/actions/next", data={"csrf_token": csrf})
        self.assertEqual(resp.status_code, 302)
        with Database(self.paths.db_path) as db:
            history = db.list_history(5)
        self.assertTrue(any(h["trigger"] == "next" and h["result"] == "ok" for h in history))

        resp = client.post("/actions/redisplay", data={"csrf_token": csrf})
        self.assertEqual(resp.status_code, 302)
        with Database(self.paths.db_path) as db:
            history = db.list_history(5)
            audits = [a["action"] for a in db.list_audit(20)]
        self.assertTrue(any(h["trigger"] == "redisplay" and h["result"] == "ok" for h in history))
        self.assertIn("action_refresh", audits)
        self.assertIn("action_next", audits)

        resp = client.post("/actions/reconvert", data={"csrf_token": csrf})
        self.assertEqual(resp.status_code, 302)
        # 缓存重建成功（存在当前照片的缓存 bmp）
        cache_files = list(self.paths.cache_dir.glob("*.bmp"))
        self.assertTrue(cache_files)

    def test_action_sync_without_source_warns(self):
        self.paths.app_config_file.write_text("rclone_bin: rclone\ndisplay_mode: sim\n", encoding="utf-8")
        client = self.make_client()
        csrf = extract_csrf(client.get("/"))
        resp = client.post("/actions/sync", data={"csrf_token": csrf}, follow_redirects=True)
        self.assertIn("尚未配置相册目录", resp.get_data(as_text=True))


class LogsTest(AdminBase):
    def test_logs_page_filters_and_download(self):
        logger_lines = [
            "2026-12-18 01:00:00 | INFO | photoframe.service | 同步成功",
            "2026-12-18 01:00:01 | WARNING | photoframe.service | 注意",
            "2026-12-18 01:00:02 | ERROR | photoframe.service | 出错了",
        ]
        client = self.make_client()
        self.paths.log_file.write_text("\n".join(logger_lines) + "\n", encoding="utf-8")
        page = client.get("/logs?lines=2").get_data(as_text=True)
        self.assertIn("出错了", page)
        self.assertNotIn("同步成功", page)  # 只取最近 2 行，最新在前
        self.assertLess(page.index("出错了"), page.index("注意"))
        err_page = client.get("/logs?level=ERROR").get_data(as_text=True)
        self.assertIn("出错了", err_page)
        self.assertNotIn("注意", err_page)
        dl = client.get("/logs/download")
        self.assertEqual(dl.status_code, 200)
        self.assertIn(b"photoframe.service", dl.get_data())
        self.assertEqual(
            read_log_lines(self.paths.log_file, lines=10, level="WARNING")[0],
            "2026-12-18 01:00:01 | WARNING | photoframe.service | 注意",
        )


class SettingsTest(AdminBase):
    def test_general_settings_save_and_validation(self):
        client = self.make_client()
        csrf = extract_csrf(client.get("/settings"))
        resp = client.post(
            "/settings/general",
            data={
                "csrf_token": csrf,
                "refresh_interval_hours": "6",
                "quiet_start": "22:30",
                "quiet_end": "06:30",
                "selection_mode": "random",
                "auto_sync": "1",
            },
        )
        self.assertEqual(resp.status_code, 302)
        with Database(self.paths.db_path) as db:
            self.assertEqual(db.get_setting("refresh_interval_hours"), "6")
            self.assertEqual(db.get_setting("quiet_start"), "22:30")
            self.assertEqual(db.get_setting("selection_mode"), "random")
            self.assertEqual(db.get_setting("auto_sync"), "1")

        resp = client.post(
            "/settings/general",
            data={
                "csrf_token": csrf,
                "refresh_interval_hours": "99",
                "quiet_start": "22:30",
                "quiet_end": "06:30",
                "selection_mode": "shuffle",
            },
        )
        with Database(self.paths.db_path) as db:
            self.assertEqual(db.get_setting("refresh_interval_hours"), "6")

    def test_password_change(self):
        client = self.make_client()
        csrf = extract_csrf(client.get("/settings"))
        resp = client.post(
            "/settings/password",
            data={
                "csrf_token": csrf,
                "username": "admin",
                "current_password": "wrong",
                "new_password": "newpass123",
                "confirm_password": "newpass123",
            },
        )
        self.assertEqual(resp.status_code, 302)
        with Database(self.paths.db_path) as db:
            self.assertTrue(check_password_hash(db.get_setting("admin_password_hash"), "secret123"))

        resp = client.post(
            "/settings/password",
            data={
                "csrf_token": csrf,
                "username": "boss",
                "current_password": "secret123",
                "new_password": "newpass123",
                "confirm_password": "newpass123",
            },
        )
        self.assertEqual(resp.status_code, 302)
        with Database(self.paths.db_path) as db:
            self.assertEqual(db.get_setting("admin_username"), "boss")
            self.assertTrue(check_password_hash(db.get_setting("admin_password_hash"), "newpass123"))

    def test_reset_all_crops_keeps_enabled(self):
        self.add_photos(2)
        with Database(self.paths.db_path) as db:
            photos = db.all_photos()
            db.update_photo(photos[0]["id"], rotation=90.0, zoom=2.0, is_custom_crop=1)
            db.update_photo(photos[1]["id"], enabled=0, zoom=1.5, is_custom_crop=1)
        client = self.make_client()
        csrf = extract_csrf(client.get("/settings"))
        resp = client.post("/settings/reset-crops", data={"csrf_token": csrf})
        self.assertEqual(resp.status_code, 302)
        with Database(self.paths.db_path) as db:
            photos = db.all_photos()
        self.assertEqual(photos[0]["rotation"], 0.0)
        self.assertEqual(photos[0]["zoom"], 1.0)
        self.assertEqual(photos[1]["enabled"], 0)  # 启用状态保留
        self.assertEqual(photos[1]["zoom"], 1.0)

    def test_default_image_upload(self):
        client = self.make_client()
        csrf = extract_csrf(client.get("/settings"))
        buf = io.BytesIO()
        Image.new("RGB", (600, 400), (200, 30, 30)).save(buf, format="PNG")
        buf.seek(0)
        resp = client.post(
            "/settings/default-image",
            data={"csrf_token": csrf, "default_image": (buf, "custom.png")},
            content_type="multipart/form-data",
        )
        self.assertEqual(resp.status_code, 302)
        target = self.paths.data_dir / "default.bmp"
        self.assertTrue(target.is_file())
        with Image.open(target) as img:
            self.assertEqual(img.size, (800, 480))
        # 非法格式被拒绝
        buf = io.BytesIO(b"not an image")
        resp = client.post(
            "/settings/default-image",
            data={"csrf_token": csrf, "default_image": (buf, "evil.exe")},
            content_type="multipart/form-data",
        )
        self.assertEqual(resp.status_code, 302)

    def test_rclone_source_save_and_validation(self):
        client = self.make_client()
        csrf = extract_csrf(client.get("/settings/folders"))
        resp = client.post(
            "/settings/rclone-source",
            data={"csrf_token": csrf, "source": "onedrive:i颖"},
        )
        self.assertEqual(resp.status_code, 302)
        config = load_app_config(self.paths.app_config_file)
        self.assertEqual(config.rclone_source, "onedrive:i颖")
        # 保留其他配置键
        self.assertEqual(config.display_mode, "sim")
        self.assertEqual(config.rclone_bin, "rclone")

        resp = client.post(
            "/settings/rclone-source",
            data={"csrf_token": csrf, "source": "onedrive:../etc"},
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(load_app_config(self.paths.app_config_file).rclone_source, "onedrive:i颖")

    def test_folder_picker_lists_dirs_and_navigates(self):
        def runner(cmd, **kwargs):
            target = cmd[cmd.index("--max-depth") + 2]
            if target == "onedrive:":
                data = [{"Name": "i颖", "IsDir": True}, {"Name": "Pictures", "IsDir": True}]
            elif target == "onedrive:i颖":
                data = [{"Name": "旅行", "IsDir": True}]
            else:
                data = []
            return SimpleNamespace(returncode=0, stdout=json.dumps(data, ensure_ascii=False), stderr="")

        client = self.make_client(runner=runner)
        page = client.get("/settings/folders").get_data(as_text=True)
        self.assertIn("i颖", page)
        self.assertIn("Pictures", page)
        sub = client.get("/settings/folders?path=i颖").get_data(as_text=True)
        self.assertIn("旅行", sub)
        self.assertIn("onedrive:i颖/旅行", sub)

    def test_folder_picker_reports_rclone_error(self):
        def runner(cmd, **kwargs):
            return SimpleNamespace(returncode=1, stdout="", stderr="ERROR : directory not found")

        client = self.make_client(runner=runner)
        page = client.get("/settings/folders").get_data(as_text=True)
        self.assertIn("rclone 列出目录失败", page)


class HelpersTest(unittest.TestCase):
    def test_parse_rclone_source_and_sanitize(self):
        self.assertEqual(parse_rclone_source("onedrive:i颖"), ("onedrive", "i颖"))
        self.assertEqual(parse_rclone_source("onedrive:"), ("onedrive", ""))
        self.assertEqual(sanitize_folder_path("/a/b/"), "a/b")
        for bad in ("onedrive:../etc", "onedrive:a/../b", "onedrive:a\\b", "no_colon", ":x"):
            with self.assertRaises(ValueError):
                parse_rclone_source(bad)

    def test_update_app_config_preserves_comments_and_other_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yaml"
            path.write_text('# 注释\nrclone_bin: rclone\ndisplay_mode: epd\n', encoding="utf-8")
            update_app_config(path, {"rclone_source": "onedrive:i颖"})
            text = path.read_text(encoding="utf-8")
            self.assertIn("# 注释", text)
            self.assertIn('rclone_source: "onedrive:i颖"', text)
            cfg = load_app_config(path)
            self.assertEqual(cfg.rclone_source, "onedrive:i颖")
            self.assertEqual(cfg.display_mode, "epd")
            with self.assertRaises(ValueError):
                update_app_config(path, {"rclone_source": 'bad"value'})

    def test_list_remote_folders_missing_binary(self):
        from photoframe.config import AppConfig

        def runner(cmd, **kwargs):
            raise FileNotFoundError("rclone")

        folders, error = list_remote_folders(AppConfig(rclone_bin="nope"), "onedrive", runner=runner)
        self.assertEqual(folders, [])
        self.assertIn("找不到 rclone", error)


if __name__ == "__main__":
    unittest.main()
