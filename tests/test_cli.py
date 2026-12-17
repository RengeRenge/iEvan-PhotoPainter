import contextlib
import io
import tempfile
import unittest
from pathlib import Path

from PIL import Image

from photoframe.cli import main
from photoframe.config import FRAME_HEIGHT, FRAME_WIDTH
from photoframe.render import validate_bmp


from photoframe.storage import Database
from photoframe.sync import default_rclone_config_path  # noqa: F401


def run_cli(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = main(argv)
    return code, out.getvalue(), err.getvalue()


class PipelineCliTest(unittest.TestCase):
    def test_refresh_force_creates_display_outputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            photos = root / "photos"
            photos.mkdir()
            Image.new("RGB", (300, 200), (30, 120, 200)).save(photos / "pic.png", format="PNG")
            code, out, _ = run_cli(
                [
                    "refresh",
                    "--root",
                    tmp,
                    "--force",
                    "--no-sync",
                    "--now",
                    "2026-12-17T08:00:00",
                ]
            )
            self.assertEqual(code, 0, out)
            self.assertIn("状态: ok", out)
            self.assertIn("模拟屏预览", out)
            latest = root / "data" / "display" / "latest.bmp"
            self.assertTrue(latest.is_file())
            validate_bmp(latest)
            self.assertTrue((root / "data" / "display" / "latest_preview.png").is_file())
            self.assertTrue((root / "data" / "photoframe.db").is_file())
            self.assertTrue((root / "logs" / "photoframe.log").is_file())
            self.assertTrue(any((root / "archive").rglob("*.png")))

    def test_refresh_quiet_hours_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, out, _ = run_cli(
                ["refresh", "--root", tmp, "--no-sync", "--now", "2026-12-17T00:30:00"]
            )
            self.assertEqual(code, 0)
            self.assertIn("状态: skipped", out)
            self.assertIn("静音时段", out)
            self.assertFalse((Path(tmp) / "data" / "display" / "latest.bmp").exists())

    def test_next_ignores_quiet_hours(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "photos").mkdir()
            Image.new("RGB", (200, 200), (200, 40, 40)).save(root / "photos" / "p.png", format="PNG")
            code, out, _ = run_cli(
                ["next", "--root", tmp, "--now", "2026-12-17T00:30:00"]
            )
            self.assertEqual(code, 0, out)
            self.assertIn("状态: ok", out)
            with Database(root / "data" / "photoframe.db") as db:
                history = db.list_history()
                self.assertEqual(history[0]["trigger"], "next")

    def test_convert_uses_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "photos").mkdir()
            Image.new("RGB", (320, 240), (20, 160, 80)).save(root / "photos" / "pic.png", format="PNG")
            code, out, err = run_cli(["convert", "--root", tmp, "pic.png"])
            # 尚未 sync 入库时提示先同步
            self.assertEqual(code, 1)
            self.assertIn("sync", err)

            run_cli(["refresh", "--root", tmp, "--force", "--no-sync"])
            code, out, err = run_cli(["convert", "--root", tmp, "pic.png"])
            self.assertEqual(code, 0, err)
            self.assertIn("缓存命中", out)
            self.assertIn("pic.png", out)

    def test_sync_requires_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, _, err = run_cli(["sync", "--root", tmp])
            self.assertEqual(code, 2)
            self.assertIn("rclone_source", err)

    def test_sync_missing_rclone_binary_records_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, out, err = run_cli(
                [
                    "sync",
                    "--root",
                    tmp,
                    "--rclone-source",
                    "onedrive:album",
                    "--rclone-bin",
                    "definitely_not_a_real_rclone_binary",
                ]
            )
            self.assertEqual(code, 1)
            self.assertIn("rclone", err)
            with Database(Path(tmp) / "data" / "photoframe.db") as db:
                self.assertEqual(db.get_state("last_sync_result"), "failed")
                self.assertEqual(db.get_state("last_sync_error_type"), "rclone_missing")
                self.assertEqual(db.get_state("sync_auth_failed"), 0)

    def test_auth_token_file_writes_config_and_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            config = tmp_path / "rclone.conf"
            config.write_text(
                '[onedrive]\ntype = onedrive\ntoken = {"refresh_token":"old-ref"}\ndrive_id = d1\n',
                encoding="utf-8",
            )
            token_file = tmp_path / "token.json"
            token_file.write_text(
                '{"access_token":"new-acc","refresh_token":"new-ref","expiry":"2026-12-17T12:00:00Z"}',
                encoding="utf-8",
            )
            code, out, err = run_cli(
                ["auth", "--token-file", str(token_file), "--rclone-config", str(config)]
            )
            self.assertEqual(code, 0, err)
            self.assertIn("授权已写入", out)
            self.assertNotIn("new-ref", out)
            self.assertNotIn("new-acc", out)
            self.assertIn("new-ref", config.read_text(encoding="utf-8"))
            self.assertIn("drive_id = d1", config.read_text(encoding="utf-8"))
            backup = tmp_path / "rclone.conf.bak"
            self.assertTrue(backup.is_file())
            self.assertIn("old-ref", backup.read_text(encoding="utf-8"))

    def test_auth_invalid_token_returns_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            config = tmp_path / "rclone.conf"
            config.write_text("[onedrive]\ntype = onedrive\ntoken = {}\n", encoding="utf-8")
            token_file = tmp_path / "bad.json"
            token_file.write_text("{not json", encoding="utf-8")
            code, _, err = run_cli(
                ["auth", "--token-file", str(token_file), "--rclone-config", str(config)]
            )
            self.assertEqual(code, 1)
            self.assertIn("JSON", err)
            self.assertEqual(config.read_text(encoding="utf-8"), "[onedrive]\ntype = onedrive\ntoken = {}\n")

    def test_passwd_sets_hashed_password(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, out, err = run_cli(["passwd", "--root", tmp, "--password", "secret123"])
            self.assertEqual(code, 0, err)
            self.assertIn("管理员密码已设置", out)
            with Database(Path(tmp) / "data" / "photoframe.db") as db:
                self.assertEqual(db.get_setting("admin_username"), "admin")
                stored = db.get_setting("admin_password_hash")
                self.assertNotIn("secret123", stored)
                from werkzeug.security import check_password_hash

                self.assertTrue(check_password_hash(stored, "secret123"))

    def test_passwd_rejects_short_password(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, _, err = run_cli(["passwd", "--root", tmp, "--password", "123"])
            self.assertEqual(code, 1)
            self.assertIn("6 位", err)


class SimulateCliTest(unittest.TestCase):
    def test_simulate_with_builtin_sample(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, out, _ = run_cli(["simulate", "--out", tmp, "--scale", "2"])
            self.assertEqual(code, 0)
            tmp = Path(tmp)
            bmp = tmp / "sample.bmp"
            self.assertTrue(bmp.is_file())
            self.assertTrue((tmp / "sample_preview.png").is_file())
            self.assertTrue((tmp / "sample_input.png").is_file())
            stats = validate_bmp(bmp)
            self.assertEqual(sum(stats.values()), FRAME_WIDTH * FRAME_HEIGHT)
            with Image.open(tmp / "sample_preview.png") as preview:
                self.assertEqual(preview.size, (FRAME_WIDTH * 2, FRAME_HEIGHT * 2))
            self.assertIn("校验通过", out)

    def test_simulate_with_photo_keeps_original_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            photo = tmp / "portrait.png"
            Image.new("RGB", (300, 600), (200, 60, 40)).save(photo)
            original_bytes = photo.read_bytes()
            out_dir = tmp / "out"
            code, _, _ = run_cli(
                [
                    "simulate",
                    "--photo",
                    str(photo),
                    "--out",
                    str(out_dir),
                    "--rotation",
                    "90",
                    "--zoom",
                    "1.2",
                    "--scale",
                    "1",
                ]
            )
            self.assertEqual(code, 0)
            self.assertTrue((out_dir / "portrait.bmp").is_file())
            self.assertTrue((out_dir / "portrait_preview.png").is_file())
            validate_bmp(out_dir / "portrait.bmp")
            self.assertEqual(photo.read_bytes(), original_bytes)

    def test_invalid_params_return_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, _, err = run_cli(["simulate", "--out", tmp, "--zoom", "9"])
            self.assertEqual(code, 1)
            self.assertIn("zoom", err)

    def test_missing_photo_returns_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, _, err = run_cli(["simulate", "--photo", str(Path(tmp) / "nope.jpg"), "--out", tmp])
            self.assertEqual(code, 1)
            self.assertIn("不存在", err)


if __name__ == "__main__":
    unittest.main()
