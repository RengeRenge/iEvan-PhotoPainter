"""内置测试图：没有照片时用于模拟展示六色抖动效果。"""

from __future__ import annotations

import numpy as np
from PIL import Image


def generate_sample_image(width: int = 1280, height: int = 854) -> Image.Image:
    """生成一张含渐变天空、太阳、山、水面的合成测试图（平滑渐变便于观察抖动）。"""
    yy, xx = np.mgrid[0:height, 0:width].astype(np.float64)
    xn = xx / width
    yn = yy / height
    horizon = 0.60

    # 天空：深蓝 → 暖黄渐变
    t = np.clip(yn / horizon, 0.0, 1.0)[..., None]
    top = np.array([24.0, 78.0, 186.0])
    bottom = np.array([255.0, 216.0, 150.0])
    img = top * (1.0 - t) + bottom * t

    # 太阳：中心黄 → 边缘红
    sun_cx, sun_cy, sun_r = 0.70 * width, 0.28 * height, 0.11 * height
    dist = np.sqrt((xx - sun_cx) ** 2 + (yy - sun_cy) ** 2)
    d = dist / sun_r
    mask = np.clip(1.0 - d, 0.0, 1.0)[..., None]
    sun = np.array([235.0, 48.0, 24.0]) * (1.0 - mask) + np.array([255.0, 236.0, 60.0]) * mask
    alpha = np.clip((1.0 - d) * 10.0, 0.0, 1.0)[..., None]
    img = img * (1.0 - alpha) + sun * alpha

    # 远山（蓝绿色）
    ridge1 = horizon - 0.13 * (0.5 + 0.5 * np.sin(xn * 2.0 * np.pi * 1.4 + 0.6))
    m1 = (yn > ridge1[0:1, :]).astype(np.float64)[..., None]
    img = img * (1.0 - m1) + np.array([26.0, 92.0, 112.0]) * m1

    # 近山（绿色）
    ridge2 = horizon - 0.07 * (0.5 + 0.5 * np.sin(xn * 2.0 * np.pi * 2.2 + 2.1))
    m2 = (yn > ridge2[0:1, :]).astype(np.float64)[..., None]
    img = img * (1.0 - m2) + np.array([34.0, 140.0, 62.0]) * m2

    # 水面：蓝色渐变 + 白色波光
    water_mask = (yn > horizon)[..., None]
    wt = np.clip((yn - horizon) / (1.0 - horizon), 0.0, 1.0)[..., None]
    water = np.array([20.0, 96.0, 210.0]) * (1.0 - wt) + np.array([4.0, 34.0, 120.0]) * wt
    shimmer = (np.sin(yy * 0.32 + np.sin(xx * 0.012) * 2.2) > 0.92)[..., None]
    water = np.where(shimmer, np.array([245.0, 248.0, 255.0]), water)
    img = np.where(water_mask, water, img)

    # 前景草地 + 几朵花
    grass_line = 0.86 + 0.02 * np.sin(xn * 2.0 * np.pi * 3.0)
    grass = (yn > grass_line)[..., None]
    img = np.where(grass, np.array([18.0, 78.0, 34.0]), img)

    result = np.clip(img, 0.0, 255.0).astype(np.uint8)
    pil = Image.fromarray(result)
    return pil
