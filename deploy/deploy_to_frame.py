"""从开发 PC 部署到相框（交互输入 SSH 密码，不保存凭据）。

用法：
    python deploy/deploy_to_frame.py --host 192.168.3.6 --user renge
    python deploy/deploy_to_frame.py --skip-sync --skip-refresh   # 只更新代码与配置

流程：等待 SSH 可用 → 必要时升级 rclone（SFTP 分块续传，避开 HTTP/防火墙与 Wi-Fi 抖动）
→ 上传代码包并解压到 /opt/photoframe → 更新 config.yaml（rclone_bin/rclone_source/ina219_address）
→ 安装 smbus2 → 重启 photoframe-web.service → 校验新页面 → 列出相册目录 → 后台同步（轮询）
→ 刷新刷屏。全过程写入 deploy/last_deploy.log，便于事后排查。
"""

from __future__ import annotations

import argparse
import getpass
import os
import socket
import sys
import tarfile
import tempfile
import time
import traceback
import urllib.error
import urllib.request
from pathlib import Path

try:
    import paramiko
except ImportError:  # pragma: no cover
    print("缺少 paramiko：请先执行  python -m pip install paramiko")
    sys.exit(2)

REPO_ROOT = Path(__file__).resolve().parent.parent
LOG_FILE = Path(__file__).resolve().parent / "last_deploy.log"
RCLONE_URL = "https://downloads.rclone.org/rclone-current-linux-arm64.zip"
CHUNK_SIZE = 2 * 1024 * 1024


def log(message: str) -> None:
    line = f"{time.strftime('%H:%M:%S')} {message}"
    print(line, flush=True)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def build_code_tarball(dest: Path) -> Path:
    def _filter(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
        parts = info.name.split("/")
        if "__pycache__" in parts or ".pytest_cache" in parts or info.name.endswith(".pyc"):
            return None
        return info

    with tarfile.open(dest, "w:gz") as tar:
        tar.add(REPO_ROOT / "photoframe", arcname="photoframe", filter=_filter)
        tar.add(REPO_ROOT / "pyproject.toml", arcname="pyproject.toml")
        helper = REPO_ROOT / "deploy" / "ievan-wifi"
        if helper.is_file():
            tar.add(helper, arcname="ievan-wifi", filter=_filter)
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


class SSH:
    def __init__(self, host: str, port: int, user: str, password: str = "", key_filename: Path | None = None):
        self.host, self.port, self.user, self.password = host, port, user, password
        self.key_filename = key_filename
        self.client: paramiko.SSHClient | None = None

    def _connect_kwargs(self) -> dict:
        return dict(
            hostname=self.host,
            port=self.port,
            username=self.user,
            timeout=25,
            banner_timeout=45,
            auth_timeout=35,
            allow_agent=False,
            look_for_keys=False,
        )

    def connect(self) -> None:
        self.close()
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        key_ok = False
        if self.key_filename and Path(self.key_filename).is_file():
            try:
                client.connect(key_filename=str(self.key_filename), **self._connect_kwargs())
                key_ok = True
            except paramiko.AuthenticationException:
                try:
                    client.close()
                except Exception:  # noqa: BLE001
                    pass
                client = paramiko.SSHClient()
                client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        if not key_ok:
            if not self.password:
                raise paramiko.AuthenticationException("密钥登录失败，且未提供密码")
            client.connect(password=self.password, **self._connect_kwargs())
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
                except paramiko.AuthenticationException:
                    raise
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
                    try:
                        stdin.channel.shutdown_write()
                    except Exception:  # noqa: BLE001
                        pass
                out = stdout.read().decode("utf-8", "replace")
                err = stderr.read().decode("utf-8", "replace")
                return stdout.channel.recv_exit_status(), out, err
            except Exception as exc:  # noqa: BLE001 - 网络抖动时重连重试
                last = exc
                log(f"命令超时/中断（{attempt}/{retries}）：{type(exc).__name__}: {exc}")
                self.close()
                time.sleep(3)
        raise RuntimeError(f"SSH 命令多次失败：{last}")

    def put(self, local: Path, remote: str, retries: int = 5) -> None:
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
                log(f"上传 {local.name} 失败（{attempt}/{retries}）：{type(exc).__name__}: {exc}")
                self.close()
                time.sleep(3)
        raise RuntimeError(f"上传 {local.name} 多次失败：{last}")

    def remote_size(self, remote: str) -> int:
        code, out, _ = self.run(f"stat -c %s {remote} 2>/dev/null || echo 0", timeout=20)
        text = out.strip()
        return int(text) if text.isdigit() else 0


def upload_resumable(ssh: SSH, local: Path, remote: str) -> None:
    """分块 + 续传上传大文件：避免单次 SFTP 长传输被 Wi-Fi 抖动打断。"""
    total = local.stat().st_size
    offset = ssh.remote_size(remote)
    if offset > total:
        log(f"远端 {remote} 比本地大（{offset} > {total}），删除重传")
        ssh.run(f"rm -f {remote}", timeout=20)
        offset = 0
    log(f"开始上传 {local.name}（{total} 字节，远端已有 {offset} 字节）")
    chunk_file = local.with_name(local.name + ".chunk")
    failures = 0
    with open(local, "rb") as fh:
        while offset < total:
            fh.seek(offset)
            data = fh.read(CHUNK_SIZE)
            chunk_file.write_bytes(data)
            try:
                ssh.put(chunk_file, "/tmp/upload.chunk", retries=3)
                code, out, err = ssh.run(
                    f"cat /tmp/upload.chunk >> {remote} && rm -f /tmp/upload.chunk && stat -c %s {remote}",
                    timeout=60,
                )
                new_size = int(out.strip()) if out.strip().isdigit() else -1
                if new_size != offset + len(data):
                    raise RuntimeError(f"追加后大小不符：{new_size} != {offset + len(data)}")
                offset += len(data)
                failures = 0
                log(f"上传 {local.name}：{offset}/{total}（{offset * 100.0 / total:.1f}%）")
            except Exception as exc:  # noqa: BLE001
                failures += 1
                if failures >= 8:
                    raise RuntimeError(f"分块上传连续失败 {failures} 次：{exc}") from exc
                log(f"分块上传失败（{failures}/8），重新读取远端进度后续传：{exc}")
                ssh.close()
                time.sleep(3)
                offset = ssh.remote_size(remote)
    try:
        chunk_file.unlink(missing_ok=True)
    except OSError:
        pass
    final = ssh.remote_size(remote)
    if final != total:
        raise RuntimeError(f"上传校验失败：远端 {final} 字节，应为 {total}")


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
    parser.add_argument("--key", default=str(Path.home() / ".ssh" / "id_ed25519_ievan"), help="SSH 私钥路径")
    args = parser.parse_args()

    LOG_FILE.write_text("", encoding="utf-8")
    key_path = Path(args.key).expanduser()
    log(f"部署开始：{args.user}@{args.host} source={args.source} key={'有' if key_path.is_file() else '无'}")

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

    ssh = SSH(args.host, args.port, args.user, key_filename=key_path)
    try:
        ssh.ensure()
        log("SSH 已连接（密钥认证）")
    except paramiko.AuthenticationException:
        ssh.password = os.environ.get("IEVAN_PASS") or getpass.getpass(f"{args.user}@{args.host} SSH 密码：")
        ssh.ensure()
        log("SSH 已连接（密码认证）")

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)

        # 2) rclone 升级
        try:
            code, out, _ = ssh.run(
                "(/opt/photoframe/bin/rclone version 2>/dev/null || /usr/local/bin/rclone version 2>/dev/null) | head -1",
                timeout=30,
            )
        except RuntimeError:
            code, out = 1, ""
        need_rclone = code != 0 or "DEV" in out or not out.strip()
        if need_rclone and not args.skip_rclone:
            zip_path = ensure_rclone_zip(Path(args.rclone_zip))
            upload_resumable(ssh, zip_path, "/tmp/rclone.zip")
            code, out, err = ssh.run(
                "python3 -c \"import zipfile; z=zipfile.ZipFile('/tmp/rclone.zip'); print(len(z.namelist()))\"",
                timeout=60,
            )
            log(f"压缩包校验：code={code} entries={out.strip()} {err.strip()[:120]}")
            if code != 0:
                log("压缩包校验失败，删除后需重跑本脚本（会重新上传）")
                ssh.run("rm -f /tmp/rclone.zip", timeout=20)
                return 1
            code, out, err = ssh.run(
                "rm -rf /tmp/rclone-x && mkdir -p /tmp/rclone-x && python3 -m zipfile -e /tmp/rclone.zip /tmp/rclone-x",
                timeout=120,
            )
            log(f"解压 rclone：code={code} {err.strip()[:160]}")
            # 装到 /opt/photoframe/bin（renge 可写），避免依赖 sudo
            code, out, err = ssh.run(
                "mkdir -p /opt/photoframe/bin && "
                "install -m 755 /tmp/rclone-x/rclone-*-linux-arm64/rclone /opt/photoframe/bin/rclone && "
                "/opt/photoframe/bin/rclone version | head -1",
                timeout=120,
            )
            log(f"安装 rclone：code={code} {out.strip()} {err.strip()[:160]}")
            if code != 0:
                return 1
        elif need_rclone:
            log("跳过 rclone 升级（--skip-rclone）")
        else:
            log(f"rclone 已是新版：{out.strip()}")

        # 3) 上传代码（/opt/photoframe 归 renge，无需 sudo）
        tarball = build_code_tarball(tmp / "photoframe.tar.gz")
        ssh.put(tarball, "/tmp/pf.tgz")
        log("代码包已上传")
        code, out, err = ssh.run(
            "tar -xzf /tmp/pf.tgz -C /opt/photoframe && "
            "chmod 755 /opt/photoframe/ievan-wifi 2>/dev/null || true; "
            "ls /opt/photoframe/photoframe/web.py /opt/photoframe/photoframe/system_info.py /opt/photoframe/ievan-wifi",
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
            f"'rclone_bin': '/opt/photoframe/bin/rclone', 'rclone_source': {args.source!r}, 'ina219_address': '0x43'"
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

        # 6) 重启 Web 服务（systemd 单元 Restart=always：结束进程即自动拉起，无需 sudo）
        ssh.run('pkill -f "venv/bin/photoframe web" || true', timeout=30)
        log("已结束旧 web 进程，等待 systemd 自动拉起…")

        def probe_web(path: str) -> str:
            try:
                req = urllib.request.Request(f"http://{args.host}:8080{path}")
                opener = urllib.request.build_opener(NoRedirect())
                try:
                    with opener.open(req, timeout=10) as resp:
                        return f"HTTP {resp.status}"
                except urllib.error.HTTPError as err_resp:
                    return f"HTTP {err_resp.code} -> {err_resp.headers.get('Location', '')}"
            except Exception as exc:  # noqa: BLE001
                return f"不可访问：{exc}"

        login_probe = ""
        for _ in range(12):
            time.sleep(2)
            login_probe = probe_web("/login")
            if login_probe.startswith("HTTP 200"):
                break
        log(f"Web /login：{login_probe}")
        log(f"Web /photos：{probe_web('/photos')}（新版本应为 302 跳转 /login）")

        # 7) 检查授权与目录
        code, out, err = ssh.run("/opt/photoframe/bin/rclone lsd 'onedrive:' 2>&1 | head -12", timeout=60)
        log(f"OneDrive 根目录：\n{out.strip()}{err.strip()[:200]}")

        # 8) 同步（后台执行 + 轮询；若被正在进行的定时刷新占用锁则稍后重试）
        if not args.skip_sync:
            for attempt in range(1, 11):
                log("开始在相框后台同步 OneDrive 照片…" if attempt == 1 else f"第 {attempt} 次重试同步…")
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
                            "pgrep -f '[p]hotoframe sync' >/dev/null && echo running || echo done", timeout=20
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
                sync_out = (out + err).strip()
                log(f"同步输出：\n{sync_out[:400]}")
                if "跳过: 正在刷新" in sync_out and attempt < 10:
                    log("刷新任务正在占用锁，30 秒后重试同步…")
                    time.sleep(30)
                    continue
                break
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


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:  # noqa: BLE001
        log("部署异常：\n" + traceback.format_exc())
        sys.exit(1)
