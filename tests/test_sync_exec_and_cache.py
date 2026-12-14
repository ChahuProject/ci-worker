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


if __name__ == "__main__":
    unittest.main()
