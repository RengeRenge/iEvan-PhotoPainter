import tempfile
import unittest
from pathlib import Path

import numpy as np
from PIL import Image

from photoframe.config import FRAME_HEIGHT, FRAME_WIDTH
from photoframe.palette import BLUE, E6_COLORS, E6_NAMES, GREEN, RED, WHITE
from photoframe.render import (
    RenderError,
    RenderParams,
    cache_key,
    crop_fill,
    floyd_steinberg,
    load_image,
    render_image,
    validate_bmp,
    write_bmp,
    write_preview_png,
)
from photoframe.sample import generate_sample_image

try:
    import pillow_heif

    HAS_HEIF = True
except ImportError:  # 未安装 pillow-heif 时跳过 HEIC 用例
    pillow_heif = None
    HAS_HEIF = False


def solid(color, size=(800, 480)):
    return Image.new("RGB", size, color)


def used_colors(img):
    colors = img.convert("RGB").getcolors(maxcolors=FRAME_WIDTH * FRAME_HEIGHT)
    return {rgb for _, rgb in colors}


class PaletteTest(unittest.TestCase):
    def test_six_distinct_colors(self):
        self.assertEqual(len(E6_COLORS), 6)
        self.assertEqual(len(set(E6_COLORS)), 6)
        self.assertEqual(len(E6_NAMES), 6)


class DitherTest(unittest.TestCase):
    def test_palette_colors_pass_through_unchanged(self):
        for index, color in enumerate(E6_COLORS):
            arr = np.full((32, 48, 3), color, dtype=np.float64)
            out = floyd_steinberg(arr)
            self.assertTrue((out == index).all(), f"{color} 抖动后未保持原色")

    def test_gradient_uses_multiple_palette_colors(self):
        # 横向黑→白渐变，应产生黑白混合误差扩散
        ramp = np.linspace(0, 255, 64)[None, :, None]
        arr = np.repeat(ramp, 32, axis=0)
        arr = np.repeat(arr, 3, axis=2)
        out = floyd_steinberg(arr)
        indices = set(np.unique(out).tolist())
        palette_idx = {E6_COLORS.index(c) for c in E6_COLORS}
        self.assertTrue(indices <= palette_idx)
        self.assertGreaterEqual(len(indices), 2)

    def test_sample_image_renders_valid_six_color_frame(self):
        out = render_image(generate_sample_image(320, 214))
        self.assertEqual(out.size, (FRAME_WIDTH, FRAME_HEIGHT))
        colors = used_colors(out)
        self.assertTrue(colors <= set(E6_COLORS))
        self.assertEqual(len(colors), 6)


class CropTest(unittest.TestCase):
    def test_default_fill_crops_portrait_center(self):
        # 400×800 竖图：上红中绿下蓝，默认居中裁剪后应全是中段绿色
        img = Image.new("RGB", (400, 800), GREEN)
        img.paste(RED, (0, 0, 400, 267))
        img.paste(BLUE, (0, 533, 400, 800))
        out = crop_fill(img, RenderParams())
        self.assertEqual(out.size, (FRAME_WIDTH, FRAME_HEIGHT))
        self.assertEqual(used_colors(out), {GREEN})

    def test_center_x_selects_left_or_right(self):
        img = Image.new("RGB", (1600, 480), RED)
        img.paste(BLUE, (800, 0, 1600, 480))
        left = crop_fill(img, RenderParams(center_x=0.25, center_y=0.5))
        right = crop_fill(img, RenderParams(center_x=0.75, center_y=0.5))
        self.assertEqual(used_colors(left), {RED})
        self.assertEqual(used_colors(right), {BLUE})

    def test_zoom_crops_into_center(self):
        img = Image.new("RGB", (800, 480), BLUE)
        border = 20
        # 红色边框：zoom=2 时裁剪中心一半区域，边框应完全不可见
        img.paste(RED, (0, 0, 800, border))
        img.paste(RED, (0, 480 - border, 800, 480))
        img.paste(RED, (0, 0, border, 480))
        img.paste(RED, (800 - border, 0, 800, 480))
        out = crop_fill(img, RenderParams(zoom=2.0))
        self.assertEqual(used_colors(out), {BLUE})

    def test_rotation_90_clockwise_moves_left_to_top(self):
        img = Image.new("RGB", (800, 480), RED)
        img.paste(BLUE, (400, 0, 800, 480))
        out = crop_fill(img, RenderParams(rotation=90))
        self.assertEqual(out.size, (FRAME_WIDTH, FRAME_HEIGHT))
        self.assertEqual(out.getpixel((400, 100)), RED)
        self.assertEqual(out.getpixel((400, 380)), BLUE)

    def test_arbitrary_rotation_has_no_white_corners(self):
        # 旋转后重采样会有轻微边缘插值，只要求所有像素都接近红色（没有白色四角）
        out = np.asarray(crop_fill(solid(RED), RenderParams(rotation=33)), dtype=np.int16)
        self.assertTrue((out[..., 0] >= 200).all())
        self.assertTrue((out[..., 1] <= 40).all())
        self.assertTrue((out[..., 2] <= 40).all())


class InputTest(unittest.TestCase):
    def test_exif_orientation_applied(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "portrait.jpg"
            img = Image.new("RGB", (200, 100), RED)
            exif = Image.Exif()
            exif[274] = 6  # 顺时针旋转 90° 后显示为 100×200 竖图
            img.save(path, format="JPEG", exif=exif)
            loaded = load_image(path)
            self.assertEqual(loaded.size, (100, 200))

    def test_max_side_draft_reduces_large_jpeg(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "large.jpg"
            Image.new("RGB", (4000, 3000), (30, 120, 200)).save(path, format="JPEG", quality=80)
            loaded = load_image(path, max_side=2000)
            self.assertLessEqual(max(loaded.size), 2000)
            self.assertGreaterEqual(min(loaded.size), 1200)
            rendered = render_image(path, RenderParams(rotation=90))
            self.assertEqual(rendered.size, (FRAME_WIDTH, FRAME_HEIGHT))

    def test_missing_file_raises(self):
        with self.assertRaises(RenderError):
            load_image(Path("not_exists_12345.jpg"))

    def test_rgba_flattened_on_white(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "alpha.png"
            Image.new("RGBA", (80, 48), (0, 0, 0, 0)).save(path)
            out = crop_fill(load_image(path))
            self.assertEqual(used_colors(out), {WHITE})


@unittest.skipUnless(HAS_HEIF, "需要安装 pillow-heif")
class HeifTest(unittest.TestCase):
    def test_heic_decode_and_render(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "photo.heic"
            Image.new("RGB", (160, 90), (20, 120, 220)).save(path, format="HEIF")
            self.assertEqual(load_image(path).size, (160, 90))
            out = render_image(path)
            self.assertEqual(out.size, (FRAME_WIDTH, FRAME_HEIGHT))
            self.assertTrue(used_colors(out) <= set(E6_COLORS))

    def test_heic_exif_orientation_applied(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "orient6.heic"
            exif = Image.Exif()
            exif[274] = 6  # 顺时针 90°，显示应为 100×200 竖图
            heif_file = pillow_heif.from_pillow(Image.new("RGB", (200, 100), RED))
            heif_file.info["exif"] = exif.tobytes()
            heif_file.save(str(path))
            self.assertEqual(load_image(path).size, (100, 200))


class ParamAndCacheTest(unittest.TestCase):
    def test_validation(self):
        for bad in (
            RenderParams(rotation=-1),
            RenderParams(rotation=360),
            RenderParams(zoom=0.9),
            RenderParams(zoom=4.1),
            RenderParams(center_x=-0.1),
            RenderParams(center_y=1.1),
        ):
            with self.assertRaises(ValueError):
                bad.validate()
        RenderParams(rotation=359.9, zoom=4.0, center_x=0.0, center_y=1.0).validate()

    def test_cache_key_changes_with_params_and_content(self):
        base = cache_key("abc", RenderParams())
        self.assertEqual(base, cache_key("abc", RenderParams()))
        self.assertEqual(base, cache_key("abc", RenderParams(rotation=360 - 360)))
        self.assertNotEqual(base, cache_key("abcd", RenderParams()))
        self.assertNotEqual(base, cache_key("abc", RenderParams(rotation=90)))
        self.assertNotEqual(base, cache_key("abc", RenderParams(rotation=1)))
        self.assertNotEqual(base, cache_key("abc", RenderParams(zoom=1.5)))
        self.assertNotEqual(base, cache_key("abc", RenderParams(center_x=0.4)))
        self.assertNotEqual(base, cache_key("abc", RenderParams(center_y=0.4)))
        self.assertNotEqual(base, cache_key("abc", RenderParams(), version=999))

    def test_normalized_quantization(self):
        p = RenderParams(rotation=90.04, zoom=1.23456, center_x=0.50004, center_y=0.49996)
        n = p.normalized()
        self.assertEqual(n.rotation, 90.0)
        self.assertEqual(n.zoom, 1.235)
        self.assertEqual(n.center_x, 0.5)
        self.assertEqual(n.center_y, 0.5)


class OutputTest(unittest.TestCase):
    def test_bmp_roundtrip_and_preview(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            rendered = render_image(solid(WHITE))
            bmp_path = write_bmp(rendered, tmp / "frame.bmp")
            stats = validate_bmp(bmp_path)
            self.assertEqual(sum(stats.values()), FRAME_WIDTH * FRAME_HEIGHT)
            self.assertEqual(stats["white"], FRAME_WIDTH * FRAME_HEIGHT)

            png_path = write_preview_png(rendered, tmp / "preview.png", scale=2)
            with Image.open(png_path) as preview:
                self.assertEqual(preview.size, (FRAME_WIDTH * 2, FRAME_HEIGHT * 2))

    def test_validate_rejects_bad_bmp(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            small = tmp / "small.bmp"
            Image.new("RGB", (10, 10), WHITE).save(small, format="BMP")
            with self.assertRaises(RenderError):
                validate_bmp(small)

            bad_color = tmp / "bad.bmp"
            img = Image.new("RGB", (FRAME_WIDTH, FRAME_HEIGHT), (1, 2, 3))
            img.save(bad_color, format="BMP")
            with self.assertRaises(RenderError):
                validate_bmp(bad_color)

            not_bmp = tmp / "fake.bmp"
            not_bmp.write_bytes(b"hello world")
            with self.assertRaises(RenderError):
                validate_bmp(not_bmp)


if __name__ == "__main__":
    unittest.main()
