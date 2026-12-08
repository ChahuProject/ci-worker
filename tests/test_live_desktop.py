"""Unit tests and static security guardrails for live-desktop interactive Windows sessions."""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

SCRIPTS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts"))
WORKFLOWS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".github", "workflows"))
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import live_desktop_bridge  # noqa: E402
import resolve_live_desktop  # noqa: E402


class TestResolveLiveDesktop(unittest.TestCase):
    def test_defaults_and_preset_inheritance(self) -> None:
        cfg = {
            "submodules": "shallow",
            "job": [
                {
                    "id": "windows-check",
                    "runs_on": "windows-latest",
                    "rust_cache": True,
                    "cache_shared_key": "proj-win-check",
                    "sccache": True,
                    "nextest": True,
                    "extra_cache": [{"path": ".ci-cache/win", "key_prefix": "win-v1"}],
                }
            ],
        }
        plan = resolve_live_desktop.resolve_live_desktop_plan(
            cfg,
            repo_hash="abc123def456",
            env_preset="windows-check",
            has_cargo_toml=True,
        )
        self.assertEqual(plan["runs_on"], "windows-latest")
        self.assertTrue(plan["setup_rust"])
        self.assertTrue(plan["enable_lavapipe"])
        self.assertTrue(plan["enable_vdd"])
        self.assertTrue(plan["sccache"])
        self.assertTrue(plan["nextest"])
        self.assertEqual(plan["submodules"], "true")
        self.assertEqual(plan["idle_timeout_minutes"], 10)
        self.assertEqual(plan["max_duration_minutes"], 45)
        self.assertEqual(plan["job_timeout_minutes"], 55)
        self.assertEqual(plan["extra_cache_0_path"], "target/.ci-cache/win")

    def test_rejects_non_windows_runner_and_out_of_range_timeouts(self) -> None:
        with self.assertRaises(ValueError):
            resolve_live_desktop.resolve_live_desktop_plan(
                None,
                repo_hash="abc123",
                runner="ubuntu-24.04",
            )
        with self.assertRaises(ValueError):
            resolve_live_desktop.resolve_live_desktop_plan(
                None,
                repo_hash="abc123",
                idle_timeout_minutes=60,
            )
        with self.assertRaises(ValueError):
            resolve_live_desktop.resolve_live_desktop_plan(
                None,
                repo_hash="abc123",
                max_duration_minutes=120,
            )

    def test_idle_timeout_clamped_to_max_duration(self) -> None:
        plan = resolve_live_desktop.resolve_live_desktop_plan(
            None,
            repo_hash="abc123",
            idle_timeout_minutes=20,
            max_duration_minutes=10,
        )
        self.assertEqual(plan["idle_timeout_minutes"], 10)
        self.assertEqual(plan["max_duration_minutes"], 10)


class TestLiveDesktopBridgeServer(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.token = "test-secret-bearer-token-123"
        self.state = live_desktop_bridge.BridgeState(
            workspace_dir=self.tmp.name,
            bearer_token=self.token,
            idle_timeout_sec=30,
            max_duration_sec=60,
            target_repo="example-org/private-app",
            target_token="ghp_super_secret_should_not_leak",
        )
        self.server = live_desktop_bridge.ThreadingHTTPServer(
            ("127.0.0.1", 0),
            live_desktop_bridge.make_handler(self.state),
        )
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.state.stop_all_apps()
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def _req(self, method: str, path: str, body: dict | None = None, auth: bool = True) -> tuple[int, dict]:
        headers = {}
        if auth:
            headers["Authorization"] = f"Bearer {self.token}"
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=data,
            method=method,
            headers=headers,
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def test_auth_required_and_status_works(self) -> None:
        code, body = self._req("GET", "/status", auth=False)
        self.assertEqual(code, 401)
        self.assertFalse(body["ok"])

        code, body = self._req("GET", "/status", auth=True)
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["workspace_dir"], os.path.abspath(self.tmp.name))

    def test_exec_strips_sensitive_env_vars(self) -> None:
        old_tok = os.environ.get("TARGET_TOKEN")
        os.environ["TARGET_TOKEN"] = "should_never_reach_child"
        try:
            code, body = self._req(
                "POST",
                "/exec",
                body={"cmd": "python3 -c \"import os; print('TOK=' + os.environ.get('TARGET_TOKEN', ''))\""},
            )
            self.assertEqual(code, 200)
            self.assertEqual(body["exit_code"], 0)
            self.assertEqual(body["stdout"].strip(), "TOK=")
        finally:
            if old_tok is None:
                os.environ.pop("TARGET_TOKEN", None)
            else:
                os.environ["TARGET_TOKEN"] = old_tok

    def test_managed_app_lifecycle_and_shutdown(self) -> None:
        code, body = self._req(
            "POST",
            "/app",
            body={
                "action": "start",
                "app_id": "demo",
                "cmd": "python3 -c \"import time; print('HELLO_APP', flush=True); time.sleep(10)\"",
            },
        )
        self.assertEqual(code, 200)
        self.assertTrue(body["app"]["running"])

        time.sleep(0.3)
        code, logs = self._req("POST", "/app", body={"action": "logs", "app_id": "demo"})
        self.assertEqual(code, 200)
        self.assertIn("HELLO_APP", logs["app"]["stdout"])

        code, stopped = self._req("POST", "/app", body={"action": "stop", "app_id": "demo"})
        self.assertEqual(code, 200)
        self.assertFalse(stopped["app"]["running"])

        code, shut = self._req("POST", "/shutdown", body={})
        self.assertEqual(code, 200)
        self.assertTrue(self.state.shutdown_event.wait(timeout=3))
        self.assertEqual(self.state.shutdown_reason, "client_requested")



    def test_uia_and_burst_shot_routes(self) -> None:
        from unittest import mock

        with mock.patch.object(
            live_desktop_bridge,
            "win_uia_tree",
            return_value={"ok": True, "hwnd": 123, "count": 1, "truncated": False, "nodes": [{"name": "Save"}]},
        ):
            code, body = self._req("GET", "/uia?hwnd=123&max_depth=4")
            self.assertEqual(code, 200)
            self.assertEqual(body["count"], 1)
            self.assertEqual(body["nodes"][0]["name"], "Save")

        fake_frames = [b"PNG1", b"PNG1", b"PNG2"]
        with mock.patch.object(live_desktop_bridge, "win_capture_screenshot", side_effect=fake_frames):
            code, body = self._req("POST", "/burst-shot", body={"mode": "display2", "count": 3, "interval_ms": 50})
            self.assertEqual(code, 200)
            self.assertEqual(body["count"], 3)
            self.assertTrue(body["frames"][0]["changed_from_prev"])
            self.assertFalse(body["frames"][1]["changed_from_prev"])
            self.assertTrue(body["frames"][2]["changed_from_prev"])


class TestLiveDesktopWorkflowGuardrails(unittest.TestCase):
    def test_static_security_guardrails(self) -> None:
        wf_path = os.path.join(WORKFLOWS_DIR, "live-desktop.yml")
        with open(wf_path, encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn("permissions: {}", text)
        self.assertIn("PYTHONUTF8: '1'", text)
        self.assertIn("sanitize_git_config", text)
        self.assertIn("setup_win_desktop.ps1", text)
        self.assertIn("live_desktop_bridge.py", text)
        self.assertNotIn("upload-artifact", text)
        self.assertNotIn("report_status.py", text)
        self.assertNotIn("pull_request:", text)


if __name__ == "__main__":
    unittest.main()
