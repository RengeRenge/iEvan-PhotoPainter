import random
import shutil
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

from photoframe.config import Paths
from photoframe.library import scan_library
from photoframe.lock import FileLock
from photoframe.render import validate_bmp
from photoframe.service import next_refresh_time, run_refresh, run_sync
from photoframe.storage import Database
from photoframe.sync import default_rclone_config_path  # noqa: F401  (确保模块可导入)


def save_img(path: Path, color, size=(200, 120)):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path, format="PNG")


def mirror_runner(src_dir: Path, returncode: int = 0, stderr: str = ""):
    """模拟 rclone sync：把 src_dir 镜像到命令中的目标目录。"""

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


class ServiceTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.paths = Paths.from_root(Path(self._tmp.name))
        self.paths.ensure_dirs()
        self.now = datetime(2026, 12, 17, 8, 0, 0)

    def tearDown(self):
        self._tmp.cleanup()

    def refresh(self, **kwargs):
        defaults = dict(
            force=True,
            trigger="schedule",
            display_mode="sim",
            do_sync=False,
            now=self.now,
            rng=random.Random(7),
        )
        defaults.update(kwargs)
        return run_refresh(self.paths, **defaults)

    def test_refresh_ingests_selects_converts_and_displays(self):
        save_img(self.paths.photos_dir / "a.png", (220, 40, 40))
        save_img(self.paths.photos_dir / "b.png", (40, 80, 220))

        result = self.refresh()
        self.assertEqual(result.status, "ok")
        self.assertIsNotNone(result.photo_id)
        self.assertFalse(result.is_default_image)
        self.assertFalse(result.used_cache)
        self.assertEqual(result.bmp_path, self.paths.cache_dir / result.bmp_path.name)
        validate_bmp(result.bmp_path)
        latest = self.paths.display_dir / "latest.bmp"
        self.assertTrue(latest.is_file())
        self.assertEqual(latest.read_bytes(), result.bmp_path.read_bytes())
        self.assertTrue((self.paths.display_dir / "latest_preview.png").is_file())
        self.assertEqual(len(result.scan.added_ids), 2)

        with Database(self.paths.db_path) as db:
            self.assertEqual(db.get_state("current_photo_id"), result.photo_id)
            self.assertEqual(db.get_state("last_shown_photo_id"), result.photo_id)
            self.assertEqual(len(db.get_state("bag")), 1)
            self.assertEqual(len(db.enabled_photo_ids()), 2)
            photo = db.get_photo(result.photo_id)
            self.assertEqual(photo["shown_count"], 1)
            self.assertEqual(photo["last_shown_at"], self.now.isoformat(timespec="seconds"))
            self.assertEqual(db.get_state("last_refresh_at"), self.now.isoformat(timespec="seconds"))
            history = db.list_history()
            self.assertEqual(len(history), 1)
            self.assertEqual(history[0]["result"], "ok")
            self.assertEqual(history[0]["trigger"], "schedule")
            self.assertEqual(history[0]["photo_id"], result.photo_id)

        # 第二轮：另一张，且不重复；第三轮重新洗牌
        second = self.refresh(now=datetime(2026, 12, 17, 12, 0, 0))
        self.assertEqual(second.status, "ok")
        self.assertNotEqual(second.photo_id, result.photo_id)
        third = self.refresh(now=datetime(2026, 12, 17, 16, 0, 0))
        self.assertEqual(third.status, "ok")
        self.assertEqual(third.photo_id, result.photo_id)

    def test_quiet_hours_skips_without_side_effects(self):
        save_img(self.paths.photos_dir / "a.png", (40, 200, 90))
        quiet_now = datetime(2026, 12, 17, 0, 30, 0)
        result = self.refresh(force=False, trigger="schedule", now=quiet_now)
        self.assertEqual(result.status, "skipped")
        self.assertFalse(self.paths.display_dir.exists())
        with Database(self.paths.db_path) as db:
            self.assertEqual(db.list_history(), [])
            self.assertIsNone(db.get_state("current_photo_id"))
            self.assertEqual(db.all_photos(), [])

        forced = self.refresh(force=True, trigger="manual_refresh", now=quiet_now)
        self.assertEqual(forced.status, "ok")
        self.assertIsNotNone(forced.photo_id)

    def test_empty_library_shows_default_image(self):
        result = self.refresh()
        self.assertEqual(result.status, "ok")
        self.assertTrue(result.is_default_image)
        self.assertIsNone(result.photo_id)
        default_bmp = self.paths.data_dir / "default.bmp"
        self.assertEqual(result.bmp_path, default_bmp)
        validate_bmp(default_bmp)
        self.assertTrue((self.paths.display_dir / "latest.bmp").is_file())
        with Database(self.paths.db_path) as db:
            self.assertIsNone(db.get_state("current_photo_id"))
            history = db.list_history()
            self.assertEqual(history[0]["result"], "ok")
            self.assertIsNone(history[0]["photo_id"])
            self.assertIn("默认图", history[0]["message"])

    def test_sync_success_ingests_and_cleans_deleted(self):
        # 预先入库 b.png（稍后在 OneDrive 端删除它）
        save_img(self.paths.photos_dir / "b.png", (20, 20, 200))
        with Database(self.paths.db_path) as db:
            report = scan_library(db, self.paths.photos_dir, self.paths.archive_dir, self.paths.cache_dir, now=self.now)
            removed_photo = db.get_photo(report.added_ids[0])
        old_archive = self.paths.archive_dir / removed_photo["archive_path"]
        old_cache = self.paths.cache_dir / f"{removed_photo['content_hash']}_old.bmp"
        old_cache.write_bytes(b"cache")

        # OneDrive 源目录只剩 a.png
        remote = Path(self._tmp.name) / "remote"
        remote.mkdir()
        save_img(remote / "a.png", (200, 20, 20))

        result = self.refresh(
            do_sync=True,
            rclone_source="onedrive:Photos/album",
            sync_runner=mirror_runner(remote, returncode=0),
        )
        self.assertEqual(result.status, "ok")
        self.assertIsNotNone(result.sync)
        self.assertTrue(result.sync.ok)
        self.assertEqual(result.scan.removed_ids, [removed_photo["id"]])
        self.assertFalse(old_archive.exists())
        self.assertFalse(old_cache.exists())
        self.assertTrue((self.paths.photos_dir / "a.png").is_file())
        self.assertFalse((self.paths.photos_dir / "b.png").exists())
        self.assertEqual(result.photo_id, result.scan.added_ids[0])
        with Database(self.paths.db_path) as db:
            self.assertEqual(db.get_state("last_sync_result"), "ok")
            self.assertEqual(db.get_state("sync_auth_failed"), 0)
            self.assertEqual(db.get_state("last_sync_error"), "")
            self.assertIsNotNone(db.get_state("last_sync_at"))
            self.assertNotIn(removed_photo["id"], db.all_photo_ids())

    def test_sync_failure_keeps_local_photos_and_archive(self):
        save_img(self.paths.photos_dir / "a.png", (200, 20, 20))
        with Database(self.paths.db_path) as db:
            report = scan_library(db, self.paths.photos_dir, self.paths.archive_dir, self.paths.cache_dir, now=self.now)
            photo = db.get_photo(report.added_ids[0])
        # 即使 photos/ 里的文件不存在了，只要同步失败就不能清理记录与归档
        (self.paths.photos_dir / "a.png").unlink()
        remote = Path(self._tmp.name) / "remote"
        remote.mkdir()

        result = self.refresh(
            do_sync=True,
            rclone_source="onedrive:Photos/album",
            sync_runner=mirror_runner(remote, returncode=1, stderr="ERROR : network unreachable"),
        )
        self.assertEqual(result.status, "ok")  # 用现有归档照片继续轮播
        self.assertFalse(result.sync.ok)
        self.assertEqual(result.sync.error_type, "other")
        self.assertEqual(result.scan.removed_ids, [])
        self.assertEqual(result.photo_id, photo["id"])
        with Database(self.paths.db_path) as db:
            self.assertIsNotNone(db.get_photo(photo["id"]))
            self.assertTrue((self.paths.archive_dir / photo["archive_path"]).is_file())
            self.assertEqual(db.get_state("last_sync_result"), "failed")
            self.assertEqual(db.get_state("last_sync_error_type"), "other")
            self.assertEqual(db.get_state("sync_auth_failed"), 0)

    def test_auth_failure_marks_flag_backups_config_and_keeps_local(self):
        save_img(self.paths.photos_dir / "a.png", (200, 20, 20))
        # 准备一份 rclone.conf，验证同步前自动备份
        rclone_conf = Path(self._tmp.name) / "rclone.conf"
        rclone_conf.write_text("[onedrive]\ntype = onedrive\ntoken = {\"old\":1}\n", encoding="utf-8")
        stderr = 'ERROR : token expired: oauth2: "invalid_grant" token="secret-refresh-999"'
        remote = Path(self._tmp.name) / "remote"
        remote.mkdir()

        result = self.refresh(
            do_sync=True,
            rclone_source="onedrive:Photos/album",
            rclone_config=rclone_conf,
            sync_runner=mirror_runner(remote, returncode=1, stderr=stderr),
        )
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.sync.error_type, "auth")
        self.assertTrue((Path(self._tmp.name) / "rclone.conf.bak").is_file())
        with Database(self.paths.db_path) as db:
            self.assertEqual(db.get_state("sync_auth_failed"), 1)
            self.assertEqual(db.get_state("last_sync_error_type"), "auth")
            error_text = db.get_state("last_sync_error")
            self.assertIn("invalid_grant", error_text)
            self.assertNotIn("secret-refresh-999", error_text)
            self.assertEqual(len(db.all_photos()), 1)

    def test_auto_sync_off_does_not_call_rclone(self):
        save_img(self.paths.photos_dir / "a.png", (200, 20, 20))
        with Database(self.paths.db_path) as db:
            db.set_setting("auto_sync", "0")

        def forbidden(cmd, **kwargs):
            raise AssertionError("auto_sync=0 时不应调用 rclone")

        result = self.refresh(do_sync=True, rclone_source="onedrive:album", sync_runner=forbidden)
        self.assertEqual(result.status, "ok")
        self.assertIsNone(result.sync)

    def test_render_failure_skips_to_next_candidate(self):
        save_img(self.paths.photos_dir / "a.png", (200, 20, 20))
        save_img(self.paths.photos_dir / "b.png", (20, 20, 200))
        with Database(self.paths.db_path) as db:
            report = scan_library(db, self.paths.photos_dir, self.paths.archive_dir, self.paths.cache_dir, now=self.now)
            first_id, second_id = report.added_ids
            first = db.get_photo(first_id)
            # 破坏第一张的归档文件，并固定队列顺序让第一张先被选中
            (self.paths.archive_dir / first["archive_path"]).write_bytes(b"broken archive")
            db.set_state("bag", [first_id, second_id])
            db.set_state("last_shown_photo_id", None)

        result = self.refresh()
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.photo_id, second_id)
        with Database(self.paths.db_path) as db:
            history = db.list_history()
            failed = [h for h in history if h["result"] == "failed"]
            ok = [h for h in history if h["result"] == "ok"]
            self.assertEqual(len(failed), 1)
            self.assertEqual(failed[0]["photo_id"], first_id)
            self.assertEqual(len(ok), 1)
            self.assertEqual(ok[0]["photo_id"], second_id)

    def test_lock_busy_returns_busy(self):
        lock = FileLock(self.paths.lock_path)
        self.assertTrue(lock.acquire())
        try:
            result = self.refresh()
            self.assertEqual(result.status, "busy")
            self.assertEqual(result.message, "正在刷新")
        finally:
            lock.release()
        result = self.refresh()
        self.assertEqual(result.status, "ok")

    def test_run_sync_only(self):
        remote = Path(self._tmp.name) / "remote"
        save_img(remote / "a.png", (200, 20, 20))
        sync_result, report, busy = run_sync(
            self.paths,
            rclone_source="onedrive:album",
            now=self.now,
            sync_runner=mirror_runner(remote, returncode=0),
        )
        self.assertIsNone(busy)
        self.assertTrue(sync_result.ok)
        self.assertEqual(len(report.added_ids), 1)
        with Database(self.paths.db_path) as db:
            self.assertEqual(db.get_state("last_sync_result"), "ok")
            self.assertEqual(len(db.all_photos()), 1)

    def test_run_sync_requires_source(self):
        with self.assertRaises(ValueError):
            run_sync(self.paths, rclone_source="")

    def test_next_refresh_time_uses_settings(self):
        with Database(self.paths.db_path) as db:
            self.assertEqual(
                next_refresh_time(db, datetime(2026, 12, 17, 20, 0)),
                datetime(2026, 12, 18, 8, 0),
            )
            db.set_setting("quiet_start", "22:00")
            db.set_setting("quiet_end", "06:00")
            db.set_setting("refresh_interval_hours", "6")
            self.assertEqual(
                next_refresh_time(db, datetime(2026, 12, 17, 21, 0)),
                datetime(2026, 12, 18, 6, 0),
            )


if __name__ == "__main__":
    unittest.main()
