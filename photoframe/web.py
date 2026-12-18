"""Flask Web 后台：概览、照片库、单张调整、操作、日志、设置与 OneDrive 授权（FR-7 / FR-1a）。

安全要点：
- 所有页面（除登录页）必须登录；单管理员账号，密码以哈希存于 settings 表；
- 登录失败 5 次锁定 60 秒；Cookie HttpOnly + SameSite=Lax；所有 POST 校验 CSRF；
- token JSON / rclone.conf 写入前校验、自动备份旧配置、权限 600；page 与日志均不回显 token；
- 不提供删除原图的入口；编辑只写数据库参数，不修改归档原图。
"""

from __future__ import annotations

import functools
import io
import json
import logging
import math
import os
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
from .config import (
    IMAGE_EXTENSIONS,
    MAX_IMAGE_BYTES,
    AppConfig,
    Paths,
    load_app_config,
    update_app_config,
)
from .log import setup_logging
from .render import (
    RenderError,
    RenderParams,
    clear_cache,
    clear_cache_for,
    get_or_convert,
    load_image,
    render_image,
    write_bmp,
)
from .schedule import parse_hhmm
from .service import (
    backup_database_safely,
    next_refresh_time,
    run_redisplay,
    run_refresh,
    run_sync,
)
from .storage import Database
from .sync import (
    DEFAULT_REMOTE,
    default_rclone_config_path,
    install_rclone_config,
    redact,
    update_device_auth,
    update_rclone_token,
)

logger = logging.getLogger(__name__)

LOGIN_MAX_FAILURES = 5
LOGIN_LOCK_SECONDS = 60
MAX_CONFIG_UPLOAD_BYTES = 256 * 1024
MAX_REQUEST_BYTES = 52 * 1024 * 1024
TEMPLATE_DIR = Path(__file__).parent / "templates"
PHOTOS_PER_PAGE = 48
THUMB_WIDTH = 240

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


def create_app(
    paths: Paths,
    *,
    sync_runner: Callable[..., Any] | None = None,
    task_executor: Callable[[Callable[[], None]], Any] | None = None,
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

    def default_executor(fn: Callable[[], None]) -> Any:
        thread = threading.Thread(target=fn, daemon=True)
        thread.start()
        return thread

    executor = task_executor or default_executor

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

    def _verify_sync(app_config: AppConfig, target: Path) -> tuple[str, str]:
        """授权写入后自动执行一次同步验证，返回 (flash 类别, 消息)。"""
        if not app_config.rclone_source:
            return (
                "warning",
                "授权已保存，但 config.yaml 未配置 rclone_source，无法自动验证同步；请在「设置 → 相册目录」选择 OneDrive 目录后执行同步。",
            )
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
        if result is not None and result.ok:
            extra = f"（照片库：{report.summary()}）" if report is not None else ""
            return ("success", f"重新授权成功，OneDrive 同步验证通过{extra}。")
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
                "current_photo": current_photo,
                "current_photo_id": current_id,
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
            current_id = db.get_state("current_photo_id")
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
            filter=flt,
            page=page,
            pages=pages,
            total=total,
            total_all=len(all_photos),
            enabled_count=sum(1 for p in all_photos if p["enabled"]),
            current_photo_id=int(current_id) if current_id is not None else None,
        )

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

    @app.get("/photos/<int:photo_id>")
    @login_required
    def photo_detail(photo_id: int) -> Any:
        with get_db() as db:
            photo = db.get_photo(photo_id)
            current_id = db.get_state("current_photo_id")
        if photo is None:
            abort(404)
        is_custom = bool(
            float(photo["rotation"]) != 0.0
            or float(photo["zoom"]) != 1.0
            or float(photo["center_x"]) != 0.5
            or float(photo["center_y"]) != 0.5
        )
        return render_template(
            "photo_edit.html",
            photo=photo,
            is_current=(current_id is not None and int(current_id) == photo_id),
            is_custom=is_custom,
        )

    @app.get("/photos/<int:photo_id>/preview")
    @login_required
    def photo_preview(photo_id: int) -> Any:
        with get_db() as db:
            photo = db.get_photo(photo_id)
        if photo is None:
            abort(404)
        try:
            params = RenderParams(
                rotation=float(request.args.get("rotation", photo["rotation"])),
                zoom=float(request.args.get("zoom", photo["zoom"])),
                center_x=float(request.args.get("center_x", photo["center_x"])),
                center_y=float(request.args.get("center_y", photo["center_y"])),
            )
            params.validate()
            bmp_path, _ = get_or_convert(
                paths.archive_dir / photo["archive_path"],
                params,
                cache_dir=paths.cache_dir,
                content_hash=photo["content_hash"],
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
        with get_db() as db:
            photo = db.get_photo(photo_id)
        if photo is None:
            abort(404)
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
            return redirect(url_for("photo_detail", photo_id=photo_id))
        norm = params.normalized()
        is_default = (
            norm.rotation == 0.0
            and norm.zoom == 1.0
            and norm.center_x == 0.5
            and norm.center_y == 0.5
        )
        with get_db() as db:
            db.update_photo(
                photo_id,
                rotation=norm.rotation,
                zoom=norm.zoom,
                center_x=norm.center_x,
                center_y=norm.center_y,
                is_custom_crop=0 if is_default else 1,
            )
            db.add_audit(
                "photo_update",
                _audit_detail(
                    f"id={photo_id} rotation={norm.rotation} zoom={norm.zoom} "
                    f"center=({norm.center_x},{norm.center_y})"
                ),
            )
        clear_cache_for(paths.cache_dir, photo["content_hash"])
        logger.info(
            "管理员更新照片 id=%d 调整参数: rotation=%s zoom=%s center=(%s,%s)",
            photo_id,
            norm.rotation,
            norm.zoom,
            norm.center_x,
            norm.center_y,
        )
        flash("已保存调整参数（只写数据库参数，原图未修改）。", "success")
        return redirect(url_for("photo_detail", photo_id=photo_id))

    @app.post("/photos/<int:photo_id>/reset")
    @login_required
    def photo_reset(photo_id: int) -> Any:
        verify_csrf()
        with get_db() as db:
            photo = db.get_photo(photo_id)
            if photo is None:
                abort(404)
            db.update_photo(
                photo_id,
                rotation=0.0,
                zoom=1.0,
                center_x=0.5,
                center_y=0.5,
                is_custom_crop=0,
            )
            db.add_audit("photo_reset", _audit_detail(f"id={photo_id}"))
        clear_cache_for(paths.cache_dir, photo["content_hash"])
        logger.info("管理员恢复照片 id=%d 默认调整参数", photo_id)
        flash("已恢复默认调整（旋转 0°、缩放 1.0、居中）。", "success")
        return redirect(url_for("photo_detail", photo_id=photo_id))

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
        logger.info("管理员%s照片 id=%d", "启用" if new_value else "停用", photo_id)
        flash("已启用该照片。" if new_value else "已停用该照片（原图与归档保留）。", "success")
        return redirect(url_for("photos_page", filter=request.form.get("filter", "all"), page=request.form.get("page", 1)))

    # ---- 操作（立即刷新 / 换下一张 / 立即同步 / 重新转码 / 重刷当前图）----

    def _dispatch_action(label: str, job: Callable[[], Any], describe: Callable[[Any], tuple[str, str]]) -> None:
        box: dict[str, Any] = {}

        def task() -> None:
            try:
                box["result"] = job()
            except Exception as exc:  # noqa: BLE001 - 后台任务异常转为提示
                logger.exception("后台操作「%s」执行失败", label)
                box["error"] = str(exc)

        executor(task)
        if "error" in box:
            flash(f"「{label}」失败：{box['error']}", "error")
        elif "result" in box:
            message, category = describe(box["result"])
            flash(message, category)
        else:
            flash(f"已触发「{label}」，后台执行中，稍后刷新本页查看结果。", "success")

    def _describe_refresh(label: str, result: Any) -> tuple[str, str]:
        if result is None:
            return (f"「{label}」未执行", "warning")
        if result.status == "ok":
            source = "默认图" if result.is_default_image else f"照片 id={result.photo_id}"
            return (f"「{label}」完成：显示 {source}（耗时 {result.duration:.1f}s）", "success")
        if result.status in ("skipped", "busy"):
            return (f"「{label}」未执行：{result.message}", "warning")
        return (f"「{label}」失败：{result.message}", "error")

    @app.post("/actions/refresh")
    @login_required
    def action_refresh() -> Any:
        verify_csrf()
        app_config = load_app_config(paths.app_config_file)
        _audit("action_refresh")

        def job() -> Any:
            return run_refresh(
                paths,
                force=True,
                trigger="manual_refresh",
                display_mode=app_config.display_mode,
                do_sync=True,
                rclone_source=app_config.rclone_source,
                rclone_bin=app_config.rclone_bin,
                rclone_config=app_config.rclone_config,
                sync_timeout=app_config.sync_timeout,
                sync_runner=app.config.get("SYNC_RUNNER"),
            )

        _dispatch_action("立即刷新", job, lambda result: _describe_refresh("立即刷新", result))
        return redirect(url_for("index"))

    @app.post("/actions/next")
    @login_required
    def action_next() -> Any:
        verify_csrf()
        app_config = load_app_config(paths.app_config_file)
        _audit("action_next")

        def job() -> Any:
            return run_refresh(
                paths,
                force=True,
                trigger="next",
                display_mode=app_config.display_mode,
                do_sync=False,
                rclone_source=app_config.rclone_source,
                rclone_bin=app_config.rclone_bin,
                rclone_config=app_config.rclone_config,
                sync_timeout=app_config.sync_timeout,
                sync_runner=app.config.get("SYNC_RUNNER"),
            )

        _dispatch_action("换下一张", job, lambda result: _describe_refresh("换下一张", result))
        return redirect(url_for("index"))

    @app.post("/actions/sync")
    @login_required
    def action_sync() -> Any:
        verify_csrf()
        app_config = load_app_config(paths.app_config_file)
        _audit("action_sync")
        if not app_config.rclone_source:
            flash("尚未配置相册目录（rclone_source），请先到「设置 → 相册目录」选择 OneDrive 文件夹。", "warning")
            return redirect(url_for("index"))

        def job() -> Any:
            return run_sync(
                paths,
                rclone_source=app_config.rclone_source,
                rclone_bin=app_config.rclone_bin,
                rclone_config=app_config.rclone_config,
                sync_timeout=app_config.sync_timeout,
                sync_runner=app.config.get("SYNC_RUNNER"),
            )

        def describe(result: Any) -> tuple[str, str]:
            sync_result, report, busy = result
            if busy:
                return (f"「立即同步」未执行：{busy}", "warning")
            if sync_result is None:
                return ("「立即同步」失败：未执行同步", "error")
            if sync_result.ok:
                extra = f"（照片库：{report.summary()}）" if report is not None else ""
                return (f"「立即同步」完成，耗时 {sync_result.duration:.1f}s{extra}", "success")
            hint = "；OneDrive 授权可能已失效，请到「OneDrive 授权」重新授权" if sync_result.error_type == "auth" else ""
            return (f"「立即同步」失败（{sync_result.error_type}）：{sync_result.message}{hint}", "error")

        _dispatch_action("立即同步", job, describe)
        return redirect(url_for("index"))

    @app.post("/actions/reconvert")
    @login_required
    def action_reconvert() -> Any:
        verify_csrf()
        app_config = load_app_config(paths.app_config_file)
        _audit("action_reconvert")

        def job() -> Any:
            with get_db() as db:
                current_id = db.get_state("current_photo_id")
                photo = db.get_photo(int(current_id)) if current_id is not None else None
            if photo is None:
                return None
            clear_cache_for(paths.cache_dir, photo["content_hash"])
            logger.info("管理员清除并重建当前照片 id=%s 的转码缓存", photo["id"])
            return run_redisplay(
                paths,
                photo_id=int(photo["id"]),
                trigger="redisplay",
                display_mode=app_config.display_mode,
            )

        _dispatch_action(
            "重新转码",
            job,
            lambda result: ("当前没有显示照片，无法重新转码。", "warning")
            if result is None
            else _describe_refresh("重新转码", result),
        )
        return redirect(url_for("index"))

    @app.post("/actions/redisplay")
    @login_required
    def action_redisplay() -> Any:
        verify_csrf()
        app_config = load_app_config(paths.app_config_file)
        photo_id = request.form.get("photo_id")
        target_id = int(photo_id) if photo_id and photo_id.isdigit() else None
        _audit("action_redisplay", f"photo_id={target_id if target_id is not None else 'current'}")

        def job() -> Any:
            return run_redisplay(
                paths,
                photo_id=target_id,
                trigger="redisplay",
                display_mode=app_config.display_mode,
            )

        _dispatch_action("仅重刷当前图", job, lambda result: _describe_refresh("仅重刷当前图", result))
        if target_id is not None:
            return redirect(url_for("photo_detail", photo_id=target_id))
        return redirect(url_for("index"))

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
            return {
                key: db.get_setting(key) or ""
                for key in (
                    "refresh_interval_hours",
                    "quiet_start",
                    "quiet_end",
                    "selection_mode",
                    "auto_sync",
                    "default_image",
                    "admin_username",
                )
            }

    @app.get("/settings")
    @login_required
    def settings_page() -> Any:
        app_config = load_app_config(paths.app_config_file)
        return render_template(
            "settings.html",
            settings=_settings_snapshot(),
            rclone_source=app_config.rclone_source,
            rclone_bin=app_config.rclone_bin,
            rclone_config=str(app_config.rclone_config) if app_config.rclone_config else "",
            display_mode=app_config.display_mode,
        )

    @app.post("/settings/general")
    @login_required
    def settings_general() -> Any:
        verify_csrf()
        interval_raw = (request.form.get("refresh_interval_hours") or "").strip()
        quiet_start = (request.form.get("quiet_start") or "").strip()
        quiet_end = (request.form.get("quiet_end") or "").strip()
        selection_mode = (request.form.get("selection_mode") or "shuffle").strip()
        auto_sync = "1" if request.form.get("auto_sync") in ("1", "on", "true") else "0"
        try:
            interval = int(interval_raw)
            if not (1 <= interval <= 24):
                raise ValueError("刷新间隔必须在 1–24 小时之间")
            parse_hhmm(quiet_start)
            parse_hhmm(quiet_end)
            if selection_mode not in ("shuffle", "random"):
                raise ValueError("选图模式只能是 shuffle 或 random")
        except ValueError as exc:
            flash(f"设置无效：{exc}", "error")
            return redirect(url_for("settings_page"))
        with get_db() as db:
            db.set_setting("refresh_interval_hours", str(interval))
            db.set_setting("quiet_start", quiet_start)
            db.set_setting("quiet_end", quiet_end)
            db.set_setting("selection_mode", selection_mode)
            db.set_setting("auto_sync", auto_sync)
            db.add_audit(
                "settings_update",
                _audit_detail(
                    f"interval={interval} quiet={quiet_start}-{quiet_end} mode={selection_mode} auto_sync={auto_sync}"
                ),
            )
        logger.info(
            "管理员更新设置: 间隔=%dh 静音=%s-%s 选图=%s 自动同步=%s",
            interval,
            quiet_start,
            quiet_end,
            selection_mode,
            auto_sync,
        )
        flash("设置已保存。", "success")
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
        flash("后台账号密码已更新。", "success")
        return redirect(url_for("settings_page"))

    @app.post("/settings/reset-crops")
    @login_required
    def settings_reset_crops() -> Any:
        verify_csrf()
        with get_db() as db:
            photos = db.all_photos()
            for photo in photos:
                db.update_photo(
                    int(photo["id"]),
                    rotation=0.0,
                    zoom=1.0,
                    center_x=0.5,
                    center_y=0.5,
                    is_custom_crop=0,
                )
            db.add_audit("reset_all_crops", _audit_detail(f"count={len(photos)}"))
        for photo in photos:
            clear_cache_for(paths.cache_dir, photo["content_hash"])
        logger.info("管理员将全部 %d 张照片恢复默认调整（保留启用状态）", len(photos))
        flash(f"已把全部 {len(photos)} 张照片恢复默认调整（启用/停用状态保持不变）。", "success")
        return redirect(url_for("settings_page"))

    @app.post("/settings/clear-cache")
    @login_required
    def settings_clear_cache() -> Any:
        verify_csrf()
        removed = clear_cache(paths.cache_dir)
        _audit("clear_cache", f"removed={removed}")
        logger.info("管理员清空转码缓存（删除 %d 个文件）", removed)
        flash(f"已清空转码缓存（{removed} 个文件）；下次刷新/预览会从原图归档自动重建。", "success")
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
        flash("默认图已更新并转换为 800×480 六色 BMP。", "success")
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
        try:
            update_app_config(paths.app_config_file, {"rclone_source": normalized})
        except (ValueError, OSError) as exc:
            flash(f"保存 config.yaml 失败：{exc}", "error")
            return redirect(url_for("folders_page"))
        _audit("rclone_source_update", f"source={normalized}")
        logger.info("管理员更新 OneDrive 相册目录: %s", normalized)
        flash(f"相册目录已保存：{normalized}。可点击「立即同步」拉取照片。", "success")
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
