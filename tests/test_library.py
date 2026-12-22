import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from PIL import Image

from photoframe.library import archive_rel_path, remove_local_photo, scan_library, sha256_file
from photoframe.storage import Database


def save_img(path: Path, color, size=(120, 80)):
    Image.new("RGB", size, color).save(path, format="PNG")


class LibraryTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.photos = self.root / "photos"
        self.archive = self.root / "archive"
        self.cache = self.root / "cache"
        for directory in (self.photos, self.archive, self.cache):
            directory.mkdir(parents=True, exist_ok=True)
        self.db = Database(":memory:")
        self.now = datetime(2026, 12, 17, 8, 0, 0)

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def scan(self, cleanup_missing=False, max_bytes=50 * 1024 * 1024):
        return scan_library(
            self.db,
            self.photos,
            self.archive,
            self.cache,
            cleanup_missing=cleanup_missing,
            now=self.now,
            max_bytes=max_bytes,
        )

    def test_ingest_creates_archive_copy_and_record(self):
        src = self.photos / "a.png"
        save_img(src, (200, 60, 40))
        original_bytes = src.read_bytes()
        report = self.scan()

        self.assertEqual(len(report.added_ids), 1)
        photo = self.db.get_photo(report.added_ids[0])
        self.assertEqual(photo["rel_path"], "a.png")
        self.assertEqual(photo["format"], "png")
        self.assertEqual((photo["width"], photo["height"]), (120, 80))
        self.assertEqual(photo["enabled"], 1)
        content_hash = sha256_file(src)
        self.assertEqual(photo["content_hash"], content_hash)
        self.assertEqual(photo["archive_path"], archive_rel_path(content_hash, ".png"))
        archived = self.archive / photo["archive_path"]
        self.assertTrue(archived.is_file())
        self.assertEqual(archived.read_bytes(), original_bytes)
        # 原图未被修改
        self.assertEqual(src.read_bytes(), original_bytes)

    def test_ingest_idempotent(self):
        save_img(self.photos / "a.png", (10, 20, 30))
        first = self.scan()
        second = self.scan()
        self.assertEqual(len(first.added_ids), 1)
        self.assertEqual(second.added_ids, [])
        self.assertEqual(second.updated_ids, [])
        self.assertEqual(len(self.db.all_photos()), 1)

    def test_skip_hidden_temp_unsupported_corrupt_oversized(self):
        save_img(self.photos / "ok.png", (10, 20, 30))
        save_img(self.photos / ".hidden.png", (1, 2, 3))
        save_img(self.photos / "._mac.png", (1, 2, 3))
        (self.photos / "temp.tmp").write_bytes(b"x")
        (self.photos / "note.txt").write_text("hi", encoding="utf-8")
        (self.photos / "broken.png").write_bytes(b"not an image")
        # 随机噪声 PNG 体积较大，用于触发大小上限
        noise = Image.frombytes("RGB", (300, 300), os.urandom(300 * 300 * 3))
        noise.save(self.photos / "big.png", format="PNG")

        report = self.scan(max_bytes=10_000)
        self.assertEqual(len(report.added_ids), 1)
        self.assertEqual(len(report.skipped), 2)
        skipped_text = " ".join(report.skipped)
        self.assertIn("broken.png", skipped_text)
        self.assertIn("big.png", skipped_text)
        rel_paths = [p["rel_path"] for p in self.db.all_photos()]
        self.assertEqual(rel_paths, ["ok.png"])

    def test_only_rel_ingests_single_file(self):
        save_img(self.photos / "a.png", (10, 20, 30))
        save_img(self.photos / "b.png", (40, 50, 60))
        report = scan_library(
            self.db, self.photos, self.archive, self.cache, now=self.now, only_rel="a.png"
        )
        self.assertEqual(len(report.added_ids), 1)
        self.assertEqual([p["rel_path"] for p in self.db.all_photos()], ["a.png"])
        with self.assertRaises(ValueError):
            scan_library(
                self.db, self.photos, self.archive, self.cache, cleanup_missing=True, only_rel="a.png"
            )

    def test_remove_local_photo_cleans_archive_cache_and_thumb(self):
        save_img(self.photos / "a.png", (10, 20, 30))
        save_img(self.photos / "b.png", (40, 50, 60))
        self.scan()
        thumbs = self.root / "thumbs"
        thumbs.mkdir()
        photos = {p["rel_path"]: p for p in self.db.all_photos()}
        for rel, photo in photos.items():
            (self.cache / f"{photo['content_hash']}_{photo['id']}.bmp").write_bytes(b"cache")
            (thumbs / f"{photo['content_hash']}_240.jpg").write_bytes(b"thumb")

        target = photos["a.png"]
        report = remove_local_photo(
            self.db, self.photos, self.archive, self.cache, target, thumbs_dir=thumbs
        )
        self.assertEqual(report.removed_ids, [target["id"]])
        self.assertFalse((self.photos / "a.png").exists())
        self.assertFalse((self.archive / target["archive_path"]).exists())
        self.assertFalse((self.cache / f"{target['content_hash']}_{target['id']}.bmp").exists())
        self.assertFalse((thumbs / f"{target['content_hash']}_240.jpg").exists())
        self.assertIsNone(self.db.get_photo(target["id"]))
        # 其他照片不受影响
        other = photos["b.png"]
        self.assertTrue((self.photos / "b.png").exists())
        self.assertTrue((self.archive / other["archive_path"]).exists())

    def test_remove_local_photo_keeps_shared_archive(self):
        save_img(self.photos / "a.png", (100, 150, 200))
        save_img(self.photos / "b.png", (100, 150, 200))
        self.scan()
        photos = {p["rel_path"]: p for p in self.db.all_photos()}
        thumbs = self.root / "thumbs"
        thumbs.mkdir()
        shared_hash = photos["a.png"]["content_hash"]
        (thumbs / f"{shared_hash}_240.jpg").write_bytes(b"thumb")

        remove_local_photo(self.db, self.photos, self.archive, self.cache, photos["a.png"], thumbs_dir=thumbs)
        self.assertTrue((self.archive / photos["b.png"]["archive_path"]).is_file())
        self.assertTrue((thumbs / f"{shared_hash}_240.jpg").is_file())
        remove_local_photo(self.db, self.photos, self.archive, self.cache, photos["b.png"], thumbs_dir=thumbs)
        self.assertFalse((self.archive / photos["b.png"]["archive_path"]).exists())
        self.assertFalse((thumbs / f"{shared_hash}_240.jpg").exists())

    def test_duplicate_content_dedups_archive(self):
        save_img(self.photos / "a.png", (100, 150, 200))
        save_img(self.photos / "b.png", (100, 150, 200))
        report = self.scan()
        self.assertEqual(len(report.added_ids), 2)
        photos = self.db.all_photos()
        self.assertEqual(photos[0]["content_hash"], photos[1]["content_hash"])
        self.assertEqual(photos[0]["archive_path"], photos[1]["archive_path"])
        archived_files = [p for p in self.archive.rglob("*") if p.is_file()]
        self.assertEqual(len(archived_files), 1)

        # 删除其中一个：另一个仍引用该内容，归档保留
        (self.photos / "a.png").unlink()
        report = self.scan(cleanup_missing=True)
        self.assertEqual(len(report.removed_ids), 1)
        self.assertEqual(report.archives_deleted, [])
        self.assertTrue((self.archive / photos[0]["archive_path"]).is_file())

        # 删除最后一个：归档被清理
        (self.photos / "b.png").unlink()
        report = self.scan(cleanup_missing=True)
        self.assertEqual(len(report.removed_ids), 1)
        self.assertEqual(len(report.archives_deleted), 1)
        self.assertEqual(self.db.all_photos(), [])
        self.assertEqual([p for p in self.archive.rglob("*") if p.is_file()], [])

    def test_missing_cleanup_only_when_sync_succeeded(self):
        src = self.photos / "a.png"
        save_img(src, (10, 200, 30))
        report = self.scan()
        photo = self.db.get_photo(report.added_ids[0])
        cache_files = [
            self.cache / f"{photo['content_hash']}_key1.bmp",
            self.cache / f"{photo['content_hash']}_key2.bmp",
        ]
        for path in cache_files:
            path.write_bytes(b"cache")
        other_cache = self.cache / "otherhash_key.bmp"
        other_cache.write_bytes(b"cache")
        src.unlink()

        # 同步失败（cleanup_missing=False）：记录、归档、缓存都保留
        report = self.scan(cleanup_missing=False)
        self.assertEqual(report.removed_ids, [])
        self.assertIsNotNone(self.db.get_photo(photo["id"]))
        self.assertTrue((self.archive / photo["archive_path"]).is_file())
        for path in cache_files:
            self.assertTrue(path.is_file())

        # 同步成功（cleanup_missing=True）：全部清理，其他照片缓存不受影响
        report = self.scan(cleanup_missing=True)
        self.assertEqual(report.removed_ids, [photo["id"]])
        self.assertIsNone(self.db.get_photo(photo["id"]))
        self.assertFalse((self.archive / photo["archive_path"]).exists())
        for path in cache_files:
            self.assertFalse(path.exists())
        self.assertTrue(other_cache.is_file())
        self.assertEqual(len(report.cache_deleted), 2)

    def test_content_update_resets_params_and_cleans_old_archive(self):
        src = self.photos / "a.png"
        save_img(src, (10, 20, 30))
        report = self.scan()
        photo_id = report.added_ids[0]
        old = self.db.get_photo(photo_id)
        old_archive = self.archive / old["archive_path"]
        self.db.set_photo_config(
            photo_id,
            "horizontal",
            rotation=45.0,
            zoom=1.5,
            center_x=0.2,
            center_y=0.8,
        )
        self.db.update_photo(photo_id, enabled=0)
        old_cache = self.cache / f"{old['content_hash']}_abc.bmp"
        old_cache.write_bytes(b"cache")

        save_img(src, (240, 240, 10), size=(140, 90))
        report = self.scan()
        self.assertEqual(report.updated_ids, [photo_id])
        updated = self.db.get_photo(photo_id)
        self.assertNotEqual(updated["content_hash"], old["content_hash"])
        self.assertEqual((updated["width"], updated["height"]), (140, 90))
        self.assertEqual(self.db.get_photo_configs(photo_id), {})
        self.assertEqual(updated["enabled"], 1)
        self.assertFalse(old_archive.exists())
        self.assertFalse(old_cache.exists())
        self.assertTrue((self.archive / updated["archive_path"]).is_file())

    def test_broken_new_file_does_not_remove_existing_record(self):
        src = self.photos / "a.png"
        save_img(src, (10, 20, 30))
        self.scan()
        # 同路径内容变成损坏文件：保留原有记录与归档，不同步删除
        src.write_bytes(b"broken")
        report = self.scan(cleanup_missing=True)
        self.assertEqual(report.removed_ids, [])
        self.assertEqual(len(report.skipped), 1)
        self.assertEqual(len(self.db.all_photos()), 1)


if __name__ == "__main__":
    unittest.main()
