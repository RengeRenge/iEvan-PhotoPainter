"""SQLite 存储：表结构、状态键值与设置项。"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from .config import DEFAULT_SETTINGS

PHOTO_STATES = ("horizontal", "vertical")
PLACEMENT_MODES = ("any", "horizontal", "vertical")


def normalize_placement_mode(value: str | None) -> str:
    mode = (value or "any").strip().lower()
    return mode if mode in PLACEMENT_MODES else "any"


def resolve_photo_config(
    configs: dict[str, dict[str, Any]], placement_mode: str | None
) -> tuple[str | None, dict[str, Any] | None]:
    """按相框摆放模式选择生效的照片配置，返回 (状态名, 配置)；无配置时返回 (None, None)。

    - 横放：使用「横放」配置；
    - 竖放：使用「竖放」配置；
    - 不过滤（any）：有配置就按「横放 → 竖放」取已配置的参数，没有配置返回 None（使用默认参数）。
    """
    mode = normalize_placement_mode(placement_mode)
    if mode == "horizontal":
        order = ("horizontal",)
    elif mode == "vertical":
        order = ("vertical",)
    else:
        order = ("horizontal", "vertical")
    for state in order:
        if state in configs:
            return state, configs[state]
    return None, None


def photo_supports_placement(states: set[str] | list[str] | tuple[str, ...], placement_mode: str | None) -> bool:
    """照片配置是否适用于当前摆放模式。

    - 不过滤模式：所有照片都不过滤；
    - 横放模式：只轮播已配置「横放」的照片；
    - 竖放模式：只轮播已配置「竖放」的照片。
    """
    mode = normalize_placement_mode(placement_mode)
    if mode == "any":
        return True
    return mode in states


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
  watermark_position_horizontal TEXT NOT NULL DEFAULT '',
  watermark_position_vertical   TEXT NOT NULL DEFAULT '',
  manual_taken_at               TEXT NOT NULL DEFAULT '',
  date_format                   TEXT NOT NULL DEFAULT '',
  shown_count   INTEGER NOT NULL DEFAULT 0,
  last_shown_at TEXT,
  added_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS photo_configs (
  photo_id            INTEGER NOT NULL,
  state               TEXT NOT NULL,
  rotation            REAL NOT NULL DEFAULT 0,
  zoom                REAL NOT NULL DEFAULT 1.0,
  center_x            REAL NOT NULL DEFAULT 0.5,
  center_y            REAL NOT NULL DEFAULT 0.5,
  updated_at          TEXT NOT NULL,
  PRIMARY KEY (photo_id, state)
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

CREATE TABLE IF NOT EXISTS wifi_networks (
  id       INTEGER PRIMARY KEY AUTOINCREMENT,
  ssid     TEXT NOT NULL UNIQUE,
  password TEXT NOT NULL DEFAULT '',
  priority INTEGER NOT NULL DEFAULT 10,
  hidden   INTEGER NOT NULL DEFAULT 0,
  added_at TEXT NOT NULL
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
        self._migrate()
        self._seed_settings()

    def _migrate(self) -> None:
        """旧库迁移：把旧参数/摆放状态迁入 photo_configs（横放/竖放两套配置可共存）。"""
        columns = {row["name"] for row in self.conn.execute("PRAGMA table_info(photos)")}
        with self.conn:
            if "manual_taken_at" not in columns:
                self.conn.execute(
                    "ALTER TABLE photos ADD COLUMN manual_taken_at TEXT NOT NULL DEFAULT ''"
                )
            if "date_format" not in columns:
                self.conn.execute(
                    "ALTER TABLE photos ADD COLUMN date_format TEXT NOT NULL DEFAULT ''"
                )
            for state, column in (
                ("horizontal", "watermark_position_horizontal"),
                ("vertical", "watermark_position_vertical"),
            ):
                if column not in columns:
                    self.conn.execute(
                        f"ALTER TABLE photos ADD COLUMN {column} TEXT NOT NULL DEFAULT ''"
                    )
                    # 旧版单列设置迁移到横放/竖放两套配置
                    if "watermark_position" in columns:
                        self.conn.execute(
                            f"UPDATE photos SET {column} = watermark_position "
                            "WHERE watermark_position IS NOT NULL AND watermark_position != ''"
                        )
        if self.get_setting("photo_configs_migrated") != "1":
            columns = {row["name"] for row in self.conn.execute("PRAGMA table_info(photos)")}
            legacy_param_columns = {"rotation", "zoom", "center_x", "center_y"}
            if legacy_param_columns <= columns:
                has_placement = "placement" in columns
                select_cols = ["id", "rotation", "zoom", "center_x", "center_y"]
                if "is_custom_crop" in columns:
                    select_cols.append("is_custom_crop")
                if has_placement:
                    select_cols.append("placement")
                rows = self.conn.execute(f"SELECT {', '.join(select_cols)} FROM photos").fetchall()
                now = datetime.now().isoformat(timespec="seconds")
                with self.conn:
                    for row in rows:
                        states: list[str] = []
                        placement = str(row["placement"] or "").strip().lower() if has_placement else ""
                        if placement == "general":
                            placement = "horizontal"
                        if placement in PHOTO_STATES:
                            states.append(placement)
                        is_custom = bool(row["is_custom_crop"]) if "is_custom_crop" in select_cols else False
                        is_custom = is_custom or (
                            float(row["rotation"]) != 0.0
                            or float(row["zoom"]) != 1.0
                            or float(row["center_x"]) != 0.5
                            or float(row["center_y"]) != 0.5
                        )
                        if not states and is_custom:
                            states.append("horizontal")
                        for state in states:
                            self.conn.execute(
                                "INSERT OR IGNORE INTO photo_configs(photo_id, state, rotation, zoom, "
                                "center_x, center_y, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                                (
                                    int(row["id"]),
                                    state,
                                    float(row["rotation"]),
                                    float(row["zoom"]),
                                    float(row["center_x"]),
                                    float(row["center_y"]),
                                    now,
                                ),
                            )
                    assignments = [
                        "rotation = 0",
                        "zoom = 1.0",
                        "center_x = 0.5",
                        "center_y = 0.5",
                    ]
                    if "is_custom_crop" in columns:
                        assignments.append("is_custom_crop = 0")
                    if has_placement:
                        assignments.append("placement = NULL")
                    if "preview_orientation" in columns:
                        assignments.append("preview_orientation = 'horizontal'")
                    self.conn.execute(f"UPDATE photos SET {', '.join(assignments)}")
            self.set_setting("photo_configs_migrated", "1")
        # 已移除照片的「通用/任意」状态：旧 general 配置迁移为横放（已有横放则删除 general）
        if self.get_setting("photo_configs_general_removed") != "1":
            with self.conn:
                rows = self.conn.execute(
                    "SELECT photo_id FROM photo_configs WHERE state = 'general'"
                ).fetchall()
                for row in rows:
                    photo_id = int(row["photo_id"])
                    existing = self.conn.execute(
                        "SELECT 1 FROM photo_configs WHERE photo_id = ? AND state = 'horizontal'",
                        (photo_id,),
                    ).fetchone()
                    if existing is None:
                        self.conn.execute(
                            "UPDATE photo_configs SET state = 'horizontal' WHERE photo_id = ? AND state = 'general'",
                            (photo_id,),
                        )
                    else:
                        self.conn.execute(
                            "DELETE FROM photo_configs WHERE photo_id = ? AND state = 'general'",
                            (photo_id,),
                        )
            self.set_setting("photo_configs_general_removed", "1")
        # 物理摆放模型修正（v1.8）：实际底部为横放左侧，竖放预览改为逆时针旋转 90°；
        # 旧竖放配置基于旧模型（顺时针 90°），旋转角度统一 +180° 以保持原显示效果
        if self.get_setting("vertical_rotation_model_v2") != "1":
            with self.conn:
                rows = self.conn.execute(
                    "SELECT photo_id, rotation FROM photo_configs WHERE state = 'vertical'"
                ).fetchall()
                for row in rows:
                    new_rotation = round((float(row["rotation"]) + 180.0) % 360.0, 1)
                    if new_rotation >= 360.0:
                        new_rotation = 0.0
                    self.conn.execute(
                        "UPDATE photo_configs SET rotation = ? WHERE photo_id = ? AND state = 'vertical'",
                        (new_rotation, int(row["photo_id"])),
                    )
            self.set_setting("vertical_rotation_model_v2", "1")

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

    # ---- WiFi 配置 ----
    _WIFI_COLUMNS = frozenset({"ssid", "password", "priority", "hidden"})

    def list_wifi_networks(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM wifi_networks ORDER BY priority DESC, id"
        ).fetchall()
        return [dict(row) for row in rows]

    def get_wifi_network(self, network_id: int) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM wifi_networks WHERE id = ?", (int(network_id),)
        ).fetchone()
        return dict(row) if row is not None else None

    def get_wifi_network_by_ssid(self, ssid: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM wifi_networks WHERE ssid = ?", (ssid,)
        ).fetchone()
        return dict(row) if row is not None else None

    def add_wifi_network(
        self,
        *,
        ssid: str,
        password: str = "",
        priority: int = 10,
        hidden: int = 0,
        added_at: str,
    ) -> int:
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO wifi_networks(ssid, password, priority, hidden, added_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (ssid, password, int(priority), 1 if hidden else 0, added_at),
            )
        return int(cur.lastrowid)

    def update_wifi_network(self, network_id: int, **fields: Any) -> None:
        unknown = set(fields) - self._WIFI_COLUMNS
        if unknown:
            raise ValueError(f"不允许更新的 WiFi 字段: {sorted(unknown)}")
        if not fields:
            return
        assignments = ", ".join(f"{name} = ?" for name in fields)
        with self.conn:
            self.conn.execute(
                f"UPDATE wifi_networks SET {assignments} WHERE id = ?",
                [*fields.values(), int(network_id)],
            )

    def delete_wifi_network(self, network_id: int) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM wifi_networks WHERE id = ?", (int(network_id),))

    def replace_wifi_networks(
        self, networks: Iterable[dict[str, Any]], *, added_at: str | None = None
    ) -> None:
        """整体替换 WiFi 列表（用于从 OneDrive 备份恢复）。"""
        timestamp = added_at or datetime.now().isoformat(timespec="seconds")
        with self.conn:
            self.conn.execute("DELETE FROM wifi_networks")
            for item in networks:
                ssid = str(item.get("ssid") or "").strip()
                if not ssid:
                    continue
                self.conn.execute(
                    "INSERT OR REPLACE INTO wifi_networks(ssid, password, priority, hidden, added_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (
                        ssid,
                        str(item.get("password") or ""),
                        int(item.get("priority", 10)),
                        1 if item.get("hidden") else 0,
                        timestamp,
                    ),
                )

    # ---- photos（M1 仅提供选图所需的最小查询）----
    def enabled_photo_ids(self, placement_mode: str | None = None) -> list[int]:
        """启用照片 id 列表；按摆放模式过滤配置不匹配的照片。"""
        rows = self.conn.execute("SELECT id FROM photos WHERE enabled = 1 ORDER BY id").fetchall()
        mode = normalize_placement_mode(placement_mode)
        if mode == "any":
            return [int(r["id"]) for r in rows]
        states_map = self.all_photo_config_states()
        return [
            int(r["id"])
            for r in rows
            if photo_supports_placement(states_map.get(int(r["id"]), []), mode)
        ]

    # ---- 照片摆放状态配置（任意 / 横放 / 竖放 三套参数可共存）----
    def get_photo_configs(self, photo_id: int) -> dict[str, dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM photo_configs WHERE photo_id = ?", (int(photo_id),)
        ).fetchall()
        return {row["state"]: dict(row) for row in rows}

    def get_photo_config(self, photo_id: int, state: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM photo_configs WHERE photo_id = ? AND state = ?",
            (int(photo_id), state),
        ).fetchone()
        return dict(row) if row is not None else None

    def all_photo_config_states(self) -> dict[int, list[str]]:
        rows = self.conn.execute("SELECT photo_id, state FROM photo_configs").fetchall()
        found: dict[int, set[str]] = {}
        for row in rows:
            found.setdefault(int(row["photo_id"]), set()).add(row["state"])
        return {
            photo_id: [state for state in PHOTO_STATES if state in states]
            for photo_id, states in found.items()
        }

    def set_photo_config(
        self,
        photo_id: int,
        state: str,
        *,
        rotation: float = 0.0,
        zoom: float = 1.0,
        center_x: float = 0.5,
        center_y: float = 0.5,
        updated_at: str | None = None,
    ) -> None:
        if state not in PHOTO_STATES:
            raise ValueError(f"不允许的摆放状态: {state!r}")
        timestamp = updated_at or datetime.now().isoformat(timespec="seconds")
        with self.conn:
            self.conn.execute(
                "INSERT INTO photo_configs(photo_id, state, rotation, zoom, center_x, center_y, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(photo_id, state) DO UPDATE SET rotation = excluded.rotation, "
                "zoom = excluded.zoom, center_x = excluded.center_x, center_y = excluded.center_y, "
                "updated_at = excluded.updated_at",
                (
                    int(photo_id),
                    state,
                    float(rotation),
                    float(zoom),
                    float(center_x),
                    float(center_y),
                    timestamp,
                ),
            )

    def delete_photo_config(self, photo_id: int, state: str) -> None:
        with self.conn:
            self.conn.execute(
                "DELETE FROM photo_configs WHERE photo_id = ? AND state = ?",
                (int(photo_id), state),
            )

    def delete_photo_configs(self, photo_id: int) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM photo_configs WHERE photo_id = ?", (int(photo_id),))

    def reset_photo_configs(self) -> int:
        """把所有照片配置的旋转/缩放/裁剪恢复默认（保留配置状态与预览方向），返回受影响行数。"""
        with self.conn:
            cur = self.conn.execute(
                "UPDATE photo_configs SET rotation = CASE WHEN state = 'vertical' THEN 90.0 ELSE 0.0 END, "
                "zoom = 1.0, center_x = 0.5, center_y = 0.5"
            )
        return int(cur.rowcount or 0)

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
            self.conn.execute(f"DELETE FROM photo_configs WHERE photo_id IN ({placeholders})", ids)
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
            "watermark_position_horizontal",
            "watermark_position_vertical",
            "manual_taken_at",
            "date_format",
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
