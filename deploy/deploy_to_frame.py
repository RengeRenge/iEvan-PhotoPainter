"""从开发 PC 部署到相框（交互输入 SSH 密码，不保存凭据）。

用法：
    python deploy/deploy_to_frame.py --host 192.168.3.6 --user renge
    python deploy/deploy_to_frame.py --skip-sync --skip-refresh   # 只更新代码与配置

流程：等待 SSH 可用 → 必要时升级 rclone（相框后台断点续传，本机 HTTP 供下载，轮询进度）
→ 上传代码包并解压到 /opt/photoframe → 更新 config.yaml（rclone_bin/rclone_source/ina219_address）
→ 安装 smbus2 → 重启 photoframe-web.service → 列出相册目录 → 后台同步照片（轮询进度）
→ 刷新刷屏。Wi-Fi 不稳定时自动重连 SSH，长任务一律后台执行 + 轮询。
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
import urllib.request
from pathlib import Path

try:
    import paramiko
except ImportError:  # pragma: no cover
    print("缺少 paramiko：请先执行  python -m pip install paramiko")
    sys.exit(2)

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
    log(f"本机缺少 rclone 压缩包，开始下载：{RCLONE_URL}")
    proxy = os.environ.get("HTTPS_PROXY") or "http://127.0.0.1:7890"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({"https": proxy, "http": proxy}))
    with opener.open(RCLONE_URL, timeout=120) as resp, open(path, "wb") as fh:
        fh.write(resp.read())
    log(f"已下载 rclone 压缩包：{path}（{path.stat().st_size} 字节）")
    return path


class RangeHTTPRequestHandler(http.server.SimpleHTTPRequestHandler):
    """支持 HTTP Range（断点续传）的静态文件处理器；SimpleHTTPRequestHandler 默认不支持。"""

    def send_head(self):  # type: ignore[override]
        path = self.translate_path(self.path)
        if os.path.isdir(path):
            return super().send_head()
        rng = self.headers.get("Range")
        if not rng or not rng.startswith("bytes="):
            return super().send_head()
        try:
            start_s, _, end_s = rng[6:].partition("-")
            fh = open(path, "rb")
            size = os.fstat(fh.fileno()).st_size
            start = int(start_s) if start_s else 0
            end = int(end_s) if end_s else size - 1
            end = min(end, size - 1)
            if start > end or start < 0:
                raise ValueError("invalid range")
            fh.seek(start)
            self.send_response(206)
            self.send_header("Content-Type", self.guess_type(path))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header("Content-Length", str(end - start + 1))
            self.end_headers()
            self._range_remaining = end - start + 1
            return fh
        except OSError:
            self.send_error(404)
            return None
        except ValueError:
            self.send_error(416)
            return None

    def copyfile(self, source, outputfile):  # type: ignore[override]
        remaining = getattr(self, "_range_remaining", None)
        if remaining is None:
            return super().copyfile(source, outputfile)
        try:
            while remaining > 0:
                chunk = source.read(min(65536, remaining))
                if not chunk:
                    break
                outputfile.write(chunk)
                remaining -= len(chunk)
        finally:
            self._range_remaining = None


class SSH:
    def __init__(self, host: str, port: int, user: str, password: str):
        self.host, self.port, self.user, self.password = host, port, user, password
        self.client: paramiko.SSHClient | None = None

    def connect(self) -> None:
        self.close()
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        client.connect(
            self.host,
            self.port,
            username=self.user,
            password=self.password,
            timeout=25,
            banner_timeout=45,
            auth_timeout=35,
            allow_agent=False,
            look_for_keys=False,
        )
        client.get_transport().set_keepalive(15)
        self.client = client

    def close(self) -> None:
        if self.client is not None:
            try:
                self.client.close()
            except Exception:  # noqa: BLE001
                pass
            self.client = None

    def ensure(self) -> None:
        transport = self.client.get_transport() if self.client is not None else None
        if self.client is None or transport is None or not transport.is_active():
            for attempt in range(1, 6):
                try:
                    self.connect()
                    return
                except Exception as exc:  # noqa: BLE001
                    log(f"SSH 重连失败（{attempt}/5）：{type(exc).__name__}: {exc}")
                    time.sleep(4)
            raise RuntimeError("无法建立 SSH 连接")

    def run(self, command: str, *, sudo: bool = False, timeout: int = 90, retries: int = 4) -> tuple[int, str, str]:
        last: Exception | None = None
        for attempt in range(1, retries + 1):
            try:
                self.ensure()
                assert self.client is not None
                full = f'sudo -S -p "" bash -c {chr(39)}{command}{chr(39)}' if sudo else command
                stdin, stdout, stderr = self.client.exec_command(full, timeout=timeout)
                if sudo:
                    stdin.write(self.password + "\n")
                    stdin.flush()
                out = stdout.read().decode("utf-8", "replace")
                err = stderr.read().decode("utf-8", "replace")
                return stdout.channel.recv_exit_status(), out, err
            except Exception as exc:  # noqa: BLE001 - 网络抖动时重连重试
                last = exc
                log(f"命令超时/中断（{attempt}/{retries}）：{type(exc).__name__}: {exc}")
                self.close()
                time.sleep(3)
        raise RuntimeError(f"SSH 命令多次失败：{last}")

    def put(self, local: Path, remote: str, retries: int = 4) -> None:
        last: Exception | None = None
        for attempt in range(1, retries + 1):
            try:
                self.ensure()
                assert self.client is not None
                sftp = self.client.open_sftp()
                try:
                    sftp.put(str(local), remote)
                finally:
                    sftp.close()
                return
            except Exception as exc:  # noqa: BLE001
                last = exc
                log(f"上传失败（{attempt}/{retries}）：{type(exc).__name__}: {exc}")
                self.close()
                time.sleep(3)
        raise RuntimeError(f"上传 {local.name} 多次失败：{last}")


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
    ssh.ensure()
    log("SSH 已连接")

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)

        # 2) rclone 升级（相框后台断点续传下载 + 轮询进度）
        try:
            code, out, _ = ssh.run("/usr/local/bin/rclone version 2>/dev/null | head -1", timeout=30)
        except RuntimeError:
            code, out = 1, ""
        need_rclone = code != 0 or "DEV" in out or not out.strip()
        if need_rclone and not args.skip_rclone:
            zip_path = ensure_rclone_zip(Path(args.rclone_zip))
            total = zip_path.stat().st_size
            pc_ip = local_ip_for(args.host)
            handler = functools.partial(RangeHTTPRequestHandler, directory=str(zip_path.parent))
            try:
                server = http.server.ThreadingHTTPServer(("0.0.0.0", 8765), handler)
            except OSError:
                server = http.server.ThreadingHTTPServer(("0.0.0.0", 0), handler)
            port = server.server_address[1]
            threading.Thread(target=server.serve_forever, daemon=True).start()
            url = f"http://{pc_ip}:{port}/{zip_path.name}"
            log(f"相框从本机下载 rclone：{url}（共 {total} 字节，支持断点续传）")

            def start_download() -> None:
                ssh.run(
                    f"cd /tmp && setsid nohup curl -sSL --retry 5 --retry-delay 2 -C - -o rclone.zip {url} "
                    f"> /tmp/dl.log 2>&1 < /dev/null & sleep 1; echo started",
                    timeout=30,
                )

            start_download()
            deadline = time.time() + 20 * 60
            last_report = 0.0
            last_restart = time.time()
            current = 0
            while time.time() < deadline:
                try:
                    _, out, _ = ssh.run("stat -c %s /tmp/rclone.zip 2>/dev/null || echo 0", timeout=20)
                    current = int(out.strip()) if out.strip().isdigit() else 0
                    _, running, _ = ssh.run("pgrep -x curl >/dev/null && echo yes || echo no", timeout=20)
                except RuntimeError as exc:
                    log(f"轮询中断：{exc}")
                    time.sleep(5)
                    continue
                if current > total:
                    log("本地 rclone.zip 比目标大，删除后重新下载")
                    ssh.run("rm -f /tmp/rclone.zip", timeout=20)
                    start_download()
                    last_restart = time.time()
                    time.sleep(6)
                    continue
                if current >= total:
                    break
                if time.time() - last_report >= 30:
                    pct = current * 100.0 / total
                    log(f"rclone 下载进度：{current}/{total}（{pct:.1f}%）")
                    last_report = time.time()
                if running.strip() != "yes" and time.time() - last_restart > 10:
                    log("下载进程已退出但文件未完成，重新断点续传…")
                    start_download()
                    last_restart = time.time()
                time.sleep(6)

            if current < total:
                log(f"rclone 下载未完成（{current}/{total}），跳过升级；稍后重跑本脚本会断点续传")
            else:
                code, out, err = ssh.run(
                    "python3 -c \"import zipfile; z=zipfile.ZipFile('/tmp/rclone.zip'); print(len(z.namelist()))\"",
                    timeout=60,
                )
                log(f"压缩包校验：code={code} entries={out.strip()} {err.strip()[:120]}")
                code, out, err = ssh.run(
                    "rm -rf /tmp/rclone-x && mkdir -p /tmp/rclone-x && python3 -m zipfile -e /tmp/rclone.zip /tmp/rclone-x",
                    timeout=120,
                )
                log(f"解压 rclone：code={code} {err.strip()[:160]}")
                code, out, err = ssh.run(
                    "install -m 755 /tmp/rclone-x/rclone-*-linux-arm64/rclone /usr/local/bin/rclone && /usr/local/bin/rclone version | head -1",
                    sudo=True,
                    timeout=120,
                )
                log(f"安装 rclone：code={code} {out.strip()} {err.strip()[:160]}")
            server.shutdown()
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
        try:
            code, out, err = ssh.run(
                "/opt/photoframe/venv/bin/pip install -q smbus2 2>&1 | tail -2; "
                "/opt/photoframe/venv/bin/python -c 'import smbus2; print(\"smbus2 ok\")'",
                timeout=240,
            )
            log(f"安装 smbus2：code={code} {out.strip()} {err.strip()[:160]}")
        except RuntimeError as exc:
            log(f"安装 smbus2 失败（不影响主流程，电量显示 N/A）：{exc}")

        # 6) 重启 Web 服务
        code, out, err = ssh.run(
            "systemctl restart photoframe-web.service && sleep 3 && systemctl is-active photoframe-web.service",
            sudo=True,
            timeout=60,
        )
        log(f"重启 web 服务：code={code} {out.strip()} {err.strip()[:160]}")
        try:
            with urllib.request.urlopen(f"http://{args.host}:8080/login", timeout=10) as resp:
                log(f"Web 后台 HTTP 状态：{resp.status}")
        except Exception as exc:  # noqa: BLE001
            log(f"Web 后台暂不可访问（可能仍在启动）：{exc}")

        # 7) 检查授权与目录
        code, out, err = ssh.run("/usr/local/bin/rclone lsd 'onedrive:' 2>&1 | head -12", timeout=60)
        log(f"OneDrive 根目录：\n{out.strip()}{err.strip()[:200]}")

        # 8) 同步（后台执行 + 轮询，避免 Wi-Fi 抖动打断长连接）
        if not args.skip_sync:
            log("开始在相框后台同步 OneDrive 照片…")
            ssh.run(
                "cd /opt/photoframe && setsid nohup env PHOTOFRAME_HOME=/opt/photoframe "
                "/opt/photoframe/venv/bin/photoframe sync > /tmp/sync.out 2>&1 < /dev/null & sleep 1; echo started",
                timeout=30,
            )
            deadline = time.time() + 25 * 60
            last_report = 0.0
            while time.time() < deadline:
                try:
                    _, out, _ = ssh.run(
                        "pgrep -f 'photoframe sync' >/dev/null && echo running || echo done", timeout=20
                    )
                except RuntimeError as exc:
                    log(f"同步轮询中断：{exc}")
                    time.sleep(5)
                    continue
                if out.strip() == "done":
                    break
                if time.time() - last_report >= 30:
                    try:
                        _, cnt, _ = ssh.run("ls /opt/photoframe/photos 2>/dev/null | wc -l", timeout=20)
                        log(f"同步进行中，已下载文件数：{cnt.strip()}")
                    except RuntimeError:
                        pass
                    last_report = time.time()
                time.sleep(8)
            code, out, err = ssh.run("tail -6 /tmp/sync.out", timeout=30)
            log(f"同步输出：\n{out.strip()}{err.strip()[:200]}")
            code, out, _ = ssh.run(
                "/opt/photoframe/venv/bin/python -c \"import sqlite3; c=sqlite3.connect('/opt/photoframe/data/photoframe.db'); "
                "print('photos', c.execute('select count(*) from photos').fetchone()[0])\"",
                timeout=30,
            )
            log(f"照片库统计：{out.strip()}")

        # 9) 刷新刷屏
        if not args.skip_refresh:
            try:
                code, out, err = ssh.run(
                    "cd /opt/photoframe && PHOTOFRAME_HOME=/opt/photoframe /opt/photoframe/venv/bin/photoframe refresh --force 2>&1 | tail -6",
                    timeout=240,
                )
                log(f"刷新刷屏：code={code} {out.strip()} {err.strip()[:300]}")
            except RuntimeError as exc:
                log(f"刷新刷屏超时/中断（相框端可能仍在执行）：{exc}")

    ssh.close()
    log("部署流程结束")
    return 0


if __name__ == "__main__":
    sys.exit(main())
