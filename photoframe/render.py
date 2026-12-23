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
from datetime import datetime
from pathlib import Path

import numpy as np
from PIL import Image, ImageCms, ImageDraw, ImageFont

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

EXIF_OVERLAY_VERSION = 3
OVERLAY_FONT_SIZE = 20
OVERLAY_REGION_WIDTH = 260
OVERLAY_REGION_HEIGHT = 40
OVERLAY_MARGIN = 16
WATERMARK_POSITIONS = (
    "auto",
    "top-left",
    "top-right",
    "bottom-left",
    "bottom-right",
    "none",
)
WATERMARK_DATE_FORMATS = (
    "YYYY-MM-DD HH:mm",
    "YYYY-MM-DD",
    "YYYY/MM/DD HH:mm",
    "YYYY/MM/DD",
    "YYYY.MM.DD HH:mm",
    "YYYY.MM.DD",
    "YYYY年MM月DD日 HH:mm",
    "YYYY年MM月DD日",
)
DEFAULT_DATE_FORMAT = WATERMARK_DATE_FORMATS[0]


def normalize_watermark_position(value: str | None) -> str:
    """校验水印位置：auto 自动避让主体、none 不展示、其余为自定义角落。"""
    position = (value or "auto").strip().lower()
    return position if position in WATERMARK_POSITIONS else "auto"


def normalize_date_format(value: str | None) -> str:
    """校验水印日期格式，非法或为空时回退默认格式 YYYY-MM-DD HH:mm。"""
    fmt = (value or "").strip()
    return fmt if fmt in WATERMARK_DATE_FORMATS else DEFAULT_DATE_FORMAT


_MANUAL_TIME_FORMATS = (
    "%Y-%m-%dT%H:%M",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d %H:%M:%S",
    "%Y:%m:%d %H:%M",
    "%Y:%m:%d %H:%M:%S",
)
_MANUAL_DATE_FORMATS = ("%Y-%m-%d",)


def normalize_manual_time(value: str | None) -> str:
    """规范化手动输入的拍摄时间或日期：有具体时间返回 YYYY-MM-DD HH:MM，仅日期返回 YYYY-MM-DD；空或非法返回空串。"""
    text = (value or "").strip().replace("\x00", "")
    if not text:
        return ""
    for fmt in _MANUAL_TIME_FORMATS:
        try:
            return datetime.strptime(text, fmt).strftime("%Y-%m-%d %H:%M")
        except ValueError:
            continue
    for fmt in _MANUAL_DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return ""


def format_watermark_text(taken_at: str | None, date_format: str | None = None) -> str:
    """按选择的日期格式生成水印文字；源时间仅有日期时不显示时间部分，格式仅日期时也不显示时间。"""
    canonical = normalize_manual_time(taken_at)
    if not canonical:
        raw = (taken_at or "").strip()
        return raw[:16]
    has_time = len(canonical) > 10
    parsed = datetime.strptime(
        canonical, "%Y-%m-%d %H:%M" if has_time else "%Y-%m-%d"
    )
    fmt = normalize_date_format(date_format)
    if "HH:mm" in fmt:
        if has_time:
            fmt = fmt.replace("HH:mm", f"{parsed.hour:02d}:{parsed.minute:02d}")
        else:
            fmt = fmt.replace(" HH:mm", "").replace("HH:mm", "")
    return (
        fmt.replace("YYYY", f"{parsed.year:04d}")
        .replace("MM", f"{parsed.month:02d}")
        .replace("DD", f"{parsed.day:02d}")
    )


@dataclass(frozen=True)
class OverlayOptions:
    """EXIF 时间水印选项：自动/自定义位置、自动黑白文字、横竖屏文字方向、手动时间与日期格式。"""

    enabled: bool = False
    position: str = "auto"
    vertical: bool = False
    manual_time: str = ""
    date_format: str = DEFAULT_DATE_FORMAT

    def normalized(self) -> "OverlayOptions":
        return OverlayOptions(
            enabled=bool(self.enabled),
            position=normalize_watermark_position(self.position),
            vertical=bool(self.vertical),
            manual_time=normalize_manual_time(self.manual_time),
            date_format=normalize_date_format(self.date_format),
        )

    def cache_token(self) -> str:
        """作为缓存键的一部分；关闭或该照片/状态选择不展示时返回空串。"""
        if not self.enabled:
            return ""
        options = self.normalized()
        if options.position == "none":
            return ""
        orientation = "v" if options.vertical else "h"
        token = f"exif-overlay:{options.position}:{orientation}:v{EXIF_OVERLAY_VERSION}"
        if options.manual_time:
            token += f":manual={options.manual_time}"
        if options.date_format != DEFAULT_DATE_FORMAT:
            token += f":fmt={options.date_format}"
        return token


def default_render_params(state: str | None = None) -> RenderParams:
    """各摆放状态的默认参数：横放/不过滤为 0°，竖放为 90°（配合竖放相框逆时针旋转 90° 使画面正立）。"""
    return RenderParams(rotation=90.0 if state == "vertical" else 0.0)


def cache_key(
    content_hash: str,
    params: RenderParams,
    version: int = RENDER_VERSION,
    overlay: OverlayOptions | None = None,
) -> str:
    """缓存键 = hash(content_hash + 旋转/缩放/裁剪 + 版本号 [+ EXIF 水印选项])。"""
    p = params.normalized()
    raw = (
        f"{content_hash}|{p.rotation:.1f}|{p.zoom:.3f}|"
        f"{p.center_x:.4f}|{p.center_y:.4f}|{version}"
    )
    token = overlay.normalized().cache_token() if overlay is not None else ""
    if token:
        raw += f"|{token}"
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


@dataclass(frozen=True)
class ExifInfo:
    """从照片 EXIF 提取的展示信息（仅拍摄时间）。"""

    taken_at: str | None = None

    def overlay_lines(self) -> list[str]:
        return [self.taken_at] if self.taken_at else []


def _format_exif_datetime(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip().replace("\x00", "")
    if not text:
        return None
    # EXIF 常见格式：YYYY:MM:DD HH:MM:SS
    for fmt in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y:%m:%d %H:%M", "%Y-%m-%d %H:%M"):
        try:
            from datetime import datetime as _dt

            parsed = _dt.strptime(text[:19], fmt)
            return parsed.strftime("%Y-%m-%d %H:%M")
        except ValueError:
            continue
    return text[:16]


def read_exif_info(path: str | Path) -> ExifInfo:
    """读取照片 EXIF 拍摄时间；无 EXIF 或解析失败返回空信息。"""
    path = Path(path)
    if not path.is_file():
        return ExifInfo()
    try:
        with Image.open(path) as raw:
            exif = raw.getexif()
            exif_ifd: dict[int, object] = {}
            try:
                exif_ifd = dict(exif.get_ifd(0x8769))
            except Exception:
                exif_ifd = {}
            taken_raw = (
                exif_ifd.get(0x9003)
                or exif_ifd.get(0x9004)
                or exif.get(0x0132)
            )
            return ExifInfo(taken_at=_format_exif_datetime(taken_raw))
    except Exception as exc:  # 损坏 EXIF 不影响正常渲染
        logger.debug("读取 EXIF 失败（忽略）%s: %s", path.name, exc)
        return ExifInfo()


@functools.lru_cache(maxsize=8)
def _load_overlay_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    ]
    windir = os.environ.get("WINDIR", r"C:\Windows")
    candidates.extend(
        [
            os.path.join(windir, "Fonts", "segoeui.ttf"),
            os.path.join(windir, "Fonts", "arial.ttf"),
        ]
    )
    for candidate in candidates:
        try:
            if Path(candidate).is_file():
                return ImageFont.truetype(candidate, size=size)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # 旧版 Pillow 不支持 size 参数
        return ImageFont.load_default()


def _overlay_candidates(width: int, height: int) -> list[tuple[str, int, int]]:
    box_w, box_h, margin = OVERLAY_REGION_WIDTH, OVERLAY_REGION_HEIGHT, OVERLAY_MARGIN
    return [
        ("bottom-right", width - margin - box_w, height - margin - box_h),
        ("bottom-left", margin, height - margin - box_h),
        ("top-right", width - margin - box_w, margin),
        ("top-left", margin, margin),
    ]


def _candidate_region(
    position: str, width: int, height: int
) -> tuple[int, int, int, int]:
    box_w = min(OVERLAY_REGION_WIDTH, width)
    box_h = min(OVERLAY_REGION_HEIGHT, height)
    if position.endswith("right"):
        x = width - OVERLAY_MARGIN - box_w
    else:
        x = OVERLAY_MARGIN
    if position.startswith("top"):
        y = OVERLAY_MARGIN
    else:
        y = height - OVERLAY_MARGIN - box_h
    x = max(0, min(int(x), width - box_w))
    y = max(0, min(int(y), height - box_h))
    return x, y, box_w, box_h


def _region_metrics(
    luma: np.ndarray, saturation: np.ndarray, x: int, y: int, box_w: int, box_h: int
) -> tuple[float, float, float, float]:
    region = luma[y : y + box_h, x : x + box_w]
    sat_region = saturation[y : y + box_h, x : x + box_w]
    mean = float(region.mean())
    std = float(region.std())
    edge = 0.0
    if region.shape[1] > 1:
        edge += float(np.abs(np.diff(region, axis=1)).mean()) / 255.0
    if region.shape[0] > 1:
        edge += float(np.abs(np.diff(region, axis=0)).mean()) / 255.0
    # 颜色饱和度高的区域通常包含人物/物体主体，需要避免遮挡
    saliency = edge * 0.6 + float(sat_region.mean()) * 0.4
    return mean, std, edge, saliency


def choose_overlay_layout(
    img: Image.Image,
    text: str = "",
    position: str = "auto",
) -> tuple[str, str]:
    """选择水印角落与文字颜色（black/white）。

    position 为 auto 时按画面内容评分：综合对比度、区域均匀度、边缘复杂度与
    颜色/边缘显著性（主体检测），优先避让主体并选择干净、对比明显的角落；
    自定义位置时直接使用所选角落，但文字黑白仍按该区域亮度自动决定。
    """
    rgb = np.asarray(img.convert("RGB"), dtype=np.float32)
    if rgb.ndim != 3 or rgb.shape[2] < 3:
        return "bottom-right", "black"
    height, width = rgb.shape[0], rgb.shape[1]
    luma = 0.299 * rgb[:, :, 0] + 0.587 * rgb[:, :, 1] + 0.114 * rgb[:, :, 2]
    saturation = (rgb.max(axis=2) - rgb.min(axis=2)) / 255.0
    requested = normalize_watermark_position(position)
    if requested == "none":
        requested = "bottom-right"
    if requested != "auto":
        x, y, box_w, box_h = _candidate_region(requested, width, height)
        mean, _std, _edge, _saliency = _region_metrics(luma, saturation, x, y, box_w, box_h)
        return requested, "black" if mean >= 127.5 else "white"
    best_score = -1e9
    best: tuple[str, str] = ("bottom-right", "black")
    for name, raw_x, raw_y in _overlay_candidates(width, height):
        box_w = min(OVERLAY_REGION_WIDTH, width)
        box_h = min(OVERLAY_REGION_HEIGHT, height)
        x = max(0, min(int(raw_x), width - box_w))
        y = max(0, min(int(raw_y), height - box_h))
        mean, std, edge, saliency = _region_metrics(luma, saturation, x, y, box_w, box_h)
        contrast = abs(mean - 127.5) / 127.5
        score = contrast * 1.4 - (std / 127.5) * 1.0 - edge * 1.8 - saliency * 1.5
        if score > best_score:
            best_score = score
            best = (name, "black" if mean >= 127.5 else "white")
    return best


def apply_exif_overlay(
    img: Image.Image,
    source: str | Path,
    overlay: OverlayOptions | None,
) -> Image.Image:
    """叠加拍摄时间；竖放时按观看方向排版。优先使用 EXIF 拍摄时间，无 EXIF 时回退手动填写时间/日期。"""
    if overlay is None or not overlay.enabled:
        return img
    options = overlay.normalized()
    if options.position == "none":
        return img
    exif = read_exif_info(source)
    text = format_watermark_text(exif.taken_at or options.manual_time, options.date_format)
    if not text:
        return img
    base = img.convert("RGB")
    # 竖放预览/相框会把画布逆时针旋转 90° 观看；先转到观看方向排版，再转回画布坐标，
    # 保证文字在实际竖放时保持水平且自动选择的是观看方向的角落。
    working = base.rotate(90, expand=True) if options.vertical else base.copy()
    position, color_name = choose_overlay_layout(working, text, options.position)
    draw = ImageDraw.Draw(working)
    font = _load_overlay_font(OVERLAY_FONT_SIZE)
    width, height = working.size
    x, y, box_w, box_h = _candidate_region(position, width, height)
    text_width = draw.textlength(text, font=font)
    bbox = font.getbbox(text)
    text_height = max(1, bbox[3] - bbox[1])
    if position.endswith("right"):
        text_x = x + box_w - 10 - text_width
    else:
        text_x = x + 10
    text_y = y + (box_h - text_height) / 2.0
    fill = (0, 0, 0) if color_name == "black" else (255, 255, 255)
    draw.text((text_x, text_y - bbox[1]), text, font=font, fill=fill)
    if options.vertical:
        return working.rotate(-90, expand=True)
    return working


def render_image(
    source: str | Path | Image.Image,
    params: RenderParams | None = None,
    overlay: OverlayOptions | None = None,
) -> Image.Image:
    """渲染入口：返回 800×480、仅含 E6 六色的 RGB 图。"""
    params = (params or RenderParams())
    params.validate()
    params = params.normalized()
    source_path = source if isinstance(source, (str, Path)) else None
    img = (
        _to_srgb_rgb(source)
        if isinstance(source, Image.Image)
        else load_image(source, max_side=RENDER_SOURCE_MAX_SIDE)
    )
    cropped = crop_fill(img, params)
    if source_path is not None and overlay is not None and overlay.enabled:
        cropped = apply_exif_overlay(cropped, source_path, overlay)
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
    overlay: OverlayOptions | None = None,
) -> Path:
    """缓存文件名：<content_hash>_<cache_key>.bmp，前缀便于按照片内容清理。"""
    key = cache_key(content_hash, params or RenderParams(), version, overlay)
    return Path(cache_dir) / f"{content_hash}_{key}.bmp"


def get_or_convert(
    archive_file: str | Path,
    params: RenderParams | None = None,
    *,
    cache_dir: str | Path,
    content_hash: str,
    use_cache: bool = True,
    overlay: OverlayOptions | None = None,
) -> tuple[Path, bool]:
    """获取或生成转码缓存 BMP；返回 (缓存文件路径, 是否命中缓存)。

    缓存文件损坏时自动重建；只读原图归档，不修改原图。
    """
    params = (params or RenderParams())
    params.validate()
    params = params.normalized()
    cache_path = cache_file_path(cache_dir, content_hash, params, overlay=overlay)

    if use_cache and cache_path.is_file():
        try:
            validate_bmp(cache_path)
            return cache_path, True
        except RenderError as exc:
            logger.warning("缓存文件损坏，重新生成 %s: %s", cache_path, exc)
            cache_path.unlink(missing_ok=True)

    rendered = render_image(archive_file, params, overlay=overlay)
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
