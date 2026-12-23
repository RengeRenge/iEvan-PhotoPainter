"""WiFi 配置管理：校验、解析 nmcli 状态、写入配置并调用特权助手应用到 NetworkManager。"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any, Callable

from .config import Paths

HELPER_PATH = "/usr/local/sbin/ievan-wifi"
WIFI_CONFIG_NAME = "wifi.json"
NMCLI = "nmcli"
DEFAULT_AP_CONFIG: dict[str, Any] = {
    "enabled": True,
    "ssid": "ievan-setup",
    "password": "20260913",
    "idle_minutes": 1,
    "probe_seconds": 180,
}
Runner = Callable[..., Any]


def _run(cmd: list[str], runner: Runner | None = None, timeout: int = 30) -> Any:
    if runner is not None:
        return runner(cmd, capture_output=True, text=True, timeout=timeout)
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)


def split_terse(line: str) -> list[str]:
    """解析 nmcli -t 输出（冒号分隔，反斜杠转义）。"""
    fields: list[str] = []
    buf: list[str] = []
    escaped = False
    for ch in line:
        if escaped:
            buf.append(ch)
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == ":":
            fields.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    if escaped:
        buf.append("\\")
    fields.append("".join(buf))
    return fields


def parse_wifi_list(output: str) -> tuple[str | None, list[dict[str, Any]]]:
    """解析 `nmcli -t -f ACTIVE,SSID,SIGNAL,SECURITY device wifi list`。"""
    active: str | None = None
    by_ssid: dict[str, dict[str, Any]] = {}
    for raw_line in output.splitlines():
        line = raw_line.strip("\r\n")
        if not line:
            continue
        parts = split_terse(line)
        if len(parts) < 4:
            continue
        is_active, ssid, signal_text, security = parts[0], parts[1], parts[2], parts[3]
        if not ssid:
            continue
        try:
            signal = int(signal_text)
        except ValueError:
            signal = 0
        if is_active == "yes":
            active = ssid
        existing = by_ssid.get(ssid)
        if existing is None or signal > existing["signal"]:
            by_ssid[ssid] = {"ssid": ssid, "signal": signal, "security": security or "开放"}
    available = sorted(by_ssid.values(), key=lambda item: (-item["signal"], item["ssid"]))
    return active, available


def get_wifi_status(*, runner: Runner | None = None) -> dict[str, Any]:
    try:
        proc = _run(
            [
                NMCLI,
                "-t",
                "-f",
                "ACTIVE,SSID,SIGNAL,SECURITY",
                "device",
                "wifi",
                "list",
                "--rescan",
                "auto",
            ],
            runner=runner,
            timeout=30,
        )
    except FileNotFoundError:
        return {"active_ssid": None, "available": [], "error": "未找到 nmcli 命令"}
    except Exception as exc:  # noqa: BLE001 - 设备状态读取失败不应阻塞页面
        return {"active_ssid": None, "available": [], "error": str(exc)}
    if getattr(proc, "returncode", 1) != 0:
        message = ((getattr(proc, "stderr", "") or getattr(proc, "stdout", "")) or "").strip()
        return {"active_ssid": None, "available": [], "error": message or "扫描 WiFi 失败"}
    active, available = parse_wifi_list(getattr(proc, "stdout", "") or "")
    return {"active_ssid": active, "available": available, "error": None}


def helper_installed() -> bool:
    return os.path.isfile(HELPER_PATH)


def validate_ssid(ssid: str) -> str:
    ssid = (ssid or "").strip()
    if not ssid:
        raise ValueError("SSID 不能为空")
    if len(ssid.encode("utf-8")) > 32:
        raise ValueError("SSID 过长（最多 32 字节）")
    if any(ord(ch) < 32 for ch in ssid):
        raise ValueError("SSID 不能包含控制字符")
    return ssid


def validate_password(password: str) -> str:
    password = password or ""
    if not password:
        return ""
    if len(password) < 8 or len(password) > 63:
        raise ValueError("WiFi 密码长度需为 8–63 位（开放网络留空）")
    if any(ord(ch) < 32 for ch in password):
        raise ValueError("WiFi 密码不能包含控制字符")
    return password


def validate_priority(raw: Any) -> int:
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        raise ValueError("优先级需为 0–999 的整数") from None
    if value < 0 or value > 999:
        raise ValueError("优先级需为 0–999 的整数")
    return value


def _normalize_ap(raw: Any) -> dict[str, Any]:
    ap = dict(DEFAULT_AP_CONFIG)
    if isinstance(raw, dict):
        ap["enabled"] = bool(raw.get("enabled", DEFAULT_AP_CONFIG["enabled"]))
        ap["ssid"] = str(raw.get("ssid") or DEFAULT_AP_CONFIG["ssid"]).strip() or DEFAULT_AP_CONFIG["ssid"]
        if "password" in raw:
            ap["password"] = str(raw.get("password") or "")
        try:
            ap["idle_minutes"] = min(120, max(1, int(raw.get("idle_minutes", DEFAULT_AP_CONFIG["idle_minutes"]))))
        except (TypeError, ValueError):
            ap["idle_minutes"] = DEFAULT_AP_CONFIG["idle_minutes"]
        try:
            ap["probe_seconds"] = min(3600, max(30, int(raw.get("probe_seconds", DEFAULT_AP_CONFIG["probe_seconds"]))))
        except (TypeError, ValueError):
            ap["probe_seconds"] = DEFAULT_AP_CONFIG["probe_seconds"]
    return ap


def load_wifi_config(paths: Paths) -> dict[str, Any]:
    """读取 wifi.json，兼容旧版纯数组格式；返回 {"networks": [...], "ap": {...}}。"""
    target = paths.data_dir / WIFI_CONFIG_NAME
    raw: Any = None
    if target.is_file():
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raw = None
    if isinstance(raw, list):
        raw_networks, raw_ap = raw, {}
    elif isinstance(raw, dict):
        raw_networks = raw.get("networks") or []
        raw_ap = raw.get("ap") if isinstance(raw.get("ap"), dict) else {}
    else:
        raw_networks, raw_ap = [], {}
    networks: list[dict[str, Any]] = []
    for item in raw_networks if isinstance(raw_networks, list) else []:
        if not isinstance(item, dict):
            continue
        ssid = str(item.get("ssid") or "")
        if not ssid:
            continue
        try:
            net_id = int(item.get("id"))
            priority = int(item.get("priority") or 0)
        except (TypeError, ValueError):
            continue
        networks.append(
            {
                "id": net_id,
                "ssid": ssid,
                "password": str(item.get("password") or ""),
                "priority": priority,
                "hidden": bool(item.get("hidden")),
            }
        )
    return {"networks": networks, "ap": _normalize_ap(raw_ap)}


def write_wifi_config(
    paths: Paths,
    networks: list[dict[str, Any]],
    ap: dict[str, Any] | None = None,
) -> Path:
    target = paths.data_dir / WIFI_CONFIG_NAME
    target.parent.mkdir(parents=True, exist_ok=True)
    if ap is None:
        ap = load_wifi_config(paths)["ap"]
    ap_payload = _normalize_ap(ap)
    payload = {
        "networks": [
            {
                "id": int(item["id"]),
                "ssid": str(item["ssid"]),
                "password": str(item.get("password") or ""),
                "priority": int(item.get("priority") or 0),
                "hidden": bool(item.get("hidden")),
            }
            for item in networks
        ],
        "ap": ap_payload,
    }
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, target)
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    return target


def validate_ap_config(
    *,
    enabled: bool,
    ssid: str,
    password: str,
    idle_minutes: Any,
    existing_password: str = "",
) -> dict[str, Any]:
    ssid = validate_ssid(ssid)
    password = password or ""
    if not password:
        password = existing_password or ""
    if password:
        if len(password) < 8 or len(password) > 63:
            raise ValueError("热点密码长度需为 8–63 位")
        if any(ord(ch) < 32 for ch in password):
            raise ValueError("热点密码不能包含控制字符")
    elif enabled:
        raise ValueError("启用兜底热点需要设置 8–63 位热点密码")
    try:
        idle = int(str(idle_minutes).strip())
    except (TypeError, ValueError):
        raise ValueError("等待时间需为 1–120 的整数") from None
    if idle < 1 or idle > 120:
        raise ValueError("等待时间需为 1–120 的整数")
    return {
        "enabled": bool(enabled),
        "ssid": ssid,
        "password": password,
        "idle_minutes": idle,
        "probe_seconds": int(DEFAULT_AP_CONFIG["probe_seconds"]),
    }


def get_helper_status(*, runner: Runner | None = None) -> dict[str, Any] | None:
    if not helper_installed():
        return None
    try:
        proc = _run(["sudo", "-n", HELPER_PATH, "status"], runner=runner, timeout=20)
    except Exception:  # noqa: BLE001 - 状态读取失败不应阻塞页面
        return None
    if getattr(proc, "returncode", 1) != 0:
        return None
    try:
        data = json.loads((getattr(proc, "stdout", "") or "").strip() or "{}")
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    return data


def _run_helper(action: str, *, runner: Runner | None, timeout: int = 120) -> tuple[bool, str]:
    try:
        proc = _run(["sudo", "-n", HELPER_PATH, action], runner=runner, timeout=timeout)
    except FileNotFoundError:
        return False, "未找到 sudo 命令"
    except Exception as exc:  # noqa: BLE001
        return False, f"调用 WiFi 助手失败：{exc}"
    output = ((getattr(proc, "stdout", "") or "") + (getattr(proc, "stderr", "") or "")).strip()
    if getattr(proc, "returncode", 1) != 0:
        code = getattr(proc, "returncode", "?")
        return False, output or f"WiFi 助手执行失败（退出码 {code}）"
    return True, output


def apply_wifi_config(
    paths: Paths,
    networks: list[dict[str, Any]],
    *,
    runner: Runner | None = None,
    ap: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    write_wifi_config(paths, networks, ap)
    if not helper_installed():
        return False, "尚未安装 WiFi 助手：请在电脑上运行 deploy/setup_wifi_helper.py 完成一次性安装。"
    ok, output = _run_helper("apply", runner=runner, timeout=120)
    if not ok:
        return False, output or "应用 WiFi 配置失败"
    return True, output or "WiFi 配置已应用"


def apply_ap_config(
    paths: Paths,
    networks: list[dict[str, Any]],
    ap: dict[str, Any],
    *,
    runner: Runner | None = None,
) -> tuple[bool, str]:
    write_wifi_config(paths, networks, ap)
    if not helper_installed():
        return False, "尚未安装 WiFi 助手：请在电脑上运行 deploy/setup_wifi_helper.py 完成一次性安装。"
    ok, output = _run_helper("apply-ap", runner=runner, timeout=60)
    if not ok:
        return False, output or "应用兜底热点设置失败"
    return True, output or "兜底热点设置已应用"
