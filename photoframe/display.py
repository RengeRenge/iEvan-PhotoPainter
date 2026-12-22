"""刷屏驱动封装：PC 模拟屏（开发用）+ 真实 EPD 驱动封装。"""

from __future__ import annotations

import importlib
import logging
import shutil
from pathlib import Path
from typing import Any, Protocol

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

    驱动延迟到刷屏时才加载，并在每次刷屏后（含异常）显式关闭 gpiozero 设备与 SPI；
    否则常驻的 Web 进程会一直持有 GPIO，导致之后定时任务/CLI 报 `GPIO busy`。
    """

    def __init__(self, pwr_pin: int = 27) -> None:
        self._pwr_pin = pwr_pin
        self._epd7in3e: Any | None = None
        self._epdconfig: Any | None = None
        self._epd: Any | None = None

    def _ensure_loaded(self) -> Any:
        if self._epd is not None:
            return self._epd
        if self._epdconfig is None:
            from .epd import epd7in3e  # 延迟导入：PC 上无硬件时也能导入本模块

            self._epd7in3e = epd7in3e
            from .epd import epdconfig

            self._epdconfig = epdconfig
        else:
            # 上次刷屏后已释放 GPIO，重新执行模块初始化以重新申请引脚与 SPI
            self._epdconfig = importlib.reload(self._epdconfig)
        self._patch_pwr_pin()
        self._epd = self._epd7in3e.EPD()
        return self._epd

    def _patch_pwr_pin(self) -> None:
        import gpiozero

        epdconfig = self._epdconfig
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

    def _release(self) -> None:
        """关闭驱动持有的 SPI 与 gpiozero 引脚，确保本进程空置时不占用 GPIO。"""
        self._epd = None
        epdconfig = getattr(self, "_epdconfig", None)
        impl = getattr(epdconfig, "implementation", None) if epdconfig is not None else None
        if impl is None:
            return
        spi = getattr(impl, "SPI", None)
        if spi is not None:
            try:
                spi.close()
            except Exception:  # noqa: BLE001 - 已关闭时忽略
                pass
        for attr in ("GPIO_RST_PIN", "GPIO_DC_PIN", "GPIO_PWR_PIN", "GPIO_BUSY_PIN"):
            device = getattr(impl, attr, None)
            if device is not None:
                try:
                    device.close()
                except Exception:  # noqa: BLE001
                    pass
        try:
            import gpiozero

            factory = gpiozero.Device.pin_factory
            if factory is not None:
                factory.close()
                gpiozero.Device.pin_factory = None
        except Exception:  # noqa: BLE001 - 关闭 pin factory 失败不影响主流程
            pass

    def close(self) -> None:
        self._release()

    def show(self, bmp_path: Path) -> None:
        bmp_path = Path(bmp_path)
        if not bmp_path.is_file():
            raise FileNotFoundError(f"待显示的 BMP 不存在: {bmp_path}")
        with Image.open(bmp_path) as img:
            frame = img.convert("RGB")
        # 实测横放时墨水屏原生方向与后台预览相差 180°，刷屏前统一旋转 180°，
        # 使实际摆放看到的方向与后台预览/六色预览一致（缓存 BMP 保持用户视角，不改动）
        frame = frame.transpose(Image.Transpose.ROTATE_180)
        epd = self._ensure_loaded()
        try:
            epd.init()
            epd.display(epd.getbuffer(frame))
            logger.info("墨水屏刷屏完成: %s", bmp_path)
        finally:
            try:
                epd.sleep()
            except Exception as exc:  # noqa: BLE001 - 休眠失败仍需释放 GPIO
                logger.warning("墨水屏进入休眠失败: %s", exc)
            self._release()


def create_display(mode: str = "sim", *, display_dir: str | Path | None = None) -> Display:
    if mode == "sim":
        if display_dir is None:
            raise ValueError("模拟屏需要 display_dir")
        return SimulationDisplay(display_dir)
    if mode == "epd":
        return EpdDisplay()
    raise ValueError(f"未知的显示模式: {mode!r}（可选 sim / epd）")
