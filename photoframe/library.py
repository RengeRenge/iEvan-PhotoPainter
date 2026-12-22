"""照片库：扫描本地 photos/、哈希去重、原图归档（archive/ 只读）、源删除清理。

原则（FR-11）：归档原图只读、内容寻址；只有 OneDrive 端删除且本次同步成功
（cleanup_missing=True）或后台删除已确认从 OneDrive 删除成功（remove_local_photo）
时，才清理本地记录、归档与缓存。
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .config import IMAGE_EXTENSIONS, MAX_IMAGE_BYTES
from .render import RenderError, clear_cache_for, image_dimensions
from .storage import Database

logger = logging.getLogger(__name__)


@dataclass
class ScanReport:
    added_ids: list[int] = field(default_factory=list)
    updated_ids: list[int] = field(default_factory=list)
    removed_ids: list[int] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    archives_deleted: list[str] = field(default_factory=list)
    cache_deleted: list[str] = field(default_factory=list)

    def summary(self) -> str:
        return (
            f"新增 {len(self.added_ids)}，更新 {len(self.updated_ids)}，"
            f"移除 {len(self.removed_ids)}，跳过 {len(self.skipped)}"
        )


def sha256_file(path: str | Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def archive_rel_path(content_hash: str, suffix: str) -> str:
    """归档相对路径：<sha256前2位>/<sha256>.<ext>。"""
    ext = suffix.lower()
    if not ext.startswith("."):
        ext = "." + ext
    return f"{content_hash[:2]}/{content_hash}{ext}"


def _set_readonly(path: Path) -> None:
    if os.name != "nt":
        try:
            os.chmod(path, 0o444)
        except OSError as exc:  # pragma: no cover
            logger.warning("设置归档只读失败（%s）: %s", path, exc)


def archive_original(archive_dir: str | Path, src_path: str | Path, content_hash: str) -> str:
    """把原图原样复制到内容寻址归档位置，返回相对 archive/ 的路径。只新增，不改源文件。"""
    archive_dir = Path(archive_dir)
    src_path = Path(src_path)
    rel = archive_rel_path(content_hash, src_path.suffix)
    dest = archive_dir / rel
    if dest.is_file():
        return rel  # 已归档（内容寻址，天然一致）

    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + f".tmp{os.getpid()}")
    try:
        shutil.copyfile(src_path, tmp)
        os.replace(tmp, dest)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
    _set_readonly(dest)
    return rel


def _is_ignored_rel(rel_path: str) -> bool:
    parts = Path(rel_path).parts
    if any(part.startswith(".") for part in parts):
        return True
    lower = rel_path.lower()
    return lower.endswith(".tmp") or lower.endswith(".part")


def _iter_photo_files(photos_dir: Path) -> list[tuple[str, Path]]:
    """列出 photos/ 下所有非隐藏文件（含暂不支持的扩展名，用于判断“文件是否还在”）。"""
    found: list[tuple[str, Path]] = []
    if not photos_dir.is_dir():
        return found
    for current_root, dir_names, file_names in os.walk(photos_dir):
        dir_names[:] = sorted(d for d in dir_names if not d.startswith("."))
        root_path = Path(current_root)
        for name in sorted(file_names):
            path = root_path / name
            rel = path.relative_to(photos_dir).as_posix()
            if _is_ignored_rel(rel):
                continue
            found.append((rel, path))
    return found


def _cleanup_unreferenced(
    db: Database,
    archive_dir: Path,
    cache_dir: Path | None,
    candidate_hashes: set[str],
    report: ScanReport,
) -> None:
    """对不再被任何照片引用的 content_hash 清理归档与缓存。"""
    for content_hash in sorted(candidate_hashes):
        if not content_hash:
            continue
        if db.count_photos_with_hash(content_hash) > 0:
            continue  # 仍被其他照片引用（重复内容），保留归档
        # 清理归档（按内容寻址路径）
        hash_dir = archive_dir / content_hash[:2]
        if hash_dir.is_dir():
            for archive_file in hash_dir.glob(f"{content_hash}.*"):
                try:
                    if os.name != "nt":
                        os.chmod(archive_file, 0o644)
                    archive_file.unlink()
                except OSError as exc:
                    logger.warning("清理归档失败（%s）: %s", archive_file, exc)
                    continue
                report.archives_deleted.append(str(archive_file))
                logger.info("已清理归档原图: %s", archive_file)
        # 清理转码缓存
        if cache_dir is not None:
            removed = clear_cache_for(cache_dir, content_hash)
            report.cache_deleted.extend(str(p) for p in removed)
            for cache_file in removed:
                logger.info("已清理转码缓存: %s", cache_file)


def scan_library(
    db: Database,
    photos_dir: str | Path,
    archive_dir: str | Path,
    cache_dir: str | Path | None = None,
    *,
    cleanup_missing: bool = False,
    now: datetime | None = None,
    max_bytes: int = MAX_IMAGE_BYTES,
    only_rel: str | None = None,
) -> ScanReport:
    """扫描 photos/ 并入库/归档；仅 cleanup_missing=True（同步成功）时清理源端已删除照片。

    only_rel 用于上传单张照片后的增量入库：只处理该相对路径，不与 cleanup_missing 同用。
    """
    if only_rel is not None and cleanup_missing:
        raise ValueError("only_rel 与 cleanup_missing 不能同时使用")
    photos_dir = Path(photos_dir)
    archive_dir = Path(archive_dir)
    cache_dir_path = Path(cache_dir) if cache_dir is not None else None
    now = now or datetime.now()
    timestamp = now.isoformat(timespec="seconds")
    report = ScanReport()

    if only_rel is not None:
        rel = only_rel.replace("\\", "/")
        target = photos_dir / rel
        disk_files = [(rel, target)] if target.is_file() and not _is_ignored_rel(rel) else []
    else:
        disk_files = _iter_photo_files(photos_dir)
    disk_rel_set = {rel for rel, _ in disk_files}
    orphan_hashes: set[str] = set()

    for rel, path in disk_files:
        suffix = path.suffix.lower()
        if suffix not in IMAGE_EXTENSIONS:
            continue  # 非图片（如 Live Photo 的 .MOV）忽略
        try:
            size = path.stat().st_size
        except OSError as exc:
            report.skipped.append(f"{rel}: 无法读取文件信息（{exc}）")
            logger.warning("跳过无法读取的文件 %s: %s", rel, exc)
            continue
        if size > max_bytes:
            report.skipped.append(f"{rel}: 超过大小上限（{size} 字节）")
            logger.warning("跳过超限照片 %s: %d 字节", rel, size)
            continue

        try:
            content_hash = sha256_file(path)
        except OSError as exc:
            report.skipped.append(f"{rel}: 读取失败（{exc}）")
            logger.warning("读取照片失败 %s: %s", rel, exc)
            continue

        existing = db.get_photo_by_rel_path(rel)
        if existing is not None and existing["content_hash"] == content_hash:
            continue  # 内容未变化

        try:
            width, height = image_dimensions(path)
        except RenderError as exc:
            report.skipped.append(f"{rel}: {exc}")
            logger.warning("跳过无法解码的照片 %s: %s", rel, exc)
            continue

        archive_path = archive_original(archive_dir, path, content_hash)
        file_format = suffix.lstrip(".").lower()

        if existing is not None:
            orphan_hashes.add(existing["content_hash"])
            db.update_photo(
                existing["id"],
                content_hash=content_hash,
                archive_path=archive_path,
                format=file_format,
                width=width,
                height=height,
                enabled=1,
                added_at=timestamp,
            )
            db.delete_photo_configs(existing["id"])
            report.updated_ids.append(int(existing["id"]))
            logger.info("照片内容已更新并重置默认参数: %s", rel)
        else:
            photo_id = db.insert_photo(
                rel_path=rel,
                content_hash=content_hash,
                archive_path=archive_path,
                format=file_format,
                width=width,
                height=height,
                added_at=timestamp,
            )
            report.added_ids.append(photo_id)
            logger.info("入库新照片: %s (id=%d %dx%d)", rel, photo_id, width, height)

    removed_ids: list[int] = []
    if cleanup_missing:
        for photo in db.all_photos():
            if photo["rel_path"] not in disk_rel_set:
                removed_ids.append(int(photo["id"]))
                orphan_hashes.add(photo["content_hash"])
        if removed_ids:
            db.delete_photos(removed_ids)
            report.removed_ids.extend(removed_ids)
            logger.info("同步成功，已清理源端删除的照片: %s", removed_ids)
    elif orphan_hashes:
        # 同名内容更新也会产生旧版本归档/缓存孤儿，这里一并清理（属于内容替换，非源删除）
        pass

    if orphan_hashes:
        _cleanup_unreferenced(db, archive_dir, cache_dir_path, orphan_hashes, report)

    return report


def remove_local_photo(
    db: Database,
    photos_dir: str | Path,
    archive_dir: str | Path,
    cache_dir: str | Path | None,
    photo: dict,
    *,
    thumbs_dir: str | Path | None = None,
) -> ScanReport:
    """OneDrive 远端删除成功后，清理本地照片文件、数据库记录及无引用的归档/缓存/缩略图。"""
    photos_dir = Path(photos_dir)
    archive_dir = Path(archive_dir)
    cache_dir_path = Path(cache_dir) if cache_dir is not None else None
    report = ScanReport()
    photo_id = int(photo["id"])
    rel = str(photo["rel_path"])
    content_hash = str(photo["content_hash"])

    local_path = photos_dir / rel
    try:
        local_path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("删除本地照片文件失败 %s: %s（将在下次同步时清理）", local_path, exc)

    db.delete_photos([photo_id])
    report.removed_ids.append(photo_id)

    if db.count_photos_with_hash(content_hash) == 0:
        _cleanup_unreferenced(db, archive_dir, cache_dir_path, {content_hash}, report)
        if thumbs_dir is not None:
            thumbs_path = Path(thumbs_dir)
            if thumbs_path.is_dir():
                for thumb in thumbs_path.glob(f"{content_hash}_*"):
                    try:
                        thumb.unlink()
                    except OSError as exc:
                        logger.warning("清理缩略图失败（%s）: %s", thumb, exc)
    logger.info("已从本地照片库移除照片: %s (id=%d)", rel, photo_id)
    return report
