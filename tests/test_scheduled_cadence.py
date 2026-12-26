from __future__ import annotations

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "scripts"))
import scheduled_cadence as sc


class ScheduledCadenceTests(unittest.TestCase):
    def test_clamp_delay_seconds(self) -> None:
        self.assertEqual(sc.clamp_delay_seconds(0), 0)
        self.assertEqual(sc.clamp_delay_seconds(-10), 0)
        self.assertEqual(sc.clamp_delay_seconds("invalid"), 0)
        self.assertEqual(sc.clamp_delay_seconds("1800"), 1800)
        self.assertEqual(sc.clamp_delay_seconds("99999"), sc.MAX_DELAY_SECONDS)

    def test_sleep_with_heartbeat(self) -> None:
        slept: list[float] = []
        logs: list[str] = []
        total = sc.sleep_with_heartbeat(
            650,
            chunk_seconds=300,
            sleep_fn=slept.append,
            log_fn=logs.append,
        )
        self.assertEqual(total, 650)
        self.assertEqual(slept, [300, 300, 50])
        self.assertTrue(any("wait complete" in line for line in logs))

    def test_select_runs_to_delete_preserves_current_recent_and_failures(self) -> None:
        runs = [
            {"id": 100, "status": "in_progress", "conclusion": None},
            {"id": 99, "status": "completed", "conclusion": "success"},
            {"id": 98, "status": "completed", "conclusion": "success"},
            {"id": 97, "status": "completed", "conclusion": "failure"},
            {"id": 96, "status": "completed", "conclusion": "success"},
            {"id": 95, "status": "completed", "conclusion": "failure"},
            {"id": 94, "status": "completed", "conclusion": "success"},
        ]
        # keep_recent=2 keeps 98, 97 (99 is current_run_id); keep_failures=2 keeps 95 as well
        to_del = sc.select_runs_to_delete(
            runs, current_run_id=99, keep_recent=2, keep_failures=2
        )
        self.assertEqual(to_del, [96, 94])

    def test_cleanup_old_runs_deletes_eligible(self) -> None:
        calls: list[tuple[str, str]] = []

        def fake_req(method: str, path: str, token: str, payload=None):
            calls.append((method, path))
            if method == "GET":
                return 200, {
                    "workflow_runs": [
                        {"id": 10, "status": "completed", "conclusion": "success"},
                        {"id": 9, "status": "completed", "conclusion": "success"},
                        {"id": 8, "status": "completed", "conclusion": "success"},
                    ]
                }
            return 204, None

        deleted = sc.cleanup_old_runs(
            proxy_repo="org/ci-worker",
            workflow="scheduled-auto-release.yml",
            token="tok",
            current_run_id=10,
            keep_recent=1,
            keep_failures=0,
            request_fn=fake_req,
            log_fn=lambda _: None,
        )
        self.assertEqual(deleted, 1)
        self.assertEqual(calls[1], ("DELETE", "/repos/org/ci-worker/actions/runs/8"))

    def test_dispatch_next_run_skips_when_paused_or_no_target(self) -> None:
        calls = []

        def fake_req(method, path, token, payload=None):
            calls.append((method, path, payload))
            return 204, None

        self.assertFalse(
            sc.dispatch_next_run(
                proxy_repo="org/ci-worker",
                workflow="scheduled-auto-release.yml",
                token="tok",
                target_repo="org/app",
                interval_seconds=1800,
                paused=True,
                request_fn=fake_req,
                log_fn=lambda _: None,
            )
        )
        self.assertFalse(
            sc.dispatch_next_run(
                proxy_repo="org/ci-worker",
                workflow="scheduled-auto-release.yml",
                token="tok",
                target_repo="",
                interval_seconds=1800,
                request_fn=fake_req,
                log_fn=lambda _: None,
            )
        )
        self.assertEqual(calls, [])

    def test_dispatch_next_run_skips_duplicate_queued(self) -> None:
        calls = []

        def fake_req(method, path, token, payload=None):
            calls.append((method, path))
            if "status=queued" in path:
                return 200, {"total_count": 1}
            return 200, {"total_count": 0}

        self.assertFalse(
            sc.dispatch_next_run(
                proxy_repo="org/ci-worker",
                workflow="scheduled-auto-release.yml",
                token="tok",
                target_repo="org/app",
                interval_seconds=1800,
                request_fn=fake_req,
                log_fn=lambda _: None,
            )
        )
        self.assertEqual(len(calls), 1)

    def test_dispatch_next_run_sends_delay_and_chain(self) -> None:
        sent = {}

        def fake_req(method, path, token, payload=None):
            if method == "GET":
                return 200, {"total_count": 0}
            sent["path"] = path
            sent["payload"] = payload
            return 204, None

        ok = sc.dispatch_next_run(
            proxy_repo="org/ci-worker",
            workflow="scheduled-auto-release.yml",
            token="tok",
            target_repo="org/app",
            interval_seconds=1800,
            ref="main",
            request_fn=fake_req,
            log_fn=lambda _: None,
        )
        self.assertTrue(ok)
        self.assertEqual(
            sent["payload"],
            {"ref": "main", "inputs": {"delay_seconds": "1800", "chain": "true"}},
        )

    def test_dispatch_next_run_skips_when_chain_disabled(self) -> None:
        calls = []

        def fake_req(method, path, token, payload=None):
            calls.append((method, path, payload))
            return 204, None

        self.assertFalse(
            sc.dispatch_next_run(
                proxy_repo="org/ci-worker",
                workflow="scheduled-auto-release.yml",
                token="tok",
                target_repo="org/app",
                interval_seconds=1800,
                chain_enabled=False,
                request_fn=fake_req,
                log_fn=lambda _: None,
            )
        )
        self.assertEqual(calls, [])

    def test_dispatch_next_run_ignores_stale_zombie_queued_run(self) -> None:
        def fake_req(method, path, token, payload=None):
            if method == "GET" and "status=queued" in path:
                return 200, {
                    "total_count": 1,
                    "workflow_runs": [
                        {
                            "id": 999,
                            "status": "queued",
                            "created_at": "2020-01-01T00:00:00Z",
                            "updated_at": "2020-01-01T00:00:00Z",
                        }
                    ],
                }
            if method == "GET":
                return 200, {"total_count": 0, "workflow_runs": []}
            return 204, None

        logs: list[str] = []
        ok = sc.dispatch_next_run(
            proxy_repo="org/ci-worker",
            workflow="scheduled-auto-release.yml",
            token="tok",
            target_repo="org/app",
            interval_seconds=1800,
            request_fn=fake_req,
            log_fn=logs.append,
        )
        self.assertTrue(ok)
        self.assertTrue(any("ignoring stale queued run" in line for line in logs))


    def test_main_chain_defaults_false_and_accepts_explicit_true(self) -> None:
        import os
        from unittest import mock

        captured: list[dict] = []

        def fake_dispatch(**kwargs):
            captured.append(kwargs)
            return False

        for env in (
            {"PROXY_REPO": "org/ci-worker", "PROXY_TOKEN": "tok", "TARGET_REPO": "org/app"},
            {
                "PROXY_REPO": "org/ci-worker",
                "PROXY_TOKEN": "tok",
                "TARGET_REPO": "org/app",
                "CHAIN_ENABLED": "false",
            },
        ):
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch.object(sc, "dispatch_next_run", side_effect=fake_dispatch),
            ):
                rc = sc.main(["chain", "--workflow", "scheduled-auto-release.yml"])
            self.assertEqual(rc, 0)
            self.assertFalse(captured[-1]["chain_enabled"])
            self.assertFalse(captured[-1]["paused"])

        for val in ("true", "1", "yes"):
            env_true = {
                "PROXY_REPO": "org/ci-worker",
                "PROXY_TOKEN": "tok",
                "TARGET_REPO": "org/app",
                "CHAIN_ENABLED": val,
            }
            with (
                mock.patch.dict(os.environ, env_true, clear=True),
                mock.patch.object(sc, "dispatch_next_run", side_effect=fake_dispatch),
            ):
                rc = sc.main(["chain", "--workflow", "scheduled-auto-release.yml"])
            self.assertEqual(rc, 0)
            self.assertTrue(captured[-1]["chain_enabled"])
            self.assertFalse(captured[-1]["paused"])


if __name__ == "__main__":
    unittest.main()
