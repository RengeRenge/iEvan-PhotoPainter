"""刷新管线：静音判断 → 同步 → 入库清理 → 选图 → 转码 → 刷屏 → 记录状态。"""

from __future__ import annotations

import logging
import random
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from .config import Paths
from .display import Display, create_display
from .library import ScanReport, scan_library
from .lock import FileLock
from .render import (
    RenderError,
    RenderParams,
    enforce_cache_limit,
    get_or_convert,
    render_image,
    validate_bmp,
    write_bmp,
)
from .sample import generate_sample_image
from .schedule import is_quiet, next_refresh_at
from .selector import insert_into_bag, pick_next
from .storage import Database
from .sync import SyncResult, backup_rclone_config, sync_onedrive

logger = logging.getLogger(__name__)


@dataclass
class RefreshResult:
    status: str  # ok | skipped | busy | failed
    message: str = ""
    photo_id: int | None = None
    bmp_path: Path | None = None
    is_default_image: bool = False
    sync: SyncResult | None = None
    scan: ScanReport | None = None
    used_cache: bool | None = None
    duration: float = 0.0
    error: str | None = None


def ensure_default_image(default_path: str | Path) -> Path:
    """确保默认图（空库兜底）存在且为合法 800×480 六色 BMP；缺失/损坏则重新生成。"""
    default_path = Path(default_path)
    if default_path.is_file():
        try:
            validate_bmp(default_path)
            return default_path
        except RenderError as exc:
            logger.warning("默认图非法，将重新生成（%s）: %s", default_path, exc)
    default_path.parent.mkdir(parents=True, exist_ok=True)
    rendered = render_image(generate_sample_image(), RenderParams())
    write_bmp(rendered, default_path)
    logger.info("已生成默认图: %s", default_path)
    return default_path


def next_refresh_time(db: Database, now: datetime | None = None) -> datetime:
    """按当前设置计算下一个有效刷新时刻（供后台展示）。"""
    now = now or datetime.now()
    interval = int(db.get_setting("refresh_interval_hours", "4") or "4")
    quiet_start = db.get_setting("quiet_start", "23:00") or "23:00"
    quiet_end = db.get_setting("quiet_end", "07:00") or "07:00"
    return next_refresh_at(now, interval_hours=interval, quiet_start=quiet_start, quiet_end=quiet_end)


def backup_database_safely(db: Database, paths: Paths, now: datetime | None = None) -> None:
    """轻量备份数据库（FR-11），失败只记日志不影响主流程。"""
    try:
        db.backup_database(paths.data_dir / "backups", now=now)
    except Exception as exc:  # noqa: BLE001
        logger.warning("数据库备份失败（忽略）: %s", exc)


def _sync_and_scan(
    db: Database,
    paths: Paths,
    now: datetime,
    *,
    rclone_source: str,
    rclone_bin: str,
    rclone_config: Path | None,
    sync_timeout: int,
    sync_runner: Callable[..., Any] | None,
    backup_config: bool = True,
) -> tuple[SyncResult | None, ScanReport]:
    """执行同步（如已配置）→ 仅同步成功时清理源端已删除照片 → 入库。"""
    sync_result: SyncResult | None = None
    sync_ok = False

    if rclone_source:
        # 同步前备份 rclone.conf（保留最近一份），防止并发/异常写坏授权配置
        if backup_config and rclone_config is not None and Path(rclone_config).is_file():
            backup_rclone_config(rclone_config)
        sync_result = sync_onedrive(
            rclone_source,
            paths.photos_dir,
            rclone_bin=rclone_bin,
            config_path=rclone_config,
            timeout=sync_timeout,
            runner=sync_runner,
        )
        db.set_state("last_sync_at", now.isoformat(timespec="seconds"))
        db.set_state("last_sync_duration", round(sync_result.duration, 2))
        if sync_result.ok:
            sync_ok = True
            db.set_state("last_sync_result", "ok")
            db.set_state("last_sync_error_type", "")
            db.set_state("last_sync_error", "")
            db.set_state("sync_auth_failed", 0)
            logger.info("OneDrive 同步成功，耗时 %.1fs", sync_result.duration)
        else:
            db.set_state("last_sync_result", "failed")
            db.set_state("last_sync_error_type", sync_result.error_type or "other")
            db.set_state("last_sync_error", sync_result.message)
            db.set_state("sync_auth_failed", 1 if sync_result.error_type == "auth" else 0)
            if sync_result.error_type == "auth":
                logger.error(
                    "OneDrive 授权失败（需要在后台重新授权）：%s；使用本地照片继续轮播，不删除本地照片",
                    sync_result.message,
                )
            else:
                logger.error(
                    "OneDrive 同步失败（%s）：%s；使用本地照片继续轮播，不删除本地照片",
                    sync_result.error_type,
                    sync_result.message,
                )
    else:
        logger.warning("未配置 rclone_source，跳过 OneDrive 同步，仅扫描本地照片")

    report = scan_library(
        db,
        paths.photos_dir,
        paths.archive_dir,
        paths.cache_dir,
        cleanup_missing=sync_ok,
        now=now,
    )
    logger.info("照片库扫描完成：%s", report.summary())
    return sync_result, report


def run_sync(
    paths: Paths,
    *,
    rclone_source: str,
    rclone_bin: str = "rclone",
    rclone_config: Path | None = None,
    sync_timeout: int = 300,
    now: datetime | None = None,
    sync_runner: Callable[..., Any] | None = None,
    backup_config: bool = True,
) -> tuple[SyncResult | None, ScanReport | None, str | None]:
    """仅同步 OneDrive 并入库（后台「立即同步」/ CLI sync）。

    返回 (SyncResult, ScanReport, 错误消息)。锁被占用时返回 (None, None, '正在刷新')。
    """
    now = now or datetime.now()
    if not rclone_source:
        raise ValueError("未配置 rclone_source（OneDrive 相册目录，形如 onedrive:Photos/相册）")
    paths.ensure_dirs()
    lock = FileLock(paths.lock_path)
    if not lock.acquire():
        return None, None, "正在刷新"
    try:
        with Database(paths.db_path) as db:
            result, report = _sync_and_scan(
                db,
                paths,
                now,
                rclone_source=rclone_source,
                rclone_bin=rclone_bin,
                rclone_config=rclone_config,
                sync_timeout=sync_timeout,
                sync_runner=sync_runner,
                backup_config=backup_config,
            )
            backup_database_safely(db, paths, now)
            return result, report, None
    finally:
        lock.release()


def run_refresh(
    paths: Paths,
    *,
    force: bool = False,
    trigger: str = "schedule",
    display: Display | None = None,
    display_mode: str = "sim",
    do_sync: bool = True,
    rclone_source: str = "",
    rclone_bin: str = "rclone",
    rclone_config: Path | None = None,
    sync_timeout: int = 300,
    now: datetime | None = None,
    sync_runner: Callable[..., Any] | None = None,
    rng: random.Random | None = None,
    backup_config: bool = True,
) -> RefreshResult:
    """执行一次完整刷新（refresh / next / 后台手动刷新共用的唯一入口）。"""
    now = now or datetime.now()
    started = time.monotonic()
    paths.ensure_dirs()
    lock = FileLock(paths.lock_path)
    if not lock.acquire():
        logger.info("已有刷新任务正在运行，本次请求返回「正在刷新」")
        return RefreshResult(status="busy", message="正在刷新", duration=time.monotonic() - started)
    try:
        with Database(paths.db_path) as db:
            result = _refresh_locked(
                db,
                paths,
                now,
                started,
                force=force,
                trigger=trigger,
                display=display,
                display_mode=display_mode,
                do_sync=do_sync,
                rclone_source=rclone_source,
                rclone_bin=rclone_bin,
                rclone_config=rclone_config,
                sync_timeout=sync_timeout,
                sync_runner=sync_runner,
                rng=rng,
                backup_config=backup_config,
            )
            backup_database_safely(db, paths, now)
            return result
    finally:
        lock.release()


def _refresh_locked(
    db: Database,
    paths: Paths,
    now: datetime,
    started: float,
    *,
    force: bool,
    trigger: str,
    display: Display | None,
    display_mode: str,
    do_sync: bool,
    rclone_source: str,
    rclone_bin: str,
    rclone_config: Path | None,
    sync_timeout: int,
    sync_runner: Callable[..., Any] | None,
    rng: random.Random | None,
    backup_config: bool = True,
) -> RefreshResult:
    now_iso = now.isoformat(timespec="seconds")

    # 1) 静音时段：直接退出，不补刷
    quiet_start = db.get_setting("quiet_start", "23:00") or "23:00"
    quiet_end = db.get_setting("quiet_end", "07:00") or "07:00"
    if not force and is_quiet(now, quiet_start, quiet_end):
        logger.info("静音时段（%s–%s），跳过本次刷新，不补刷", quiet_start, quiet_end)
        return RefreshResult(status="skipped", message="静音时段，跳过", duration=time.monotonic() - started)

    # 2) 同步 + 入库（同步失败不阻塞、不删除）
    sync_result: SyncResult | None = None
    scan_report: ScanReport | None = None
    auto_sync = (db.get_setting("auto_sync", "1") or "1") == "1"
    if do_sync and auto_sync:
        sync_result, scan_report = _sync_and_scan(
            db,
            paths,
            now,
            rclone_source=rclone_source,
            rclone_bin=rclone_bin,
            rclone_config=rclone_config,
            sync_timeout=sync_timeout,
            sync_runner=sync_runner,
            backup_config=backup_config,
        )
    else:
        scan_report = scan_library(
            db,
            paths.photos_dir,
            paths.archive_dir,
            paths.cache_dir,
            cleanup_missing=False,
            now=now,
        )
        logger.info("照片库扫描完成（未同步）：%s", scan_report.summary())

    # 清理后如果当前显示照片已被删除，清空当前图记录（屏幕物理保留旧画面直到下次刷新）
    current_photo_id = db.get_state("current_photo_id")
    if scan_report and current_photo_id in scan_report.removed_ids:
        db.set_state("current_photo_id", None)

    # 新入库照片随机插入当前轮队列（仅在当前轮尚未结束时）
    if scan_report and scan_report.added_ids:
        bag = db.get_state("bag", []) or []
        if bag:
            db.set_state("bag", insert_into_bag(bag, scan_report.added_ids, rng=rng))

    # 3) 选图 + 转码（单张失败自动跳到下一张候选）
    selection_mode = db.get_setting("selection_mode", "shuffle") or "shuffle"
    attempts = max(1, len(db.enabled_photo_ids()))
    chosen_photo: dict[str, Any] | None = None
    bmp_path: Path | None = None
    used_cache: bool | None = None
    last_error: str | None = None

    for _ in range(attempts):
        last_shown_id = db.get_state("last_shown_photo_id")
        bag = db.get_state("bag", []) or []
        enabled_ids = db.enabled_photo_ids()
        selection = pick_next(enabled_ids, bag, last_shown_id, mode=selection_mode, rng=rng)
        if selection.photo_id is None:
            break
        db.set_state("bag", selection.bag)
        db.set_state("last_shown_photo_id", selection.last_shown_id)

        photo = db.get_photo(selection.photo_id)
        if photo is None:
            continue
        params = RenderParams(
            rotation=float(photo["rotation"]),
            zoom=float(photo["zoom"]),
            center_x=float(photo["center_x"]),
            center_y=float(photo["center_y"]),
        )
        archive_file = paths.archive_dir / photo["archive_path"]
        try:
            bmp_path, used_cache = get_or_convert(
                archive_file,
                params,
                cache_dir=paths.cache_dir,
                content_hash=photo["content_hash"],
            )
            validate_bmp(bmp_path)  # 刷屏前校验尺寸/颜色合法性，避免坏图送入驱动
            chosen_photo = photo
            break
        except (RenderError, ValueError, OSError) as exc:
            last_error = f"照片 {photo['rel_path']} 转码失败: {exc}"
            logger.error("%s，尝试下一张候选", last_error)
            db.add_history(
                photo_id=int(photo["id"]),
                shown_at=now_iso,
                trigger=trigger,
                result="failed",
                message=str(exc),
            )
            continue

    # 4) 空库兜底：默认图
    is_default = False
    if chosen_photo is None:
        default_name = Path(db.get_setting("default_image", "default.bmp") or "default.bmp").name
        try:
            bmp_path = ensure_default_image(paths.data_dir / default_name)
            validate_bmp(bmp_path)
        except (RenderError, OSError) as exc:
            message = f"无法生成或读取默认图: {exc}"
            logger.error(message)
            return RefreshResult(
                status="failed",
                message=message,
                error=message,
                sync=sync_result,
                scan=scan_report,
                duration=time.monotonic() - started,
            )
        is_default = True
        logger.info("没有可用照片，显示默认图: %s", bmp_path)

    # 5) 刷屏（失败重试一次）
    try:
        display_obj = display or create_display(display_mode, display_dir=paths.display_dir)
    except (NotImplementedError, ValueError) as exc:
        message = f"无法初始化显示设备: {exc}"
        logger.error(message)
        db.set_state("last_refresh_at", now_iso)
        return RefreshResult(
            status="failed",
            message=message,
            error=message,
            bmp_path=bmp_path,
            photo_id=int(chosen_photo["id"]) if chosen_photo else None,
            is_default_image=is_default,
            sync=sync_result,
            scan=scan_report,
            used_cache=used_cache,
            duration=time.monotonic() - started,
        )

    show_error: str | None = None
    for attempt in range(2):
        try:
            display_obj.show(bmp_path)  # type: ignore[arg-type]
            show_error = None
            break
        except Exception as exc:  # noqa: BLE001 - 驱动异常需兜底并重试
            show_error = str(exc)
            logger.error("刷屏失败（第 %d 次）: %s", attempt + 1, exc)

    db.set_state("last_refresh_at", now_iso)
    photo_id = int(chosen_photo["id"]) if chosen_photo else None

    if show_error is not None:
        db.add_history(
            photo_id=photo_id,
            shown_at=now_iso,
            trigger=trigger,
            result="failed",
            message=f"刷屏失败: {show_error}",
        )
        return RefreshResult(
            status="failed",
            message=f"刷屏失败: {show_error}",
            error=show_error,
            photo_id=photo_id,
            bmp_path=bmp_path,
            is_default_image=is_default,
            sync=sync_result,
            scan=scan_report,
            used_cache=used_cache,
            duration=time.monotonic() - started,
        )

    # 6) 记录状态与历史
    if chosen_photo is not None:
        db.set_state("current_photo_id", photo_id)
        db.record_shown(photo_id, now_iso)  # type: ignore[arg-type]
        message = f"显示 {chosen_photo['rel_path']}"
    else:
        db.set_state("current_photo_id", None)
        message = "显示默认图"
    db.add_history(photo_id=photo_id, shown_at=now_iso, trigger=trigger, result="ok", message=message)

    # 旧缓存定期清理，保留当前图
    keep = {bmp_path} if bmp_path is not None and not is_default else set()
    enforce_cache_limit(paths.cache_dir, keep=keep)

    duration = time.monotonic() - started
    logger.info("刷新完成（%s）: %s，耗时 %.2fs", trigger, message, duration)
    return RefreshResult(
        status="ok",
        message=message,
        photo_id=photo_id,
        bmp_path=bmp_path,
        is_default_image=is_default,
        sync=sync_result,
        scan=scan_report,
        used_cache=used_cache,
        duration=duration,
    )


def run_redisplay(
    paths: Paths,
    *,
    photo_id: int | None = None,
    trigger: str = "redisplay",
    display: Display | None = None,
    display_mode: str = "sim",
    now: datetime | None = None,
) -> RefreshResult:
    """按当前参数重新转码并重刷指定照片（默认当前图）；不改选图队列与展示计数。"""
    now = now or datetime.now()
    started = time.monotonic()
    paths.ensure_dirs()
    lock = FileLock(paths.lock_path)
    if not lock.acquire():
        logger.info("已有刷新任务正在运行，重刷请求返回「正在刷新」")
        return RefreshResult(status="busy", message="正在刷新", duration=time.monotonic() - started)
    try:
        with Database(paths.db_path) as db:
            if photo_id is None:
                current_id = db.get_state("current_photo_id")
                photo_id = int(current_id) if current_id is not None else None
            photo = db.get_photo(photo_id) if photo_id is not None else None
            if photo is None:
                message = "当前没有可重刷的照片"
                logger.warning(message)
                return RefreshResult(status="failed", message=message, error=message, duration=time.monotonic() - started)
            params = RenderParams(
                rotation=float(photo["rotation"]),
                zoom=float(photo["zoom"]),
                center_x=float(photo["center_x"]),
                center_y=float(photo["center_y"]),
            )
            archive_file = paths.archive_dir / photo["archive_path"]
            try:
                bmp_path, used_cache = get_or_convert(
                    archive_file,
                    params,
                    cache_dir=paths.cache_dir,
                    content_hash=photo["content_hash"],
                )
                validate_bmp(bmp_path)
            except (RenderError, ValueError, OSError) as exc:
                message = f"重刷失败：转码错误: {exc}"
                logger.error(message)
                db.add_history(
                    photo_id=int(photo["id"]),
                    shown_at=now.isoformat(timespec="seconds"),
                    trigger=trigger,
                    result="failed",
                    message=str(exc),
                )
                return RefreshResult(status="failed", message=message, error=message, duration=time.monotonic() - started)
            try:
                display_obj = display or create_display(display_mode, display_dir=paths.display_dir)
            except (NotImplementedError, ValueError) as exc:
                message = f"无法初始化显示设备: {exc}"
                logger.error(message)
                return RefreshResult(status="failed", message=message, error=message, duration=time.monotonic() - started)

            show_error: str | None = None
            for attempt in range(2):
                try:
                    display_obj.show(bmp_path)
                    show_error = None
                    break
                except Exception as exc:  # noqa: BLE001
                    show_error = str(exc)
                    logger.error("重刷屏失败（第 %d 次）: %s", attempt + 1, exc)

            now_iso = now.isoformat(timespec="seconds")
            db.set_state("last_refresh_at", now_iso)
            if show_error is not None:
                db.add_history(
                    photo_id=int(photo["id"]),
                    shown_at=now_iso,
                    trigger=trigger,
                    result="failed",
                    message=f"刷屏失败: {show_error}",
                )
                return RefreshResult(
                    status="failed",
                    message=f"刷屏失败: {show_error}",
                    error=show_error,
                    photo_id=int(photo["id"]),
                    bmp_path=bmp_path,
                    used_cache=used_cache,
                    duration=time.monotonic() - started,
                )
            db.set_state("current_photo_id", int(photo["id"]))
            db.add_history(
                photo_id=int(photo["id"]),
                shown_at=now_iso,
                trigger=trigger,
                result="ok",
                message=f"重刷 {photo['rel_path']}",
            )
            enforce_cache_limit(paths.cache_dir, keep={bmp_path})
            duration = time.monotonic() - started
            logger.info("重刷完成（%s）: %s，耗时 %.2fs", trigger, photo["rel_path"], duration)
            return RefreshResult(
                status="ok",
                message=f"显示 {photo['rel_path']}",
                photo_id=int(photo["id"]),
                bmp_path=bmp_path,
                used_cache=used_cache,
                duration=duration,
            )
    finally:
        lock.release()
