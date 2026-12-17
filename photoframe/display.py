"""刷屏驱动封装：PC 模拟屏（开发用）+ 真实 EPD 驱动占位（M2 硬件联调接入）。"""

from __future__ import annotations

import logging
import shutil
from pathlib import Path
from typing import Protocol

from PIL import Image

from .render import write_preview_png

logger = logging.getLogger(__name__)


class Display(Protocol):
    def show(self, bmp_path: Path) -> None: ...


class SimulationDisplay:
    """PC 模拟屏：把待刷屏 BMP 与放大预览 PNG 写到 data/display/，不触碰真实硬件。"""

    def __init__(self, out_dir: str | Path):
        self.out_dir = Path(out_dir)

    def show(self, bmp_path: str | Path) -> None:
        bmp_path = Path(bmp_path)
        if not bmp_path.is_file():
            raise FileNotFoundError(f"待显示的 BMP 不存在: {bmp_path}")
        self.out_dir.mkdir(parents=True, exist_ok=True)
        latest = self.out_dir / "latest.bmp"
        shutil.copyfile(bmp_path, latest)
        with Image.open(latest) as img:
            write_preview_png(img.convert("RGB"), self.out_dir / "latest_preview.png", scale=2)
        logger.info("模拟刷屏完成: %s", latest)


class EpdDisplay:
    """真实 7.3 英寸 E6 墨水屏（epd7in3e，PWR=GPIO27）。

    M2 硬件联调时在此接入 vendor 的官方驱动；当前未接入时给出明确错误，
    避免误以为已在真机刷屏。
    """

    def __init__(self) -> None:
        raise NotImplementedError(
            "真实墨水屏驱动尚未接入（需在 M2 硬件联调阶段 vendor 官方 epd7in3e 驱动并适配 PWR=GPIO27）；"
            "PC 上请使用模拟模式 --display sim"
        )

    def show(self, bmp_path: Path) -> None:  # pragma: no cover - 占位
        raise NotImplementedError


def create_display(mode: str = "sim", *, display_dir: str | Path | None = None) -> Display:
    if mode == "sim":
        if display_dir is None:
            raise ValueError("模拟屏需要 display_dir")
        return SimulationDisplay(display_dir)
    if mode == "epd":
        return EpdDisplay()
    raise ValueError(f"未知的显示模式: {mode!r}（可选 sim / epd）")
