"""Flask Web 后台：概览、照片库、单张调整、操作、日志、设置与 OneDrive 授权（FR-7 / FR-1a）。

安全要点：
- 所有页面（除登录页）必须登录；单管理员账号，密码以哈希存于 settings 表；
- 登录失败 5 次锁定 60 秒；Cookie HttpOnly + SameSite=Lax；所有 POST 校验 CSRF；
- token JSON / rclone.conf 写入前校验、自动备份旧配置、权限 600；page 与日志均不回显 token；
- 照片上传/删除会先写 OneDrive 成功后再修改本地照片库（删除时清理无引用归档/缓存/缩略图）；
  编辑只写数据库参数，不修改归档原图。
"""

from __future__ import annotations

import functools
import io
import json
import logging
import math
import os
import queue
import re
import secrets
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from flask import (
    Flask,
    Response,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from PIL import Image
from werkzeug.security import check_password_hash, generate_password_hash

from . import system_info
from . import wifi as wifi_mod
from .backup import (
    BACKUP_FILENAME,
    apply_backup_payload,
    build_backup_payload,
    remote_backup_path,
    upload_backup,
    validate_backup_payload,
)
from .config import (
    IMAGE_EXTENSIONS,
    MAX_IMAGE_BYTES,
    AppConfig,
    Paths,
    load_app_config,
    update_app_config,
)
from .library import remove_local_photo, scan_library
from .lock import FileLock
from .log import setup_logging
from .render import (
    WATERMARK_DATE_FORMATS,
    WATERMARK_POSITIONS,
    OverlayOptions,
    RenderError,
    RenderParams,
    apply_exif_overlay,
    format_watermark_text,
    normalize_date_format,
    normalize_manual_time,
    normalize_watermark_position,
    cache_key,
    clear_cache,
    clear_cache_for,
    RENDER_SOURCE_MAX_SIDE,
    crop_fill,
    default_render_params,
    get_or_convert,
    image_dimensions,
    load_image,
    read_exif_info,
    render_image,
    write_bmp,
)
from .schedule import parse_hhmm
from .service import (
    DisplaySwitchManager,
    SwitchRequest,
    backup_database_safely,
    get_overlay_options,
    next_refresh_time,
    run_sync,
)
from .storage import Database, PHOTO_STATES, normalize_placement_mode, resolve_photo_config
from .sync import (
    DEFAULT_REMOTE,
    default_rclone_config_path,
    delete_photo_from_onedrive,
    install_rclone_config,
    redact,
    update_device_auth,
    update_rclone_token,
    upload_photo_to_onedrive,
)

logger = logging.getLogger(__name__)

LOGIN_MAX_FAILURES = 5
LOGIN_LOCK_SECONDS = 60
DEFAULT_ADMIN_USERNAME = "admin"
DEFAULT_ADMIN_PASSWORD = "20260913"
MAX_CONFIG_UPLOAD_BYTES = 256 * 1024
MAX_BACKUP_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_REQUEST_BYTES = 52 * 1024 * 1024
TEMPLATE_DIR = Path(__file__).parent / "templates"
PHOTOS_PER_PAGE = 48
THUMB_WIDTH = 240
NORMAL_PREVIEW_WIDTH = 960  # 调整页普通预览（非六色）宽度，浏览器本地做旋转/缩放/裁剪实时预览

# 微软 OAuth 设备码授权（Device Code Flow）
GRAPH_DRIVE_URL = "https://graph.microsoft.com/v1.0/me/drive?$select=id,driveType"
# 仅保留个人版 OneDrive 支持的权限：Sites.Read.All 属 SharePoint（工作/学校账号），
# 个人账号在同意环节会直接返回 server_error，因此不再申请。
DEVICE_AUTH_SCOPE = (
    "Files.Read Files.ReadWrite Files.Read.All Files.ReadWrite.All "
    "offline_access User.Read"
)
DEVICE_CODE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"

_REMOTE_NAME_RE = re.compile(r"^[A-Za-z0-9_.\-]+$")

PHOTO_STATE_LABELS = {"horizontal": "横放", "vertical": "竖放"}
WATERMARK_DATE_FORMAT_LABELS = {
    "YYYY-MM-DD HH:mm": "YYYY-MM-DD HH:mm（日期+时间）",
    "YYYY-MM-DD": "YYYY-MM-DD（仅日期）",
    "YYYY/MM/DD HH:mm": "YYYY/MM/DD HH:mm",
    "YYYY/MM/DD": "YYYY/MM/DD（仅日期）",
    "YYYY.MM.DD HH:mm": "YYYY.MM.DD HH:mm",
    "YYYY.MM.DD": "YYYY.MM.DD（仅日期）",
    "YYYY年MM月DD日 HH:mm": "YYYY年MM月DD日 HH:mm",
    "YYYY年MM月DD日": "YYYY年MM月DD日（仅日期）",
}
# 默认参数：横放 0°；竖放默认 90°（配合相框竖放时逆时针旋转 90° 使画面正立）
DEFAULT_PARAMS_BY_STATE = {
    "horizontal": (0.0, 1.0, 0.5, 0.5),
    "vertical": (90.0, 1.0, 0.5, 0.5),
}
DEFAULT_PARAMS_TUPLE = DEFAULT_PARAMS_BY_STATE["horizontal"]


def _default_params_for(state_or_mode: str | None) -> tuple[float, float, float, float]:
    return DEFAULT_PARAMS_BY_STATE["vertical"] if state_or_mode == "vertical" else DEFAULT_PARAMS_BY_STATE["horizontal"]


def _config_form_values(configs: dict[str, dict[str, Any]], state: str) -> dict[str, Any]:
    """编辑表单初始值：当前状态配置 → 默认参数。"""
    cfg = configs.get(state)
    if cfg is not None:
        return {
            "rotation": float(cfg["rotation"]),
            "zoom": float(cfg["zoom"]),
            "center_x": float(cfg["center_x"]),
            "center_y": float(cfg["center_y"]),
        }
    return {
        "rotation": _default_params_for(state)[0],
        "zoom": 1.0,
        "center_x": 0.5,
        "center_y": 0.5,
    }


def _effective_params_tuple(
    configs: dict[str, dict[str, Any]], placement_mode: str | None
) -> tuple[float, float, float, float]:
    _, cfg = resolve_photo_config(configs, placement_mode)
    if cfg is None:
        return _default_params_for(placement_mode)
    return (
        float(cfg["rotation"]),
        float(cfg["zoom"]),
        float(cfg["center_x"]),
        float(cfg["center_y"]),
    )


def _request_state(raw: str | None) -> str:
    state = (raw or "").strip().lower()
    if state == "general":
        state = "horizontal"
    return state if state in PHOTO_STATES else ""


def _photo_switch_blocked_message(
    placement_mode: str, configs: dict[str, dict[str, Any]]
) -> str | None:
    """横放/竖放模式下，照片未配置对应状态参数时禁止切换展示并返回提示文案。"""
    mode = normalize_placement_mode(placement_mode)
    if mode not in ("horizontal", "vertical") or mode in configs:
        return None
    return f"饱饱，这张照片还未配置{PHOTO_STATE_LABELS[mode]}的参数，先去配置一下"


def _display_preview_version(
    photo: dict[str, Any],
    configs: dict[str, dict[str, Any]],
    placement_mode: str,
    overlay: OverlayOptions | None = None,
) -> str:
    """概览当前显示预览的缓存版本号：由照片内容哈希、当前模式生效渲染参数与 EXIF 水印选项共同决定。

    作为 URL 查询参数，保证切换横竖、修改配置或开关水印后浏览器不会复用旧预览缓存。
    """
    rotation, zoom, center_x, center_y = _effective_params_tuple(configs, placement_mode)
    params = RenderParams(
        rotation=rotation, zoom=zoom, center_x=center_x, center_y=center_y
    ).normalized()
    return cache_key(str(photo["content_hash"]), params, overlay=overlay)[:16]


def _overview_photo_payload(
    db: Database, placement_mode: str
) -> tuple[int | None, dict[str, Any] | None]:
    """概览页当前照片的 AJAX 返回数据（预览 URL 带当前模式参数版本，避免缓存串图）。"""
    current_id = db.get_state("current_photo_id")
    current_photo = db.get_photo(int(current_id)) if current_id is not None else None
    if current_photo is None:
        return None, None
    configs = db.get_photo_configs(int(current_photo["id"]))
    overlay = get_overlay_options(db, photo=current_photo, placement_mode=placement_mode)
    preview_version = _display_preview_version(current_photo, configs, placement_mode, overlay)
    payload = {
        "id": int(current_photo["id"]),
        "rel_path": current_photo["rel_path"],
        "width": current_photo["width"],
        "height": current_photo["height"],
        "format": current_photo["format"],
        "shown_count": current_photo["shown_count"],
        "last_shown_at": current_photo["last_shown_at"],
        "display_preview_url": url_for(
            "photo_display_preview",
            photo_id=int(current_photo["id"]),
            v=preview_version,
        ),
        "detail_url": url_for("photo_detail", photo_id=int(current_photo["id"])),
    }
    return int(current_photo["id"]), payload


def _placement_change_plan(
    db: Database, previous_mode: str, new_mode: str
) -> tuple[str | None, int | None]:
    """摆放模式切换后对当前照片的处理计划：('refresh'|'redisplay'|None, photo_id)。

    - 新模式下当前照片缺少对应状态配置：预选下一张符合条件的照片并立即更新当前照片，返回 ('refresh', 预选照片 id)；
    - 当前照片支持新模式且生效渲染参数发生变化：返回 ('redisplay', 当前照片 id)，后台按新模式参数重新渲染并刷屏；
    - 无需处理返回 (None, None)。
    调用前需已将 placement_mode 写入数据库。
    """
    if new_mode == previous_mode:
        return None, None
    current_id = db.get_state("current_photo_id")
    if current_id is None:
        return None, None
    try:
        current_photo = db.get_photo(int(current_id))
    except (TypeError, ValueError):
        return None, None
    if current_photo is None:
        return None, None
    photo_id = int(current_photo["id"])
    configs = db.get_photo_configs(photo_id)
    if new_mode in ("horizontal", "vertical") and new_mode not in configs:
        return "refresh", None
    if _effective_params_tuple(configs, previous_mode) != _effective_params_tuple(configs, new_mode):
        return "redisplay", photo_id
    return None, None


class OAuthHttpError(RuntimeError):
    """微软授权端点返回 HTTP 错误（payload 为解析后的 JSON）。"""

    def __init__(self, status_code: int, payload: dict[str, Any]):
        super().__init__(f"HTTP {status_code}")
        self.status_code = status_code
        self.payload = payload


class OAuthNetworkError(RuntimeError):
    """无法连接微软授权端点或响应异常。"""


def _perform_json_request(req: urllib.request.Request, timeout: float) -> dict[str, Any]:
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            raw = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raw_error = exc.read().decode("utf-8", "replace")
        try:
            payload = json.loads(raw_error)
        except json.JSONDecodeError:
            payload = {"error_description": raw_error[:300]}
        raise OAuthHttpError(exc.code, payload if isinstance(payload, dict) else {}) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise OAuthNetworkError(str(exc)) from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise OAuthNetworkError("微软授权服务返回了无法解析的响应") from exc
    if not isinstance(data, dict):
        raise OAuthNetworkError("微软授权服务返回了意外的响应格式")
    return data


def _oauth_post_form(url: str, form: dict[str, str], timeout: float = 15.0) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        data=urllib.parse.urlencode(form).encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
    )
    return _perform_json_request(req, timeout)


def _oauth_get_json(url: str, access_token: str, timeout: float = 15.0) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
        method="GET",
    )
    return _perform_json_request(req, timeout)


def _load_or_create_secret(data_dir: Path) -> str:
    data_dir.mkdir(parents=True, exist_ok=True)
    secret_path = data_dir / "secret.key"
    if secret_path.is_file():
        value = secret_path.read_text(encoding="utf-8").strip()
        if value:
            return value
    value = secrets.token_hex(32)
    secret_path.write_text(value, encoding="utf-8")
    if os.name != "nt":
        try:
            os.chmod(secret_path, 0o600)
        except OSError:  # pragma: no cover
            pass
    return value


def _rclone_target(app_config: AppConfig) -> tuple[Path, str]:
    """返回 (要写入的 rclone.conf 路径, remote 名称)。"""
    target = Path(app_config.rclone_config) if app_config.rclone_config else default_rclone_config_path()
    return target, DEFAULT_REMOTE


def parse_rclone_source(source: str) -> tuple[str, str]:
    """校验并拆分 `remote:path` 形式的相册目录，返回 (remote, path)。"""
    text = (source or "").strip()
    if not text or ":" not in text:
        raise ValueError("相册目录格式应为 remote:路径（例如 onedrive:i颖）")
    remote, path = text.split(":", 1)
    remote = remote.strip()
    if not _REMOTE_NAME_RE.fullmatch(remote):
        raise ValueError(f"remote 名称非法: {remote!r}")
    path = sanitize_folder_path(path)
    return remote, path


def sanitize_folder_path(path: str) -> str:
    """规范化 OneDrive 目录相对路径，拒绝 `..`、反斜杠与控制字符（防路径穿越）。"""
    text = (path or "").strip()
    if "\\" in text:
        raise ValueError("目录路径不能包含反斜杠")
    if any(ord(ch) < 32 for ch in text):
        raise ValueError("目录路径包含非法控制字符")
    parts = [part for part in text.split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise ValueError("目录路径不能包含 ..")
    return "/".join(parts)


def list_remote_folders(
    app_config: AppConfig,
    remote: str,
    folder: str = "",
    *,
    runner: Callable[..., Any] | None = None,
    timeout: int = 25,
) -> tuple[list[dict[str, str]], str | None]:
    """用 rclone lsjson 列出 OneDrive 某目录下的直接子目录；返回 (folders, error)。"""
    target = f"{remote}:{folder}" if folder else f"{remote}:"
    cmd = [app_config.rclone_bin, "lsjson", "--dirs-only", "--max-depth", "1", target]
    if app_config.rclone_config:
        cmd += ["--config", str(app_config.rclone_config)]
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
        return [], f"找不到 rclone 可执行文件: {app_config.rclone_bin}"
    except subprocess.TimeoutExpired:
        return [], "rclone 列出目录超时，请检查相框网络后重试"
    except OSError as exc:
        return [], f"rclone 执行失败: {exc}"

    if getattr(proc, "returncode", 1) != 0:
        detail = redact((getattr(proc, "stderr", "") or getattr(proc, "stdout", "") or "").strip())
        tail = " | ".join(line.strip() for line in detail.splitlines() if line.strip())[-300:]
        return [], f"rclone 列出目录失败：{tail or '未知错误'}"
    try:
        data = json.loads(getattr(proc, "stdout", "") or "[]")
    except json.JSONDecodeError:
        return [], "rclone 返回了无法解析的目录列表"
    if not isinstance(data, list):
        return [], "rclone 返回了意外的目录列表格式"
    folders: list[dict[str, str]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        name = str(item.get("Name") or "")
        if not name or not item.get("IsDir", True):
            continue
        folders.append({"name": name, "path": f"{folder}/{name}" if folder else name})
    folders.sort(key=lambda item: item["name"].lower())
    return folders, None


def read_log_lines(log_file: str | Path, lines: int = 300, level: str = "") -> list[str]:
    """读取日志文件末尾若干行并按时间倒序返回（最新在前）；可按级别过滤。"""
    log_file = Path(log_file)
    if not log_file.is_file():
        return []
    try:
        content = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    if level:
        marker = f"| {level} |"
        content = [line for line in content if marker in line]
    return list(reversed(content[-max(1, int(lines)):]))


def make_thumbnail(archive_file: str | Path, dest: str | Path, width: int = THUMB_WIDTH) -> Path:
    """从归档原图生成缩略图（JPEG）；只读原图。"""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with load_image(archive_file, max_width=width * 2) as img:
        ratio = width / max(1, img.width)
        height = max(1, int(round(img.height * ratio)))
        thumb = img.resize((width, height), Image.Resampling.LANCZOS)
    tmp = dest.with_name(dest.name + ".tmp")
    thumb.save(tmp, format="JPEG", quality=82)
    os.replace(tmp, dest)
    return dest


def _clamp_int(value: Any, default: int, low: int, high: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def sanitize_upload_filename(raw: str) -> str | None:
    """只保留根目录安全图片文件名；拒绝路径穿越、隐藏/临时文件和不支持的扩展名。"""
    name = Path(str(raw or "").replace("\\", "/")).name.strip()
    if not name or name.startswith(".") or name.endswith((".tmp", ".part")):
        return None
    if any(ch in name for ch in ("\x00", "\r", "\n")):
        return None
    if Path(name).suffix.lower() not in IMAGE_EXTENSIONS:
        return None
    return name


def create_app(
    paths: Paths,
    *,
    sync_runner: Callable[..., Any] | None = None,
    task_executor: Callable[[Callable[[], None]], Any] | None = None,
    wifi_runner: Callable[..., Any] | None = None,
) -> Flask:
    paths.ensure_dirs()
    app = Flask(
        __name__,
        template_folder=str(TEMPLATE_DIR),
    )
    app.config.update(
        SECRET_KEY=_load_or_create_secret(paths.data_dir),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        MAX_CONTENT_LENGTH=MAX_REQUEST_BYTES,
    )
    app.config["PHOTOFRAME_PATHS"] = paths
    app.config["SYNC_RUNNER"] = sync_runner
    app.config["WIFI_RUNNER"] = wifi_runner

    # 首次启动自动初始化默认管理员账号（可在后台「设置」修改密码）
    with Database(paths.db_path) as db:
        if not db.get_setting("admin_username") or not db.get_setting("admin_password_hash"):
            db.set_setting("admin_username", DEFAULT_ADMIN_USERNAME)
            db.set_setting("admin_password_hash", generate_password_hash(DEFAULT_ADMIN_PASSWORD))
            db.add_audit("init_admin", f"username={DEFAULT_ADMIN_USERNAME}")

    def default_executor(fn: Callable[[], None]) -> Any:
        thread = threading.Thread(target=fn, daemon=True)
        thread.start()
        return thread

    executor = task_executor or default_executor

    # 统一照片切换接口：所有改变屏幕展示的操作都经由 switch_manager.submit() 调度
    switch_manager = DisplaySwitchManager(paths, executor)

    def _switch_request(
        kind: str,
        trigger: str,
        *,
        photo_id: int | None = None,
        placement_mode: str | None = None,
        do_sync: bool = False,
    ) -> SwitchRequest:
        app_config = load_app_config(paths.app_config_file)
        return SwitchRequest(
            kind=kind,
            trigger=trigger,
            photo_id=photo_id,
            placement_mode=placement_mode,
            display_mode=app_config.display_mode,
            do_sync=do_sync,
            rclone_source=app_config.rclone_source,
            rclone_bin=app_config.rclone_bin,
            rclone_config=app_config.rclone_config,
            sync_timeout=app_config.sync_timeout,
            sync_runner=app.config.get("SYNC_RUNNER"),
        )

    # 登录失败计数器（进程内单管理员，足够设备单进程部署使用）
    throttle = {"failures": 0, "locked_until": 0.0}
    # 进行中的设备码授权（单管理员，仅保留最近一次）
    device_pending: dict[str, Any] = {}
    device_lock = threading.Lock()

    def get_db() -> Database:
        return Database(paths.db_path)

    def get_csrf_token() -> str:
        token = session.get("csrf_token")
        if not token:
            token = secrets.token_urlsafe(32)
            session["csrf_token"] = token
        return token

    app.jinja_env.globals["csrf_token"] = get_csrf_token

    def verify_csrf() -> None:
        sent = request.form.get("csrf_token", "")
        expected = session.get("csrf_token", "")
        if not expected or not sent or not secrets.compare_digest(sent, expected):
            abort(400, description="CSRF 校验失败，请刷新页面后重试")

    def login_required(view: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(view)
        def wrapped(*args: Any, **kwargs: Any) -> Any:
            if not session.get("admin_username"):
                return redirect(url_for("login"))
            return view(*args, **kwargs)

        return wrapped

    def _audit_detail(detail: str = "") -> str:
        who = session.get("admin_username") or "admin"
        return f"by={who}" + (f" {detail}" if detail else "")

    def _audit(action: str, detail: str = "") -> None:
        with get_db() as db:
            db.add_audit(action, _audit_detail(detail))

    # 后台配置变更后异步上传 OneDrive 备份：合并短时间内的多次变更，避免并发调用 rclone
    backup_state = {"running": False, "dirty": False}
    backup_cond = threading.Condition()

    def _upload_backup_once(app_config: AppConfig) -> str:
        lock = FileLock(paths.lock_path)
        if not lock.acquire():
            logger.debug("正在刷新，稍后重试即时备份上传")
            return "busy"
        try:
            with get_db() as db:
                payload = build_backup_payload(db, paths)
            ok, message = upload_backup(
                app_config.rclone_source,
                payload,
                paths,
                rclone_bin=app_config.rclone_bin,
                config_path=app_config.rclone_config,
                timeout=min(int(app_config.sync_timeout), 300),
                runner=app.config.get("SYNC_RUNNER"),
            )
            with get_db() as db:
                if ok:
                    db.set_state("backup_last_upload_at", datetime.now().isoformat(timespec="seconds"))
                    db.set_state("backup_last_error", "")
                else:
                    db.set_state("backup_last_error", message)
            if ok:
                logger.info("运行配置与照片设置已备份到 OneDrive（%s）", BACKUP_FILENAME)
                return "ok"
            logger.warning("OneDrive 备份上传失败（忽略）：%s", message)
            return "failed"
        finally:
            lock.release()

    def _schedule_backup() -> None:
        app_config = load_app_config(paths.app_config_file)
        if not app_config.rclone_source:
            return
        with backup_cond:
            backup_state["dirty"] = True
            if backup_state["running"]:
                return
            backup_state["running"] = True

        def job() -> None:
            busy_retries = 0
            try:
                while True:
                    with backup_cond:
                        if not backup_state["dirty"]:
                            backup_state["running"] = False
                            return
                        backup_state["dirty"] = False
                    outcome = _upload_backup_once(app_config)
                    if outcome == "busy" and busy_retries < 30:
                        busy_retries += 1
                        time.sleep(1.0)
                        with backup_cond:
                            backup_state["dirty"] = True
                        continue
                    busy_retries = 0
            except Exception:  # noqa: BLE001 - 备份失败不影响后台操作
                logger.exception("OneDrive 备份上传异常（忽略）")
                with backup_cond:
                    backup_state["running"] = False
                    backup_state["dirty"] = False

        executor(job)

    # 照片删除任务队列：请求立即入队不拦截，单个后台工作者串行执行；
    # 同步/刷新/备份占用文件锁时等待锁释放后再继续，而不是拒绝删除请求。
    delete_jobs: dict[str, dict[str, Any]] = {}
    delete_jobs_lock = threading.Lock()
    delete_queue: queue.Queue[dict[str, Any] | None] = queue.Queue()

    def _photo_delete_summary_fields(flt: str, page: int) -> dict[str, Any]:
        with get_db() as db:
            all_photos = db.all_photos()
        total_all = len(all_photos)
        enabled_count = sum(1 for p in all_photos if p["enabled"])
        if flt == "enabled":
            filtered_total = enabled_count
        elif flt == "disabled":
            filtered_total = total_all - enabled_count
        else:
            filtered_total = total_all
        pages = max(1, math.ceil(filtered_total / PHOTOS_PER_PAGE))
        return {
            "filter": flt,
            "page": min(page, pages),
            "pages": pages,
            "filtered_total": filtered_total,
            "total_all": total_all,
            "enabled_count": enabled_count,
        }

    def _update_delete_job(job_id: str, **fields: Any) -> None:
        with delete_jobs_lock:
            job = delete_jobs.get(job_id)
            if job is not None:
                job.update(fields)

    def _process_delete_job(job: dict[str, Any]) -> bool:
        """执行单个删除任务；成功删除返回 True（用于队列空闲后触发备份）。"""
        job_id = job["job_id"]
        photo_id = int(job["photo_id"])
        flt = job["filter"]
        requested_page = int(job["page"])
        _update_delete_job(
            job_id, status="running", phase="waiting_lock", message="排队等待同步/备份完成…"
        )
        app_config = load_app_config(paths.app_config_file)
        if not app_config.rclone_source:
            _update_delete_job(
                job_id,
                status="failed",
                phase="done",
                ok=False,
                message="尚未配置 OneDrive 相册目录，无法删除照片；请先到「设置 → 相册目录」选择文件夹。",
            )
            return False
        with get_db() as db:
            photo = db.get_photo(photo_id)
        if photo is None:
            summary = _photo_delete_summary_fields(flt, requested_page)
            _update_delete_job(
                job_id,
                status="done",
                phase="done",
                ok=True,
                message="照片已不存在或已被删除。",
                deleted_rel_path="",
                was_current=False,
                **summary,
            )
            return False

        lock = FileLock(paths.lock_path)
        while not lock.acquire():
            _update_delete_job(
                job_id, status="running", phase="waiting_lock", message="排队等待同步/备份完成…"
            )
            time.sleep(0.5)
        try:
            _update_delete_job(job_id, status="running", phase="deleting", message="删除中…")
            ok, message = delete_photo_from_onedrive(
                app_config.rclone_source,
                photo["rel_path"],
                rclone_bin=app_config.rclone_bin,
                config_path=app_config.rclone_config,
                timeout=min(int(app_config.sync_timeout), 300),
                runner=app.config.get("SYNC_RUNNER"),
            )
            if not ok:
                _update_delete_job(
                    job_id,
                    status="failed",
                    phase="done",
                    ok=False,
                    message=f"从 OneDrive 删除失败：{message}，本地照片未改动。",
                )
                return False
            rel_path = photo["rel_path"]
            was_current = False
            with get_db() as db:
                fresh = db.get_photo(photo_id)
                if fresh is not None:
                    rel_path = fresh["rel_path"]
                    current_id = db.get_state("current_photo_id")
                    try:
                        was_current = current_id is not None and int(current_id) == photo_id
                    except (TypeError, ValueError):
                        was_current = False
                    remove_local_photo(
                        db,
                        paths.photos_dir,
                        paths.archive_dir,
                        paths.cache_dir,
                        fresh,
                        thumbs_dir=paths.thumbs_dir,
                    )
                    db.add_audit(
                        "photo_delete",
                        f"by={job.get('username') or 'admin'} id={photo_id} file={rel_path}",
                    )
                    if was_current:
                        db.set_state("current_photo_id", None)
            logger.info("管理员从 OneDrive 与本地照片库删除照片 id=%d: %s", photo_id, rel_path)
        finally:
            lock.release()

        if was_current:
            switch_manager.submit(_switch_request("next", "photo_delete"))
        summary = _photo_delete_summary_fields(flt, requested_page)
        if delete_queue.empty():
            _schedule_backup()
        _update_delete_job(
            job_id,
            status="done",
            phase="done",
            ok=True,
            message=f"已从 OneDrive 和本地照片库删除「{rel_path}」。",
            deleted_rel_path=rel_path,
            was_current=was_current,
            **summary,
        )
        return True

    def _delete_worker_loop() -> None:
        while True:
            job = delete_queue.get()
            if job is None:
                delete_queue.task_done()
                return
            try:
                _process_delete_job(job)
            except Exception as exc:  # noqa: BLE001 - 队列工作者不能让异常退出
                logger.exception("照片删除任务异常（job=%s）", job.get("job_id"))
                _update_delete_job(
                    job.get("job_id", ""),
                    status="failed",
                    phase="done",
                    ok=False,
                    message=f"删除失败：{exc}",
                )
            finally:
                delete_queue.task_done()

    threading.Thread(
        target=_delete_worker_loop, name="photo-delete-worker", daemon=True
    ).start()

    # 手动同步任务：AJAX 点击「同步 OneDrive」后不跳转页面，后台继续执行并供前端轮询状态
    sync_jobs: dict[str, dict[str, Any]] = {}
    sync_jobs_lock = threading.Lock()

    def _update_sync_job(job_id: str, **fields: Any) -> None:
        with sync_jobs_lock:
            job = sync_jobs.get(job_id)
            if job is not None:
                job.update(fields)

    def _sync_job_payload(job: dict[str, Any], *, active: bool | None = None) -> dict[str, Any]:
        status = job.get("status", "queued")
        payload: dict[str, Any] = {
            "ok": status != "failed",
            "job_id": job.get("job_id", ""),
            "status": status,
            "message": job.get("message", ""),
            "category": job.get("category", "success"),
            "started_at": job.get("started_at"),
        }
        if active is not None:
            payload["active"] = active
        return payload

    def _start_sync_job() -> dict[str, Any]:
        with sync_jobs_lock:
            for existing in sync_jobs.values():
                if existing.get("status") in ("queued", "running"):
                    return dict(existing)
            job_id = secrets.token_hex(8)
            sync_jobs[job_id] = {
                "job_id": job_id,
                "status": "queued",
                "message": "已开始同步 OneDrive…",
                "category": "success",
                "started_at": time.time(),
            }
            finished = [
                jid
                for jid, item in sync_jobs.items()
                if item.get("status") in ("done", "failed")
            ]
            for old_jid in finished[: max(0, len(finished) - 20)]:
                sync_jobs.pop(old_jid, None)

        def task() -> None:
            _update_sync_job(job_id, status="running", message="正在同步 OneDrive…")
            app_config = load_app_config(paths.app_config_file)
            try:
                sync_result = None
                report = None
                busy: str | None = None
                for _ in range(600):
                    sync_result, report, busy = run_sync(
                        paths,
                        rclone_source=app_config.rclone_source,
                        rclone_bin=app_config.rclone_bin,
                        rclone_config=app_config.rclone_config,
                        sync_timeout=app_config.sync_timeout,
                        sync_runner=app.config.get("SYNC_RUNNER"),
                    )
                    if not busy:
                        break
                    _update_sync_job(
                        job_id,
                        status="running",
                        message="等待当前刷新任务完成后再同步…",
                        category="warning",
                    )
                    time.sleep(1.0)
                if busy:
                    category = "warning"
                    message = f"「同步 OneDrive」未执行：{busy}，请稍后再试。"
                elif sync_result is None:
                    category = "error"
                    message = "「同步 OneDrive」失败：未执行同步"
                elif sync_result.ok:
                    extra = f"（照片库：{report.summary()}）" if report is not None else ""
                    notice = _refresh_after_sync_for_current(report)
                    category = "success"
                    message = f"「同步 OneDrive」完成，耗时 {sync_result.duration:.1f}s{extra}{notice}"
                else:
                    hint = (
                        "；OneDrive 授权可能已失效，请到「OneDrive 授权」重新授权"
                        if sync_result.error_type == "auth"
                        else ""
                    )
                    category = "error"
                    message = f"「同步 OneDrive」失败（{sync_result.error_type}）：{sync_result.message}{hint}"
                _update_sync_job(job_id, status="done", message=message, category=category)
            except Exception as exc:  # noqa: BLE001 - 后台同步异常转为任务失败提示
                logger.exception("手动同步 OneDrive 失败（job=%s）", job_id)
                _update_sync_job(
                    job_id,
                    status="failed",
                    message=f"「同步 OneDrive」失败：{exc}",
                    category="error",
                )

        executor(task)
        with sync_jobs_lock:
            return dict(sync_jobs[job_id])

    def _verify_sync(app_config: AppConfig, target: Path) -> tuple[str, str]:
        """授权写入后自动执行一次同步验证，返回 (flash 类别, 消息)。"""
        if not app_config.rclone_source:
            return (
                "warning",
                "授权已保存，但 config.yaml 未配置 rclone_source，无法自动验证同步；请在「设置 → 相册目录」选择 OneDrive 目录后执行同步。",
            )
        with get_db() as db:
            restore_before = db.get_state("backup_last_restore_at")
        result, report, busy = run_sync(
            paths,
            rclone_source=app_config.rclone_source,
            rclone_bin=app_config.rclone_bin,
            rclone_config=target,
            sync_timeout=app_config.sync_timeout,
            sync_runner=app.config.get("SYNC_RUNNER"),
            # 写入授权时已备份旧配置为 .bak，验证同步不再覆盖该备份
            backup_config=False,
        )
        if busy:
            return ("warning", "授权已保存，但当前正在刷新，稍后自动同步时会验证。")
        with get_db() as db:
            restore_after = db.get_state("backup_last_restore_at")
            restore_summary = db.get_state("backup_last_restore_summary")
        restore_note = ""
        if restore_after and restore_after != restore_before:
            restore_note = f"已从 OneDrive 备份自动恢复：{restore_summary or '运行配置与照片设置'}。"
        if result is not None and result.ok:
            extra = f"（照片库：{report.summary()}）" if report is not None else ""
            return ("success", f"重新授权成功，OneDrive 同步验证通过{extra}。{restore_note}")
        message = result.message if result is not None else "未知错误"
        error_type = result.error_type if result is not None else "other"
        return ("error", f"授权已写入，但同步验证失败（{error_type}）：{message}")

    def _oauth_base(app_config: AppConfig) -> str:
        tenant = (app_config.oauth_tenant or "common").strip() or "common"
        if not re.fullmatch(r"[A-Za-z0-9.\-]{2,64}", tenant):
            raise ValueError(f"config.yaml 中 oauth_tenant 非法: {tenant!r}")
        return f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0"

    def _pending_device_view() -> dict[str, Any] | None:
        with device_lock:
            if not device_pending:
                return None
            if device_pending["expires_at"] <= time.time():
                device_pending.clear()
                return None
            return dict(device_pending)

    # ---- 登录 / 退出 ----

    @app.route("/login", methods=["GET", "POST"])
    def login() -> Any:
        if session.get("admin_username"):
            return redirect(url_for("index"))
        if request.method == "POST":
            verify_csrf()
            now = time.monotonic()
            if throttle["locked_until"] > now:
                remaining = int(throttle["locked_until"] - now) + 1
                flash(f"登录失败次数过多，已锁定，请 {remaining} 秒后重试。", "error")
                return render_template("login.html"), 429

            username = (request.form.get("username") or "").strip()
            password = request.form.get("password") or ""
            with get_db() as db:
                stored_user = db.get_setting("admin_username")
                stored_hash = db.get_setting("admin_password_hash")
                if not stored_user or not stored_hash:
                    flash("尚未设置管理员密码，请先在设备上执行 photoframe passwd。", "error")
                    return render_template("login.html"), 503
                if username == stored_user and check_password_hash(stored_hash, password):
                    throttle["failures"] = 0
                    throttle["locked_until"] = 0.0
                    session.clear()
                    session["admin_username"] = username
                    session["csrf_token"] = secrets.token_urlsafe(32)
                    db.add_audit("login", f"username={username}")
                    logger.info("管理员 %s 登录后台成功", username)
                    return redirect(url_for("index"))
                throttle["failures"] += 1
                db.add_audit("login_failed", f"username={username}")
                if throttle["failures"] >= LOGIN_MAX_FAILURES:
                    throttle["failures"] = 0
                    throttle["locked_until"] = now + LOGIN_LOCK_SECONDS
                    logger.warning("后台登录失败次数过多，已锁定 %d 秒", LOGIN_LOCK_SECONDS)
                    flash(f"登录失败次数过多，已锁定 {LOGIN_LOCK_SECONDS} 秒。", "error")
                    return render_template("login.html"), 429
                left = LOGIN_MAX_FAILURES - throttle["failures"]
                flash(f"用户名或密码错误（还可尝试 {left} 次）。", "error")
                return render_template("login.html"), 401
        return render_template("login.html")

    @app.post("/logout")
    @login_required
    def logout() -> Any:
        verify_csrf()
        username = session.get("admin_username")
        with get_db() as db:
            db.add_audit("logout", f"username={username}")
        session.clear()
        return redirect(url_for("login"))

    # ---- 概览 ----

    @app.get("/")
    @login_required
    def index() -> Any:
        app_config = load_app_config(paths.app_config_file)
        battery = system_info.read_battery(app_config.ina219_address, app_config.ina219_bus)
        uptime = system_info.uptime_seconds()
        disk = system_info.disk_status(paths.root)
        with get_db() as db:
            photos = db.all_photos()
            current_id = db.get_state("current_photo_id")
            current_photo = db.get_photo(int(current_id)) if current_id is not None else None
            placement_mode = normalize_placement_mode(db.get_setting("placement_mode", "any"))
            auto_refresh_paused = (db.get_setting("auto_refresh_paused", "0") or "0") == "1"
            display_preview_version = ""
            if current_photo is not None:
                display_preview_version = _display_preview_version(
                    current_photo,
                    db.get_photo_configs(int(current_photo["id"])),
                    placement_mode,
                    get_overlay_options(db, photo=current_photo, placement_mode=placement_mode),
                )
            try:
                upcoming = next_refresh_time(db).strftime("%Y-%m-%d %H:%M")
            except ValueError:
                upcoming = None
            context = {
                "auth_failed": bool(db.get_state("sync_auth_failed", 0)),
                "last_sync_at": db.get_state("last_sync_at"),
                "last_sync_result": db.get_state("last_sync_result"),
                "last_sync_error": db.get_state("last_sync_error"),
                "last_sync_duration": db.get_state("last_sync_duration"),
                "last_refresh_at": db.get_state("last_refresh_at"),
                "photo_count": len(photos),
                "enabled_count": sum(1 for p in photos if p["enabled"]),
                "placement_mode": placement_mode,
                "current_photo": current_photo,
                "current_photo_id": current_id,
                "display_preview_version": display_preview_version,
                "auto_refresh_paused": auto_refresh_paused,
                "next_refresh": upcoming,
                "battery": battery,
                "uptime_text": system_info.format_duration(uptime),
                "disk": disk,
                "rclone_source": app_config.rclone_source,
                "history": db.list_history(limit=5),
            }
        return render_template("overview.html", **context)

    # ---- 照片库 ----

    @app.get("/photos")
    @login_required
    def photos_page() -> Any:
        flt = request.args.get("filter", "all")
        if flt not in ("all", "enabled", "disabled"):
            flt = "all"
        page = _clamp_int(request.args.get("page"), 1, 1, 100000)
        with get_db() as db:
            all_photos = db.all_photos()
            config_states = db.all_photo_config_states()
            current_id = db.get_state("current_photo_id")
            placement_mode = normalize_placement_mode(db.get_setting("placement_mode", "any"))
        if flt == "enabled":
            items = [p for p in all_photos if p["enabled"]]
        elif flt == "disabled":
            items = [p for p in all_photos if not p["enabled"]]
        else:
            items = all_photos
        total = len(items)
        pages = max(1, math.ceil(total / PHOTOS_PER_PAGE))
        page = min(page, pages)
        start = (page - 1) * PHOTOS_PER_PAGE
        return render_template(
            "photos.html",
            photos=items[start : start + PHOTOS_PER_PAGE],
            config_states=config_states,
            placement_mode=placement_mode,
            filter=flt,
            page=page,
            pages=pages,
            total=total,
            total_all=len(all_photos),
            enabled_count=sum(1 for p in all_photos if p["enabled"]),
            current_photo_id=int(current_id) if current_id is not None else None,
        )

    @app.post("/photos/upload")
    @login_required
    def photos_upload() -> Any:
        verify_csrf()
        flt = request.form.get("filter", "all")
        if flt not in ("all", "enabled", "disabled"):
            flt = "all"
        page = _clamp_int(request.form.get("page"), 1, 1, 100000)
        upload = request.files.get("photo")
        if upload is None or not upload.filename:
            flash("请选择要上传的照片文件。", "warning")
            return redirect(url_for("photos_page", filter=flt, page=page))
        name = sanitize_upload_filename(upload.filename)
        if name is None:
            flash("文件名或格式不支持：仅支持 JPG/JPEG/PNG/HEIC/HEIF，且不能为隐藏文件。", "error")
            return redirect(url_for("photos_page", filter=flt, page=page))
        app_config = load_app_config(paths.app_config_file)
        if not app_config.rclone_source:
            flash("尚未配置 OneDrive 相册目录，无法上传；请先到「设置 → 相册目录」选择文件夹。", "warning")
            return redirect(url_for("photos_page", filter=flt, page=page))

        with get_db() as db:
            if db.get_photo_by_rel_path(name) is not None:
                flash(f"照片库中已存在同名文件「{name}」，请重命名后再上传。", "error")
                return redirect(url_for("photos_page", filter=flt, page=page))
        if (paths.photos_dir / name).exists():
            flash(f"照片库中已存在同名文件「{name}」，请重命名后再上传。", "error")
            return redirect(url_for("photos_page", filter=flt, page=page))

        paths.ensure_dirs()
        temp = paths.data_dir / f".upload-{secrets.token_hex(8)}.tmp"
        try:
            upload.save(temp)
            size = temp.stat().st_size
            if size <= 0 or size > MAX_IMAGE_BYTES:
                flash(f"文件大小必须在 1 字节到 {MAX_IMAGE_BYTES // (1024 * 1024)}MB 之间。", "error")
                return redirect(url_for("photos_page", filter=flt, page=page))
            try:
                image_dimensions(temp)
            except (RenderError, OSError) as exc:
                flash(f"无法识别为有效图片：{exc}", "error")
                return redirect(url_for("photos_page", filter=flt, page=page))

            lock = FileLock(paths.lock_path)
            if not lock.acquire():
                flash("正在刷新或同步 OneDrive，请稍后再上传。", "warning")
                return redirect(url_for("photos_page", filter=flt, page=page))
            try:
                with get_db() as db:
                    if db.get_photo_by_rel_path(name) is not None or (paths.photos_dir / name).exists():
                        flash(f"照片库中已存在同名文件「{name}」，请重命名后再上传。", "error")
                        return redirect(url_for("photos_page", filter=flt, page=page))
                ok, message = upload_photo_to_onedrive(
                    temp,
                    app_config.rclone_source,
                    name,
                    rclone_bin=app_config.rclone_bin,
                    config_path=app_config.rclone_config,
                    timeout=min(int(app_config.sync_timeout), 300),
                    runner=app.config.get("SYNC_RUNNER"),
                )
                if not ok:
                    flash(f"上传 OneDrive 失败：{message}", "error")
                    return redirect(url_for("photos_page", filter=flt, page=page))
                try:
                    os.replace(temp, paths.photos_dir / name)
                    with get_db() as db:
                        report = scan_library(
                            db,
                            paths.photos_dir,
                            paths.archive_dir,
                            paths.cache_dir,
                            cleanup_missing=False,
                            only_rel=name,
                        )
                        if report.added_ids:
                            db.add_audit("photo_upload", _audit_detail(f"file={name}"))
                except (OSError, RenderError) as exc:
                    logger.warning("照片已上传 OneDrive 但本地入库失败（%s）: %s", name, exc)
                    flash(f"已上传到 OneDrive，但本地入库失败：{exc}；下次同步会自动补回。", "warning")
                    return redirect(url_for("photos_page", filter=flt, page=page))
                if not report.added_ids:
                    detail = "；".join(report.skipped) or "未知原因"
                    logger.warning("照片已上传 OneDrive 但本地入库被跳过（%s）: %s", name, detail)
                    flash(f"已上传到 OneDrive，但本地入库被跳过：{detail}", "warning")
                    return redirect(url_for("photos_page", filter=flt, page=page))
            finally:
                lock.release()
            logger.info("管理员上传照片到 OneDrive 并入库: %s", name)
        finally:
            temp.unlink(missing_ok=True)

        _schedule_backup()
        flash(f"已上传「{name}」到 OneDrive 并加入照片库。", "success")
        return redirect(url_for("photos_page", filter=flt, page=page))

    @app.post("/photos/<int:photo_id>/delete")
    @login_required
    def photo_delete(photo_id: int) -> Any:
        verify_csrf()
        is_fetch = request.headers.get("X-Requested-With") == "fetch"
        flt = request.form.get("filter", "all")
        if flt not in ("all", "enabled", "disabled"):
            flt = "all"
        page = _clamp_int(request.form.get("page"), 1, 1, 100000)

        def fail(message: str, category: str = "error") -> Any:
            if is_fetch:
                return jsonify({"ok": False, "message": message}), 400
            flash(message, category)
            return redirect(url_for("photos_page", filter=flt, page=page))

        with get_db() as db:
            photo = db.get_photo(photo_id)
            if photo is None:
                if is_fetch:
                    return jsonify({"ok": False, "message": "照片不存在或已被删除。"}), 404
                abort(404)
            current_id = db.get_state("current_photo_id")
        app_config = load_app_config(paths.app_config_file)

        if is_fetch:
            if not app_config.rclone_source:
                return fail(
                    "尚未配置 OneDrive 相册目录，无法删除照片；请先到「设置 → 相册目录」选择文件夹。",
                    "warning",
                )
            with delete_jobs_lock:
                existing_job_id = None
                existing_status = None
                for jid, existing in delete_jobs.items():
                    if existing.get("photo_id") == photo_id and existing.get("status") in (
                        "queued",
                        "running",
                    ):
                        existing_job_id = jid
                        existing_status = existing.get("status")
                        break
                if existing_job_id is not None:
                    return (
                        jsonify(
                            {
                                "ok": True,
                                "queued": True,
                                "job_id": existing_job_id,
                                "photo_id": photo_id,
                                "status": existing_status,
                                "message": "该照片已在删除队列中。",
                            }
                        ),
                        202,
                    )
                job_id = secrets.token_hex(8)
                job = {
                    "job_id": job_id,
                    "photo_id": photo_id,
                    "rel_path": photo["rel_path"],
                    "filter": flt,
                    "page": page,
                    "username": session.get("admin_username") or "admin",
                    "status": "queued",
                    "phase": "queued",
                    "message": "已加入删除队列，等待处理…",
                }
                delete_jobs[job_id] = job
                finished = [
                    jid
                    for jid, item in delete_jobs.items()
                    if item.get("status") in ("done", "failed")
                ]
                for old_jid in finished[: max(0, len(finished) - 50)]:
                    delete_jobs.pop(old_jid, None)
            delete_queue.put(job)
            logger.info("已加入照片删除队列 job=%s id=%d: %s", job_id, photo_id, photo["rel_path"])
            return (
                jsonify(
                    {
                        "ok": True,
                        "queued": True,
                        "job_id": job_id,
                        "photo_id": photo_id,
                        "status": "queued",
                        "message": "已加入删除队列，等待处理…",
                    }
                ),
                202,
            )

        # 非 AJAX 普通表单提交：保持同步执行兜底（不排队）
        try:
            was_current = current_id is not None and int(current_id) == photo_id
        except (TypeError, ValueError):
            was_current = False
        if not app_config.rclone_source:
            return fail(
                "尚未配置 OneDrive 相册目录，无法删除照片；请先到「设置 → 相册目录」选择文件夹。",
                "warning",
            )

        lock = FileLock(paths.lock_path)
        if not lock.acquire():
            return fail("正在刷新或同步 OneDrive，请稍后再删除。", "warning")
        try:
            ok, message = delete_photo_from_onedrive(
                app_config.rclone_source,
                photo["rel_path"],
                rclone_bin=app_config.rclone_bin,
                config_path=app_config.rclone_config,
                timeout=min(int(app_config.sync_timeout), 300),
                runner=app.config.get("SYNC_RUNNER"),
            )
            if not ok:
                return fail(f"从 OneDrive 删除失败：{message}，本地照片未改动。", "error")
            with get_db() as db:
                fresh = db.get_photo(photo_id)
                if fresh is not None:
                    remove_local_photo(
                        db,
                        paths.photos_dir,
                        paths.archive_dir,
                        paths.cache_dir,
                        fresh,
                        thumbs_dir=paths.thumbs_dir,
                    )
                db.add_audit("photo_delete", _audit_detail(f"id={photo_id} file={photo['rel_path']}"))
                if was_current:
                    db.set_state("current_photo_id", None)
            logger.info("管理员从 OneDrive 与本地照片库删除照片 id=%d: %s", photo_id, photo["rel_path"])
        finally:
            lock.release()

        if was_current:
            switch_manager.submit(_switch_request("next", "photo_delete"))
        _schedule_backup()
        success_message = f"已从 OneDrive 和本地照片库删除「{photo['rel_path']}」。"
        flash(success_message, "success")
        return redirect(url_for("photos_page", filter=flt, page=page))

    @app.get("/photos/delete-jobs/<job_id>")
    @login_required
    def photo_delete_job(job_id: str) -> Any:
        with delete_jobs_lock:
            job = dict(delete_jobs[job_id]) if job_id in delete_jobs else None
        if job is None:
            return jsonify({"ok": False, "message": "删除任务不存在或已过期。"}), 404
        status = job.get("status", "queued")
        payload: dict[str, Any] = {
            "ok": status != "failed",
            "job_id": job_id,
            "photo_id": job.get("photo_id"),
            "status": status,
            "phase": job.get("phase", ""),
            "message": job.get("message", ""),
        }
        if status == "done":
            payload["ok"] = True
            for key in (
                "deleted_rel_path",
                "was_current",
                "filter",
                "page",
                "pages",
                "filtered_total",
                "total_all",
                "enabled_count",
            ):
                if key in job:
                    payload[key] = job[key]
        return jsonify(payload)

    @app.get("/photos/<int:photo_id>/thumb")
    @login_required
    def photo_thumb(photo_id: int) -> Any:
        with get_db() as db:
            photo = db.get_photo(photo_id)
        if photo is None:
            abort(404)
        dest = paths.thumbs_dir / f"{photo['content_hash']}_{THUMB_WIDTH}.jpg"
        if not dest.is_file():
            try:
                make_thumbnail(paths.archive_dir / photo["archive_path"], dest, width=THUMB_WIDTH)
            except (RenderError, OSError) as exc:
                logger.warning("生成缩略图失败（id=%d）: %s", photo_id, exc)
                abort(404)
        return send_file(dest, mimetype="image/jpeg", max_age=3600)

    @app.get("/photos/<int:photo_id>/normal")
    @login_required
    def photo_normal(photo_id: int) -> Any:
        """普通（非六色）预览图：用于调整旋转/缩放/裁剪时在浏览器本地实时预览。"""
        with get_db() as db:
            photo = db.get_photo(photo_id)
        if photo is None:
            abort(404)
        dest = paths.thumbs_dir / f"{photo['content_hash']}_normal_{NORMAL_PREVIEW_WIDTH}.jpg"
        if not dest.is_file():
            try:
                make_thumbnail(paths.archive_dir / photo["archive_path"], dest, width=NORMAL_PREVIEW_WIDTH)
            except (RenderError, OSError) as exc:
                logger.warning("生成普通预览失败（id=%d）: %s", photo_id, exc)
                abort(404)
        return send_file(dest, mimetype="image/jpeg", max_age=3600)

    @app.get("/photos/<int:photo_id>/display-preview")
    @login_required
    def photo_display_preview(photo_id: int) -> Any:
        """按当前摆放模式的实际渲染参数生成 800×480 彩色预览，用于概览「当前显示」。"""
        with get_db() as db:
            photo = db.get_photo(photo_id)
            if photo is None:
                abort(404)
            placement_mode = normalize_placement_mode(db.get_setting("placement_mode", "any"))
            _, config = resolve_photo_config(db.get_photo_configs(photo_id), placement_mode)
            overlay = get_overlay_options(db, photo=photo, placement_mode=placement_mode)
        if config is None:
            params = default_render_params(placement_mode)
        else:
            params = RenderParams(
                rotation=float(config["rotation"]),
                zoom=float(config["zoom"]),
                center_x=float(config["center_x"]),
                center_y=float(config["center_y"]),
            )
        params = params.normalized()
        key = cache_key(photo["content_hash"], params, overlay=overlay)
        dest = paths.thumbs_dir / f"{photo['content_hash']}_display_{key[:16]}.jpg"
        if not dest.is_file():
            try:
                img = load_image(
                    paths.archive_dir / photo["archive_path"], max_side=RENDER_SOURCE_MAX_SIDE
                )
                rendered = crop_fill(img, params)
                rendered = apply_exif_overlay(
                    rendered, paths.archive_dir / photo["archive_path"], overlay
                )
                dest.parent.mkdir(parents=True, exist_ok=True)
                tmp = dest.with_name(dest.name + ".tmp")
                rendered.save(tmp, format="JPEG", quality=88)
                os.replace(tmp, dest)
            except (RenderError, OSError) as exc:
                logger.warning("生成当前显示预览失败（id=%d）: %s", photo_id, exc)
                abort(404)
        return send_file(dest, mimetype="image/jpeg", max_age=3600)

    @app.get("/photos/<int:photo_id>")
    @login_required
    def photo_detail(photo_id: int) -> Any:
        with get_db() as db:
            photo = db.get_photo(photo_id)
            if photo is None:
                abort(404)
            configs = db.get_photo_configs(photo_id)
            current_id = db.get_state("current_photo_id")
            placement_mode = normalize_placement_mode(db.get_setting("placement_mode", "any"))
        state = _request_state(request.args.get("state"))
        if not state:
            state = placement_mode if placement_mode in ("horizontal", "vertical") else "horizontal"
        with get_db() as db:
            overlay = get_overlay_options(db, photo=photo, state=state)
        watermark_positions = {
            st: normalize_watermark_position(
                photo.get(f"watermark_position_{st}") or photo.get("watermark_position")
            )
            for st in PHOTO_STATES
        }
        exif_taken_at = read_exif_info(paths.archive_dir / photo["archive_path"]).taken_at or ""
        manual_taken_at = normalize_manual_time(photo.get("manual_taken_at"))
        overlay_source_time = exif_taken_at or manual_taken_at
        date_format = overlay.date_format
        exif_overlay_text = (
            format_watermark_text(overlay_source_time, date_format) if overlay_source_time else ""
        )
        state_values = {st: _config_form_values(configs, st) for st in PHOTO_STATES}
        values = state_values[state]
        preview_vertical = state == "vertical"
        is_custom = (
            float(values["rotation"]),
            float(values["zoom"]),
            float(values["center_x"]),
            float(values["center_y"]),
        ) != _default_params_for(state)
        return render_template(
            "photo_edit.html",
            photo=photo,
            configs=configs,
            config=values,
            state=state,
            state_values=state_values,
            configured_states=list(configs.keys()),
            state_labels=PHOTO_STATE_LABELS,
            placement_mode=placement_mode,
            switch_blocked_message=_photo_switch_blocked_message(placement_mode, configs),
            is_current=(current_id is not None and int(current_id) == photo_id),
            is_custom=is_custom,
            preview_vertical=preview_vertical,
            exif_overlay_enabled=overlay.enabled,
            exif_overlay_text=exif_overlay_text,
            overlay_source_time=overlay_source_time,
            date_format=date_format,
            date_format_options=[
                (fmt, WATERMARK_DATE_FORMAT_LABELS.get(fmt, fmt))
                for fmt in WATERMARK_DATE_FORMATS
            ],
            has_exif_time=bool(exif_taken_at),
            exif_taken_at=exif_taken_at,
            manual_taken_at=manual_taken_at,
            manual_taken_date=manual_taken_at[:10] if manual_taken_at else "",
            manual_taken_time=(
                manual_taken_at[11:16] if len(manual_taken_at) > 10 else ""
            ),
            watermark_position=watermark_positions[state],
            watermark_positions=watermark_positions,
        )

    @app.get("/photos/<int:photo_id>/preview")
    @login_required
    def photo_preview(photo_id: int) -> Any:
        state = _request_state(request.args.get("state")) or "horizontal"
        with get_db() as db:
            photo = db.get_photo(photo_id)
            if photo is None:
                abort(404)
            configs = db.get_photo_configs(photo_id)
            overlay = get_overlay_options(db, photo=photo, state=state)
        raw_overlay_position = request.args.get("watermark_position")
        raw_manual_taken_at = request.args.get("manual_taken_at")
        raw_date_format = request.args.get("date_format")
        if (
            raw_overlay_position is not None
            or raw_manual_taken_at is not None
            or raw_date_format is not None
        ):
            overlay = OverlayOptions(
                enabled=overlay.enabled,
                position=normalize_watermark_position(
                    raw_overlay_position if raw_overlay_position is not None else overlay.position
                ),
                vertical=overlay.vertical,
                manual_time=(
                    normalize_manual_time(raw_manual_taken_at)
                    if raw_manual_taken_at is not None
                    else overlay.manual_time
                ),
                date_format=(
                    normalize_date_format(raw_date_format)
                    if raw_date_format is not None
                    else overlay.date_format
                ),
            )
        values = _config_form_values(configs, state)
        try:
            params = RenderParams(
                rotation=float(request.args.get("rotation", values["rotation"])),
                zoom=float(request.args.get("zoom", values["zoom"])),
                center_x=float(request.args.get("center_x", values["center_x"])),
                center_y=float(request.args.get("center_y", values["center_y"])),
            )
            params.validate()
            bmp_path, _ = get_or_convert(
                paths.archive_dir / photo["archive_path"],
                params,
                cache_dir=paths.cache_dir,
                content_hash=photo["content_hash"],
                overlay=overlay,
            )
        except (ValueError, RenderError, OSError) as exc:
            abort(400, description=f"预览生成失败：{exc}")
        with Image.open(bmp_path) as img:
            buffer = io.BytesIO()
            img.convert("RGB").save(buffer, format="PNG")
        return Response(
            buffer.getvalue(),
            mimetype="image/png",
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/photos/<int:photo_id>/update")
    @login_required
    def photo_update(photo_id: int) -> Any:
        verify_csrf()
        state = _request_state(request.form.get("state"))
        if not state:
            if request.form.get("state") not in (None, ""):
                flash("摆放状态无效，未保存。", "error")
                return redirect(url_for("photo_detail", photo_id=photo_id))
            state = "horizontal"
        try:
            params = RenderParams(
                rotation=float(request.form.get("rotation", 0)),
                zoom=float(request.form.get("zoom", 1.0)),
                center_x=float(request.form.get("center_x", 0.5)),
                center_y=float(request.form.get("center_y", 0.5)),
            )
            params.validate()
        except (TypeError, ValueError) as exc:
            flash(f"参数无效：{exc}", "error")
            return redirect(url_for("photo_detail", photo_id=photo_id, state=state))
        norm = params.normalized()
        raw_watermark_position = request.form.get("watermark_position")
        raw_date_format = request.form.get("date_format")
        raw_manual_taken_at = request.form.get("manual_taken_at")
        raw_manual_date = request.form.get("manual_taken_date")
        raw_manual_time = request.form.get("manual_taken_time")
        new_manual_taken_at: str | None = None
        invalid_manual_time = False
        if raw_manual_date is not None or raw_manual_time is not None:
            date_text = (raw_manual_date or "").strip()
            time_text = (raw_manual_time or "").strip()
            if not date_text:
                new_manual_taken_at = ""
                invalid_manual_time = bool(time_text)
            else:
                combined = f"{date_text}T{time_text}" if time_text else date_text
                new_manual_taken_at = normalize_manual_time(combined)
                invalid_manual_time = not new_manual_taken_at
        elif raw_manual_taken_at is not None:
            new_manual_taken_at = normalize_manual_time(raw_manual_taken_at)
            invalid_manual_time = bool(raw_manual_taken_at.strip()) and not new_manual_taken_at
        if invalid_manual_time:
            flash("拍摄时间格式无效，未保存。", "error")
            return redirect(url_for("photo_detail", photo_id=photo_id, state=state))
        watermark_changed = False
        manual_taken_changed = False
        date_format_changed = False
        overlay_enabled = False
        with get_db() as db:
            photo = db.get_photo(photo_id)
            if photo is None:
                abort(404)
            configs_before = db.get_photo_configs(photo_id)
            mode = normalize_placement_mode(db.get_setting("placement_mode", "any"))
            before_effective = _effective_params_tuple(configs_before, mode)
            old_values = _config_form_values(configs_before, state)
            old_state_params = (
                float(old_values["rotation"]),
                float(old_values["zoom"]),
                float(old_values["center_x"]),
                float(old_values["center_y"]),
            )
            state_params_changed = old_state_params != (
                norm.rotation,
                norm.zoom,
                norm.center_x,
                norm.center_y,
            )
            db.set_photo_config(
                photo_id,
                state,
                rotation=norm.rotation,
                zoom=norm.zoom,
                center_x=norm.center_x,
                center_y=norm.center_y,
            )
            watermark_column = (
                "watermark_position_vertical"
                if state == "vertical"
                else "watermark_position_horizontal"
            )
            old_watermark_position = normalize_watermark_position(
                photo.get(watermark_column) or photo.get("watermark_position")
            )
            new_watermark_position = old_watermark_position
            if raw_watermark_position is not None:
                new_watermark_position = normalize_watermark_position(raw_watermark_position)
                if new_watermark_position != old_watermark_position:
                    db.update_photo(photo_id, **{watermark_column: new_watermark_position})
                    watermark_changed = True
            old_manual_taken_at = normalize_manual_time(photo.get("manual_taken_at"))
            if new_manual_taken_at is not None and new_manual_taken_at != old_manual_taken_at:
                db.update_photo(photo_id, manual_taken_at=new_manual_taken_at)
                manual_taken_changed = True
            old_date_format = normalize_date_format(photo.get("date_format"))
            new_date_format = old_date_format
            if raw_date_format is not None:
                new_date_format = normalize_date_format(raw_date_format)
                if new_date_format != old_date_format:
                    db.update_photo(photo_id, date_format=new_date_format)
                    date_format_changed = True
            overlay_enabled = (db.get_setting("exif_overlay_enabled", "0") or "0") == "1"
            after_effective = _effective_params_tuple(db.get_photo_configs(photo_id), mode)
            effective_changed = before_effective != after_effective
            db.add_audit(
                "photo_update",
                _audit_detail(
                    f"id={photo_id} state={state} rotation={norm.rotation} zoom={norm.zoom} "
                    f"center=({norm.center_x},{norm.center_y}) watermark_position={new_watermark_position} "
                    f"manual_taken_at={new_manual_taken_at if new_manual_taken_at is not None else old_manual_taken_at} "
                    f"date_format={new_date_format}"
                ),
            )
        if state_params_changed:
            clear_cache_for(paths.cache_dir, photo["content_hash"])
            logger.info(
                "管理员更新照片 id=%d 状态=%s 调整参数: rotation=%s zoom=%s center=(%s,%s)",
                photo_id,
                state,
                norm.rotation,
                norm.zoom,
                norm.center_x,
                norm.center_y,
            )
        if watermark_changed:
            clear_cache_for(paths.cache_dir, photo["content_hash"])
            logger.info(
                "管理员更新照片 id=%d 状态=%s 水印位置: %s",
                photo_id,
                state,
                new_watermark_position,
            )
        if manual_taken_changed:
            clear_cache_for(paths.cache_dir, photo["content_hash"])
            logger.info(
                "管理员更新照片 id=%d 手动拍摄时间: %s",
                photo_id,
                new_manual_taken_at or "（空）",
            )
        if date_format_changed:
            clear_cache_for(paths.cache_dir, photo["content_hash"])
            logger.info(
                "管理员更新照片 id=%d 日期格式: %s",
                photo_id,
                new_date_format,
            )
        _schedule_backup()
        flash("已保存调整。", "success")
        # 仅当当前摆放模式下生效的画面参数/水印位置/手动时间/日期格式变化、且屏幕当前显示的正是这张照片时才自动重刷
        if (
            effective_changed
            or (watermark_changed and overlay_enabled)
            or (manual_taken_changed and overlay_enabled)
            or (date_format_changed and overlay_enabled)
        ):
            _redisplay_if_current(photo_id)
        return redirect(url_for("photo_detail", photo_id=photo_id, state=state))

    @app.post("/photos/<int:photo_id>/reset")
    @login_required
    def photo_reset(photo_id: int) -> Any:
        verify_csrf()
        state = _request_state(request.form.get("state")) or "horizontal"
        with get_db() as db:
            photo = db.get_photo(photo_id)
            if photo is None:
                abort(404)
            configs_before = db.get_photo_configs(photo_id)
            mode = normalize_placement_mode(db.get_setting("placement_mode", "any"))
            before_effective = _effective_params_tuple(configs_before, mode)
            existing = configs_before.get(state)
            state_params_changed = False
            defaults = _default_params_for(state)
            if existing is not None:
                old_params = (
                    float(existing["rotation"]),
                    float(existing["zoom"]),
                    float(existing["center_x"]),
                    float(existing["center_y"]),
                )
                state_params_changed = old_params != defaults
                db.set_photo_config(
                    photo_id,
                    state,
                    rotation=defaults[0],
                    zoom=defaults[1],
                    center_x=defaults[2],
                    center_y=defaults[3],
                )
            after_effective = _effective_params_tuple(db.get_photo_configs(photo_id), mode)
            effective_changed = before_effective != after_effective
            db.add_audit("photo_reset", _audit_detail(f"id={photo_id} state={state}"))
        if state_params_changed:
            clear_cache_for(paths.cache_dir, photo["content_hash"])
            logger.info("管理员恢复照片 id=%d 状态=%s 默认调整参数", photo_id, state)
        _schedule_backup()
        flash("已恢复默认调整。", "success")
        if effective_changed:
            _redisplay_if_current(photo_id)
        return redirect(url_for("photo_detail", photo_id=photo_id, state=state))

    @app.post("/photos/<int:photo_id>/config/clear")
    @login_required
    def photo_config_clear(photo_id: int) -> Any:
        verify_csrf()
        state = _request_state(request.form.get("state"))
        if not state:
            flash("摆放状态无效，未清除。", "error")
            return redirect(url_for("photo_detail", photo_id=photo_id))
        with get_db() as db:
            photo = db.get_photo(photo_id)
            if photo is None:
                abort(404)
            configs_before = db.get_photo_configs(photo_id)
            mode = normalize_placement_mode(db.get_setting("placement_mode", "any"))
            before_effective = _effective_params_tuple(configs_before, mode)
            existed = state in configs_before
            if existed:
                db.delete_photo_config(photo_id, state)
            after_effective = _effective_params_tuple(db.get_photo_configs(photo_id), mode)
            effective_changed = before_effective != after_effective
            db.add_audit("photo_config_clear", _audit_detail(f"id={photo_id} state={state}"))
        if effective_changed:
            clear_cache_for(paths.cache_dir, photo["content_hash"])
        _schedule_backup()
        flash("已清除该状态的设置。" if existed else "该状态尚未设置，无需清除。", "success")
        if effective_changed:
            _redisplay_if_current(photo_id)
        return redirect(url_for("photo_detail", photo_id=photo_id, state=state))

    @app.post("/photos/<int:photo_id>/toggle")
    @login_required
    def photo_toggle(photo_id: int) -> Any:
        verify_csrf()
        with get_db() as db:
            photo = db.get_photo(photo_id)
            if photo is None:
                abort(404)
            new_value = 0 if photo["enabled"] else 1
            db.update_photo(photo_id, enabled=new_value)
            db.add_audit("photo_toggle", _audit_detail(f"id={photo_id} enabled={new_value}"))
            current_id = db.get_state("current_photo_id")
            try:
                disabled_current = new_value == 0 and current_id is not None and int(current_id) == int(photo_id)
            except (TypeError, ValueError):
                disabled_current = False
        logger.info("管理员%s照片 id=%d", "启用" if new_value else "停用", photo_id)
        _schedule_backup()
        if disabled_current:
            # 停用的是当前显示照片：立即预选下一张启用照片并后台刷屏，无可用照片时走默认图兜底
            switch_manager.submit(_switch_request("next", "next"))
            logger.info("停用当前显示照片 id=%d，已触发切换下一张", photo_id)
            flash("已停用该照片，正在切换到其他照片。", "success")
        else:
            flash("已启用该照片。" if new_value else "已停用该照片。", "success")
        return redirect(url_for("photos_page", filter=request.form.get("filter", "all"), page=request.form.get("page", 1)))

    @app.post("/photos/<int:photo_id>/show")
    @login_required
    def photo_show(photo_id: int) -> Any:
        verify_csrf()
        next_url = request.form.get("next") or ""
        if (
            not next_url.startswith("/")
            or next_url.startswith("//")
            or "\r" in next_url
            or "\n" in next_url
        ):
            next_url = url_for("photo_detail", photo_id=photo_id)
        with get_db() as db:
            photo = db.get_photo(photo_id)
            if photo is None:
                abort(404)
            configs = db.get_photo_configs(photo_id)
            placement_mode = normalize_placement_mode(db.get_setting("placement_mode", "any"))
        blocked_message = _photo_switch_blocked_message(placement_mode, configs)
        if blocked_message:
            flash(blocked_message, "warning")
            return redirect(next_url)
        _audit("photo_show", _audit_detail(f"id={photo_id}"))
        # 统一切换接口：立即更新当前照片并排队，旧任务会被取消/跳过
        switch_manager.submit(_switch_request("photo", "redisplay", photo_id=photo_id))
        return redirect(next_url)

    # ---- 操作（立即刷新 / 换下一张 / 立即同步 / 重新转码 / 重刷当前图）----

    def _dispatch_action(
        label: str,
        job: Callable[[], Any],
        describe: Callable[[Any], tuple[str, str]],
        *,
        announce: bool = True,
    ) -> None:
        box: dict[str, Any] = {}

        def task() -> None:
            try:
                box["result"] = job()
            except Exception as exc:  # noqa: BLE001 - 后台任务异常转为提示
                logger.exception("后台操作「%s」执行失败", label)
                box["error"] = str(exc)

        executor(task)
        if not announce:
            return
        if "error" in box:
            flash(f"「{label}」失败：{box['error']}", "error")
        elif "result" in box:
            message, category = describe(box["result"])
            flash(message, category)
        else:
            flash(f"已开始执行「{label}」，稍后刷新本页查看结果。", "success")

    def _redisplay_if_current(photo_id: int, *, label: str = "自动重刷") -> bool:
        """仅当屏幕当前显示的正是该照片时，按最新参数重新转码并重刷。"""
        with get_db() as db:
            current_id = db.get_state("current_photo_id")
        try:
            matches = current_id is not None and int(current_id) == int(photo_id)
        except (TypeError, ValueError):
            matches = False
        if not matches:
            return False
        switch_manager.submit(_switch_request("redisplay", "redisplay", photo_id=int(photo_id)))
        return True

    def _refresh_after_sync_for_current(report: Any) -> str:
        """同步后处理当前显示照片：内容更新则按新内容重刷，已被移除则立即切换到其他照片。"""
        if report is None:
            return ""
        updated_ids = {int(i) for i in (getattr(report, "updated_ids", None) or [])}
        removed_ids = {int(i) for i in (getattr(report, "removed_ids", None) or [])}
        if not updated_ids and not removed_ids:
            return ""
        with get_db() as db:
            current_id = db.get_state("current_photo_id")
            try:
                current = int(current_id) if current_id is not None else None
            except (TypeError, ValueError):
                current = None
            if current is None:
                return ""
            if current in removed_ids:
                db.set_state("current_photo_id", None)
                removed_current = True
            else:
                removed_current = False
        if removed_current:
            switch_manager.submit(_switch_request("next", "sync"))
            logger.info("同步检测到当前照片 id=%d 已被移除，已触发切换下一张", current)
            return "；当前显示照片已被移除，正在切换到其他照片"
        if current in updated_ids:
            switch_manager.submit(_switch_request("redisplay", "sync", photo_id=current))
            logger.info("同步检测到当前照片 id=%d 内容更新，已触发重刷", current)
            return "；当前显示照片内容已更新，正在重刷"
        return ""

    @app.post("/actions/refresh")
    @login_required
    def action_refresh() -> Any:
        verify_csrf()
        _audit("action_refresh")
        switch_manager.submit(_switch_request("refresh", "manual_refresh", do_sync=True))
        flash("已开始同步 OneDrive 并换一张，同步完成后会自动刷屏。", "success")
        return redirect(url_for("index"))

    @app.post("/actions/next")
    @login_required
    def action_next() -> Any:
        verify_csrf()
        _audit("action_next")
        # 统一切换接口：立即预选下一张并更新当前照片，连续调用取消旧排队任务
        switch_manager.submit(_switch_request("next", "next"))
        if request.headers.get("X-Requested-With") == "fetch":
            with get_db() as db:
                mode = normalize_placement_mode(db.get_setting("placement_mode", "any"))
                current_id, current_payload = _overview_photo_payload(db, mode)
            return jsonify(
                {
                    "ok": True,
                    "current_photo_id": current_id,
                    "current_photo": current_payload,
                }
            )
        flash("已开始换下一张，画面刷新生效需要一点时间。", "success")
        return redirect(url_for("index"))

    @app.post("/actions/toggle-pause")
    @login_required
    def action_toggle_pause() -> Any:
        verify_csrf()
        with get_db() as db:
            paused = (db.get_setting("auto_refresh_paused", "0") or "0") == "1"
            new_paused = not paused
            db.set_setting("auto_refresh_paused", "1" if new_paused else "0")
            db.add_audit("auto_refresh_pause", _audit_detail(f"paused={int(new_paused)}"))
        logger.info("管理员%s自动轮播", "暂停" if new_paused else "恢复")
        _schedule_backup()
        if new_paused:
            flash("已暂停自动轮播，定时刷新会跳过；手动操作仍可正常使用。", "success")
        else:
            flash("已恢复自动轮播。", "success")
        return redirect(url_for("index"))

    @app.post("/actions/placement-mode")
    @login_required
    def action_placement_mode() -> Any:
        verify_csrf()
        payload = request.get_json(silent=True) if request.is_json else None
        if isinstance(payload, dict):
            raw = payload.get("placement_mode")
        else:
            raw = request.form.get("placement_mode")
        mode = (raw or "").strip().lower()
        if mode not in ("any", "horizontal", "vertical"):
            return jsonify({"ok": False, "message": "摆放模式无效"}), 400
        action: str | None = None
        target_id: int | None = None
        with get_db() as db:
            previous = normalize_placement_mode(db.get_setting("placement_mode", "any"))
            db.set_setting("placement_mode", mode)
            db.add_audit("placement_mode_update", _audit_detail(f"mode={mode}"))
            action, target_id = _placement_change_plan(db, previous, mode)
        refresh_needed = action == "refresh"
        redisplay_needed = action == "redisplay" and target_id is not None
        if refresh_needed:
            switch_manager.submit(
                _switch_request("placement_refresh", "placement_mode", placement_mode=mode)
            )
        elif redisplay_needed:
            switch_manager.submit(
                _switch_request("redisplay", "placement_mode", photo_id=int(target_id))
            )
        _schedule_backup()
        with get_db() as db:
            new_current_id, current_payload = _overview_photo_payload(db, mode)
        return jsonify(
            {
                "ok": True,
                "placement_mode": mode,
                "refresh_started": refresh_needed,
                "redisplay_started": redisplay_needed,
                "current_photo_id": new_current_id,
                "current_photo": current_payload,
            }
        )

    @app.post("/actions/sync")
    @login_required
    def action_sync() -> Any:
        verify_csrf()
        is_fetch = request.headers.get("X-Requested-With") == "fetch"
        next_url = request.form.get("next") or ""
        if (
            not next_url.startswith("/")
            or next_url.startswith("//")
            or "\r" in next_url
            or "\n" in next_url
        ):
            next_url = url_for("index")
        app_config = load_app_config(paths.app_config_file)
        _audit("action_sync")
        if not app_config.rclone_source:
            message = "尚未配置相册目录（rclone_source），请先到「设置 → 相册目录」选择 OneDrive 文件夹。"
            if is_fetch:
                return jsonify({"ok": False, "message": message}), 400
            flash(message, "warning")
            return redirect(next_url)

        if is_fetch:
            job = _start_sync_job()
            logger.info("管理员触发 OneDrive 同步任务 job=%s status=%s", job["job_id"], job["status"])
            return jsonify(_sync_job_payload(job, active=True)), 202

        def job() -> Any:
            result = run_sync(
                paths,
                rclone_source=app_config.rclone_source,
                rclone_bin=app_config.rclone_bin,
                rclone_config=app_config.rclone_config,
                sync_timeout=app_config.sync_timeout,
                sync_runner=app.config.get("SYNC_RUNNER"),
            )
            sync_result, report, busy = result
            notice = ""
            if not busy and sync_result is not None and sync_result.ok:
                notice = _refresh_after_sync_for_current(report)
            return result, notice

        def describe(result: Any) -> tuple[str, str]:
            (sync_result, report, busy), notice = result
            if busy:
                return (f"「同步 OneDrive」未执行：{busy}", "warning")
            if sync_result is None:
                return ("「同步 OneDrive」失败：未执行同步", "error")
            if sync_result.ok:
                extra = f"（照片库：{report.summary()}）" if report is not None else ""
                message = f"「同步 OneDrive」完成，耗时 {sync_result.duration:.1f}s{extra}{notice}"
                return (message, "success")
            hint = "；OneDrive 授权可能已失效，请到「OneDrive 授权」重新授权" if sync_result.error_type == "auth" else ""
            return (f"「同步 OneDrive」失败（{sync_result.error_type}）：{sync_result.message}{hint}", "error")

        _dispatch_action("同步 OneDrive", job, describe)
        return redirect(next_url)

    @app.get("/actions/sync-jobs/<job_id>")
    @login_required
    def action_sync_job(job_id: str) -> Any:
        with sync_jobs_lock:
            job = dict(sync_jobs[job_id]) if job_id in sync_jobs else None
        if job is None:
            return jsonify({"ok": False, "message": "同步任务不存在或已过期。"}), 404
        return jsonify(_sync_job_payload(job))

    @app.get("/actions/sync-current")
    @login_required
    def action_sync_current() -> Any:
        """页面刷新后恢复正在运行的同步任务状态。"""
        with sync_jobs_lock:
            active_job = None
            for job in sync_jobs.values():
                if job.get("status") in ("queued", "running"):
                    active_job = dict(job)
                    break
        if active_job is None:
            return jsonify({"ok": True, "active": False})
        return jsonify(_sync_job_payload(active_job, active=True))

    # ---- 日志 ----

    @app.get("/logs")
    @login_required
    def logs_page() -> Any:
        lines = _clamp_int(request.args.get("lines"), 300, 1, 5000)
        level = (request.args.get("level") or "").upper()
        if level not in ("INFO", "WARNING", "ERROR"):
            level = ""
        auto = request.args.get("auto") == "1"
        entries = read_log_lines(paths.log_file, lines=lines, level=level)
        return render_template(
            "logs.html",
            lines=entries,
            level=level,
            lines_count=lines,
            auto=auto,
        )

    @app.get("/logs/download")
    @login_required
    def logs_download() -> Any:
        if not paths.log_file.is_file():
            abort(404)
        return send_file(
            paths.log_file,
            as_attachment=True,
            download_name="photoframe.log",
            mimetype="text/plain",
        )

    # ---- 设置 ----

    def _settings_snapshot() -> dict[str, str]:
        with get_db() as db:
            snapshot = {
                key: db.get_setting(key) or ""
                for key in (
                    "refresh_interval_hours",
                    "quiet_start",
                    "quiet_end",
                    "selection_mode",
                    "placement_mode",
                    "auto_sync",
                    "exif_overlay_enabled",
                    "default_image",
                    "admin_username",
                )
            }
        snapshot["exif_overlay_enabled"] = snapshot.get("exif_overlay_enabled") or "0"
        return snapshot

    @app.get("/settings")
    @login_required
    def settings_page() -> Any:
        app_config = load_app_config(paths.app_config_file)
        with get_db() as db:
            backup_status = {
                "initialized": bool(db.get_state("backup_initialized", False)),
                "last_upload_at": db.get_state("backup_last_upload_at"),
                "last_restore_at": db.get_state("backup_last_restore_at"),
                "last_restore_summary": db.get_state("backup_last_restore_summary"),
                "last_import_at": db.get_state("backup_last_import_at"),
                "last_import_summary": db.get_state("backup_last_import_summary"),
                "last_error": db.get_state("backup_last_error"),
            }
        backup_path = ""
        if app_config.rclone_source:
            try:
                backup_path = remote_backup_path(app_config.rclone_source)
            except ValueError:
                backup_path = ""
        return render_template(
            "settings.html",
            settings=_settings_snapshot(),
            rclone_source=app_config.rclone_source,
            rclone_bin=app_config.rclone_bin,
            rclone_config=str(app_config.rclone_config) if app_config.rclone_config else "",
            display_mode=app_config.display_mode,
            backup_status=backup_status,
            backup_path=backup_path,
        )

    @app.post("/settings/general")
    @login_required
    def settings_general() -> Any:
        verify_csrf()
        interval_raw = (request.form.get("refresh_interval_hours") or "").strip()
        quiet_start = (request.form.get("quiet_start") or "").strip()
        quiet_end = (request.form.get("quiet_end") or "").strip()
        selection_mode = (request.form.get("selection_mode") or "shuffle").strip()
        placement_raw = request.form.get("placement_mode")
        placement_mode = (placement_raw or "").strip().lower() if placement_raw is not None else None
        auto_sync = "1" if request.form.get("auto_sync") in ("1", "on", "true") else "0"
        exif_overlay_enabled = (
            "1" if request.form.get("exif_overlay_enabled") in ("1", "on", "true") else "0"
        )
        try:
            interval = int(interval_raw)
            if not (1 <= interval <= 24):
                raise ValueError("刷新间隔必须在 1–24 小时之间")
            parse_hhmm(quiet_start)
            parse_hhmm(quiet_end)
            if selection_mode not in ("shuffle", "random"):
                raise ValueError("选图模式只能是 shuffle 或 random")
            if placement_mode is not None and placement_mode not in ("any", "horizontal", "vertical"):
                raise ValueError("摆放模式只能是 any、horizontal 或 vertical")
        except ValueError as exc:
            flash(f"设置无效：{exc}", "error")
            return redirect(url_for("settings_page"))
        placement_action: str | None = None
        placement_target_id: int | None = None
        overlay_changed = False
        overlay_target_id: int | None = None
        with get_db() as db:
            previous_placement = normalize_placement_mode(db.get_setting("placement_mode", "any"))
            previous_overlay_enabled = (db.get_setting("exif_overlay_enabled", "0") or "0") == "1"
            if placement_mode is None:
                placement_mode = previous_placement
            db.set_setting("refresh_interval_hours", str(interval))
            db.set_setting("quiet_start", quiet_start)
            db.set_setting("quiet_end", quiet_end)
            db.set_setting("selection_mode", selection_mode)
            db.set_setting("placement_mode", placement_mode)
            db.set_setting("auto_sync", auto_sync)
            db.set_setting("exif_overlay_enabled", exif_overlay_enabled)
            db.add_audit(
                "settings_update",
                _audit_detail(
                    f"interval={interval} quiet={quiet_start}-{quiet_end} mode={selection_mode} "
                    f"placement={placement_mode} auto_sync={auto_sync} "
                    f"exif_overlay={exif_overlay_enabled}"
                ),
            )
            # 切换摆放模式：当前照片缺少新状态配置则刷新换图；支持新状态则按新参数重新渲染刷屏
            placement_action, placement_target_id = _placement_change_plan(
                db, previous_placement, placement_mode
            )
            overlay_changed = previous_overlay_enabled != (exif_overlay_enabled == "1")
            if placement_action is None and overlay_changed:
                current_id = db.get_state("current_photo_id")
                if current_id is not None:
                    try:
                        overlay_target_id = int(current_id)
                    except (TypeError, ValueError):
                        overlay_target_id = None
        logger.info(
            "管理员更新设置: 间隔=%dh 静音=%s-%s 选图=%s 摆放=%s 自动同步=%s EXIF时间水印=%s",
            interval,
            quiet_start,
            quiet_end,
            selection_mode,
            placement_mode,
            auto_sync,
            exif_overlay_enabled,
        )
        flash("设置已保存。", "success")
        if placement_action == "refresh":
            switch_manager.submit(
                _switch_request("placement_refresh", "placement_mode", placement_mode=placement_mode)
            )
        elif placement_action == "redisplay" and placement_target_id is not None:
            switch_manager.submit(
                _switch_request("redisplay", "placement_mode", photo_id=int(placement_target_id))
            )
        elif overlay_changed and overlay_target_id is not None:
            switch_manager.submit(
                _switch_request("redisplay", "exif_overlay", photo_id=int(overlay_target_id))
            )
        _schedule_backup()
        return redirect(url_for("settings_page"))

    @app.post("/settings/password")
    @login_required
    def settings_password() -> Any:
        verify_csrf()
        current_password = request.form.get("current_password") or ""
        username = (request.form.get("username") or "").strip() or "admin"
        new_password = request.form.get("new_password") or ""
        confirm = request.form.get("confirm_password") or ""
        with get_db() as db:
            stored_hash = db.get_setting("admin_password_hash") or ""
            if not stored_hash or not check_password_hash(stored_hash, current_password):
                flash("当前密码不正确，未修改。", "error")
                return redirect(url_for("settings_page"))
            if len(new_password) < 6:
                flash("新密码长度至少 6 位。", "error")
                return redirect(url_for("settings_page"))
            if new_password != confirm:
                flash("两次输入的新密码不一致。", "error")
                return redirect(url_for("settings_page"))
            db.set_setting("admin_username", username)
            db.set_setting("admin_password_hash", generate_password_hash(new_password))
            db.add_audit("password_change", _audit_detail(f"username={username}"))
        session["admin_username"] = username
        logger.info("管理员修改了后台账号密码（username=%s）", username)
        _schedule_backup()
        flash("后台账号密码已更新。", "success")
        return redirect(url_for("settings_page"))

    @app.post("/settings/reset-crops")
    @login_required
    def settings_reset_crops() -> Any:
        verify_csrf()
        with get_db() as db:
            photos = db.all_photos()
            mode = normalize_placement_mode(db.get_setting("placement_mode", "any"))
            current_id = db.get_state("current_photo_id")
            current_photo = None
            if current_id is not None:
                try:
                    current_photo = db.get_photo(int(current_id))
                except (TypeError, ValueError):
                    current_photo = None
            default_effective = _default_params_for(mode)
            current_before = default_effective
            if current_photo is not None:
                current_before = _effective_params_tuple(
                    db.get_photo_configs(int(current_photo["id"])), mode
                )
            db.reset_photo_configs()
            db.add_audit("reset_all_crops", _audit_detail(f"count={len(photos)}"))
        for photo in photos:
            clear_cache_for(paths.cache_dir, photo["content_hash"])
        logger.info("管理员将全部 %d 张照片恢复默认调整（保留启用状态）", len(photos))
        _schedule_backup()
        flash(f"已把全部 {len(photos)} 张照片恢复默认调整。", "success")
        if current_photo is not None and current_before != default_effective:
            _redisplay_if_current(int(current_photo["id"]))
        return redirect(url_for("settings_page"))

    @app.post("/settings/clear-cache")
    @login_required
    def settings_clear_cache() -> Any:
        verify_csrf()
        removed = clear_cache(paths.cache_dir)
        _audit("clear_cache", f"removed={removed}")
        logger.info("管理员清空转码缓存（删除 %d 个文件）", removed)
        flash(f"已清空缓存（{removed} 个文件）。", "success")
        return redirect(url_for("settings_page"))

    @app.post("/settings/default-image")
    @login_required
    def settings_default_image() -> Any:
        verify_csrf()
        upload = request.files.get("default_image")
        if upload is None or not upload.filename:
            flash("请选择默认图文件。", "error")
            return redirect(url_for("settings_page"))
        suffix = Path(upload.filename).suffix.lower()
        if suffix not in IMAGE_EXTENSIONS:
            flash(f"默认图格式不支持（支持 {' / '.join(IMAGE_EXTENSIONS)}）。", "error")
            return redirect(url_for("settings_page"))
        raw = upload.read(MAX_IMAGE_BYTES + 1)
        if len(raw) > MAX_IMAGE_BYTES:
            flash("默认图文件超过 50MB 上限。", "error")
            return redirect(url_for("settings_page"))
        tmp_input = paths.data_dir / f"default_upload{suffix}"
        tmp_input.write_bytes(raw)
        try:
            rendered = render_image(tmp_input, RenderParams())
            target = paths.data_dir / "default.bmp"
            write_bmp(rendered, target)
        except (RenderError, ValueError, OSError) as exc:
            flash(f"默认图处理失败：{exc}", "error")
            return redirect(url_for("settings_page"))
        finally:
            try:
                tmp_input.unlink(missing_ok=True)
            except OSError:
                pass
        with get_db() as db:
            db.set_setting("default_image", "default.bmp")
            db.add_audit("default_image_update", _audit_detail(f"filename={upload.filename}"))
        logger.info("管理员更新了默认图（来源文件 %s）", upload.filename)
        _schedule_backup()
        flash("默认图已更新。", "success")
        return redirect(url_for("settings_page"))

    @app.post("/settings/rclone-source")
    @login_required
    def settings_rclone_source() -> Any:
        verify_csrf()
        source = (request.form.get("source") or "").strip()
        try:
            remote, folder = parse_rclone_source(source)
        except ValueError as exc:
            flash(f"相册目录无效：{exc}", "error")
            return redirect(url_for("folders_page"))
        normalized = f"{remote}:{folder}" if folder else f"{remote}:"
        previous_source = load_app_config(paths.app_config_file).rclone_source
        try:
            update_app_config(paths.app_config_file, {"rclone_source": normalized})
        except (ValueError, OSError) as exc:
            flash(f"保存 config.yaml 失败：{exc}", "error")
            return redirect(url_for("folders_page"))
        _audit("rclone_source_update", f"source={normalized}")
        logger.info("管理员更新 OneDrive 相册目录: %s", normalized)
        with get_db() as db:
            need_sync = normalized != previous_source or not bool(
                db.get_state("backup_initialized", False)
            )
        if not need_sync:
            _schedule_backup()
            flash(f"相册目录已保存：{normalized}。可点击「立即同步」拉取照片。", "success")
            return redirect(url_for("settings_page"))

        app_config = load_app_config(paths.app_config_file)

        def sync_job() -> None:
            try:
                run_sync(
                    paths,
                    rclone_source=app_config.rclone_source,
                    rclone_bin=app_config.rclone_bin,
                    rclone_config=app_config.rclone_config,
                    sync_timeout=app_config.sync_timeout,
                    sync_runner=app.config.get("SYNC_RUNNER"),
                )
            except Exception:  # noqa: BLE001 - 后台同步失败只记录日志
                logger.exception("保存相册目录后的自动同步失败")

        executor(sync_job)
        flash(
            f"相册目录已保存：{normalized}。正在自动同步照片并恢复云端备份，稍后刷新页面查看结果。",
            "success",
        )
        return redirect(url_for("settings_page"))

    @app.post("/settings/backup-now")
    @login_required
    def settings_backup_now() -> Any:
        verify_csrf()
        app_config = load_app_config(paths.app_config_file)
        _audit("backup_now")
        if not app_config.rclone_source:
            flash("尚未配置相册目录（rclone_source），无法备份到 OneDrive。", "warning")
            return redirect(url_for("settings_page"))

        def job() -> Any:
            lock = FileLock(paths.lock_path)
            if not lock.acquire():
                return (False, "正在刷新，请稍后再试")
            try:
                with get_db() as db:
                    payload = build_backup_payload(db, paths)
                ok, message = upload_backup(
                    app_config.rclone_source,
                    payload,
                    paths,
                    rclone_bin=app_config.rclone_bin,
                    config_path=app_config.rclone_config,
                    timeout=min(int(app_config.sync_timeout), 300),
                    runner=app.config.get("SYNC_RUNNER"),
                )
                with get_db() as db:
                    if ok:
                        db.set_state("backup_last_upload_at", datetime.now().isoformat(timespec="seconds"))
                        db.set_state("backup_last_error", "")
                        db.set_state("backup_initialized", True)
                    else:
                        db.set_state("backup_last_error", message)
                return (ok, message)
            finally:
                lock.release()

        def describe(result: Any) -> tuple[str, str]:
            ok, message = result
            if ok:
                return ("已把运行配置与照片设置备份到 OneDrive。", "success")
            return (f"备份到 OneDrive 失败：{message}", "error")

        _dispatch_action("备份到 OneDrive", job, describe)
        return redirect(url_for("settings_page"))

    @app.get("/settings/backup/export")
    @login_required
    def settings_backup_export() -> Any:
        with get_db() as db:
            payload = build_backup_payload(db, paths)
            db.add_audit("backup_export", _audit_detail())
        body = json.dumps(payload, ensure_ascii=False, indent=2)
        filename = f"ievan-backup-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json"
        resp = Response(body, mimetype="application/json")
        resp.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
        resp.headers["Cache-Control"] = "no-store"
        logger.info("管理员导出了备份文件 %s（含运行配置、照片设置与 rclone 配置）", filename)
        return resp

    @app.post("/settings/backup/import")
    @login_required
    def settings_backup_import() -> Any:
        verify_csrf()
        upload = request.files.get("backup_file")
        if upload is None or not upload.filename:
            flash("请选择备份文件（ievan-backup*.json）。", "error")
            return redirect(url_for("settings_page"))
        raw = upload.read(MAX_BACKUP_UPLOAD_BYTES + 1)
        if len(raw) > MAX_BACKUP_UPLOAD_BYTES:
            flash("备份文件过大，不应超过 10MB。", "error")
            return redirect(url_for("settings_page"))
        try:
            text = raw.decode("utf-8-sig")
            payload = validate_backup_payload(json.loads(text))
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            flash(f"备份文件无效：{exc}", "error")
            return redirect(url_for("settings_page"))
        _audit("backup_import", f"file={upload.filename}")

        def job() -> dict[str, Any]:
            # 先恢复设置、账号、WiFi、默认图与 rclone 配置/相册目录，再同步照片并二次套用照片参数
            with get_db() as db:
                # 导入期间禁止 _backup_after_sync 用云端旧备份覆盖本地
                db.set_state("backup_initialized", True)
                apply_backup_payload(db, paths, payload, restore_rclone=True)
            app_config = load_app_config(paths.app_config_file)
            sync_result = None
            sync_message = ""
            if app_config.rclone_source:
                sync_result, _scan, busy = run_sync(
                    paths,
                    rclone_source=app_config.rclone_source,
                    rclone_bin=app_config.rclone_bin,
                    rclone_config=app_config.rclone_config,
                    sync_timeout=app_config.sync_timeout,
                    sync_runner=app.config.get("SYNC_RUNNER"),
                    backup_after_sync=False,
                )
                if busy:
                    sync_message = "照片同步未执行（正在刷新）"
            now_iso = datetime.now().isoformat(timespec="seconds")
            with get_db() as db:
                report = apply_backup_payload(db, paths, payload, restore_rclone=False)
                summary = report.summary()
                db.set_state("backup_last_import_at", now_iso)
                db.set_state("backup_last_import_summary", summary)
                db.set_state("backup_initialized", True)
                db.add_audit("backup_imported", summary)
            uploaded = False
            upload_error = ""
            if app_config.rclone_source:
                app_config = load_app_config(paths.app_config_file)
                lock = FileLock(paths.lock_path)
                if lock.acquire():
                    try:
                        with get_db() as db:
                            current_payload = build_backup_payload(db, paths)
                        uploaded, upload_error = upload_backup(
                            app_config.rclone_source,
                            current_payload,
                            paths,
                            rclone_bin=app_config.rclone_bin,
                            config_path=app_config.rclone_config,
                            timeout=min(int(app_config.sync_timeout), 300),
                            runner=app.config.get("SYNC_RUNNER"),
                        )
                        with get_db() as db:
                            if uploaded:
                                db.set_state("backup_last_upload_at", now_iso)
                                db.set_state("backup_last_error", "")
                            else:
                                db.set_state("backup_last_error", upload_error)
                    finally:
                        lock.release()
                else:
                    upload_error = "正在刷新，未立即上传"
            return {
                "report": report,
                "sync_result": sync_result,
                "sync_message": sync_message,
                "uploaded": uploaded,
                "upload_error": upload_error,
            }

        def describe(result: dict[str, Any]) -> tuple[str, str]:
            report = result["report"]
            message = f"备份已导入：{report.summary()}。"
            sync_result = result["sync_result"]
            if sync_result is not None and not sync_result.ok:
                message += f" 照片同步失败（{sync_result.error_type}）：{sync_result.message}。"
            elif result["sync_message"]:
                message += f" {result['sync_message']}。"
            if result["uploaded"]:
                message += " 已同步更新 OneDrive 备份。"
            elif result["upload_error"]:
                message += f" 备份上传未完成：{result['upload_error']}。"
            return (message, "success")

        _dispatch_action("导入备份", job, describe)
        return redirect(url_for("settings_page"))

    @app.get("/settings/folders")
    @login_required
    def folders_page() -> Any:
        app_config = load_app_config(paths.app_config_file)
        current_source = app_config.rclone_source
        remote = DEFAULT_REMOTE
        if current_source and ":" in current_source:
            remote = current_source.split(":", 1)[0] or DEFAULT_REMOTE
        try:
            folder = sanitize_folder_path(request.args.get("path", ""))
        except ValueError as exc:
            flash(f"目录路径无效：{exc}", "error")
            folder = ""
        folders, error = list_remote_folders(
            app_config, remote, folder, runner=app.config.get("SYNC_RUNNER")
        )
        breadcrumbs: list[dict[str, str]] = [{"name": remote, "path": ""}]
        if folder:
            accumulated: list[str] = []
            for part in folder.split("/"):
                accumulated.append(part)
                breadcrumbs.append({"name": part, "path": "/".join(accumulated)})
        parent = "/".join(folder.split("/")[:-1]) if folder else None
        target_source = f"{remote}:{folder}" if folder else f"{remote}:"
        return render_template(
            "folders.html",
            folders=folders,
            error=error,
            folder=folder,
            parent=parent,
            remote=remote,
            current_source=current_source,
            target_source=target_source,
            breadcrumbs=breadcrumbs,
        )

    # ---- WiFi ----

    def _wifi_runner() -> Callable[..., Any] | None:
        return app.config.get("WIFI_RUNNER")

    def _apply_wifi_async(action_label: str) -> None:
        with get_db() as db:
            networks = db.list_wifi_networks()
        try:
            wifi_mod.write_wifi_config(paths, networks)
        except OSError as exc:
            flash(f"WiFi 配置写入失败：{exc}", "error")
            return
        if not wifi_mod.helper_installed():
            flash(
                "WiFi 配置已保存；尚未安装 WiFi 助手，请在电脑上运行 deploy/setup_wifi_helper.py 完成一次性安装。",
                "warning",
            )
            return

        def job() -> Any:
            ok, message = wifi_mod.apply_wifi_config(
                paths, networks, runner=_wifi_runner()
            )
            with get_db() as db:
                db.set_state(
                    "wifi_last_apply",
                    {
                        "ok": ok,
                        "message": message,
                        "at": datetime.now().isoformat(timespec="seconds"),
                    },
                )
            logger.info("WiFi 配置应用%s：%s", "成功" if ok else "失败", message)
            return (ok, message)

        def describe(result: Any) -> tuple[str, str]:
            ok, message = result
            if ok:
                return (f"WiFi 配置已应用：{message}" if message else "WiFi 配置已应用。", "success")
            return (f"WiFi 配置应用失败：{message}", "error")

        _dispatch_action(action_label, job, describe)

    def _apply_ap_async() -> None:
        with get_db() as db:
            networks = db.list_wifi_networks()
        config = wifi_mod.load_wifi_config(paths)
        ap = config["ap"]
        if not wifi_mod.helper_installed():
            flash(
                "热点设置已保存；尚未安装 WiFi 助手，请在电脑上运行 deploy/setup_wifi_helper.py 完成一次性安装。",
                "warning",
            )
            return

        def job() -> Any:
            ok, message = wifi_mod.apply_ap_config(
                paths, networks, ap, runner=_wifi_runner()
            )
            with get_db() as db:
                db.set_state(
                    "wifi_ap_last_apply",
                    {
                        "ok": ok,
                        "message": message,
                        "at": datetime.now().isoformat(timespec="seconds"),
                    },
                )
            logger.info("兜底热点设置应用%s：%s", "成功" if ok else "失败", message)
            return (ok, message)

        def describe(result: Any) -> tuple[str, str]:
            ok, message = result
            if ok:
                return (f"兜底热点设置已应用：{message}" if message else "兜底热点设置已应用。", "success")
            return (f"兜底热点设置应用失败：{message}", "error")

        _dispatch_action("应用兜底热点设置", job, describe)

    @app.get("/wifi")
    @login_required
    def wifi_page() -> Any:
        with get_db() as db:
            networks = db.list_wifi_networks()
            last_apply = db.get_state("wifi_last_apply")
            ap_last_apply = db.get_state("wifi_ap_last_apply")
        helper_status = wifi_mod.get_helper_status(runner=_wifi_runner())
        ap_active = bool(helper_status and helper_status.get("ap_active"))
        if ap_active:
            # 兜底热点模式下单网卡无法扫描附近 WiFi，页面提示手动输入 SSID
            status = {"active_ssid": None, "available": [], "error": None, "ap_active": True}
        else:
            status = wifi_mod.get_wifi_status(runner=_wifi_runner())
            status["ap_active"] = False
        ap = wifi_mod.load_wifi_config(paths)["ap"]
        return render_template(
            "wifi.html",
            networks=networks,
            status=status,
            helper_ready=wifi_mod.helper_installed(),
            helper_status=helper_status,
            ap_active=ap_active,
            hotspot_ssid=(helper_status or {}).get("ap_ssid") or ap["ssid"],
            ap=ap,
            ap_has_password=bool(ap["password"]),
            last_apply=last_apply,
            ap_last_apply=ap_last_apply,
        )

    @app.post("/wifi/add")
    @login_required
    def wifi_add() -> Any:
        verify_csrf()
        try:
            ssid = wifi_mod.validate_ssid(request.form.get("ssid", ""))
            password = wifi_mod.validate_password(request.form.get("password", ""))
            priority = wifi_mod.validate_priority(request.form.get("priority", "10"))
            hidden = 1 if request.form.get("hidden") in ("1", "on", "true") else 0
        except ValueError as exc:
            flash(f"WiFi 配置无效：{exc}", "error")
            return redirect(url_for("wifi_page"))
        with get_db() as db:
            if db.get_wifi_network_by_ssid(ssid) is not None:
                flash(f"WiFi「{ssid}」已存在。", "error")
                return redirect(url_for("wifi_page"))
            network_id = db.add_wifi_network(
                ssid=ssid,
                password=password,
                priority=priority,
                hidden=hidden,
                added_at=datetime.now().isoformat(timespec="seconds"),
            )
            db.add_audit(
                "wifi_add",
                _audit_detail(f"id={network_id} ssid={ssid} priority={priority}"),
            )
        logger.info("管理员添加 WiFi：ssid=%s priority=%s hidden=%s", ssid, priority, hidden)
        _schedule_backup()
        flash(f"已添加 WiFi「{ssid}」。", "success")
        _apply_wifi_async("应用 WiFi 配置")
        return redirect(url_for("wifi_page"))

    @app.post("/wifi/<int:network_id>/update")
    @login_required
    def wifi_update(network_id: int) -> Any:
        verify_csrf()
        with get_db() as db:
            existing = db.get_wifi_network(network_id)
        if existing is None:
            abort(404)
        try:
            ssid = wifi_mod.validate_ssid(request.form.get("ssid", existing["ssid"]))
            new_password = request.form.get("password", "")
            password = (
                wifi_mod.validate_password(new_password)
                if new_password
                else str(existing["password"])
            )
            priority = wifi_mod.validate_priority(
                request.form.get("priority", existing["priority"])
            )
            hidden = 1 if request.form.get("hidden") in ("1", "on", "true") else 0
        except ValueError as exc:
            flash(f"WiFi 配置无效：{exc}", "error")
            return redirect(url_for("wifi_page"))
        with get_db() as db:
            duplicate = db.get_wifi_network_by_ssid(ssid)
            if duplicate is not None and int(duplicate["id"]) != network_id:
                flash(f"WiFi「{ssid}」已存在。", "error")
                return redirect(url_for("wifi_page"))
            db.update_wifi_network(
                network_id,
                ssid=ssid,
                password=password,
                priority=priority,
                hidden=hidden,
            )
            db.add_audit(
                "wifi_update",
                _audit_detail(f"id={network_id} ssid={ssid} priority={priority}"),
            )
        logger.info(
            "管理员更新 WiFi id=%d：ssid=%s priority=%s hidden=%s",
            network_id,
            ssid,
            priority,
            hidden,
        )
        _schedule_backup()
        flash(f"已保存 WiFi「{ssid}」。", "success")
        _apply_wifi_async("应用 WiFi 配置")
        return redirect(url_for("wifi_page"))

    @app.post("/wifi/<int:network_id>/delete")
    @login_required
    def wifi_delete(network_id: int) -> Any:
        verify_csrf()
        with get_db() as db:
            existing = db.get_wifi_network(network_id)
            if existing is None:
                abort(404)
            db.delete_wifi_network(network_id)
            db.add_audit(
                "wifi_delete",
                _audit_detail(f"id={network_id} ssid={existing['ssid']}"),
            )
        logger.info("管理员删除 WiFi id=%d：ssid=%s", network_id, existing["ssid"])
        _schedule_backup()
        flash(f"已删除 WiFi「{existing['ssid']}」。", "success")
        _apply_wifi_async("应用 WiFi 配置")
        return redirect(url_for("wifi_page"))

    @app.post("/wifi/ap")
    @login_required
    def wifi_ap() -> Any:
        verify_csrf()
        current = wifi_mod.load_wifi_config(paths)["ap"]
        enabled = request.form.get("enabled") in ("1", "on", "true")
        try:
            ap = wifi_mod.validate_ap_config(
                enabled=enabled,
                ssid=request.form.get("ssid", ""),
                password=request.form.get("password", ""),
                idle_minutes=request.form.get("idle_minutes", current["idle_minutes"]),
                existing_password=str(current.get("password") or ""),
            )
        except ValueError as exc:
            flash(f"热点设置无效：{exc}", "error")
            return redirect(url_for("wifi_page"))
        with get_db() as db:
            networks = db.list_wifi_networks()
            wifi_mod.write_wifi_config(paths, networks, ap)
            db.add_audit(
                "wifi_ap",
                _audit_detail(
                    f"enabled={int(ap['enabled'])} ssid={ap['ssid']} idle={ap['idle_minutes']}"
                ),
            )
        logger.info(
            "管理员更新兜底热点：enabled=%s ssid=%s idle=%s",
            ap["enabled"],
            ap["ssid"],
            ap["idle_minutes"],
        )
        _schedule_backup()
        flash("兜底热点设置已保存。", "success")
        _apply_ap_async()
        return redirect(url_for("wifi_page"))

    # ---- OneDrive 授权 ----

    def _auth_context() -> dict[str, Any]:
        app_config = load_app_config(paths.app_config_file)
        target, remote = _rclone_target(app_config)
        with get_db() as db:
            return {
                "auth_failed": bool(db.get_state("sync_auth_failed", 0)),
                "last_sync_at": db.get_state("last_sync_at"),
                "last_sync_result": db.get_state("last_sync_result"),
                "last_sync_duration": db.get_state("last_sync_duration"),
                "last_sync_error_type": db.get_state("last_sync_error_type"),
                "last_sync_error": db.get_state("last_sync_error"),
                "sync_configured": bool(app_config.rclone_source),
                "rclone_source": app_config.rclone_source,
                "target_config": str(target),
                "config_exists": target.is_file(),
                "remote": remote,
                "oauth_configured": bool((app_config.oauth_client_id or "").strip()),
                "oauth_has_secret": bool((app_config.oauth_client_secret or "").strip()),
                "oauth_tenant": app_config.oauth_tenant or "common",
                "pending_device": _pending_device_view(),
            }

    @app.get("/auth")
    @login_required
    def auth_page() -> Any:
        return render_template("auth.html", **_auth_context())

    @app.post("/auth/token")
    @login_required
    def auth_token() -> Any:
        verify_csrf()
        token_json = request.form.get("token_json") or ""
        if not token_json.strip():
            flash("请粘贴 token JSON 内容。", "error")
            return redirect(url_for("auth_page"))

        app_config = load_app_config(paths.app_config_file)
        target, remote = _rclone_target(app_config)
        try:
            backup = update_rclone_token(target, token_json, remote=remote)
        except (ValueError, OSError) as exc:
            logger.warning("保存 OneDrive token 失败: %s", exc)
            with get_db() as db:
                db.add_audit("auth_update_failed", f"source=token_json reason={exc}")
            flash(f"保存失败：{exc}", "error")
            return redirect(url_for("auth_page"))

        with get_db() as db:
            db.add_audit(
                "auth_updated",
                f"source=token_json remote={remote} backup={backup.name if backup else 'none'}",
            )
        logger.info("管理员通过 Web 后台更新了 OneDrive 授权 token")
        category, message = _verify_sync(app_config, target)
        flash(message, category)
        return redirect(url_for("auth_page"))

    @app.post("/auth/config")
    @login_required
    def auth_config() -> Any:
        verify_csrf()
        upload = request.files.get("config_file")
        if upload is None or not upload.filename:
            flash("请选择 rclone.conf 文件。", "error")
            return redirect(url_for("auth_page"))
        raw = upload.read(MAX_CONFIG_UPLOAD_BYTES + 1)
        if len(raw) > MAX_CONFIG_UPLOAD_BYTES:
            flash("文件过大，rclone.conf 不应超过 256KB。", "error")
            return redirect(url_for("auth_page"))
        try:
            config_text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            flash("文件必须是 UTF-8 文本。", "error")
            return redirect(url_for("auth_page"))

        app_config = load_app_config(paths.app_config_file)
        target, remote = _rclone_target(app_config)
        try:
            backup = install_rclone_config(target, config_text, remote=remote)
        except (ValueError, OSError) as exc:
            logger.warning("替换 rclone.conf 失败: %s", exc)
            with get_db() as db:
                db.add_audit("auth_update_failed", f"source=config_file reason={exc}")
            flash(f"保存失败：{exc}", "error")
            return redirect(url_for("auth_page"))

        with get_db() as db:
            db.add_audit(
                "auth_updated",
                f"source=config_file remote={remote} backup={backup.name if backup else 'none'}",
            )
        logger.info("管理员通过 Web 后台上传了新的 rclone.conf")
        category, message = _verify_sync(app_config, target)
        flash(message, category)
        return redirect(url_for("auth_page"))

    @app.post("/auth/device/start")
    @login_required
    def auth_device_start() -> Any:
        verify_csrf()
        app_config = load_app_config(paths.app_config_file)
        client_id = (app_config.oauth_client_id or "").strip()
        client_secret = (app_config.oauth_client_secret or "").strip()
        if not client_id:
            flash(
                "尚未配置 oauth_client_id：请先按页面提示在 Azure 注册应用并写入 config/config.yaml（公共客户端可留空 oauth_client_secret）。",
                "error",
            )
            return redirect(url_for("auth_page"))
        try:
            base = _oauth_base(app_config)
            payload = _oauth_post_form(
                f"{base}/devicecode",
                {"client_id": client_id, "scope": DEVICE_AUTH_SCOPE},
            )
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("auth_page"))
        except OAuthNetworkError as exc:
            logger.warning("请求微软设备码失败（网络）: %s", exc)
            flash("无法连接微软登录服务（login.microsoftonline.com），请检查相框网络后重试。", "error")
            return redirect(url_for("auth_page"))
        except OAuthHttpError as exc:
            desc = redact(
                str(exc.payload.get("error_description") or exc.payload.get("error") or f"HTTP {exc.status_code}")
            )[:300]
            logger.warning("请求微软设备码失败（HTTP %s）: %s", exc.status_code, desc)
            flash(f"生成验证码失败：{desc}", "error")
            return redirect(url_for("auth_page"))

        device_code = payload.get("device_code")
        user_code = payload.get("user_code")
        verification_uri = payload.get("verification_uri") or payload.get("verification_url")
        if not device_code or not user_code or not verification_uri:
            flash("微软返回的设备码响应不完整，请稍后重试。", "error")
            return redirect(url_for("auth_page"))
        try:
            expires_in = int(payload.get("expires_in") or 900)
            interval = int(payload.get("interval") or 5)
        except (TypeError, ValueError):
            expires_in, interval = 900, 5

        with device_lock:
            device_pending.clear()
            device_pending.update(
                {
                    "device_code": str(device_code),
                    "user_code": str(user_code),
                    "verification_uri": str(verification_uri),
                    "message": str(payload.get("message") or ""),
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "base_url": base,
                    "expires_at": time.time() + expires_in,
                    "interval": interval,
                }
            )
        with get_db() as db:
            db.add_audit("device_auth_start", "remote=onedrive")
        logger.info("已生成 OneDrive 设备码授权验证码，等待管理员在浏览器中确认")
        return redirect(url_for("auth_page"))

    @app.post("/auth/device/poll")
    @login_required
    def auth_device_poll() -> Any:
        verify_csrf()
        wants_json = (
            request.headers.get("X-Requested-With") == "XMLHttpRequest"
            or "application/json" in request.headers.get("Accept", "")
        )

        def respond(
            status: str,
            message: str,
            category: str | None = None,
            redirect_url: str | None = None,
        ) -> Any:
            if category and message:
                flash(message, category)
            if wants_json:
                body: dict[str, Any] = {"status": status, "message": message}
                if redirect_url:
                    body["redirect"] = redirect_url
                return jsonify(body)
            return redirect(url_for("auth_page"))

        with device_lock:
            pending = dict(device_pending) if device_pending else None
            expired = bool(pending and pending["expires_at"] <= time.time())
            if expired:
                device_pending.clear()
        if pending is None:
            return respond("error", "没有进行中的设备码授权，请重新生成验证码。", "error", url_for("auth_page"))
        if expired:
            return respond("expired", "验证码已过期，请重新生成。", "error", url_for("auth_page"))

        form = {
            "grant_type": DEVICE_CODE_GRANT,
            "client_id": pending["client_id"],
            "device_code": pending["device_code"],
        }
        if pending.get("client_secret"):
            form["client_secret"] = pending["client_secret"]
        try:
            token_payload = _oauth_post_form(f"{pending['base_url']}/token", form)
        except OAuthNetworkError as exc:
            logger.warning("轮询微软 token 失败（网络）: %s", exc)
            return respond("pending", "等待微软响应（网络异常，将自动重试）…")
        except OAuthHttpError as exc:
            error_code = str(exc.payload.get("error") or "")
            desc = redact(
                str(exc.payload.get("error_description") or error_code or f"HTTP {exc.status_code}")
            )[:300]
            if error_code == "authorization_pending":
                return respond("pending", "等待你在浏览器中登录并同意授权…")
            if error_code == "slow_down":
                return respond("pending", "微软要求降低轮询频率，请稍候…")
            if error_code == "expired_token":
                with device_lock:
                    device_pending.clear()
                return respond("expired", "验证码已过期，请重新生成。", "error", url_for("auth_page"))
            if error_code == "authorization_declined":
                with device_lock:
                    device_pending.clear()
                return respond("error", "授权被拒绝：你在微软登录页点击了拒绝。", "error", url_for("auth_page"))
            with device_lock:
                device_pending.clear()
            logger.warning("设备码授权失败（%s）: %s", error_code or exc.status_code, desc)
            return respond(
                "error",
                f"授权失败（{error_code or exc.status_code}）：{desc}",
                "error",
                url_for("auth_page"),
            )

        access_token = token_payload.get("access_token")
        refresh_token = token_payload.get("refresh_token")
        if not access_token or not refresh_token:
            with device_lock:
                device_pending.clear()
            return respond(
                "error",
                "微软返回的 token 不完整（缺少 refresh_token），请重新生成验证码重试。",
                "error",
                url_for("auth_page"),
            )
        try:
            expires_in = int(token_payload.get("expires_in") or 3600)
        except (TypeError, ValueError):
            expires_in = 3600
        expiry = (datetime.now(timezone.utc) + timedelta(seconds=expires_in)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        token = {
            "access_token": str(access_token),
            "token_type": str(token_payload.get("token_type") or "Bearer"),
            "refresh_token": str(refresh_token),
            "expiry": expiry,
        }

        # 读取默认 OneDrive 的 drive_id / drive_type，方便 rclone 首次即可直接使用
        drive_id: str | None = None
        drive_type: str | None = None
        try:
            drive_payload = _oauth_get_json(GRAPH_DRIVE_URL, token["access_token"])
            drive_id = str(drive_payload["id"]) if drive_payload.get("id") else None
            drive_type = str(drive_payload["driveType"]) if drive_payload.get("driveType") else None
        except (OAuthHttpError, OAuthNetworkError, KeyError) as exc:
            logger.warning("设备码授权成功，但读取默认 OneDrive 信息失败（将继续保存 token）: %s", exc)

        app_config = load_app_config(paths.app_config_file)
        target, remote = _rclone_target(app_config)
        try:
            backup = update_device_auth(
                target,
                token,
                pending["client_id"],
                pending.get("client_secret", ""),
                remote=remote,
                drive_id=drive_id,
                drive_type=drive_type,
            )
        except (ValueError, OSError) as exc:
            with device_lock:
                device_pending.clear()
            logger.error("设备码授权成功但写入 rclone.conf 失败: %s", exc)
            with get_db() as db:
                db.add_audit("auth_update_failed", f"source=device_code reason={exc}")
            return respond("error", f"授权成功但保存配置失败：{exc}", "error", url_for("auth_page"))

        with device_lock:
            device_pending.clear()
        with get_db() as db:
            db.add_audit(
                "auth_updated",
                f"source=device_code remote={remote} backup={backup.name if backup else 'none'}",
            )
        logger.info("管理员通过 Web 后台完成了 OneDrive 设备码授权")
        category, message = _verify_sync(app_config, target)
        return respond("success", f"设备码授权成功。{message}", category, url_for("auth_page"))

    @app.errorhandler(400)
    def bad_request(error: Any) -> Any:
        message = getattr(error, "description", "请求无效")
        return render_template("error.html", code=400, message=message), 400

    @app.errorhandler(404)
    def not_found(error: Any) -> Any:
        return render_template("error.html", code=404, message="页面不存在"), 404

    return app


def run_web(
    paths: Paths,
    *,
    host: str = "0.0.0.0",
    port: int = 8080,
    verbose: bool = False,
) -> None:
    paths.ensure_dirs()
    setup_logging(paths.log_file, verbose=verbose)
    app = create_app(paths)
    logger.info("Web 后台启动: http://%s:%d（运行目录: %s）", host, port, paths.root)
    try:
        app.run(host=host, port=port, debug=False, use_reloader=False)
    except OSError as exc:
        logger.error(
            "无法监听 %s:%d：%s。端口可能已被占用，请改用 --port 指定其他端口（如 8081）。",
            host,
            port,
            exc,
        )
        raise SystemExit(1) from exc


def main(argv: list[str] | None = None) -> None:
    import argparse

    parser = argparse.ArgumentParser(prog="photoframe.web", description="iEvan PhotoPainter Web 后台")
    parser.add_argument("--host", default="0.0.0.0", help="监听地址（默认 0.0.0.0）")
    parser.add_argument("--port", type=int, default=8080, help="监听端口（默认 8080）")
    parser.add_argument("--root", default=None, help="运行目录根")
    parser.add_argument("-v", "--verbose", action="store_true", help="输出调试日志")
    args = parser.parse_args(argv)
    from .log import close_logging

    try:
        run_web(Paths.from_root(args.root), host=args.host, port=args.port, verbose=args.verbose)
    finally:
        close_logging()


if __name__ == "__main__":
    main()
