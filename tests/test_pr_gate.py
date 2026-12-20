import os
import sys
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import run_pr_gate


class TestPrGate(unittest.TestCase):
    def test_list_target_prs_filters_drafts(self):
        fake_prs = [
            {"number": 1, "draft": False, "head": {"sha": "aaa"}},
            {"number": 2, "draft": True, "head": {"sha": "bbb"}},
            {"number": 3, "draft": False, "head": {"sha": "ccc"}},
        ]
        with mock.patch.object(run_pr_gate, "gh_api", return_value=fake_prs):
            prs = run_pr_gate.list_target_prs("DuntingProject/dunting", "tok")
        self.assertEqual([p["number"] for p in prs], [1, 3])

    def test_has_terminal_gate_status(self):
        with mock.patch.object(
            run_pr_gate,
            "gh_api",
            return_value={
                "statuses": [
                    {"context": "ci/other", "state": "success"},
                    {"context": "ci/pr-gate", "state": "pending"},
                ]
            },
        ):
            self.assertFalse(run_pr_gate.has_terminal_gate_status("o/r", "abc", "tok"))

        with mock.patch.object(
            run_pr_gate,
            "gh_api",
            return_value={
                "statuses": [
                    {"context": "ci/pr-gate", "state": "success"},
                ]
            },
        ):
            self.assertTrue(run_pr_gate.has_terminal_gate_status("o/r", "abc", "tok"))

    def test_process_pr_skips_already_checked(self):
        pr = {"number": 42, "head": {"sha": "deadbeef1234"}}
        with (
            mock.patch.object(run_pr_gate, "has_terminal_gate_status", return_value=True),
            mock.patch.object(run_pr_gate, "post_commit_status") as post_mock,
            mock.patch.object(run_pr_gate, "checkout_pr_head") as checkout_mock,
        ):
            msg, ok = run_pr_gate.process_pr("o/r", pr, "tok", force=False, run_url="https://run")
        self.assertTrue(ok)
        self.assertIn("skipped", msg)
        post_mock.assert_not_called()
        checkout_mock.assert_not_called()

    def test_process_pr_reports_cargo_lock_failure(self):
        pr = {"number": 99, "head": {"sha": "1234567890ab"}}
        with (
            mock.patch.object(run_pr_gate, "has_terminal_gate_status", return_value=False),
            mock.patch.object(run_pr_gate, "checkout_pr_head", return_value=(True, "")),
            mock.patch.object(
                run_pr_gate,
                "run_lightweight_checks",
                return_value=(False, "PR gate failed (cargo-lock) — run `devbox lock-sync` to sync Cargo.lock", "drift"),
            ),
            mock.patch.object(run_pr_gate, "post_commit_status") as post_mock,
        ):
            msg, ok = run_pr_gate.process_pr("o/r", pr, "tok", force=False, run_url="https://run")
        self.assertFalse(ok)
        self.assertIn("failure", msg)
        self.assertEqual(post_mock.call_count, 2)
        self.assertEqual(post_mock.call_args_list[0].args[3], "pending")
        self.assertEqual(post_mock.call_args_list[1].args[3], "failure")
        self.assertIn("cargo-lock", post_mock.call_args_list[1].args[4])

    def test_main_skips_when_target_repo_unset(self):
        with mock.patch.dict(os.environ, {"TARGET_REPO": "", "GH_TOKEN": ""}, clear=False):
            self.assertEqual(run_pr_gate.main(), 0)


if __name__ == "__main__":
    unittest.main()
