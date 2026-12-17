"""在本机生成 SSH 密钥并把公钥安装到相框（密码仅由本人在终端输入一次，不落盘、不经过 AI）。

用法：
    python deploy/setup_ssh_key.py                 # 生成密钥（如不存在）并提示输入一次 SSH 密码完成安装
    python deploy/setup_ssh_key.py --generate-only # 只生成密钥并打印公钥

完成后，`deploy/deploy_to_frame.py` 及本机 `ssh` 均可用密钥免密登录相框。
"""

from __future__ import annotations

import argparse
import getpass
import os
import socket
import sys
import time
from pathlib import Path

try:
    import paramiko
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
except ImportError:  # pragma: no cover
    print("缺少依赖：请先执行  python -m pip install paramiko cryptography")
    sys.exit(2)

DEFAULT_KEY = Path.home() / ".ssh" / "id_ed25519_ievan"


def ensure_key(key_path: Path) -> tuple[Path, str]:
    """生成 ed25519 密钥（不存在时），返回 (私钥路径, 公钥文本)。"""
    pub_path = key_path.with_name(key_path.name + ".pub")
    if key_path.is_file():
        if pub_path.is_file():
            pub = pub_path.read_text(encoding="utf-8").strip()
        else:
            key = paramiko.Ed25519Key.from_private_key_file(str(key_path))
            pub = f"{key.get_name()} {key.get_base64()} ievan@pc"
            pub_path.write_text(pub + "\n", encoding="utf-8")
        return key_path, pub
    key_path.parent.mkdir(parents=True, exist_ok=True)
    key = Ed25519PrivateKey.generate()
    private_bytes = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.OpenSSH,
        serialization.NoEncryption(),
    )
    public_bytes = key.public_key().public_bytes(
        serialization.Encoding.OpenSSH,
        serialization.PublicFormat.OpenSSH,
    )
    key_path.write_bytes(private_bytes)
    try:
        os.chmod(key_path, 0o600)
    except OSError:
        pass
    pub = f"{public_bytes.decode()} ievan@pc"
    pub_path.write_text(pub + "\n", encoding="utf-8")
    return key_path, pub


def try_key_login(host: str, port: int, user: str, key_path: Path) -> bool:
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        client.connect(
            host,
            port,
            username=user,
            key_filename=str(key_path),
            timeout=15,
            banner_timeout=30,
            auth_timeout=20,
            allow_agent=False,
            look_for_keys=False,
        )
        _, stdout, _ = client.exec_command("echo KEY_OK", timeout=15)
        return stdout.read().decode().strip() == "KEY_OK"
    except Exception:  # noqa: BLE001
        return False
    finally:
        try:
            client.close()
        except Exception:  # noqa: BLE001
            pass


def main() -> int:
    parser = argparse.ArgumentParser(description="生成 SSH 密钥并安装到相框")
    parser.add_argument("--host", default="192.168.3.6")
    parser.add_argument("--port", type=int, default=22)
    parser.add_argument("--user", default="renge")
    parser.add_argument("--key", default=str(DEFAULT_KEY))
    parser.add_argument("--generate-only", action="store_true")
    args = parser.parse_args()

    key_path, pub = ensure_key(Path(args.key))
    print(f"私钥：{key_path}")
    print(f"公钥：{pub}")

    if args.generate_only:
        return 0

    if try_key_login(args.host, args.port, args.user, key_path):
        print("相框已信任该密钥，无需再安装。")
        return 0

    password = os.environ.get("IEVAN_PASS") or getpass.getpass(f"{args.user}@{args.host} SSH 密码（仅用于本次安装公钥）：")
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    last: Exception | None = None
    for attempt in range(1, 4):
        try:
            client.connect(
                args.host,
                args.port,
                username=args.user,
                password=password,
                timeout=25,
                banner_timeout=45,
                auth_timeout=35,
                allow_agent=False,
                look_for_keys=False,
            )
            last = None
            break
        except Exception as exc:  # noqa: BLE001
            last = exc
            print(f"连接失败（{attempt}/3）：{type(exc).__name__}: {exc}")
            time.sleep(3)
    if last is not None:
        print("无法连接相框，请确认相框在线后重试。")
        return 2

    try:
        assert "'" not in pub
        cmd = (
            "mkdir -p ~/.ssh && chmod 700 ~/.ssh && touch ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys && "
            f"KEY='{pub}'; grep -qxF \"$KEY\" ~/.ssh/authorized_keys || echo \"$KEY\" >> ~/.ssh/authorized_keys; "
            "echo installed"
        )
        _, stdout, stderr = client.exec_command(cmd, timeout=20)
        out = stdout.read().decode("utf-8", "replace")
        err = stderr.read().decode("utf-8", "replace")
        print(f"安装公钥：{out.strip()} {err.strip()}".strip())
    finally:
        client.close()

    # 稍等片刻再验证密钥登录
    for attempt in range(1, 4):
        if try_key_login(args.host, args.port, args.user, key_path):
            print("完成：密钥登录验证通过，之后无需再输入密码。")
            return 0
        time.sleep(2)
    print("公钥已写入但密钥登录验证失败，请检查相框 sshd 配置（PubkeyAuthentication）。")
    return 1


if __name__ == "__main__":
    sys.exit(main())
