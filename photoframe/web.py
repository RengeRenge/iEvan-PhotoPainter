"""Flask Web 后台：管理员登录、概览与 OneDrive 授权/重新授权页面（FR-7 / FR-1a）。

安全要点：
- 所有页面（除登录页）必须登录；单管理员账号，密码以哈希存于 settings 表；
- 登录失败 5 次锁定 60 秒；Cookie HttpOnly + SameSite=Lax；所有 POST 校验 CSRF；
- token JSON / rclone.conf 写入前校验、自动备份旧配置、权限 600；page 与日志均不回显 token。
"""

from __future__ import annotations

import functools
import json
import logging
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from flask import Flask, abort, flash, jsonify, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash

from .config import AppConfig, Paths, load_app_config
from .log import setup_logging
from .service import next_refresh_time, run_sync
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
TEMPLATE_DIR = Path(__file__).parent / "templates"

# 微软 OAuth 设备码授权（Device Code Flow）
GRAPH_DRIVE_URL = "https://graph.microsoft.com/v1.0/me/drive?$select=id,driveType"
# 与 rclone OneDrive 自建 client_id 文档推荐权限保持一致，保证 rclone 刷新 token 时 scope 已授权
DEVICE_AUTH_SCOPE = (
    "Files.Read Files.ReadWrite Files.Read.All Files.ReadWrite.All "
    "offline_access User.Read Sites.Read.All"
)
DEVICE_CODE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"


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


def create_app(
    paths: Paths,
    *,
    sync_runner: Callable[..., Any] | None = None,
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
        MAX_CONTENT_LENGTH=MAX_CONFIG_UPLOAD_BYTES,
    )
    app.config["PHOTOFRAME_PATHS"] = paths
    app.config["SYNC_RUNNER"] = sync_runner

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

    def _verify_sync(app_config: AppConfig, target: Path) -> tuple[str, str]:
        """授权写入后自动执行一次同步验证，返回 (flash 类别, 消息)。"""
        if not app_config.rclone_source:
            return (
                "warning",
                "授权已保存，但 config.yaml 未配置 rclone_source，无法自动验证同步；请配置后执行同步。",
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

    @app.get("/")
    @login_required
    def index() -> Any:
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
                "photo_count": len(photos),
                "enabled_count": sum(1 for p in photos if p["enabled"]),
                "current_photo": current_photo,
                "current_photo_id": current_id,
                "next_refresh": upcoming,
            }
        return render_template("overview.html", **context)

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
                "target_config": str(target),
                "config_exists": target.is_file(),
                "remote": remote,
                "oauth_configured": bool(
                    (app_config.oauth_client_id or "").strip()
                    and (app_config.oauth_client_secret or "").strip()
                ),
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
        if not client_id or not client_secret:
            flash(
                "尚未配置 oauth_client_id / oauth_client_secret：请先按页面提示在 Azure 注册应用并写入 config/config.yaml。",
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
