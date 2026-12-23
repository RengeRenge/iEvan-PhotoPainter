"""Web 后台完整功能测试：概览、照片库、单张调整、操作、日志、设置、目录选择。"""

import io
import json
import re
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from PIL import Image
from werkzeug.security import check_password_hash, generate_password_hash

from photoframe.config import Paths, load_app_config, update_app_config
from photoframe.library import scan_library
from photoframe.lock import FileLock
from photoframe.log import close_logging, setup_logging
from photoframe.storage import Database
from photoframe.web import (
    create_app,
    list_remote_folders,
    parse_rclone_source,
    read_log_lines,
    sanitize_folder_path,
)


def extract_csrf(response) -> str:
    text = response.get_data(as_text=True)
    match = re.search(r'name="csrf_token" value="([^"]+)"', text)
    if not match:
        raise AssertionError("页面中未找到 csrf_token")
    return match.group(1)


def make_image(path: Path, color=(30, 120, 200), size=(400, 300)):
    Image.new("RGB", size, color).save(path, format="PNG")


def make_write_runner(*, remote_existing=(), upload_error=None, delete_error=None):
    """模拟 rclone 写操作：lsjson/copyto/deletefile；返回 (runner, 调用记录)。"""
    calls = []

    def runner(cmd, **kwargs):
        calls.append(list(cmd))
        op = cmd[1] if len(cmd) > 1 else ""
        if op == "lsjson":
            target = cmd[3] if len(cmd) > 3 else ""
            if target in remote_existing:
                return SimpleNamespace(returncode=0, stdout="{}", stderr="")
            return SimpleNamespace(returncode=3, stdout="", stderr="object not found")
        if op == "copyto" and upload_error:
            return SimpleNamespace(returncode=1, stdout="", stderr=upload_error)
        if op == "deletefile" and delete_error:
            return SimpleNamespace(returncode=1, stdout="", stderr=delete_error)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    return runner, calls


def wait_delete_job(client, job_id, timeout=5.0):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        resp = client.get(f"/photos/delete-jobs/{job_id}")
        data = resp.get_json()
        last = data
        if data and data.get("status") in ("done", "failed"):
            return data
        time.sleep(0.05)
    raise AssertionError(f"删除任务未在 {timeout}s 内完成: {job_id}, last={last}")


class AdminBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.paths = Paths.from_root(self.tmp)
        self.paths.ensure_dirs()
        self.rclone_conf = self.tmp / "rclone.conf"
        self.rclone_conf.write_text("[onedrive]\ntype = onedrive\n", encoding="utf-8")
        self.paths.app_config_file.write_text(
            "rclone_bin: rclone\n"
            "sync_timeout: 30\n"
            "display_mode: sim\n"
            f"rclone_config: {self.rclone_conf.as_posix()}\n"
            'rclone_source: "onedrive:album"\n',
            encoding="utf-8",
        )
        with Database(self.paths.db_path) as db:
            db.set_setting("admin_username", "admin")
            db.set_setting("admin_password_hash", generate_password_hash("secret123"))
        setup_logging(self.paths.log_file)
        self.app = None

    def tearDown(self):
        close_logging()
        self._tmp.cleanup()

    def add_photos(self, count=2):
        for i in range(count):
            make_image(self.paths.photos_dir / f"p{i}.png", color=(30 * (i + 1), 120, 200))
        with Database(self.paths.db_path) as db:
            return scan_library(db, self.paths.photos_dir, self.paths.archive_dir, self.paths.cache_dir)

    def make_client(self, runner=None, executor=None):
        self.app = create_app(
            self.paths,
            sync_runner=runner,
            task_executor=executor or (lambda fn: fn()),  # 默认同步执行后台操作，便于断言
        )
        self.app.config.update(TESTING=True)
        client = self.app.test_client()
        page = client.get("/login")
        token = extract_csrf(page)
        resp = client.post(
            "/login",
            data={"username": "admin", "password": "secret123", "csrf_token": token},
        )
        self.assertEqual(resp.status_code, 302)
        return client


class OverviewTest(AdminBase):
    def test_overview_shows_device_status_and_actions(self):
        self.add_photos(1)
        with Database(self.paths.db_path) as db:
            db.set_state("current_photo_id", db.all_photos()[0]["id"])
        client = self.make_client()
        with mock.patch("photoframe.system_info.read_battery") as rb, mock.patch(
            "photoframe.system_info.uptime_seconds", return_value=90061
        ), mock.patch(
            "photoframe.system_info.disk_status",
            return_value={"total_gb": 59.0, "used_gb": 5.0, "free_gb": 54.0, "percent": 8.5},
        ):
            rb.return_value = SimpleNamespace(voltage=4.11, current_ma=120.0, charging=True, address=0x43)
            resp = client.get("/")
        text = resp.get_data(as_text=True)
        self.assertEqual(resp.status_code, 200)
        for expected in (
            "换一张",
            "同步 OneDrive",
            "暂停轮播",
            "frame-slide-viewport",
            "4.11 V",
            "充电中",
            "1 天 1 小时 1 分",
            "54.0 GB",
        ):
            self.assertIn(expected, text)
        # 页面左上角不再显示「概览」标题
        self.assertNotIn("<h1>概览</h1>", text)
        # 多余的手动重刷按钮已移除
        self.assertNotIn("重新转码", text)

    def test_overview_current_photo_frame_and_placement_select(self):
        self.add_photos(2)
        with Database(self.paths.db_path) as db:
            p0 = db.all_photos()[0]["id"]
            db.set_state("current_photo_id", p0)
            db.set_setting("placement_mode", "horizontal")
        client = self.make_client()
        text = client.get("/").get_data(as_text=True)
        self.assertIn('class="frame-shell"', text)
        self.assertIn('class="frame-stage overview-frame"', text)
        self.assertIn('id="overview-display"', text)
        self.assertIn('id="mode-switch"', text)
        self.assertIn('data-mode="horizontal"', text)
        self.assertNotIn('placement-mode-select', text)
        self.assertIn(f'src="/photos/{p0}/display-preview?v=', text)
        self.assertIn('class="frame-wrap" id="overview-frame-wrap"', text)
        src_h = re.search(rf'src="(/photos/{p0}/display-preview\?v=[0-9a-f]+)"', text)
        self.assertIsNotNone(src_h)
        # 竖放模式下相框初始即为竖直（旋转 90°），且预览 URL 版本号变化避免浏览器复用旧缓存
        with Database(self.paths.db_path) as db:
            db.set_photo_config(p0, "vertical", rotation=270)
            db.set_setting("placement_mode", "vertical")
        text_v = client.get("/").get_data(as_text=True)
        self.assertIn('class="frame-wrap vertical" id="overview-frame-wrap"', text_v)
        src_v = re.search(rf'src="(/photos/{p0}/display-preview\?v=[0-9a-f]+)"', text_v)
        self.assertIsNotNone(src_v)
        self.assertNotEqual(src_h.group(1), src_v.group(1))

    def test_overview_display_preview_applies_placement_config(self):
        img = Image.new("RGB", (400, 300), (220, 40, 40))
        img.paste((40, 80, 220), (0, 0, 200, 300))
        img.save(self.paths.photos_dir / "p0.png", format="PNG")
        with Database(self.paths.db_path) as db:
            report = scan_library(db, self.paths.photos_dir, self.paths.archive_dir, self.paths.cache_dir)
            p0 = report.added_ids[0]
            db.set_state("current_photo_id", p0)
            db.set_setting("placement_mode", "horizontal")
        client = self.make_client()
        resp_h = client.get(f"/photos/{p0}/display-preview")
        self.assertEqual(resp_h.status_code, 200)
        self.assertEqual(resp_h.mimetype, "image/jpeg")
        h_data = resp_h.get_data()
        resp_h.close()
        with Image.open(io.BytesIO(h_data)) as img_h:
            self.assertEqual(img_h.size, (800, 480))
        # 竖放配置不同参数时，概览当前显示预览应随之重新渲染
        with Database(self.paths.db_path) as db:
            db.set_photo_config(p0, "vertical", rotation=90, zoom=1.5)
            db.set_setting("placement_mode", "vertical")
        resp_v = client.get(f"/photos/{p0}/display-preview")
        self.assertEqual(resp_v.status_code, 200)
        v_data = resp_v.get_data()
        resp_v.close()
        with Image.open(io.BytesIO(v_data)) as img_v:
            self.assertEqual(img_v.size, (800, 480))
        self.assertNotEqual(h_data, v_data)

    def test_overview_handles_missing_battery(self):
        client = self.make_client()
        with mock.patch("photoframe.system_info.read_battery", return_value=None):
            resp = client.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("N/A", resp.get_data(as_text=True))

    def test_new_pages_require_login(self):
        client = create_app(self.paths).test_client()
        for path in ("/photos", "/logs", "/settings", "/settings/folders", "/photos/1", "/photos/1/preview", "/photos/1/normal"):
            resp = client.get(path)
            self.assertEqual(resp.status_code, 302, path)
            self.assertIn("/login", resp.headers["Location"])
        resp = client.post("/actions/refresh")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login", resp.headers["Location"])
        for path in ("/photos/upload", "/photos/1/delete"):
            resp = client.post(path)
            self.assertEqual(resp.status_code, 302, path)
            self.assertIn("/login", resp.headers["Location"])


class PhotosTest(AdminBase):
    def test_photos_page_filter_toggle_and_thumb(self):
        self.add_photos(2)
        client = self.make_client()
        resp = client.get("/photos")
        text = resp.get_data(as_text=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("p0.png", text)
        self.assertIn("p1.png", text)
        self.assertIn("全部（2）", text)
        self.assertIn(">切换</button>", text)
        self.assertNotIn("切换展示", text)
        self.assertIn("/show", text)
        with Database(self.paths.db_path) as db:
            photo_id = db.all_photos()[0]["id"]
        # 卡片不显示展示次数与上次时间；点击缩略图进入调整页，不再有独立的“调整”按钮
        self.assertNotIn("上次", text)
        self.assertNotIn(" 次", text)
        self.assertNotIn(">调整</a>", text)
        self.assertIn(f'href="/photos/{photo_id}"', text)
        self.assertIn(f"/photos/{photo_id}/thumb?v=", text)
        self.assertLess(text.index(">切换</button>"), text.index(">停用</button>"))
        self.assertIn(">上传照片</button>", text)
        self.assertIn(">同步 OneDrive</button>", text)
        self.assertIn('action="/actions/sync"', text)
        self.assertNotIn("上传到 OneDrive", text)
        self.assertIn(
            'id="photo-upload-input" name="photo" accept=".jpg,.jpeg,.png,.heic,.heif" hidden', text
        )
        self.assertIn('.upload-bar input[type="file"] { display: none; }', text)
        self.assertNotIn('accept=".jpg,.jpeg,.png,.heic,.heif" required', text)
        self.assertIn(">删除</button>", text)
        self.assertIn("data-delete-form", text)
        self.assertIn('data-filter="all"', text)
        self.assertIn('id="photo-list-summary"', text)
        self.assertIn("updatePhotoCounts", text)
        self.assertIn("resetDeleteState", text)
        self.assertIn("pollDeleteJob", text)
        self.assertIn("delete-overlay-text", text)
        self.assertIn("/photos/delete-jobs/", text)
        self.assertIn("X-Requested-With", text)
        self.assertIn("btn-spinner", text)
        self.assertIn("photo-card-overlay", text)
        self.assertIn("photo-card-overlay[hidden] { display: none !important; }", text)
        self.assertIn("删除中…", text)
        self.assertIn("上传中…", text)
        self.assertIn('enctype="multipart/form-data"', text)

        # 缩略图
        thumb = client.get(f"/photos/{photo_id}/thumb")
        self.assertEqual(thumb.status_code, 200)
        self.assertEqual(thumb.mimetype, "image/jpeg")
        self.assertGreater(len(thumb.get_data()), 100)

        # 停用
        csrf = extract_csrf(client.get("/photos"))
        resp = client.post(f"/photos/{photo_id}/toggle", data={"csrf_token": csrf})
        self.assertEqual(resp.status_code, 302)
        with Database(self.paths.db_path) as db:
            self.assertEqual(db.get_photo(photo_id)["enabled"], 0)
            audits = [a["action"] for a in db.list_audit(10)]
        self.assertIn("photo_toggle", audits)
        disabled_page = client.get("/photos?filter=disabled").get_data(as_text=True)
        self.assertIn("p0.png", disabled_page)
        self.assertNotIn("p1.png", disabled_page)

    def test_disabling_current_photo_switches_to_another(self):
        self.add_photos(3)
        pending = []
        client = self.make_client(executor=lambda fn: pending.append(fn))
        with Database(self.paths.db_path) as db:
            p0, p1, p2 = [p["id"] for p in db.all_photos()]
            db.set_state("current_photo_id", p0)
            db.set_state("last_shown_photo_id", p0)
        def switch_workers():
            return [fn for fn in pending if "_run_worker" in getattr(fn, "__qualname__", "")]

        csrf = extract_csrf(client.get("/photos"))
        # 停用非当前照片不触发切换
        resp = client.post(f"/photos/{p1}/toggle", data={"csrf_token": csrf})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(switch_workers(), [])
        with Database(self.paths.db_path) as db:
            self.assertEqual(int(db.get_state("current_photo_id")), p0)
        # 停用当前显示照片：立即预选并切换到其他启用照片
        resp = client.post(
            f"/photos/{p0}/toggle",
            data={"csrf_token": csrf, "filter": "all", "page": "1"},
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("正在切换到其他照片", resp.get_data(as_text=True))
        with Database(self.paths.db_path) as db:
            self.assertEqual(db.get_photo(p0)["enabled"], 0)
            self.assertEqual(int(db.get_state("current_photo_id")), p2)
        workers = switch_workers()
        self.assertEqual(len(workers), 1)
        workers[0]()
        with Database(self.paths.db_path) as db:
            next_history = [h for h in db.list_history(20) if h["trigger"] == "next"]
            self.assertEqual(int(db.get_state("current_photo_id")), p2)
        self.assertEqual(len(next_history), 1)
        self.assertEqual(next_history[0]["result"], "ok")
        self.assertEqual(int(next_history[0]["photo_id"]), p2)

    def test_photo_upload_syncs_to_onedrive_and_adds_photo(self):
        self.add_photos(1)
        runner, calls = make_write_runner()
        client = self.make_client(runner=runner)
        csrf = extract_csrf(client.get("/photos"))
        buffer = io.BytesIO()
        Image.new("RGB", (320, 240), (90, 160, 220)).save(buffer, format="PNG")
        buffer.seek(0)
        resp = client.post(
            "/photos/upload",
            data={
                "csrf_token": csrf,
                "filter": "all",
                "page": "1",
                "photo": (buffer, "new.png"),
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(resp.status_code, 302)
        with Database(self.paths.db_path) as db:
            photo = db.get_photo_by_rel_path("new.png")
            self.assertIsNotNone(photo)
            self.assertTrue((self.paths.archive_dir / photo["archive_path"]).is_file())
            self.assertIn("photo_upload", [a["action"] for a in db.list_audit(20)])
        self.assertTrue((self.paths.photos_dir / "new.png").is_file())
        self.assertEqual(list(self.paths.data_dir.glob(".upload-*.tmp")), [])
        copy_cmds = [c for c in calls if len(c) > 3 and c[1] == "copyto"]
        self.assertTrue(any(c[3] == "onedrive:album/new.png" for c in copy_cmds), calls)

    def test_photo_upload_rejects_conflicts_and_invalid_file(self):
        self.add_photos(1)
        runner, calls = make_write_runner(remote_existing={"onedrive:album/remote.png"})
        client = self.make_client(runner=runner)
        csrf = extract_csrf(client.get("/photos"))

        def upload(name, content=b"", typ="image/png"):
            buffer = io.BytesIO(content)
            return client.post(
                "/photos/upload",
                data={
                    "csrf_token": csrf,
                    "filter": "all",
                    "page": "1",
                    "photo": (buffer, name),
                },
                content_type="multipart/form-data",
                follow_redirects=True,
            )

        # 本地同名不覆盖，且不调用 rclone
        resp = upload("p0.png", (self.paths.photos_dir / "p0.png").read_bytes())
        self.assertIn("照片库中已存在同名文件", resp.get_data(as_text=True))
        self.assertEqual(calls, [])

        # 远端同名拒绝，不落本地
        img = io.BytesIO()
        Image.new("RGB", (64, 48), (1, 2, 3)).save(img, format="PNG")
        resp = upload("remote.png", img.getvalue())
        self.assertIn("OneDrive 相册中已存在同名文件", resp.get_data(as_text=True))
        self.assertFalse((self.paths.photos_dir / "remote.png").exists())
        with Database(self.paths.db_path) as db:
            self.assertIsNone(db.get_photo_by_rel_path("remote.png"))
        self.assertFalse(any(len(c) > 1 and c[1] == "copyto" for c in calls))

        # 非图片扩展名/伪造内容拒绝
        resp = upload("bad.txt", b"hello")
        self.assertIn("文件名或格式不支持", resp.get_data(as_text=True))
        resp = upload("fake.png", b"not an image")
        self.assertIn("无法识别为有效图片", resp.get_data(as_text=True))

    def test_photo_upload_remote_failure_leaves_local_untouched(self):
        runner, calls = make_write_runner(upload_error="quota exceeded")
        client = self.make_client(runner=runner)
        csrf = extract_csrf(client.get("/photos"))
        img = io.BytesIO()
        Image.new("RGB", (64, 48), (1, 2, 3)).save(img, format="PNG")
        img.seek(0)
        resp = client.post(
            "/photos/upload",
            data={"csrf_token": csrf, "filter": "all", "page": "1", "photo": (img, "fail.png")},
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        self.assertIn("上传 OneDrive 失败", resp.get_data(as_text=True))
        self.assertFalse((self.paths.photos_dir / "fail.png").exists())
        with Database(self.paths.db_path) as db:
            self.assertIsNone(db.get_photo_by_rel_path("fail.png"))
        self.assertEqual(list(self.paths.data_dir.glob(".upload-*.tmp")), [])

    def test_photo_delete_syncs_to_onedrive_and_removes_local(self):
        self.add_photos(2)
        with Database(self.paths.db_path) as db:
            photos = db.all_photos()
            p0, p1 = photos[0], photos[1]
            db.set_state("current_photo_id", p0["id"])
            db.set_photo_config(p0["id"], "horizontal", rotation=45)
        runner, calls = make_write_runner()
        client = self.make_client(runner=runner)
        csrf = extract_csrf(client.get("/photos"))
        resp = client.post(
            f"/photos/{p0['id']}/delete",
            data={"csrf_token": csrf, "filter": "all", "page": "1"},
        )
        self.assertEqual(resp.status_code, 302)
        with Database(self.paths.db_path) as db:
            self.assertIsNone(db.get_photo(p0["id"]))
            self.assertIsNotNone(db.get_photo(p1["id"]))
            self.assertEqual(db.get_photo_configs(p0["id"]), {})
            self.assertEqual(int(db.get_state("current_photo_id")), p1["id"])
            self.assertIn("photo_delete", [a["action"] for a in db.list_audit(20)])
        self.assertFalse((self.paths.photos_dir / "p0.png").exists())
        self.assertTrue((self.paths.photos_dir / "p1.png").exists())
        self.assertFalse((self.paths.archive_dir / p0["archive_path"]).exists())
        self.assertTrue((self.paths.archive_dir / p1["archive_path"]).exists())
        delete_cmds = [c for c in calls if len(c) > 3 and c[1] == "deletefile"]
        self.assertTrue(any(c[2] == "onedrive:album/p0.png" for c in delete_cmds), calls)

    def test_photo_delete_remote_failure_keeps_local_photo(self):
        self.add_photos(1)
        with Database(self.paths.db_path) as db:
            photo = db.all_photos()[0]
            db.set_state("current_photo_id", photo["id"])
        runner, calls = make_write_runner(delete_error="permission denied")
        client = self.make_client(runner=runner)
        csrf = extract_csrf(client.get("/photos"))
        resp = client.post(
            f"/photos/{photo['id']}/delete",
            data={"csrf_token": csrf, "filter": "all", "page": "1"},
            follow_redirects=True,
        )
        self.assertIn("从 OneDrive 删除失败", resp.get_data(as_text=True))
        self.assertTrue((self.paths.photos_dir / "p0.png").is_file())
        self.assertTrue((self.paths.archive_dir / photo["archive_path"]).is_file())
        with Database(self.paths.db_path) as db:
            self.assertIsNotNone(db.get_photo(photo["id"]))
            self.assertEqual(int(db.get_state("current_photo_id")), photo["id"])
        self.assertEqual([c[1] for c in calls], ["deletefile"])

    def test_photo_delete_ajax_returns_json_without_page_redirect(self):
        self.add_photos(2)
        with Database(self.paths.db_path) as db:
            photos = db.all_photos()
            p0, p1 = photos[0], photos[1]
            db.set_state("current_photo_id", p0["id"])
        runner, calls = make_write_runner()
        client = self.make_client(runner=runner)
        csrf = extract_csrf(client.get("/photos"))
        resp = client.post(
            f"/photos/{p0['id']}/delete",
            data={"csrf_token": csrf, "filter": "all", "page": "1"},
            headers={"X-Requested-With": "fetch"},
        )
        self.assertEqual(resp.status_code, 202)
        accepted = resp.get_json()
        self.assertTrue(accepted["ok"])
        self.assertTrue(accepted["queued"])
        self.assertEqual(accepted["photo_id"], p0["id"])
        payload = wait_delete_job(client, accepted["job_id"])
        self.assertEqual(payload["status"], "done")
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["photo_id"], p0["id"])
        self.assertEqual(payload["deleted_rel_path"], "p0.png")
        self.assertEqual(payload["filter"], "all")
        self.assertEqual(payload["total_all"], 1)
        self.assertEqual(payload["enabled_count"], 1)
        self.assertEqual(payload["filtered_total"], 1)
        self.assertEqual(payload["page"], 1)
        self.assertEqual(payload["pages"], 1)
        self.assertIn("已从 OneDrive 和本地照片库删除", payload["message"])
        with Database(self.paths.db_path) as db:
            self.assertIsNone(db.get_photo(p0["id"]))
            self.assertIsNotNone(db.get_photo(p1["id"]))
            self.assertEqual(int(db.get_state("current_photo_id")), p1["id"])
        delete_cmds = [c for c in calls if len(c) > 3 and c[1] == "deletefile"]
        self.assertTrue(any(c[2] == "onedrive:album/p0.png" for c in delete_cmds), calls)

    def test_photo_delete_ajax_failure_returns_json_and_keeps_photo(self):
        self.add_photos(1)
        with Database(self.paths.db_path) as db:
            photo = db.all_photos()[0]
        runner, calls = make_write_runner(delete_error="permission denied")
        client = self.make_client(runner=runner)
        csrf = extract_csrf(client.get("/photos"))
        resp = client.post(
            f"/photos/{photo['id']}/delete",
            data={"csrf_token": csrf, "filter": "all", "page": "1"},
            headers={"X-Requested-With": "fetch"},
        )
        self.assertEqual(resp.status_code, 202)
        payload = wait_delete_job(client, resp.get_json()["job_id"])
        self.assertEqual(payload["status"], "failed")
        self.assertFalse(payload["ok"])
        self.assertIn("从 OneDrive 删除失败", payload["message"])
        self.assertTrue((self.paths.photos_dir / "p0.png").is_file())
        with Database(self.paths.db_path) as db:
            self.assertIsNotNone(db.get_photo(photo["id"]))
        self.assertEqual([c[1] for c in calls], ["deletefile"])

    def test_photo_delete_queues_when_file_lock_is_busy(self):
        self.add_photos(1)
        with Database(self.paths.db_path) as db:
            photo = db.all_photos()[0]
        runner, calls = make_write_runner()
        client = self.make_client(runner=runner)
        csrf = extract_csrf(client.get("/photos"))
        lock = FileLock(self.paths.lock_path)
        self.assertTrue(lock.acquire())
        try:
            resp = client.post(
                f"/photos/{photo['id']}/delete",
                data={"csrf_token": csrf, "filter": "all", "page": "1"},
                headers={"X-Requested-With": "fetch"},
            )
            self.assertEqual(resp.status_code, 202)
            accepted = resp.get_json()
            self.assertTrue(accepted["ok"])
            self.assertTrue(accepted["queued"])
            self.assertEqual(accepted["status"], "queued")
            job_id = accepted["job_id"]
            time.sleep(0.2)
            status = client.get(f"/photos/delete-jobs/{job_id}").get_json()
            self.assertIn(status["status"], ("queued", "running"))
            self.assertNotEqual(status["status"], "failed")
            self.assertTrue((self.paths.photos_dir / "p0.png").is_file())
        finally:
            lock.release()
        payload = wait_delete_job(client, job_id)
        self.assertEqual(payload["status"], "done")
        self.assertTrue(payload["ok"])
        with Database(self.paths.db_path) as db:
            self.assertIsNone(db.get_photo(photo["id"]))
        self.assertTrue(any(len(c) > 3 and c[1] == "deletefile" for c in calls), calls)

    def test_photos_sync_button_returns_to_photos_page(self):
        self.add_photos(1)
        runner, calls = make_write_runner()
        client = self.make_client(runner=runner)
        html = client.get("/photos?filter=enabled&page=1").get_data(as_text=True)
        self.assertIn(">同步 OneDrive</button>", html)
        self.assertIn('name="next" value="/photos?filter=enabled&amp;page=1"', html)
        csrf = extract_csrf(client.get("/photos"))
        resp = client.post(
            "/actions/sync",
            data={"csrf_token": csrf, "next": "/photos?filter=enabled&page=1"},
        )
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(resp.headers["Location"].endswith("/photos?filter=enabled&page=1"))
        # 非法 next 地址回退到概览，避免开放重定向
        resp_bad = client.post(
            "/actions/sync",
            data={"csrf_token": csrf, "next": "//evil.example/x"},
        )
        self.assertEqual(resp_bad.status_code, 302)
        self.assertTrue(resp_bad.headers["Location"].endswith("/"))

    def test_photo_detail_preview_update_reset(self):
        self.add_photos(1)
        with Database(self.paths.db_path) as db:
            photo = db.all_photos()[0]
            original_archive = (self.paths.archive_dir / photo["archive_path"]).read_bytes()
        client = self.make_client()
        detail = client.get(f"/photos/{photo['id']}")
        self.assertEqual(detail.status_code, 200)
        detail_text = detail.get_data(as_text=True)
        self.assertIn("六色模拟预览", detail_text)
        # 普通预览（非六色）始终显示用于调整；六色预览默认不生成，需点击按钮才请求
        self.assertIn("普通预览", detail_text)
        self.assertIn("normal-preview", detail_text)
        self.assertIn(f"/photos/{photo['id']}/normal?v=", detail_text)
        self.assertIn("时间水印位置", detail_text)
        self.assertIn("自动（避让主体）", detail_text)
        self.assertIn('data-overlay-position="auto"', detail_text)
        # 预览带相框外形：下方横条=水平放置底部，右侧竖条=竖直放置底部；不显示文字标注避免挤压预览
        self.assertIn("frame-shell", detail_text)
        self.assertIn("frame-shell::after", detail_text)
        # 相框只保留右侧竖条（竖放时转到下方），水平/竖直外形一致，不再有底部横条
        self.assertNotIn("frame-stand", detail_text)
        # 相框横竖预览切换按钮：水平/竖直使用同一相框宽度（大小一致），带旋转过渡动画
        self.assertIn("frame-orient", detail_text)
        self.assertIn("切换为竖直预览", detail_text)
        self.assertIn("frame-wrap.vertical", detail_text)
        self.assertIn("--frame-w: min(560px", detail_text)
        self.assertIn("frame-stage", detail_text)
        self.assertIn("fitFrame", detail_text)
        self.assertIn("lastStageWidth", detail_text)
        # 内容区独立滚动并预留滚动条槽位：顶栏通栏不被截断，滚动条出现/消失不引起横向跳动
        self.assertIn("page-scroll", detail_text)
        self.assertIn("scrollbar-gutter: stable", detail_text)
        self.assertNotIn("html { overflow-y: scroll", detail_text)
        self.assertIn("transition: transform 0.35s ease", detail_text)
        self.assertIn("transition: height 0.35s ease", detail_text)
        self.assertNotIn("width: 420px", detail_text)
        self.assertNotIn("（竖直放置时）", detail_text)
        self.assertNotIn("（水平放置时）", detail_text)
        self.assertNotIn("frame-side-hint", detail_text)
        self.assertNotIn("仅重刷当前图", detail_text)
        self.assertIn("切换展示", detail_text)
        self.assertIn(f'/photos/{photo["id"]}/show', detail_text)
        # 调整页按钮统一 4 字对齐
        self.assertIn("保存调整", detail_text)
        self.assertIn("恢复默认", detail_text)
        self.assertIn("停用照片", detail_text)
        self.assertNotIn("停用此照片", detail_text)
        self.assertIn(f'/photos/{photo["id"]}/normal', detail_text)
        self.assertIn("生成六色预览", detail_text)
        self.assertNotIn(f'src="/photos/{photo["id"]}/preview"', detail_text)
        self.assertNotIn("schedulePreview", detail_text)
        # 界面不显示程序实现细节说明
        for jargon in ("非破坏性", "只改参数", "原图归档不变", "按新参数重建", "转码负载", "不占相框算力"):
            self.assertNotIn(jargon, detail_text)

        normal = client.get(f"/photos/{photo['id']}/normal")
        self.assertEqual(normal.status_code, 200)
        self.assertEqual(normal.mimetype, "image/jpeg")
        self.assertGreater(len(normal.get_data()), 100)

        preview = client.get(f"/photos/{photo['id']}/preview?rotation=90&zoom=1.5&center_x=0.4&center_y=0.6")
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview.mimetype, "image/png")
        with Image.open(io.BytesIO(preview.get_data())) as img:
            self.assertEqual(img.size, (800, 480))

        csrf = extract_csrf(detail)
        resp = client.post(
            f"/photos/{photo['id']}/update",
            data={
                "csrf_token": csrf,
                "rotation": "90",
                "zoom": "1.5",
                "center_x": "0.4",
                "center_y": "0.6",
                "watermark_position": "top-left",
            },
        )
        self.assertEqual(resp.status_code, 302)
        with Database(self.paths.db_path) as db:
            cfg = db.get_photo_configs(photo["id"])["horizontal"]
            stored = db.get_photo(photo["id"])
            self.assertEqual(stored["watermark_position_horizontal"], "top-left")
            self.assertEqual(stored["watermark_position_vertical"], "")
        self.assertEqual(cfg["rotation"], 90.0)
        self.assertEqual(cfg["zoom"], 1.5)
        self.assertEqual((cfg["center_x"], cfg["center_y"]), (0.4, 0.6))

        # 竖放状态单独保存水印位置，可选“不显示”，互不影响横放配置
        resp = client.post(
            f"/photos/{photo['id']}/update",
            data={
                "csrf_token": csrf,
                "state": "vertical",
                "rotation": "90",
                "zoom": "1",
                "center_x": "0.5",
                "center_y": "0.5",
                "watermark_position": "none",
            },
        )
        self.assertEqual(resp.status_code, 302)
        with Database(self.paths.db_path) as db:
            stored = db.get_photo(photo["id"])
            self.assertEqual(stored["watermark_position_horizontal"], "top-left")
            self.assertEqual(stored["watermark_position_vertical"], "none")
        vertical_detail = client.get(f"/photos/{photo['id']}?state=vertical").get_data(as_text=True)
        self.assertIn('<option value="none" selected>不显示</option>', vertical_detail)
        self.assertIn('data-overlay-position="none"', vertical_detail)

        # 非法参数被拒绝且不修改
        resp = client.post(
            f"/photos/{photo['id']}/update",
            data={"csrf_token": csrf, "rotation": "400", "zoom": "1", "center_x": "0.5", "center_y": "0.5"},
        )
        self.assertEqual(resp.status_code, 302)
        with Database(self.paths.db_path) as db:
            self.assertEqual(db.get_photo_configs(photo["id"])["horizontal"]["rotation"], 90.0)

        # 恢复默认
        resp = client.post(f"/photos/{photo['id']}/reset", data={"csrf_token": csrf, "state": "horizontal"})
        self.assertEqual(resp.status_code, 302)
        with Database(self.paths.db_path) as db:
            reset = db.get_photo_configs(photo["id"])["horizontal"]
        self.assertEqual((reset["rotation"], reset["zoom"], reset["center_x"], reset["center_y"]), (0.0, 1.0, 0.5, 0.5))
        # 归档原图始终不变
        self.assertEqual((self.paths.archive_dir / photo["archive_path"]).read_bytes(), original_archive)
        # 当前没有显示这张照片，保存/恢复默认都不触发重刷
        with Database(self.paths.db_path) as db:
            self.assertFalse(any(h["trigger"] == "redisplay" for h in db.list_history(20)))

    def test_manual_taken_at_fallback_without_exif(self):
        self.add_photos(1)
        with Database(self.paths.db_path) as db:
            photo = db.all_photos()[0]
            db.set_setting("exif_overlay_enabled", "1")
        client = self.make_client()
        detail = client.get(f"/photos/{photo['id']}")
        detail_text = detail.get_data(as_text=True)
        self.assertIn('name="manual_taken_date"', detail_text)
        self.assertIn('name="manual_taken_time"', detail_text)
        self.assertIn('name="date_format"', detail_text)
        csrf = extract_csrf(detail)
        resp = client.post(
            f"/photos/{photo['id']}/update",
            data={
                "csrf_token": csrf,
                "rotation": "0",
                "zoom": "1",
                "center_x": "0.5",
                "center_y": "0.5",
                "manual_taken_date": "2026-01-02",
                "manual_taken_time": "03:04",
            },
        )
        self.assertEqual(resp.status_code, 302)
        with Database(self.paths.db_path) as db:
            stored = db.get_photo(photo["id"])
            self.assertEqual(stored["manual_taken_at"], "2026-01-02 03:04")
        detail_text = client.get(f"/photos/{photo['id']}").get_data(as_text=True)
        self.assertIn('value="2026-01-02"', detail_text)
        self.assertIn('value="03:04"', detail_text)
        self.assertIn('data-overlay-enabled="1"', detail_text)
        self.assertIn('data-overlay-text="2026-01-02 03:04"', detail_text)
        # 时间可留空：仅保存日期，并支持按照片配置日期格式
        resp = client.post(
            f"/photos/{photo['id']}/update",
            data={
                "csrf_token": csrf,
                "rotation": "0",
                "zoom": "1",
                "center_x": "0.5",
                "center_y": "0.5",
                "manual_taken_date": "2026-01-02",
                "manual_taken_time": "",
                "date_format": "YYYY年MM月DD日",
            },
        )
        self.assertEqual(resp.status_code, 302)
        with Database(self.paths.db_path) as db:
            stored = db.get_photo(photo["id"])
            self.assertEqual(stored["manual_taken_at"], "2026-01-02")
            self.assertEqual(stored["date_format"], "YYYY年MM月DD日")
        detail_text = client.get(f"/photos/{photo['id']}").get_data(as_text=True)
        self.assertIn('data-overlay-raw-time="2026-01-02"', detail_text)
        self.assertIn('data-overlay-date-format="YYYY年MM月DD日"', detail_text)
        self.assertIn('data-overlay-text="2026年01月02日"', detail_text)
        # 六色预览支持未保存的手动时间与日期格式覆盖
        preview = client.get(
            f"/photos/{photo['id']}/preview?manual_taken_at=2026-02-03&date_format=YYYY/MM/DD"
        )
        self.assertEqual(preview.status_code, 200)
        # 非法日期/时间拒绝且不覆盖已保存值
        resp = client.post(
            f"/photos/{photo['id']}/update",
            data={
                "csrf_token": csrf,
                "rotation": "0",
                "zoom": "1",
                "center_x": "0.5",
                "center_y": "0.5",
                "manual_taken_date": "not-a-date",
                "manual_taken_time": "",
            },
            follow_redirects=True,
        )
        self.assertIn("拍摄时间格式无效", resp.get_data(as_text=True))
        with Database(self.paths.db_path) as db:
            self.assertEqual(db.get_photo(photo["id"])["manual_taken_at"], "2026-01-02")

        # 有 EXIF 拍摄时间时优先使用 EXIF，不显示手动输入；日期格式仍可配置
        exif_path = self.paths.photos_dir / "exif.jpg"
        exif = Image.Exif()
        exif[0x0132] = "2026:12:23 10:30:00"
        Image.new("RGB", (400, 300), (10, 20, 30)).save(exif_path, format="JPEG", exif=exif)
        with Database(self.paths.db_path) as db:
            scan_library(db, self.paths.photos_dir, self.paths.archive_dir, self.paths.cache_dir)
            exif_photo = db.get_photo_by_rel_path("exif.jpg")
        exif_detail = client.get(f"/photos/{exif_photo['id']}").get_data(as_text=True)
        self.assertNotIn('name="manual_taken_date"', exif_detail)
        self.assertIn('data-overlay-text="2026-12-23 10:30"', exif_detail)
        csrf_exif = extract_csrf(client.get(f"/photos/{exif_photo['id']}"))
        resp = client.post(
            f"/photos/{exif_photo['id']}/update",
            data={
                "csrf_token": csrf_exif,
                "rotation": "0",
                "zoom": "1",
                "center_x": "0.5",
                "center_y": "0.5",
                "date_format": "YYYY/MM/DD",
            },
        )
        self.assertEqual(resp.status_code, 302)
        exif_detail = client.get(f"/photos/{exif_photo['id']}").get_data(as_text=True)
        self.assertIn('data-overlay-text="2026/12/23"', exif_detail)

    def test_photo_placement_state_icons_and_clear(self):
        self.add_photos(2)
        client = self.make_client()
        detail = client.get("/photos/1")
        detail_text = detail.get_data(as_text=True)
        self.assertEqual(detail.status_code, 200)
        for expected in ("横放", "竖放", "清除此状态设置"):
            self.assertIn(expected, detail_text)
        self.assertNotIn("当前编辑：", detail_text)
        self.assertNotIn("每个状态各自保存一套调整参数", detail_text)
        self.assertNotIn("任意", detail_text)
        csrf = extract_csrf(detail)

        # 给竖放状态保存独立参数
        resp = client.post(
            "/photos/1/update",
            data={
                "csrf_token": csrf,
                "state": "vertical",
                "rotation": "90",
                "zoom": "1.2",
                "center_x": "0.5",
                "center_y": "0.5",
                "preview_orientation": "vertical",
            },
        )
        self.assertEqual(resp.status_code, 302)
        with Database(self.paths.db_path) as db:
            configs = db.get_photo_configs(1)
        self.assertEqual(list(configs.keys()), ["vertical"])
        self.assertEqual(configs["vertical"]["rotation"], 90.0)

        # 再给横放状态保存另一套参数：不同状态的配置可共存
        resp = client.post(
            "/photos/1/update",
            data={
                "csrf_token": csrf,
                "state": "horizontal",
                "rotation": "270",
                "zoom": "1.5",
                "center_x": "0.4",
                "center_y": "0.6",
                "preview_orientation": "horizontal",
            },
        )
        self.assertEqual(resp.status_code, 302)
        with Database(self.paths.db_path) as db:
            configs = db.get_photo_configs(1)
        self.assertEqual(set(configs.keys()), {"horizontal", "vertical"})
        self.assertEqual(configs["horizontal"]["rotation"], 270.0)
        self.assertEqual(configs["vertical"]["rotation"], 90.0)

        # 状态页签上的「已设置/未设置」标记即状态提示，不重复显示当前编辑与状态列表
        detail_vertical = client.get("/photos/1?state=vertical").get_data(as_text=True)
        self.assertNotIn("当前编辑：", detail_vertical)
        self.assertNotIn("已设置的状态：", detail_vertical)
        self.assertEqual(detail_vertical.count('class="state-flag configured">已设置</span>'), 2)
        detail_unconfigured = client.get("/photos/2").get_data(as_text=True)
        self.assertIn('class="state-flag">未设置</span>', detail_unconfigured)
        self.assertNotIn("当前编辑：", detail_unconfigured)
        self.assertNotIn("任意", detail_unconfigured)
        # 未设置的状态清除按钮禁用；竖放默认参数旋转 90°（配合竖放相框逆时针 90° 正立显示）
        self.assertRegex(detail_unconfigured, r"<button[^>]*disabled[^>]*>清除此状态设置</button>")
        detail_vertical_unset = client.get("/photos/2?state=vertical").get_data(as_text=True)
        self.assertIn('id="rotation" name="rotation" min="0" max="359.9" step="0.1" value="90.0"', detail_vertical_unset)

        # 列表卡片图标展示已配置的状态（照片1：横条+竖条；照片2未配置：不显示图标）
        photos_text = client.get("/photos").get_data(as_text=True)
        self.assertIn('class="mode-icon h" title="横放：横放模式使用"></span>', photos_text)
        self.assertIn('class="mode-icon v" title="竖放：竖放模式使用"></span>', photos_text)
        self.assertNotIn('mode-icon default', photos_text)
        self.assertNotIn('mode-icon general', photos_text)

        # 清除竖放状态：仅删除该状态，横放配置保留
        csrf = extract_csrf(client.get("/photos/1?state=vertical"))
        resp = client.post("/photos/1/config/clear", data={"csrf_token": csrf, "state": "vertical"})
        self.assertEqual(resp.status_code, 302)
        with Database(self.paths.db_path) as db:
            configs = db.get_photo_configs(1)
        self.assertEqual(list(configs.keys()), ["horizontal"])
        self.assertIn("已清除该状态的设置", client.get("/photos/1?state=vertical").get_data(as_text=True))
        # 非法状态被拒绝
        resp = client.post("/photos/1/config/clear", data={"csrf_token": csrf, "state": "diagonal"})
        self.assertEqual(resp.status_code, 302)
        with Database(self.paths.db_path) as db:
            self.assertEqual(list(db.get_photo_configs(1).keys()), ["horizontal"])

    def test_show_photo_switches_display(self):
        self.add_photos(2)
        with Database(self.paths.db_path) as db:
            photos = db.all_photos()
            first_id, target_id = photos[0]["id"], photos[1]["id"]
            db.set_state("current_photo_id", first_id)
        client = self.make_client()
        csrf = extract_csrf(client.get("/photos"))
        resp = client.post(
            f"/photos/{target_id}/show",
            data={"csrf_token": csrf, "next": "/photos?filter=all&page=1"},
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.headers["Location"], "/photos?filter=all&page=1")
        with Database(self.paths.db_path) as db:
            self.assertEqual(int(db.get_state("current_photo_id")), target_id)
            history = db.list_history(10)
            audits = [a["action"] for a in db.list_audit(20)]
        self.assertTrue(
            any(
                h["trigger"] == "redisplay" and h["result"] == "ok" and h["photo_id"] == target_id
                for h in history
            )
        )
        self.assertIn("photo_show", audits)
        # 当前已展示该照片时，列表卡片与预览页的切换按钮置灰禁用
        detail_text = client.get(f"/photos/{target_id}").get_data(as_text=True)
        self.assertRegex(detail_text, r"<button[^>]*disabled[^>]*>切换展示</button>")
        self.assertIn('formaction="/photos/', detail_text)
        list_text = client.get("/photos").get_data(as_text=True)
        self.assertEqual(len(re.findall(r"<button[^>]*>切换</button>", list_text)), 2)
        self.assertRegex(list_text, r"<button[^>]*disabled[^>]*>切换</button>")
        # 非当前显示照片的详情页按钮可用
        other_text = client.get(f"/photos/{first_id}").get_data(as_text=True)
        self.assertNotRegex(other_text, r"<button[^>]*disabled[^>]*>切换展示</button>")
        # 非法 next 回退到该照片详情页
        resp = client.post(
            f"/photos/{target_id}/show",
            data={"csrf_token": csrf, "next": "//evil.example"},
        )
        self.assertEqual(resp.status_code, 302)
        self.assertIn(f"/photos/{target_id}", resp.headers["Location"])

    def test_save_adjustment_auto_redisplays_only_when_current(self):
        self.add_photos(2)
        with Database(self.paths.db_path) as db:
            photos = db.all_photos()
            current_id = photos[0]["id"]
            other_id = photos[1]["id"]
            db.set_state("current_photo_id", current_id)
        client = self.make_client()
        csrf = extract_csrf(client.get(f"/photos/{current_id}"))

        # 当前显示的就是被调整照片：保存后自动重刷
        resp = client.post(
            f"/photos/{current_id}/update",
            data={"csrf_token": csrf, "rotation": "90", "zoom": "1.2", "center_x": "0.5", "center_y": "0.5"},
        )
        self.assertEqual(resp.status_code, 302)
        with Database(self.paths.db_path) as db:
            history = db.list_history(20)
        self.assertTrue(any(h["trigger"] == "redisplay" and h["result"] == "ok" and h["photo_id"] == current_id for h in history))
        self.assertTrue(list(self.paths.cache_dir.glob("*.bmp")))

        # 调整的不是当前显示照片：只保存参数，不触发重刷
        with Database(self.paths.db_path) as db:
            before = len([h for h in db.list_history(50) if h["trigger"] == "redisplay"])
        resp = client.post(
            f"/photos/{other_id}/update",
            data={"csrf_token": csrf, "rotation": "90", "zoom": "1.5", "center_x": "0.5", "center_y": "0.5"},
        )
        self.assertEqual(resp.status_code, 302)
        with Database(self.paths.db_path) as db:
            after = len([h for h in db.list_history(50) if h["trigger"] == "redisplay"])
            self.assertEqual(db.get_photo_configs(other_id)["horizontal"]["rotation"], 90.0)
            self.assertEqual(int(db.get_state("current_photo_id")), current_id)
        self.assertEqual(before, after)

        # 当前显示照片恢复默认：同样自动重刷
        resp = client.post(f"/photos/{current_id}/reset", data={"csrf_token": csrf})
        self.assertEqual(resp.status_code, 302)
        with Database(self.paths.db_path) as db:
            self.assertGreater(len([h for h in db.list_history(50) if h["trigger"] == "redisplay"]), after)

    def test_switch_blocked_without_matching_placement_config(self):
        self.add_photos(2)
        with Database(self.paths.db_path) as db:
            photos = db.all_photos()
            p0, p1 = photos[0]["id"], photos[1]["id"]
            db.set_photo_config(p0, "horizontal", rotation=90)
            db.set_setting("placement_mode", "vertical")
        client = self.make_client()
        expected_msg = "饱饱，这张照片还未配置竖放的参数，先去配置一下"
        # 调整页：缺少当前摆放模式配置时切换展示按钮变灰并带提示
        detail = client.get(f"/photos/{p0}").get_data(as_text=True)
        self.assertIn('<button type="button" class="secondary switch-blocked"', detail)
        self.assertIn(f'data-blocked-message="{expected_msg}"', detail)
        # 照片库卡片：两张都未配置竖放，切换按钮都变灰并带提示
        photos_text = client.get("/photos").get_data(as_text=True)
        self.assertIn(f'class="secondary small switch-blocked" data-blocked-message="{expected_msg}"', photos_text)
        self.assertEqual(photos_text.count('class="secondary small switch-blocked"'), 2)
        # 服务端拦截直接提交，不触发重刷
        csrf = extract_csrf(client.get(f"/photos/{p0}"))
        resp = client.post(
            f"/photos/{p0}/show",
            data={"csrf_token": csrf},
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn(expected_msg, resp.get_data(as_text=True))
        with Database(self.paths.db_path) as db:
            self.assertFalse(any(h["trigger"] == "redisplay" for h in db.list_history(20)))
        # 给照片补上竖放配置后恢复可切换；p1 仍未配置仍被拦截
        with Database(self.paths.db_path) as db:
            db.set_photo_config(p0, "vertical", rotation=270)
        detail2 = client.get(f"/photos/{p0}").get_data(as_text=True)
        self.assertNotIn(f'data-blocked-message="{expected_msg}"', detail2)
        self.assertIn(f'formaction="/photos/{p0}/show"', detail2)
        photos_text2 = client.get("/photos").get_data(as_text=True)
        self.assertEqual(photos_text2.count('class="secondary small switch-blocked"'), 1)
        # 不过滤模式下所有照片都允许切换
        with Database(self.paths.db_path) as db:
            db.set_setting("placement_mode", "any")
        detail_any = client.get(f"/photos/{p1}").get_data(as_text=True)
        self.assertNotIn(expected_msg, detail_any)

    def test_current_photo_updates_immediately_before_display_finishes(self):
        self.add_photos(2)
        pending = []
        client = self.make_client(executor=lambda fn: pending.append(fn))
        with Database(self.paths.db_path) as db:
            p0, p1 = [p["id"] for p in db.all_photos()]
            db.set_state("current_photo_id", None)
        csrf = extract_csrf(client.get("/photos"))
        resp = client.post(
            f"/photos/{p0}/show",
            data={"csrf_token": csrf, "next": "/photos"},
        )
        self.assertEqual(resp.status_code, 302)
        with Database(self.paths.db_path) as db:
            self.assertEqual(int(db.get_state("current_photo_id")), p0)
            self.assertFalse(any(h["trigger"] == "redisplay" for h in db.list_history(20)))
        self.assertEqual(len(pending), 1)
        # 换下一张：触发后立即更新当前照片，不等刷屏完成
        csrf = extract_csrf(client.get("/"))
        resp = client.post("/actions/next", data={"csrf_token": csrf})
        self.assertEqual(resp.status_code, 302)
        with Database(self.paths.db_path) as db:
            current_id = db.get_state("current_photo_id")
        self.assertIn(int(current_id), {p0, p1})
        # 统一切换队列：第二次请求覆盖第一次，只排队一个 worker
        self.assertEqual(len(pending), 1)
        pending[0]()
        with Database(self.paths.db_path) as db:
            final_id = db.get_state("current_photo_id")
            displayed_id = db.get_state("displayed_photo_id")
            history = db.list_history(20)
            next_history = [h for h in history if h["trigger"] == "next"]
        self.assertEqual(len(next_history), 1)
        self.assertEqual(next_history[0]["result"], "ok")
        self.assertEqual(int(final_id), int(next_history[0]["photo_id"]))
        self.assertEqual(int(displayed_id), int(final_id))
        self.assertFalse(any(h["trigger"] == "redisplay" for h in history))

    def test_placement_render_then_next_keeps_final_display_consistent(self):
        self.add_photos(3)
        with Database(self.paths.db_path) as db:
            p0, p1, p2 = [p["id"] for p in db.all_photos()]
            db.set_photo_config(p0, "horizontal", rotation=90)
            db.set_photo_config(p1, "vertical", rotation=270)
            db.set_photo_config(p2, "vertical", rotation=180)
            db.set_setting("placement_mode", "horizontal")
            db.set_state("current_photo_id", p0)
        pending = []
        client = self.make_client(executor=lambda fn: pending.append(fn))
        csrf = extract_csrf(client.get("/"))
        # 横切竖触发刷新（预选一张竖放照片）
        resp = client.post(
            "/actions/placement-mode",
            data={"csrf_token": csrf, "placement_mode": "vertical"},
            headers={"X-Requested-With": "fetch"},
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["refresh_started"])
        selected_vertical = data["current_photo_id"]
        self.assertIn(selected_vertical, {p1, p2})
        # 渲染尚未完成时又点换下一张：应覆盖旧任务，最终屏幕与后台当前照片一致
        resp2 = client.post("/actions/next", data={"csrf_token": csrf})
        self.assertEqual(resp2.status_code, 302)
        with Database(self.paths.db_path) as db:
            next_selected = int(db.get_state("current_photo_id"))
        self.assertIn(next_selected, {p1, p2})
        self.assertNotEqual(next_selected, selected_vertical)
        switch_tasks = [fn for fn in pending if getattr(fn, "__name__", "") == "_run_worker"]
        self.assertEqual(len(switch_tasks), 1)
        switch_tasks[0]()
        with Database(self.paths.db_path) as db:
            final_id = int(db.get_state("current_photo_id"))
            displayed_id = int(db.get_state("displayed_photo_id"))
            history = db.list_history(30)
            next_history = [h for h in history if h["trigger"] == "next"]
            placement_history = [h for h in history if h["trigger"] == "placement_mode"]
        self.assertEqual(final_id, next_selected)
        self.assertEqual(displayed_id, final_id)
        self.assertEqual(len(next_history), 1)
        self.assertEqual(next_history[0]["result"], "ok")
        self.assertEqual(int(next_history[0]["photo_id"]), final_id)
        # 被覆盖的摆放模式刷新任务未执行
        self.assertEqual(placement_history, [])

    def test_overview_placement_mode_api_updates_preview_immediately(self):
        self.add_photos(2)
        with Database(self.paths.db_path) as db:
            p0, p1 = [p["id"] for p in db.all_photos()]
            db.set_photo_config(p0, "horizontal", rotation=90)
            db.set_photo_config(p1, "vertical", rotation=270)
            db.set_setting("placement_mode", "horizontal")
            db.set_state("current_photo_id", p0)
        pending = []
        client = self.make_client(executor=lambda fn: pending.append(fn))
        csrf = extract_csrf(client.get("/"))
        resp = client.post(
            "/actions/placement-mode",
            data={"csrf_token": csrf, "placement_mode": "vertical"},
            headers={"X-Requested-With": "fetch"},
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["ok"])
        self.assertTrue(data["refresh_started"])
        self.assertFalse(data["redisplay_started"])
        self.assertEqual(data["placement_mode"], "vertical")
        # 当前照片只有横放配置：立即预选并返回下一张竖放照片，不等后台刷新完成
        self.assertEqual(data["current_photo_id"], p1)
        self.assertEqual(data["current_photo"]["id"], p1)
        self.assertIn(f"/photos/{p1}/display-preview?v=", data["current_photo"]["display_preview_url"])
        preview_url_vertical = data["current_photo"]["display_preview_url"]
        with Database(self.paths.db_path) as db:
            self.assertEqual(int(db.get_state("current_photo_id")), p1)
            self.assertEqual(db.get_setting("placement_mode"), "vertical")
        switch_tasks = [fn for fn in pending if getattr(fn, "__name__", "") == "_run_worker"]
        self.assertEqual(len(switch_tasks), 1)
        # 当前照片同时支持横放/竖放时，从竖放切回横放不换图，但按横放参数重新渲染
        with Database(self.paths.db_path) as db:
            db.set_photo_config(p1, "horizontal", rotation=90)
        csrf = extract_csrf(client.get("/"))
        resp2 = client.post(
            "/actions/placement-mode",
            data={"csrf_token": csrf, "placement_mode": "horizontal"},
            headers={"X-Requested-With": "fetch"},
        )
        data2 = resp2.get_json()
        self.assertTrue(data2["ok"])
        self.assertFalse(data2["refresh_started"])
        self.assertTrue(data2["redisplay_started"])
        self.assertEqual(data2["current_photo_id"], p1)
        # 连续切换合并为单个 worker，仅保留最新任务（前一次竖放刷新被取消）
        switch_tasks = [fn for fn in pending if getattr(fn, "__name__", "") == "_run_worker"]
        self.assertEqual(len(switch_tasks), 1)
        # 同一张照片切回横放后预览 URL 版本号变化，浏览器不会复用竖放缓存
        self.assertNotEqual(data2["current_photo"]["display_preview_url"], preview_url_vertical)
        # 执行合并后的 worker：只运行最新的横放重渲染，不执行已被覆盖的竖放刷新
        switch_tasks[0]()
        with Database(self.paths.db_path) as db:
            placement_history = [h for h in db.list_history(20) if h["trigger"] == "placement_mode"]
        self.assertEqual(len(placement_history), 1)
        self.assertIn("重刷", placement_history[0]["message"])
        self.assertEqual(int(placement_history[0]["photo_id"]), p1)
        # 无效模式
        resp3 = client.post(
            "/actions/placement-mode",
            data={"csrf_token": csrf, "placement_mode": "diagonal"},
            headers={"X-Requested-With": "fetch"},
        )
        self.assertEqual(resp3.status_code, 400)

    def test_preview_orientation_follows_state_without_persisting(self):
        self.add_photos(2)
        client = self.make_client()
        # 预览方向由当前状态决定：横放→水平预览，竖放→竖直预览；不再记录上次保存方向
        page_h = client.get("/photos/1?state=horizontal").get_data(as_text=True)
        self.assertIn('class="frame-wrap" id="frame-wrap"', page_h)
        self.assertIn("切换为竖直预览", page_h)
        self.assertIn("var frameVertical = false;", page_h)
        self.assertNotIn('name="preview_orientation"', page_h)
        self.assertIn("switchState", page_h)
        page_v = client.get("/photos/1?state=vertical").get_data(as_text=True)
        self.assertIn('class="frame-wrap vertical" id="frame-wrap"', page_v)
        self.assertIn("切换为水平预览", page_v)
        self.assertIn("var frameVertical = true;", page_v)

        # 即使提交 preview_orientation 字段也不会被保存
        csrf = extract_csrf(client.get("/photos/1?state=vertical"))
        resp = client.post(
            "/photos/1/update",
            data={
                "csrf_token": csrf,
                "state": "vertical",
                "rotation": "90",
                "zoom": "1.2",
                "center_x": "0.5",
                "center_y": "0.5",
                "preview_orientation": "horizontal",
            },
        )
        self.assertEqual(resp.status_code, 302)
        with Database(self.paths.db_path) as db:
            configs = db.get_photo_configs(1)
        self.assertEqual(configs["vertical"]["rotation"], 90.0)
        self.assertNotIn("preview_orientation", configs["vertical"])
        # 再次进入：竖放仍为竖直预览，横放仍为水平预览
        page_v2 = client.get("/photos/1?state=vertical").get_data(as_text=True)
        self.assertIn('class="frame-wrap vertical" id="frame-wrap"', page_v2)
        self.assertIn("var frameVertical = true;", page_v2)
        page_h2 = client.get("/photos/1?state=horizontal").get_data(as_text=True)
        self.assertIn('class="frame-wrap" id="frame-wrap"', page_h2)
        self.assertIn("var frameVertical = false;", page_h2)
        # 不指定 state 时按相框摆放模式（默认不过滤→横放）打开水平预览
        page_default = client.get("/photos/1").get_data(as_text=True)
        self.assertIn('class="frame-wrap" id="frame-wrap"', page_default)


class ActionsTest(AdminBase):
    def test_actions_refresh_and_next(self):
        self.add_photos(2)
        # 模拟 rclone sync 成功（不改变本地照片）
        noop_runner = lambda cmd, **kwargs: SimpleNamespace(returncode=0, stdout="", stderr="")
        client = self.make_client(runner=noop_runner)
        csrf = extract_csrf(client.get("/"))

        resp = client.post("/actions/refresh", data={"csrf_token": csrf})
        self.assertEqual(resp.status_code, 302)
        with Database(self.paths.db_path) as db:
            self.assertEqual(db.get_state("last_sync_result"), "ok")
            self.assertEqual(len(db.all_photos()), 2)
            history = db.list_history(5)
        self.assertTrue(any(h["trigger"] == "manual_refresh" and h["result"] == "ok" for h in history))

        resp = client.post("/actions/next", data={"csrf_token": csrf})
        self.assertEqual(resp.status_code, 302)
        with Database(self.paths.db_path) as db:
            history = db.list_history(5)
            audits = [a["action"] for a in db.list_audit(20)]
        self.assertTrue(any(h["trigger"] == "next" and h["result"] == "ok" for h in history))
        self.assertIn("action_refresh", audits)
        self.assertIn("action_next", audits)
        # 已移除的冗余重刷入口不再存在
        self.assertEqual(client.post("/actions/redisplay", data={"csrf_token": csrf}).status_code, 404)
        self.assertEqual(client.post("/actions/reconvert", data={"csrf_token": csrf}).status_code, 404)

    def test_action_sync_updates_changed_current_photo_and_redisplays(self):
        self.add_photos(1)
        with Database(self.paths.db_path) as db:
            photo = db.all_photos()[0]
            photo_id = photo["id"]
            old_hash = photo["content_hash"]
            db.set_state("current_photo_id", photo_id)
            db.set_state("displayed_photo_id", photo_id)
        photo_path = self.paths.photos_dir / "p0.png"

        def runner(cmd, **kwargs):
            if len(cmd) > 3 and cmd[1] == "sync":
                Image.new("RGB", (400, 300), (210, 40, 40)).save(photo_path, format="PNG")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        client = self.make_client(runner=runner)
        csrf = extract_csrf(client.get("/photos"))
        resp = client.post(
            "/actions/sync",
            data={"csrf_token": csrf, "next": "/photos"},
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("当前显示照片内容已更新，正在重刷", resp.get_data(as_text=True))
        with Database(self.paths.db_path) as db:
            updated = db.get_photo(photo_id)
            self.assertNotEqual(updated["content_hash"], old_hash)
            history = db.list_history(20)
        self.assertTrue(
            any(
                h["trigger"] == "sync"
                and h["result"] == "ok"
                and int(h["photo_id"]) == photo_id
                for h in history
            )
        )

    def test_action_sync_removes_current_photo_and_switches_to_another(self):
        self.add_photos(2)
        with Database(self.paths.db_path) as db:
            p0, p1 = [p["id"] for p in db.all_photos()]
            db.set_state("current_photo_id", p0)
            db.set_state("displayed_photo_id", p0)

        def runner(cmd, **kwargs):
            if len(cmd) > 3 and cmd[1] == "sync":
                (self.paths.photos_dir / "p0.png").unlink(missing_ok=True)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        client = self.make_client(runner=runner)
        csrf = extract_csrf(client.get("/photos"))
        resp = client.post(
            "/actions/sync",
            data={"csrf_token": csrf, "next": "/photos"},
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("当前显示照片已被移除，正在切换到其他照片", resp.get_data(as_text=True))
        with Database(self.paths.db_path) as db:
            self.assertIsNone(db.get_photo(p0))
            self.assertEqual(int(db.get_state("current_photo_id")), p1)
            history = db.list_history(20)
        self.assertTrue(
            any(
                h["trigger"] == "sync"
                and h["result"] == "ok"
                and int(h["photo_id"]) == p1
                for h in history
            )
        )

    def test_action_next_ajax_returns_next_photo_payload(self):
        self.add_photos(2)
        client = self.make_client()
        csrf = extract_csrf(client.get("/"))
        resp = client.post(
            "/actions/next",
            data={"csrf_token": csrf},
            headers={"X-Requested-With": "fetch"},
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["ok"])
        self.assertIsNotNone(data["current_photo"])
        self.assertIn("/display-preview?v=", data["current_photo"]["display_preview_url"])

    def test_toggle_pause_auto_refresh(self):
        client = self.make_client()
        csrf = extract_csrf(client.get("/"))
        resp = client.post(
            "/actions/toggle-pause", data={"csrf_token": csrf}, follow_redirects=True
        )
        self.assertIn("已暂停自动轮播", resp.get_data(as_text=True))
        self.assertIn("恢复轮播", resp.get_data(as_text=True))
        with Database(self.paths.db_path) as db:
            self.assertEqual(db.get_setting("auto_refresh_paused"), "1")
        csrf = extract_csrf(client.get("/"))
        resp = client.post(
            "/actions/toggle-pause", data={"csrf_token": csrf}, follow_redirects=True
        )
        self.assertIn("已恢复自动轮播", resp.get_data(as_text=True))
        self.assertIn("暂停轮播", resp.get_data(as_text=True))
        with Database(self.paths.db_path) as db:
            self.assertEqual(db.get_setting("auto_refresh_paused"), "0")

    def test_action_sync_without_source_warns(self):
        self.paths.app_config_file.write_text("rclone_bin: rclone\ndisplay_mode: sim\n", encoding="utf-8")
        client = self.make_client()
        csrf = extract_csrf(client.get("/"))
        resp = client.post("/actions/sync", data={"csrf_token": csrf}, follow_redirects=True)
        self.assertIn("尚未配置相册目录", resp.get_data(as_text=True))
        ajax = client.post(
            "/actions/sync",
            data={"csrf_token": csrf},
            headers={"X-Requested-With": "fetch"},
        )
        self.assertEqual(ajax.status_code, 400)
        self.assertFalse(ajax.get_json()["ok"])

    def test_action_sync_ajax_runs_in_background_and_reports_status(self):
        pending = []
        runner, _calls = make_write_runner()
        client = self.make_client(runner=runner, executor=lambda fn: pending.append(fn))
        csrf = extract_csrf(client.get("/"))
        resp = client.post(
            "/actions/sync",
            data={"csrf_token": csrf, "next": "/photos"},
            headers={"X-Requested-With": "fetch"},
        )
        self.assertEqual(resp.status_code, 202)
        payload = resp.get_json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["status"], "queued")
        job_id = payload["job_id"]
        queued = client.get(f"/actions/sync-jobs/{job_id}").get_json()
        self.assertEqual(queued["status"], "queued")
        # 页面刷新后可通过当前任务接口恢复正在同步的进度（含开始时间）
        current = client.get("/actions/sync-current").get_json()
        self.assertTrue(current["active"])
        self.assertEqual(current["job_id"], job_id)
        self.assertEqual(current["status"], "queued")
        self.assertIsNotNone(current["started_at"])
        # 页面请求返回后任务仍在后台队列中继续执行，不会因跳转被取消
        self.assertTrue(pending)
        for fn in pending:
            fn()
        done = client.get(f"/actions/sync-jobs/{job_id}").get_json()
        self.assertEqual(done["status"], "done")
        self.assertTrue(done["ok"])
        self.assertEqual(done["category"], "success")
        self.assertIn("同步 OneDrive", done["message"])
        idle = client.get("/actions/sync-current").get_json()
        self.assertTrue(idle["ok"])
        self.assertFalse(idle["active"])
        # 页面模板已接入 AJAX 同步表单、刷新后恢复进度与状态轮询
        html = client.get("/photos").get_data(as_text=True)
        self.assertIn("data-sync-form", html)
        self.assertIn("/actions/sync-jobs/", html)
        self.assertIn("/actions/sync-current", html)
        self.assertIn("showTopFlash", html)


class LogsTest(AdminBase):
    def test_logs_page_filters_and_download(self):
        logger_lines = [
            "2026-12-18 01:00:00 | INFO | photoframe.service | 同步成功",
            "2026-12-18 01:00:01 | WARNING | photoframe.service | 注意",
            "2026-12-18 01:00:02 | ERROR | photoframe.service | 出错了",
        ]
        client = self.make_client()
        self.paths.log_file.write_text("\n".join(logger_lines) + "\n", encoding="utf-8")
        page = client.get("/logs?lines=2").get_data(as_text=True)
        self.assertIn("出错了", page)
        self.assertNotIn("同步成功", page)  # 只取最近 2 行，最新在前
        self.assertLess(page.index("出错了"), page.index("注意"))
        err_page = client.get("/logs?level=ERROR").get_data(as_text=True)
        self.assertIn("出错了", err_page)
        self.assertNotIn("注意", err_page)
        dl = client.get("/logs/download")
        self.assertEqual(dl.status_code, 200)
        self.assertIn(b"photoframe.service", dl.get_data())
        self.assertEqual(
            read_log_lines(self.paths.log_file, lines=10, level="WARNING")[0],
            "2026-12-18 01:00:01 | WARNING | photoframe.service | 注意",
        )


class SettingsTest(AdminBase):
    def test_general_settings_save_and_validation(self):
        client = self.make_client()
        settings_page = client.get("/settings").get_data(as_text=True)
        self.assertIn("不过滤（默认，所有照片参与", settings_page)
        self.assertIn("不过滤", client.get("/").get_data(as_text=True))
        csrf = extract_csrf(client.get("/settings"))
        resp = client.post(
            "/settings/general",
            data={
                "csrf_token": csrf,
                "refresh_interval_hours": "6",
                "quiet_start": "22:30",
                "quiet_end": "06:30",
                "selection_mode": "random",
                "placement_mode": "horizontal",
                "auto_sync": "1",
            },
        )
        self.assertEqual(resp.status_code, 302)
        with Database(self.paths.db_path) as db:
            self.assertEqual(db.get_setting("refresh_interval_hours"), "6")
            self.assertEqual(db.get_setting("quiet_start"), "22:30")
            self.assertEqual(db.get_setting("selection_mode"), "random")
            self.assertEqual(db.get_setting("placement_mode"), "horizontal")
            self.assertEqual(db.get_setting("auto_sync"), "1")
        self.assertIn("横放", client.get("/").get_data(as_text=True))

        resp = client.post(
            "/settings/general",
            data={
                "csrf_token": csrf,
                "refresh_interval_hours": "6",
                "quiet_start": "22:30",
                "quiet_end": "06:30",
                "selection_mode": "shuffle",
                "placement_mode": "diagonal",
            },
        )
        with Database(self.paths.db_path) as db:
            self.assertEqual(db.get_setting("placement_mode"), "horizontal")

        resp = client.post(
            "/settings/general",
            data={
                "csrf_token": csrf,
                "refresh_interval_hours": "99",
                "quiet_start": "22:30",
                "quiet_end": "06:30",
                "selection_mode": "shuffle",
            },
        )
        with Database(self.paths.db_path) as db:
            self.assertEqual(db.get_setting("refresh_interval_hours"), "6")

    def test_exif_overlay_settings_toggle_and_redisplay(self):
        self.add_photos(1)
        with Database(self.paths.db_path) as db:
            photo_id = db.all_photos()[0]["id"]
            db.set_state("current_photo_id", photo_id)
            db.set_state("last_shown_photo_id", photo_id)
        client = self.make_client()
        page = client.get("/settings").get_data(as_text=True)
        self.assertIn("在照片上显示 EXIF 拍摄时间", page)
        self.assertNotIn("水印位置", page)
        csrf = extract_csrf(client.get("/settings"))
        resp = client.post(
            "/settings/general",
            data={
                "csrf_token": csrf,
                "refresh_interval_hours": "4",
                "quiet_start": "23:00",
                "quiet_end": "07:00",
                "selection_mode": "shuffle",
                "placement_mode": "any",
                "auto_sync": "1",
                "exif_overlay_enabled": "1",
            },
        )
        self.assertEqual(resp.status_code, 302)
        with Database(self.paths.db_path) as db:
            self.assertEqual(db.get_setting("exif_overlay_enabled"), "1")
            history = db.list_history(20)
        self.assertTrue(
            any(h["trigger"] == "exif_overlay" and h["result"] == "ok" for h in history)
        )

        # 再次保存未改变开关时，不重复触发重刷
        before = len([h for h in history if h["trigger"] == "exif_overlay"])
        client.post(
            "/settings/general",
            data={
                "csrf_token": csrf,
                "refresh_interval_hours": "4",
                "quiet_start": "23:00",
                "quiet_end": "07:00",
                "selection_mode": "shuffle",
                "placement_mode": "any",
                "auto_sync": "1",
                "exif_overlay_enabled": "1",
            },
        )
        with Database(self.paths.db_path) as db:
            after = len([h for h in db.list_history(20) if h["trigger"] == "exif_overlay"])
        self.assertEqual(after, before)

    def test_switching_placement_mode_refreshes_when_current_photo_lacks_config(self):
        self.add_photos(2)
        with Database(self.paths.db_path) as db:
            photos = db.all_photos()
            p0, p1 = photos[0]["id"], photos[1]["id"]
            db.set_photo_config(p0, "horizontal", rotation=90)
            db.set_photo_config(p1, "vertical", rotation=270)
            db.set_setting("placement_mode", "horizontal")
            db.set_state("current_photo_id", p0)
            db.set_state("last_shown_photo_id", p0)
        client = self.make_client()
        csrf = extract_csrf(client.get("/settings"))
        resp = client.post(
            "/settings/general",
            data={
                "csrf_token": csrf,
                "refresh_interval_hours": "4",
                "quiet_start": "23:00",
                "quiet_end": "07:00",
                "selection_mode": "shuffle",
                "placement_mode": "vertical",
                "auto_sync": "1",
            },
        )
        self.assertEqual(resp.status_code, 302)
        with Database(self.paths.db_path) as db:
            history = db.list_history(20)
            current_id = db.get_state("current_photo_id")
        # 当前照片只有横放配置，切换到竖放后立即触发刷新并换到有竖放配置的照片
        self.assertTrue(any(h["trigger"] == "placement_mode" and h["result"] == "ok" for h in history))
        self.assertEqual(int(current_id), p1)

        # 当前照片已有对应配置时，切换摆放模式不会额外触发刷新
        with Database(self.paths.db_path) as db:
            db.set_state("current_photo_id", p1)
            before_count = len([h for h in db.list_history(50) if h["trigger"] == "placement_mode"])
        csrf = extract_csrf(client.get("/settings"))
        client.post(
            "/settings/general",
            data={
                "csrf_token": csrf,
                "refresh_interval_hours": "4",
                "quiet_start": "23:00",
                "quiet_end": "07:00",
                "selection_mode": "shuffle",
                "placement_mode": "any",
                "auto_sync": "1",
            },
        )
        with Database(self.paths.db_path) as db:
            after_count = len([h for h in db.list_history(50) if h["trigger"] == "placement_mode"])
        self.assertEqual(after_count, before_count)

        # 当前照片同时支持横放/竖放时，切换横竖同样触发重新渲染（不换图）
        with Database(self.paths.db_path) as db:
            db.set_photo_config(p1, "horizontal", rotation=90)
            db.set_setting("placement_mode", "vertical")
            db.set_state("current_photo_id", p1)
            before_count = len([h for h in db.list_history(50) if h["trigger"] == "placement_mode"])
        csrf = extract_csrf(client.get("/settings"))
        resp = client.post(
            "/settings/general",
            data={
                "csrf_token": csrf,
                "refresh_interval_hours": "4",
                "quiet_start": "23:00",
                "quiet_end": "07:00",
                "selection_mode": "shuffle",
                "placement_mode": "horizontal",
                "auto_sync": "1",
            },
        )
        self.assertEqual(resp.status_code, 302)
        with Database(self.paths.db_path) as db:
            placement_history = [h for h in db.list_history(50) if h["trigger"] == "placement_mode"]
            current_id = db.get_state("current_photo_id")
        self.assertEqual(len(placement_history), before_count + 1)
        self.assertEqual(int(current_id), p1)
        self.assertIn("重刷", placement_history[0]["message"])

    def test_password_change(self):
        client = self.make_client()
        csrf = extract_csrf(client.get("/settings"))
        resp = client.post(
            "/settings/password",
            data={
                "csrf_token": csrf,
                "username": "admin",
                "current_password": "wrong",
                "new_password": "newpass123",
                "confirm_password": "newpass123",
            },
        )
        self.assertEqual(resp.status_code, 302)
        with Database(self.paths.db_path) as db:
            self.assertTrue(check_password_hash(db.get_setting("admin_password_hash"), "secret123"))

        resp = client.post(
            "/settings/password",
            data={
                "csrf_token": csrf,
                "username": "boss",
                "current_password": "secret123",
                "new_password": "newpass123",
                "confirm_password": "newpass123",
            },
        )
        self.assertEqual(resp.status_code, 302)
        with Database(self.paths.db_path) as db:
            self.assertEqual(db.get_setting("admin_username"), "boss")
            self.assertTrue(check_password_hash(db.get_setting("admin_password_hash"), "newpass123"))

    def test_reset_all_crops_keeps_enabled(self):
        self.add_photos(2)
        with Database(self.paths.db_path) as db:
            photos = db.all_photos()
            db.set_photo_config(photos[0]["id"], "horizontal", rotation=90.0, zoom=2.0)
            db.set_photo_config(photos[0]["id"], "vertical", rotation=270.0, zoom=1.5)
            db.set_photo_config(photos[1]["id"], "horizontal", zoom=1.5)
            db.update_photo(photos[1]["id"], enabled=0)
            db.set_state("current_photo_id", photos[0]["id"])
        client = self.make_client()
        csrf = extract_csrf(client.get("/settings"))
        resp = client.post("/settings/reset-crops", data={"csrf_token": csrf})
        self.assertEqual(resp.status_code, 302)
        with Database(self.paths.db_path) as db:
            photos = db.all_photos()
            history = db.list_history(20)
            cfg0 = db.get_photo_configs(photos[0]["id"])
            cfg1 = db.get_photo_configs(photos[1]["id"])
        self.assertEqual(cfg0["horizontal"]["rotation"], 0.0)
        self.assertEqual(cfg0["horizontal"]["zoom"], 1.0)
        self.assertEqual(cfg0["vertical"]["rotation"], 90.0)
        self.assertEqual(cfg0["vertical"]["zoom"], 1.0)
        self.assertEqual(photos[1]["enabled"], 0)  # 启用状态保留
        self.assertEqual(cfg1["horizontal"]["zoom"], 1.0)
        # 当前显示照片原本有自定义调整，批量恢复默认后自动重刷
        self.assertTrue(any(h["trigger"] == "redisplay" and h["result"] == "ok" for h in history))

    def test_default_image_upload(self):
        client = self.make_client()
        csrf = extract_csrf(client.get("/settings"))
        buf = io.BytesIO()
        Image.new("RGB", (600, 400), (200, 30, 30)).save(buf, format="PNG")
        buf.seek(0)
        resp = client.post(
            "/settings/default-image",
            data={"csrf_token": csrf, "default_image": (buf, "custom.png")},
            content_type="multipart/form-data",
        )
        self.assertEqual(resp.status_code, 302)
        target = self.paths.data_dir / "default.bmp"
        self.assertTrue(target.is_file())
        with Image.open(target) as img:
            self.assertEqual(img.size, (800, 480))
        # 非法格式被拒绝
        buf = io.BytesIO(b"not an image")
        resp = client.post(
            "/settings/default-image",
            data={"csrf_token": csrf, "default_image": (buf, "evil.exe")},
            content_type="multipart/form-data",
        )
        self.assertEqual(resp.status_code, 302)

    def test_rclone_source_save_and_validation(self):
        client = self.make_client()
        csrf = extract_csrf(client.get("/settings/folders"))
        resp = client.post(
            "/settings/rclone-source",
            data={"csrf_token": csrf, "source": "onedrive:i颖"},
        )
        self.assertEqual(resp.status_code, 302)
        config = load_app_config(self.paths.app_config_file)
        self.assertEqual(config.rclone_source, "onedrive:i颖")
        # 保留其他配置键
        self.assertEqual(config.display_mode, "sim")
        self.assertEqual(config.rclone_bin, "rclone")

        resp = client.post(
            "/settings/rclone-source",
            data={"csrf_token": csrf, "source": "onedrive:../etc"},
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(load_app_config(self.paths.app_config_file).rclone_source, "onedrive:i颖")

    def test_folder_picker_lists_dirs_and_navigates(self):
        def runner(cmd, **kwargs):
            target = cmd[cmd.index("--max-depth") + 2]
            if target == "onedrive:":
                data = [{"Name": "i颖", "IsDir": True}, {"Name": "Pictures", "IsDir": True}]
            elif target == "onedrive:i颖":
                data = [{"Name": "旅行", "IsDir": True}]
            else:
                data = []
            return SimpleNamespace(returncode=0, stdout=json.dumps(data, ensure_ascii=False), stderr="")

        client = self.make_client(runner=runner)
        page = client.get("/settings/folders").get_data(as_text=True)
        self.assertIn("i颖", page)
        self.assertIn("Pictures", page)
        sub = client.get("/settings/folders?path=i颖").get_data(as_text=True)
        self.assertIn("旅行", sub)
        self.assertIn("onedrive:i颖/旅行", sub)

    def test_folder_picker_reports_rclone_error(self):
        def runner(cmd, **kwargs):
            return SimpleNamespace(returncode=1, stdout="", stderr="ERROR : directory not found")

        client = self.make_client(runner=runner)
        page = client.get("/settings/folders").get_data(as_text=True)
        self.assertIn("rclone 列出目录失败", page)


class HelpersTest(unittest.TestCase):
    def test_parse_rclone_source_and_sanitize(self):
        self.assertEqual(parse_rclone_source("onedrive:i颖"), ("onedrive", "i颖"))
        self.assertEqual(parse_rclone_source("onedrive:"), ("onedrive", ""))
        self.assertEqual(sanitize_folder_path("/a/b/"), "a/b")
        for bad in ("onedrive:../etc", "onedrive:a/../b", "onedrive:a\\b", "no_colon", ":x"):
            with self.assertRaises(ValueError):
                parse_rclone_source(bad)

    def test_update_app_config_preserves_comments_and_other_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yaml"
            path.write_text('# 注释\nrclone_bin: rclone\ndisplay_mode: epd\n', encoding="utf-8")
            update_app_config(path, {"rclone_source": "onedrive:i颖"})
            text = path.read_text(encoding="utf-8")
            self.assertIn("# 注释", text)
            self.assertIn('rclone_source: "onedrive:i颖"', text)
            cfg = load_app_config(path)
            self.assertEqual(cfg.rclone_source, "onedrive:i颖")
            self.assertEqual(cfg.display_mode, "epd")
            with self.assertRaises(ValueError):
                update_app_config(path, {"rclone_source": 'bad"value'})

    def test_list_remote_folders_missing_binary(self):
        from photoframe.config import AppConfig

        def runner(cmd, **kwargs):
            raise FileNotFoundError("rclone")

        folders, error = list_remote_folders(AppConfig(rclone_bin="nope"), "onedrive", runner=runner)
        self.assertEqual(folders, [])
        self.assertIn("找不到 rclone", error)


if __name__ == "__main__":
    unittest.main()
