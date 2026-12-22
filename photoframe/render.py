"""图片渲染：解码 + EXIF 方向 + 旋转 + 填充裁剪 + 六色 Floyd–Steinberg 抖动。

处理顺序固定：解码/EXIF → 旋转 → 填充裁剪（zoom/center） → 六色抖动 → 800×480 输出。
所有函数只读原图，绝不写回原文件（非破坏性）。
"""

from __future__ import annotations

import functools
import hashlib
import io
import logging
import math
import os
import struct
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image, ImageCms

from .config import FRAME_HEIGHT, FRAME_WIDTH, RENDER_VERSION
from .palette import E6_COLORS, E6_COLOR_SET, E6_NAMES, E6_NAMES_ZH

try:  # HEIC/HEIF 解码依赖 pillow-heif；未安装时不影响 jpg/png
    import pillow_heif

    pillow_heif.register_heif_opener()
except ImportError:  # pragma: no cover
    pillow_heif = None

logger = logging.getLogger(__name__)


class RenderError(RuntimeError):
    """图片解码或渲染失败。"""


@dataclass(frozen=True)
class RenderParams:
    """单张照片的非破坏性渲染参数。"""

    rotation: float = 0.0  # 顺时针角度 0–359.9
    zoom: float = 1.0  # 1.0–4.0，相对默认填充
    center_x: float = 0.5  # 0.0–1.0
    center_y: float = 0.5  # 0.0–1.0

    def validate(self) -> None:
        if not math.isfinite(self.rotation) or not (0.0 <= self.rotation <= 359.9):
            raise ValueError(f"rotation 必须在 0–359.9 之间，当前为 {self.rotation!r}")
        if not math.isfinite(self.zoom) or not (1.0 <= self.zoom <= 4.0):
            raise ValueError(f"zoom 必须在 1.0–4.0 之间，当前为 {self.zoom!r}")
        for name, value in (("center_x", self.center_x), ("center_y", self.center_y)):
            if not math.isfinite(value) or not (0.0 <= value <= 1.0):
                raise ValueError(f"{name} 必须在 0.0–1.0 之间，当前为 {value!r}")

    def normalized(self) -> "RenderParams":
        """量化到稳定精度，保证缓存键稳定。"""
        rotation = round(self.rotation % 360.0, 1)
        if rotation >= 360.0:
            rotation = 0.0
        return RenderParams(
            rotation=rotation,
            zoom=round(self.zoom, 3),
            center_x=round(self.center_x, 4),
            center_y=round(self.center_y, 4),
        )


RENDER_SOURCE_MAX_SIDE = 2000  # 输出仅 800×480；限制渲染源图最大边，避免 26MP 大图在 512MB 设备上 OOM


def default_render_params(state: str | None = None) -> RenderParams:
    """各摆放状态的默认参数：横放/不过滤为 0°，竖放为 90°（配合竖放相框逆时针旋转 90° 使画面正立）。"""
    return RenderParams(rotation=90.0 if state == "vertical" else 0.0)


def cache_key(content_hash: str, params: RenderParams, version: int = RENDER_VERSION) -> str:
    """缓存键 = hash(content_hash + rotation + zoom + center_x + center_y + 版本号)。"""
    p = params.normalized()
    raw = (
        f"{content_hash}|{p.rotation:.1f}|{p.zoom:.3f}|"
        f"{p.center_x:.4f}|{p.center_y:.4f}|{version}"
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _to_srgb_rgb(img: Image.Image) -> Image.Image:
    """统一转成 sRGB 的 RGB 图；带透明通道的按白底合成，带 ICC 的做色彩空间转换。"""
    icc = img.info.get("icc_profile")
    if img.mode == "P":
        img = img.convert("RGBA" if "transparency" in img.info else "RGB")
    if img.mode in ("RGBA", "LA", "PA"):
        rgba = img.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.getchannel("A"))
        img = bg
    elif img.mode != "RGB":
        img = img.convert("RGB")

    if icc:
        try:
            src = ImageCms.ImageCmsProfile(io.BytesIO(icc))
            dst = ImageCms.createProfile("sRGB")
            img = ImageCms.profileToProfile(img, src, dst, outputMode="RGB")
        except Exception as exc:  # 色彩配置损坏时退回原始 RGB
            logger.warning("ICC 配置转换失败，按 sRGB 处理: %s", exc)
    return img


_EXIF_TRANSPOSE = {
    2: Image.Transpose.FLIP_LEFT_RIGHT,
    3: Image.Transpose.ROTATE_180,
    4: Image.Transpose.FLIP_TOP_BOTTOM,
    5: Image.Transpose.TRANSPOSE,
    6: Image.Transpose.ROTATE_270,
    7: Image.Transpose.TRANSVERSE,
    8: Image.Transpose.ROTATE_90,
}


def _exif_orientation(img: Image.Image) -> int:
    try:
        return int(img.getexif().get(0x0112, 1) or 1)
    except Exception:
        return 1


def image_dimensions(path: str | Path) -> tuple[int, int]:
    """只读文件头获取应用 EXIF 方向后的宽高（不整图解码，避免大图占内存）。"""
    path = Path(path)
    if not path.is_file():
        raise RenderError(f"照片不存在: {path}")
    try:
        with Image.open(path) as raw:
            width, height = raw.size
            orientation = _exif_orientation(raw)
    except Exception as exc:
        raise RenderError(f"无法解码图片 {path.name}: {exc}") from exc
    if orientation in (5, 6, 7, 8):
        width, height = height, width
    return width, height


def load_image(
    path: str | Path, *, max_width: int | None = None, max_side: int | None = None
) -> Image.Image:
    """解码图片并应用 EXIF 方向、统一到 sRGB。只读。

    内存优化：不做多余的整图拷贝（26MP 大图单份 RGB 约 78MB，设备仅 512MB 内存）；
    max_width 给定时（缩略图）或 max_side 给定时（渲染源图）尝试让 JPEG 解码器直接按缩小尺寸解码（draft）。
    """
    path = Path(path)
    if not path.is_file():
        raise RenderError(f"照片不存在: {path}")
    try:
        with Image.open(path) as raw:
            if max_side and max(raw.width, raw.height) > max_side:
                ratio = max_side / max(raw.width, raw.height)
                target = (
                    max(1, int(round(raw.width * ratio))),
                    max(1, int(round(raw.height * ratio))),
                )
                try:
                    raw.draft("RGB", target)
                except Exception:
                    pass  # 非 JPEG（如 PNG/HEIC）不支持 draft，退回整图解码
            elif max_width and raw.width > max_width:
                ratio = max_width / raw.width
                target = (max_width, max(1, int(round(raw.height * ratio))))
                try:
                    raw.draft("RGB", target)
                except Exception:
                    pass  # 非 JPEG（如 PNG/HEIC）不支持 draft，退回整图解码
            raw.load()
            method = _EXIF_TRANSPOSE.get(_exif_orientation(raw))
            img = raw.transpose(method) if method is not None else raw
    except Exception as exc:
        raise RenderError(f"无法解码图片 {path.name}: {exc}") from exc
    return _to_srgb_rgb(img)


def rotate_image(img: Image.Image, rotation: float) -> Image.Image:
    """顺时针旋转 rotation 度，expand 后的空白用白填充（后续填充裁剪会避开）。"""
    r = rotation % 360.0
    if r == 0.0:
        return img
    return img.rotate(
        -r,
        resample=Image.Resampling.BICUBIC,
        expand=True,
        fillcolor=(255, 255, 255),
    )


def crop_fill(img: Image.Image, params: RenderParams | None = None) -> Image.Image:
    """旋转后按“填充（cover）”裁剪到 800×480。

    默认 zoom=1.0、center=(0.5, 0.5)：等比缩放到刚好覆盖画面并居中裁剪。
    任意角度旋转后会自动放大到足以让居中裁剪窗口完全落在图片内容内，避免白边。
    """
    params = (params or RenderParams()).normalized()
    rotation = params.rotation
    theta = math.radians(rotation)
    w, h = img.size
    if w <= 0 or h <= 0:
        raise RenderError("图片尺寸非法")

    rotated = rotate_image(img, rotation)
    wr, hr = rotated.size
    cos_a, sin_a = abs(math.cos(theta)), abs(math.sin(theta))

    # cover 缩放：旋转后外接矩形刚好覆盖 800×480
    s_cover = max(FRAME_WIDTH / wr, FRAME_HEIGHT / hr)
    # 让居中裁剪窗口完全落在旋转后原图内容内的最小缩放（避免 expand 的白色四角）
    s_need = max(
        (FRAME_WIDTH * cos_a + FRAME_HEIGHT * sin_a) / w,
        (FRAME_WIDTH * sin_a + FRAME_HEIGHT * cos_a) / h,
    )
    auto = max(1.0, s_need / s_cover)
    scale = s_cover * auto * params.zoom

    crop_w = min(FRAME_WIDTH / scale, float(wr))
    crop_h = min(FRAME_HEIGHT / scale, float(hr))

    cx = params.center_x * wr
    cy = params.center_y * hr
    left = min(max(cx - crop_w / 2.0, 0.0), wr - crop_w)
    top = min(max(cy - crop_h / 2.0, 0.0), hr - crop_h)

    box = (left, top, left + crop_w, top + crop_h)
    return rotated.resize((FRAME_WIDTH, FRAME_HEIGHT), Image.Resampling.LANCZOS, box=box)


@functools.lru_cache(maxsize=4)
def _build_lut(colors: tuple[tuple[int, int, int], ...]) -> tuple[int, ...]:
    """5 bit/通道最近色查找表（32³），用于加速抖动时的最近色匹配。"""
    pal = np.asarray(colors, dtype=np.float64)
    coords = np.arange(32) * 8 + 4
    r, g, b = np.meshgrid(coords, coords, coords, indexing="ij")
    grid = np.stack([r, g, b], axis=-1).reshape(-1, 3)
    dist = ((grid[:, None, :] - pal[None, :, :]) ** 2).sum(axis=-1)
    return tuple(int(v) for v in dist.argmin(axis=1))


def floyd_steinberg(rgb: np.ndarray, colors: tuple[tuple[int, int, int], ...] = E6_COLORS) -> np.ndarray:
    """Floyd–Steinberg 误差扩散量化，返回 (h, w) 调色板索引数组（蛇形扫描）。"""
    arr = np.asarray(rgb, dtype=np.float64)
    if arr.ndim != 3 or arr.shape[2] != 3:
        raise ValueError(f"floyd_steinberg 需要 (h, w, 3) 图像，收到 {arr.shape}")
    h, w, _ = arr.shape
    pal = np.asarray(colors, dtype=np.float64)
    pr = tuple(float(v) for v in pal[:, 0])
    pg = tuple(float(v) for v in pal[:, 1])
    pb = tuple(float(v) for v in pal[:, 2])
    n_colors = len(colors)
    lut = _build_lut(tuple(colors))

    px = arr.tolist()
    out = np.empty((h, w), dtype=np.uint8)

    for y in range(h):
        row = px[y]
        nxt = px[y + 1] if y + 1 < h else None
        out_row = out[y]
        if y & 1:
            xs = range(w - 1, -1, -1)
            d = -1
        else:
            xs = range(w)
            d = 1
        for x in xs:
            p = row[x]
            r = p[0]
            g = p[1]
            b = p[2]
            # 误差累积可能越界，先夹紧到 [0, 255]
            if r < 0.0:
                r = 0.0
            elif r > 255.0:
                r = 255.0
            if g < 0.0:
                g = 0.0
            elif g > 255.0:
                g = 255.0
            if b < 0.0:
                b = 0.0
            elif b > 255.0:
                b = 255.0

            idx = lut[((int(r) >> 3) << 10) | ((int(g) >> 3) << 5) | (int(b) >> 3)]
            out_row[x] = idx

            er = r - pr[idx]
            eg = g - pg[idx]
            eb = b - pb[idx]

            xr = x + d
            if 0 <= xr < w:
                q = row[xr]
                q[0] += er * 0.4375
                q[1] += eg * 0.4375
                q[2] += eb * 0.4375
            if nxt is not None:
                q = nxt[x]
                q[0] += er * 0.3125
                q[1] += eg * 0.3125
                q[2] += eb * 0.3125
                xl = x - d
                if 0 <= xl < w:
                    q = nxt[xl]
                    q[0] += er * 0.1875
                    q[1] += eg * 0.1875
                    q[2] += eb * 0.1875
                xrr = x + d
                if 0 <= xrr < w:
                    q = nxt[xrr]
                    q[0] += er * 0.0625
                    q[1] += eg * 0.0625
                    q[2] += eb * 0.0625
    return out


def dither_to_e6(img: Image.Image) -> Image.Image:
    """把任意 RGB 图片抖动为仅含 E6 六色的 800×480 RGB 图。"""
    if img.size != (FRAME_WIDTH, FRAME_HEIGHT):
        raise RenderError(f"抖动输入尺寸必须为 {FRAME_WIDTH}×{FRAME_HEIGHT}，当前为 {img.size}")
    if img.mode != "RGB":
        img = img.convert("RGB")
    indices = floyd_steinberg(np.asarray(img))
    pal = np.asarray(E6_COLORS, dtype=np.uint8)
    return Image.fromarray(pal[indices])


def render_image(source: str | Path | Image.Image, params: RenderParams | None = None) -> Image.Image:
    """渲染入口：返回 800×480、仅含 E6 六色的 RGB 图。"""
    params = (params or RenderParams())
    params.validate()
    params = params.normalized()
    img = (
        _to_srgb_rgb(source)
        if isinstance(source, Image.Image)
        else load_image(source, max_side=RENDER_SOURCE_MAX_SIDE)
    )
    cropped = crop_fill(img, params)
    return dither_to_e6(cropped)


def write_bmp(img: Image.Image, path: str | Path) -> Path:
    """保存为 800×480 24-bit BMP（官方 epd7in3e 驱动可直接刷屏）。"""
    if img.size != (FRAME_WIDTH, FRAME_HEIGHT):
        raise RenderError(f"BMP 尺寸必须为 {FRAME_WIDTH}×{FRAME_HEIGHT}，当前为 {img.size}")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    img.convert("RGB").save(path, format="BMP")
    return path


def validate_bmp(path: str | Path) -> dict[str, int]:
    """校验 BMP 尺寸/位深/颜色合法性，返回各颜色像素计数。坏图抛 RenderError。"""
    path = Path(path)
    data = path.read_bytes()
    if len(data) < 54 or data[:2] != b"BM":
        raise RenderError(f"{path.name} 不是合法的 BMP 文件")
    width, height = struct.unpack_from("<ii", data, 18)
    bpp = struct.unpack_from("<H", data, 28)[0]
    compression = struct.unpack_from("<I", data, 30)[0]
    if width != FRAME_WIDTH or abs(height) != FRAME_HEIGHT:
        raise RenderError(f"{path.name} 尺寸非法: {width}×{height}")
    if bpp != 24 or compression != 0:
        raise RenderError(f"{path.name} 必须为未压缩 24-bit BMP（bpp={bpp}, compression={compression}）")

    with Image.open(path) as img:
        rgb = img.convert("RGB")
        colors = rgb.getcolors(maxcolors=FRAME_WIDTH * FRAME_HEIGHT)
    if colors is None:
        raise RenderError(f"{path.name} 颜色数量异常")
    stats: dict[str, int] = {name: 0 for name in E6_NAMES}
    name_by_rgb = dict(zip(E6_COLORS, E6_NAMES))
    for count, rgb_value in colors:
        if rgb_value not in E6_COLOR_SET:
            raise RenderError(f"{path.name} 含非 E6 颜色 {rgb_value}")
        stats[name_by_rgb[rgb_value]] += count
    return stats


def write_preview_png(img: Image.Image, path: str | Path, scale: int = 2) -> Path:
    """输出放大的 PNG 预览（最近邻放大，保持六色像素块清晰）。"""
    if scale < 1:
        raise ValueError("scale 必须 >= 1")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    preview = img if scale == 1 else img.resize(
        (img.width * scale, img.height * scale), Image.Resampling.NEAREST
    )
    preview.save(path, format="PNG")
    return path


def format_color_stats(stats: dict[str, int]) -> str:
    total = sum(stats.values()) or 1
    parts = [
        f"{E6_NAMES_ZH[name]} {stats.get(name, 0) * 100.0 / total:.1f}%"
        for name in E6_NAMES
        if stats.get(name, 0) > 0
    ]
    return " / ".join(parts)


# ---- 转码缓存（FR-3）----

DEFAULT_CACHE_LIMIT = 500


def cache_file_path(
    cache_dir: str | Path,
    content_hash: str,
    params: RenderParams | None = None,
    version: int = RENDER_VERSION,
) -> Path:
    """缓存文件名：<content_hash>_<cache_key>.bmp，前缀便于按照片内容清理。"""
    key = cache_key(content_hash, params or RenderParams(), version)
    return Path(cache_dir) / f"{content_hash}_{key}.bmp"


def get_or_convert(
    archive_file: str | Path,
    params: RenderParams | None = None,
    *,
    cache_dir: str | Path,
    content_hash: str,
    use_cache: bool = True,
) -> tuple[Path, bool]:
    """获取或生成转码缓存 BMP；返回 (缓存文件路径, 是否命中缓存)。

    缓存文件损坏时自动重建；只读原图归档，不修改原图。
    """
    params = (params or RenderParams())
    params.validate()
    params = params.normalized()
    cache_path = cache_file_path(cache_dir, content_hash, params)

    if use_cache and cache_path.is_file():
        try:
            validate_bmp(cache_path)
            return cache_path, True
        except RenderError as exc:
            logger.warning("缓存文件损坏，重新生成 %s: %s", cache_path, exc)
            cache_path.unlink(missing_ok=True)

    rendered = render_image(archive_file, params)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = cache_path.with_name(cache_path.name + f".tmp{os.getpid()}")
    try:
        write_bmp(rendered, tmp_path)
        os.replace(tmp_path, cache_path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
    return cache_path, False


def clear_cache_for(cache_dir: str | Path, content_hash: str) -> list[Path]:
    """删除某张照片（按 content_hash）对应的全部转码缓存。"""
    cache_dir = Path(cache_dir)
    if not cache_dir.is_dir():
        return []
    removed: list[Path] = []
    for path in sorted(cache_dir.glob(f"{content_hash}_*.bmp")):
        try:
            path.unlink()
            removed.append(path)
        except OSError as exc:  # pragma: no cover
            logger.warning("删除缓存失败（%s）: %s", path, exc)
    return removed


def clear_cache(cache_dir: str | Path) -> int:
    """清空全部转码缓存，返回删除数量（缓存随时可重建）。"""
    cache_dir = Path(cache_dir)
    if not cache_dir.is_dir():
        return 0
    count = 0
    for path in cache_dir.glob("*.bmp"):
        try:
            path.unlink()
            count += 1
        except OSError as exc:  # pragma: no cover
            logger.warning("删除缓存失败（%s）: %s", path, exc)
    return count


def enforce_cache_limit(
    cache_dir: str | Path,
    max_files: int = DEFAULT_CACHE_LIMIT,
    keep: set[Path] | None = None,
) -> int:
    """缓存数量超过上限时，按修改时间删除最旧的缓存（保留 keep 中的当前图）。"""
    cache_dir = Path(cache_dir)
    if not cache_dir.is_dir() or max_files < 0:
        return 0
    protected = {Path(p).resolve() for p in (keep or set())}
    files = sorted(
        (p for p in cache_dir.glob("*.bmp")),
        key=lambda p: (p.stat().st_mtime, p.name),
    )
    excess = len(files) - max_files
    if excess <= 0:
        return 0
    removed = 0
    for path in files:
        if removed >= excess:
            break
        if path.resolve() in protected:
            continue
        try:
            path.unlink()
            removed += 1
        except OSError as exc:  # pragma: no cover
            logger.warning("清理旧缓存失败（%s）: %s", path, exc)
    return removed
