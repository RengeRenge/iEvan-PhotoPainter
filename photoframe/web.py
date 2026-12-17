"""Flask Web 后台：管理员登录、概览与 OneDrive 授权/重新授权页面（FR-7 / FR-1a）。

安全要点：
- 所有页面（除登录页）必须登录；单管理员账号，密码以哈希存于 settings 表；
- 登录失败 5 次锁定 60 秒；Cookie HttpOnly + SameSite=Lax；所有 POST 校验 CSRF；
- token JSON / rclone.conf 写入前校验、自动备份旧配置、权限 600；page 与日志均不回显 token。
"""

from __future__ import annotations

import functools
import logging
import os
import secrets
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from flask import Flask, abort, flash, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash

from .config import AppConfig, Paths, load_app_config
from .log import setup_logging
from .service import next_refresh_time, run_sync
from .storage import Database
from .sync import (
    DEFAULT_REMOTE,
    default_rclone_config_path,
    install_rclone_config,
    update_rclone_token,
)

logger = logging.getLogger(__name__)

LOGIN_MAX_FAILURES = 5
LOGIN_LOCK_SECONDS = 60
MAX_CONFIG_UPLOAD_BYTES = 256 * 1024
TEMPLATE_DIR = Path(__file__).parent / "templates"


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
    app.run(host=host, port=port, debug=False, use_reloader=False)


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
