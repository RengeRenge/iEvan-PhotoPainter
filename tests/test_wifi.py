"""WiFi 配置管理测试：存储、nmcli 输出解析、Web 后台录入/编辑/删除/应用。"""

import importlib.machinery
import importlib.util
import json
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from werkzeug.security import generate_password_hash

from photoframe import wifi as wifi_mod
from photoframe.config import Paths
from photoframe.log import close_logging, setup_logging
from photoframe.storage import Database
from photoframe.web import create_app


def extract_csrf(response) -> str:
    text = response.get_data(as_text=True)
    match = re.search(r'name="csrf_token" value="([^"]+)"', text)
    if not match:
        raise AssertionError("页面中未找到 csrf_token")
    return match.group(1)


class FakeWifiRunner:
    def __init__(
        self,
        scan_output="yes:HUAWEI-AFXBK9:72:WPA2\nno:Home:55:WPA2\nno:Cafe\\:Guest:40:\n",
        ap_active=False,
    ):
        self.calls = []
        self.scan_output = scan_output
        self.ap_active = ap_active

    def __call__(self, cmd, **kwargs):
        self.calls.append(list(cmd))
        if cmd[0] == "nmcli":
            return SimpleNamespace(returncode=0, stdout=self.scan_output, stderr="")
        if cmd[:3] == ["sudo", "-n", "/usr/local/sbin/ievan-wifi"]:
            action = cmd[3] if len(cmd) > 3 else ""
            if action == "status":
                payload = {
                    "mode": "ap" if self.ap_active else "client",
                    "ap_active": self.ap_active,
                    "ap_ssid": "ievan-setup" if self.ap_active else None,
                    "ap_enabled": True,
                    "active_ssid": None if self.ap_active else "HUAWEI-AFXBK9",
                    "last_seen": None,
                }
                return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")
            if action == "apply-ap":
                return SimpleNamespace(
                    returncode=0,
                    stdout="兜底热点设置已保存，将在需要时自动开启",
                    stderr="",
                )
            return SimpleNamespace(
                returncode=0,
                stdout="已应用 1 个 WiFi 配置\n已切换到 WiFi：Home（优先级 20）",
                stderr="",
            )
        return SimpleNamespace(returncode=1, stdout="", stderr="unknown command")


class WifiModuleTest(unittest.TestCase):
    def test_split_terse_and_parse_list(self):
        self.assertEqual(wifi_mod.split_terse(r"a:b\:c:d"), ["a", "b:c", "d"])
        active, available = wifi_mod.parse_wifi_list(
            "yes:Home:80:WPA2\nOther:45:WPA2\nHome:60:WPA2\n:Cafe\\:Guest:30:\n"
        )
        self.assertEqual(active, "Home")
        self.assertEqual(available[0], {"ssid": "Home", "signal": 80, "security": "WPA2"})
        self.assertEqual(available[1]["ssid"], "Cafe:Guest")
        self.assertEqual(available[1]["security"], "开放")

    def test_validation(self):
        self.assertEqual(wifi_mod.validate_ssid(" Home "), "Home")
        with self.assertRaises(ValueError):
            wifi_mod.validate_ssid("")
        with self.assertRaises(ValueError):
            wifi_mod.validate_ssid("x" * 33)
        self.assertEqual(wifi_mod.validate_password(""), "")
        self.assertEqual(wifi_mod.validate_password("12345678"), "12345678")
        with self.assertRaises(ValueError):
            wifi_mod.validate_password("short")
        self.assertEqual(wifi_mod.validate_priority("20"), 20)
        with self.assertRaises(ValueError):
            wifi_mod.validate_priority("1000")
        with self.assertRaises(ValueError):
            wifi_mod.validate_priority("abc")

    def test_write_config_and_apply(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = Paths.from_root(Path(tmp))
            paths.ensure_dirs()
            networks = [
                {
                    "id": 3,
                    "ssid": "Home",
                    "password": "secret12345",
                    "priority": 20,
                    "hidden": 1,
                }
            ]
            target = wifi_mod.write_wifi_config(paths, networks)
            self.assertEqual(target, paths.data_dir / "wifi.json")
            payload = json.loads(target.read_text(encoding="utf-8"))
            self.assertEqual(payload["networks"][0]["ssid"], "Home")
            self.assertEqual(payload["networks"][0]["priority"], 20)
            self.assertTrue(payload["networks"][0]["hidden"])
            self.assertEqual(payload["ap"]["ssid"], "ievan-setup")
            self.assertTrue(payload["ap"]["enabled"])

            runner = FakeWifiRunner()
            with mock.patch("photoframe.wifi.helper_installed", return_value=False):
                ok, message = wifi_mod.apply_wifi_config(paths, networks, runner=runner)
            self.assertFalse(ok)
            self.assertIn("setup_wifi_helper.py", message)
            self.assertEqual(runner.calls, [])

            with mock.patch("photoframe.wifi.helper_installed", return_value=True):
                ok, message = wifi_mod.apply_wifi_config(paths, networks, runner=runner)
            self.assertTrue(ok)
            self.assertIn("已切换到 WiFi", message)
            self.assertEqual(
                runner.calls[-1],
                ["sudo", "-n", "/usr/local/sbin/ievan-wifi", "apply"],
            )

    def test_status_handles_runner_error(self):
        def failing(cmd, **kwargs):
            return SimpleNamespace(returncode=1, stdout="", stderr="WiFi 已禁用")

        status = wifi_mod.get_wifi_status(runner=failing)
        self.assertEqual(status["active_ssid"], None)
        self.assertEqual(status["available"], [])
        self.assertIn("WiFi 已禁用", status["error"])


class WifiWebTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.paths = Paths.from_root(self.tmp)
        self.paths.ensure_dirs()
        self.paths.app_config_file.write_text(
            "rclone_bin: rclone\nsync_timeout: 30\ndisplay_mode: sim\n",
            encoding="utf-8",
        )
        with Database(self.paths.db_path) as db:
            db.set_setting("admin_username", "admin")
            db.set_setting("admin_password_hash", generate_password_hash("secret123"))
        setup_logging(self.paths.log_file)
        self.runner = FakeWifiRunner()
        self.app = create_app(
            self.paths,
            task_executor=lambda fn: fn(),
            wifi_runner=self.runner,
        )
        self.app.config.update(TESTING=True)
        self.client = self.app.test_client()
        token = extract_csrf(self.client.get("/login"))
        resp = self.client.post(
            "/login",
            data={"username": "admin", "password": "secret123", "csrf_token": token},
        )
        self.assertEqual(resp.status_code, 302)

    def tearDown(self):
        close_logging()
        self._tmp.cleanup()

    def test_wifi_page_and_crud(self):
        with mock.patch("photoframe.wifi.helper_installed", return_value=True):
            resp = self.client.get("/wifi")
            self.assertEqual(resp.status_code, 200)
            text = resp.get_data(as_text=True)
            self.assertIn("HUAWEI-AFXBK9", text)
            self.assertIn("Cafe:Guest", text)
            self.assertIn("已就绪", text)
            csrf = extract_csrf(resp)

            # 添加 WiFi
            resp = self.client.post(
                "/wifi/add",
                data={
                    "csrf_token": csrf,
                    "ssid": "Home",
                    "password": "secret12345",
                    "priority": "20",
                    "hidden": "1",
                },
            )
            self.assertEqual(resp.status_code, 302)
            with Database(self.paths.db_path) as db:
                networks = db.list_wifi_networks()
                audits = [a["action"] for a in db.list_audit(20)]
            self.assertEqual(len(networks), 1)
            self.assertEqual(networks[0]["ssid"], "Home")
            self.assertEqual(networks[0]["password"], "secret12345")
            self.assertEqual(networks[0]["priority"], 20)
            self.assertEqual(networks[0]["hidden"], 1)
            self.assertIn("wifi_add", audits)
            self.assertIn(["sudo", "-n", "/usr/local/sbin/ievan-wifi", "apply"], self.runner.calls)
            payload = json.loads((self.paths.data_dir / "wifi.json").read_text(encoding="utf-8"))
            self.assertEqual(payload["networks"][0]["ssid"], "Home")
            # 已录入 WiFi 卡片默认折叠（details/summary），点击展开编辑与删除
            page_text = self.client.get("/wifi").get_data(as_text=True)
            self.assertIn('class="wifi-item"', page_text)
            self.assertIn("<summary>", page_text)
            self.assertIn("优先级 20", page_text)
            # 密码不写日志
            log_text = self.paths.log_file.read_text(encoding="utf-8", errors="replace")
            self.assertNotIn("secret12345", log_text)

            # 重复 SSID 拒绝
            resp = self.client.post(
                "/wifi/add",
                data={"csrf_token": csrf, "ssid": "Home", "password": "", "priority": "5"},
            )
            self.assertEqual(resp.status_code, 302)
            with Database(self.paths.db_path) as db:
                self.assertEqual(len(db.list_wifi_networks()), 1)

            # 非法密码拒绝
            resp = self.client.post(
                "/wifi/add",
                data={"csrf_token": csrf, "ssid": "Bad", "password": "123", "priority": "5"},
            )
            self.assertEqual(resp.status_code, 302)
            with Database(self.paths.db_path) as db:
                self.assertEqual(len(db.list_wifi_networks()), 1)

            network_id = networks[0]["id"]
            # 更新：密码留空保持原密码，优先级与隐藏状态更新
            resp = self.client.post(
                f"/wifi/{network_id}/update",
                data={"csrf_token": csrf, "ssid": "Home", "password": "", "priority": "35"},
            )
            self.assertEqual(resp.status_code, 302)
            with Database(self.paths.db_path) as db:
                updated = db.get_wifi_network(network_id)
            self.assertEqual(updated["password"], "secret12345")
            self.assertEqual(updated["priority"], 35)
            self.assertEqual(updated["hidden"], 0)

            # 更新：修改密码
            resp = self.client.post(
                f"/wifi/{network_id}/update",
                data={
                    "csrf_token": csrf,
                    "ssid": "Home",
                    "password": "newpassword1",
                    "priority": "35",
                },
            )
            self.assertEqual(resp.status_code, 302)
            with Database(self.paths.db_path) as db:
                self.assertEqual(db.get_wifi_network(network_id)["password"], "newpassword1")

            # 删除
            resp = self.client.post(f"/wifi/{network_id}/delete", data={"csrf_token": csrf})
            self.assertEqual(resp.status_code, 302)
            with Database(self.paths.db_path) as db:
                self.assertEqual(db.list_wifi_networks(), [])
            payload = json.loads((self.paths.data_dir / "wifi.json").read_text(encoding="utf-8"))
            self.assertEqual(payload["networks"], [])
            self.assertEqual(payload["ap"]["ssid"], "ievan-setup")
            self.assertEqual(payload["ap"]["idle_minutes"], 1)

    def test_wifi_ap_settings_and_mode(self):
        with mock.patch("photoframe.wifi.helper_installed", return_value=True):
            resp = self.client.get("/wifi")
            self.assertEqual(resp.status_code, 200)
            text = resp.get_data(as_text=True)
            self.assertIn("兜底热点", text)
            self.assertIn("ievan-setup", text)
            csrf = extract_csrf(resp)

            # 保存热点设置：密码留空保持默认
            resp = self.client.post(
                "/wifi/ap",
                data={
                    "csrf_token": csrf,
                    "enabled": "1",
                    "ssid": "ievan-setup",
                    "password": "",
                    "idle_minutes": "15",
                },
            )
            self.assertEqual(resp.status_code, 302)
            payload = json.loads((self.paths.data_dir / "wifi.json").read_text(encoding="utf-8"))
            self.assertTrue(payload["ap"]["enabled"])
            self.assertEqual(payload["ap"]["idle_minutes"], 15)
            self.assertEqual(payload["ap"]["password"], "20260913")
            self.assertIn(
                ["sudo", "-n", "/usr/local/sbin/ievan-wifi", "apply-ap"],
                self.runner.calls,
            )
            with Database(self.paths.db_path) as db:
                audits = [a["action"] for a in db.list_audit(20)]
                state = db.get_state("wifi_ap_last_apply")
            self.assertIn("wifi_ap", audits)
            self.assertTrue(state["ok"])

            # 修改热点密码
            resp = self.client.post(
                "/wifi/ap",
                data={
                    "csrf_token": csrf,
                    "enabled": "1",
                    "ssid": "ievan-setup",
                    "password": "newpass123",
                    "idle_minutes": "10",
                },
            )
            self.assertEqual(resp.status_code, 302)
            payload = json.loads((self.paths.data_dir / "wifi.json").read_text(encoding="utf-8"))
            self.assertEqual(payload["ap"]["password"], "newpass123")

            # 短密码拒绝
            resp = self.client.post(
                "/wifi/ap",
                data={
                    "csrf_token": csrf,
                    "enabled": "1",
                    "ssid": "ievan-setup",
                    "password": "123",
                    "idle_minutes": "10",
                },
            )
            self.assertEqual(resp.status_code, 302)
            payload = json.loads((self.paths.data_dir / "wifi.json").read_text(encoding="utf-8"))
            self.assertEqual(payload["ap"]["password"], "newpass123")

            # 等待时间非法拒绝
            resp = self.client.post(
                "/wifi/ap",
                data={
                    "csrf_token": csrf,
                    "enabled": "1",
                    "ssid": "ievan-setup",
                    "password": "",
                    "idle_minutes": "999",
                },
            )
            self.assertEqual(resp.status_code, 302)
            payload = json.loads((self.paths.data_dir / "wifi.json").read_text(encoding="utf-8"))
            self.assertEqual(payload["ap"]["idle_minutes"], 10)

            # 关闭热点（密码仍保留）
            resp = self.client.post(
                "/wifi/ap",
                data={
                    "csrf_token": csrf,
                    "ssid": "ievan-setup",
                    "password": "",
                    "idle_minutes": "10",
                },
            )
            self.assertEqual(resp.status_code, 302)
            payload = json.loads((self.paths.data_dir / "wifi.json").read_text(encoding="utf-8"))
            self.assertFalse(payload["ap"]["enabled"])
            self.assertEqual(payload["ap"]["password"], "newpass123")
            log_text = self.paths.log_file.read_text(encoding="utf-8", errors="replace")
            self.assertNotIn("newpass123", log_text)

    def test_wifi_ap_active_disables_scan(self):
        self.runner.ap_active = True
        with mock.patch("photoframe.wifi.helper_installed", return_value=True):
            resp = self.client.get("/wifi")
        self.assertEqual(resp.status_code, 200)
        text = resp.get_data(as_text=True)
        self.assertIn("兜底热点模式", text)
        self.assertIn("无法扫描附近 WiFi", text)
        self.assertIn("10.42.0.1:8080", text)
        # 热点模式下不调用 nmcli 扫描
        self.assertFalse(any(call and call[0] == "nmcli" for call in self.runner.calls))

    def test_wifi_without_helper_warns_but_saves(self):
        with mock.patch("photoframe.wifi.helper_installed", return_value=False):
            page = self.client.get("/wifi")
            self.assertEqual(page.status_code, 200)
            self.assertIn("未安装", page.get_data(as_text=True))
            csrf = extract_csrf(page)
            resp = self.client.post(
                "/wifi/add",
                data={"csrf_token": csrf, "ssid": "Home", "password": "secret12345", "priority": "10"},
                follow_redirects=True,
            )
            text = resp.get_data(as_text=True)
        self.assertIn("尚未安装 WiFi 助手", text)
        with Database(self.paths.db_path) as db:
            self.assertEqual(len(db.list_wifi_networks()), 1)
        self.assertTrue((self.paths.data_dir / "wifi.json").is_file())
        self.assertNotIn(["sudo", "-n", "/usr/local/sbin/ievan-wifi", "apply"], self.runner.calls)

    def test_wifi_requires_login(self):
        client = create_app(self.paths).test_client()
        for path in ("/wifi",):
            resp = client.get(path)
            self.assertEqual(resp.status_code, 302)
            self.assertIn("/login", resp.headers["Location"])
        resp = client.post("/wifi/add")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login", resp.headers["Location"])


def load_wifi_helper():
    path = Path(__file__).resolve().parent.parent / "deploy" / "ievan-wifi"
    loader = importlib.machinery.SourceFileLoader("ievan_wifi_helper", str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class WifiHelperAutoTest(unittest.TestCase):
    def setUp(self):
        self.helper = load_wifi_helper()
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.config = self.tmp / "wifi.json"
        self.state = self.tmp / "state.json"
        self.helper.CONFIG_PATH = self.config
        self.helper.STATE_PATH = self.state
        self.config.write_text(
            json.dumps(
                {
                    "networks": [
                        {
                            "id": 1,
                            "ssid": "Home",
                            "password": "secret12345",
                            "priority": 10,
                            "hidden": False,
                        }
                    ],
                    "ap": {
                        "enabled": True,
                        "ssid": "ievan-setup",
                        "password": "20260913",
                        "idle_minutes": 10,
                        "probe_seconds": 180,
                    },
                }
            ),
            encoding="utf-8",
        )
        self.now = 1000
        self.helper.time = SimpleNamespace(time=lambda: self.now)
        self.started = []
        self.stopped = []
        self.hotspot = False
        self.active = None
        self.signals = {}
        self.connect_result = None
        self.helper.hotspot_active = lambda: self.hotspot
        self.helper.active_ssid = lambda: self.active
        self.helper.scan_signals = lambda rescan="auto": self.signals
        self.helper.start_hotspot = lambda ap: (self.started.append(ap["ssid"]) or True, "")
        self.helper.stop_hotspot = lambda: self.stopped.append("stop")
        self.helper.connect_best_configured = (
            lambda networks, rescan="yes", quiet=False: self.connect_result
        )
        self.helper.switch_best = lambda *a, **k: 0

    def tearDown(self):
        self._tmp.cleanup()

    def _state(self):
        return json.loads(self.state.read_text(encoding="utf-8"))

    def test_idle_timeout_starts_hotspot(self):
        self.state.write_text(
            json.dumps({"mode": "client", "last_seen": 0, "last_probe": 0}),
            encoding="utf-8",
        )
        self.assertEqual(self.helper.auto(quiet=True), 0)
        self.assertEqual(self.started, ["ievan-setup"])
        state = self._state()
        self.assertEqual(state["mode"], "ap")
        self.assertEqual(state["last_probe"], self.now)

    def test_default_idle_timeout_starts_hotspot_after_one_minute(self):
        payload = json.loads(self.config.read_text(encoding="utf-8"))
        payload["ap"].pop("idle_minutes", None)
        self.config.write_text(json.dumps(payload), encoding="utf-8")
        self.state.write_text(
            json.dumps({"mode": "client", "last_seen": 0, "last_probe": 0}),
            encoding="utf-8",
        )
        self.now = 59
        self.assertEqual(self.helper.auto(quiet=True), 0)
        self.assertEqual(self.started, [])
        self.now = 61
        self.assertEqual(self.helper.auto(quiet=True), 0)
        self.assertEqual(self.started, ["ievan-setup"])

    def test_not_idle_keeps_client_mode(self):
        self.state.write_text(
            json.dumps({"mode": "client", "last_seen": 500, "last_probe": 0}),
            encoding="utf-8",
        )
        self.now = 1000  # 距上次在线仅 500 秒 < 10 分钟
        self.assertEqual(self.helper.auto(quiet=True), 0)
        self.assertEqual(self.started, [])
        self.assertEqual(self._state()["last_seen"], 500)

    def test_hotspot_probe_recovers_when_wifi_returns(self):
        self.hotspot = True
        self.connect_result = "Home"
        self.state.write_text(
            json.dumps({"mode": "ap", "last_seen": 100, "last_probe": 0}),
            encoding="utf-8",
        )
        self.assertEqual(self.helper.auto(quiet=True), 0)
        self.assertEqual(self.stopped, ["stop"])
        self.assertEqual(self.started, [])
        state = self._state()
        self.assertEqual(state["mode"], "client")
        self.assertEqual(state["last_seen"], self.now)

    def test_hotspot_probe_failure_restarts_hotspot(self):
        self.hotspot = True
        self.connect_result = None
        self.state.write_text(
            json.dumps({"mode": "ap", "last_seen": 100, "last_probe": 0}),
            encoding="utf-8",
        )
        self.assertEqual(self.helper.auto(quiet=True), 0)
        self.assertEqual(self.stopped, ["stop"])
        self.assertEqual(self.started, ["ievan-setup"])
        state = self._state()
        self.assertEqual(state["mode"], "ap")
        self.assertEqual(state["last_probe"], self.now)

    def test_hotspot_probe_not_due_yet(self):
        self.hotspot = True
        self.state.write_text(
            json.dumps({"mode": "ap", "last_seen": 100, "last_probe": 900}),
            encoding="utf-8",
        )
        self.now = 1000
        self.assertEqual(self.helper.auto(quiet=True), 0)
        self.assertEqual(self.stopped, [])
        self.assertEqual(self.started, [])
        self.assertEqual(self._state()["mode"], "ap")

    def test_active_other_wifi_prevents_hotspot(self):
        self.active = "Other"
        self.state.write_text(
            json.dumps({"mode": "client", "last_seen": 0, "last_probe": 0}),
            encoding="utf-8",
        )
        self.now = 100000
        self.assertEqual(self.helper.auto(quiet=True), 0)
        self.assertEqual(self.started, [])
        state = self._state()
        self.assertEqual(state["last_seen"], self.now)
        self.assertEqual(state["mode"], "client")

    def test_legacy_list_config_and_status(self):
        self.config.write_text(
            json.dumps([{"id": 2, "ssid": "Old", "password": "", "priority": 5}]),
            encoding="utf-8",
        )
        networks, ap = self.helper.load_config()
        self.assertEqual(networks[0]["ssid"], "Old")
        self.assertTrue(ap["enabled"])
        self.assertEqual(ap["ssid"], "ievan-setup")
        self.assertEqual(ap["password"], "20260913")
        self.hotspot = True
        status = self.helper.get_status()
        self.assertTrue(status["ap_active"])
        self.assertEqual(status["ap_ssid"], "ievan-setup")
        self.assertEqual(status["mode"], "ap")
        self.hotspot = False
        self.active = "Old"
        status = self.helper.get_status()
        self.assertFalse(status["ap_active"])
        self.assertEqual(status["active_ssid"], "Old")


if __name__ == "__main__":
    unittest.main()
