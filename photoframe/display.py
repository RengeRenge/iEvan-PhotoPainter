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

    驱动为 vendor 的微雪官方实现（`photoframe/epd/`，保持原样不改动）；
    官方例程默认 PWR=GPIO18，本板 PhotoPainter B 为 GPIO27，因此在此于运行时纠正引脚。
    """

    def __init__(self, pwr_pin: int = 27) -> None:
        from .epd import epd7in3e  # 延迟导入：PC 上无硬件时也能导入本模块

        self._epd7in3e = epd7in3e
        self._pwr_pin = pwr_pin
        self._epd: object | None = None
        self._patch_pwr_pin()

    def _patch_pwr_pin(self) -> None:
        import gpiozero

        from .epd import epdconfig

        impl = epdconfig.implementation
        if impl.PWR_PIN == self._pwr_pin:
            return
        try:
            impl.GPIO_PWR_PIN.close()
        except Exception:  # noqa: BLE001 - 旧引脚释放失败不影响主流程
            pass
        impl.PWR_PIN = self._pwr_pin
        impl.GPIO_PWR_PIN = gpiozero.LED(self._pwr_pin)
        logger.info("墨水屏 PWR 引脚由 GPIO18 纠正为 GPIO%d", self._pwr_pin)

    def show(self, bmp_path: Path) -> None:
        bmp_path = Path(bmp_path)
        if not bmp_path.is_file():
            raise FileNotFoundError(f"待显示的 BMP 不存在: {bmp_path}")
        with Image.open(bmp_path) as img:
            frame = img.convert("RGB")
        if self._epd is None:
            self._epd = self._epd7in3e.EPD()
        epd = self._epd
        epd.init()
        try:
            epd.display(epd.getbuffer(frame))
        finally:
            epd.sleep()
        logger.info("墨水屏刷屏完成: %s", bmp_path)


def create_display(mode: str = "sim", *, display_dir: str | Path | None = None) -> Display:
    if mode == "sim":
        if display_dir is None:
            raise ValueError("模拟屏需要 display_dir")
        return SimulationDisplay(display_dir)
    if mode == "epd":
        return EpdDisplay()
    raise ValueError(f"未知的显示模式: {mode!r}（可选 sim / epd）")
