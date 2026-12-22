import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from photoframe.sync import (
    build_sync_command,
    classify_rclone_error,
    delete_photo_from_onedrive,
    install_rclone_config,
    merge_device_auth_into_config,
    merge_token_into_config,
    redact,
    remote_file_exists,
    remote_file_path,
    summarize_error,
    sync_onedrive,
    update_device_auth,
    update_rclone_token,
    upload_photo_to_onedrive,
    validate_rclone_config_text,
    validate_token_json,
)

TOKEN = {
    "access_token": "acc-new",
    "token_type": "Bearer",
    "refresh_token": "ref-new",
    "expiry": "2026-12-17T12:00:00Z",
}

SAMPLE_CONFIG = """[onedrive]
type = onedrive
client_id = cid-123
client_secret = csec-456
token = {"access_token":"acc-old","refresh_token":"ref-old","expiry":"2020-01-01T00:00:00Z"}
drive_id = drive-789
drive_type = personal

[other]
type = local
"""


def make_runner(returncode=0, stdout="", stderr=""):
    calls = []

    def runner(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)

    return runner, calls


class TokenValidationTest(unittest.TestCase):
    def test_valid_token_json(self):
        data = validate_token_json(json.dumps(TOKEN))
        self.assertEqual(data["refresh_token"], "ref-new")

    def test_invalid_token_json(self):
        for bad in ("", "not json", "[]", json.dumps({"access_token": "a"})):
            with self.assertRaises(ValueError):
                validate_token_json(bad)

    def test_redact_hides_secrets(self):
        text = 'failed token="super-secret" Authorization: Bearer abc.def-123'
        cleaned = redact(text)
        self.assertNotIn("super-secret", cleaned)
        self.assertNotIn("abc.def-123", cleaned)
        self.assertIn("***", cleaned)

    def test_summarize_error_uses_tail(self):
        message = summarize_error("line1\nline2\nlast line")
        self.assertIn("last line", message)
        self.assertNotIn("line1\n", message)


class SyncCommandTest(unittest.TestCase):
    def test_build_sync_command_contains_excludes_and_config(self):
        cmd = build_sync_command(
            "onedrive:Photos/相册", Path("/tmp/photos"), rclone_bin="rclone", config_path=Path("/etc/rclone.conf")
        )
        self.assertEqual(cmd[0], "rclone")
        self.assertEqual(cmd[1:4], ["sync", "onedrive:Photos/相册", str(Path("/tmp/photos"))])
        self.assertIn("--config", cmd)
        self.assertIn(str(Path("/etc/rclone.conf")), cmd)
        includes = [cmd[i + 1] for i, part in enumerate(cmd) if part == "--include"]
        self.assertIn("*.jpg", includes)
        self.assertIn("*.heic", includes)
        self.assertIn("*.HEIF", includes)
        excludes = [cmd[i + 1] for i, part in enumerate(cmd) if part == "--exclude"]
        self.assertEqual(excludes, ["*", ".*", "._*", "*.tmp", "*.part"])
        # include 规则必须先于 --exclude "*" 出现，否则所有文件都会被排除
        self.assertLess(cmd.index("--include"), cmd.index("--exclude"))
        self.assertEqual(cmd[cmd.index("--max-size") + 1], "50M")

    def test_classify_errors(self):
        self.assertEqual(classify_rclone_error('ERROR : token expired: oauth2: "invalid_grant"'), "auth")
        self.assertEqual(classify_rclone_error("ERROR : 401 Unauthorized"), "auth")
        self.assertEqual(classify_rclone_error("context deadline exceeded"), "timeout")
        self.assertEqual(classify_rclone_error("directory not found"), "other")

    def test_sync_success(self):
        runner, calls = make_runner(0, stdout="transferred: 1", stderr="")
        with tempfile.TemporaryDirectory() as tmp:
            result = sync_onedrive("onedrive:album", tmp, config_path="/x/rclone.conf", timeout=12, runner=runner)
            self.assertTrue(result.ok)
            self.assertEqual(result.returncode, 0)
            self.assertIsNone(result.error_type)
            self.assertGreaterEqual(result.duration, 0)
            self.assertTrue(Path(tmp).is_dir())
            cmd, kwargs = calls[0]
            self.assertEqual(kwargs["timeout"], 12)
            self.assertIn("--config", cmd)

    def test_sync_auth_failure_redacts_token(self):
        stderr = 'ERROR : failed to refresh token: oauth2: "invalid_grant" token="secret-refresh-123"'
        runner, _ = make_runner(1, stderr=stderr)
        with tempfile.TemporaryDirectory() as tmp:
            result = sync_onedrive("onedrive:album", tmp, runner=runner)
        self.assertFalse(result.ok)
        self.assertEqual(result.error_type, "auth")
        self.assertIn("invalid_grant", result.message)
        self.assertNotIn("secret-refresh-123", result.message)

    def test_sync_timeout(self):
        def runner(cmd, **kwargs):
            raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout", 1))

        with tempfile.TemporaryDirectory() as tmp:
            result = sync_onedrive("onedrive:album", tmp, timeout=1, runner=runner)
        self.assertFalse(result.ok)
        self.assertEqual(result.error_type, "timeout")

    def test_sync_missing_binary(self):
        def runner(cmd, **kwargs):
            raise FileNotFoundError("rclone")

        with tempfile.TemporaryDirectory() as tmp:
            result = sync_onedrive("onedrive:album", tmp, runner=runner)
        self.assertFalse(result.ok)
        self.assertEqual(result.error_type, "rclone_missing")
        self.assertIn("rclone", result.message)


class PhotoWriteOpsTest(unittest.TestCase):
    def test_remote_file_path_join_and_validate(self):
        self.assertEqual(remote_file_path("onedrive:album", "a.jpg"), "onedrive:album/a.jpg")
        self.assertEqual(remote_file_path("onedrive:album/", "sub/a.jpg"), "onedrive:album/sub/a.jpg")
        self.assertEqual(remote_file_path("onedrive:", "a.jpg"), "onedrive:a.jpg")
        for bad in ("../a.jpg", "/a.jpg", "a/../b.jpg", ""):
            with self.assertRaises(ValueError):
                remote_file_path("onedrive:album", bad)

    def test_remote_file_exists_statuses(self):
        runner, calls = make_runner(returncode=0, stdout="{}")
        self.assertEqual(remote_file_exists("onedrive:album", "a.jpg", runner=runner), (True, None))
        self.assertIn("lsjson", calls[0][0])
        self.assertIn("--stat", calls[0][0])
        runner, _ = make_runner(returncode=3, stderr="object not found")
        self.assertEqual(remote_file_exists("onedrive:album", "a.jpg", runner=runner), (False, None))
        runner, _ = make_runner(returncode=1, stderr="network down")
        exists, error = remote_file_exists("onedrive:album", "a.jpg", runner=runner)
        self.assertIsNone(exists)
        self.assertIn("network down", error or "")

    def test_upload_rejects_existing_remote_without_copyto(self):
        calls = []

        def runner(cmd, **kwargs):
            calls.append(cmd)
            if "lsjson" in cmd:
                return SimpleNamespace(returncode=0, stdout="{}", stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        ok, message = upload_photo_to_onedrive(
            Path("local.jpg"), "onedrive:album", "a.jpg", config_path=Path("rclone.conf"), runner=runner
        )
        self.assertFalse(ok)
        self.assertIn("已存在同名文件", message)
        self.assertFalse(any("copyto" in cmd for cmd in calls))

    def test_upload_copies_when_remote_absent(self):
        calls = []

        def runner(cmd, **kwargs):
            calls.append(cmd)
            if "lsjson" in cmd:
                return SimpleNamespace(returncode=3, stdout="", stderr="object not found")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        ok, message = upload_photo_to_onedrive(
            Path("local.jpg"), "onedrive:album", "sub/a.jpg", config_path=Path("rclone.conf"), runner=runner
        )
        self.assertTrue(ok, message)
        copy_cmds = [cmd for cmd in calls if "copyto" in cmd]
        self.assertEqual(len(copy_cmds), 1)
        cmd = copy_cmds[0]
        self.assertEqual(cmd[0:5], ["rclone", "copyto", "local.jpg", "onedrive:album/sub/a.jpg", "--config"])
        self.assertEqual(cmd[5], "rclone.conf")

    def test_upload_failure_and_missing_binary(self):
        def fail_runner(cmd, **kwargs):
            if "lsjson" in cmd:
                return SimpleNamespace(returncode=4, stdout="", stderr="not found")
            return SimpleNamespace(returncode=1, stdout="", stderr="quota exceeded")

        ok, message = upload_photo_to_onedrive(
            Path("local.jpg"), "onedrive:album", "a.jpg", runner=fail_runner
        )
        self.assertFalse(ok)
        self.assertIn("quota exceeded", message)

        def missing_runner(cmd, **kwargs):
            raise FileNotFoundError("rclone")

        ok, message = upload_photo_to_onedrive(
            Path("local.jpg"), "onedrive:album", "a.jpg", runner=missing_runner
        )
        self.assertFalse(ok)
        self.assertIn("找不到 rclone", message)

    def test_delete_treats_not_found_as_success_and_reports_errors(self):
        runner, calls = make_runner(returncode=0)
        ok, message = delete_photo_from_onedrive("onedrive:album", "a.jpg", runner=runner)
        self.assertTrue(ok, message)
        self.assertEqual(calls[0][0][1], "deletefile")
        self.assertEqual(calls[0][0][2], "onedrive:album/a.jpg")

        runner, _ = make_runner(returncode=4, stderr="file not found")
        self.assertEqual(delete_photo_from_onedrive("onedrive:album", "a.jpg", runner=runner), (True, ""))

        runner, _ = make_runner(returncode=1, stderr="permission denied")
        ok, message = delete_photo_from_onedrive("onedrive:album", "a.jpg", runner=runner)
        self.assertFalse(ok)
        self.assertIn("permission denied", message)


class AuthConfigTest(unittest.TestCase):
    def test_merge_token_preserves_other_fields(self):
        merged = merge_token_into_config(SAMPLE_CONFIG, "onedrive", TOKEN)
        self.assertIn("client_id = cid-123", merged)
        self.assertIn("drive_id = drive-789", merged)
        self.assertIn("[other]", merged)
        self.assertIn("type = local", merged)
        self.assertNotIn("ref-old", merged)
        self.assertIn("ref-new", merged)
        # 解析后的 token 与传入一致
        parsed = validate_rclone_config_text(merged, remote="onedrive")
        self.assertEqual(parsed["refresh_token"], "ref-new")

    def test_merge_missing_remote_raises(self):
        with self.assertRaises(ValueError):
            merge_token_into_config(SAMPLE_CONFIG, "nope", TOKEN)

    def test_update_token_backs_up_old_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "rclone.conf"
            config.write_text(SAMPLE_CONFIG, encoding="utf-8")
            backup = update_rclone_token(config, json.dumps(TOKEN), remote="onedrive")
            self.assertEqual(backup, Path(tmp) / "rclone.conf.bak")
            self.assertIn("ref-old", backup.read_text(encoding="utf-8"))
            updated = config.read_text(encoding="utf-8")
            self.assertIn("ref-new", updated)
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(config.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)

    def test_update_token_missing_config_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                update_rclone_token(Path(tmp) / "missing.conf", json.dumps(TOKEN))

    def test_device_auth_merge_updates_existing_section(self):
        merged = merge_device_auth_into_config(
            SAMPLE_CONFIG,
            "onedrive",
            TOKEN,
            "my-client-id",
            "my-client-secret",
            drive_id="drive-new",
            drive_type="personal",
        )
        self.assertIn("client_id = my-client-id", merged)
        self.assertIn("client_secret = my-client-secret", merged)
        self.assertIn("drive_id = drive-new", merged)
        self.assertIn("drive_type = personal", merged)
        self.assertIn("ref-new", merged)
        self.assertNotIn("ref-old", merged)
        self.assertNotIn("cid-123", merged)
        self.assertIn("[other]", merged)
        self.assertIn("type = local", merged)

    def test_device_auth_merge_creates_missing_section(self):
        merged = merge_device_auth_into_config(
            "", "onedrive", TOKEN, "my-client-id", "my-client-secret", drive_id="d1", drive_type="personal"
        )
        self.assertIn("[onedrive]", merged)
        self.assertIn("type = onedrive", merged)
        self.assertIn("client_id = my-client-id", merged)
        self.assertIn("client_secret = my-client-secret", merged)
        self.assertIn("drive_id = d1", merged)
        self.assertIn("drive_type = personal", merged)
        parsed = validate_rclone_config_text(merged, remote="onedrive")
        self.assertEqual(parsed["refresh_token"], "ref-new")

    def test_device_auth_merge_without_secret_removes_client_secret(self):
        with_secret = SAMPLE_CONFIG.replace(
            "client_id = cid-123", "client_id = cid-123\nclient_secret = old-secret"
        )
        merged = merge_device_auth_into_config(with_secret, "onedrive", TOKEN, "my-client-id", "")
        self.assertIn("client_id = my-client-id", merged)
        self.assertNotIn("client_secret", merged)
        self.assertNotIn("old-secret", merged)
        self.assertIn("ref-new", merged)

    def test_device_auth_rejects_non_onedrive_section(self):
        text = "[onedrive]\ntype = local\ntoken = {}\n"
        with self.assertRaises(ValueError):
            merge_device_auth_into_config(text, "onedrive", TOKEN, "cid", "csec")

    def test_update_device_auth_backs_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "rclone.conf"
            config.write_text(SAMPLE_CONFIG, encoding="utf-8")
            backup = update_device_auth(
                config, TOKEN, "my-client-id", "my-client-secret", remote="onedrive", drive_id="d1", drive_type="personal"
            )
            self.assertEqual(backup, Path(tmp) / "rclone.conf.bak")
            self.assertIn("ref-old", backup.read_text(encoding="utf-8"))
            updated = config.read_text(encoding="utf-8")
            self.assertIn("ref-new", updated)
            self.assertIn("client_id = my-client-id", updated)
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(config.stat().st_mode), 0o600)

    def test_install_full_config_validates(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "rclone.conf"
            config.write_text(SAMPLE_CONFIG, encoding="utf-8")
            good = SAMPLE_CONFIG.replace("ref-old", "ref-full-new")
            backup = install_rclone_config(config, good, remote="onedrive")
            self.assertEqual(backup, Path(tmp) / "rclone.conf.bak")
            self.assertIn("ref-full-new", config.read_text(encoding="utf-8"))
            self.assertIn("ref-old", backup.read_text(encoding="utf-8"))

            with self.assertRaises(ValueError):
                install_rclone_config(config, "[onedrive]\ntype = local\ntoken = {}\n")
            with self.assertRaises(ValueError):
                install_rclone_config(config, "garbage")


if __name__ == "__main__":
    unittest.main()
