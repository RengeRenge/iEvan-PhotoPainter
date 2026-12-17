"""E6（E Ink Spectra 6）六色调色板与官方驱动颜色编码映射。

⚠️ 本文件是 RGB 调色板与驱动颜色编码的唯一来源。
当前 RGB 参考值需在 M2 vendor 官方 epd7in3e 驱动后，用官方六色转换工具
输出样图做回归校验；若官方值不同，只改这里即可。
"""

from __future__ import annotations

from typing import Final

RGB = tuple[int, int, int]

BLACK: Final[RGB] = (0, 0, 0)
WHITE: Final[RGB] = (255, 255, 255)
RED: Final[RGB] = (255, 0, 0)
YELLOW: Final[RGB] = (255, 255, 0)
BLUE: Final[RGB] = (0, 0, 255)
GREEN: Final[RGB] = (0, 255, 0)

# 固定顺序：黑、白、红、黄、蓝、绿（索引 0..5 与 E6_NAMES 一一对应）
E6_COLORS: Final[tuple[RGB, ...]] = (BLACK, WHITE, RED, YELLOW, BLUE, GREEN)
E6_NAMES: Final[tuple[str, ...]] = ("black", "white", "red", "yellow", "blue", "green")
E6_NAMES_ZH: Final[dict[str, str]] = {
    "black": "黑",
    "white": "白",
    "red": "红",
    "yellow": "黄",
    "blue": "蓝",
    "green": "绿",
}

# 官方 waveshare epd7in3e 驱动颜色编码（M2 引入驱动后核对）
E6_DRIVER_CODES: Final[dict[str, int]] = {
    "black": 0x0,
    "white": 0x1,
    "yellow": 0x2,
    "red": 0x3,
    "blue": 0x5,
    "green": 0x6,
}

E6_COLOR_SET: Final[frozenset[RGB]] = frozenset(E6_COLORS)
