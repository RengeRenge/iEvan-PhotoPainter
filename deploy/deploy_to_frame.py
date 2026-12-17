"""从开发 PC 部署到相框（交互输入 SSH 密码，不保存凭据）。

用法：
    python deploy/deploy_to_frame.py --host 192.168.3.6 --user renge
    python deploy/deploy_to_frame.py --skip-sync --skip-refresh   # 只更新代码与配置

流程：等待 SSH 可用 → 必要时升级 rclone（PC 本地 HTTP 供相框下载）→ 上传代码包并解压到
/opt/photoframe → 更新 config.yaml（rclone_bin/rclone_source/ina219_address）→ 安装 smbus2
→ 重启 photoframe-web.service → 列出相册目录 → 同步照片 → 刷新刷屏。
"""

from __future__ import annotations

import argparse
import functools
import getpass
import http.server
import os
import socket
import sys
import tarfile
import tempfile
import threading
import time
from pathlib import Path

import paramiko

REPO_ROOT = Path(__file__).resolve().parent.parent
RCLONE_URL = "https://downloads.rclone.org/rclone-current-linux-arm64.zip"


def log(message: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} {message}", flush=True)


def local_ip_for(host: str) -> str:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect((host, 1))
        return sock.getsockname()[0]
    finally:
        sock.close()


def build_code_tarball(dest: Path) -> Path:
    with tarfile.open(dest, "w:gz") as tar:
        tar.add(REPO_ROOT / "photoframe", arcname="photoframe")
        tar.add(REPO_ROOT / "pyproject.toml", arcname="pyproject.toml")
    return dest


def ensure_rclone_zip(path: Path) -> Path:
    if path.is_file() and path.stat().st_size > 1_000_000:
        return path
    import urllib.request

    log(f"本机缺少 rclone 压缩包，开始下载：{RCLONE_URL}")
    proxy = os.environ.get("HTTPS_PROXY") or "http://127.0.0.1:7890"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({"https": proxy, "http": proxy}))
    with opener.open(RCLONE_URL, timeout=120) as resp, open(path, "wb") as fh:
        fh.write(resp.read())
    log(f"已下载 rclone 压缩包：{path}（{path.stat().st_size} 字节）")
    return path


class SSH:
    def __init__(self, host: str, port: int, user: str, password: str):
        self.host, self.port, self.user, self.password = host, port, user, password
        self.client: paramiko.SSHClient | None = None

    def connect(self, timeout: float = 30) -> None:
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        client.connect(
            self.host,
            self.port,
            username=self.user,
            password=self.password,
            timeout=timeout,
            banner_timeout=45,
            auth_timeout=35,
            allow_agent=False,
            look_for_keys=False,
        )
        client.get_transport().set_keepalive(15)
        self.client = client

    def run(self, command: str, *, sudo: bool = False, timeout: int = 300) -> tuple[int, str, str]:
        assert self.client is not None
        full = f'sudo -S -p "" bash -c {chr(39)}{command}{chr(39)}' if sudo else command
        stdin, stdout, stderr = self.client.exec_command(full, timeout=timeout)
        if sudo:
            stdin.write(self.password + "\n")
            stdin.flush()
        out = stdout.read().decode("utf-8", "replace")
        err = stderr.read().decode("utf-8", "replace")
        return stdout.channel.recv_exit_status(), out, err

    def put(self, local: Path, remote: str) -> None:
        assert self.client is not None
        sftp = self.client.open_sftp()
        try:
            sftp.put(str(local), remote)
        finally:
            sftp.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="部署 iEvan PhotoPainter 到相框")
    parser.add_argument("--host", default="192.168.3.6")
    parser.add_argument("--port", type=int, default=22)
    parser.add_argument("--user", default="renge")
    parser.add_argument("--source", default="onedrive:i颖", help="OneDrive 相册目录（rclone_source）")
    parser.add_argument("--rclone-zip", default=str(Path(tempfile.gettempdir()) / "rclone.zip"))
    parser.add_argument("--skip-rclone", action="store_true")
    parser.add_argument("--skip-sync", action="store_true")
    parser.add_argument("--skip-refresh", action="store_true")
    parser.add_argument("--wait-minutes", type=float, default=5, help="等待 SSH 可用的最长时间")
    args = parser.parse_args()

    password = os.environ.get("IEVAN_PASS") or getpass.getpass(f"{args.user}@{args.host} SSH 密码：")

    # 1) 等 SSH
    deadline = time.time() + args.wait_minutes * 60
    while True:
        try:
            probe = socket.create_connection((args.host, args.port), timeout=4)
            probe.close()
            break
        except OSError as exc:
            if time.time() >= deadline:
                log(f"SSH 端口不可达：{exc}；请确认相框已上电并连上 Wi-Fi")
                return 2
            time.sleep(5)

    ssh = SSH(args.host, args.port, args.user, password)
    for attempt in range(1, 6):
        try:
            ssh.connect()
            break
        except Exception as exc:  # noqa: BLE001
            log(f"SSH 连接失败（{attempt}/5）：{exc}")
            time.sleep(5)
    else:
        log("无法建立 SSH 连接")
        return 2
    log("SSH 已连接")

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)

        # 2) rclone 升级
        code, out, _ = ssh.run("/usr/local/bin/rclone version 2>/dev/null | head -1")
        need_rclone = code != 0 or "DEV" in out or not out.strip()
        if need_rclone and not args.skip_rclone:
            zip_path = ensure_rclone_zip(Path(args.rclone_zip))
            pc_ip = local_ip_for(args.host)
            handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(zip_path.parent))
            server = http.server.ThreadingHTTPServer(("0.0.0.0", 0), handler)
            port = server.server_address[1]
            threading.Thread(target=server.serve_forever, daemon=True).start()
            url = f"http://{pc_ip}:{port}/{zip_path.name}"
            log(f"相框从本机下载 rclone：{url}")
            size = zip_path.stat().st_size
            ok = False
            for attempt in range(1, 4):
                code, out, err = ssh.run(
                    f"cd /tmp && curl -sSL --retry 8 --retry-delay 2 -C - --max-time 300 -o rclone.zip {url}; stat -c %s /tmp/rclone.zip",
                    timeout=360,
                )
                log(f"下载（{attempt}/3）：code={code} size={out.strip()} {err.strip()[:160]}")
                if out.strip().endswith(str(size)):
                    ok = True
                    break
            server.shutdown()
            if not ok:
                log("rclone 下载未完成，跳过升级（可稍后重跑本脚本）")
            else:
                ssh.run("rm -rf /tmp/rclone-x && mkdir -p /tmp/rclone-x && python3 -m zipfile -e /tmp/rclone.zip /tmp/rclone-x", timeout=120)
                code, out, err = ssh.run(
                    "install -m 755 /tmp/rclone-x/rclone-*-linux-arm64/rclone /usr/local/bin/rclone && /usr/local/bin/rclone version | head -1",
                    sudo=True,
                    timeout=120,
                )
                log(f"安装 rclone：code={code} {out.strip()} {err.strip()[:160]}")
        elif need_rclone:
            log("跳过 rclone 升级（--skip-rclone）")
        else:
            log(f"rclone 已是新版：{out.strip()}")

        # 3) 上传代码
        tarball = build_code_tarball(tmp / "photoframe.tar.gz")
        ssh.put(tarball, "/tmp/pf.tgz")
        log("代码包已上传")
        code, out, err = ssh.run(
            "tar -xzf /tmp/pf.tgz -C /opt/photoframe && chown -R renge:renge /opt/photoframe && "
            "ls /opt/photoframe/photoframe/web.py /opt/photoframe/photoframe/system_info.py",
            sudo=True,
            timeout=120,
        )
        log(f"解压代码：code={code} {out.strip()} {err.strip()[:200]}")
        if code != 0:
            return 1

        # 4) 更新配置
        patch = (
            "import sys; sys.path.insert(0, '/opt/photoframe'); "
            "from photoframe.config import update_app_config; "
            "update_app_config('/opt/photoframe/config/config.yaml', {"
            f"'rclone_bin': '/usr/local/bin/rclone', 'rclone_source': {args.source!r}, 'ina219_address': '0x43'"
            "}); print(open('/opt/photoframe/config/config.yaml', encoding='utf-8').read())"
        )
        (tmp / "patch_cfg.py").write_text(patch, encoding="utf-8")
        ssh.put(tmp / "patch_cfg.py", "/tmp/patch_cfg.py")
        code, out, err = ssh.run("/opt/photoframe/venv/bin/python /tmp/patch_cfg.py", timeout=60)
        log(f"更新配置：code={code}\n{out}{err}")

        # 5) 电量计依赖
        code, out, err = ssh.run(
            "/opt/photoframe/venv/bin/pip install -q smbus2 2>&1 | tail -2; "
            "/opt/photoframe/venv/bin/python -c 'import smbus2; print(\"smbus2 ok\")'",
            timeout=240,
        )
        log(f"安装 smbus2：code={code} {out.strip()} {err.strip()[:160]}")

        # 6) 重启 Web 服务
        code, out, err = ssh.run(
            "systemctl restart photoframe-web.service && sleep 3 && systemctl is-active photoframe-web.service",
            sudo=True,
            timeout=60,
        )
        log(f"重启 web 服务：code={code} {out.strip()} {err.strip()[:160]}")

        # 7) 检查授权与目录
        code, out, err = ssh.run("/usr/local/bin/rclone lsd 'onedrive:' 2>&1 | head -12", timeout=60)
        log(f"OneDrive 根目录：\n{out.strip()}{err.strip()[:200]}")

        # 8) 同步
        if not args.skip_sync:
            log("开始同步 OneDrive 照片（最多 25 分钟）…")
            code, out, err = ssh.run(
                "cd /opt/photoframe && PHOTOFRAME_HOME=/opt/photoframe /opt/photoframe/venv/bin/photoframe sync 2>&1 | tail -6",
                timeout=1500,
            )
            log(f"同步结果：code={code} {out.strip()} {err.strip()[:300]}")
            code, out, _ = ssh.run(
                "/opt/photoframe/venv/bin/python -c \"import sqlite3; c=sqlite3.connect('/opt/photoframe/data/photoframe.db'); "
                "print('photos', c.execute('select count(*) from photos').fetchone()[0])\"",
                timeout=60,
            )
            log(f"照片库统计：{out.strip()}")

        # 9) 刷新刷屏
        if not args.skip_refresh:
            code, out, err = ssh.run(
                "cd /opt/photoframe && PHOTOFRAME_HOME=/opt/photoframe /opt/photoframe/venv/bin/photoframe refresh --force 2>&1 | tail -6",
                timeout=400,
            )
            log(f"刷新刷屏：code={code} {out.strip()} {err.strip()[:300]}")

    log("部署流程结束")
    return 0


if __name__ == "__main__":
    sys.exit(main())
