"""数据库备份、设备状态读取与重刷（redisplay）测试。"""

import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from PIL import Image

from photoframe import system_info
from photoframe.config import Paths
from photoframe.library import scan_library
from photoframe.log import close_logging, setup_logging
from photoframe.service import run_redisplay
from photoframe.storage import Database


class BackupTest(unittest.TestCase):
    def test_backup_creates_daily_file_and_prunes_to_keep(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = Paths.from_root(tmp)
            paths.ensure_dirs()
            with Database(paths.db_path) as db:
                db.insert_photo(
                    rel_path="a.png",
                    content_hash="h" * 64,
                    archive_path="hh/" + "h" * 64 + ".png",
                    format="png",
                    width=10,
                    height=10,
                    added_at="2026-12-18T00:00:00",
                )
                start = datetime(2026, 12, 1)
                for offset in range(10):
                    db.backup_database(paths.backups_dir, keep=7, now=start + timedelta(days=offset))
                files = sorted(p.name for p in paths.backups_dir.glob("photoframe-*.db"))
                self.assertEqual(len(files), 7)
                self.assertEqual(files[0], "photoframe-20261204.db")
                self.assertEqual(files[-1], "photoframe-20261210.db")
                # 备份内容包含照片记录
                with Database(paths.backups_dir / files[-1]) as backup_db:
                    self.assertEqual(len(backup_db.all_photos()), 1)


class SystemInfoTest(unittest.TestCase):
    def test_format_duration(self):
        self.assertEqual(system_info.format_duration(None), "N/A")
        self.assertEqual(system_info.format_duration(125), "2 分")
        self.assertEqual(system_info.format_duration(3600 + 120), "1 小时 2 分")
        self.assertEqual(system_info.format_duration(86400 + 3600 + 60), "1 天 1 小时 1 分")

    def test_disk_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            disk = system_info.disk_status(tmp)
        self.assertIsNotNone(disk)
        self.assertGreater(disk["total_gb"], 0)
        self.assertGreaterEqual(disk["percent"], 0)

    def test_read_battery_invalid_address(self):
        self.assertIsNone(system_info.read_battery("not-an-address"))

    def test_read_battery_with_fake_smbus2(self):
        class FakeSMBus:
            def __init__(self, bus):
                self.bus = bus

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read_word_data(self, addr, reg):
                # INA219 大端寄存器；SMBus 返回小端 word
                if reg == 0x02:
                    value = (1028 << 3)  # 1028 * 4mV = 4.112V
                else:
                    value = 0x0064  # 100 * 10uV = 1mV -> 0.1Ω -> 10mA
                return ((value & 0xFF) << 8) | (value >> 8)

        fake_module = types.ModuleType("smbus2")
        fake_module.SMBus = FakeSMBus
        with mock.patch.dict(sys.modules, {"smbus2": fake_module}):
            status = system_info.read_battery("0x43", 1)
        self.assertIsNotNone(status)
        self.assertAlmostEqual(status.voltage, 4.11, places=2)
        self.assertAlmostEqual(status.current_ma, 10.0, places=1)
        self.assertIsNone(status.charging)


class RedisplayTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.paths = Paths.from_root(self._tmp.name)
        self.paths.ensure_dirs()
        setup_logging(self.paths.log_file)

    def tearDown(self):
        close_logging()
        self._tmp.cleanup()

    def _add_photo(self):
        Image.new("RGB", (400, 300), (40, 90, 180)).save(self.paths.photos_dir / "x.png", format="PNG")
        with Database(self.paths.db_path) as db:
            report = scan_library(db, self.paths.photos_dir, self.paths.archive_dir, self.paths.cache_dir)
            return report.added_ids[0]

    def test_redisplay_current_photo(self):
        photo_id = self._add_photo()
        with Database(self.paths.db_path) as db:
            db.set_state("current_photo_id", photo_id)
        result = run_redisplay(self.paths, display_mode="sim")
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.photo_id, photo_id)
        with Database(self.paths.db_path) as db:
            history = db.list_history(1)[0]
        self.assertEqual(history["trigger"], "redisplay")
        self.assertEqual(history["result"], "ok")

    def test_redisplay_without_current_photo_fails(self):
        result = run_redisplay(self.paths, display_mode="sim")
        self.assertEqual(result.status, "failed")


if __name__ == "__main__":
    unittest.main()
