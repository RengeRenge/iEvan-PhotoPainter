import tempfile
import unittest
from pathlib import Path

import numpy as np
from PIL import Image, ImageChops, ImageDraw

from photoframe.config import FRAME_HEIGHT, FRAME_WIDTH
from photoframe.palette import BLUE, E6_COLORS, E6_NAMES, GREEN, RED, WHITE
from photoframe.render import (
    OverlayOptions,
    RenderError,
    RenderParams,
    cache_key,
    choose_overlay_layout,
    crop_fill,
    floyd_steinberg,
    format_watermark_text,
    load_image,
    normalize_date_format,
    normalize_manual_time,
    read_exif_info,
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


class ExifOverlayTest(unittest.TestCase):
    def _save_with_exif(self, path: Path, *, time_text: str = "2026:12:23 10:30:00") -> None:
        exif = Image.Exif()
        exif[0x0132] = time_text
        Image.new("RGB", (800, 480), (255, 255, 255)).save(path, format="JPEG", exif=exif)

    def test_read_exif_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "exif.jpg"
            self._save_with_exif(path)
            info = read_exif_info(path)
            self.assertEqual(info.taken_at, "2026-12-23 10:30")
            self.assertEqual(info.overlay_lines(), ["2026-12-23 10:30"])

    def test_render_without_exif_or_disabled_has_no_overlay(self):
        with tempfile.TemporaryDirectory() as tmp:
            plain = Path(tmp) / "plain.jpg"
            Image.new("RGB", (800, 480), (255, 255, 255)).save(plain, format="JPEG")
            self.assertEqual(read_exif_info(plain).overlay_lines(), [])
            disabled = render_image(plain, RenderParams(), OverlayOptions(False))
            self.assertEqual(used_colors(disabled), {WHITE})

    def test_auto_position_and_black_white_color(self):
        white = Image.new("RGB", (FRAME_WIDTH, FRAME_HEIGHT), (255, 255, 255))
        self.assertEqual(choose_overlay_layout(white, "2026-12-23 10:30")[1], "black")
        dark = Image.new("RGB", (FRAME_WIDTH, FRAME_HEIGHT), (0, 0, 0))
        self.assertEqual(choose_overlay_layout(dark, "2026-12-23 10:30")[1], "white")

        # 右下、右上、左下放高噪声/复杂纹理，左上保持干净纯白 → 自动选择左上角 + 黑字
        busy = white.copy()
        pattern = np.indices((FRAME_HEIGHT, FRAME_WIDTH)).sum(axis=0) % 2 * 255
        checker = Image.fromarray(np.stack([pattern] * 3, axis=-1).astype(np.uint8), "RGB")
        busy.paste(checker.crop((400, 0, 800, 480)), (400, 0))
        busy.paste(checker.crop((0, 240, 400, 480)), (0, 240))
        position, color = choose_overlay_layout(busy, "2026-12-23 10:30")
        self.assertEqual(position, "top-left")
        self.assertEqual(color, "black")

    def test_auto_position_avoids_colored_subject(self):
        white = Image.new("RGB", (FRAME_WIDTH, FRAME_HEIGHT), (255, 255, 255))
        subject = white.copy()
        # 右下角有高饱和红色主体（带边缘），自动布局应避开它
        ImageDraw.Draw(subject).rectangle((540, 400, 790, 470), fill=(230, 20, 20))
        position, color = choose_overlay_layout(subject, "2026-12-23 10:30")
        self.assertNotEqual(position, "bottom-right")
        self.assertEqual(color, "black")

    def test_custom_position_and_auto_color(self):
        white = Image.new("RGB", (FRAME_WIDTH, FRAME_HEIGHT), (255, 255, 255))
        self.assertEqual(
            choose_overlay_layout(white, "2026-12-23 10:30", "top-left"), ("top-left", "black")
        )
        dark = Image.new("RGB", (FRAME_WIDTH, FRAME_HEIGHT), (0, 0, 0))
        self.assertEqual(
            choose_overlay_layout(dark, "2026-12-23 10:30", "bottom-left"),
            ("bottom-left", "white"),
        )

    def test_overlay_render_and_cache_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "exif.jpg"
            self._save_with_exif(path)
            base = render_image(path, RenderParams())
            with_overlay = render_image(path, RenderParams(), OverlayOptions(True))
            self.assertEqual(base.size, (FRAME_WIDTH, FRAME_HEIGHT))
            self.assertEqual(used_colors(with_overlay), {WHITE, (0, 0, 0)})
            diff = ImageChops.difference(base, with_overlay).convert("L")
            self.assertIsNotNone(diff.getbbox())
            ys, xs = np.where(np.asarray(diff) > 0)
            # 纯白画面四角评分相同，按候选顺序默认选右下角
            self.assertGreater(xs.min(), FRAME_WIDTH // 2)
            self.assertGreater(ys.min(), FRAME_HEIGHT // 2)

            self.assertNotEqual(
                cache_key("abc", RenderParams(), overlay=OverlayOptions(True)),
                cache_key("abc", RenderParams()),
            )
            self.assertNotEqual(
                cache_key("abc", RenderParams(), overlay=OverlayOptions(True)),
                cache_key("abc", RenderParams(), overlay=OverlayOptions(False)),
            )
            self.assertNotEqual(
                cache_key("abc", RenderParams(), overlay=OverlayOptions(True, "auto")),
                cache_key("abc", RenderParams(), overlay=OverlayOptions(True, "top-left")),
            )
            self.assertNotEqual(
                cache_key("abc", RenderParams(), overlay=OverlayOptions(True, "auto", False)),
                cache_key("abc", RenderParams(), overlay=OverlayOptions(True, "auto", True)),
            )
            # 选择不展示时与未开启水印使用同一无叠加缓存
            none_overlay = render_image(path, RenderParams(), OverlayOptions(True, "none"))
            diff_none = ImageChops.difference(base, none_overlay).convert("L")
            self.assertIsNone(diff_none.getbbox())
            self.assertEqual(
                cache_key("abc", RenderParams(), overlay=OverlayOptions(True, "none")),
                cache_key("abc", RenderParams()),
            )

    def test_manual_time_fallback_and_cache_key(self):
        self.assertEqual(normalize_manual_time("2026-01-02T03:04"), "2026-01-02 03:04")
        self.assertEqual(normalize_manual_time("2026-01-02 03:04:05"), "2026-01-02 03:04")
        self.assertEqual(normalize_manual_time("2026-01-02"), "2026-01-02")
        self.assertEqual(normalize_manual_time("bad"), "")
        self.assertEqual(
            format_watermark_text("2026-12-23 10:30", "YYYY-MM-DD HH:mm"),
            "2026-12-23 10:30",
        )
        self.assertEqual(
            format_watermark_text("2026-12-23 10:30", "YYYY年MM月DD日"),
            "2026年12月23日",
        )
        self.assertEqual(
            format_watermark_text("2026-12-23 10:30", "YYYY/MM/DD HH:mm"),
            "2026/12/23 10:30",
        )
        self.assertEqual(
            format_watermark_text("2026-12-23", "YYYY.MM.DD HH:mm"),
            "2026.12.23",
        )
        self.assertEqual(
            format_watermark_text("2026-12-23 10:30", "YYYY.MM.DD"),
            "2026.12.23",
        )
        self.assertEqual(normalize_date_format("bad"), "YYYY-MM-DD HH:mm")
        with tempfile.TemporaryDirectory() as tmp:
            plain = Path(tmp) / "plain.jpg"
            Image.new("RGB", (800, 480), (255, 255, 255)).save(plain, format="JPEG")
            manual = render_image(
                plain, RenderParams(), OverlayOptions(True, manual_time="2026-01-02T03:04")
            )
            self.assertEqual(used_colors(manual), {WHITE, (0, 0, 0)})
            date_only = render_image(
                plain,
                RenderParams(),
                OverlayOptions(
                    True, manual_time="2026-01-02", date_format="YYYY年MM月DD日"
                ),
            )
            self.assertEqual(used_colors(date_only), {WHITE, (0, 0, 0)})
            self.assertNotEqual(
                cache_key("abc", RenderParams(), overlay=OverlayOptions(True)),
                cache_key(
                    "abc",
                    RenderParams(),
                    overlay=OverlayOptions(True, date_format="YYYY年MM月DD日"),
                ),
            )
            self.assertNotEqual(
                cache_key("abc", RenderParams(), overlay=OverlayOptions(True)),
                cache_key(
                    "abc", RenderParams(), overlay=OverlayOptions(True, manual_time="2026-01-02 03:04")
                ),
            )
            self.assertNotEqual(
                cache_key(
                    "abc", RenderParams(), overlay=OverlayOptions(True, manual_time="2026-01-02 03:04")
                ),
                cache_key(
                    "abc", RenderParams(), overlay=OverlayOptions(True, manual_time="2026-05-06 07:08")
                ),
            )
            # 有 EXIF 时仍优先使用 EXIF 拍摄时间，手动时间不覆盖
            with_exif = Path(tmp) / "exif.jpg"
            self._save_with_exif(with_exif)
            exif_only = render_image(with_exif, RenderParams(), OverlayOptions(True))
            both = render_image(
                with_exif,
                RenderParams(),
                OverlayOptions(True, manual_time="2020-01-01 00:00"),
            )
            diff = ImageChops.difference(exif_only, both).convert("L")
            self.assertIsNone(diff.getbbox())

    def test_vertical_overlay_keeps_text_horizontal_in_view(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "exif.jpg"
            self._save_with_exif(path)
            base = render_image(path, RenderParams())
            vertical = render_image(
                path, RenderParams(), OverlayOptions(True, "bottom-right", True)
            )
            # 竖放观看方向 = 画布逆时针旋转 90°（480×800）；文字应在观看方向的右下角水平显示
            diff_view = ImageChops.difference(
                base.rotate(90, expand=True), vertical.rotate(90, expand=True)
            ).convert("L")
            self.assertIsNotNone(diff_view.getbbox())
            ys, xs = np.where(np.asarray(diff_view) > 0)
            self.assertEqual(vertical.rotate(90, expand=True).size, (FRAME_HEIGHT, FRAME_WIDTH))
            self.assertGreater(xs.min(), FRAME_HEIGHT // 2)
            self.assertGreater(ys.min(), FRAME_WIDTH // 2)
            # 文字在画布坐标中已旋转 90°：差异区域应是竖向细长（高度明显大于宽度）
            diff_canvas = np.asarray(
                ImageChops.difference(base, vertical).convert("L")
            )
            cys, cxs = np.where(diff_canvas > 0)
            self.assertGreater(cys.max() - cys.min(), cxs.max() - cxs.min())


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
