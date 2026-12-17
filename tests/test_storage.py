import tempfile
import unittest
from pathlib import Path

from photoframe.storage import Database


class StorageTest(unittest.TestCase):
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

    def test_file_database_persists(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "photoframe.db"
            with Database(path) as db:
                db.set_state("last_shown_photo_id", 9)
            with Database(path) as db:
                self.assertEqual(db.get_state("last_shown_photo_id"), 9)


if __name__ == "__main__":
    unittest.main()
