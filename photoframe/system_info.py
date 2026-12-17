"""设备状态读取：电量计（INA219）、系统运行时长、SD 卡剩余空间。

只做只读探测；任何硬件/依赖缺失都返回 None，由调用方显示 N/A 并记日志（FR-9）。
"""

from __future__ import annotations

import logging
import shutil
import time
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

# INA219 寄存器
_REG_CONFIG = 0x00
_REG_SHUNT_VOLTAGE = 0x01
_REG_BUS_VOLTAGE = 0x02

# 假定采样电阻 0.1Ω（常见 INA219 模块 R100），仅用于估算电流方向
_SHUNT_OHMS = 0.1


@dataclass(frozen=True)
class BatteryStatus:
    voltage: float  # 电池/母线电压（V）
    current_ma: float | None  # 估算电流（mA），正值为流入电池方向
    charging: bool | None  # 按电流方向推断的充电状态
    address: int


def _parse_address(value: str | int) -> int:
    if isinstance(value, int):
        return value
    text = str(value).strip().lower()
    return int(text, 16) if text.startswith("0x") else int(text)


def read_battery(address: str | int = "0x43", bus: int = 1) -> BatteryStatus | None:
    """读取 INA219；依赖 smbus2，失败返回 None（不抛异常）。"""
    try:
        addr = _parse_address(address)
    except ValueError:
        logger.warning("ina219_address 配置非法: %r", address)
        return None
    try:
        from smbus2 import SMBus  # type: ignore[import-not-found]
    except ImportError:
        logger.warning("未安装 smbus2，无法读取 INA219 电量计")
        return None

    try:
        with SMBus(bus) as smb:
            bus_raw = smb.read_word_data(addr, _REG_BUS_VOLTAGE)
            shunt_raw = smb.read_word_data(addr, _REG_SHUNT_VOLTAGE)
    except Exception as exc:  # noqa: BLE001 - I2C 异常统一降级
        logger.warning("读取 INA219（0x%02x）失败: %s", addr, exc)
        return None

    # SMBus read_word_data 返回小端 16 位；INA219 寄存器为大端，需交换字节
    bus_reg = ((bus_raw & 0xFF) << 8) | (bus_raw >> 8)
    shunt_reg = ((shunt_raw & 0xFF) << 8) | (shunt_raw >> 8)
    if shunt_reg & 0x8000:
        shunt_reg -= 0x10000
    voltage = (bus_reg >> 3) * 0.004
    shunt_v = shunt_reg * 10e-6
    current_ma = shunt_v / _SHUNT_OHMS * 1000.0
    charging: bool | None
    if current_ma > 20:
        charging = True
    elif current_ma < -20:
        charging = False
    else:
        charging = None
    return BatteryStatus(
        voltage=round(voltage, 2),
        current_ma=round(current_ma, 1),
        charging=charging,
        address=addr,
    )


def uptime_seconds() -> float | None:
    """读取 /proc/uptime 得到系统运行时长（秒）；非 Linux 返回 None。"""
    try:
        text = Path("/proc/uptime").read_text(encoding="utf-8").split()[0]
        return float(text)
    except (OSError, ValueError, IndexError):
        return None


def format_duration(seconds: float | None) -> str:
    if seconds is None:
        return "N/A"
    total = int(max(0, seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return f"{days} 天 {hours} 小时 {minutes} 分"
    if hours:
        return f"{hours} 小时 {minutes} 分"
    return f"{minutes} 分"


def disk_status(root: str | Path) -> dict[str, float] | None:
    """返回根目录所在分区的总容量/已用/剩余（GB）。"""
    try:
        usage = shutil.disk_usage(str(root))
    except OSError as exc:
        logger.warning("读取磁盘空间失败: %s", exc)
        return None
    return {
        "total_gb": round(usage.total / 1024**3, 2),
        "used_gb": round(usage.used / 1024**3, 2),
        "free_gb": round(usage.free / 1024**3, 2),
        "percent": round(usage.used * 100.0 / usage.total, 1) if usage.total else 0.0,
    }


def now_monotonic() -> float:  # pragma: no cover - 仅用于测试替换
    return time.monotonic()
