from __future__ import annotations

import base64
import gzip
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from pathlib import Path
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import live_desktop_bridge as bridge
import live_desktop_client as client


def _git(cwd: str, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
        env={
            **os.environ,
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        },
    )
    return proc.stdout.strip()


def _init_repo_pair(root: str) -> tuple[str, str, str]:
    """Create a bare origin, local VM clone, and remote warm-runner clone at identical base commit."""
    origin = os.path.join(root, "origin.git")
    local_ws = os.path.join(root, "local_vm")
    remote_ws = os.path.join(root, "warm_runner")
    os.makedirs(origin)
    _git(origin, "init", "--bare")

    _git(root, "clone", origin, local_ws)
    Path(local_ws, "src").mkdir(parents=True, exist_ok=True)
    Path(local_ws, "src", "main.rs").write_text("fn main() { println!(\"v1\"); }\n", encoding="utf-8")
    Path(local_ws, "src", "unchanged.rs").write_text("pub const X: i32 = 1;\n", encoding="utf-8")
    Path(local_ws, "obsolete.txt").write_text("bye\n", encoding="utf-8")
    _git(local_ws, "add", ".")
    _git(local_ws, "commit", "-m", "init")
    _git(local_ws, "branch", "-M", "main")
    _git(local_ws, "push", "-u", "origin", "main")
    base_sha = _git(local_ws, "rev-parse", "HEAD")

    _git(root, "clone", origin, remote_ws)
    _git(remote_ws, "checkout", "main")
    return local_ws, remote_ws, base_sha


class TestWorkspaceDeltaAndSyncExec(unittest.TestCase):
    def test_workspace_delta_idempotent_preserves_target_and_unchanged_mtime(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            local_ws, remote_ws, base_sha = _init_repo_pair(tmp)

            # Create warm target/ cache artifact on remote runner
            target_marker = Path(remote_ws, "target", "debug", "hot_cache.rlib")
            target_marker.parent.mkdir(parents=True, exist_ok=True)
            target_marker.write_bytes(b"warm-rlib-bytes")

            unchanged_remote = Path(remote_ws, "src", "unchanged.rs")
            old_mtime = unchanged_remote.stat().st_mtime - 60
            os.utime(unchanged_remote, (old_mtime, old_mtime))
            orig_mtime = unchanged_remote.stat().st_mtime

            # Round 1 on local VM: unpushed commit + unstaged edit + binary file + deletion + untracked file
            Path(local_ws, "src", "main.rs").write_text("fn main() { println!(\"v2\"); }\n", encoding="utf-8")
            _git(local_ws, "add", "src/main.rs")
            _git(local_ws, "commit", "-m", "local unpushed commit")
            Path(local_ws, "src", "main.rs").write_text("fn main() { println!(\"v3-wip\"); }\n", encoding="utf-8")
            os.remove(os.path.join(local_ws, "obsolete.txt"))
            Path(local_ws, "new_module.rs").write_text("pub fn hello() -> i32 { 42 }\n", encoding="utf-8")

            delta1 = client.pack_workspace_delta(local_ws, target_repo="owner/demo")
            self.assertEqual(delta1["action"], "workspace_delta")
            self.assertEqual(delta1["base_sha"], base_sha)
            self.assertIn("patch_gz_b64", delta1)
            self.assertIn("untracked_tar_gz_b64", delta1)

            state = bridge.BridgeState(
                workspace_dir=remote_ws,
                target_repo="owner/demo",
                bearer_token="tok",
                idle_timeout_sec=1200,
                max_duration_sec=19800,
                enable_desktop=False,
            )
            res1 = state.run_sync(delta1)
            self.assertTrue(res1["ok"])
            self.assertFalse(res1["fetched_base"])
            self.assertEqual(res1["untracked_count"], 1)
            self.assertIn("v3-wip", Path(remote_ws, "src", "main.rs").read_text(encoding="utf-8"))
            self.assertFalse(Path(remote_ws, "obsolete.txt").exists())
            self.assertEqual(
                Path(remote_ws, "new_module.rs").read_text(encoding="utf-8"),
                "pub fn hello() -> i32 { 42 }\n",
            )
            # Warm target/ and unchanged file mtime MUST be preserved!
            self.assertEqual(target_marker.read_bytes(), b"warm-rlib-bytes")
            self.assertAlmostEqual(unchanged_remote.stat().st_mtime, orig_mtime, places=2)

            # Round 2 on local VM: modify main.rs again and remove new_module.rs (idempotency check!)
            Path(local_ws, "src", "main.rs").write_text("fn main() { println!(\"v4-final\"); }\n", encoding="utf-8")
            os.remove(os.path.join(local_ws, "new_module.rs"))
            Path(local_ws, "another.rs").write_text("pub const Y: i32 = 9;\n", encoding="utf-8")

            delta2 = client.pack_workspace_delta(local_ws, target_repo="owner/demo")
            res2 = state.run_sync(delta2)
            self.assertTrue(res2["ok"])
            self.assertIn("v4-final", Path(remote_ws, "src", "main.rs").read_text(encoding="utf-8"))
            self.assertFalse(Path(remote_ws, "new_module.rs").exists())
            self.assertTrue(Path(remote_ws, "another.rs").exists())
            self.assertEqual(target_marker.read_bytes(), b"warm-rlib-bytes")
            self.assertAlmostEqual(unchanged_remote.stat().st_mtime, orig_mtime, places=2)

    def test_untracked_tar_rejects_traversal_and_protected_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, remote_ws, _ = _init_repo_pair(tmp)
            state = bridge.BridgeState(
                workspace_dir=remote_ws,
                target_repo="owner/demo",
                bearer_token="tok",
                idle_timeout_sec=1200,
                max_duration_sec=19800,
                enable_desktop=False,
            )
            for bad_name in ("../escape.txt", ".git/hooks/evil", "target/hack.txt"):
                buf = io.BytesIO()
                with tarfile.open(fileobj=buf, mode="w:gz") as tf:
                    data = b"evil"
                    info = tarfile.TarInfo(name=bad_name)
                    info.size = len(data)
                    tf.addfile(info, io.BytesIO(data))
                b64 = base64.b64encode(buf.getvalue()).decode("ascii")
                with self.assertRaises(ValueError):
                    state._extract_untracked_tar_gz(b64)

    def test_fused_sync_exec_http_endpoint_success_and_short_circuit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            local_ws, remote_ws, _ = _init_repo_pair(tmp)
            Path(local_ws, "src", "main.rs").write_text("HELLO_FUSED_EXEC\n", encoding="utf-8")
            delta = client.pack_workspace_delta(local_ws, target_repo="owner/demo")

            state = bridge.BridgeState(
                workspace_dir=remote_ws,
                target_repo="owner/demo",
                bearer_token="secret-bearer",
                idle_timeout_sec=1200,
                max_duration_sec=19800,
                enable_desktop=False,
            )
            server = bridge.ThreadingHTTPServer(("127.0.0.1", 0), bridge.make_handler(state))
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                hs = {
                    "run_id": "99999",
                    "transport": "cloudflared",
                    "url": f"http://127.0.0.1:{port}",
                    "token": "secret-bearer",
                    "relay_fallback": False,
                }
                raw, _ = client.call_bridge(
                    hs,
                    "POST",
                    "/sync-exec",
                    payload={
                        "sync": delta,
                        "exec": {"cmd": f"cat {remote_ws}/src/main.rs", "timeout_sec": 30},
                    },
                )
                res = json.loads(raw.decode("utf-8"))
                self.assertTrue(res["ok"])
                self.assertEqual(res["stage"], "exec")
                self.assertEqual(res["exit_code"], 0)
                self.assertIn("HELLO_FUSED_EXEC", res["stdout"])
                self.assertNotIn("stdout", res["exec"])
                self.assertNotIn("stderr", res["exec"])
                self.assertEqual(res["exec"]["exit_code"], 0)
                self.assertTrue(res["sync"]["ok"])

                # Short-circuit when sync fails (invalid patch)
                bad_raw, _ = client.call_bridge(
                    hs,
                    "POST",
                    "/sync-exec",
                    payload={
                        "sync": {
                            "action": "workspace_delta",
                            "patch_gz_b64": base64.b64encode(gzip.compress(b"not a valid diff")).decode("ascii"),
                        },
                        "exec": {"cmd": "echo SHOULD_NOT_RUN", "timeout_sec": 30},
                    },
                )
                bad_res = json.loads(bad_raw.decode("utf-8"))
                self.assertFalse(bad_res["ok"])
                self.assertEqual(bad_res["stage"], "sync")
                self.assertIsNone(bad_res["exec"])
            finally:
                server.shutdown()
                server.server_close()



    def test_extract_submodule_updates_from_patch(self) -> None:
        patch = (
            b"diff --git a/submodules/unbound-ui b/submodules/unbound-ui\n"
            b"index 1111111..2222222 160000\n"
            b"--- a/submodules/unbound-ui\n"
            b"+++ b/submodules/unbound-ui\n"
            b"@@ -1 +1 @@\n"
            b"-Subproject commit 1111111111111111111111111111111111111111\n"
            b"+Subproject commit 2222222222222222222222222222222222222222-dirty\n"
        )
        updates = bridge.BridgeState._extract_submodule_updates_from_patch(patch)
        self.assertEqual(
            updates,
            [("submodules/unbound-ui", "2222222222222222222222222222222222222222")],
        )


class TestHandshakeCacheAndTransportStickiness(unittest.TestCase):
    def test_handshake_cache_save_load_invalidate(self) -> None:
        with tempfile.TemporaryDirectory() as cdir:
            with mock.patch.dict(os.environ, {"PENGJ_DEVBOX_CACHE_DIR": cdir}):
                hs = {"run_id": "12345", "url": "https://x.trycloudflare.com", "token": "abc"}
                client.save_cached_handshake("12345", hs)
                loaded = client.load_cached_handshake("12345")
                self.assertEqual(loaded, hs)

                # Expired TTL returns None
                self.assertIsNone(client.load_cached_handshake("12345", ttl_sec=-1))

                # Invalidate removes file
                client.invalidate_cached_handshake("12345")
                self.assertIsNone(client.load_cached_handshake("12345"))

    def test_cloudflared_blocked_sticks_to_relay_without_retrying_tunnel(self) -> None:
        hs = {
            "run_id": "55555",
            "transport": "cloudflared",
            "url": "https://blocked.trycloudflare.com",
            "token": "abc",
            "registry_repo": "owner/repo",
            "release_id": 42,
            "upload_base": "https://uploads.github.com/repos/owner/repo/releases/42/assets",
            "relay_fallback": True,
            "cloudflared_blocked": True,
        }
        with mock.patch("urllib.request.urlopen") as m_urlopen, \
             mock.patch.object(client, "_gh_json", return_value={"id": 1}) as m_post, \
             mock.patch.object(client, "_gh_json_conditional") as m_poll, \
             mock.patch("urllib.request.build_opener") as m_opener, \
             mock.patch("time.sleep"):
            m_poll.return_value = (
                200,
                [{"id": 99, "name": "resp-55555-dummy.json", "url": "https://api.github.com/asset/99"}],
                '"etag1"',
            )
            # Make resp_prefix match by fixing secrets.token_hex and time.time
            with mock.patch("time.time", return_value=1000.0), \
                 mock.patch("secrets.token_hex", return_value="abcdef"):
                m_poll.return_value = (
                    200,
                    [{"id": 99, "name": "resp-55555-1000000-abcdef.json", "url": "https://api.github.com/asset/99"}],
                    '"etag1"',
                )
                fake_resp = mock.MagicMock()
                fake_resp.read.return_value = b'{"ok": true}'
                fake_resp.__enter__.return_value = fake_resp
                m_opener.return_value.open.return_value = fake_resp

                raw, ct = client.call_bridge(hs, "GET", "/status", repo="owner/repo", gh_token="tok")
                self.assertEqual(raw, b'{"ok": true}')
                self.assertEqual(ct, "application/json")
                # Crucial: urlopen (cloudflared) was NEVER called!
                m_urlopen.assert_not_called()
                self.assertGreaterEqual(m_post.call_count, 1)



def _git_allow_file(cwd: str, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "protocol.file.allow=always", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
        env={
            **os.environ,
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
            "GIT_ALLOW_PROTOCOL": "file",
        },
    )
    return proc.stdout.strip()


def _init_repo_with_submodule(root: str) -> tuple[str, str, str, str, str, str]:
    """Create bare sub_origin + main_origin, local_ws, and remote_ws with a submodule."""
    sub_origin = os.path.join(root, "sub_origin.git")
    os.makedirs(sub_origin)
    _git_allow_file(sub_origin, "init", "--bare")
    _git_allow_file(sub_origin, "symbolic-ref", "HEAD", "refs/heads/main")

    sub_work = os.path.join(root, "sub_work")
    _git_allow_file(root, "clone", sub_origin, sub_work)
    Path(sub_work, "lib.rs").write_text('pub const VER: &str = "v1";\n', encoding="utf-8")
    _git_allow_file(sub_work, "add", ".")
    _git_allow_file(sub_work, "commit", "-m", "sub v1")
    _git_allow_file(sub_work, "branch", "-M", "main")
    _git_allow_file(sub_work, "push", "-u", "origin", "main")
    sha1 = _git_allow_file(sub_work, "rev-parse", "HEAD")

    Path(sub_work, "lib.rs").write_text('pub const VER: &str = "v2";\n', encoding="utf-8")
    _git_allow_file(sub_work, "add", ".")
    _git_allow_file(sub_work, "commit", "-m", "sub v2")
    _git_allow_file(sub_work, "push", "origin", "main")
    sha2 = _git_allow_file(sub_work, "rev-parse", "HEAD")

    main_origin = os.path.join(root, "main_origin.git")
    os.makedirs(main_origin)
    _git_allow_file(main_origin, "init", "--bare")
    _git_allow_file(main_origin, "symbolic-ref", "HEAD", "refs/heads/main")

    local_ws = os.path.join(root, "local_vm")
    _git_allow_file(root, "clone", main_origin, local_ws)
    Path(local_ws, "app.rs").write_text("fn main() {}\n", encoding="utf-8")
    _git_allow_file(local_ws, "submodule", "add", sub_origin, "submodules/unbound-ui")
    _git_allow_file(os.path.join(local_ws, "submodules", "unbound-ui"), "checkout", sha1)
    _git_allow_file(local_ws, "add", ".")
    _git_allow_file(local_ws, "commit", "-m", "init with sub v1")
    _git_allow_file(local_ws, "branch", "-M", "main")
    _git_allow_file(local_ws, "push", "-u", "origin", "main")
    base_sha = _git_allow_file(local_ws, "rev-parse", "HEAD")

    remote_ws = os.path.join(root, "warm_runner")
    _git_allow_file(root, "clone", "--recurse-submodules", main_origin, remote_ws)
    _git_allow_file(remote_ws, "checkout", "main")
    return main_origin, local_ws, remote_ws, base_sha, sha1, sha2


class TestSubmoduleGitlinkSyncExec(unittest.TestCase):
    def test_detect_changed_submodules_unstaged_staged_committed_and_dirty_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, local_ws, _, base_sha, sha1, sha2 = _init_repo_with_submodule(tmp)
            sub_dir = os.path.join(local_ws, "submodules", "unbound-ui")

            # Clean repo: no submodule updates
            self.assertEqual(client.detect_changed_submodules(local_ws, base_sha), [])
            clean_delta = client.pack_workspace_delta(local_ws, target_repo="owner/dunting")
            self.assertNotIn("submodule_updates", clean_delta)

            # Dirty file inside submodule without bumping HEAD: should NOT trigger pointer bump
            Path(sub_dir, "scratch.tmp").write_text("dirty\n", encoding="utf-8")
            self.assertEqual(client.detect_changed_submodules(local_ws, base_sha), [])
            os.remove(os.path.join(sub_dir, "scratch.tmp"))

            # Unstaged submodule pointer bump
            _git_allow_file(sub_dir, "checkout", sha2)
            self.assertEqual(
                client.detect_changed_submodules(local_ws, base_sha),
                [("submodules/unbound-ui", sha2)],
            )
            unstaged_delta = client.pack_workspace_delta(local_ws, target_repo="owner/dunting")
            self.assertEqual(
                unstaged_delta.get("submodule_updates"),
                [{"path": "submodules/unbound-ui", "sha": sha2}],
            )

            # Staged submodule pointer bump
            _git_allow_file(local_ws, "add", "submodules/unbound-ui")
            self.assertEqual(
                client.detect_changed_submodules(local_ws, base_sha),
                [("submodules/unbound-ui", sha2)],
            )

            # Committed submodule pointer bump
            _git_allow_file(local_ws, "commit", "-m", "bump unbound-ui")
            self.assertEqual(
                client.detect_changed_submodules(local_ws, base_sha),
                [("submodules/unbound-ui", sha2)],
            )
            committed_delta = client.pack_workspace_delta(local_ws, target_repo="owner/dunting")
            self.assertEqual(
                committed_delta.get("submodule_updates"),
                [{"path": "submodules/unbound-ui", "sha": sha2}],
            )
            self.assertNotEqual(sha1, sha2)

    def test_build_and_wrap_submodule_sync_command_linux_windows_and_validation(self) -> None:
        sha = "a" * 40
        self.assertEqual(client.build_submodule_sync_command([]), "")
        self.assertEqual(
            client.wrap_command_with_submodule_sync("cargo test", []),
            "cargo test",
        )

        linux_cmd = client.wrap_command_with_submodule_sync(
            "cargo test",
            [("submodules/unbound-ui", sha)],
            os_mode="linux",
        )
        self.assertIn("git -C submodules/unbound-ui rev-parse HEAD", linux_cmd)
        self.assertIn(f"git -C submodules/unbound-ui fetch origin {sha}", linux_cmd)
        self.assertIn(f"git -C submodules/unbound-ui checkout --detach {sha}", linux_cmd)
        self.assertIn("git submodule update --init -- submodules/unbound-ui", linux_cmd)
        self.assertTrue(linux_cmd.endswith(" && cargo test"))

        linux_cwd_cmd = client.build_submodule_sync_command(
            [("submodules/unbound-ui", sha)],
            os_mode="linux",
            cwd="crates/app",
        )
        self.assertIn("git -C ../../submodules/unbound-ui fetch origin", linux_cwd_cmd)
        self.assertIn("git -C ../.. submodule update --init -- submodules/unbound-ui", linux_cwd_cmd)

        win_cmd = client.wrap_command_with_submodule_sync(
            "cargo test",
            [("submodules/unbound-ui", sha)],
            os_mode="windows",
        )
        self.assertIn("git -C 'submodules/unbound-ui' rev-parse HEAD", win_cmd)
        self.assertIn(f"git -C 'submodules/unbound-ui' fetch origin '{sha}'", win_cmd)
        self.assertIn(f"git -C 'submodules/unbound-ui' checkout --detach '{sha}'", win_cmd)
        self.assertIn("git submodule update --init -- 'submodules/unbound-ui'", win_cmd)
        self.assertTrue(win_cmd.endswith("; cargo test"))

        with self.assertRaises(ValueError):
            client.build_submodule_sync_command([("../escape", sha)])
        with self.assertRaises(ValueError):
            client.build_submodule_sync_command([("submodules/unbound-ui", "0" * 40)])
        with self.assertRaises(ValueError):
            client.build_submodule_sync_command([("submodules/unbound-ui", "not-a-sha")])

    def test_remote_submodule_sync_command_executes_end_to_end(self) -> None:
        if sys.platform == "win32":
            self.skipTest("bash end-to-end execution test is POSIX-only")
        with tempfile.TemporaryDirectory() as tmp:
            main_origin, _, remote_ws, _, sha1, sha2 = _init_repo_with_submodule(tmp)
            env = {k: v for k, v in os.environ.items() if k != "BASH_ENV"}
            env.update({"GIT_ALLOW_PROTOCOL": "file", "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "protocol.file.allow", "GIT_CONFIG_VALUE_0": "always"})
            remote_sub = os.path.join(remote_ws, "submodules", "unbound-ui")
            self.assertEqual(_git_allow_file(remote_sub, "rev-parse", "HEAD"), sha1)

            # 1. Initialized submodule at old sha1 -> fetches and detaches to sha2
            wrapped = client.wrap_command_with_submodule_sync(
                "cat submodules/unbound-ui/lib.rs",
                [("submodules/unbound-ui", sha2)],
                os_mode="linux",
            )
            proc1 = subprocess.run(
                ["bash", "-c", wrapped],
                cwd=remote_ws,
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("v2", proc1.stdout)
            self.assertEqual(_git_allow_file(remote_sub, "rev-parse", "HEAD"), sha2)

            # 2. Already at sha2 -> skips fetch/checkout cleanly even if origin is broken
            _git_allow_file(remote_sub, "remote", "set-url", "origin", "/nonexistent/repo.git")
            proc2 = subprocess.run(
                ["bash", "-c", wrapped],
                cwd=remote_ws,
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("v2", proc2.stdout)

            # 3. Uninitialized submodule -> falls back to git submodule update --init then checks out sha2
            fresh_remote = os.path.join(tmp, "fresh_uninit_remote")
            _git_allow_file(tmp, "clone", main_origin, fresh_remote)
            _git_allow_file(fresh_remote, "checkout", "main")
            proc3 = subprocess.run(
                ["bash", "-c", wrapped],
                cwd=fresh_remote,
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("v2", proc3.stdout)
            self.assertEqual(
                _git_allow_file(os.path.join(fresh_remote, "submodules", "unbound-ui"), "rev-parse", "HEAD"),
                sha2,
            )

    def test_cli_sync_exec_wraps_command_with_detected_submodules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, local_ws, _, _, _, sha2 = _init_repo_with_submodule(tmp)
            _git_allow_file(os.path.join(local_ws, "submodules", "unbound-ui"), "checkout", sha2)
            _git_allow_file(local_ws, "add", "submodules/unbound-ui")
            _git_allow_file(local_ws, "commit", "-m", "bump sub")

            captured: dict = {}

            def _fake_call_bridge(hs, method, path, *, repo="", gh_token="", payload=None, timeout=120):
                captured["method"] = method
                captured["path"] = path
                captured["payload"] = payload
                return b'{"ok": true, "exit_code": 0}', "application/json"

            fake_hs = {
                "run_id": "77777",
                "registry_repo": "owner/ci-worker",
                "capabilities": {"os": "linux"},
            }
            with mock.patch.object(client, "load_gh_token", return_value="tok"), \
                 mock.patch.object(client, "_init_client_token_provider", return_value=None), \
                 mock.patch.object(client, "load_cached_handshake", return_value=fake_hs), \
                 mock.patch.object(client, "call_bridge", side_effect=_fake_call_bridge):
                rc = client.main(
                    [
                        "--registry-repo",
                        "owner/ci-worker",
                        "--run-id",
                        "77777",
                        "sync-exec",
                        "--workdir",
                        local_ws,
                        "cargo check",
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertEqual(captured["path"], "/sync-exec")
            self.assertEqual(
                captured["payload"]["sync"]["submodule_updates"],
                [{"path": "submodules/unbound-ui", "sha": sha2}],
            )
            exec_cmd = captured["payload"]["exec"]["cmd"]
            self.assertIn(f"git -C submodules/unbound-ui fetch origin {sha2}", exec_cmd)
            self.assertTrue(exec_cmd.endswith(" && cargo check"))


class TestSyncExecLeaseEcho(unittest.TestCase):
    def test_bridge_sync_exec_and_status_include_lease_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            local_ws, remote_ws, _ = _init_repo_pair(tmp)
            Path(local_ws, "src", "main.rs").write_text("LEASE_ECHO_TEST\n", encoding="utf-8")
            delta = client.pack_workspace_delta(local_ws, target_repo="owner/demo")

            state = bridge.BridgeState(
                workspace_dir=remote_ws,
                target_repo="owner/demo",
                bearer_token="secret-bearer",
                idle_timeout_sec=1200,
                max_duration_sec=19800,
                enable_desktop=False,
            )

            # Unleased state reports empty owner and 0 remaining TTL
            idle_res = state.run_sync_exec({"exec": {"cmd": "echo idle", "timeout_sec": 30}})
            self.assertTrue(idle_res["ok"])
            self.assertEqual(idle_res["lease_owner"], "")
            self.assertEqual(idle_res["lease_expires_at"], 0)
            self.assertEqual(idle_res["lease_remaining_sec"], 0)

            # Acquire lease and verify both exec success and sync failure include fresh lease metadata
            state.pool_acquire({"owner": "agent-e4b", "lease_ttl_sec": 600})
            snap = state.status_snapshot()
            self.assertEqual(snap["lease_owner"], "agent-e4b")
            self.assertGreater(snap["lease_remaining_sec"], 500)
            self.assertLessEqual(snap["lease_remaining_sec"], 600)

            leased_res = state.run_sync_exec(
                {"sync": delta, "exec": {"cmd": f"cat {remote_ws}/src/main.rs", "timeout_sec": 30}}
            )
            self.assertTrue(leased_res["ok"])
            self.assertEqual(leased_res["lease_owner"], "agent-e4b")
            self.assertGreater(leased_res["lease_expires_at"], 0)
            self.assertGreater(leased_res["lease_remaining_sec"], 500)
            self.assertLessEqual(leased_res["lease_remaining_sec"], 600)

            bad_res = state.run_sync_exec(
                {
                    "sync": {
                        "action": "workspace_delta",
                        "patch_gz_b64": base64.b64encode(gzip.compress(b"invalid patch")).decode("ascii"),
                    },
                    "exec": {"cmd": "echo nope", "timeout_sec": 30},
                }
            )
            self.assertFalse(bad_res["ok"])
            self.assertEqual(bad_res["stage"], "sync")
            self.assertEqual(bad_res["lease_owner"], "agent-e4b")
            self.assertGreater(bad_res["lease_remaining_sec"], 500)

    def test_cli_sync_exec_echoes_lease_on_stderr_without_corrupting_json_stdout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            local_ws, _, _ = _init_repo_pair(tmp)
            calls: list[tuple[str, str]] = []

            def _fake_call_bridge(hs, method, path, *, repo="", gh_token="", payload=None, timeout=120):
                calls.append((method, path))
                resp = {
                    "ok": True,
                    "stage": "exec",
                    "exit_code": 0,
                    "stdout": "line1\nline2\nline3\n",
                    "stderr": "",
                    "lease_owner": "agent-e4b",
                    "lease_expires_at": int(time.time()) + 420,
                    "lease_remaining_sec": 420,
                }
                return json.dumps(resp).encode("utf-8"), "application/json"

            fake_hs = {
                "run_id": "88888",
                "registry_repo": "owner/ci-worker",
                "url": "https://worker.trycloudflare.com",
                "transport": "cloudflared",
                "capabilities": {"os": "linux"},
            }
            out_buf = io.StringIO()
            err_buf = io.StringIO()
            with (
                mock.patch.object(client, "load_gh_token", return_value="tok"),
                mock.patch.object(client, "_init_client_token_provider", return_value=None),
                mock.patch.object(client, "load_cached_handshake", return_value=fake_hs),
                mock.patch.object(client, "call_bridge", side_effect=_fake_call_bridge),
                redirect_stdout(out_buf),
                redirect_stderr(err_buf),
            ):
                rc = client.main(
                    [
                        "--registry-repo",
                        "owner/ci-worker",
                        "--run-id",
                        "88888",
                        "sync-exec",
                        "--workdir",
                        local_ws,
                        "--tail",
                        "2",
                        "echo ok",
                    ]
                )

            self.assertEqual(rc, 0)
            # Zero extra /status round-trips when bridge already returns lease metadata
            self.assertEqual(calls, [("POST", "/sync-exec")])
            parsed_stdout = json.loads(out_buf.getvalue())
            self.assertTrue(parsed_stdout["ok"])
            self.assertEqual(parsed_stdout["lease_owner"], "agent-e4b")
            self.assertEqual(parsed_stdout["lease_remaining_sec"], 420)
            self.assertIn("line3", parsed_stdout["stdout"])
            self.assertNotIn("[devbox]", out_buf.getvalue())
            self.assertEqual(
                err_buf.getvalue().strip().splitlines()[-1],
                "[devbox] run_id=88888 lease_owner=agent-e4b remaining_ttl=420s",
            )

    def test_cli_sync_exec_falls_back_to_direct_status_only_without_github_rest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            local_ws, _, _ = _init_repo_pair(tmp)
            calls: list[tuple[str, str, bool]] = []

            def _fake_call_bridge(hs, method, path, *, repo="", gh_token="", payload=None, timeout=120):
                calls.append((method, path, bool(hs.get("relay_fallback", True))))
                if path == "/sync-exec":
                    return json.dumps({"ok": True, "exit_code": 0, "stdout": "hello\n"}).encode("utf-8"), "application/json"
                if path == "/status":
                    return json.dumps(
                        {
                            "ok": True,
                            "lease_owner": "legacy-bridge-owner",
                            "lease_expires_at": int(time.time()) + 300,
                        }
                    ).encode("utf-8"), "application/json"
                raise AssertionError(f"Unexpected path: {path}")

            # 1) Direct cloudflared transport -> queries lightweight /status with relay_fallback=False
            direct_hs = {
                "run_id": "90001",
                "registry_repo": "owner/ci-worker",
                "url": "https://worker.trycloudflare.com",
                "transport": "cloudflared",
                "capabilities": {"os": "linux"},
            }
            out_buf = io.StringIO()
            err_buf = io.StringIO()
            with (
                mock.patch.object(client, "load_gh_token", return_value="tok"),
                mock.patch.object(client, "_init_client_token_provider", return_value=None),
                mock.patch.object(client, "load_cached_handshake", return_value=direct_hs),
                mock.patch.object(client, "call_bridge", side_effect=_fake_call_bridge),
                redirect_stdout(out_buf),
                redirect_stderr(err_buf),
            ):
                rc = client.main(
                    [
                        "--registry-repo",
                        "owner/ci-worker",
                        "--run-id",
                        "90001",
                        "sync-exec",
                        "--workdir",
                        local_ws,
                        "echo hi",
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertEqual(calls, [("POST", "/sync-exec", True), ("GET", "/status", False)])
            parsed = json.loads(out_buf.getvalue())
            self.assertEqual(parsed["lease_owner"], "legacy-bridge-owner")
            self.assertGreater(parsed["lease_remaining_sec"], 250)
            self.assertRegex(
                err_buf.getvalue().strip().splitlines()[-1],
                r"^\[devbox\] run_id=90001 lease_owner=legacy-bridge-owner remaining_ttl=\d+s$",
            )

            # 2) Relay / cloudflared_blocked -> NEVER calls /status (zero extra GitHub REST API calls)
            calls.clear()
            relay_hs = {
                "run_id": "90002",
                "registry_repo": "owner/ci-worker",
                "url": "https://blocked.trycloudflare.com",
                "transport": "cloudflared",
                "cloudflared_blocked": True,
                "lease_owner": "hs-owner",
                "lease_expires_at": int(time.time()) + 180,
                "capabilities": {"os": "linux"},
            }
            out_buf2 = io.StringIO()
            err_buf2 = io.StringIO()
            with (
                mock.patch.object(client, "load_gh_token", return_value="tok"),
                mock.patch.object(client, "_init_client_token_provider", return_value=None),
                mock.patch.object(client, "load_cached_handshake", return_value=relay_hs),
                mock.patch.object(client, "call_bridge", side_effect=_fake_call_bridge),
                redirect_stdout(out_buf2),
                redirect_stderr(err_buf2),
            ):
                rc2 = client.main(
                    [
                        "--registry-repo",
                        "owner/ci-worker",
                        "--run-id",
                        "90002",
                        "sync-exec",
                        "--workdir",
                        local_ws,
                        "echo hi",
                    ]
                )
            self.assertEqual(rc2, 0)
            self.assertEqual(calls, [("POST", "/sync-exec", True)])
            parsed2 = json.loads(out_buf2.getvalue())
            self.assertEqual(parsed2["lease_owner"], "hs-owner")
            self.assertGreater(parsed2["lease_remaining_sec"], 150)
            self.assertRegex(
                err_buf2.getvalue().strip().splitlines()[-1],
                r"^\[devbox\] run_id=90002 lease_owner=hs-owner remaining_ttl=\d+s$",
            )

    def test_format_devbox_lease_echo_edge_cases(self) -> None:
        self.assertEqual(
            client._format_devbox_lease_echo("123", "", 0),
            "[devbox] run_id=123 lease_owner=none remaining_ttl=0s",
        )
        self.assertEqual(
            client._format_devbox_lease_echo("123", None, None),
            "[devbox] run_id=123 lease_owner=unknown remaining_ttl=unknown",
        )
        self.assertEqual(
            client._format_devbox_lease_echo("123", "worker-a", -5),
            "[devbox] run_id=123 lease_owner=worker-a remaining_ttl=0s",
        )


class TestSyncExecHeartbeatAndCleanGitRef(unittest.TestCase):
    def test_sync_exec_heartbeat_extends_active_lease_and_respects_owner(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, remote_ws, _ = _init_repo_pair(tmp)
            meta_events: list[dict] = []
            state = bridge.BridgeState(
                workspace_dir=remote_ws,
                target_repo="owner/demo",
                bearer_token="secret-bearer",
                idle_timeout_sec=1200,
                max_duration_sec=19800,
                enable_desktop=False,
                on_metadata_change=meta_events.append,
            )

            # Idle worker: sync-exec must not invent or extend a lease
            idle_res = state.run_sync_exec({"exec": {"cmd": "echo idle", "timeout_sec": 30}})
            self.assertTrue(idle_res["ok"])
            self.assertEqual(state.lease_expires_at, 0)
            self.assertEqual(len(meta_events), 0)

            # Acquire a 600s lease and simulate it being nearly expired (15s left)
            acq = state.pool_acquire({"owner": "agent-n4b", "lease_ttl_sec": 600})
            self.assertEqual(state.lease_ttl_sec, 600)
            meta_events.clear()
            soon_exp = int(time.time()) + 15
            state.lease_expires_at = soon_exp

            # Mismatched owner must NOT extend the lease
            mismatch_owner_res = state.run_sync_exec(
                {"owner": "other-agent", "exec": {"cmd": "echo wrong-owner", "timeout_sec": 30}}
            )
            self.assertTrue(mismatch_owner_res["ok"])
            self.assertEqual(state.lease_expires_at, soon_exp)
            self.assertEqual(len(meta_events), 0)

            # Mismatched lease_id must NOT extend the lease
            mismatch_id_res = state.run_sync_exec(
                {"lease_id": "lease-wrong", "exec": {"cmd": "echo wrong-id", "timeout_sec": 30}}
            )
            self.assertTrue(mismatch_id_res["ok"])
            self.assertEqual(state.lease_expires_at, soon_exp)
            self.assertEqual(len(meta_events), 0)

            # Implicit active owner (standard sync-exec) refreshes lease_expires_at by lease_ttl_sec
            implicit_res = state.run_sync_exec({"exec": {"cmd": "echo ok", "timeout_sec": 30}})
            self.assertTrue(implicit_res["ok"])
            self.assertGreater(state.lease_expires_at, soon_exp + 500)
            self.assertGreater(implicit_res["lease_remaining_sec"], 500)
            self.assertLessEqual(implicit_res["lease_remaining_sec"], 600)
            self.assertEqual(len(meta_events), 1)

            # Matching explicit owner + lease_id also refreshes lease_expires_at
            meta_events.clear()
            soon_exp2 = int(time.time()) + 20
            state.lease_expires_at = soon_exp2
            explicit_res = state.run_sync_exec(
                {
                    "owner": "agent-n4b",
                    "lease_id": acq["lease_id"],
                    "exec": {"cmd": "echo explicit", "timeout_sec": 30},
                }
            )
            self.assertTrue(explicit_res["ok"])
            self.assertGreater(state.lease_expires_at, soon_exp2 + 500)
            self.assertGreater(explicit_res["lease_remaining_sec"], 500)
            self.assertEqual(len(meta_events), 1)

            # Draining worker (max_duration_reached) must NOT extend lease
            meta_events.clear()
            state.max_duration_reached = True
            state.lease_expires_at = soon_exp2
            draining_res = state.run_sync_exec({"exec": {"cmd": "echo draining", "timeout_sec": 30}})
            self.assertTrue(draining_res["ok"])
            self.assertEqual(state.lease_expires_at, soon_exp2)
            self.assertEqual(len(meta_events), 0)

    def test_sync_git_ref_cleans_dirty_and_untracked_files_preserving_target_and_cargo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            local_ws, remote_ws, _ = _init_repo_pair(tmp)

            # Create and push a second branch 'feat/next-tenant' from local_ws to the shared bare remote
            subprocess.run(["git", "checkout", "-b", "feat/next-tenant"], cwd=local_ws, check=True, capture_output=True)
            Path(local_ws, "src", "main.rs").write_text('fn main() { println!("next-tenant"); }\n', encoding="utf-8")
            subprocess.run(["git", "add", "src/main.rs"], cwd=local_ws, check=True, capture_output=True)
            subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "feat: next tenant"], cwd=local_ws, check=True, capture_output=True)
            subprocess.run(["git", "push", "origin", "feat/next-tenant"], cwd=local_ws, check=True, capture_output=True)
            next_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=local_ws, text=True).strip()

            # Simulate dirty/untracked leftovers from a prior tenant in remote_ws
            Path(remote_ws, "src", "main.rs").write_text("DIRTY_PRIOR_TENANT_EDIT\n", encoding="utf-8")
            Path(remote_ws, "src", "leaked_from_prior_tenant.rs").write_text("pub fn leak() {}\n", encoding="utf-8")
            leaked_dir = Path(remote_ws, "untracked_subdir")
            leaked_dir.mkdir(parents=True, exist_ok=True)
            (leaked_dir / "temp.txt").write_text("stale\n", encoding="utf-8")

            # Incremental build artifacts & local .cargo config that MUST be preserved
            target_artifact = Path(remote_ws, "target", "debug", "incremental_cache.bin")
            target_artifact.parent.mkdir(parents=True, exist_ok=True)
            target_artifact.write_text("HOT_CACHE_BYTES", encoding="utf-8")
            cargo_cfg = Path(remote_ws, ".cargo", "config.toml")
            cargo_cfg.parent.mkdir(parents=True, exist_ok=True)
            cargo_cfg.write_text("[build]\nincremental = true\n", encoding="utf-8")

            state = bridge.BridgeState(
                workspace_dir=remote_ws,
                target_repo="owner/demo",
                bearer_token="secret-bearer",
                idle_timeout_sec=1200,
                max_duration_sec=19800,
                enable_desktop=False,
            )

            res = state.run_sync({"action": "git_ref", "ref": "feat/next-tenant"})
            self.assertTrue(res["ok"])
            self.assertEqual(res["head"], next_sha)

            # Dirty tracked edit reset and updated to feat/next-tenant
            self.assertEqual(
                Path(remote_ws, "src", "main.rs").read_text(encoding="utf-8"),
                'fn main() { println!("next-tenant"); }\n',
            )
            # Untracked files & dirs from prior tenant removed
            self.assertFalse(Path(remote_ws, "src", "leaked_from_prior_tenant.rs").exists())
            self.assertFalse(leaked_dir.exists())
            # target/ and .cargo/ strictly preserved
            self.assertTrue(target_artifact.is_file())
            self.assertEqual(target_artifact.read_text(encoding="utf-8"), "HOT_CACHE_BYTES")
            self.assertTrue(cargo_cfg.is_file())
            self.assertEqual(cargo_cfg.read_text(encoding="utf-8"), "[build]\nincremental = true\n")


class TestCargoLockDriftGuard(unittest.TestCase):
    def test_bridge_run_sync_exec_cargo_lock_drifted_states(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, remote_ws, _ = _init_repo_pair(tmp)
            state = bridge.BridgeState(
                workspace_dir=remote_ws,
                target_repo="owner/demo",
                bearer_token="secret-bearer",
                idle_timeout_sec=1200,
                max_duration_sec=19800,
                enable_desktop=False,
            )

            # 1) Cargo.lock does not exist -> cargo_lock_drifted is False
            res_missing = state.run_sync_exec({"exec": {"cmd": "echo no-lock", "timeout_sec": 30}})
            self.assertTrue(res_missing["ok"])
            self.assertIs(res_missing["cargo_lock_drifted"], False)

            # 2) Cargo.lock exists and is untouched -> cargo_lock_drifted is False
            lock_file = Path(remote_ws, "Cargo.lock")
            lock_file.write_text("# lock v1\nversion = 4\n", encoding="utf-8")
            res_untouched = state.run_sync_exec({"exec": {"cmd": "echo untouched", "timeout_sec": 30}})
            self.assertTrue(res_untouched["ok"])
            self.assertIs(res_untouched["cargo_lock_drifted"], False)

            # 3) Cargo.lock exists and is mutated by command -> cargo_lock_drifted is True
            mutate_cmd = f"echo mutated >> {lock_file}"
            res_mutated = state.run_sync_exec({"exec": {"cmd": mutate_cmd, "timeout_sec": 30}})
            self.assertTrue(res_mutated["ok"])
            self.assertIs(res_mutated["cargo_lock_drifted"], True)

    def test_cli_sync_exec_warns_on_stderr_when_cargo_lock_drifted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            local_ws, _, _ = _init_repo_pair(tmp)

            def _fake_call_bridge(hs, method, path, *, repo="", gh_token="", payload=None, timeout=120):
                resp = {
                    "ok": True,
                    "stage": "exec",
                    "exit_code": 0,
                    "stdout": "ok\n",
                    "stderr": "",
                    "cargo_lock_drifted": True,
                    "lease_owner": "agent-lock",
                    "lease_expires_at": int(time.time()) + 300,
                    "lease_remaining_sec": 300,
                }
                return json.dumps(resp).encode("utf-8"), "application/json"

            fake_hs = {
                "run_id": "42424",
                "registry_repo": "owner/ci-worker",
                "url": "https://worker.trycloudflare.com",
                "transport": "cloudflared",
                "capabilities": {"os": "linux"},
            }
            out_buf = io.StringIO()
            err_buf = io.StringIO()
            with (
                mock.patch.object(client, "load_gh_token", return_value="tok"),
                mock.patch.object(client, "_init_client_token_provider", return_value=None),
                mock.patch.object(client, "load_cached_handshake", return_value=fake_hs),
                mock.patch.object(client, "call_bridge", side_effect=_fake_call_bridge),
                redirect_stdout(out_buf),
                redirect_stderr(err_buf),
            ):
                rc = client.main(
                    [
                        "--registry-repo",
                        "owner/ci-worker",
                        "--run-id",
                        "42424",
                        "sync-exec",
                        "--workdir",
                        local_ws,
                        "cargo test",
                    ]
                )

            self.assertEqual(rc, 0)
            parsed_stdout = json.loads(out_buf.getvalue())
            self.assertTrue(parsed_stdout["cargo_lock_drifted"])
            self.assertNotIn("WARNING: remote command mutated Cargo.lock", out_buf.getvalue())
            expected_warn = (
                "[devbox] WARNING: remote command mutated Cargo.lock; "
                "local Cargo.lock is out of sync and will fail --locked builds. "
                f"Run: devbox --run-id 42424 lock-sync --workdir {local_ws}"
            )
            self.assertIn(expected_warn, err_buf.getvalue())


    def test_bridge_run_sync_exec_emits_cargo_lock_diff_gz_b64(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, remote_ws, _ = _init_repo_pair(tmp)
            state = bridge.BridgeState(
                workspace_dir=remote_ws,
                target_repo="owner/demo",
                bearer_token="secret-bearer",
                idle_timeout_sec=1200,
                max_duration_sec=19800,
                enable_desktop=False,
            )
            lock_file = Path(remote_ws, "Cargo.lock")
            lock_file.write_text('version = 4\nname = "demo"\n', encoding="utf-8")
            res_untouched = state.run_sync_exec({"exec": {"cmd": "echo ok", "timeout_sec": 30}})
            self.assertNotIn("cargo_lock_diff_gz_b64", res_untouched)

            mutate_cmd = f"printf 'extra = true\\n' >> {lock_file}"
            res_mutated = state.run_sync_exec({"exec": {"cmd": mutate_cmd, "timeout_sec": 30}})
            self.assertTrue(res_mutated["cargo_lock_drifted"])
            diff_b64 = res_mutated.get("cargo_lock_diff_gz_b64")
            self.assertIsInstance(diff_b64, str)
            decoded = gzip.decompress(base64.b64decode(diff_b64.encode("ascii"))).decode("utf-8")
            self.assertIn("--- a/Cargo.lock", decoded)
            self.assertIn("+++ b/Cargo.lock", decoded)
            self.assertIn("+extra = true", decoded)

    def test_cli_sync_exec_auto_syncs_cargo_lock_and_respects_opt_out(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            local_ws, _, _ = _init_repo_pair(tmp)
            lock_file = Path(local_ws, "Cargo.lock")
            original = 'version = 4\n\n[[package]]\nname = "demo"\n'
            updated = original + 'dependencies = ["unbound-input"]\n'
            lock_file.write_text(original, encoding="utf-8")
            subprocess.run(["git", "-C", local_ws, "add", "Cargo.lock"], check=True, capture_output=True)
            subprocess.run(["git", "-C", local_ws, "-c", "user.name=test", "-c", "user.email=test@example.com", "commit", "-m", "add Cargo.lock"], check=True, capture_output=True)

            diff_b64 = bridge._build_cargo_lock_diff_gz_b64(original.encode("utf-8"), updated.encode("utf-8"))
            self.assertIsNotNone(diff_b64)

            def _fake_call_bridge(hs, method, path, *, repo="", gh_token="", payload=None, timeout=120):
                resp = {
                    "ok": True,
                    "stage": "exec",
                    "exit_code": 0,
                    "stdout": "ok\n",
                    "stderr": "",
                    "cargo_lock_drifted": True,
                    "cargo_lock_diff_gz_b64": diff_b64,
                    "lease_owner": "agent-lock",
                    "lease_expires_at": int(time.time()) + 300,
                    "lease_remaining_sec": 300,
                }
                return json.dumps(resp).encode("utf-8"), "application/json"

            fake_hs = {
                "run_id": "42424",
                "registry_repo": "owner/ci-worker",
                "url": "https://worker.trycloudflare.com",
                "transport": "cloudflared",
                "capabilities": {"os": "linux"},
            }

            # 1) With --no-auto-lock-sync -> local Cargo.lock unchanged, emits WARNING
            stdout_buf = io.StringIO()
            stderr_buf = io.StringIO()
            with (
                mock.patch.object(client, "load_gh_token", return_value="tok"),
                mock.patch.object(client, "_init_client_token_provider", return_value=None),
                mock.patch.object(client, "load_cached_handshake", return_value=fake_hs),
                mock.patch.object(client, "call_bridge", side_effect=_fake_call_bridge),
                redirect_stdout(stdout_buf),
                redirect_stderr(stderr_buf),
            ):
                rc = client.main(
                    [
                        "--registry-repo",
                        "owner/ci-worker",
                        "--run-id",
                        "42424",
                        "sync-exec",
                        "--workdir",
                        local_ws,
                        "--no-auto-lock-sync",
                        "cargo check",
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertEqual(lock_file.read_text(encoding="utf-8"), original)
            self.assertIn("WARNING: remote command mutated Cargo.lock", stderr_buf.getvalue())
            out_json = json.loads(stdout_buf.getvalue())
            self.assertNotIn("cargo_lock_diff_gz_b64", out_json)

            # 2) Default (auto-sync enabled) -> local Cargo.lock automatically updated
            stdout_buf2 = io.StringIO()
            stderr_buf2 = io.StringIO()
            with (
                mock.patch.object(client, "load_gh_token", return_value="tok"),
                mock.patch.object(client, "_init_client_token_provider", return_value=None),
                mock.patch.object(client, "load_cached_handshake", return_value=fake_hs),
                mock.patch.object(client, "call_bridge", side_effect=_fake_call_bridge),
                redirect_stdout(stdout_buf2),
                redirect_stderr(stderr_buf2),
            ):
                rc2 = client.main(
                    [
                        "--registry-repo",
                        "owner/ci-worker",
                        "--run-id",
                        "42424",
                        "sync-exec",
                        "--workdir",
                        local_ws,
                        "cargo check",
                    ]
                )
            self.assertEqual(rc2, 0)
            self.assertEqual(lock_file.read_text(encoding="utf-8"), updated)
            self.assertIn("AUTO-SYNCED Cargo.lock", stderr_buf2.getvalue())
            out_json2 = json.loads(stdout_buf2.getvalue())
            self.assertIs(out_json2.get("cargo_lock_auto_synced"), True)
            self.assertNotIn("cargo_lock_diff_gz_b64", out_json2)


    def test_cargo_lock_crlf_diff_applies_cleanly_to_lf_local_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["git", "init", tmp], check=True, capture_output=True)
            lock_file = Path(tmp) / "Cargo.lock"
            lock_file.write_bytes(b"version = 4\n\n[[package]]\nname = \"a\"\n")
            pre_crlf = b"version = 4\r\n\r\n[[package]]\r\nname = \"a\"\r\n"
            post_crlf = b"version = 4\r\n\r\n[[package]]\r\nname = \"a\"\r\n\r\n[[package]]\r\nname = \"b\"\r\n"
            diff_b64 = bridge._build_cargo_lock_diff_gz_b64(pre_crlf, post_crlf)
            self.assertIsNotNone(diff_b64)
            ok, err = client._apply_cargo_lock_diff_gz_b64(tmp, diff_b64)
            self.assertTrue(ok, msg=err)
            self.assertIn('name = "b"', lock_file.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
