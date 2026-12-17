"""iEvan PhotoPainter 命令行入口。"""

from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence

from .config import FRAME_HEIGHT, FRAME_WIDTH, AppConfig, Paths, load_app_config
from .log import close_logging, setup_logging
from .render import (
    RenderError,
    RenderParams,
    format_color_stats,
    get_or_convert,
    render_image,
    validate_bmp,
    write_bmp,
    write_preview_png,
)
from .sample import generate_sample_image
from .service import RefreshResult, run_refresh, run_sync
from .storage import Database
from .sync import (
    DEFAULT_REMOTE,
    default_rclone_config_path,
    install_rclone_config,
    load_token_file,
    update_rclone_token,
)


def _add_runtime_args(parser: argparse.ArgumentParser, *, with_display: bool = True) -> None:
    parser.add_argument(
        "--root",
        default=None,
        help="运行目录根（设备为 /opt/photoframe；Windows 默认 ./data；可用 PHOTOFRAME_HOME 覆盖）",
    )
    if with_display:
        parser.add_argument(
            "--display",
            choices=("sim", "epd"),
            default=None,
            help="显示模式（默认取 config.yaml，未配置为 sim）",
        )
    parser.add_argument("--rclone-bin", default=None, help="rclone 可执行文件（默认 rclone）")
    parser.add_argument("--rclone-source", default=None, help="OneDrive 相册目录（形如 onedrive:Photos/相册）")
    parser.add_argument("--rclone-config", default=None, help="rclone.conf 路径")
    parser.add_argument("--timeout", type=int, default=None, help="同步超时秒数（默认 300）")
    parser.add_argument("--now", default=None, help="指定当前时间（ISO 格式，调试/验收用）")
    parser.add_argument("-v", "--verbose", action="store_true", help="输出调试日志")


def _parse_now(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"--now 时间格式非法（应为 ISO 格式，如 2026-12-17T08:00:00）: {value!r}") from exc


def _runtime(paths: Paths, args: argparse.Namespace) -> dict[str, Any]:
    app: AppConfig = load_app_config(paths.app_config_file)
    config_arg = getattr(args, "rclone_config", None)
    source_arg = getattr(args, "rclone_source", None)
    return {
        "display_mode": getattr(args, "display", None) or app.display_mode,
        "rclone_bin": getattr(args, "rclone_bin", None) or app.rclone_bin,
        "rclone_source": app.rclone_source if source_arg is None else source_arg,
        "rclone_config": Path(config_arg) if config_arg else app.rclone_config,
        "sync_timeout": getattr(args, "timeout", None) or app.sync_timeout,
        "now": _parse_now(getattr(args, "now", None)),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="photoframe", description="iEvan PhotoPainter 相框命令行")
    sub = parser.add_subparsers(dest="command", required=True)

    # simulate
    sim = sub.add_parser("simulate", help="PC 模拟模式：不连屏幕，输出转码 BMP 与预览 PNG")
    sim.add_argument("--photo", help="要模拟的照片路径；不传则使用内置测试图")
    sim.add_argument(
        "--out",
        default=str(Path("data") / "simulate"),
        help="输出目录（默认 data/simulate）",
    )
    sim.add_argument("--rotation", type=float, default=0.0, help="顺时针旋转角度 0–359.9（默认 0）")
    sim.add_argument("--zoom", type=float, default=1.0, help="缩放 1.0–4.0（默认 1.0）")
    sim.add_argument("--center-x", type=float, default=0.5, help="裁剪中心 X 0.0–1.0（默认 0.5）")
    sim.add_argument("--center-y", type=float, default=0.5, help="裁剪中心 Y 0.0–1.0（默认 0.5）")
    sim.add_argument("--scale", type=int, default=2, help="预览 PNG 最近邻放大倍数（默认 2）")
    sim.add_argument("-v", "--verbose", action="store_true", help="输出调试日志")
    sim.set_defaults(func=cmd_simulate)

    # refresh
    ref = sub.add_parser("refresh", help="执行完整刷新流程（同步 → 选图 → 转码 → 刷屏 → 记录）")
    ref.add_argument("--force", action="store_true", help="忽略静音时段（手动刷新/验收用）")
    ref.add_argument("--no-sync", action="store_true", help="跳过 OneDrive 同步，仅用本地照片")
    _add_runtime_args(ref)
    ref.set_defaults(func=cmd_refresh)

    # sync
    syn = sub.add_parser("sync", help="仅同步 OneDrive 并入库（同步成功后会清理源端已删除照片）")
    _add_runtime_args(syn, with_display=False)
    syn.set_defaults(func=cmd_sync)

    # next
    nxt = sub.add_parser("next", help="选下一张并刷屏（不强制同步，不受静音时段限制）")
    _add_runtime_args(nxt)
    nxt.set_defaults(func=cmd_next)

    # convert
    conv = sub.add_parser("convert", help="按照片库中的参数把单张照片转码到缓存并输出路径")
    conv.add_argument("rel_path", help="照片在 photos/ 下的相对路径（与数据库 rel_path 一致）")
    conv.add_argument("--root", default=None, help="运行目录根")
    conv.add_argument("-v", "--verbose", action="store_true", help="输出调试日志")
    conv.set_defaults(func=cmd_convert)

    # auth
    auth = sub.add_parser("auth", help="写入 OneDrive 授权（token JSON 或完整 rclone.conf）")
    group = auth.add_mutually_exclusive_group(required=True)
    group.add_argument("--token-file", help="rclone authorize 输出的 token JSON 文件")
    group.add_argument("--token-json", help="直接传入 token JSON 字符串")
    group.add_argument("--config-file", help="完整 rclone.conf 文件（校验后整份替换）")
    auth.add_argument("--rclone-config", default=None, help="目标 rclone.conf 路径（默认 rclone 默认路径）")
    auth.add_argument("--remote", default=DEFAULT_REMOTE, help="remote 名称（默认 onedrive）")
    auth.add_argument("-v", "--verbose", action="store_true", help="输出调试日志")
    auth.set_defaults(func=cmd_auth)

    # web
    web = sub.add_parser("web", help="启动 Web 后台（设备生产环境由 systemd 运行）")
    web.add_argument("--host", default="0.0.0.0", help="监听地址（默认 0.0.0.0）")
    web.add_argument("--port", type=int, default=8080, help="监听端口（默认 8080）")
    web.add_argument("--root", default=None, help="运行目录根")
    web.add_argument("-v", "--verbose", action="store_true", help="输出调试日志")
    web.set_defaults(func=cmd_web)

    # passwd
    passwd = sub.add_parser("passwd", help="设置 Web 后台管理员密码（哈希写入数据库）")
    passwd.add_argument("--username", default="admin", help="管理员用户名（默认 admin）")
    passwd.add_argument(
        "--password",
        default=None,
        help="直接指定密码（不传则交互输入；经命令行传入可能留在 shell 历史中）",
    )
    passwd.add_argument("--root", default=None, help="运行目录根")
    passwd.add_argument("-v", "--verbose", action="store_true", help="输出调试日志")
    passwd.set_defaults(func=cmd_passwd)

    return parser


def cmd_simulate(args: argparse.Namespace) -> int:
    setup_logging(None, verbose=args.verbose)
    if args.scale < 1:
        print("错误: --scale 必须 >= 1", file=sys.stderr)
        return 2

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    try:
        params = RenderParams(
            rotation=args.rotation,
            zoom=args.zoom,
            center_x=args.center_x,
            center_y=args.center_y,
        )
        params.validate()

        if args.photo:
            photo_path = Path(args.photo)
            if not photo_path.is_file():
                raise RenderError(f"照片不存在: {photo_path}")
            stem = photo_path.stem
            source = photo_path
            source_desc = str(photo_path)
        else:
            source = generate_sample_image()
            sample_input = out_dir / "sample_input.png"
            source.save(sample_input)
            stem = "sample"
            source_desc = f"内置测试图（参考原图: {sample_input}）"

        t0 = time.perf_counter()
        rendered = render_image(source, params)
        bmp_path = write_bmp(rendered, out_dir / f"{stem}.bmp")
        stats = validate_bmp(bmp_path)
        png_path = write_preview_png(rendered, out_dir / f"{stem}_preview.png", scale=args.scale)
        elapsed = time.perf_counter() - t0
    except (ValueError, RenderError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1

    print(f"输入: {source_desc}")
    print(
        f"参数: rotation={params.rotation}° zoom={params.zoom} "
        f"center=({params.center_x}, {params.center_y})"
    )
    print(f"设备 BMP: {bmp_path} ({FRAME_WIDTH}×{FRAME_HEIGHT} 24-bit，校验通过)")
    print(f"颜色分布: {format_color_stats(stats)}")
    print(f"预览 PNG: {png_path} ({FRAME_WIDTH * args.scale}×{FRAME_HEIGHT * args.scale})")
    print(f"耗时: {elapsed:.2f}s")
    return 0


def _print_refresh_result(paths: Paths, result: RefreshResult, display_mode: str) -> int:
    print(f"状态: {result.status}")
    if result.sync is not None:
        if result.sync.ok:
            print(f"OneDrive 同步: 成功（{result.sync.duration:.1f}s）")
        else:
            print(
                f"OneDrive 同步: 失败（{result.sync.error_type}）: {result.sync.message}",
                file=sys.stderr,
            )
            if result.sync.error_type == "auth":
                print("提示: OneDrive 授权已失效，请执行 photoframe auth 或在 Web 后台「OneDrive 授权」重新授权", file=sys.stderr)
    if result.scan is not None:
        print(f"照片库: {result.scan.summary()}")

    if result.status == "ok":
        source = "默认图" if result.is_default_image else f"照片 id={result.photo_id}"
        cache_text = ""
        if result.used_cache is not None:
            cache_text = "，缓存命中" if result.used_cache else "，新转码"
        print(f"显示: {source}{cache_text}（{result.message}）")
        print(f"BMP: {result.bmp_path}")
        if display_mode == "sim":
            print(f"模拟屏预览: {paths.display_dir / 'latest_preview.png'}")
    elif result.status in ("skipped", "busy"):
        print(f"跳过: {result.message}")
    else:
        print(f"错误: {result.message}", file=sys.stderr)
    print(f"耗时: {result.duration:.2f}s")
    return 0 if result.status in ("ok", "skipped") else 1


def cmd_refresh(args: argparse.Namespace) -> int:
    paths = Paths.from_root(args.root)
    paths.ensure_dirs()
    setup_logging(paths.log_file, verbose=args.verbose)
    try:
        rt = _runtime(paths, args)
    except ValueError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2

    trigger = "manual_refresh" if args.force else "schedule"
    result = run_refresh(
        paths,
        force=args.force,
        trigger=trigger,
        display_mode=rt["display_mode"],
        do_sync=not args.no_sync,
        rclone_source=rt["rclone_source"],
        rclone_bin=rt["rclone_bin"],
        rclone_config=rt["rclone_config"],
        sync_timeout=rt["sync_timeout"],
        now=rt["now"],
    )
    return _print_refresh_result(paths, result, rt["display_mode"])


def cmd_sync(args: argparse.Namespace) -> int:
    paths = Paths.from_root(args.root)
    paths.ensure_dirs()
    setup_logging(paths.log_file, verbose=args.verbose)
    try:
        rt = _runtime(paths, args)
        sync_result, scan_report, busy = run_sync(
            paths,
            rclone_source=rt["rclone_source"],
            rclone_bin=rt["rclone_bin"],
            rclone_config=rt["rclone_config"],
            sync_timeout=rt["sync_timeout"],
            now=rt["now"],
        )
    except ValueError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2

    if busy:
        print(f"跳过: {busy}")
        return 1
    if sync_result is None:
        print("错误: 未执行同步", file=sys.stderr)
        return 1
    if sync_result.ok:
        print(f"OneDrive 同步: 成功（{sync_result.duration:.1f}s）")
    else:
        print(f"OneDrive 同步: 失败（{sync_result.error_type}）: {sync_result.message}", file=sys.stderr)
        if sync_result.error_type == "auth":
            print("提示: OneDrive 授权已失效，请执行 photoframe auth 或在 Web 后台「OneDrive 授权」重新授权", file=sys.stderr)
    if scan_report is not None:
        print(f"照片库: {scan_report.summary()}")
    return 0 if sync_result.ok else 1


def cmd_next(args: argparse.Namespace) -> int:
    paths = Paths.from_root(args.root)
    paths.ensure_dirs()
    setup_logging(paths.log_file, verbose=args.verbose)
    try:
        rt = _runtime(paths, args)
    except ValueError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2

    result = run_refresh(
        paths,
        force=True,  # 手动操作不受静音时段限制
        trigger="next",
        display_mode=rt["display_mode"],
        do_sync=False,
        rclone_source=rt["rclone_source"],
        rclone_bin=rt["rclone_bin"],
        rclone_config=rt["rclone_config"],
        sync_timeout=rt["sync_timeout"],
        now=rt["now"],
    )
    return _print_refresh_result(paths, result, rt["display_mode"])


def cmd_convert(args: argparse.Namespace) -> int:
    paths = Paths.from_root(args.root)
    paths.ensure_dirs()
    setup_logging(paths.log_file, verbose=args.verbose)
    with Database(paths.db_path) as db:
        photo = db.get_photo_by_rel_path(args.rel_path)
    if photo is None:
        print(
            f"错误: 照片库中没有 {args.rel_path!r}（请先执行 photoframe sync 入库）",
            file=sys.stderr,
        )
        return 1

    params = RenderParams(
        rotation=float(photo["rotation"]),
        zoom=float(photo["zoom"]),
        center_x=float(photo["center_x"]),
        center_y=float(photo["center_y"]),
    )
    archive_file = paths.archive_dir / photo["archive_path"]
    try:
        bmp_path, cache_hit = get_or_convert(
            archive_file,
            params,
            cache_dir=paths.cache_dir,
            content_hash=photo["content_hash"],
        )
    except (RenderError, ValueError, OSError) as exc:
        print(f"错误: 转码失败: {exc}", file=sys.stderr)
        return 1
    print(f"照片: {photo['rel_path']}（id={photo['id']}）")
    print(f"参数: rotation={params.rotation}° zoom={params.zoom} center=({params.center_x}, {params.center_y})")
    print(f"结果: {'缓存命中' if cache_hit else '新转码'} -> {bmp_path}")
    return 0


def cmd_auth(args: argparse.Namespace) -> int:
    setup_logging(None, verbose=args.verbose)
    target = Path(args.rclone_config) if args.rclone_config else default_rclone_config_path()
    try:
        if args.token_file:
            token = load_token_file(args.token_file)
            backup = update_rclone_token(target, token, remote=args.remote)
        elif args.token_json:
            backup = update_rclone_token(target, args.token_json, remote=args.remote)
        else:
            config_text = Path(args.config_file).read_text(encoding="utf-8")
            backup = install_rclone_config(target, config_text, remote=args.remote)
    except (ValueError, OSError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1

    print(f"授权已写入: {target}（remote=[{args.remote}]，权限 600）")
    print(f"旧配置备份: {backup if backup else '无（首次写入）'}")
    print("下一步: 执行 photoframe sync 验证同步是否成功")
    return 0


def cmd_web(args: argparse.Namespace) -> int:
    paths = Paths.from_root(args.root)
    from .web import run_web

    run_web(paths, host=args.host, port=args.port, verbose=args.verbose)
    return 0


def cmd_passwd(args: argparse.Namespace) -> int:
    paths = Paths.from_root(args.root)
    paths.ensure_dirs()
    setup_logging(paths.log_file, verbose=args.verbose)
    username = (args.username or "admin").strip()
    if not username:
        print("错误: 用户名不能为空", file=sys.stderr)
        return 2
    password = args.password
    if password is None:
        import getpass

        first = getpass.getpass("请输入后台密码（至少 6 位）: ")
        second = getpass.getpass("请再次输入密码: ")
        if first != second:
            print("错误: 两次输入的密码不一致", file=sys.stderr)
            return 1
        password = first
    if len(password) < 6:
        print("错误: 密码长度至少 6 位", file=sys.stderr)
        return 1

    from werkzeug.security import generate_password_hash

    with Database(paths.db_path) as db:
        db.set_setting("admin_username", username)
        db.set_setting("admin_password_hash", generate_password_hash(password))
        db.add_audit("set_password", f"username={username}")
    print(f"管理员密码已设置（用户名: {username}）")
    print("提示: 启动 Web 后台请执行 photoframe web --port 8080")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    finally:
        close_logging()


if __name__ == "__main__":
    sys.exit(main())
