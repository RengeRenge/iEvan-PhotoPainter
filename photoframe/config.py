"""全局常量、目录路径与配置读取。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

FRAME_WIDTH = 800
FRAME_HEIGHT = 480

# 转码算法版本号：调色板/抖动/裁剪算法变更时递增，使旧缓存自动失效
RENDER_VERSION = 1

# 允许的图片扩展名
IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".heic", ".heif")

# 单文件大小上限（字节）
MAX_IMAGE_BYTES = 50 * 1024 * 1024

# 默认设置项（写入 settings 表的初始值）
DEFAULT_SETTINGS: dict[str, str] = {
    "refresh_interval_hours": "4",
    "quiet_start": "23:00",
    "quiet_end": "07:00",
    "selection_mode": "shuffle",
    "placement_mode": "any",
    "auto_refresh_paused": "0",
    "auto_sync": "1",
    "default_image": "default.bmp",
}


def default_base_dir() -> Path:
    """运行目录根：设备上为 /opt/photoframe；PC 开发默认当前目录下 data/，可用环境变量覆盖。"""
    env = os.environ.get("PHOTOFRAME_HOME")
    if env:
        return Path(env)
    if os.name == "nt":
        return Path.cwd() / "data"
    return Path("/opt/photoframe")


@dataclass(frozen=True)
class Paths:
    """相框运行目录集合（对应 spec §4.4）。"""

    root: Path

    @classmethod
    def from_root(cls, root: str | Path | None = None) -> "Paths":
        return cls(Path(root) if root else default_base_dir())

    @property
    def photos_dir(self) -> Path:
        return self.root / "photos"

    @property
    def archive_dir(self) -> Path:
        return self.root / "archive"

    @property
    def cache_dir(self) -> Path:
        return self.root / "cache"

    @property
    def data_dir(self) -> Path:
        return self.root / "data"

    @property
    def logs_dir(self) -> Path:
        return self.root / "logs"

    @property
    def config_dir(self) -> Path:
        return self.root / "config"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "photoframe.db"

    @property
    def log_file(self) -> Path:
        return self.logs_dir / "photoframe.log"

    @property
    def lock_path(self) -> Path:
        return self.data_dir / "refresh.lock"

    @property
    def display_dir(self) -> Path:
        return self.data_dir / "display"

    @property
    def backups_dir(self) -> Path:
        return self.data_dir / "backups"

    @property
    def thumbs_dir(self) -> Path:
        return self.data_dir / "thumbs"

    @property
    def app_config_file(self) -> Path:
        return self.config_dir / "config.yaml"

    def ensure_dirs(self) -> None:
        for directory in (
            self.photos_dir,
            self.archive_dir,
            self.cache_dir,
            self.data_dir,
            self.logs_dir,
            self.config_dir,
            self.backups_dir,
            self.thumbs_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)


@dataclass(frozen=True)
class AppConfig:
    """config/config.yaml 的配置（平铺 key: value）。"""

    rclone_bin: str = "rclone"
    rclone_source: str = ""  # 形如 onedrive:相册目录
    rclone_config: Path | None = None
    display_mode: str = "sim"  # PC 开发用 sim；实机部署改为 epd
    sync_timeout: int = 300
    # 设备码一键授权的自建 Azure 应用（需与 rclone.conf 中的 client_id/client_secret 一致）
    oauth_client_id: str = ""
    oauth_client_secret: str = ""
    oauth_tenant: str = "common"
    # 电量计 INA219（I²C）：PhotoPainter B 实测地址 0x43（非通用 0x40）
    ina219_address: str = "0x43"
    ina219_bus: int = 1


def load_app_config(path: str | Path) -> AppConfig:
    """读取平铺 YAML 配置；文件不存在时返回默认值。不引入额外 YAML 依赖。"""
    path = Path(path)
    values: dict[str, str] = {}
    if path.is_file():
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.split("#", 1)[0].strip()
            if not line or ":" not in line:
                continue
            key, value = line.split(":", 1)
            values[key.strip()] = value.strip().strip('"').strip("'")

    timeout = 300
    if values.get("sync_timeout"):
        try:
            timeout = int(values["sync_timeout"])
        except ValueError as exc:
            raise ValueError(f"config.yaml 中 sync_timeout 非法: {values['sync_timeout']!r}") from exc

    return AppConfig(
        rclone_bin=values.get("rclone_bin", "rclone") or "rclone",
        rclone_source=values.get("rclone_source", ""),
        rclone_config=Path(values["rclone_config"]) if values.get("rclone_config") else None,
        display_mode=values.get("display_mode", "sim") or "sim",
        sync_timeout=timeout,
        oauth_client_id=values.get("oauth_client_id", ""),
        oauth_client_secret=values.get("oauth_client_secret", ""),
        oauth_tenant=values.get("oauth_tenant", "common") or "common",
        ina219_address=values.get("ina219_address", "0x43") or "0x43",
        ina219_bus=int(values.get("ina219_bus") or 1),
    )


def update_app_config(path: str | Path, updates: dict[str, str]) -> None:
    """更新 config.yaml 中指定键的值，保留其余键、注释与顺序；原子写入。

    仅支持单行平铺 `key: value` 配置；值会写成双引号字符串（拒绝换行与双引号）。
    """
    path = Path(path)
    for key, value in updates.items():
        if not key or any(ch in key for ch in ":#\n\r"):
            raise ValueError(f"config.yaml 键名非法: {key!r}")
        if any(ch in str(value) for ch in "\n\r\"#"):
            raise ValueError(f"config.yaml 键 {key} 的值不能包含换行、双引号或 #")
    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    pending = dict(updates)
    out: list[str] = []
    for raw_line in lines:
        stripped = raw_line.split("#", 1)[0].strip()
        key = stripped.split(":", 1)[0].strip() if ":" in stripped else ""
        if key and key in pending:
            out.append(f'{key}: "{pending.pop(key)}"')
        else:
            out.append(raw_line)
    for key, value in pending.items():
        out.append(f'{key}: "{value}"')
    text = "\n".join(out) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    if os.name != "nt":
        try:
            os.chmod(tmp, 0o600)
        except OSError:  # pragma: no cover
            pass
    os.replace(tmp, path)
    if os.name != "nt":
        try:
            os.chmod(path, 0o600)
        except OSError:  # pragma: no cover
            pass
