"""OneDrive 运行配置与照片设置备份/恢复（容灾：SD 卡损坏重刷后自动恢复）。

备份文件保存在 OneDrive 相册目录根下 `ievan-backup.json`（与照片同目录，但不属于图片，
rclone 同步过滤规则不会把它同步到 photos/，相册扫描也会忽略）。备份内容：
- 后台设置（刷新间隔、静音时段、选图/摆放模式、暂停、自动同步、默认图名）；
- 管理员用户名与密码哈希；
- WiFi 列表与兜底热点设置；
- config.yaml 中与设备无关的可恢复项（超时、OAuth 应用、INA219 地址）；
- 默认图（压缩后 base64）；
- 全部照片的启用状态与「横放 / 竖放」调整参数（按 rel_path + content_hash 匹配，
  重刷后照片 id 变化也能还原）。
"""

from __future__ import annotations

import base64
import json
import logging
import os
import subprocess
import zlib
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from . import wifi as wifi_mod
from .config import Paths, load_app_config, update_app_config
from .render import (
    RenderError,
    normalize_date_format,
    normalize_manual_time,
    normalize_watermark_position,
    validate_bmp,
)
from .schedule import parse_hhmm
from .storage import Database, normalize_placement_mode
from .sync import (
    DEFAULT_REMOTE,
    default_rclone_config_path,
    install_rclone_config,
    redact,
    summarize_error,
)

logger = logging.getLogger(__name__)

BACKUP_FILENAME = "ievan-backup.json"
BACKUP_FORMAT = "ievan-photoframe-backup"
BACKUP_VERSION = 2
MAX_RCLONE_CONFIG_BYTES = 256 * 1024

BACKUP_SETTING_KEYS: tuple[str, ...] = (
    "refresh_interval_hours",
    "quiet_start",
    "quiet_end",
    "selection_mode",
    "placement_mode",
    "auto_refresh_paused",
    "auto_sync",
    "exif_overlay_enabled",
    "default_image",
)
BACKUP_APP_CONFIG_KEYS: tuple[str, ...] = (
    "sync_timeout",
    "oauth_client_id",
    "oauth_client_secret",
    "oauth_tenant",
    "ina219_address",
    "ina219_bus",
)
# 不备份/不恢复：rclone_source（重刷后由用户重新选择）、rclone_bin/rclone_config（设备路径）、
# display_mode（由部署脚本按硬件写入）；rclone.conf/token 属于 OneDrive 授权凭据，单独维护。
_NOT_FOUND_HINTS: tuple[str, ...] = (
    "not found",
    "doesn't exist",
    "does not exist",
    "no such file",
    "directory not found",
    "object not found",
)


@dataclass
class RestoreReport:
    settings: list[str] = field(default_factory=list)
    admin: bool = False
    photos: int = 0
    configs: int = 0
    wifi: bool = False
    app_config: list[str] = field(default_factory=list)
    rclone_source: bool = False
    rclone_config: bool = False
    default_image: bool = False
    skipped: int = 0

    def summary(self) -> str:
        parts = [
            f"设置 {len(self.settings)} 项",
            f"照片 {self.photos} 张（参数 {self.configs} 组）",
        ]
        if self.admin:
            parts.append("后台账号")
        if self.wifi:
            parts.append("WiFi")
        if self.app_config:
            parts.append(f"配置 {len(self.app_config)} 项")
        if self.rclone_source:
            parts.append("相册目录")
        if self.rclone_config:
            parts.append("rclone 授权")
        if self.default_image:
            parts.append("默认图")
        if self.skipped:
            parts.append(f"跳过 {self.skipped} 项")
        return "，".join(parts)


def remote_backup_path(source: str) -> str:
    """把相册目录 source（如 onedrive:i颖）转成备份文件的 rclone 路径。"""
    source = (source or "").strip()
    if not source:
        raise ValueError("未配置 OneDrive 相册目录")
    if source.endswith(":"):
        return f"{source}{BACKUP_FILENAME}"
    return f"{source.rstrip('/')}/{BACKUP_FILENAME}"


def build_copyto_command(
    src: str,
    dst: str,
    *,
    rclone_bin: str = "rclone",
    config_path: str | Path | None = None,
) -> list[str]:
    cmd = [rclone_bin, "copyto", src, dst]
    if config_path:
        cmd += ["--config", str(config_path)]
    return cmd


def _chmod_600(path: Path) -> None:
    if os.name == "nt":
        return
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def build_backup_payload(db: Database, paths: Paths, *, now: datetime | None = None) -> dict[str, Any]:
    """生成完整备份内容（纯 JSON 可序列化）。"""
    timestamp = (now or datetime.now()).isoformat(timespec="seconds")
    settings = {
        key: db.get_setting(key)
        for key in BACKUP_SETTING_KEYS
        if db.get_setting(key) is not None
    }
    admin = {
        "username": db.get_setting("admin_username") or "",
        "password_hash": db.get_setting("admin_password_hash") or "",
    }
    photos: list[dict[str, Any]] = []
    for photo in db.all_photos():
        configs = db.get_photo_configs(int(photo["id"]))
        photos.append(
            {
                "rel_path": photo["rel_path"],
                "content_hash": photo["content_hash"],
                "enabled": int(photo["enabled"]),
                "watermark_position_horizontal": normalize_watermark_position(
                    photo.get("watermark_position_horizontal") or photo.get("watermark_position")
                ),
                "watermark_position_vertical": normalize_watermark_position(
                    photo.get("watermark_position_vertical") or photo.get("watermark_position")
                ),
                "manual_taken_at": normalize_manual_time(photo.get("manual_taken_at")),
                "date_format": normalize_date_format(photo.get("date_format")),
                "configs": {
                    state: {
                        "rotation": float(cfg["rotation"]),
                        "zoom": float(cfg["zoom"]),
                        "center_x": float(cfg["center_x"]),
                        "center_y": float(cfg["center_y"]),
                    }
                    for state, cfg in configs.items()
                    if state in ("horizontal", "vertical")
                },
            }
        )
    wifi_payload = {
        "networks": [
            {
                "ssid": net["ssid"],
                "password": net.get("password") or "",
                "priority": int(net.get("priority", 10)),
                "hidden": 1 if net.get("hidden") else 0,
            }
            for net in db.list_wifi_networks()
        ],
        "ap": wifi_mod.load_wifi_config(paths)["ap"],
    }
    app_cfg = load_app_config(paths.app_config_file)
    app_config = {
        key: str(getattr(app_cfg, key))
        for key in BACKUP_APP_CONFIG_KEYS
        if getattr(app_cfg, key) not in ("", None)
    }
    rclone_config_text = ""
    rclone_conf_path = app_cfg.rclone_config or default_rclone_config_path()
    try:
        if rclone_conf_path.is_file():
            raw_conf = rclone_conf_path.read_bytes()
            if len(raw_conf) <= MAX_RCLONE_CONFIG_BYTES:
                rclone_config_text = (
                    raw_conf.decode("utf-8", errors="replace")
                    .replace("\r\n", "\n")
                    .replace("\r", "\n")
                )
    except OSError as exc:
        logger.warning("读取 rclone 配置失败，备份中跳过 rclone 配置: %s", exc)
    remote_name = DEFAULT_REMOTE
    if app_cfg.rclone_source and ":" in app_cfg.rclone_source:
        remote_name = app_cfg.rclone_source.split(":", 1)[0].strip() or DEFAULT_REMOTE
    rclone_payload = {
        "source": app_cfg.rclone_source or "",
        "remote": remote_name,
        "config": rclone_config_text,
    }
    payload: dict[str, Any] = {
        "format": BACKUP_FORMAT,
        "version": BACKUP_VERSION,
        "updated_at": timestamp,
        "settings": settings,
        "admin": admin,
        "wifi": wifi_payload,
        "app_config": app_config,
        "rclone": rclone_payload,
        "photos": photos,
    }
    default_name = Path(db.get_setting("default_image", "default.bmp") or "default.bmp").name
    default_file = paths.data_dir / default_name
    if default_file.is_file():
        try:
            raw = default_file.read_bytes()
            payload["default_image"] = {
                "filename": default_name,
                "encoding": "zlib+base64",
                "data": base64.b64encode(zlib.compress(raw, 9)).decode("ascii"),
            }
        except OSError as exc:
            logger.warning("读取默认图失败，备份中跳过默认图: %s", exc)
    return payload


def validate_backup_payload(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("备份内容必须是 JSON 对象")
    if payload.get("format") != BACKUP_FORMAT:
        raise ValueError("备份文件格式不匹配")
    version = payload.get("version")
    if not isinstance(version, int) or version < 1 or version > BACKUP_VERSION:
        raise ValueError(f"备份文件版本不支持: {version!r}")
    return payload


def backup_signature(payload: dict[str, Any]) -> str:
    """比较备份内容是否变化时忽略时间戳字段。"""
    stripped = {k: v for k, v in payload.items() if k != "updated_at"}
    return json.dumps(stripped, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _valid_hhmm(value: Any) -> str | None:
    try:
        parse_hhmm(str(value))
    except ValueError:
        return None
    return str(value).strip()


def _apply_settings(db: Database, settings: Any, report: RestoreReport) -> None:
    if not isinstance(settings, dict):
        return
    for key in BACKUP_SETTING_KEYS:
        if key not in settings:
            continue
        raw = settings[key]
        value: str | None = None
        if key == "refresh_interval_hours":
            try:
                interval = int(str(raw))
                if 1 <= interval <= 24:
                    value = str(interval)
            except (TypeError, ValueError):
                value = None
        elif key in ("quiet_start", "quiet_end"):
            value = _valid_hhmm(raw)
        elif key == "selection_mode":
            mode = str(raw).strip().lower()
            value = mode if mode in ("shuffle", "random") else None
        elif key == "placement_mode":
            value = normalize_placement_mode(str(raw))
        elif key in ("auto_refresh_paused", "auto_sync"):
            value = "1" if str(raw).strip() in ("1", "true", "True", "on") else "0"
        elif key == "default_image":
            name = Path(str(raw or "")).name
            value = name or None
        if value is None:
            report.skipped += 1
            continue
        db.set_setting(key, value)
        report.settings.append(key)


def _apply_photos(db: Database, photos: Any, report: RestoreReport) -> None:
    if not isinstance(photos, list):
        return
    by_rel = {p["rel_path"]: p for p in db.all_photos()}
    by_hash: dict[str, list[dict[str, Any]]] = {}
    for photo in db.all_photos():
        by_hash.setdefault(photo["content_hash"], []).append(photo)
    for entry in photos:
        if not isinstance(entry, dict):
            report.skipped += 1
            continue
        rel_path = str(entry.get("rel_path") or "")
        content_hash = str(entry.get("content_hash") or "")
        photo = by_rel.get(rel_path)
        if photo is not None and content_hash and photo["content_hash"] != content_hash:
            photo = None
        if photo is None and content_hash:
            candidates = by_hash.get(content_hash) or []
            photo = candidates[0] if candidates else None
        if photo is None:
            report.skipped += 1
            continue
        photo_id = int(photo["id"])
        enabled_raw = entry.get("enabled", 1)
        enabled = 1 if str(enabled_raw) in ("1", "true", "True") else 0
        if int(photo["enabled"]) != enabled:
            db.update_photo(photo_id, enabled=enabled)
        for state in ("horizontal", "vertical"):
            key = f"watermark_position_{state}"
            raw_position = entry.get(key)
            if raw_position is None and "watermark_position" in entry:
                raw_position = entry.get("watermark_position")
            if raw_position is not None:
                watermark_position = normalize_watermark_position(raw_position)
                current_position = normalize_watermark_position(
                    photo.get(key) or photo.get("watermark_position")
                )
                if current_position != watermark_position:
                    db.update_photo(photo_id, **{key: watermark_position})
        if "manual_taken_at" in entry:
            manual_taken_at = normalize_manual_time(entry.get("manual_taken_at"))
            if normalize_manual_time(photo.get("manual_taken_at")) != manual_taken_at:
                db.update_photo(photo_id, manual_taken_at=manual_taken_at)
        if "date_format" in entry:
            date_format = normalize_date_format(entry.get("date_format"))
            if normalize_date_format(photo.get("date_format")) != date_format:
                db.update_photo(photo_id, date_format=date_format)
        configs = entry.get("configs")
        if isinstance(configs, dict):
            db.delete_photo_configs(photo_id)
            for state in ("horizontal", "vertical"):
                cfg = configs.get(state)
                if not isinstance(cfg, dict):
                    continue
                try:
                    rotation = float(cfg.get("rotation", 0.0)) % 360.0
                    zoom = float(cfg.get("zoom", 1.0))
                    center_x = float(cfg.get("center_x", 0.5))
                    center_y = float(cfg.get("center_y", 0.5))
                except (TypeError, ValueError):
                    report.skipped += 1
                    continue
                if not (1.0 <= zoom <= 4.0) or not (0.0 <= center_x <= 1.0) or not (0.0 <= center_y <= 1.0):
                    report.skipped += 1
                    continue
                db.set_photo_config(
                    photo_id,
                    state,
                    rotation=round(rotation, 1),
                    zoom=zoom,
                    center_x=center_x,
                    center_y=center_y,
                )
                report.configs += 1
        report.photos += 1


def _apply_wifi(db: Database, paths: Paths, wifi_payload: Any, report: RestoreReport) -> None:
    if not isinstance(wifi_payload, dict):
        return
    raw_networks = wifi_payload.get("networks")
    if not isinstance(raw_networks, list):
        raw_networks = []
    networks: list[dict[str, Any]] = []
    for item in raw_networks:
        if not isinstance(item, dict):
            continue
        ssid = str(item.get("ssid") or "").strip()
        if not ssid:
            continue
        try:
            priority = max(0, min(999, int(item.get("priority", 10))))
        except (TypeError, ValueError):
            priority = 10
        networks.append(
            {
                "ssid": ssid,
                "password": str(item.get("password") or ""),
                "priority": priority,
                "hidden": 1 if item.get("hidden") else 0,
            }
        )
    ap = wifi_payload.get("ap") if isinstance(wifi_payload.get("ap"), dict) else None
    db.replace_wifi_networks(networks)
    wifi_mod.write_wifi_config(paths, db.list_wifi_networks(), ap)
    report.wifi = True


def _apply_app_config(paths: Paths, app_config: Any, report: RestoreReport) -> None:
    if not isinstance(app_config, dict):
        return
    updates: dict[str, str] = {}
    for key in BACKUP_APP_CONFIG_KEYS:
        if key not in app_config:
            continue
        value = str(app_config[key]).strip()
        if not value or any(ch in value for ch in "\n\r\"#"):
            continue
        if key == "sync_timeout":
            try:
                timeout = int(value)
            except ValueError:
                continue
            if not (10 <= timeout <= 7200):
                continue
            value = str(timeout)
        elif key == "ina219_address":
            if not (value.startswith("0x") and len(value) == 4):
                continue
        elif key == "ina219_bus":
            try:
                bus = int(value)
            except ValueError:
                continue
            if not (0 <= bus <= 10):
                continue
            value = str(bus)
        updates[key] = value
    if not updates:
        return
    try:
        update_app_config(paths.app_config_file, updates)
    except (ValueError, OSError) as exc:
        logger.warning("恢复 config.yaml 失败（忽略）: %s", exc)
        return
    report.app_config.extend(sorted(updates))


def _valid_rclone_source(value: Any) -> str | None:
    text = str(value or "").strip()
    if not text or ":" not in text:
        return None
    if any(ch in text for ch in "\n\r\"#"):
        return None
    remote, folder = text.split(":", 1)
    remote = remote.strip()
    if not remote or "\\" in folder:
        return None
    if any(part == ".." for part in folder.split("/")):
        return None
    return f"{remote}:{folder}"


def _apply_rclone(
    paths: Paths,
    rclone_payload: Any,
    report: RestoreReport,
    *,
    restore_rclone: bool,
    current_source: str,
) -> None:
    """恢复 rclone 配置。

    - 从 OneDrive 自动恢复（restore_rclone=False）：绝不写入旧 token/rclone.conf，
      仅在当前未配置相册目录时补写 rclone_source，继续使用当前有效授权；
    - 手动导入备份（restore_rclone=True）：恢复 rclone_source 与 rclone.conf（含 token），
      导入后无需重新授权即可继续同步 OneDrive。
    """
    if not isinstance(rclone_payload, dict):
        return
    source = _valid_rclone_source(rclone_payload.get("source"))
    if restore_rclone:
        if source:
            try:
                update_app_config(paths.app_config_file, {"rclone_source": source})
                report.rclone_source = True
            except (ValueError, OSError) as exc:
                logger.warning("恢复 rclone_source 失败（忽略）: %s", exc)
                report.skipped += 1
        config_text = (
            str(rclone_payload.get("config") or "")
            .replace("\r\n", "\n")
            .replace("\r", "\n")
        )
        if config_text.strip():
            remote = str(rclone_payload.get("remote") or "").strip()
            if not remote and source and ":" in source:
                remote = source.split(":", 1)[0]
            remote = remote or DEFAULT_REMOTE
            try:
                app_cfg = load_app_config(paths.app_config_file)
                target = app_cfg.rclone_config or default_rclone_config_path()
                install_rclone_config(target, config_text, remote=remote)
                report.rclone_config = True
            except (ValueError, OSError) as exc:
                logger.warning("恢复 rclone 配置失败（忽略）: %s", exc)
                report.skipped += 1
    elif source and not current_source:
        try:
            update_app_config(paths.app_config_file, {"rclone_source": source})
            report.rclone_source = True
        except (ValueError, OSError) as exc:
            logger.warning("恢复 rclone_source 失败（忽略）: %s", exc)
            report.skipped += 1


def _apply_default_image(paths: Paths, default_payload: Any, report: RestoreReport) -> None:
    if not isinstance(default_payload, dict):
        return
    filename = Path(str(default_payload.get("filename") or "default.bmp")).name or "default.bmp"
    data = default_payload.get("data")
    if not isinstance(data, str) or not data:
        return
    try:
        raw = zlib.decompress(base64.b64decode(data))
    except Exception:  # noqa: BLE001 - 备份内容损坏时跳过默认图
        report.skipped += 1
        return
    if len(raw) > 5 * 1024 * 1024:
        report.skipped += 1
        return
    target = paths.data_dir / filename
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".restore.tmp")
    try:
        tmp.write_bytes(raw)
        validate_bmp(tmp)
        os.replace(tmp, target)
        report.default_image = True
    except (RenderError, OSError) as exc:
        logger.warning("恢复默认图失败（忽略）: %s", exc)
        report.skipped += 1
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def apply_backup_payload(
    db: Database,
    paths: Paths,
    payload: Any,
    *,
    now: datetime | None = None,
    restore_rclone: bool = False,
) -> RestoreReport:
    """把备份内容应用到当前数据库/配置；照片按 rel_path + content_hash 匹配。

    restore_rclone=False 用于从 OneDrive 自动恢复（忽略备份里的旧 token，不覆盖当前
    rclone.conf）；restore_rclone=True 用于手动导入备份（恢复 rclone.conf 与相册目录）。
    """
    payload = validate_backup_payload(payload)
    report = RestoreReport()
    current_source = load_app_config(paths.app_config_file).rclone_source
    _apply_settings(db, payload.get("settings"), report)
    admin = payload.get("admin")
    if isinstance(admin, dict):
        username = str(admin.get("username") or "").strip()
        password_hash = str(admin.get("password_hash") or "").strip()
        if username and password_hash:
            db.set_setting("admin_username", username)
            db.set_setting("admin_password_hash", password_hash)
            report.admin = True
    _apply_photos(db, payload.get("photos"), report)
    _apply_wifi(db, paths, payload.get("wifi"), report)
    _apply_app_config(paths, payload.get("app_config"), report)
    _apply_rclone(
        paths,
        payload.get("rclone"),
        report,
        restore_rclone=restore_rclone,
        current_source=current_source,
    )
    _apply_default_image(paths, payload.get("default_image"), report)
    return report


def write_backup_file(path: str | Path, payload: dict[str, Any]) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    _chmod_600(tmp)
    os.replace(tmp, path)
    _chmod_600(path)
    return path


def read_backup_file(path: str | Path) -> dict[str, Any]:
    path = Path(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"备份文件无法读取: {exc}") from exc
    return validate_backup_payload(data)


def _run_copyto(
    src: str,
    dst: str,
    *,
    rclone_bin: str,
    config_path: str | Path | None,
    timeout: int,
    runner: Callable[..., Any] | None,
) -> tuple[int | None, str, str, str | None]:
    """执行 rclone copyto；返回 (returncode, stdout, stderr, 本地错误)。"""
    cmd = build_copyto_command(src, dst, rclone_bin=rclone_bin, config_path=config_path)
    run = runner or subprocess.run
    try:
        proc = run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except FileNotFoundError:
        return None, "", "", f"找不到 rclone 可执行文件: {rclone_bin}"
    except subprocess.TimeoutExpired:
        return None, "", "", f"备份传输超时（超过 {timeout} 秒）"
    except OSError as exc:
        return None, "", "", redact(str(exc))
    return (
        getattr(proc, "returncode", 1),
        getattr(proc, "stdout", "") or "",
        getattr(proc, "stderr", "") or "",
        None,
    )


def fetch_backup(
    source: str,
    paths: Paths,
    *,
    rclone_bin: str = "rclone",
    config_path: str | Path | None = None,
    timeout: int = 120,
    runner: Callable[..., Any] | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """从 OneDrive 相册目录下载备份；返回 (payload, error)。

    远端不存在备份时返回 (None, None)；网络/授权/解析错误返回 (None, error)。
    """
    paths.ensure_dirs()
    remote = remote_backup_path(source)
    tmp = paths.data_dir / "backup-download.json.tmp"
    try:
        tmp.unlink(missing_ok=True)
        returncode, _stdout, stderr, local_error = _run_copyto(
            remote,
            str(tmp),
            rclone_bin=rclone_bin,
            config_path=config_path,
            timeout=timeout,
            runner=runner,
        )
        if local_error:
            return None, local_error
        if returncode != 0:
            detail = (stderr or "").lower()
            if returncode in (3, 4) or any(hint in detail for hint in _NOT_FOUND_HINTS):
                return None, None
            return None, summarize_error(stderr) or f"rclone 退出码 {returncode}"
        if not tmp.is_file():
            return None, None
        try:
            return read_backup_file(tmp), None
        except ValueError as exc:
            return None, str(exc)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def upload_backup(
    source: str,
    payload: dict[str, Any],
    paths: Paths,
    *,
    rclone_bin: str = "rclone",
    config_path: str | Path | None = None,
    timeout: int = 120,
    runner: Callable[..., Any] | None = None,
) -> tuple[bool, str]:
    """把备份内容上传到 OneDrive 相册目录根下 ievan-backup.json。"""
    paths.ensure_dirs()
    remote = remote_backup_path(source)
    tmp = paths.data_dir / "backup-upload.json.tmp"
    try:
        write_backup_file(tmp, payload)
        returncode, _stdout, stderr, local_error = _run_copyto(
            str(tmp),
            remote,
            rclone_bin=rclone_bin,
            config_path=config_path,
            timeout=timeout,
            runner=runner,
        )
        if local_error:
            return False, local_error
        if returncode != 0:
            return False, summarize_error(stderr) or f"rclone 退出码 {returncode}"
        return True, ""
    except OSError as exc:
        return False, f"写入本地备份临时文件失败: {exc}"
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
