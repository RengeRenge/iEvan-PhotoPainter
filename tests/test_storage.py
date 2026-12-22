import sqlite3
import tempfile
import unittest
from pathlib import Path

from photoframe.storage import Database


class StorageTest(unittest.TestCase):
    def test_migrates_legacy_params_and_placement_to_photo_configs(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "old.db"
            conn = sqlite3.connect(str(db_path))
            conn.executescript(
                """
                CREATE TABLE photos (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  rel_path TEXT NOT NULL UNIQUE,
                  content_hash TEXT NOT NULL,
                  archive_path TEXT NOT NULL,
                  format TEXT NOT NULL,
                  width INTEGER,
                  height INTEGER,
                  enabled INTEGER NOT NULL DEFAULT 1,
                  is_custom_crop INTEGER NOT NULL DEFAULT 0,
                  rotation REAL NOT NULL DEFAULT 0,
                  zoom REAL NOT NULL DEFAULT 1.0,
                  center_x REAL NOT NULL DEFAULT 0.5,
                  center_y REAL NOT NULL DEFAULT 0.5,
                  preview_orientation TEXT NOT NULL DEFAULT 'horizontal',
                  placement TEXT,
                  shown_count INTEGER NOT NULL DEFAULT 0,
                  last_shown_at TEXT,
                  added_at TEXT NOT NULL
                );
                INSERT INTO photos(rel_path, content_hash, archive_path, format, added_at, placement)
                VALUES ('a.jpg', 'h1', 'h1/a.jpg', 'jpg', '2026-12-18T00:00:00', 'horizontal');
                INSERT INTO photos(rel_path, content_hash, archive_path, format, added_at,
                                   is_custom_crop, rotation, zoom, center_x, center_y, preview_orientation)
                VALUES ('b.jpg', 'h2', 'h2/b.jpg', 'jpg', '2026-12-18T00:00:00',
                        1, 90, 1.5, 0.4, 0.6, 'vertical');
                INSERT INTO photos(rel_path, content_hash, archive_path, format, added_at)
                VALUES ('c.jpg', 'h3', 'h3/c.jpg', 'jpg', '2026-12-18T00:00:00');
                """
            )
            conn.commit()
            conn.close()
            with Database(db_path) as db:
                configs_a = db.get_photo_configs(1)
                self.assertEqual(list(configs_a.keys()), ["horizontal"])
                configs_b = db.get_photo_configs(2)
                self.assertEqual(list(configs_b.keys()), ["horizontal"])
                self.assertEqual(configs_b["horizontal"]["rotation"], 90.0)
                self.assertEqual(configs_b["horizontal"]["zoom"], 1.5)
                self.assertEqual(db.get_photo_configs(3), {})
            # 再次打开不会把已清除的配置重新迁移回来
            with Database(db_path) as db:
                db.delete_photo_config(2, "horizontal")
            with Database(db_path) as db:
                self.assertEqual(db.get_photo_configs(2), {})

    def test_migrates_legacy_general_config_to_horizontal(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "photoframe.db"
            with Database(db_path) as db:
                photo_a = db.insert_photo(
                    rel_path="a.jpg",
                    content_hash="h1",
                    archive_path="h1/a.jpg",
                    format="jpg",
                    width=800,
                    height=480,
                    added_at="2026-12-18T00:00:00",
                )
                photo_b = db.insert_photo(
                    rel_path="b.jpg",
                    content_hash="h2",
                    archive_path="h2/b.jpg",
                    format="jpg",
                    width=800,
                    height=480,
                    added_at="2026-12-18T00:00:01",
                )
            # 模拟旧版本留下的 general 配置：a 只有 general，b 同时有 general 和 horizontal
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "INSERT INTO photo_configs(photo_id, state, rotation, zoom, center_x, center_y, "
                "updated_at) VALUES (?, 'general', 45, 1.3, 0.4, 0.6, '2026-12-18T00:00:00')",
                (photo_a,),
            )
            conn.execute(
                "INSERT INTO photo_configs(photo_id, state, rotation, zoom, center_x, center_y, "
                "updated_at) VALUES (?, 'general', 10, 1.0, 0.5, 0.5, '2026-12-18T00:00:00')",
                (photo_b,),
            )
            conn.execute(
                "INSERT INTO photo_configs(photo_id, state, rotation, zoom, center_x, center_y, "
                "updated_at) VALUES (?, 'horizontal', 270, 2.0, 0.5, 0.5, '2026-12-18T00:00:00')",
                (photo_b,),
            )
            conn.execute("DELETE FROM settings WHERE key = 'photo_configs_general_removed'")
            conn.commit()
            conn.close()
            with Database(db_path) as db:
                configs_a = db.get_photo_configs(photo_a)
                self.assertEqual(list(configs_a.keys()), ["horizontal"])
                self.assertEqual(configs_a["horizontal"]["rotation"], 45.0)
                configs_b = db.get_photo_configs(photo_b)
                self.assertEqual(list(configs_b.keys()), ["horizontal"])
                self.assertEqual(configs_b["horizontal"]["rotation"], 270.0)
                self.assertEqual(db.enabled_photo_ids("horizontal"), [photo_a, photo_b])
                self.assertEqual(db.enabled_photo_ids("vertical"), [])

    def test_defaults_and_settings(self):
        with Database(":memory:") as db:
            self.assertEqual(db.get_setting("selection_mode"), "shuffle")
            self.assertEqual(db.get_setting("refresh_interval_hours"), "4")
            db.set_setting("selection_mode", "random")
            self.assertEqual(db.get_setting("selection_mode"), "random")
            self.assertIsNone(db.get_setting("missing"))

    def test_state_json_roundtrip(self):
        with Database(":memory:") as db:
            db.set_state("bag", [2, 3, 1])
            self.assertEqual(db.get_state("bag"), [2, 3, 1])
            db.set_state("current_photo_id", 5)
            self.assertEqual(db.get_state("current_photo_id"), 5)
            db.set_state("bag", [1])
            self.assertEqual(db.get_state("bag"), [1])
            self.assertIsNone(db.get_state("missing"))

    def test_enabled_photos(self):
        with Database(":memory:") as db:
            first = db.insert_photo(
                rel_path="a.jpg",
                content_hash="h1",
                archive_path="h1/a.jpg",
                format="jpg",
                width=800,
                height=480,
                added_at="2026-12-17T00:00:00",
            )
            second = db.insert_photo(
                rel_path="b.jpg",
                content_hash="h2",
                archive_path="h2/b.jpg",
                format="jpg",
                width=800,
                height=480,
                added_at="2026-12-17T00:00:01",
                enabled=0,
            )
            self.assertEqual(db.enabled_photo_ids(), [first])
            self.assertEqual(db.all_photo_ids(), [first, second])
            db.delete_photos([first])
            self.assertEqual(db.all_photo_ids(), [second])

    def test_photo_configs_coexist_and_filter_placement(self):
        with Database(":memory:") as db:
            ids = []
            for index in range(3):
                ids.append(
                    db.insert_photo(
                        rel_path=f"{index}.jpg",
                        content_hash=f"h{index}",
                        archive_path=f"h{index}/{index}.jpg",
                        format="jpg",
                        width=800,
                        height=480,
                        added_at="2026-12-17T00:00:00",
                    )
                )
            a, b, c = ids
            db.set_photo_config(a, "horizontal", rotation=90)
            db.set_photo_config(a, "vertical", rotation=180)
            db.set_photo_config(b, "vertical", rotation=270)
            # 同一照片的横放/竖放配置可共存
            self.assertEqual(db.get_photo_configs(a)["horizontal"]["rotation"], 90.0)
            self.assertEqual(db.get_photo_configs(a)["vertical"]["rotation"], 180.0)
            # 横放/竖放模式只轮播已配置对应状态的照片；不过滤模式不过滤任何照片
            self.assertEqual(db.enabled_photo_ids("horizontal"), [a])
            self.assertEqual(db.enabled_photo_ids("vertical"), [a, b])
            self.assertEqual(db.enabled_photo_ids("any"), [a, b, c])
            # 删除单个状态不影响其他状态
            db.delete_photo_config(a, "vertical")
            self.assertEqual(list(db.get_photo_configs(a).keys()), ["horizontal"])
            self.assertEqual(db.enabled_photo_ids("vertical"), [b])
            db.set_photo_config(b, "horizontal")
            self.assertEqual(db.enabled_photo_ids("horizontal"), [a, b])
            self.assertEqual(db.enabled_photo_ids("vertical"), [b])
            # 删除照片同时清理其配置
            db.delete_photos([a])
            self.assertEqual(db.get_photo_configs(a), {})
            self.assertEqual(db.enabled_photo_ids("horizontal"), [b])

    def test_vertical_rotation_model_migration_adds_180_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "photoframe.db"
            with Database(path) as db:
                pid = db.insert_photo(
                    rel_path="a.jpg",
                    content_hash="ha",
                    archive_path="ha/a.jpg",
                    format="jpg",
                    width=800,
                    height=480,
                    added_at="2026-12-17T00:00:00",
                )
                db.set_photo_config(pid, "horizontal", rotation=0.0)
                db.set_photo_config(pid, "vertical", rotation=270.0)
                # 模拟旧版本数据库（迁移标记尚未写入）
                db.set_setting("vertical_rotation_model_v2", "0")
            with Database(path) as db:
                configs = db.get_photo_configs(pid)
            self.assertEqual(configs["horizontal"]["rotation"], 0.0)
            self.assertEqual(configs["vertical"]["rotation"], 90.0)
            with Database(path) as db:
                configs = db.get_photo_configs(pid)
            self.assertEqual(configs["vertical"]["rotation"], 90.0)

    def test_file_database_persists(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "photoframe.db"
            with Database(path) as db:
                db.set_state("last_shown_photo_id", 9)
            with Database(path) as db:
                self.assertEqual(db.get_state("last_shown_photo_id"), 9)


if __name__ == "__main__":
    unittest.main()
