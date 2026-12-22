import os
import tempfile
import unittest
from pathlib import Path

from PIL import Image

from photoframe.display import EpdDisplay, SimulationDisplay, create_display
from photoframe.render import (
    RenderError,
    RenderParams,
    cache_file_path,
    clear_cache,
    clear_cache_for,
    enforce_cache_limit,
    get_or_convert,
    validate_bmp,
)


class CacheTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cache = self.root / "cache"
        self.cache.mkdir()
        self.archive = self.root / "archive.png"
        Image.new("RGB", (600, 400), (30, 120, 200)).save(self.archive, format="PNG")
        self.hash = "a" * 64

    def tearDown(self):
        self._tmp.cleanup()

    def test_get_or_convert_creates_then_hits_cache(self):
        path, hit = get_or_convert(self.archive, RenderParams(), cache_dir=self.cache, content_hash=self.hash)
        self.assertFalse(hit)
        self.assertTrue(path.is_file())
        validate_bmp(path)
        self.assertEqual(path.name, f"{self.hash}_{cache_file_path(self.cache, self.hash).name.split('_', 1)[1]}")

        path2, hit2 = get_or_convert(self.archive, RenderParams(), cache_dir=self.cache, content_hash=self.hash)
        self.assertTrue(hit2)
        self.assertEqual(path2, path)

    def test_param_change_creates_new_cache_entry(self):
        path1, _ = get_or_convert(self.archive, RenderParams(), cache_dir=self.cache, content_hash=self.hash)
        path2, hit = get_or_convert(
            self.archive, RenderParams(rotation=90), cache_dir=self.cache, content_hash=self.hash
        )
        self.assertFalse(hit)
        self.assertNotEqual(path1, path2)
        self.assertEqual(len(list(self.cache.glob("*.bmp"))), 2)

    def test_corrupted_cache_regenerated(self):
        path, _ = get_or_convert(self.archive, RenderParams(), cache_dir=self.cache, content_hash=self.hash)
        path.write_bytes(b"corrupted")
        path2, hit = get_or_convert(self.archive, RenderParams(), cache_dir=self.cache, content_hash=self.hash)
        self.assertFalse(hit)
        self.assertEqual(path2, path)
        validate_bmp(path2)

    def test_corrupted_regenerated_with_cache_disabled(self):
        path, _ = get_or_convert(
            self.archive, RenderParams(), cache_dir=self.cache, content_hash=self.hash, use_cache=False
        )
        validate_bmp(path)

    def test_missing_archive_raises_and_leaves_no_cache(self):
        params = RenderParams()
        with self.assertRaises(RenderError):
            get_or_convert(self.root / "missing.png", params, cache_dir=self.cache, content_hash=self.hash)
        self.assertEqual(list(self.cache.glob("*.bmp")), [])

    def test_clear_cache_for_only_removes_matching_prefix(self):
        p1, _ = get_or_convert(self.archive, RenderParams(), cache_dir=self.cache, content_hash=self.hash)
        p2, _ = get_or_convert(
            self.archive, RenderParams(rotation=90), cache_dir=self.cache, content_hash=self.hash
        )
        other_hash = "b" * 64
        p3, _ = get_or_convert(self.archive, RenderParams(), cache_dir=self.cache, content_hash=other_hash)

        removed = clear_cache_for(self.cache, self.hash)
        self.assertEqual(sorted(removed), sorted([p1, p2]))
        self.assertFalse(p1.exists())
        self.assertFalse(p2.exists())
        self.assertTrue(p3.exists())

        self.assertEqual(clear_cache(self.cache), 1)
        self.assertEqual(list(self.cache.glob("*.bmp")), [])

    def test_enforce_cache_limit_keeps_newest_and_protected(self):
        files = []
        for i in range(5):
            path = self.cache / f"dummy_{i}.bmp"
            path.write_bytes(b"x")
            os.utime(path, (1000 + i, 1000 + i))
            files.append(path)
        keep = {files[0]}
        removed = enforce_cache_limit(self.cache, max_files=3, keep=keep)
        self.assertEqual(removed, 2)
        remaining = sorted(p.name for p in self.cache.glob("*.bmp"))
        self.assertEqual(remaining, sorted([files[0].name, files[3].name, files[4].name]))


class DisplayTest(unittest.TestCase):
    def test_simulation_display_writes_latest_and_preview(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            bmp = tmp / "frame.bmp"
            Image.new("RGB", (800, 480), (255, 0, 0)).save(bmp, format="BMP")
            display = SimulationDisplay(tmp / "display")
            display.show(bmp)
            latest = tmp / "display" / "latest.bmp"
            self.assertTrue(latest.is_file())
            self.assertEqual(latest.read_bytes(), bmp.read_bytes())
            preview = tmp / "display" / "latest_preview.png"
            self.assertTrue(preview.is_file())
            with Image.open(preview) as img:
                self.assertEqual(img.size, (1600, 960))

    def test_epd_display_rotates_frame_180_to_match_physical_orientation(self):
        class FakeEpd:
            def __init__(self):
                self.frame = None
                self.displayed = False

            def init(self):
                pass

            def getbuffer(self, frame):
                self.frame = frame
                return b"buffer"

            def display(self, buf):
                self.displayed = buf == b"buffer"

            def sleep(self):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            img = Image.new("RGB", (800, 480), (255, 255, 255))
            img.putpixel((0, 0), (255, 0, 0))  # 左上角红点，旋转 180° 后应到右下角
            bmp = Path(tmp) / "frame.bmp"
            img.save(bmp, format="BMP")
            display = object.__new__(EpdDisplay)
            fake_epd = FakeEpd()
            display._epd = fake_epd
            display._epd7in3e = None
            display._pwr_pin = 27
            display.show(bmp)
            self.assertTrue(fake_epd.displayed)
            self.assertEqual(fake_epd.frame.size, (800, 480))
            self.assertEqual(fake_epd.frame.getpixel((799, 479)), (255, 0, 0))
            # 刷屏后释放引用，确保驱动对象不再被常驻进程持有
            self.assertIsNone(display._epd)

    def test_simulation_display_missing_file_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            display = SimulationDisplay(Path(tmp) / "display")
            with self.assertRaises(FileNotFoundError):
                display.show(Path(tmp) / "missing.bmp")

    def test_create_display_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsInstance(create_display("sim", display_dir=tmp), SimulationDisplay)
        # 真实 EPD 驱动延迟到刷屏时才加载，构造阶段不占用 GPIO
        epd_display = create_display("epd")
        self.assertIsInstance(epd_display, EpdDisplay)
        epd_display.close()
        with self.assertRaises(ValueError):
            create_display("unknown", display_dir=".")


if __name__ == "__main__":
    unittest.main()
