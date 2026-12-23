"""刷新管线：静音判断 → 同步 → 入库清理 → 选图 → 转码 → 刷屏 → 记录状态。"""

from __future__ import annotations

import logging
import random
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from .backup import (
    BACKUP_FILENAME,
    apply_backup_payload,
    backup_signature,
    build_backup_payload,
    fetch_backup,
    upload_backup,
)
from .config import Paths
from .display import Display, create_display
from .library import ScanReport, scan_library
from .lock import FileLock
from .render import (
    OverlayOptions,
    RenderError,
    RenderParams,
    default_render_params,
    enforce_cache_limit,
    get_or_convert,
    normalize_date_format,
    normalize_manual_time,
    normalize_watermark_position,
    render_image,
    validate_bmp,
    write_bmp,
)
from .sample import generate_sample_image
from .schedule import is_quiet, next_refresh_at, previous_refresh_at
from .selector import insert_into_bag, pick_next
from .storage import (
    Database,
    normalize_placement_mode,
    photo_supports_placement,
    resolve_photo_config,
)
from .sync import SyncResult, backup_rclone_config, sync_onedrive

logger = logging.getLogger(__name__)


@dataclass
class RefreshResult:
    status: str  # ok | skipped | busy | failed | superseded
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


def is_refresh_due(db: Database, now: datetime | None = None) -> bool:
    """判断当前时刻是否已到定时刷新点（按 refresh_interval_hours 网格与 last_refresh_at）。"""
    now = now or datetime.now()
    last_raw = db.get_state("last_refresh_at")
    if not last_raw:
        return True
    try:
        last_at = datetime.fromisoformat(str(last_raw))
    except ValueError:
        return True
    interval = int(db.get_setting("refresh_interval_hours", "4") or "4")
    quiet_start = db.get_setting("quiet_start", "23:00") or "23:00"
    quiet_end = db.get_setting("quiet_end", "07:00") or "07:00"
    try:
        latest_slot = previous_refresh_at(
            now,
            interval_hours=interval,
            quiet_start=quiet_start,
            quiet_end=quiet_end,
        )
    except (ValueError, RuntimeError):
        return True
    return last_at < latest_slot


def photo_render_params(db: Database, photo: dict[str, Any], placement_mode: str | None = None) -> RenderParams:
    """按相框摆放模式取该照片对应状态的配置参数；无配置时使用默认参数。"""
    mode = normalize_placement_mode(placement_mode or db.get_setting("placement_mode", "any"))
    _, config = resolve_photo_config(db.get_photo_configs(int(photo["id"])), mode)
    if config is None:
        return default_render_params(mode)
    return RenderParams(
        rotation=float(config["rotation"]),
        zoom=float(config["zoom"]),
        center_x=float(config["center_x"]),
        center_y=float(config["center_y"]),
    )


def preview_next_photo(db: Database, placement_mode: str | None = None) -> int | None:
    """按当前选图设置预选下一张照片并立即更新 bag / last_shown_photo_id 状态。

    用于切换照片/摆放模式时先同步更新界面上的当前照片，后台刷新再按同一张照片转码刷屏。
    无可用照片时返回 None（由刷新流程走默认图兜底）。
    """
    selection_mode = db.get_setting("selection_mode", "shuffle") or "shuffle"
    mode = normalize_placement_mode(
        placement_mode if placement_mode is not None else db.get_setting("placement_mode", "any")
    )
    last_shown_id = db.get_state("last_shown_photo_id")
    bag = db.get_state("bag", []) or []
    enabled_ids = db.enabled_photo_ids(mode)
    selection = pick_next(enabled_ids, bag, last_shown_id, mode=selection_mode)
    if selection.photo_id is None:
        return None
    db.set_state("bag", selection.bag)
    db.set_state("last_shown_photo_id", selection.last_shown_id)
    return int(selection.photo_id)


def get_overlay_options(
    db: Database,
    *,
    photo: dict[str, Any] | None = None,
    placement_mode: str = "any",
    state: str | None = None,
) -> OverlayOptions:
    """读取 EXIF 时间水印选项：全局开关 + 横放/竖放各自的位置配置（none 为不展示）+ 方向。"""
    enabled = (db.get_setting("exif_overlay_enabled", "0") or "0") == "1"
    if state is None:
        if photo is not None and photo.get("id") is not None:
            state, _cfg = resolve_photo_config(
                db.get_photo_configs(int(photo["id"])), placement_mode
            )
        else:
            state = None
    if state is None:
        vertical = normalize_placement_mode(placement_mode) == "vertical"
    else:
        vertical = state == "vertical"
    raw_position = ""
    manual_time = ""
    date_format = ""
    if photo is not None:
        column = "watermark_position_vertical" if vertical else "watermark_position_horizontal"
        raw_position = photo.get(column) or photo.get("watermark_position") or ""
        manual_time = normalize_manual_time(photo.get("manual_taken_at"))
        date_format = photo.get("date_format") or ""
    position = normalize_watermark_position(raw_position or "auto")
    return OverlayOptions(
        enabled=enabled,
        position=position,
        vertical=vertical,
        manual_time=manual_time,
        date_format=normalize_date_format(date_format),
    )


def backup_database_safely(db: Database, paths: Paths, now: datetime | None = None) -> None:
    """轻量备份数据库（FR-11），失败只记日志不影响主流程。"""
    try:
        db.backup_database(paths.data_dir / "backups", now=now)
    except Exception as exc:  # noqa: BLE001
        logger.warning("数据库备份失败（忽略）: %s", exc)


def _backup_after_sync(
    db: Database,
    paths: Paths,
    now: datetime,
    *,
    rclone_source: str,
    rclone_bin: str,
    rclone_config: Path | None,
    sync_timeout: int,
    sync_runner: Callable[..., Any] | None,
) -> None:
    """同步成功后处理 OneDrive 备份：首次（重刷后）自动恢复，随后按需上传最新配置。"""
    timeout = min(int(sync_timeout), 300) if sync_timeout else 300
    payload, error = fetch_backup(
        rclone_source,
        paths,
        rclone_bin=rclone_bin,
        config_path=rclone_config,
        timeout=timeout,
        runner=sync_runner,
    )
    if error:
        logger.warning("读取 OneDrive 备份失败（跳过本次备份/恢复）：%s", error)
        db.set_state("backup_last_error", error)
        return
    now_iso = now.isoformat(timespec="seconds")
    initialized = bool(db.get_state("backup_initialized", False))
    if not initialized:
        if payload is not None:
            try:
                report = apply_backup_payload(db, paths, payload, now=now)
            except Exception as exc:  # noqa: BLE001 - 备份恢复失败不阻塞同步/刷新
                logger.warning("OneDrive 备份内容无法恢复（忽略）：%s", exc)
                db.set_state("backup_last_error", f"备份内容无效: {exc}")
                return
            summary = report.summary()
            logger.info("已从 OneDrive 备份恢复运行配置与照片设置：%s", summary)
            db.set_state("backup_last_restore_at", now_iso)
            db.set_state("backup_last_restore_summary", summary)
            db.add_audit("backup_restored", summary, at=now_iso)
        db.set_state("backup_initialized", True)
    current = build_backup_payload(db, paths, now=now)
    if payload is not None and backup_signature(payload) == backup_signature(current):
        db.set_state("backup_last_error", "")
        return
    ok, message = upload_backup(
        rclone_source,
        current,
        paths,
        rclone_bin=rclone_bin,
        config_path=rclone_config,
        timeout=timeout,
        runner=sync_runner,
    )
    if ok:
        db.set_state("backup_last_upload_at", now_iso)
        db.set_state("backup_last_error", "")
        logger.info("运行配置与照片设置已备份到 OneDrive（%s）", BACKUP_FILENAME)
    else:
        logger.warning("OneDrive 备份上传失败（忽略）：%s", message)
        db.set_state("backup_last_error", message)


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
    backup_after_sync: bool = True,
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
    if sync_ok and backup_after_sync:
        try:
            _backup_after_sync(
                db,
                paths,
                now,
                rclone_source=rclone_source,
                rclone_bin=rclone_bin,
                rclone_config=rclone_config,
                sync_timeout=sync_timeout,
                sync_runner=sync_runner,
            )
        except Exception as exc:  # noqa: BLE001 - 备份异常不影响主流程
            logger.warning("OneDrive 备份处理异常（忽略）：%s", exc)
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
    backup_after_sync: bool = True,
) -> tuple[SyncResult | None, ScanReport | None, str | None]:
    """仅同步 OneDrive 并入库（后台「立即同步」/ CLI sync）。

    返回 (SyncResult, ScanReport, 错误消息)。锁被占用时返回 (None, None, '正在刷新')。
    backup_after_sync=False 用于手动导入备份流程：避免同步后立刻用未恢复完的配置覆盖云端备份。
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
                backup_after_sync=backup_after_sync,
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
    forced_photo_id: int | None = None,
    is_superseded: Callable[[], bool] | None = None,
) -> RefreshResult:
    """执行一次完整刷新（refresh / next / 后台手动刷新共用的唯一入口）。

    forced_photo_id 不为空时直接展示该照片（不再选图、不改动 bag / last_shown_photo_id），
    用于已通过 preview_next_photo 预选并立即更新当前照片的场景。
    is_superseded 用于统一切换队列：返回 True 表示已有更新请求，跳过刷屏或不覆盖当前照片状态。
    """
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
                forced_photo_id=forced_photo_id,
                is_superseded=is_superseded,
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
    forced_photo_id: int | None = None,
    is_superseded: Callable[[], bool] | None = None,
) -> RefreshResult:
    now_iso = now.isoformat(timespec="seconds")

    # 1) 静音时段：直接退出，不补刷
    quiet_start = db.get_setting("quiet_start", "23:00") or "23:00"
    quiet_end = db.get_setting("quiet_end", "07:00") or "07:00"
    if not force and is_quiet(now, quiet_start, quiet_end):
        logger.info("静音时段（%s–%s），跳过本次刷新，不补刷", quiet_start, quiet_end)
        return RefreshResult(status="skipped", message="静音时段，跳过", duration=time.monotonic() - started)

    # 自动轮播暂停：仅影响定时刷新，手动操作（force=True）不受影响
    if not force and (db.get_setting("auto_refresh_paused", "0") or "0") == "1":
        logger.info("自动轮播已暂停，跳过本次定时刷新")
        return RefreshResult(status="skipped", message="自动轮播已暂停", duration=time.monotonic() - started)

    # 定时触发按刷新间隔判断是否到期（供每小时调度调用；手动刷新不受影响）
    if not force and trigger == "schedule" and not is_refresh_due(db, now):
        logger.info("未到刷新间隔，跳过本次定时刷新")
        return RefreshResult(status="skipped", message="未到刷新间隔，跳过", duration=time.monotonic() - started)

    if is_superseded is not None and is_superseded():
        logger.info("刷新任务已被更新的切换请求取代，跳过")
        return RefreshResult(status="skipped", message="已被更新的切换请求取代", duration=time.monotonic() - started)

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
    placement_mode = normalize_placement_mode(db.get_setting("placement_mode", "any"))
    attempts = max(1, len(db.enabled_photo_ids(placement_mode)))
    chosen_photo: dict[str, Any] | None = None
    bmp_path: Path | None = None
    used_cache: bool | None = None
    last_error: str | None = None

    if forced_photo_id is not None:
        photo = db.get_photo(int(forced_photo_id))
        if (
            photo is not None
            and photo["enabled"]
            and photo_supports_placement(db.get_photo_configs(int(photo["id"])).keys(), placement_mode)
        ):
            params = photo_render_params(db, photo, placement_mode)
            overlay = get_overlay_options(db, photo=photo, placement_mode=placement_mode)
            archive_file = paths.archive_dir / photo["archive_path"]
            try:
                bmp_path, used_cache = get_or_convert(
                    archive_file,
                    params,
                    cache_dir=paths.cache_dir,
                    content_hash=photo["content_hash"],
                    overlay=overlay,
                )
                validate_bmp(bmp_path)
                chosen_photo = photo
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

    for _ in range(attempts if chosen_photo is None else 0):
        last_shown_id = db.get_state("last_shown_photo_id")
        bag = db.get_state("bag", []) or []
        enabled_ids = db.enabled_photo_ids(placement_mode)
        selection = pick_next(enabled_ids, bag, last_shown_id, mode=selection_mode, rng=rng)
        if selection.photo_id is None:
            break
        db.set_state("bag", selection.bag)
        db.set_state("last_shown_photo_id", selection.last_shown_id)

        photo = db.get_photo(selection.photo_id)
        if photo is None:
            continue
        params = photo_render_params(db, photo, placement_mode)
        overlay = get_overlay_options(db, photo=photo, placement_mode=placement_mode)
        archive_file = paths.archive_dir / photo["archive_path"]
        try:
            bmp_path, used_cache = get_or_convert(
                archive_file,
                params,
                cache_dir=paths.cache_dir,
                content_hash=photo["content_hash"],
                overlay=overlay,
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

    if is_superseded is not None and is_superseded():
        logger.info("刷新任务在刷屏前被更新的切换请求取代，跳过刷屏")
        return RefreshResult(
            status="skipped",
            message="已被更新的切换请求取代",
            photo_id=int(chosen_photo["id"]) if chosen_photo else None,
            bmp_path=bmp_path,
            is_default_image=is_default,
            sync=sync_result,
            scan=scan_report,
            used_cache=used_cache,
            duration=time.monotonic() - started,
        )

    # 5) 刷屏（失败重试一次）
    try:
        display_obj = display or create_display(display_mode, display_dir=paths.display_dir)
    except Exception as exc:  # noqa: BLE001 - 含 GPIO busy 等驱动初始化异常
        message = f"无法初始化显示设备: {exc}"
        logger.error(message)
        db.set_state("last_refresh_at", now_iso)
        db.add_history(
            photo_id=int(chosen_photo["id"]) if chosen_photo else None,
            shown_at=now_iso,
            trigger=trigger,
            result="failed",
            message=message,
        )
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
    try:
        for attempt in range(2):
            try:
                display_obj.show(bmp_path)  # type: ignore[arg-type]
                show_error = None
                break
            except Exception as exc:  # noqa: BLE001 - 驱动异常需兜底并重试
                show_error = str(exc)
                logger.error("刷屏失败（第 %d 次）: %s", attempt + 1, exc)
    finally:
        close_display = getattr(display_obj, "close", None)
        if callable(close_display):
            try:
                close_display()
            except Exception as exc:  # noqa: BLE001 - 释放失败不影响结果记录
                logger.warning("释放显示设备失败（忽略）: %s", exc)

    db.set_state("last_refresh_at", now_iso)
    photo_id = int(chosen_photo["id"]) if chosen_photo else None
    if show_error is None:
        db.set_state("displayed_photo_id", photo_id)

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

    if is_superseded is not None and is_superseded():
        message = (
            f"显示 {'默认图' if is_default else chosen_photo['rel_path']}（已被更新的切换请求取代）"
            if chosen_photo is not None or is_default
            else "显示默认图（已被更新的切换请求取代）"
        )
        logger.info("刷新任务刷屏完成但已被更新的切换请求取代，不覆盖当前照片状态")
        db.add_history(photo_id=photo_id, shown_at=now_iso, trigger=trigger, result="superseded", message=message)
        return RefreshResult(
            status="superseded",
            message=message,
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
    is_superseded: Callable[[], bool] | None = None,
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
            if is_superseded is not None and is_superseded():
                logger.info("重刷任务已被更新的切换请求取代，跳过")
                return RefreshResult(status="skipped", message="已被更新的切换请求取代", duration=time.monotonic() - started)
            if photo_id is None:
                current_id = db.get_state("current_photo_id")
                photo_id = int(current_id) if current_id is not None else None
            photo = db.get_photo(photo_id) if photo_id is not None else None
            if photo is None:
                message = "当前没有可重刷的照片"
                logger.warning(message)
                return RefreshResult(status="failed", message=message, error=message, duration=time.monotonic() - started)
            placement_mode = normalize_placement_mode(db.get_setting("placement_mode", "any"))
            params = photo_render_params(db, photo, placement_mode)
            overlay = get_overlay_options(db, photo=photo, placement_mode=placement_mode)
            archive_file = paths.archive_dir / photo["archive_path"]
            try:
                bmp_path, used_cache = get_or_convert(
                    archive_file,
                    params,
                    cache_dir=paths.cache_dir,
                    content_hash=photo["content_hash"],
                    overlay=overlay,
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
            if is_superseded is not None and is_superseded():
                logger.info("重刷任务在刷屏前被更新的切换请求取代，跳过刷屏")
                return RefreshResult(
                    status="skipped",
                    message="已被更新的切换请求取代",
                    photo_id=int(photo["id"]),
                    bmp_path=bmp_path,
                    used_cache=used_cache,
                    duration=time.monotonic() - started,
                )
            try:
                display_obj = display or create_display(display_mode, display_dir=paths.display_dir)
            except Exception as exc:  # noqa: BLE001 - 含 GPIO busy 等驱动初始化异常
                message = f"无法初始化显示设备: {exc}"
                logger.error(message)
                return RefreshResult(status="failed", message=message, error=message, duration=time.monotonic() - started)

            show_error: str | None = None
            try:
                for attempt in range(2):
                    try:
                        display_obj.show(bmp_path)
                        show_error = None
                        break
                    except Exception as exc:  # noqa: BLE001
                        show_error = str(exc)
                        logger.error("重刷屏失败（第 %d 次）: %s", attempt + 1, exc)
            finally:
                close_display = getattr(display_obj, "close", None)
                if callable(close_display):
                    try:
                        close_display()
                    except Exception as exc:  # noqa: BLE001 - 释放失败不影响结果记录
                        logger.warning("释放显示设备失败（忽略）: %s", exc)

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
            db.set_state("displayed_photo_id", int(photo["id"]))
            if is_superseded is not None and is_superseded():
                message = f"重刷 {photo['rel_path']}（已被更新的切换请求取代）"
                logger.info("重刷任务刷屏完成但已被更新的切换请求取代，不覆盖当前照片状态")
                db.add_history(
                    photo_id=int(photo["id"]),
                    shown_at=now_iso,
                    trigger=trigger,
                    result="superseded",
                    message=message,
                )
                return RefreshResult(
                    status="superseded",
                    message=message,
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


@dataclass
class SwitchRequest:
    """统一切换请求：所有会改变屏幕展示的入口都构造该请求交给 DisplaySwitchManager。"""

    kind: str  # photo | next | refresh | redisplay | placement_refresh
    trigger: str
    photo_id: int | None = None
    placement_mode: str | None = None
    display_mode: str = "sim"
    do_sync: bool = False
    rclone_source: str = ""
    rclone_bin: str = "rclone"
    rclone_config: Path | None = None
    sync_timeout: int = 300
    sync_runner: Callable[..., Any] | None = None


@dataclass
class SwitchResult:
    rev: int
    photo_id: int | None
    action: str | None  # refresh | redisplay | None


class DisplaySwitchManager:
    """统一照片切换接口：串行执行展示任务，最新请求覆盖旧排队任务，保证最终一致。

    - submit() 内部先递增版本号并立即更新 current_photo_id（含换下一张/摆放模式换图的预选），
      再把任务放入单 worker 队列；任何入口（切换展示、换下一张、立即刷新、摆放模式切换、
      自动重刷等）都通过它调度，连续调用时旧的排队任务会被新任务覆盖取消；
    - 正在执行的任务通过 is_superseded 回调在刷屏前/写状态前检查版本：过期则跳过刷屏，
      若已刷屏完成则不覆盖 current_photo_id / 展示计数，随后 worker 立即执行最新任务；
    - 刷屏锁被其他进程占用（如定时刷新）时等待并重试最新任务；任务失败且无更新请求时
      把 current_photo_id 回退为最近实际刷屏成功的照片，保证后台与屏幕一致。
    """

    def __init__(self, paths: Paths, executor: Callable[[Callable[[], None]], Any]) -> None:
        self.paths = paths
        self.executor = executor
        self._cond = threading.Condition()
        self._submit_lock = threading.Lock()
        self._pending: tuple[int, SwitchRequest] | None = None
        self._rev = 0
        self._worker_active = False

    def is_superseded(self, rev: int) -> bool:
        with self._cond:
            return rev != self._rev

    def submit(self, request: SwitchRequest) -> SwitchResult:
        with self._submit_lock:
            with self._cond:
                self._rev += 1
                rev = self._rev
            selected_id = request.photo_id
            action: str | None = None
            with Database(self.paths.db_path) as db:
                if request.kind == "photo":
                    selected_id = int(request.photo_id) if request.photo_id is not None else None
                    db.set_state("current_photo_id", selected_id)
                    action = "redisplay"
                elif request.kind == "next":
                    selected_id = preview_next_photo(db)
                    request.photo_id = selected_id
                    db.set_state("current_photo_id", selected_id)
                    action = "refresh"
                elif request.kind == "placement_refresh":
                    mode = normalize_placement_mode(
                        request.placement_mode or db.get_setting("placement_mode", "any")
                    )
                    selected_id = preview_next_photo(db, mode)
                    request.photo_id = selected_id
                    db.set_state("current_photo_id", selected_id)
                    action = "refresh"
                elif request.kind == "redisplay":
                    if selected_id is None:
                        current_id = db.get_state("current_photo_id")
                        try:
                            selected_id = int(current_id) if current_id is not None else None
                        except (TypeError, ValueError):
                            selected_id = None
                        request.photo_id = selected_id
                    action = "redisplay"
                elif request.kind == "refresh":
                    action = "refresh"
                else:
                    raise ValueError(f"未知切换类型: {request.kind}")
            with self._cond:
                self._pending = (rev, request)
                if self._worker_active:
                    self._cond.notify_all()
                    start_worker = False
                else:
                    self._worker_active = True
                    start_worker = True
        if start_worker:
            self.executor(self._run_worker)
        return SwitchResult(rev=rev, photo_id=selected_id, action=action)

    def _execute(self, rev: int, request: SwitchRequest) -> RefreshResult:
        def superseded() -> bool:
            return self.is_superseded(rev)

        if request.kind in ("photo", "redisplay"):
            return run_redisplay(
                self.paths,
                photo_id=request.photo_id,
                trigger=request.trigger,
                display_mode=request.display_mode,
                is_superseded=superseded,
            )
        if request.kind in ("next", "placement_refresh"):
            return run_refresh(
                self.paths,
                force=True,
                trigger=request.trigger,
                display_mode=request.display_mode,
                do_sync=False,
                rclone_source=request.rclone_source,
                rclone_bin=request.rclone_bin,
                rclone_config=request.rclone_config,
                sync_timeout=request.sync_timeout,
                sync_runner=request.sync_runner,
                forced_photo_id=request.photo_id,
                is_superseded=superseded,
            )
        if request.kind == "refresh":
            return run_refresh(
                self.paths,
                force=True,
                trigger=request.trigger,
                display_mode=request.display_mode,
                do_sync=request.do_sync,
                rclone_source=request.rclone_source,
                rclone_bin=request.rclone_bin,
                rclone_config=request.rclone_config,
                sync_timeout=request.sync_timeout,
                sync_runner=request.sync_runner,
                is_superseded=superseded,
            )
        raise ValueError(f"未知切换类型: {request.kind}")

    def _run_worker(self) -> None:
        busy_retries = 0
        while True:
            with self._cond:
                if self._pending is None:
                    self._worker_active = False
                    return
                # 防抖合并：连续切换只保留最新任务
                while True:
                    before = self._pending
                    self._cond.wait(0.3)
                    if self._pending is before:
                        break
                rev, request = self._pending
                self._pending = None
            if self.is_superseded(rev):
                continue
            result: RefreshResult | None = None
            try:
                result = self._execute(rev, request)
            except Exception:  # noqa: BLE001
                logger.exception("统一切换任务执行失败（rev=%s, kind=%s）", rev, request.kind)
            if result is not None and result.status == "busy":
                busy_retries += 1
                if busy_retries >= 120:
                    logger.warning("切换任务等待刷新锁超时，放弃执行")
                    busy_retries = 0
                    continue
                with self._cond:
                    if self._pending is None:
                        self._pending = (rev, request)
                    self._cond.wait(1.0)
                continue
            busy_retries = 0
            if result is not None:
                logger.info(
                    "统一切换任务完成（rev=%s, kind=%s）：%s",
                    rev,
                    request.kind,
                    result.message or result.status,
                )
                if result.status == "failed":
                    # 与 submit 串行，避免失败回退覆盖刚提交的新目标
                    with self._submit_lock:
                        with self._cond:
                            has_pending = self._pending is not None
                            still_current = self._rev == rev
                        if not has_pending and still_current:
                            with Database(self.paths.db_path) as db:
                                sentinel = object()
                                displayed = db.get_state("displayed_photo_id", sentinel)
                                if displayed is not sentinel:
                                    db.set_state("current_photo_id", displayed)
