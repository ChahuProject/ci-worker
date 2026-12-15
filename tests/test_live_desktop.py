"""Unit tests and static security guardrails for cross-platform Warm DevBox Pool & live-desktop sessions."""
import base64
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

SCRIPTS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts"))
WORKFLOWS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".github", "workflows"))
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import live_desktop_bridge  # noqa: E402
import resolve_live_desktop  # noqa: E402


def _init_git_repo(path: str) -> None:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    subprocess.run(["git", "init", "-b", "main"], cwd=path, env=env, check=True, capture_output=True)
    with open(os.path.join(path, "hello.txt"), "w", encoding="utf-8") as fh:
        fh.write("line1\nline2\n")
    with open(os.path.join(path, ".gitignore"), "w", encoding="utf-8") as fh:
        fh.write("target/\n")
    subprocess.run(["git", "add", "."], cwd=path, env=env, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=path, env=env, check=True, capture_output=True)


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
        self.assertEqual(plan["os_mode"], "windows")
        self.assertEqual(plan["runs_on"], "windows-latest")
        self.assertTrue(plan["enable_desktop"])
        self.assertTrue(plan["setup_rust"])
        self.assertTrue(plan["cargo_incremental"])
        self.assertTrue(plan["sccache"])  # layered sccache coexists with CARGO_INCREMENTAL=1
        self.assertTrue(plan["enable_lavapipe"])
        self.assertTrue(plan["enable_vdd"])
        self.assertTrue(plan["nextest"])
        self.assertEqual(plan["submodules"], "true")
        self.assertEqual(plan["idle_timeout_minutes"], 45)
        self.assertEqual(plan["max_duration_minutes"], 330)
        self.assertEqual(plan["job_timeout_minutes"], 345)
        self.assertEqual(plan["extra_cache_0_path"], "target/.ci-cache/win")

    def test_linux_headless_and_desktop_modes(self) -> None:
        headless = resolve_live_desktop.resolve_live_desktop_plan(
            None,
            repo_hash="abc123",
            os_mode="linux",
            has_cargo_toml=True,
        )
        self.assertEqual(headless["os_mode"], "linux")
        self.assertEqual(headless["runs_on"], "ubuntu-24.04")
        self.assertFalse(headless["enable_desktop"])
        self.assertFalse(headless["enable_lavapipe"])
        self.assertFalse(headless["enable_vdd"])
        self.assertTrue(headless["cargo_incremental"])

        desktop = resolve_live_desktop.resolve_live_desktop_plan(
            None,
            repo_hash="abc123",
            os_mode="linux",
            enable_desktop=True,
            has_cargo_toml=True,
        )
        self.assertEqual(desktop["os_mode"], "linux")
        self.assertTrue(desktop["enable_desktop"])
        self.assertTrue(desktop["enable_lavapipe"])
        self.assertFalse(desktop["enable_vdd"])

    def test_rejects_unsupported_runner_conflicts_and_out_of_range_timeouts(self) -> None:
        with self.assertRaises(ValueError):
            resolve_live_desktop.resolve_live_desktop_plan(
                None,
                repo_hash="abc123",
                runner="macos-15",
            )
        with self.assertRaises(ValueError):
            resolve_live_desktop.resolve_live_desktop_plan(
                None,
                repo_hash="abc123",
                os_mode="windows",
                runner="ubuntu-22.04",
            )
        with self.assertRaises(ValueError):
            resolve_live_desktop.resolve_live_desktop_plan(
                None,
                repo_hash="abc123",
                idle_timeout_minutes=240,
            )
        with self.assertRaises(ValueError):
            resolve_live_desktop.resolve_live_desktop_plan(
                None,
                repo_hash="abc123",
                max_duration_minutes=400,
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

    def test_idle_timeout_enforces_warm_pool_floor(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            plan = resolve_live_desktop.resolve_live_desktop_plan(
                None,
                repo_hash="abc123",
                idle_timeout_minutes=5,
                max_duration_minutes=330,
            )
        self.assertEqual(plan["idle_timeout_minutes"], resolve_live_desktop.MIN_IDLE_TIMEOUT_MINUTES)
        self.assertIn("::warning::idle_timeout_minutes=5 is below warm-pool floor", buf.getvalue())

    def test_startup_cmd_rejects_any_non_empty_command(self) -> None:
        for bad_cmd in (
            "cargo clippy --bin dunting --tests -- -D warnings",
            "sudo apt-get install -y pkg-config && cargo nextest run --bin dunting",
            "cargo +nightly test --workspace",
            "cargo build -p chahu-ui --features dev-tools",
            "sudo apt-get update -qq && sudo apt-get install -y -qq libasound2-dev pkg-config",
            "just test",
            "pytest tests/",
        ):
            with self.assertRaises(ValueError, msg=f"should reject: {bad_cmd}"):
                resolve_live_desktop.resolve_live_desktop_plan(
                    None,
                    repo_hash="abc123",
                    startup_cmd=bad_cmd,
                )
        plan = resolve_live_desktop.resolve_live_desktop_plan(
            None,
            repo_hash="abc123",
            startup_cmd="",
        )
        self.assertEqual(plan["idle_timeout_minutes"], 45)


class TestLiveDesktopBridgeServer(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        _init_git_repo(self.tmp.name)
        self.token = "test-secret-bearer-token-123"
        self.metadata_updates: list[dict] = []
        self.state = live_desktop_bridge.BridgeState(
            workspace_dir=self.tmp.name,
            bearer_token=self.token,
            idle_timeout_sec=30,
            max_duration_sec=60,
            target_repo="example-org/sample-repo",
            target_token="ghp_super_secret_should_not_leak",
            os_mode="linux",
            enable_desktop=True,
            runner_label="ubuntu-24.04",
            run_id="999",
            on_metadata_change=lambda meta: self.metadata_updates.append(meta),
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
            with urllib.request.urlopen(req, timeout=15) as resp:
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
        self.assertEqual(body["pool_state"], "idle")
        self.assertEqual(body["capabilities"]["os"], "linux")
        self.assertTrue(body["cargo_incremental"])

    def test_exec_strips_sensitive_env_and_enforces_incremental(self) -> None:
        old_env = {
            k: os.environ.get(k)
            for k in (
                "TARGET_TOKEN",
                "ACTIONS_RUNTIME_TOKEN",
                "ACTIONS_CACHE_URL",
                "SCCACHE_GHA_ENABLED",
                "RUSTC_WRAPPER",
                "SCCACHE_SERVER_PORT",
                "CARGO_INCREMENTAL",
            )
        }
        os.environ["TARGET_TOKEN"] = "should_never_reach_child"
        os.environ["ACTIONS_RUNTIME_TOKEN"] = "rt_secret"
        os.environ["ACTIONS_CACHE_URL"] = "https://cache.example.invalid"
        os.environ["SCCACHE_GHA_ENABLED"] = "true"
        os.environ["RUSTC_WRAPPER"] = "sccache"
        os.environ["SCCACHE_SERVER_PORT"] = "4226"
        os.environ["CARGO_INCREMENTAL"] = "0"
        try:
            code, body = self._req(
                "POST",
                "/exec",
                body={
                    "cmd": (
                        "python3 -c \"import os; print("
                        "'TOK=' + os.environ.get('TARGET_TOKEN', '') + '|' + "
                        "'RT=' + os.environ.get('ACTIONS_RUNTIME_TOKEN', '') + '|' + "
                        "'GHA=' + os.environ.get('SCCACHE_GHA_ENABLED', '') + '|' + "
                        "'INC=' + os.environ.get('CARGO_INCREMENTAL', '') + '|' + "
                        "'WRAP=' + os.environ.get('RUSTC_WRAPPER', '') + '|' + "
                        "'PORT=' + os.environ.get('SCCACHE_SERVER_PORT', ''))\""
                    )
                },
            )
            self.assertEqual(code, 200)
            self.assertEqual(body["exit_code"], 0)
            self.assertEqual(body["stdout"].strip(), "TOK=|RT=|GHA=|INC=1|WRAP=sccache|PORT=4226")
        finally:
            for k, old in old_env.items():
                if old is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = old

    def test_exec_timeout_kill_and_output_pagination(self) -> None:
        # 1. Timeout handling
        code, body = self._req("POST", "/exec", body={"cmd": "sleep 5", "timeout_sec": 1})
        self.assertEqual(code, 200)
        self.assertTrue(body["timed_out"])
        self.assertEqual(body["exit_code"], -1)

        # 2. Output truncation & pagination
        code, body = self._req(
            "POST",
            "/exec",
            body={
                "cmd": "python3 -c \"print('A' * 200 + 'B' * 200, end='')\"",
                "max_bytes": 100,
                "offset": 0,
            },
        )
        self.assertEqual(code, 200)
        self.assertTrue(body["stdout_truncated"])
        self.assertEqual(body["stdout_total_chars"], 400)
        self.assertEqual(body["stdout"], "A" * 100)
        exec_id = body["exec_id"]

        code, page = self._req("GET", f"/exec/output?exec_id={exec_id}&stream=stdout&offset=200&limit=150")
        self.assertEqual(code, 200)
        self.assertEqual(page["data"], "B" * 150)
        self.assertTrue(page["has_more"])
        self.assertEqual(page["next_offset"], 350)

        # 3. Kill active exec
        result_holder: dict = {}

        def _run_slow() -> None:
            result_holder["res"] = self._req("POST", "/exec", body={"cmd": "sleep 30", "exec_id": "slow-1", "timeout_sec": 30})

        t = threading.Thread(target=_run_slow, daemon=True)
        t.start()
        deadline = time.time() + 3
        while "slow-1" not in self.state.active_execs and time.time() < deadline:
            time.sleep(0.05)
        kcode, kbody = self._req("POST", "/exec/kill", body={"exec_id": "slow-1"})
        self.assertEqual(kcode, 200)
        self.assertEqual(kbody["killed"], ["slow-1"])
        t.join(timeout=5)
        self.assertIn("res", result_holder)

    def test_sync_apply_patch_and_merge_main_cleanliness(self) -> None:
        patch = (
            "--- a/hello.txt\n"
            "+++ b/hello.txt\n"
            "@@ -1,2 +1,2 @@\n"
            " line1\n"
            "-line2\n"
            "+line2-patched\n"
        )
        code, body = self._req("POST", "/sync", body={"action": "apply_patch", "patch": patch})
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        with open(os.path.join(self.tmp.name, "hello.txt"), encoding="utf-8") as fh:
            self.assertIn("line2-patched", fh.read())

        # merge_main must reject dirty working tree
        code, err = self._req("POST", "/sync", body={"action": "merge_main", "base_ref": "main", "fetch": False})
        self.assertEqual(code, 400)
        self.assertIn("not clean", err["error"])

        # Commit change on feature branch and merge local main cleanly
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
        subprocess.run(["git", "checkout", "-b", "feat/demo"], cwd=self.tmp.name, env=env, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-am", "patch hello"], cwd=self.tmp.name, env=env, check=True, capture_output=True)
        code, res = self._req("POST", "/sync", body={"action": "merge_main", "base_ref": "main", "fetch": False})
        self.assertEqual(code, 200)
        self.assertTrue(res["ok"])
        self.assertTrue(res["clean"])

    def test_fs_read_write_artifact_and_boundary_guard(self) -> None:
        code, res = self._req("POST", "/fs", body={"action": "write", "path": "logs/out.txt", "content": "hello-fs"})
        self.assertEqual(code, 200)
        self.assertEqual(res["bytes_written"], 8)

        code, res = self._req("POST", "/fs", body={"action": "read", "path": "logs/out.txt"})
        self.assertEqual(code, 200)
        self.assertEqual(res["content"], "hello-fs")

        code, art = self._req("POST", "/fs", body={"action": "artifact", "path": "logs/out.txt"})
        self.assertEqual(code, 200)
        self.assertEqual(base64.b64decode(art["content_b64"]), b"hello-fs")
        self.assertEqual(len(art["sha256"]), 64)

        # Path traversal must be rejected
        code, err = self._req("POST", "/fs", body={"action": "read", "path": "../../etc/passwd"})
        self.assertEqual(code, 400)
        self.assertFalse(err["ok"])

        # Protected target/ deletion must be rejected
        code, err = self._req("POST", "/fs", body={"action": "delete", "path": "target/cache.bin"})
        self.assertEqual(code, 400)

    def test_pool_concurrent_acquire_release_preserves_target_and_expiry_reclaim(self) -> None:
        # 1. Pool list shows idle worker
        code, plist = self._req("GET", "/pool/list")
        self.assertEqual(code, 200)
        self.assertEqual(plist["workers"][0]["pool_state"], "idle")

        # 2. Concurrent acquire race: 8 agents race for the same idle worker -> strictly 1 wins
        results: list[tuple[int, dict]] = []
        lock = threading.Lock()
        barrier = threading.Barrier(8)

        def _race(idx: int) -> None:
            barrier.wait()
            r = self._req("POST", "/pool/acquire", body={"owner": f"agent-{idx}", "lease_ttl_sec": 60})
            with lock:
                results.append(r)

        threads = [threading.Thread(target=_race, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        winners = [r for r in results if r[0] == 200]
        losers = [r for r in results if r[0] == 409]
        self.assertEqual(len(winners), 1)
        self.assertEqual(len(losers), 7)
        winner_owner = winners[0][1]["lease_owner"]

        # 3. Dirty source + untracked file + warm target/ artifact
        with open(os.path.join(self.tmp.name, "hello.txt"), "w", encoding="utf-8") as fh:
            fh.write("dirty modification\n")
        with open(os.path.join(self.tmp.name, "untracked.tmp"), "w", encoding="utf-8") as fh:
            fh.write("junk")
        os.makedirs(os.path.join(self.tmp.name, "target", "debug"), exist_ok=True)
        warm_artifact = os.path.join(self.tmp.name, "target", "debug", "libwarm.rlib")
        with open(warm_artifact, "wb") as fh:
            fh.write(b"WARM_INCREMENTAL_DATA")

        # Release cleans source & untracked files while preserving target/
        code, rel = self._req("POST", "/pool/release", body={"owner": winner_owner})
        self.assertEqual(code, 200)
        self.assertEqual(rel["pool_state"], "idle")
        self.assertTrue(rel["cleaned"])
        self.assertTrue(rel["target_preserved"])
        with open(os.path.join(self.tmp.name, "hello.txt"), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "line1\nline2\n")
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "untracked.tmp")))
        self.assertTrue(os.path.exists(warm_artifact))

        # 4. Expired lease auto-reclaim
        code, acq = self._req("POST", "/pool/acquire", body={"owner": "agent-stale", "lease_ttl_sec": 5})
        self.assertEqual(code, 200)
        with self.state.lock:
            self.state.lease_expires_at = int(time.time()) - 1
        # Another agent can now acquire after automatic reclaim
        code, acq2 = self._req("POST", "/pool/acquire", body={"owner": "agent-fresh", "lease_ttl_sec": 60})
        self.assertEqual(code, 200)
        self.assertEqual(acq2["lease_owner"], "agent-fresh")

        # 5. set-idle-timeout
        code, idle_res = self._req("POST", "/pool/set-idle-timeout", body={"idle_timeout_minutes": 25})
        self.assertEqual(code, 200)
        self.assertEqual(idle_res["idle_timeout_sec"], 1500)
        self.assertGreaterEqual(len(self.metadata_updates), 3)

    def test_watchdog_pauses_idle_during_exec_and_drains_on_max_duration(self) -> None:
        # Short idle (1s) and short max_duration (2s) state
        wstate = live_desktop_bridge.BridgeState(
            workspace_dir=self.tmp.name,
            bearer_token="tok",
            idle_timeout_sec=1,
            max_duration_sec=10,
            os_mode="linux",
            enable_desktop=False,
        )
        live_desktop_bridge.start_watchdog(wstate, check_interval=0.1)
        # Run a 1.5s exec (> 1s idle timeout): watchdog must NOT shut down during active exec
        res = wstate.run_exec({"cmd": "sleep 1.5", "timeout_sec": 5})
        self.assertEqual(res["exit_code"], 0)
        self.assertFalse(wstate.shutdown_event.is_set())
        # After exec completes and 1.2s of real idle passes, watchdog shuts down
        self.assertTrue(wstate.shutdown_event.wait(timeout=2.5))
        self.assertIn("idle_timeout", wstate.shutdown_reason)

        # Draining on max_duration_reached
        dstate = live_desktop_bridge.BridgeState(
            workspace_dir=self.tmp.name,
            bearer_token="tok",
            idle_timeout_sec=30,
            max_duration_sec=1,
            os_mode="linux",
            enable_desktop=False,
            drain_grace_sec=5,
        )
        live_desktop_bridge.start_watchdog(dstate, check_interval=0.1)
        # Start a 1.4s command so max_duration triggers mid-exec -> enters draining, waits for exec to finish
        res2 = dstate.run_exec({"cmd": "sleep 1.4", "timeout_sec": 5})
        self.assertEqual(res2["exit_code"], 0)
        self.assertTrue(res2["max_duration_reached"])
        self.assertEqual(res2["pool_state"], "draining")
        self.assertTrue(dstate.shutdown_event.wait(timeout=2.0))
        self.assertEqual(dstate.shutdown_reason, "max_duration_reached")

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

    def test_uia_burst_shot_and_unified_desktop_routes(self) -> None:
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
        with mock.patch.object(live_desktop_bridge, "desktop_capture_screenshot", side_effect=fake_frames):
            code, body = self._req("POST", "/burst-shot", body={"mode": "display2", "count": 3, "interval_ms": 50})
            self.assertEqual(code, 200)
            self.assertEqual(body["count"], 3)
            self.assertTrue(body["frames"][0]["changed_from_prev"])
            self.assertFalse(body["frames"][1]["changed_from_prev"])
            self.assertTrue(body["frames"][2]["changed_from_prev"])

        # Unified /desktop endpoint
        with mock.patch.object(live_desktop_bridge, "desktop_capture_screenshot", return_value=b"\x89PNGFAKE"):
            code, body = self._req("POST", "/desktop", body={"action": "screenshot"})
            self.assertEqual(code, 200)
            self.assertEqual(base64.b64decode(body["png_b64"]), b"\x89PNGFAKE")

        with mock.patch.object(
            live_desktop_bridge,
            "desktop_window_action",
            return_value={"ok": True, "windows": [{"hwnd": 42, "title": "Demo App", "foreground": True}]},
        ):
            code, body = self._req("POST", "/desktop", body={"action": "windows"})
            self.assertEqual(code, 200)
            self.assertEqual(body["windows"][0]["title"], "Demo App")

        with mock.patch.object(live_desktop_bridge, "desktop_input_action", return_value={"ok": True, "action": "drag"}):
            code, body = self._req(
                "POST", "/desktop", body={"action": "drag", "x": 10, "y": 20, "to_x": 100, "to_y": 200}
            )
            self.assertEqual(code, 200)
            self.assertEqual(body["action"], "drag")

        # When desktop is disabled, /desktop and /screenshot return 400
        self.state.enable_desktop = False
        code, err = self._req("POST", "/desktop", body={"action": "screenshot"})
        self.assertEqual(code, 400)
        self.assertIn("disabled", err["error"])

    def test_linux_desktop_backend_parsers_and_commands(self) -> None:
        wmctrl_sample = "0x01200003  0 4321  100  200  800  600  runner Demo Window Title\n"
        with mock.patch("shutil.which", side_effect=lambda name: f"/usr/bin/{name}"), mock.patch.object(
            live_desktop_bridge,
            "_run_x11_cmd",
            side_effect=[(0, wmctrl_sample, ""), (0, str(0x01200003), "")],
        ):
            res = live_desktop_bridge.linux_window_action({"action": "list"})
            self.assertTrue(res["ok"])
            self.assertEqual(len(res["windows"]), 1)
            win = res["windows"][0]
            self.assertEqual(win["hwnd"], 0x01200003)
            self.assertEqual(win["pid"], 4321)
            self.assertEqual(win["title"], "Demo Window Title")
            self.assertTrue(win["foreground"])
            self.assertEqual(win["rect"], [100, 200, 900, 800])

        captured_argv: list[list[str]] = []

        def _fake_x11(argv: list[str], timeout: int = 20):
            captured_argv.append(argv)
            return (0, "", "")

        with mock.patch("shutil.which", return_value="/usr/bin/xdotool"), mock.patch.object(
            live_desktop_bridge, "_run_x11_cmd", side_effect=_fake_x11
        ):
            live_desktop_bridge.linux_input_action({"action": "drag", "x": 10, "y": 20, "to_x": 300, "to_y": 400})
            live_desktop_bridge.linux_input_action({"action": "keys", "keys": "hello"})
            self.assertIn("mousedown", captured_argv[0])
            self.assertIn("300", captured_argv[0])
            self.assertIn("type", captured_argv[1])


class TestLiveDesktopWorkflowGuardrails(unittest.TestCase):
    def test_static_security_guardrails(self) -> None:
        wf_path = os.path.join(WORKFLOWS_DIR, "live-desktop.yml")
        with open(wf_path, encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn("permissions: {}", text)
        self.assertIn("PYTHONUTF8: '1'", text)
        self.assertIn("CARGO_INCREMENTAL: 1", text)
        self.assertIn("sanitize_git_config", text)
        self.assertIn("setup_win_desktop.ps1", text)
        self.assertIn("setup_linux_desktop.sh", text)
        self.assertIn("live_desktop_bridge.py", text)
        self.assertIn("actions/cache/save@v6", text)
        self.assertIn("if: always()", text)
        self.assertIn("hashFiles('target/Cargo.lock')", text)
        self.assertNotIn("upload-artifact", text)
        self.assertNotIn("report_status.py", text)
        self.assertNotIn("pull_request:", text)
        self.assertNotIn("startup_cmd:", text)
        self.assertNotIn("  STARTUP_CMD:", text)
        self.assertNotIn("Optional one-time startup command", text)
        self.assertIn("--cleanup-only", text)

    def test_client_cloudflared_falls_back_to_github_relay_on_network_error(self) -> None:
        import urllib.error
        import live_desktop_client

        handshake = {
            "run_id": "9999",
            "transport": "cloudflared",
            "relay_fallback": True,
            "url": "https://unreachable.trycloudflare.com",
            "token": "secret",
            "release_id": 123,
            "upload_base": "https://uploads.github.com/repos/o/r/releases/123/assets",
        }
        uploaded: list[str] = []

        def fake_gh_json(method: str, url: str, token: str, **kwargs):
            if method == "POST":
                uploaded.append(url)
                return {"id": 1}
            return {}

        def fake_cond(method: str, url: str, token: str, etag=None):
            # Extract req_id from the uploaded cmd asset name
            cmd_name = uploaded[0].split("name=")[-1]
            req_id = cmd_name[len("cmd-9999-"):-len(".json")]
            return 200, [{"id": 77, "name": f"resp-9999-{req_id}.json", "url": "https://api.github.com/asset/77"}], '"e1"'

        class _FakeResp:
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def read(self):
                return b'{"ok": true, "via": "relay"}'

        class _FakeOpener:
            def open(self, req, timeout=60):
                return _FakeResp()

        with mock.patch("urllib.request.urlopen", side_effect=urllib.error.URLError("DNS fail")),              mock.patch.object(live_desktop_client, "_gh_json", side_effect=fake_gh_json),              mock.patch.object(live_desktop_client, "_gh_json_conditional", side_effect=fake_cond),              mock.patch("urllib.request.build_opener", return_value=_FakeOpener()),              mock.patch("time.sleep"):
            raw, ct = live_desktop_client.call_bridge(
                handshake, "GET", "/status", repo="o/r", gh_token="tok", timeout=10
            )
            self.assertEqual(ct, "application/json")
            self.assertEqual(json.loads(raw.decode("utf-8"))["via"], "relay")

    def test_client_cloudflared_falls_back_on_http_403_proxy_block_but_keeps_bridge_json_errors(self) -> None:
        import io
        import urllib.error
        import live_desktop_client

        handshake = {
            "run_id": "9999",
            "transport": "cloudflared",
            "relay_fallback": True,
            "url": "https://blocked.trycloudflare.com",
            "token": "secret",
            "release_id": 123,
            "upload_base": "https://uploads.github.com/repos/o/r/releases/123/assets",
        }
        uploaded: list[str] = []

        def fake_gh_json(method: str, url: str, token: str, **kwargs):
            if method == "POST":
                uploaded.append(url)
                return {"id": 1}
            return {}

        def fake_cond(method: str, url: str, token: str, etag=None):
            cmd_name = uploaded[0].split("name=")[-1]
            req_id = cmd_name[len("cmd-9999-"):-len(".json")]
            return 200, [{"id": 78, "name": f"resp-9999-{req_id}.json", "url": "https://api.github.com/asset/78"}], '"e2"'

        class _FakeResp:
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def read(self):
                return b'{"ok": true, "via": "relay-after-403"}'

        class _FakeOpener:
            def open(self, req, timeout=60):
                return _FakeResp()

        proxy_403 = urllib.error.HTTPError(
            "https://blocked.trycloudflare.com/status",
            403,
            "Forbidden",
            {},
            io.BytesIO(b"Your request was blocked."),
        )
        with mock.patch("urllib.request.urlopen", side_effect=proxy_403),              mock.patch.object(live_desktop_client, "_gh_json", side_effect=fake_gh_json),              mock.patch.object(live_desktop_client, "_gh_json_conditional", side_effect=fake_cond),              mock.patch("urllib.request.build_opener", return_value=_FakeOpener()),              mock.patch("time.sleep"):
            raw, ct = live_desktop_client.call_bridge(
                handshake, "GET", "/status", repo="o/r", gh_token="tok", timeout=10
            )
            self.assertEqual(ct, "application/json")
            self.assertEqual(json.loads(raw.decode("utf-8"))["via"], "relay-after-403")

        # Real bridge JSON error (e.g. 409 conflict) must NOT fall back to relay
        bridge_409 = urllib.error.HTTPError(
            "https://blocked.trycloudflare.com/pool/acquire",
            409,
            "Conflict",
            {},
            io.BytesIO(b'{"ok": false, "error": "already leased"}'),
        )
        with mock.patch("urllib.request.urlopen", side_effect=bridge_409),              mock.patch.object(live_desktop_client, "_gh_json") as mock_gh:
            raw, ct = live_desktop_client.call_bridge(
                handshake, "POST", "/pool/acquire", repo="o/r", gh_token="tok", payload={"owner": "a"}, timeout=10
            )
            self.assertEqual(ct, "application/json")
            self.assertEqual(json.loads(raw.decode("utf-8"))["error"], "already leased")
            mock_gh.assert_not_called()

    def test_bridge_cleanup_only_flag_cleans_without_starting_server(self) -> None:
        with mock.patch.dict(
            os.environ,
            {"TARGET_REPO": "o/r", "TARGET_TOKEN": "tok", "GITHUB_RUN_ID": "4242"},
            clear=False,
        ), mock.patch.object(live_desktop_bridge, "cleanup_run_assets") as mock_clean,              mock.patch.object(live_desktop_bridge, "ThreadingHTTPServer") as mock_srv:
            rc = live_desktop_bridge.main(["--cleanup-only"])
            self.assertEqual(rc, 0)
            mock_clean.assert_called_once_with("o/r", "tok", "4242")
            mock_srv.assert_not_called()

    def test_setup_linux_desktop_script_syntax_and_components(self) -> None:
        script_path = os.path.join(SCRIPTS_DIR, "setup_linux_desktop.sh")
        self.assertTrue(os.path.isfile(script_path))
        with open(script_path, encoding="utf-8") as fh:
            text = fh.read()
        for token in ("Xvfb", "openbox", "mesa-vulkan-drivers", "xdotool", "wmctrl", "scrot", "wayland"):
            self.assertIn(token, text)
        rc = subprocess.run(["bash", "-n", script_path], capture_output=True, text=True)
        self.assertEqual(rc.returncode, 0, rc.stderr)



    def test_sanitized_env_defaults_zero_debuginfo_for_dev_and_test(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            env = live_desktop_bridge.build_sanitized_env(enforce_incremental=True)
        self.assertEqual(env["CARGO_PROFILE_DEV_DEBUG"], "0")
        self.assertEqual(env["CARGO_PROFILE_TEST_DEBUG"], "0")
        self.assertEqual(env["CARGO_INCREMENTAL"], "1")

    @unittest.skipIf(sys.platform == "win32", "Linux /proc oom_score_adj isolation only")
    def test_linux_exec_child_raises_oom_score_adj(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = live_desktop_bridge.BridgeState(
                workspace_dir=tmp,
                bearer_token="tok",
                idle_timeout_sec=60,
                max_duration_sec=300,
                target_repo="o/r",
                target_token="t",
            )
            res = state.run_exec({"cmd": "cat /proc/self/oom_score_adj", "timeout_sec": 10})
            self.assertTrue(res["ok"])
            self.assertEqual(res["exit_code"], 0)
            self.assertGreaterEqual(int(res["stdout"].strip()), 500)

    def test_github_relay_loop_dispatches_commands_concurrently(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = live_desktop_bridge.BridgeState(
                workspace_dir=tmp,
                bearer_token="tok-relay",
                idle_timeout_sec=60,
                max_duration_sec=300,
                target_repo="o/r",
                target_token="t",
            )
            srv = live_desktop_bridge.ThreadingHTTPServer(
                ("127.0.0.1", 0), live_desktop_bridge.make_handler(state)
            )
            port = srv.server_address[1]
            t_srv = threading.Thread(target=srv.serve_forever, daemon=True)
            t_srv.start()

            completion_order: list[str] = []
            order_lock = threading.Lock()
            both_done = threading.Event()

            pending_assets = [
                {"id": 101, "name": "cmd-999-slow.json", "url": "https://example.invalid/slow", "created_at": "2026-01-01T00:00:01Z"},
                {"id": 102, "name": "cmd-999-fast.json", "url": "https://example.invalid/fast", "created_at": "2026-01-01T00:00:02Z"},
            ]
            cmd_bodies = {
                "https://example.invalid/slow": json.dumps({
                    "method": "POST",
                    "path": "/exec",
                    "payload": {"cmd": "python3 -c 'import time; time.sleep(1.2); print(42)'", "timeout_sec": 10},
                    "timeout": 15,
                }).encode("utf-8"),
                "https://example.invalid/fast": json.dumps({
                    "method": "GET",
                    "path": "/status",
                    "payload": None,
                    "timeout": 10,
                }).encode("utf-8"),
            }

            def fake_cond(_m, _u, _t, *, etag=None, timeout=20):
                batch = list(pending_assets)
                pending_assets.clear()
                return (200 if batch else 304), batch, "etag-1", {}

            def fake_dl(url, _t, timeout=30):
                return cmd_bodies[url]

            def fake_upload(_base, _t, name, _data, content_type="application/json"):
                with order_lock:
                    completion_order.append(name)
                    if len(completion_order) >= 2:
                        both_done.set()
                        state.request_shutdown("test_done")
                return 1

            try:
                with mock.patch.object(
                    live_desktop_bridge,
                    "ensure_session_draft_release",
                    return_value={"id": 1, "upload_url": "https://uploads.example.invalid/r{?name}"},
                ), mock.patch.object(
                    live_desktop_bridge, "_gh_api_conditional", side_effect=fake_cond
                ), mock.patch.object(
                    live_desktop_bridge, "download_release_asset_bytes", side_effect=fake_dl
                ), mock.patch.object(
                    live_desktop_bridge, "delete_handshake_asset"
                ), mock.patch.object(
                    live_desktop_bridge, "upload_release_asset_bytes", side_effect=fake_upload
                ):
                    t_loop = threading.Thread(
                        target=live_desktop_bridge.run_github_relay_loop,
                        args=(state,),
                        kwargs={
                            "repo": "o/r",
                            "token": "tok",
                            "run_id": "999",
                            "local_port": port,
                            "bearer": "tok-relay",
                            "poll_interval": 0.05,
                        },
                        daemon=True,
                    )
                    t_loop.start()
                    self.assertTrue(both_done.wait(timeout=8), f"Timed out waiting for concurrent responses: {completion_order}")
                    t_loop.join(timeout=3)
            finally:
                state.request_shutdown("cleanup")
                srv.shutdown()
                srv.server_close()

            self.assertEqual(completion_order[0], "resp-999-fast.json")
            self.assertEqual(completion_order[1], "resp-999-slow.json")

    def test_prune_stale_session_assets_removes_completed_runs_only(self) -> None:
        fake_assets = [
            {"id": 1, "name": "session-111.json"},
            {"id": 2, "name": "cmd-111-abc.json"},
            {"id": 3, "name": "resp-111-abc.json"},
            {"id": 4, "name": "session-222.json"},
            {"id": 5, "name": "session-333.json"},
        ]
        deleted: list[int] = []

        def fake_gh_api(method, url, token, **kwargs):
            if "/releases/9/assets" in url:
                return fake_assets
            if url.endswith("/actions/runs/111"):
                return {"id": 111, "status": "completed"}
            if url.endswith("/actions/runs/222"):
                return {"id": 222, "status": "in_progress"}
            raise AssertionError(f"Unexpected URL: {url}")

        with mock.patch.object(
            live_desktop_bridge, "ensure_session_draft_release", return_value={"id": 9}
        ), mock.patch.object(
            live_desktop_bridge, "_gh_api", side_effect=fake_gh_api
        ), mock.patch.object(
            live_desktop_bridge, "delete_handshake_asset", side_effect=lambda _r, _t, aid: deleted.append(aid)
        ):
            pruned = live_desktop_bridge.prune_stale_session_assets("o/r", "tok", current_run_id="333")

        self.assertEqual(pruned, ["111"])
        self.assertEqual(deleted, [1, 2, 3])


    def test_ensure_session_draft_release_picks_oldest_and_cleans_empty_dups(self) -> None:
        deleted_urls: list[str] = []

        def fake_gh_api(method, url, token, **kwargs):
            if method == "GET" and "/releases?" in url:
                return [
                    {"id": 300, "tag_name": "ci-live-sessions", "draft": True, "assets": []},
                    {"id": 100, "tag_name": "ci-live-sessions", "draft": True, "assets": [{"id": 1, "name": "session-1.json"}]},
                    {"id": 200, "tag_name": "ci-live-sessions", "draft": True, "assets": [{"id": 2, "name": "session-2.json"}]},
                ]
            if method == "DELETE":
                deleted_urls.append(url)
                return None
            raise AssertionError(f"Unexpected call: {method} {url}")

        with mock.patch.object(live_desktop_bridge, "_gh_api", side_effect=fake_gh_api):
            rel = live_desktop_bridge.ensure_session_draft_release("o/r", "tok")
        self.assertEqual(rel["id"], 100)
        self.assertEqual(deleted_urls, ["https://api.github.com/repos/o/r/releases/300"])

    def test_client_list_pool_sessions_merges_multiple_draft_releases_and_dedups(self) -> None:
        import live_desktop_client

        releases = [
            {
                "id": 200,
                "tag_name": "ci-live-sessions",
                "draft": True,
                "assets": [
                    {"id": 11, "name": "session-1001.json", "url": "https://api.github.com/asset/11"},
                    {"id": 12, "name": "session-1002.json", "url": "https://api.github.com/asset/12"},
                ],
            },
            {
                "id": 100,
                "tag_name": "ci-live-sessions",
                "draft": True,
                "assets": [
                    {"id": 10, "name": "session-1001.json", "url": "https://api.github.com/asset/10"},
                ],
            },
        ]
        asset_map = {
            "https://api.github.com/asset/10": {"run_id": "1001", "created_at": 100, "updated_at": 150, "pool_state": "idle"},
            "https://api.github.com/asset/11": {"run_id": "1001", "created_at": 100, "updated_at": 250, "pool_state": "leased"},
            "https://api.github.com/asset/12": {"run_id": "1002", "created_at": 200, "updated_at": 210, "pool_state": "idle"},
        }
        with mock.patch.object(live_desktop_client, "_gh_json", return_value=releases),              mock.patch.object(live_desktop_client, "_download_asset_json", side_effect=lambda u, _t: asset_map[u]):
            sessions = live_desktop_client.list_pool_sessions("o/r", "tok")
        self.assertEqual([s["run_id"] for s in sessions], ["1002", "1001"])
        self.assertEqual(sessions[1]["pool_state"], "leased")

    def test_client_cloudflared_falls_back_on_empty_http_200_and_rejects_ci_worker_repo(self) -> None:
        import live_desktop_client

        self.assertEqual(live_desktop_client.main(["--repo", "DuntingProject/ci-worker", "pool-list"]), 2)
        self.assertEqual(live_desktop_client.main(["--repo", "Org/ci-worker-foo", "pool-list"]), 2)

        handshake = {
            "run_id": "9999",
            "transport": "cloudflared",
            "relay_fallback": True,
            "url": "https://flaky.trycloudflare.com",
            "token": "secret",
            "release_id": 123,
            "upload_base": "https://uploads.github.com/repos/o/r/releases/123/assets",
        }
        uploaded: list[str] = []

        class _Empty200Resp:
            headers = {"Content-Type": "text/html"}
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def read(self):
                return b""

        class _FakeRelayResp:
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def read(self):
                return b'{"ok": true, "via": "relay-after-empty-200"}'

        class _FakeOpener:
            def open(self, req, timeout=60):
                return _FakeRelayResp()

        def fake_gh_json(method, url, token, **kwargs):
            if method == "POST":
                uploaded.append(url)
                return {"id": 1}
            return {}

        def fake_cond(method, url, token, etag=None):
            cmd_name = uploaded[0].split("name=")[-1]
            req_id = cmd_name[len("cmd-9999-"):-len(".json")]
            return 200, [{"id": 79, "name": f"resp-9999-{req_id}.json", "url": "https://api.github.com/asset/79"}], '"e3"'

        with mock.patch("urllib.request.urlopen", return_value=_Empty200Resp()),              mock.patch.object(live_desktop_client, "_gh_json", side_effect=fake_gh_json),              mock.patch.object(live_desktop_client, "_gh_json_conditional", side_effect=fake_cond),              mock.patch("urllib.request.build_opener", return_value=_FakeOpener()),              mock.patch("time.sleep"):
            raw, ct = live_desktop_client.call_bridge(
                handshake, "GET", "/status", repo="o/r", gh_token="tok", timeout=10
            )
            self.assertEqual(ct, "application/json")
            self.assertEqual(json.loads(raw.decode("utf-8"))["via"], "relay-after-empty-200")



    def test_client_list_pool_sessions_uses_graphql_zero_rest_and_falls_back(self) -> None:
        import live_desktop_client

        gql_resp = {
            "data": {
                "repository": {
                    "releases": {
                        "nodes": [
                            {
                                "databaseId": 999,
                                "isDraft": True,
                                "tagName": "ci-live-sessions",
                                "releaseAssets": {
                                    "nodes": [
                                        {"name": "session-111.json", "url": "https://release-assets.githubusercontent.com/s111"}
                                    ]
                                },
                            }
                        ]
                    }
                }
            }
        }
        with mock.patch.object(live_desktop_client, "_gh_json", return_value=gql_resp) as mock_gh, \
             mock.patch.object(live_desktop_client, "_download_asset_json", return_value={"run_id": "111", "created_at": 100}):
            sessions = live_desktop_client.list_pool_sessions("DuntingProject/dunting", "tok")
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["run_id"], "111")
        self.assertEqual(mock_gh.call_args[0][1], "https://api.github.com/graphql")

        # GraphQL 错误时自动回退 REST
        rest_fallback = [{"id": 10, "draft": True, "tag_name": "ci-live-sessions", "upload_url": "https://uploads.github.com/u{?name}", "assets": []}]
        with mock.patch.object(live_desktop_client, "_gh_json", side_effect=[{"errors": [{"message": "fail"}]}, rest_fallback]) as mock_fb:
            rels = live_desktop_client._fetch_session_releases("DuntingProject/dunting", "tok")
        self.assertEqual(len(rels), 1)
        self.assertEqual(rels[0]["id"], 10)
        self.assertIn("/releases?per_page=100", mock_fb.call_args_list[1][0][1])

    def test_client_gh_json_decompresses_gzip_response(self) -> None:
        import gzip
        import live_desktop_client

        payload = gzip.compress(b'{"ok": true}')

        class _GzipMockResp:
            status = 200
            headers = {"Content-Encoding": "gzip", "ETag": '"e1"'}

            def read(self):
                return payload

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        with mock.patch("urllib.request.urlopen", return_value=_GzipMockResp()):
            status, data, etag = live_desktop_client._gh_json_conditional("GET", "https://api.github.com/x", "tok")
        self.assertEqual(status, 200)
        self.assertEqual(data, {"ok": True})
        self.assertEqual(etag, '"e1"')



    def test_client_relay_poll_and_wait_handshake_use_graphql_zero_rest(self) -> None:
        import gzip
        import live_desktop_client

        # 1. wait_for_handshake uses GraphQL (_fetch_session_releases)
        hs_gql_resp = {
            "data": {
                "repository": {
                    "releases": {
                        "nodes": [
                            {
                                "databaseId": 555,
                                "isDraft": True,
                                "tagName": "ci-live-sessions",
                                "releaseAssets": {
                                    "nodes": [
                                        {
                                            "id": "RA_hs_1",
                                            "name": "session-8888.json",
                                            "url": "https://release-assets.githubusercontent.com/s8888",
                                        }
                                    ]
                                },
                            }
                        ]
                    }
                }
            }
        }
        with mock.patch.object(live_desktop_client, "_gh_json", return_value=hs_gql_resp) as mock_gh, \
             mock.patch.object(live_desktop_client, "_download_asset_json", return_value={"run_id": "8888"}):
            hs = live_desktop_client.wait_for_handshake("DuntingProject/dunting", "8888", "tok", timeout_sec=5)
        self.assertEqual(hs["run_id"], "8888")
        self.assertEqual(hs["registry_repo"], "DuntingProject/dunting")
        self.assertEqual(mock_gh.call_args[0][1], "https://api.github.com/graphql")

        # 2. github-relay poll uses GraphQL, downloads pre-signed URL without Authorization, skips DELETE on node ID
        handshake = {
            "run_id": "8888",
            "transport": "github-relay",
            "release_id": 555,
            "upload_base": "https://uploads.github.com/repos/DuntingProject/dunting/releases/555/assets",
        }
        calls: list[tuple[str, str]] = []
        dl_auth_headers: list[str | None] = []
        gz_payload = gzip.compress(b'{"ok": true, "via": "graphql-relay"}')

        class _GzResp:
            headers = {"Content-Encoding": "gzip"}
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def read(self):
                return gz_payload

        class _Opener:
            def open(self, req, timeout=60):
                dl_auth_headers.append(req.get_header("Authorization"))
                return _GzResp()

        def fake_gh_json(method, url, token, **kwargs):
            calls.append((method, url))
            if "uploads.github.com" in url:
                return {"id": 1}
            if url == "https://api.github.com/graphql":
                cmd_url = calls[0][1]
                cmd_name = cmd_url.split("name=")[-1]
                req_id = cmd_name[len("cmd-8888-"):-len(".json")]
                return {
                    "data": {
                        "repository": {
                            "releases": {
                                "nodes": [
                                    {
                                        "databaseId": 555,
                                        "isDraft": True,
                                        "tagName": "ci-live-sessions",
                                        "releaseAssets": {
                                            "nodes": [
                                                {
                                                    "id": "RA_kwDO_node_1",
                                                    "name": f"resp-8888-{req_id}.json",
                                                    "url": "https://release-assets.githubusercontent.com/resp1",
                                                }
                                            ]
                                        },
                                    }
                                ]
                            }
                        }
                    }
                }
            raise AssertionError(f"Unexpected REST call: {method} {url}")

        with mock.patch.object(live_desktop_client, "_gh_json", side_effect=fake_gh_json), \
             mock.patch.object(live_desktop_client, "_gh_json_conditional", side_effect=AssertionError("REST poll should not be called")), \
             mock.patch("urllib.request.build_opener", return_value=_Opener()), \
             mock.patch("time.sleep"):
            raw, ct = live_desktop_client.call_bridge(
                handshake, "GET", "/status", repo="DuntingProject/dunting", gh_token="tok", timeout=10
            )
        self.assertEqual(ct, "application/json")
        self.assertEqual(json.loads(raw.decode("utf-8"))["via"], "graphql-relay")
        self.assertEqual(dl_auth_headers, [None])
        self.assertEqual([c[0] for c in calls], ["POST", "POST"])

if __name__ == "__main__":
    unittest.main()
