"""SQLite 存储：表结构、状态键值与设置项。"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from .config import DEFAULT_SETTINGS

SCHEMA = """
CREATE TABLE IF NOT EXISTS photos (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  rel_path      TEXT NOT NULL UNIQUE,
  content_hash  TEXT NOT NULL,
  archive_path  TEXT NOT NULL,
  format        TEXT NOT NULL,
  width         INTEGER,
  height        INTEGER,
  enabled       INTEGER NOT NULL DEFAULT 1,
  is_custom_crop INTEGER NOT NULL DEFAULT 0,
  rotation      REAL NOT NULL DEFAULT 0,
  zoom          REAL NOT NULL DEFAULT 1.0,
  center_x      REAL NOT NULL DEFAULT 0.5,
  center_y      REAL NOT NULL DEFAULT 0.5,
  shown_count   INTEGER NOT NULL DEFAULT 0,
  last_shown_at TEXT,
  added_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS history (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  photo_id   INTEGER,
  shown_at   TEXT NOT NULL,
  trigger    TEXT NOT NULL,
  result     TEXT NOT NULL,
  message    TEXT
);

CREATE TABLE IF NOT EXISTS state (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_log (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  at         TEXT NOT NULL,
  action     TEXT NOT NULL,
  detail     TEXT
);
"""


class Database:
    """photoframe.db 的轻量访问封装。"""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        if str(path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path))
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.commit()
        self._seed_settings()

    def _seed_settings(self) -> None:
        with self.conn:
            self.conn.executemany(
                "INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)",
                list(DEFAULT_SETTINGS.items()),
            )

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "Database":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ---- state ----
    def get_state(self, key: str, default: Any = None) -> Any:
        row = self.conn.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
        if row is None:
            return default
        try:
            return json.loads(row["value"])
        except (TypeError, json.JSONDecodeError):
            return row["value"]

    def set_state(self, key: str, value: Any) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO state(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, json.dumps(value, ensure_ascii=False)),
            )

    # ---- settings ----
    def get_setting(self, key: str, default: str | None = None) -> str | None:
        row = self.conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row is not None else default

    def set_setting(self, key: str, value: str) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO settings(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)),
            )

    # ---- photos（M1 仅提供选图所需的最小查询）----
    def enabled_photo_ids(self) -> list[int]:
        rows = self.conn.execute(
            "SELECT id FROM photos WHERE enabled = 1 ORDER BY id"
        ).fetchall()
        return [int(r["id"]) for r in rows]

    def all_photo_ids(self) -> list[int]:
        rows = self.conn.execute("SELECT id FROM photos ORDER BY id").fetchall()
        return [int(r["id"]) for r in rows]

    def insert_photo(
        self,
        *,
        rel_path: str,
        content_hash: str,
        archive_path: str,
        format: str,
        width: int | None,
        height: int | None,
        added_at: str,
        enabled: int = 1,
    ) -> int:
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO photos(rel_path, content_hash, archive_path, format, width, height, added_at, enabled) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (rel_path, content_hash, archive_path, format, width, height, added_at, enabled),
            )
        return int(cur.lastrowid)

    def delete_photos(self, photo_ids: Iterable[int]) -> None:
        ids = [int(i) for i in photo_ids]
        if not ids:
            return
        placeholders = ",".join("?" for _ in ids)
        with self.conn:
            self.conn.execute(f"DELETE FROM photos WHERE id IN ({placeholders})", ids)

    # ---- photos（完整记录）----
    _PHOTO_COLUMNS = frozenset(
        {
            "rel_path",
            "content_hash",
            "archive_path",
            "format",
            "width",
            "height",
            "enabled",
            "is_custom_crop",
            "rotation",
            "zoom",
            "center_x",
            "center_y",
            "shown_count",
            "last_shown_at",
            "added_at",
        }
    )

    def all_photos(self) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT * FROM photos ORDER BY id").fetchall()
        return [dict(row) for row in rows]

    def get_photo(self, photo_id: int) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM photos WHERE id = ?", (int(photo_id),)).fetchone()
        return dict(row) if row is not None else None

    def get_photo_by_rel_path(self, rel_path: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM photos WHERE rel_path = ?", (rel_path,)).fetchone()
        return dict(row) if row is not None else None

    def update_photo(self, photo_id: int, **fields: Any) -> None:
        unknown = set(fields) - self._PHOTO_COLUMNS
        if unknown:
            raise ValueError(f"不允许更新的照片字段: {sorted(unknown)}")
        if not fields:
            return
        assignments = ", ".join(f"{name} = ?" for name in fields)
        with self.conn:
            self.conn.execute(
                f"UPDATE photos SET {assignments} WHERE id = ?", [*fields.values(), int(photo_id)]
            )

    def count_photos_with_hash(self, content_hash: str) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) AS count FROM photos WHERE content_hash = ?", (content_hash,)
        ).fetchone()
        return int(row["count"])

    def record_shown(self, photo_id: int, shown_at: str) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE photos SET shown_count = shown_count + 1, last_shown_at = ? WHERE id = ?",
                (shown_at, int(photo_id)),
            )

    def add_history(
        self,
        *,
        photo_id: int | None,
        shown_at: str,
        trigger: str,
        result: str,
        message: str | None = None,
    ) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO history(photo_id, shown_at, trigger, result, message) VALUES (?, ?, ?, ?, ?)",
                (photo_id, shown_at, trigger, result, message),
            )

    def list_history(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM history ORDER BY id DESC LIMIT ?", (int(limit),)
        ).fetchall()
        return [dict(row) for row in rows]

    def add_audit(self, action: str, detail: str | None = None, at: str | None = None) -> None:
        timestamp = at or datetime.now().isoformat(timespec="seconds")
        with self.conn:
            self.conn.execute(
                "INSERT INTO audit_log(at, action, detail) VALUES (?, ?, ?)",
                (timestamp, action, detail),
            )

    def list_audit(self, limit: int = 100) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (int(limit),)
        ).fetchall()
        return [dict(row) for row in rows]

    # ---- 数据库轻量备份（FR-11：每次同步/刷新后备份，保留最近 7 份）----
    def backup_database(
        self,
        backups_dir: str | Path,
        keep: int = 7,
        now: datetime | None = None,
    ) -> Path:
        """用 SQLite 在线备份 API 备份到 backups_dir/photoframe-YYYYMMDD.db，保留最近 keep 份。"""
        backups_dir = Path(backups_dir)
        backups_dir.mkdir(parents=True, exist_ok=True)
        stamp = (now or datetime.now()).strftime("%Y%m%d")
        dest = backups_dir / f"photoframe-{stamp}.db"
        tmp = dest.with_name(dest.name + ".tmp")
        dst = sqlite3.connect(str(tmp))
        try:
            self.conn.backup(dst)
        finally:
            dst.close()
        os.replace(tmp, dest)
        existing = sorted(backups_dir.glob("photoframe-*.db"))
        for old in existing[: max(0, len(existing) - max(1, keep))]:
            try:
                old.unlink()
            except OSError:
                pass
        return dest
