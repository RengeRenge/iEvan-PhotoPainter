"""OneDrive 同步（rclone sync 封装）与授权维护（FR-1 / FR-1a）。

- 同步：镜像 OneDrive 相册目录到本地 photos/，统一排除隐藏/临时文件；超时与错误处理。
- 授权维护：校验并写入 `rclone authorize "onedrive"` 产生的 token JSON 或完整 rclone.conf；
  写入前备份旧配置、原子写入、POSIX 下设 600 权限；绝不把 token 写进日志。
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

logger = logging.getLogger(__name__)

SYNC_EXCLUDES: tuple[str, ...] = (".*", "._*", "*.tmp", "*.part")
# 只同步支持的图片格式（FR-2）：相机胶卷里常混有视频/动图（单个可达数百 MB），全量镜像会撑爆 TF 卡。
# rclone 过滤规则按出现顺序匹配，--include 必须在 --exclude "*" 之前。
SYNC_INCLUDES: tuple[str, ...] = (
    "*.jpg", "*.jpeg", "*.png", "*.heic", "*.heif",
    "*.JPG", "*.JPEG", "*.PNG", "*.HEIC", "*.HEIF",
)
# 单文件大小上限与 FR-2 一致（50MB），超过的跳过（由 rclone 过滤）
SYNC_MAX_SIZE = "50M"
DEFAULT_REMOTE = "onedrive"
DEFAULT_TIMEOUT = 300

# 认证/授权类错误特征（匹配小写 stderr）
_AUTH_PATTERNS: tuple[str, ...] = (
    "invalid_grant",
    "invalid_client",
    "token expired",
    "token is expired",
    "unauthenticated",
    "unauthorized",
    "401",
    "oauth",
    "authentication",
    "invalid token",
    "couldn't fetch token",
    "failed to refresh token",
)
_TIMEOUT_PATTERNS: tuple[str, ...] = (
    "timeout",
    "timed out",
    "context deadline exceeded",
)

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r'("?(?:access_token|refresh_token|id_token|token|client_secret)"?\s*[:=]\s*"?)[^",\s}]+', re.I),
    re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]+", re.I),
)


@dataclass(frozen=True)
class SyncResult:
    ok: bool
    returncode: int | None
    duration: float
    error_type: str | None = None  # auth | timeout | other | rclone_missing | command_error
    message: str = ""


def redact(text: str) -> str:
    """脱敏：去掉疑似 token/secret 内容，避免进入日志与数据库状态。"""
    cleaned = text or ""
    for pattern in _SECRET_PATTERNS:
        cleaned = pattern.sub(r"\1***", cleaned)
    return cleaned


def summarize_error(text: str, limit: int = 500) -> str:
    """取 stderr/stdout 末尾非空行并脱敏、截断。"""
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    tail = " | ".join(lines[-5:]) if lines else ""
    tail = redact(tail)
    if len(tail) > limit:
        tail = tail[: limit - 3] + "..."
    return tail


def classify_rclone_error(stderr: str, returncode: int | None = None) -> str:
    """把 rclone 失败归类为 auth / timeout / other。"""
    text = (stderr or "").lower()
    if any(pattern in text for pattern in _AUTH_PATTERNS):
        return "auth"
    if any(pattern in text for pattern in _TIMEOUT_PATTERNS):
        return "timeout"
    return "other"


def build_sync_command(
    source: str,
    dest_dir: Path,
    *,
    rclone_bin: str = "rclone",
    config_path: Path | None = None,
) -> list[str]:
    """构建 rclone sync 参数：镜像同步、只取照片、排除隐藏/临时文件、显式 --config。"""
    cmd = [rclone_bin, "sync", source, str(dest_dir)]
    if config_path is not None:
        cmd += ["--config", str(config_path)]
    for pattern in SYNC_INCLUDES:
        cmd += ["--include", pattern]
    cmd += ["--exclude", "*", "--max-size", SYNC_MAX_SIZE]
    for pattern in SYNC_EXCLUDES:
        cmd += ["--exclude", pattern]
    return cmd


def sync_onedrive(
    source: str,
    photos_dir: str | Path,
    *,
    rclone_bin: str = "rclone",
    config_path: str | Path | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    runner: Callable[..., Any] | None = None,
) -> SyncResult:
    """执行一次 rclone sync。失败只返回结果，不抛异常（由上层决定是否清理本地）。"""
    photos_dir = Path(photos_dir)
    photos_dir.mkdir(parents=True, exist_ok=True)
    config_arg = Path(config_path) if config_path else None
    cmd = build_sync_command(source, photos_dir, rclone_bin=rclone_bin, config_path=config_arg)
    run = runner or subprocess.run

    start = time.monotonic()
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
        return SyncResult(
            ok=False,
            returncode=None,
            duration=time.monotonic() - start,
            error_type="rclone_missing",
            message=f"找不到 rclone 可执行文件: {rclone_bin}",
        )
    except subprocess.TimeoutExpired:
        return SyncResult(
            ok=False,
            returncode=None,
            duration=time.monotonic() - start,
            error_type="timeout",
            message=f"同步超时（超过 {timeout} 秒）",
        )
    except OSError as exc:
        return SyncResult(
            ok=False,
            returncode=None,
            duration=time.monotonic() - start,
            error_type="command_error",
            message=redact(str(exc)),
        )

    duration = time.monotonic() - start
    stdout = getattr(proc, "stdout", "") or ""
    stderr = getattr(proc, "stderr", "") or ""
    returncode = getattr(proc, "returncode", None)

    if returncode == 0:
        logger.debug("rclone sync 输出: %s", summarize_error(stdout))
        return SyncResult(ok=True, returncode=0, duration=duration)

    error_type = classify_rclone_error(stderr, returncode)
    message = summarize_error(stderr) or summarize_error(stdout) or f"rclone 退出码 {returncode}"
    return SyncResult(ok=False, returncode=returncode, duration=duration, error_type=error_type, message=message)


# ---- 照片上传 / 删除（写回 OneDrive）----


def normalize_rel_path(rel_path: str) -> str:
    """校验并规范化相册内相对路径（不允许绝对路径与 .. 穿越）。"""
    rel = (rel_path or "").strip().replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    if not rel or rel.startswith("/"):
        raise ValueError(f"非法相册相对路径: {rel_path!r}")
    if any(part in ("", ".", "..") for part in rel.split("/")):
        raise ValueError(f"非法相册相对路径: {rel_path!r}")
    return rel


def remote_file_path(source: str, rel_path: str) -> str:
    """拼出 OneDrive 远端文件路径，如 onedrive:相册/a.jpg。"""
    source = (source or "").strip().rstrip("/")
    if not source:
        raise ValueError("未配置 rclone_source")
    rel = normalize_rel_path(rel_path)
    if source.endswith(":"):
        return f"{source}{rel}"
    return f"{source}/{rel}"


def _with_config(cmd: list[str], config_path: str | Path | None) -> list[str]:
    if config_path is not None:
        cmd += ["--config", str(config_path)]
    return cmd


def _run_rclone_simple(
    cmd: list[str],
    *,
    timeout: int,
    runner: Callable[..., Any] | None = None,
) -> tuple[int | None, str, str, str | None]:
    """执行单次 rclone 写操作，返回 (returncode, stdout, stderr, 启动/超时错误)。"""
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
        return None, "", "", f"找不到 rclone 可执行文件: {cmd[0]}"
    except subprocess.TimeoutExpired:
        return None, "", "", f"rclone 操作超时（超过 {timeout} 秒）"
    except OSError as exc:
        return None, "", "", redact(str(exc))
    return (
        getattr(proc, "returncode", None),
        getattr(proc, "stdout", "") or "",
        getattr(proc, "stderr", "") or "",
        None,
    )


def _is_not_found(stderr: str, returncode: int | None) -> bool:
    if returncode in (3, 4):  # rclone: directory/file not found
        return True
    text = (stderr or "").lower()
    return any(
        marker in text
        for marker in ("not found", "no such file", "doesn't exist", "does not exist", "object not found")
    )


def remote_file_exists(
    source: str,
    rel_path: str,
    *,
    rclone_bin: str = "rclone",
    config_path: str | Path | None = None,
    timeout: int = 60,
    runner: Callable[..., Any] | None = None,
) -> tuple[bool | None, str | None]:
    """检查 OneDrive 远端文件是否存在；返回 (存在, 错误信息)。错误时存在为 None。"""
    try:
        remote = remote_file_path(source, rel_path)
    except ValueError as exc:
        return None, str(exc)
    cmd = _with_config([rclone_bin, "lsjson", "--stat", remote], config_path)
    rc, stdout, stderr, err = _run_rclone_simple(cmd, timeout=timeout, runner=runner)
    if err:
        return None, err
    if rc == 0:
        return True, None
    if _is_not_found(stderr, rc):
        return False, None
    message = summarize_error(stderr) or summarize_error(stdout) or f"rclone 退出码 {rc}"
    return None, message


def upload_photo_to_onedrive(
    local_path: str | Path,
    source: str,
    rel_path: str,
    *,
    rclone_bin: str = "rclone",
    config_path: str | Path | None = None,
    timeout: int = 300,
    runner: Callable[..., Any] | None = None,
) -> tuple[bool, str]:
    """上传单张照片到 OneDrive；同名文件默认拒绝覆盖。返回 (成功, 错误信息)。"""
    try:
        remote = remote_file_path(source, rel_path)
    except ValueError as exc:
        return False, str(exc)
    exists, error = remote_file_exists(
        source,
        rel_path,
        rclone_bin=rclone_bin,
        config_path=config_path,
        timeout=min(int(timeout), 60),
        runner=runner,
    )
    if error:
        return False, f"检查 OneDrive 同名文件失败：{error}"
    if exists:
        return False, f"OneDrive 相册中已存在同名文件：{normalize_rel_path(rel_path)}"
    cmd = _with_config([rclone_bin, "copyto", str(local_path), remote], config_path)
    rc, stdout, stderr, err = _run_rclone_simple(cmd, timeout=timeout, runner=runner)
    if err:
        return False, err
    if rc == 0:
        return True, ""
    message = summarize_error(stderr) or summarize_error(stdout) or f"rclone 退出码 {rc}"
    return False, message


def delete_photo_from_onedrive(
    source: str,
    rel_path: str,
    *,
    rclone_bin: str = "rclone",
    config_path: str | Path | None = None,
    timeout: int = 300,
    runner: Callable[..., Any] | None = None,
) -> tuple[bool, str]:
    """从 OneDrive 删除单个文件；远端已不存在视为成功。返回 (成功, 错误信息)。"""
    try:
        remote = remote_file_path(source, rel_path)
    except ValueError as exc:
        return False, str(exc)
    cmd = _with_config([rclone_bin, "deletefile", remote], config_path)
    rc, stdout, stderr, err = _run_rclone_simple(cmd, timeout=timeout, runner=runner)
    if err:
        return False, err
    if rc == 0 or _is_not_found(stderr, rc):
        return True, ""
    message = summarize_error(stderr) or summarize_error(stdout) or f"rclone 退出码 {rc}"
    return False, message


# ---- OneDrive 授权维护 ----

REQUIRED_TOKEN_KEYS: tuple[str, ...] = ("access_token", "refresh_token", "expiry")
_SECTION_RE = re.compile(r"^\s*\[([^\]]+)\]\s*$")


def default_rclone_config_path() -> Path:
    if os.name == "nt":
        appdata = os.environ.get("APPDATA")
        if appdata:
            return Path(appdata) / "rclone" / "rclone.conf"
    return Path.home() / ".config" / "rclone" / "rclone.conf"


def validate_token_dict(token: Any) -> dict[str, Any]:
    if not isinstance(token, dict):
        raise ValueError("token 必须是 JSON 对象")
    missing = [key for key in REQUIRED_TOKEN_KEYS if not token.get(key)]
    if missing:
        raise ValueError(f"token 缺少必要字段: {', '.join(missing)}")
    if not isinstance(token.get("refresh_token"), str):
        raise ValueError("token.refresh_token 必须是字符串")
    return token


def validate_token_json(text: str) -> dict[str, Any]:
    """校验 `rclone authorize` 输出的 token JSON。"""
    content = (text or "").strip()
    if not content:
        raise ValueError("token 内容为空")
    try:
        data = json.loads(content)
    except json.JSONDecodeError as exc:
        raise ValueError(f"token 不是合法的 JSON: {exc}") from exc
    return validate_token_dict(data)


def _section_values(config_text: str, remote: str) -> dict[str, str]:
    """提取指定 remote 段的 key -> 原始值（仅支持单行 value）。"""
    values: dict[str, str] = {}
    in_section = False
    found = False
    for line in config_text.splitlines():
        match = _SECTION_RE.match(line)
        if match:
            in_section = match.group(1) == remote
            found = found or in_section
            continue
        if in_section and "=" in line:
            key, value = line.split("=", 1)
            values[key.strip().lower()] = value.strip()
    if not found:
        raise ValueError(f"rclone 配置中找不到 [{remote}] remote")
    return values


def merge_token_into_config(config_text: str, remote: str, token: dict[str, Any]) -> str:
    """把新 token 合并进指定 remote 段，保留其他字段与配置段不变。"""
    validate_token_dict(token)
    _section_values(config_text, remote)  # 校验 remote 存在

    token_line = "token = " + json.dumps(token, ensure_ascii=False, separators=(",", ":"))
    out: list[str] = []
    in_section = False
    replaced = False
    for line in config_text.splitlines():
        match = _SECTION_RE.match(line)
        if match:
            if in_section and not replaced:
                out.append(token_line)
                replaced = True
            in_section = match.group(1) == remote
            out.append(line)
            continue
        if in_section and "=" in line and line.split("=", 1)[0].strip().lower() == "token":
            if not replaced:
                out.append(token_line)
                replaced = True
            continue
        out.append(line)
    if in_section and not replaced:
        out.append(token_line)
        replaced = True
    if not replaced:
        raise ValueError(f"rclone 配置中找不到 [{remote}] remote")
    return "\n".join(out) + "\n"


def validate_rclone_config_text(config_text: str, remote: str = DEFAULT_REMOTE) -> dict[str, Any]:
    """校验完整 rclone.conf 中指定 remote 存在且为 onedrive，token 合法。返回解析后的 token。"""
    values = _section_values(config_text, remote)
    remote_type = values.get("type", "").strip().lower()
    if remote_type != "onedrive":
        raise ValueError(f"[{remote}] remote 的 type 为 {remote_type!r}，必须是 onedrive")
    token_text = values.get("token", "")
    if not token_text:
        raise ValueError(f"[{remote}] remote 缺少 token 字段")
    return validate_token_json(token_text)


def _chmod_600(path: Path) -> None:
    if os.name == "nt":
        return
    try:
        os.chmod(path, 0o600)
    except OSError as exc:  # pragma: no cover
        logger.warning("设置权限 600 失败（%s）: %s", path, exc)


def backup_rclone_config(config_path: str | Path) -> Path | None:
    """把当前 rclone.conf 备份为 <name>.bak（覆盖保留最近一份，权限 600）。"""
    config_path = Path(config_path)
    if not config_path.is_file():
        return None
    backup = config_path.with_name(config_path.name + ".bak")
    shutil.copy2(config_path, backup)
    _chmod_600(backup)
    return backup


def _backup_and_write(config_path: Path, new_text: str) -> Path | None:
    config_path.parent.mkdir(parents=True, exist_ok=True)
    backup = backup_rclone_config(config_path)
    tmp = config_path.with_name(config_path.name + ".tmp")
    tmp.write_text(new_text, encoding="utf-8")
    _chmod_600(tmp)
    os.replace(tmp, config_path)
    _chmod_600(config_path)
    return backup


def merge_device_auth_into_config(
    config_text: str,
    remote: str,
    token: dict[str, Any],
    client_id: str,
    client_secret: str,
    *,
    drive_id: str | None = None,
    drive_type: str | None = None,
) -> str:
    """设备码授权写入：更新 token/client_id，可选 client_secret 与 drive_id/drive_type。

    - client_secret 为空表示使用公共客户端（推荐，无密码过期问题）：不写入 client_secret，
      并移除已有 remote 中的 client_secret 字段；
    - 若配置中没有 [remote] 段会自动创建（type = onedrive）；已有 remote 的其他字段与其他配置段保持不变。
    """
    validate_token_dict(token)
    client_id = (client_id or "").strip()
    client_secret = (client_secret or "").strip()
    if not client_id:
        raise ValueError("client_id 不能为空")
    token_line = "token = " + json.dumps(token, ensure_ascii=False, separators=(",", ":"))
    desired: dict[str, str] = {
        "token": token_line,
        "client_id": f"client_id = {client_id}",
    }
    remove_keys: set[str] = set()
    if client_secret:
        desired["client_secret"] = f"client_secret = {client_secret}"
    else:
        remove_keys.add("client_secret")
    if drive_id:
        desired["drive_id"] = f"drive_id = {drive_id}"
    if drive_type:
        desired["drive_type"] = f"drive_type = {drive_type}"

    lines = config_text.splitlines() if config_text and config_text.strip() else []
    headers = [m.group(1) for line in lines if (m := _SECTION_RE.match(line))]

    if remote not in headers:
        section = [f"[{remote}]", "type = onedrive"]
        for key in ("client_id", "client_secret", "token", "drive_type", "drive_id"):
            if key in desired:
                section.append(desired[key])
        if lines and lines[-1].strip() != "":
            lines.append("")
        lines.extend(section)
        return "\n".join(lines) + "\n"

    existing = _section_values(config_text, remote)
    remote_type = existing.get("type", "").strip().lower()
    if remote_type not in ("", "onedrive"):
        raise ValueError(f"[{remote}] remote 的 type 为 {existing.get('type')!r}，必须是 onedrive")

    start = next(
        i for i, line in enumerate(lines) if (m := _SECTION_RE.match(line)) and m.group(1) == remote
    )
    end = next((i for i in range(start + 1, len(lines)) if _SECTION_RE.match(lines[i])), len(lines))

    new_section: list[str] = []
    seen: set[str] = set()
    has_type = False
    for line in lines[start + 1 : end]:
        if "=" in line:
            key = line.split("=", 1)[0].strip().lower()
            if key == "type":
                has_type = True
            if key in remove_keys:
                continue
            if key in desired:
                if key not in seen:
                    new_section.append(desired[key])
                    seen.add(key)
                continue
        new_section.append(line)
    if not has_type:
        new_section.insert(0, "type = onedrive")
    for key in ("client_id", "client_secret", "token", "drive_type", "drive_id"):
        if key in desired and key not in seen:
            new_section.append(desired[key])

    result = lines[: start + 1] + new_section + lines[end:]
    return "\n".join(result) + "\n"


def update_device_auth(
    config_path: str | Path,
    token: dict[str, Any],
    client_id: str,
    client_secret: str,
    *,
    remote: str = DEFAULT_REMOTE,
    drive_id: str | None = None,
    drive_type: str | None = None,
) -> Path | None:
    """设备码授权写入 rclone.conf（自动备份旧配置并设 600 权限）。"""
    config_path = Path(config_path)
    current_text = config_path.read_text(encoding="utf-8") if config_path.is_file() else ""
    merged = merge_device_auth_into_config(
        current_text,
        remote,
        token,
        client_id,
        client_secret,
        drive_id=drive_id,
        drive_type=drive_type,
    )
    backup = _backup_and_write(config_path, merged)
    logger.info("设备码授权已写入 [%s]（已同步 client_id/client_secret，旧配置备份: %s）", remote, backup)
    return backup


def update_rclone_token(
    config_path: str | Path,
    token: str | dict[str, Any],
    *,
    remote: str = DEFAULT_REMOTE,
) -> Path | None:
    """把 token JSON 合并写入 rclone.conf；返回备份路径（没有旧配置时为 None）。"""
    config_path = Path(config_path)
    if not config_path.is_file():
        raise ValueError(f"rclone 配置文件不存在: {config_path}")
    token_dict = validate_token_json(token) if isinstance(token, str) else validate_token_dict(token)
    try:
        current_text = config_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"无法读取 rclone 配置 {config_path}: {exc}") from exc
    merged = merge_token_into_config(current_text, remote, token_dict)
    backup = _backup_and_write(config_path, merged)
    logger.info("已更新 [%s] 的 OneDrive 授权 token（旧配置已备份: %s）", remote, backup)
    return backup


def install_rclone_config(
    config_path: str | Path,
    config_text: str,
    *,
    remote: str = DEFAULT_REMOTE,
) -> Path | None:
    """校验并整份替换 rclone.conf（Web 上传完整配置时使用）。"""
    if not (config_text or "").strip():
        raise ValueError("rclone 配置内容为空")
    validate_rclone_config_text(config_text, remote=remote)
    config_path = Path(config_path)
    backup = _backup_and_write(config_path, config_text if config_text.endswith("\n") else config_text + "\n")
    logger.info("已替换 rclone 配置（旧配置已备份: %s）", backup)
    return backup


def load_token_file(path: str | Path) -> dict[str, Any]:
    path = Path(path)
    if not path.is_file():
        raise ValueError(f"token 文件不存在: {path}")
    return validate_token_json(path.read_text(encoding="utf-8"))
