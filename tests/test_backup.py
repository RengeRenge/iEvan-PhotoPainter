"""OneDrive 运行配置与照片设置备份/恢复测试。"""

import io
import json
import re
import shutil
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from PIL import Image
from werkzeug.security import check_password_hash, generate_password_hash

from photoframe.backup import (
    BACKUP_FILENAME,
    apply_backup_payload,
    build_backup_payload,
    build_copyto_command,
    fetch_backup,
    remote_backup_path,
    upload_backup,
)
from photoframe.config import Paths, load_app_config
from photoframe.library import scan_library
from photoframe.log import close_logging, setup_logging
from photoframe.render import write_bmp
from photoframe.service import run_sync
from photoframe.storage import Database
from photoframe.web import create_app


VALID_RCLONE_CONF = (
    "[onedrive]\n"
    "type = onedrive\n"
    "client_id = cid-123\n"
    'token = {"access_token":"old-access","refresh_token":"old-refresh","expiry":"2030-01-01T00:00:00Z"}\n'
)


def save_img(path: Path, color, size=(200, 120)):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path, format="PNG")


def make_default_bmp(path: Path):
    write_bmp(Image.new("RGB", (800, 480), (0, 0, 0)), path)


def fake_rclone_runner(remote_dir: Path, *, fail_upload: bool = False):
    """模拟 rclone sync + copyto：remote_dir 作为 onedrive:相册目录。"""

    def runner(cmd, **kwargs):
        if len(cmd) > 1 and cmd[1] == "copyto":
            src, dst = str(cmd[2]), str(cmd[3])
            if src.startswith("onedrive:"):
                remote_file = remote_dir / src.rsplit("/", 1)[-1]
                if not remote_file.is_file():
                    return SimpleNamespace(returncode=3, stdout="", stderr="object not found")
                Path(dst).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(remote_file, dst)
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if fail_upload:
                return SimpleNamespace(returncode=1, stdout="", stderr="ERROR : permission denied")
            remote_file = remote_dir / dst.rsplit("/", 1)[-1]
            remote_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, remote_file)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        # sync：只镜像图片
        dest = Path(cmd[3])
        dest.mkdir(parents=True, exist_ok=True)
        for existing in dest.iterdir():
            if existing.is_file():
                existing.unlink()
        for item in remote_dir.iterdir():
            if item.is_file() and item.suffix.lower() in {".jpg", ".jpeg", ".png", ".heic", ".heif"}:
                shutil.copy2(item, dest / item.name)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    return runner


class BackupPayloadTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.src_paths = Paths.from_root(self.tmp / "src")
        self.src_paths.ensure_dirs()
        self.now = datetime(2026, 12, 19, 10, 0, 0)

    def tearDown(self):
        self._tmp.cleanup()

    def _prepare_source(self):
        save_img(self.src_paths.photos_dir / "p0.png", (220, 40, 40))
        save_img(self.src_paths.photos_dir / "p1.png", (40, 80, 220))
        make_default_bmp(self.src_paths.data_dir / "default.bmp")
        self.rclone_conf = self.src_paths.config_dir / "rclone.conf"
        self.rclone_conf.write_text(VALID_RCLONE_CONF, encoding="utf-8")
        self.src_paths.app_config_file.write_text(
            "rclone_bin: /opt/photoframe/bin/rclone\n"
            "rclone_source: \"onedrive:i颖\"\n"
            f"rclone_config: {self.rclone_conf.as_posix()}\n"
            "display_mode: epd\n"
            "sync_timeout: 3600\n"
            "oauth_client_id: cid-123\n"
            "oauth_client_secret: csec-456\n"
            "oauth_tenant: consumers\n"
            "ina219_address: 0x43\n"
            "ina219_bus: 1\n",
            encoding="utf-8",
        )
        with Database(self.src_paths.db_path) as db:
            report = scan_library(
                db,
                self.src_paths.photos_dir,
                self.src_paths.archive_dir,
                self.src_paths.cache_dir,
                now=self.now,
            )
            p0, p1 = report.added_ids
            db.set_setting("refresh_interval_hours", "6")
            db.set_setting("quiet_start", "22:30")
            db.set_setting("quiet_end", "06:30")
            db.set_setting("selection_mode", "random")
            db.set_setting("placement_mode", "horizontal")
            db.set_setting("auto_refresh_paused", "1")
            db.set_setting("auto_sync", "0")
            db.set_setting("admin_username", "boss")
            db.set_setting("admin_password_hash", generate_password_hash("secret123"))
            db.set_photo_config(p0, "horizontal", rotation=45, zoom=1.5, center_x=0.4, center_y=0.6)
            db.set_photo_config(p0, "vertical", rotation=90, zoom=1.0, center_x=0.5, center_y=0.5)
            db.set_photo_config(p1, "vertical", rotation=270)
            db.update_photo(p1, enabled=0)
            db.update_photo(
                p0, manual_taken_at="2026-01-02T03:04", date_format="YYYY年MM月DD日"
            )
            db.add_wifi_network(
                ssid="Home", password="secret12345", priority=20, hidden=1,
                added_at=self.now.isoformat(timespec="seconds"),
            )
            payload = build_backup_payload(db, self.src_paths, now=self.now)
            return payload, report

    def test_payload_and_restore_roundtrip(self):
        payload, src_report = self._prepare_source()
        self.assertEqual(payload["format"], "ievan-photoframe-backup")
        self.assertEqual(payload["settings"]["refresh_interval_hours"], "6")
        self.assertEqual(payload["settings"]["placement_mode"], "horizontal")
        self.assertEqual(payload["settings"]["auto_refresh_paused"], "1")
        self.assertEqual(payload["admin"]["username"], "boss")
        self.assertEqual(len(payload["photos"]), 2)
        p0_payload = next(p for p in payload["photos"] if p["rel_path"] == "p0.png")
        self.assertEqual(p0_payload["manual_taken_at"], "2026-01-02 03:04")
        self.assertEqual(p0_payload["date_format"], "YYYY年MM月DD日")
        self.assertEqual(payload["wifi"]["networks"][0]["ssid"], "Home")
        self.assertEqual(payload["app_config"]["sync_timeout"], "3600")
        self.assertNotIn("rclone_source", payload["app_config"])
        self.assertNotIn("display_mode", payload["app_config"])
        self.assertIn("data", payload["default_image"])
        self.assertEqual(payload["version"], 2)
        self.assertEqual(payload["rclone"]["source"], "onedrive:i颖")
        self.assertEqual(payload["rclone"]["remote"], "onedrive")
        self.assertIn("old-refresh", payload["rclone"]["config"])

        # 全新目录（重刷后）：照片扫描顺序相反，id 与源设备不同
        dst_paths = Paths.from_root(self.tmp / "dst")
        dst_paths.ensure_dirs()
        save_img(dst_paths.photos_dir / "p1.png", (40, 80, 220))
        save_img(dst_paths.photos_dir / "p0.png", (220, 40, 40))
        dst_rclone_conf = dst_paths.config_dir / "rclone.conf"
        dst_paths.app_config_file.write_text(
            "rclone_bin: /opt/photoframe/bin/rclone\n"
            "rclone_source: \"onedrive:new-folder\"\n"
            f"rclone_config: {dst_rclone_conf.as_posix()}\n"
            "display_mode: epd\n",
            encoding="utf-8",
        )
        with Database(dst_paths.db_path) as db:
            db.set_setting("admin_username", "admin")
            db.set_setting("admin_password_hash", generate_password_hash("default"))
            scan_library(db, dst_paths.photos_dir, dst_paths.archive_dir, dst_paths.cache_dir, now=self.now)
            report = apply_backup_payload(db, dst_paths, payload, now=self.now)
            self.assertTrue(report.admin)
            self.assertEqual(report.photos, 2)
            self.assertEqual(report.configs, 3)
            self.assertTrue(report.default_image)
            self.assertTrue(report.wifi)
            self.assertEqual(db.get_setting("refresh_interval_hours"), "6")
            self.assertEqual(db.get_setting("quiet_start"), "22:30")
            self.assertEqual(db.get_setting("selection_mode"), "random")
            self.assertEqual(db.get_setting("placement_mode"), "horizontal")
            self.assertEqual(db.get_setting("auto_refresh_paused"), "1")
            self.assertEqual(db.get_setting("auto_sync"), "0")
            self.assertEqual(db.get_setting("admin_username"), "boss")
            self.assertTrue(check_password_hash(db.get_setting("admin_password_hash"), "secret123"))
            p0 = db.get_photo_by_rel_path("p0.png")
            p1 = db.get_photo_by_rel_path("p1.png")
            cfg0 = db.get_photo_configs(int(p0["id"]))
            self.assertEqual(cfg0["horizontal"]["rotation"], 45.0)
            self.assertEqual(cfg0["horizontal"]["zoom"], 1.5)
            self.assertEqual(cfg0["vertical"]["rotation"], 90.0)
            self.assertEqual(db.get_photo_configs(int(p1["id"]))["vertical"]["rotation"], 270.0)
            self.assertEqual(db.get_photo(p1["id"])["enabled"], 0)
            self.assertEqual(p0["manual_taken_at"], "2026-01-02 03:04")
            self.assertEqual(p0["date_format"], "YYYY年MM月DD日")
            nets = db.list_wifi_networks()
            self.assertEqual(len(nets), 1)
            self.assertEqual(nets[0]["password"], "secret12345")
            self.assertEqual(nets[0]["priority"], 20)
            self.assertEqual(nets[0]["hidden"], 1)
        wifi_json = json.loads((dst_paths.data_dir / "wifi.json").read_text(encoding="utf-8"))
        self.assertEqual(wifi_json["networks"][0]["ssid"], "Home")
        app_cfg = load_app_config(dst_paths.app_config_file)
        self.assertEqual(app_cfg.sync_timeout, 3600)
        self.assertEqual(app_cfg.oauth_client_id, "cid-123")
        self.assertEqual(app_cfg.oauth_client_secret, "csec-456")
        self.assertEqual(app_cfg.oauth_tenant, "consumers")
        # 从 OneDrive 自动恢复不使用旧 token：不覆盖重刷后新选择的相册目录、不写 rclone.conf
        self.assertEqual(app_cfg.rclone_source, "onedrive:new-folder")
        self.assertEqual(app_cfg.display_mode, "epd")
        self.assertFalse(report.rclone_config)
        self.assertFalse(dst_rclone_conf.exists())
        self.assertTrue((dst_paths.data_dir / "default.bmp").is_file())

    def test_import_restore_writes_rclone_config_and_source(self):
        payload, _ = self._prepare_source()
        dst_paths = Paths.from_root(self.tmp / "dst-import")
        dst_paths.ensure_dirs()
        dst_rclone_conf = dst_paths.config_dir / "rclone.conf"
        dst_rclone_conf.write_text("[onedrive]\ntype = onedrive\n", encoding="utf-8")
        dst_paths.app_config_file.write_text(
            "rclone_bin: /opt/photoframe/bin/rclone\n"
            "rclone_source: \"onedrive:old\"\n"
            f"rclone_config: {dst_rclone_conf.as_posix()}\n"
            "display_mode: epd\n",
            encoding="utf-8",
        )
        with Database(dst_paths.db_path) as db:
            report = apply_backup_payload(db, dst_paths, payload, now=self.now, restore_rclone=True)
            self.assertTrue(report.rclone_config)
            self.assertTrue(report.rclone_source)
        app_cfg = load_app_config(dst_paths.app_config_file)
        self.assertEqual(app_cfg.rclone_source, "onedrive:i颖")
        self.assertEqual(dst_rclone_conf.read_text(encoding="utf-8"), VALID_RCLONE_CONF)
        self.assertTrue((dst_paths.config_dir / "rclone.conf.bak").is_file())
        # 自动恢复模式（restore_rclone=False）不覆盖当前 rclone 配置
        with Database(dst_paths.db_path) as db:
            report2 = apply_backup_payload(db, dst_paths, payload, now=self.now, restore_rclone=False)
            self.assertFalse(report2.rclone_config)
        self.assertEqual(dst_rclone_conf.read_text(encoding="utf-8"), VALID_RCLONE_CONF)

    def test_restore_skips_photo_when_content_changed(self):
        payload, _ = self._prepare_source()
        dst_paths = Paths.from_root(self.tmp / "dst2")
        dst_paths.ensure_dirs()
        save_img(dst_paths.photos_dir / "p0.png", (1, 2, 3))  # 内容已变
        with Database(dst_paths.db_path) as db:
            scan_library(db, dst_paths.photos_dir, dst_paths.archive_dir, dst_paths.cache_dir, now=self.now)
            report = apply_backup_payload(db, dst_paths, payload, now=self.now)
            photo = db.get_photo_by_rel_path("p0.png")
            self.assertEqual(db.get_photo_configs(int(photo["id"])), {})
            self.assertGreaterEqual(report.skipped, 1)

    def test_copyto_helpers(self):
        self.assertEqual(remote_backup_path("onedrive:i颖"), f"onedrive:i颖/{BACKUP_FILENAME}")
        self.assertEqual(remote_backup_path("onedrive:"), f"onedrive:{BACKUP_FILENAME}")
        cmd = build_copyto_command("onedrive:a/x.json", "/tmp/x.json", rclone_bin="rclone", config_path="/c.conf")
        self.assertEqual(cmd[:4], ["rclone", "copyto", "onedrive:a/x.json", "/tmp/x.json"])
        self.assertIn("--config", cmd)

    def test_upload_fetch_backup_with_fake_remote(self):
        payload, _ = self._prepare_source()
        remote = self.tmp / "remote"
        remote.mkdir()
        runner = fake_rclone_runner(remote)
        paths = Paths.from_root(self.tmp / "local")
        paths.ensure_dirs()
        # 远端还没有备份
        data, error = fetch_backup("onedrive:album", paths, runner=runner)
        self.assertIsNone(data)
        self.assertIsNone(error)
        ok, message = upload_backup("onedrive:album", payload, paths, runner=runner)
        self.assertTrue(ok, message)
        self.assertTrue((remote / BACKUP_FILENAME).is_file())
        fetched, error = fetch_backup("onedrive:album", paths, runner=runner)
        self.assertIsNone(error)
        self.assertEqual(fetched["settings"]["placement_mode"], "horizontal")
        # 上传失败
        ok, message = upload_backup(
            "onedrive:album", payload, paths, runner=fake_rclone_runner(remote, fail_upload=True)
        )
        self.assertFalse(ok)
        self.assertIn("permission denied", message)
        # 损坏的备份文件
        (remote / BACKUP_FILENAME).write_text("{not json", encoding="utf-8")
        fetched, error = fetch_backup("onedrive:album", paths, runner=runner)
        self.assertIsNone(fetched)
        self.assertIsNotNone(error)


class BackupSyncIntegrationTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.now = datetime(2026, 12, 19, 11, 0, 0)

    def tearDown(self):
        self._tmp.cleanup()

    def _make_backup(self, remote: Path):
        old_paths = Paths.from_root(self.tmp / "old")
        old_paths.ensure_dirs()
        save_img(remote / "p0.png", (220, 40, 40))
        with Database(old_paths.db_path) as db:
            scan_library(db, remote, old_paths.archive_dir, old_paths.cache_dir, now=self.now)
            p0 = db.all_photos()[0]["id"]
            db.set_setting("refresh_interval_hours", "8")
            db.set_setting("placement_mode", "vertical")
            db.set_photo_config(p0, "vertical", rotation=270, zoom=1.25)
            db.update_photo(p0, enabled=0)
            payload = build_backup_payload(db, old_paths, now=self.now)
        (remote / BACKUP_FILENAME).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def test_sync_restores_backup_on_fresh_device_then_local_is_authoritative(self):
        remote = self.tmp / "remote"
        remote.mkdir()
        self._make_backup(remote)
        runner = fake_rclone_runner(remote)
        paths = Paths.from_root(self.tmp / "fresh")
        paths.ensure_dirs()

        result, report, busy = run_sync(
            paths, rclone_source="onedrive:album", now=self.now, sync_runner=runner
        )
        self.assertIsNone(busy)
        self.assertTrue(result.ok)
        self.assertEqual(len(report.added_ids), 1)
        with Database(paths.db_path) as db:
            self.assertEqual(db.get_setting("refresh_interval_hours"), "8")
            self.assertEqual(db.get_setting("placement_mode"), "vertical")
            self.assertTrue(db.get_state("backup_initialized", False))
            self.assertIsNotNone(db.get_state("backup_last_restore_at"))
            photo = db.get_photo_by_rel_path("p0.png")
            self.assertEqual(photo["enabled"], 0)
            cfg = db.get_photo_config(photo["id"], "vertical")
            self.assertEqual(cfg["rotation"], 270.0)
            self.assertEqual(cfg["zoom"], 1.25)
        # 恢复后本地修改再次同步：本地为准并上传更新后的备份
        with Database(paths.db_path) as db:
            db.set_setting("refresh_interval_hours", "12")
        run_sync(paths, rclone_source="onedrive:album", now=self.now, sync_runner=runner)
        remote_payload = json.loads((remote / BACKUP_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual(remote_payload["settings"]["refresh_interval_hours"], "12")
        # 再次同步不会用旧备份覆盖本地
        with Database(paths.db_path) as db:
            self.assertEqual(db.get_setting("refresh_interval_hours"), "12")

    def test_first_sync_without_remote_backup_uploads_current_config(self):
        remote = self.tmp / "remote2"
        remote.mkdir()
        save_img(remote / "a.png", (20, 120, 220))
        runner = fake_rclone_runner(remote)
        paths = Paths.from_root(self.tmp / "fresh2")
        paths.ensure_dirs()
        run_sync(paths, rclone_source="onedrive:album", now=self.now, sync_runner=runner)
        self.assertTrue((remote / BACKUP_FILENAME).is_file())
        payload = json.loads((remote / BACKUP_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual(payload["format"], "ievan-photoframe-backup")
        self.assertEqual(len(payload["photos"]), 1)
        with Database(paths.db_path) as db:
            self.assertTrue(db.get_state("backup_initialized", False))
            self.assertIsNotNone(db.get_state("backup_last_upload_at"))


class BackupWebTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.paths = Paths.from_root(self.tmp)
        self.paths.ensure_dirs()
        self.remote = self.tmp / "remote"
        self.remote.mkdir()
        self.rclone_conf = self.paths.config_dir / "rclone.conf"
        self.rclone_conf.write_text(
            "[onedrive]\n"
            "type = onedrive\n"
            'token = {"access_token":"cur-access","refresh_token":"cur-refresh","expiry":"2030-01-01T00:00:00Z"}\n',
            encoding="utf-8",
        )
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

    def _login(self, runner):
        self.app = create_app(
            self.paths,
            sync_runner=runner,
            task_executor=lambda fn: fn(),
        )
        self.app.config.update(TESTING=True)
        client = self.app.test_client()
        import re

        token = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/login").get_data(as_text=True)).group(1)
        resp = client.post(
            "/login", data={"username": "admin", "password": "secret123", "csrf_token": token}
        )
        self.assertEqual(resp.status_code, 302)
        return client

    def test_settings_page_shows_backup_status_and_manual_backup(self):
        runner = fake_rclone_runner(self.remote)
        client = self._login(runner)
        page = client.get("/settings").get_data(as_text=True)
        self.assertIn("OneDrive 自动备份", page)
        self.assertIn("onedrive:album/ievan-backup.json", page)
        self.assertIn("立即备份到 OneDrive", page)
        import re

        csrf = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
        resp = client.post("/settings/backup-now", data={"csrf_token": csrf}, follow_redirects=True)
        text = resp.get_data(as_text=True)
        self.assertIn("已把运行配置与照片设置备份到 OneDrive", text)
        self.assertTrue((self.remote / BACKUP_FILENAME).is_file())
        with Database(self.paths.db_path) as db:
            self.assertIsNotNone(db.get_state("backup_last_upload_at"))

    def test_setting_change_auto_uploads_backup(self):
        runner = fake_rclone_runner(self.remote)
        client = self._login(runner)
        import re

        page = client.get("/settings").get_data(as_text=True)
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
        resp = client.post(
            "/settings/general",
            data={
                "csrf_token": csrf,
                "refresh_interval_hours": "7",
                "quiet_start": "23:00",
                "quiet_end": "07:00",
                "selection_mode": "shuffle",
                "placement_mode": "horizontal",
                "auto_sync": "1",
            },
        )
        self.assertEqual(resp.status_code, 302)
        self.assertTrue((self.remote / BACKUP_FILENAME).is_file())
        payload = json.loads((self.remote / BACKUP_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual(payload["settings"]["refresh_interval_hours"], "7")
        self.assertEqual(payload["settings"]["placement_mode"], "horizontal")

    def test_saving_folder_triggers_auto_sync_and_restore(self):
        save_img(self.remote / "p0.png", (30, 120, 200))
        old_paths = Paths.from_root(self.tmp / "old")
        old_paths.ensure_dirs()
        with Database(old_paths.db_path) as db:
            scan_library(db, self.remote, old_paths.archive_dir, old_paths.cache_dir)
            db.set_setting("refresh_interval_hours", "9")
            payload = build_backup_payload(db, old_paths)
        (self.remote / BACKUP_FILENAME).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        runner = fake_rclone_runner(self.remote)
        client = self._login(runner)
        import re

        page = client.get("/settings/folders").get_data(as_text=True)
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
        resp = client.post(
            "/settings/rclone-source",
            data={"csrf_token": csrf, "source": "onedrive:album"},
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("正在自动同步照片并恢复云端备份", resp.get_data(as_text=True))
        with Database(self.paths.db_path) as db:
            self.assertEqual(db.get_setting("refresh_interval_hours"), "9")
            self.assertTrue(db.get_state("backup_initialized", False))

    def test_export_backup_includes_rclone_config(self):
        client = self._login(fake_rclone_runner(self.remote))
        resp = client.get("/settings/backup/export")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.mimetype, "application/json")
        self.assertIn("attachment;", resp.headers.get("Content-Disposition", ""))
        payload = json.loads(resp.get_data(as_text=True))
        self.assertEqual(payload["format"], "ievan-photoframe-backup")
        self.assertEqual(payload["rclone"]["source"], "onedrive:album")
        self.assertIn("cur-refresh", payload["rclone"]["config"])
        with Database(self.paths.db_path) as db:
            actions = [a["action"] for a in db.list_audit(10)]
        self.assertIn("backup_export", actions)

    def test_import_backup_restores_rclone_and_photo_settings(self):
        save_img(self.remote / "p0.png", (30, 120, 200))
        old_paths = Paths.from_root(self.tmp / "old-import")
        old_paths.ensure_dirs()
        save_img(old_paths.photos_dir / "p0.png", (30, 120, 200))
        old_rclone_conf = old_paths.config_dir / "rclone.conf"
        old_rclone_conf.write_text(VALID_RCLONE_CONF, encoding="utf-8")
        old_paths.app_config_file.write_text(
            "rclone_bin: /opt/photoframe/bin/rclone\n"
            "rclone_source: \"onedrive:album\"\n"
            f"rclone_config: {old_rclone_conf.as_posix()}\n"
            "display_mode: sim\n",
            encoding="utf-8",
        )
        with Database(old_paths.db_path) as db:
            report = scan_library(
                db, old_paths.photos_dir, old_paths.archive_dir, old_paths.cache_dir
            )
            p0 = report.added_ids[0]
            db.set_setting("refresh_interval_hours", "5")
            db.set_setting("placement_mode", "vertical")
            db.set_photo_config(p0, "vertical", rotation=270, zoom=1.4)
            payload = build_backup_payload(db, old_paths)
        runner = fake_rclone_runner(self.remote)
        client = self._login(runner)
        page = client.get("/settings").get_data(as_text=True)
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
        resp = client.post(
            "/settings/backup/import",
            data={
                "csrf_token": csrf,
                "backup_file": (io.BytesIO(json.dumps(payload).encode("utf-8")), "ievan-backup.json"),
            },
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        text = resp.get_data(as_text=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("备份已导入", text)
        with Database(self.paths.db_path) as db:
            self.assertEqual(db.get_setting("refresh_interval_hours"), "5")
            self.assertEqual(db.get_setting("placement_mode"), "vertical")
            photo = db.get_photo_by_rel_path("p0.png")
            self.assertIsNotNone(photo)
            cfg = db.get_photo_config(photo["id"], "vertical")
            self.assertEqual(cfg["rotation"], 270.0)
            self.assertEqual(cfg["zoom"], 1.4)
            self.assertIsNotNone(db.get_state("backup_last_import_at"))
            self.assertTrue(db.get_state("backup_initialized", False))
        app_cfg = load_app_config(self.paths.app_config_file)
        self.assertEqual(app_cfg.rclone_source, "onedrive:album")
        self.assertEqual(self.rclone_conf.read_text(encoding="utf-8"), VALID_RCLONE_CONF)
        self.assertTrue((self.paths.config_dir / "rclone.conf.bak").is_file())
        # 导入后同步更新了 OneDrive 备份
        remote_payload = json.loads((self.remote / BACKUP_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual(remote_payload["settings"]["refresh_interval_hours"], "5")
        self.assertIn("old-refresh", remote_payload["rclone"]["config"])

    def test_import_invalid_backup_rejected(self):
        client = self._login(fake_rclone_runner(self.remote))
        page = client.get("/settings").get_data(as_text=True)
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
        resp = client.post(
            "/settings/backup/import",
            data={
                "csrf_token": csrf,
                "backup_file": (io.BytesIO(b"not a backup"), "bad.json"),
            },
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        text = resp.get_data(as_text=True)
        self.assertIn("备份文件无效", text)
        with Database(self.paths.db_path) as db:
            self.assertIsNone(db.get_state("backup_last_import_at"))


if __name__ == "__main__":
    unittest.main()
