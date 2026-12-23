"""在相框上一次性安装 WiFi 特权助手（/usr/local/sbin/ievan-wifi 包装脚本 + sudoers + systemd timer）。

用法：
    python deploy/setup_wifi_helper.py

会提示输入一次相框登录/sudo 密码（仅用于本次 root 安装）。安装后助手脚本本体位于
/opt/photoframe/ievan-wifi（归 renge，后续部署自动更新，无需再次 sudo 安装）；
/usr/local/sbin/ievan-wifi 仅作为 root 包装脚本执行它。
"""

from __future__ import annotations

import argparse
import getpass
import shlex
import sys
from pathlib import Path

try:
    import paramiko
except ImportError:  # pragma: no cover
    print("缺少依赖：请先执行  python -m pip install paramiko")
    sys.exit(2)

DEFAULT_KEY = Path.home() / ".ssh" / "id_ed25519_ievan"
DEPLOY_DIR = Path(__file__).resolve().parent


def connect(host: str, port: int, user: str, key_path: Path, password: str) -> paramiko.SSHClient:
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    if key_path.is_file():
        try:
            client.connect(
                host,
                port,
                username=user,
                key_filename=str(key_path),
                timeout=20,
                banner_timeout=40,
                auth_timeout=20,
                allow_agent=False,
                look_for_keys=False,
            )
            return client
        except Exception:  # noqa: BLE001
            client.close()
            client = paramiko.SSHClient()
            client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    client.connect(
        host,
        port,
        username=user,
        password=password,
        timeout=25,
        banner_timeout=45,
        auth_timeout=25,
        allow_agent=False,
        look_for_keys=False,
    )
    return client


def run_sudo(client: paramiko.SSHClient, password: str, script: str) -> tuple[int, str, str]:
    command = "sudo -S -p '' bash -c " + shlex.quote(script)
    stdin, stdout, stderr = client.exec_command(command, timeout=120)
    stdin.write(password + "\n")
    stdin.flush()
    try:
        stdin.channel.shutdown_write()
    except Exception:  # noqa: BLE001
        pass
    out = stdout.read().decode("utf-8", "replace")
    err = stderr.read().decode("utf-8", "replace")
    code = stdout.channel.recv_exit_status()
    return code, out, err


def main() -> int:
    parser = argparse.ArgumentParser(description="安装相框 WiFi 特权助手")
    parser.add_argument("--host", default="192.168.3.6")
    parser.add_argument("--port", type=int, default=22)
    parser.add_argument("--user", default="renge")
    parser.add_argument("--key", default=str(DEFAULT_KEY))
    args = parser.parse_args()

    password = getpass.getpass(f"{args.user}@{args.host} 登录/sudo 密码（仅用于本次安装）：")
    if not password:
        print("未输入密码，已取消。")
        return 2
    client = connect(args.host, args.port, args.user, Path(args.key), password)
    try:
        sftp = client.open_sftp()
        uploads = {
            DEPLOY_DIR / "ievan-wifi": "/tmp/ievan-wifi",
            DEPLOY_DIR / "ievan-wifi-auto.service": "/tmp/ievan-wifi-auto.service",
            DEPLOY_DIR / "ievan-wifi-auto.timer": "/tmp/ievan-wifi-auto.timer",
        }
        for local, remote in uploads.items():
            sftp.put(str(local), remote)
        sftp.close()

        sudoers_line = f"{args.user} ALL=(root) NOPASSWD: /usr/local/sbin/ievan-wifi"
        wrapper = "#!/bin/sh\nexec /usr/bin/python3 /opt/photoframe/ievan-wifi \"$@\"\n"
        script = f"""
set -e
install -d -o {args.user} -g {args.user} /opt/photoframe
install -m 755 -o {args.user} -g {args.user} /tmp/ievan-wifi /opt/photoframe/ievan-wifi
printf '%s' {shlex.quote(wrapper)} > /tmp/ievan-wifi-wrapper
install -m 755 -o root -g root /tmp/ievan-wifi-wrapper /usr/local/sbin/ievan-wifi
printf '%s\\n' {shlex.quote(sudoers_line)} > /tmp/ievan-wifi.sudoers
visudo -cf /tmp/ievan-wifi.sudoers
install -m 440 -o root -g root /tmp/ievan-wifi.sudoers /etc/sudoers.d/ievan-wifi
install -m 644 -o root -g root /tmp/ievan-wifi-auto.service /etc/systemd/system/ievan-wifi-auto.service
install -m 644 -o root -g root /tmp/ievan-wifi-auto.timer /etc/systemd/system/ievan-wifi-auto.timer
systemctl daemon-reload
systemctl enable --now ievan-wifi-auto.timer
rm -f /tmp/ievan-wifi /tmp/ievan-wifi-wrapper /tmp/ievan-wifi-auto.service /tmp/ievan-wifi-auto.timer /tmp/ievan-wifi.sudoers
"""
        code, out, err = run_sudo(client, password, script)
        if code != 0:
            print("安装失败：")
            print(out)
            print(err)
            return 1

        # 验证免密 sudo 规则与定时器状态
        stdin, stdout, stderr = client.exec_command(
            "sudo -n -l /usr/local/sbin/ievan-wifi >/dev/null 2>&1 && echo SUDO_OK; "
            "systemctl is-active ievan-wifi-auto.timer 2>&1",
            timeout=30,
        )
        check_out = stdout.read().decode("utf-8", "replace").strip()
        print(check_out)
        if "SUDO_OK" not in check_out:
            print("免密 sudo 验证失败，请检查 /etc/sudoers.d/ievan-wifi。")
            return 1
        print("WiFi 助手安装完成。现在可以在后台「WiFi」页面录入多个 WiFi，并自动按可达网络切换；兜底热点功能已包含在助手内。")
        return 0
    finally:
        try:
            client.close()
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    sys.exit(main())
