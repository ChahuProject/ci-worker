from __future__ import annotations

import io
import json
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import live_desktop_bridge as bridge  # noqa: E402
import live_desktop_client as client  # noqa: E402


class TestParseTtlSeconds(unittest.TestCase):
    def test_valid_formats(self) -> None:
        self.assertEqual(client.parse_ttl_seconds(600), 600)
        self.assertEqual(client.parse_ttl_seconds("600"), 600)
        self.assertEqual(client.parse_ttl_seconds("10m"), 600)
        self.assertEqual(client.parse_ttl_seconds("300s"), 300)
        self.assertEqual(client.parse_ttl_seconds("1h"), 3600)
        self.assertEqual(client.parse_ttl_seconds("1h30m"), 5400)
        self.assertEqual(client.parse_ttl_seconds("2m30s"), 150)
        self.assertEqual(client.parse_ttl_seconds(" 15M "), 900)

    def test_invalid_formats(self) -> None:
        for bad in (0, -10, True, "", "0", "0m", "-5m", "10d", "abc", "10m extra"):
            with self.subTest(raw=bad):
                with self.assertRaises(ValueError):
                    client.parse_ttl_seconds(bad)


class TestRenewCli(unittest.TestCase):
    def _run_main(self, argv: list[str], bridge_response: dict) -> tuple[int, dict, dict]:
        captured_call: dict = {}
        fake_hs = {
            "session_id": "sess-1",
            "run_id": "12345",
            "registry_repo": "org/repo",
            "tunnel_url": "https://example.trycloudflare.com",
            "token": "tok-1",
        }

        def fake_call_bridge(hs, method, path, **kwargs):
            captured_call["hs"] = hs
            captured_call["method"] = method
            captured_call["path"] = path
            captured_call["payload"] = kwargs.get("payload")
            return json.dumps(bridge_response).encode("utf-8"), {}

        buf = io.StringIO()
        with (
            mock.patch.object(client, "load_gh_token", return_value="ghs_test"),
            mock.patch.object(client, "_init_client_token_provider", return_value=None),
            mock.patch.object(client, "load_cached_handshake", return_value=fake_hs),
            mock.patch.object(client, "call_bridge", side_effect=fake_call_bridge),
            redirect_stdout(buf),
        ):
            rc = client.main(argv)
        return rc, json.loads(buf.getvalue()), captured_call

    def test_renew_with_run_id_after_subcommand_and_duration_ttl(self) -> None:
        resp = {
            "ok": True,
            "renewed": True,
            "pool_state": "leased",
            "lease_owner": "verifier-1",
            "lease_ttl_sec": 600,
            "lease_expires_at": 1800000600,
        }
        rc, out, call = self._run_main(
            ["--repo", "org/repo", "renew", "--run-id", "12345", "--ttl", "10m"],
            resp,
        )
        self.assertEqual(rc, 0)
        self.assertTrue(out["ok"])
        self.assertTrue(out["renewed"])
        self.assertEqual(call["method"], "POST")
        self.assertEqual(call["path"], "/pool/heartbeat")
        self.assertEqual(call["payload"], {"lease_ttl_sec": 600})

    def test_renew_with_run_id_before_subcommand_and_owner(self) -> None:
        resp = {"ok": True, "renewed": True, "pool_state": "leased", "lease_owner": "fixer-1"}
        rc, out, call = self._run_main(
            ["--repo", "org/repo", "--run-id", "12345", "renew", "--ttl", "5m", "--owner", "fixer-1"],
            resp,
        )
        self.assertEqual(rc, 0)
        self.assertTrue(out["ok"])
        self.assertEqual(call["payload"], {"lease_ttl_sec": 300, "owner": "fixer-1"})

    def test_heartbeat_alias_defaults_to_600s(self) -> None:
        resp = {"ok": True, "renewed": True, "pool_state": "leased"}
        rc, out, call = self._run_main(
            ["--repo", "org/repo", "--run-id", "12345", "heartbeat"],
            resp,
        )
        self.assertEqual(rc, 0)
        self.assertTrue(out["ok"])
        self.assertEqual(call["path"], "/pool/heartbeat")
        self.assertEqual(call["payload"], {"lease_ttl_sec": 600})


class TestBridgePoolHeartbeat(unittest.TestCase):
    def _make_state(self, workdir: str) -> bridge.BridgeState:
        return bridge.BridgeState(
            workspace_dir=workdir,
            bearer_token="test-token",
            enable_desktop=False,
            idle_timeout_sec=1200,
            max_duration_sec=3600,
            drain_grace_sec=30,
        )

    def test_pool_heartbeat_extends_lease_and_guards_conflicts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = self._make_state(tmp)

            # Idle worker cannot be renewed
            with self.assertRaises(bridge.PoolConflictError):
                state.pool_heartbeat({"lease_ttl_sec": 600})

            acq = state.pool_acquire({"owner": "verifier", "lease_ttl_sec": 60})
            self.assertEqual(acq["pool_state"], "leased")
            initial_exp = acq["lease_expires_at"]

            # Wrong owner rejected
            with self.assertRaises(bridge.PoolConflictError):
                state.pool_heartbeat({"owner": "other-agent", "lease_ttl_sec": 600})

            # Valid renewal with matching owner extends lease_expires_at
            before = int(time.time())
            res = state.pool_heartbeat({"owner": "verifier", "lease_ttl_sec": 600})
            self.assertTrue(res["ok"])
            self.assertTrue(res["renewed"])
            self.assertEqual(res["lease_ttl_sec"], 600)
            self.assertGreaterEqual(res["lease_expires_at"], before + 599)
            self.assertGreater(res["lease_expires_at"], initial_exp)

            # Draining / max_duration_reached blocks renewal
            state.max_duration_reached = True
            with self.assertRaises(bridge.PoolConflictError):
                state.pool_heartbeat({"owner": "verifier", "lease_ttl_sec": 600})


if __name__ == "__main__":
    unittest.main()
